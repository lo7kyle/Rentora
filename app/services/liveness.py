"""Live Listing URL Checker & Dead-Listing Pruner.

Verifies whether stored rental listings (Craigslist, Zumper, Redfin, Rent.com,
PadMapper, etc.) are still active or have been deleted/expired by the poster.

Safety guarantees:
- Bot-blocked / rate-limited responses (HTTP 403/429/202 or 'Access denied' on
  Zillow/HotPads/Apartments.com) are classified as 'unverifiable' and NEVER deleted.
- Listings marked APPLIED, TOURED, WAITLISTED, or with an upcoming showing date
  are flagged in `user_notes` instead of deleted unless `include_applied=True`.
- Multi-platform listings where one link expired but another is still live keep
  the listing and strip only the dead link.
"""

import asyncio
import json
import logging
from typing import Optional

import httpx
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db.models import BronzePayload, NotificationLog, SilverListing
from app.schemas import ApplicationStatus
from app.services.ssl_utils import build_ssl_context

logger = logging.getLogger(__name__)

# Explicit body phrases confirming a listing has been deleted, expired, or taken off-market
DEAD_BODY_MARKERS = (
    "this posting has been deleted by its author",
    "this posting has expired",
    "this posting has been flagged for removal",
    "this listing is no longer available",
    "property is no longer available",
    "listing has been removed",
    "listing is no longer active",
    "sorry, this listing is no longer",
    "this home is no longer for rent",
    "page not found",
)

# Bot-wall / challenge phrases that mean we cannot verify liveness (do NOT delete)
BOT_BLOCK_MARKERS = (
    "access to this page has been denied",
    "please verify you are a human",
    "enable javascript and cookies",
    "captcha",
)

PROTECTED_STATUSES = {
    ApplicationStatus.APPLIED.value,
    ApplicationStatus.TOURED.value,
    ApplicationStatus.WAITLISTED.value,
}


async def check_url_status(
    client: httpx.AsyncClient,
    url: str,
    semaphore: asyncio.Semaphore,
) -> str:
    """Return `'alive'`, `'dead'`, or `'unverifiable'` for a single listing URL."""
    cleaned = (url or "").strip()
    if not cleaned.startswith(("http://", "https://")):
        return "unverifiable"
    # Search-page anchor URLs (e.g. rent.com/california/...#complex-slug) aren't individual postings
    if "#" in cleaned and any(k in cleaned.lower() for k in ("-apartments/", "-houses/", "/search/")):
        return "unverifiable"

    async with semaphore:
        try:
            resp = await client.get(cleaned)
        except Exception as exc:
            logger.debug("Liveness check network error for %s: %s", cleaned, exc)
            return "unverifiable"

    if resp.status_code in (404, 410):
        return "dead"
    if resp.status_code in (202, 401, 403, 429, 500, 502, 503, 504):
        return "unverifiable"

    if resp.status_code == 200:
        body_lower = resp.text[:35000].lower()
        if any(marker in body_lower for marker in BOT_BLOCK_MARKERS):
            return "unverifiable"
        if any(marker in body_lower for marker in DEAD_BODY_MARKERS):
            return "dead"
        return "alive"

    return "unverifiable"


async def prune_dead_listings(
    db: Session,
    settings: Optional[Settings] = None,
    remove_dead: bool = True,
    include_applied: bool = False,
) -> dict:
    """Check stored listings for expired/deleted URLs and optionally remove dead rows."""
    _ = settings or get_settings()
    rows = db.query(SilverListing).all()

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "en-US,en;q=0.9",
    }
    semaphore = asyncio.Semaphore(8)

    # Collect unique HTTP URLs to check once
    url_to_status: dict[str, str] = {}
    urls_to_check: list[str] = []
    for row in rows:
        for u in json.loads(row.source_urls_json or "[]"):
            if u not in url_to_status:
                url_to_status[u] = "unverifiable"
                urls_to_check.append(u)

    async with httpx.AsyncClient(
        timeout=10.0,
        headers=headers,
        follow_redirects=True,
        verify=build_ssl_context(),
    ) as client:
        results = await asyncio.gather(
            *(check_url_status(client, u, semaphore) for u in urls_to_check)
        )
        for u, status in zip(urls_to_check, results):
            url_to_status[u] = status

    checked = len(rows)
    alive_count = 0
    unverifiable_count = 0
    dead_count = 0
    removed_count = 0
    flagged_protected = 0
    removed_titles: list[str] = []

    for row in rows:
        urls = json.loads(row.source_urls_json or "[]")
        platforms = json.loads(row.source_platforms_json or "[]")
        if not urls:
            unverifiable_count += 1
            continue

        statuses = [url_to_status.get(u, "unverifiable") for u in urls]
        has_alive = any(st == "alive" for st in statuses)
        has_unverifiable = any(st == "unverifiable" for st in statuses)
        all_dead = all(st == "dead" for st in statuses)

        if all_dead:
            dead_count += 1
            is_protected = (
                row.application_status in PROTECTED_STATUSES or row.showing_at is not None
            )
            if is_protected and not include_applied:
                flagged_protected += 1
                note_tag = "[Listing link expired/removed]"
                if note_tag not in (row.user_notes or ""):
                    row.user_notes = f"{note_tag} {row.user_notes or ''}".strip()
            elif remove_dead:
                removed_titles.append(f"#{row.id} {row.title}")
                db.query(NotificationLog).filter(NotificationLog.listing_id == row.id).delete()
                db.query(BronzePayload).filter(BronzePayload.listing_id == row.id).update(
                    {BronzePayload.listing_id: None}
                )
                db.delete(row)
                removed_count += 1
        else:
            # Prune only dead URLs from multi-platform listings while keeping live ones
            if any(st == "dead" for st in statuses) and remove_dead:
                kept_urls = [u for u, st in zip(urls, statuses) if st != "dead"]
                kept_plats = [
                    p for p, st in zip(platforms, statuses) if st != "dead"
                ] if len(platforms) == len(urls) else platforms
                row.source_urls_json = json.dumps(kept_urls)
                row.source_platforms_json = json.dumps(kept_plats)

            if has_alive:
                alive_count += 1
            elif has_unverifiable:
                unverifiable_count += 1

    db.commit()
    return {
        "checked": checked,
        "alive": alive_count,
        "unverifiable": unverifiable_count,
        "dead_found": dead_count,
        "removed": removed_count,
        "flagged_protected": flagged_protected,
        "removed_titles": removed_titles[:25],
    }
