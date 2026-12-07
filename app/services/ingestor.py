"""End-to-end Medallion Ingestion & Quick-Refresh Pull Orchestrator.

Coordinates:
1. Bronze capture (`BronzePayload` immutable archive with SHA-256 content hash).
2. Silver parsing (Gemini `ParsedRentalListing` or heuristic fallback) +
   OpenStreetMap walkability/park/Micron distance lookup +
   Fuzzy entity resolution (`deduplicator.py`) +
   Deterministic scoring (`scorer.py`).
3. Gold persistence, alert evaluation (`notifications.py`), and Google Sheets sync.
4. Automated Quick-Refresh Pull (`run_quick_refresh`) polling:
   - Gmail saved-search alert emails via IMAP (Zillow, HotPads, Apartments.com, Redfin)
   - Saved-search URLs & JSON feeds (`SavedSearchSource`)
   - Local inbox watch folder (`data/inbox/*.txt|*.html|*.json`)
"""

from datetime import datetime, timedelta, timezone
import email
from email.header import decode_header
import hashlib
import imaplib
import json
import logging
from pathlib import Path
import re
from typing import Any, Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup
import httpx
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db.models import BronzePayload, NotificationLog, SavedSearchSource, SilverListing
from app.schemas import (
    ApplicationStatus,
    IngestResponse,
    ListingRecord,
    ParsedRentalListing,
    RawListingInput,
    RefreshPullResponse,
    RefreshSourceSummary,
    ScoreResult,
    WalkabilityAssessment,
)
from app.services.deduplicator import (
    build_canonical_key,
    find_duplicate_listing,
    normalize_address,
)
from app.services.geo import assess_walkability_and_location
from app.services.notifications import evaluate_listing_notifications
from app.services.parser import parse_listing
from app.services.scorer import ScoredRentalListing
from app.services.sheets_sync import sync_listings_to_sheet

logger = logging.getLogger(__name__)

# Patterns for pulling candidate listing URLs out of saved-search alert emails or HTML pages
LISTING_URL_REGEX = re.compile(
    r"https?://(?:www\.)?(?:"
    r"zillow\.com/homedetails/[^\s\"'<>]+|"
    r"zillow\.com/apartments/[^\s\"'<>]+|"
    r"hotpads\.com/[^\s\"'<>]+/pad[^\s\"'<>]*|"
    r"apartments\.com/[^\s\"'<>]+/[a-z0-9]{5,}/?[^\s\"'<>]*|"
    r"redfin\.com/CA/[^\s\"'<>]+/home/\d+[^\s\"'<>]*|"
    r"facebook\.com/marketplace/item/\d+[^\s\"'<>]*"
    r")",
    re.IGNORECASE,
)


def silver_model_to_record(row: SilverListing) -> ListingRecord:
    """Serialize a `SilverListing` ORM row into a Gold `ListingRecord` schema."""
    parsed = ParsedRentalListing(
        title=row.title,
        address=row.address,
        city=row.city,
        state=row.state,
        zip_code=row.zip_code,
        price_monthly=row.price_monthly,
        bedrooms=row.bedrooms,
        bathrooms=row.bathrooms,
        square_feet=row.square_feet,
        dogs_allowed=row.dogs_allowed,
        dog_restrictions=row.dog_restrictions,
        has_fenced_yard=row.has_fenced_yard,
        laundry=row.laundry,
        parking=row.parking,
        llm_summary=row.llm_summary,
        llm_pros=json.loads(row.llm_pros_json or "[]"),
        llm_cons_and_red_flags=json.loads(row.llm_cons_json or "[]"),
    )
    scoring = ScoreResult(
        is_eligible=row.is_eligible,
        rejection_reasons=json.loads(row.rejection_reasons_json or "[]"),
        warnings=json.loads(row.warnings_json or "[]"),
        score=row.score,
        score_breakdown=json.loads(row.score_breakdown_json or "{}"),
        price_per_sqft=row.price_per_sqft,
        dog_weight_limit_lbs=row.dog_weight_limit_lbs,
        toto_eligible=row.toto_eligible,
    )
    walkability_dict = json.loads(row.walkability_json or "{}")
    walkability = WalkabilityAssessment.model_validate(walkability_dict)

    return ListingRecord(
        id=row.id,
        canonical_key=row.canonical_key,
        normalized_address=row.normalized_address,
        parsed=parsed,
        scoring=scoring,
        walkability=walkability,
        application_status=ApplicationStatus(row.application_status),
        applied_at=row.applied_at,
        user_notes=row.user_notes,
        source_urls=json.loads(row.source_urls_json or "[]"),
        source_platforms=json.loads(row.source_platforms_json or "[]"),
        price_history=json.loads(row.price_history_json or "[]"),
        last_alerted_at=row.last_alerted_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def ingest_raw_listing(
    db: Session,
    raw_input: RawListingInput,
    settings: Optional[Settings] = None,
    sync_sheets: Optional[bool] = None,
) -> IngestResponse:
    """Execute Bronze -> Silver -> Gold ingestion for a single raw listing payload."""
    cfg = settings or get_settings()
    now = datetime.now(timezone.utc)

    # 1. BRONZE LAYER: Store raw payload immutably
    content_hash = hashlib.sha256(
        f"{raw_input.source_url}|{raw_input.raw_text}".encode("utf-8")
    ).hexdigest()
    bronze = BronzePayload(
        source_url=raw_input.source_url,
        source_platform=raw_input.source_platform,
        ingest_channel=raw_input.ingest_channel,
        raw_text=raw_input.raw_text,
        content_hash=content_hash,
    )
    db.add(bronze)
    db.flush()

    # 2. SILVER LAYER: Structured extraction + Geo check + Deterministic scoring
    parsed, parser_mode = parse_listing(raw_input, settings=cfg)
    walkability = await assess_walkability_and_location(
        parsed,
        raw_text=raw_input.raw_text,
        settings=cfg,
    )
    scored = ScoredRentalListing(
        parsed,
        raw_text=raw_input.raw_text,
        walkability=walkability,
        settings=cfg,
    )
    score_result = scored.to_score_result()

    # 3. ENTITY RESOLUTION: Check for cross-platform duplicate
    existing, similarity, match_reason = find_duplicate_listing(
        db,
        parsed,
        raw_input.source_url,
        settings=cfg,
    )

    is_duplicate_merge = False
    price_changed = False
    previous_price: Optional[float] = None

    if existing is not None:
        is_duplicate_merge = True
        logger.info(
            "Deduplicated incoming %s listing onto SilverListing#%s (%s, score=%.1f)",
            raw_input.source_platform,
            existing.id,
            match_reason,
            similarity,
        )
        previous_price = existing.price_monthly
        price_history = json.loads(existing.price_history_json or "[]")
        if abs(existing.price_monthly - parsed.price_monthly) >= 1.0:
            price_changed = True
            price_history.append(
                {
                    "price": parsed.price_monthly,
                    "platform": raw_input.source_platform,
                    "recorded_at": now.isoformat(),
                }
            )
            existing.price_monthly = parsed.price_monthly

        urls = json.loads(existing.source_urls_json or "[]")
        if raw_input.source_url not in urls:
            urls.append(raw_input.source_url)
        platforms = json.loads(existing.source_platforms_json or "[]")
        if raw_input.source_platform not in platforms:
            platforms.append(raw_input.source_platform)

        existing.source_urls_json = json.dumps(urls)
        existing.source_platforms_json = json.dumps(platforms)
        existing.price_history_json = json.dumps(price_history)

        # Fill in previously missing attributes without overwriting richer existing data
        existing.address = existing.address or parsed.address
        existing.normalized_address = existing.normalized_address or (
            normalize_address(parsed.address) or None
        )
        existing.city = existing.city or parsed.city
        existing.state = existing.state or parsed.state
        existing.zip_code = existing.zip_code or parsed.zip_code
        existing.square_feet = existing.square_feet or parsed.square_feet
        existing.dog_restrictions = existing.dog_restrictions or parsed.dog_restrictions
        existing.has_fenced_yard = existing.has_fenced_yard or parsed.has_fenced_yard

        # Re-evaluate score after merge (e.g. if price changed or new sqft arrived)
        merged_parsed = ParsedRentalListing(
            title=existing.title,
            address=existing.address,
            city=existing.city,
            state=existing.state,
            zip_code=existing.zip_code,
            price_monthly=existing.price_monthly,
            bedrooms=existing.bedrooms,
            bathrooms=existing.bathrooms,
            square_feet=existing.square_feet,
            dogs_allowed=existing.dogs_allowed or parsed.dogs_allowed,
            dog_restrictions=existing.dog_restrictions,
            has_fenced_yard=existing.has_fenced_yard,
            laundry=existing.laundry if existing.laundry != "UNKNOWN" else parsed.laundry.value,
            parking=existing.parking if existing.parking != "UNKNOWN" else parsed.parking.value,
            llm_summary=existing.llm_summary,
            llm_pros=json.loads(existing.llm_pros_json or "[]"),
            llm_cons_and_red_flags=json.loads(existing.llm_cons_json or "[]"),
        )
        re_scored = ScoredRentalListing(
            merged_parsed,
            raw_text=raw_input.raw_text,
            walkability=walkability,
            settings=cfg,
        )
        re_result = re_scored.to_score_result()
        existing.dogs_allowed = merged_parsed.dogs_allowed
        existing.laundry = merged_parsed.laundry.value
        existing.parking = merged_parsed.parking.value
        existing.is_eligible = re_result.is_eligible
        existing.rejection_reasons_json = json.dumps(re_result.rejection_reasons)
        existing.warnings_json = json.dumps(re_result.warnings)
        existing.score = re_result.score
        existing.score_breakdown_json = json.dumps(re_result.score_breakdown)
        existing.price_per_sqft = re_result.price_per_sqft
        existing.dog_weight_limit_lbs = re_result.dog_weight_limit_lbs
        existing.toto_eligible = re_result.toto_eligible
        if walkability.latitude is not None:
            existing.walkability_json = walkability.model_dump_json()
            existing.micron_distance_miles = walkability.micron_distance_miles

        master_row = existing
    else:
        master_row = SilverListing(
            canonical_key=build_canonical_key(parsed),
            normalized_address=normalize_address(parsed.address) or None,
            title=parsed.title,
            address=parsed.address,
            city=parsed.city,
            state=parsed.state,
            zip_code=parsed.zip_code,
            price_monthly=parsed.price_monthly,
            bedrooms=parsed.bedrooms,
            bathrooms=parsed.bathrooms,
            square_feet=parsed.square_feet,
            dogs_allowed=parsed.dogs_allowed,
            dog_restrictions=parsed.dog_restrictions,
            dog_weight_limit_lbs=score_result.dog_weight_limit_lbs,
            toto_eligible=score_result.toto_eligible,
            has_fenced_yard=parsed.has_fenced_yard,
            laundry=parsed.laundry.value,
            parking=parsed.parking.value,
            llm_summary=parsed.llm_summary,
            llm_pros_json=json.dumps(parsed.llm_pros),
            llm_cons_json=json.dumps(parsed.llm_cons_and_red_flags),
            is_eligible=score_result.is_eligible,
            rejection_reasons_json=json.dumps(score_result.rejection_reasons),
            warnings_json=json.dumps(score_result.warnings),
            score=score_result.score,
            score_breakdown_json=json.dumps(score_result.score_breakdown),
            price_per_sqft=score_result.price_per_sqft,
            walkability_json=walkability.model_dump_json(),
            micron_distance_miles=walkability.micron_distance_miles,
            source_urls_json=json.dumps([raw_input.source_url]),
            source_platforms_json=json.dumps([raw_input.source_platform]),
            price_history_json=json.dumps(
                [
                    {
                        "price": parsed.price_monthly,
                        "platform": raw_input.source_platform,
                        "recorded_at": now.isoformat(),
                    }
                ]
            ),
            application_status=ApplicationStatus.NEW.value,
        )
        db.add(master_row)
        db.flush()

    bronze.listing_id = master_row.id

    # 4. GOLD LAYER: Notifications & optional Google Sheets sync
    alerts_triggered = evaluate_listing_notifications(
        db,
        listing=master_row,
        is_new=not is_duplicate_merge,
        is_duplicate_merge=is_duplicate_merge,
        price_changed=price_changed,
        previous_price=previous_price,
        settings=cfg,
    )

    db.commit()
    db.refresh(master_row)

    should_sync = cfg.auto_sync_sheets if sync_sheets is None else sync_sheets
    sheets_synced = False
    if should_sync and (master_row.is_eligible or master_row.application_status != ApplicationStatus.NEW.value):
        sheets_synced = sync_listings_to_sheet(db, settings=cfg)

    return IngestResponse(
        listing=silver_model_to_record(master_row),
        is_duplicate_merge=is_duplicate_merge,
        price_changed=price_changed,
        previous_price=previous_price,
        alerts_triggered=alerts_triggered,
        sheets_synced=sheets_synced,
        parser_mode=parser_mode,
    )


def _decode_mime_header(value: Optional[str]) -> str:
    """Decode RFC-2047 email headers cleanly."""
    if not value:
        return ""
    parts = decode_header(value)
    decoded: list[str] = []
    for chunk, encoding in parts:
        if isinstance(chunk, bytes):
            decoded.append(chunk.decode(encoding or "utf-8", errors="replace"))
        else:
            decoded.append(str(chunk))
    return "".join(decoded)


def _extract_email_body(msg: email.message.Message) -> str:
    """Extract clean plain text (stripping HTML tags if needed) from an email Message."""
    text_parts: list[str] = []
    html_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "")
            if "attachment" in disp.lower():
                continue
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            charset = part.get_content_charset() or "utf-8"
            content = payload.decode(charset, errors="replace")
            if ctype == "text/plain":
                text_parts.append(content)
            elif ctype == "text/html":
                html_parts.append(content)
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            content = payload.decode(charset, errors="replace")
            if msg.get_content_type() == "text/html":
                html_parts.append(content)
            else:
                text_parts.append(content)

    if text_parts:
        return "\n".join(text_parts)
    if html_parts:
        soup = BeautifulSoup("\n".join(html_parts), "html.parser")
        return soup.get_text(separator="\n", strip=True)
    return ""


def _detect_platform_from_url(url: str, default: str = "Web") -> str:
    """Infer rental platform name from URL hostname."""
    lower = url.lower()
    if "zillow.com" in lower:
        return "Zillow"
    if "hotpads.com" in lower:
        return "HotPads"
    if "apartments.com" in lower:
        return "Apartments.com"
    if "facebook.com" in lower:
        return "FB Marketplace"
    if "redfin.com" in lower:
        return "Redfin"
    return default


def _extract_candidates_from_html(html: str, base_url: str, default_platform: str) -> list[RawListingInput]:
    """Extract structured JSON-LD listings and listing links from HTML search pages."""
    soup = BeautifulSoup(html, "html.parser")
    candidates: list[RawListingInput] = []
    seen_urls: set[str] = set()

    # 1. JSON-LD schema.org objects (cleanest when sites embed them)
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "{}")
        except json.JSONDecodeError:
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict):
                continue
            item_type = str(item.get("@type", "")).lower()
            if any(k in item_type for k in ("residence", "apartment", "house", "product", "place", "listitem")):
                item_url = item.get("url") or base_url
                if item_url in seen_urls:
                    continue
                seen_urls.add(item_url)
                candidates.append(
                    RawListingInput(
                        source_url=str(item_url),
                        source_platform=_detect_platform_from_url(str(item_url), default_platform),
                        raw_text=json.dumps(item, indent=2),
                        ingest_channel="saved_search",
                    )
                )

    # 2. Direct listing links matched inside HTML cards
    for anchor in soup.find_all("a", href=True):
        full_url = urljoin(base_url, anchor["href"])
        if LISTING_URL_REGEX.search(full_url) and full_url not in seen_urls:
            seen_urls.add(full_url)
            card_text = anchor.parent.get_text(" ", strip=True) if anchor.parent else anchor.get_text(" ", strip=True)
            if len(card_text) < 15:
                card_text = f"Listing found at {full_url}: {anchor.get_text(' ', strip=True)}"
            candidates.append(
                RawListingInput(
                    source_url=full_url,
                    source_platform=_detect_platform_from_url(full_url, default_platform),
                    raw_text=card_text[:4000],
                    ingest_channel="saved_search",
                )
            )

    return candidates


def _pull_gmail_alert_candidates(
    settings: Settings,
    query_filter: Optional[str] = None,
) -> tuple[list[RawListingInput], Optional[str]]:
    """Fetch recent rental alert emails from Gmail IMAP and extract listing payloads."""
    if not settings.gmail_imap_enabled:
        return [], "Gmail IMAP disabled in .env (set GMAIL_IMAP_ENABLED=true)"
    if not settings.gmail_imap_user or not settings.gmail_imap_password:
        return [], "Gmail IMAP credentials missing (GMAIL_IMAP_USER / GMAIL_IMAP_PASSWORD)"

    since_date = (datetime.now(timezone.utc) - timedelta(days=settings.gmail_search_days_back)).strftime("%d-%b-%Y")
    candidates: list[RawListingInput] = []
    seen_urls: set[str] = set()

    mail = imaplib.IMAP4_SSL(settings.gmail_imap_host)
    try:
        mail.login(settings.gmail_imap_user, settings.gmail_imap_password)
        mail.select("INBOX")
        criteria = f'(SINCE "{since_date}")'
        status, data = mail.search(None, criteria)
        if status != "OK" or not data or not data[0]:
            return [], "No recent emails in search window"

        msg_ids = data[0].split()[-40:]  # Cap per pull for speed
        rental_senders = ("zillow", "hotpads", "apartments.com", "redfin", "trulia", "rent.com")
        for msg_id in msg_ids:
            res, msg_data = mail.fetch(msg_id, "(RFC822)")
            if res != "OK" or not msg_data or not msg_data[0]:
                continue
            raw_bytes = msg_data[0][1]
            if not isinstance(raw_bytes, bytes):
                continue
            msg = email.message_from_bytes(raw_bytes)
            sender = _decode_mime_header(msg.get("From")).lower()
            subject = _decode_mime_header(msg.get("Subject"))

            if query_filter:
                if query_filter.lower() not in sender and query_filter.lower() not in subject.lower():
                    continue
            elif not any(rs in sender or rs in subject.lower() for rs in rental_senders):
                continue

            body_text = _extract_email_body(msg)
            found_urls = LISTING_URL_REGEX.findall(body_text)
            if found_urls:
                for url in found_urls[:10]:
                    if url in seen_urls:
                        continue
                    seen_urls.add(url)
                    candidates.append(
                        RawListingInput(
                            source_url=url,
                            source_platform=_detect_platform_from_url(url),
                            raw_text=f"Email Subject: {subject}\n\n{body_text[:4000]}",
                            ingest_channel="gmail",
                        )
                    )
            elif len(body_text.strip()) > 60:
                synthetic_url = f"gmail://message/{msg_id.decode('utf-8', errors='ignore')}"
                candidates.append(
                    RawListingInput(
                        source_url=synthetic_url,
                        source_platform="Gmail Alert",
                        raw_text=f"Email Subject: {subject}\n\n{body_text[:4000]}",
                        ingest_channel="gmail",
                    )
                )
    finally:
        try:
            mail.logout()
        except Exception:
            pass

    return candidates, None


def _pull_watch_folder_candidates(folder: Path) -> list[RawListingInput]:
    """Scan a local drop folder for `.txt`, `.html`, or `.json` listing payloads."""
    if not folder.exists() or not folder.is_dir():
        return []

    candidates: list[RawListingInput] = []
    for file_path in sorted(folder.iterdir()):
        if not file_path.is_file() or file_path.suffix.lower() not in {".txt", ".html", ".json"}:
            continue
        content = file_path.read_text(encoding="utf-8", errors="replace").strip()
        if not content:
            continue
        if file_path.suffix.lower() == ".json":
            try:
                data = json.loads(content)
                items = data if isinstance(data, list) else [data]
                for idx, item in enumerate(items):
                    if isinstance(item, dict) and "raw_text" in item:
                        candidates.append(
                            RawListingInput(
                                source_url=item.get("source_url", f"file://{file_path.name}#{idx}"),
                                source_platform=item.get("source_platform", "WatchFolder"),
                                raw_text=item["raw_text"],
                                ingest_channel="watch_folder",
                            )
                        )
                    else:
                        candidates.append(
                            RawListingInput(
                                source_url=f"file://{file_path.name}#{idx}",
                                source_platform="WatchFolder",
                                raw_text=json.dumps(item),
                                ingest_channel="watch_folder",
                            )
                        )
                continue
            except json.JSONDecodeError:
                pass
        if file_path.suffix.lower() == ".html":
            candidates.extend(_extract_candidates_from_html(content, f"file://{file_path.name}", "WatchFolder"))
        else:
            candidates.append(
                RawListingInput(
                    source_url=f"file://{file_path.name}",
                    source_platform="WatchFolder",
                    raw_text=content,
                    ingest_channel="watch_folder",
                )
            )
    return candidates


def _is_already_captured(db: Session, raw_input: RawListingInput) -> bool:
    """Fast Bronze pre-check so repeated quick-refresh pulls skip unchanged payloads."""
    content_hash = hashlib.sha256(
        f"{raw_input.source_url}|{raw_input.raw_text}".encode("utf-8")
    ).hexdigest()
    return (
        db.query(BronzePayload.id)
        .filter(BronzePayload.content_hash == content_hash)
        .first()
        is not None
    )


async def run_quick_refresh(
    db: Session,
    settings: Optional[Settings] = None,
) -> RefreshPullResponse:
    """Execute a Quick Refresh Pull across all enabled automated sources.

    Checks:
    1. Configured `SavedSearchSource` entries (`search_url`, `feed_json`, `gmail_query`, `watch_folder`).
    2. Default Gmail IMAP inbox scan (if enabled in `.env` and not already covered).
    3. Default local watch folder (`INBOX_WATCH_DIR`).
    """
    cfg = settings or get_settings()
    started_at = datetime.now(timezone.utc)

    sources = db.query(SavedSearchSource).filter(SavedSearchSource.enabled.is_(True)).all()
    summaries: list[RefreshSourceSummary] = []

    total_new = 0
    total_dups = 0
    total_applied = 0
    total_alerts = 0
    has_gmail_source = any(s.source_type == "gmail_query" for s in sources)
    has_default_folder = any(
        s.source_type == "watch_folder" and Path(s.target) == cfg.inbox_path for s in sources
    )

    async def _process_candidates(
        source_name: str,
        source_type: str,
        candidates: list[RawListingInput],
        detail: Optional[str] = None,
        status: str = "ok",
    ) -> RefreshSourceSummary:
        nonlocal total_new, total_dups, total_applied, total_alerts
        new_count = 0
        dup_count = 0
        applied_count = 0

        for cand in candidates:
            if _is_already_captured(db, cand):
                continue
            res = await ingest_raw_listing(db, cand, settings=cfg, sync_sheets=False)
            if res.is_duplicate_merge:
                dup_count += 1
            else:
                new_count += 1
            if res.listing.application_status in {
                ApplicationStatus.APPLIED,
                ApplicationStatus.WAITLISTED,
                ApplicationStatus.TOURED,
            }:
                applied_count += 1
            total_alerts += len(res.alerts_triggered)

        total_new += new_count
        total_dups += dup_count
        total_applied += applied_count

        return RefreshSourceSummary(
            source_name=source_name,
            source_type=source_type,
            status=status,
            candidates_found=len(candidates),
            new_listings=new_count,
            duplicates_merged=dup_count,
            applied_updates=applied_count,
            detail=detail,
        )

    # 1. Process user-configured SavedSearchSources
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9",
    }
    for src in sources:
        src.last_pulled_at = datetime.now(timezone.utc)
        if src.source_type == "gmail_query":
            cands, note = _pull_gmail_alert_candidates(cfg, query_filter=src.target)
            src.last_status = note or f"Pulled {len(cands)} email candidate(s)"
            summaries.append(
                await _process_candidates(
                    src.name,
                    src.source_type,
                    cands,
                    detail=note,
                    status="skipped" if note and not cands else "ok",
                )
            )
        elif src.source_type == "watch_folder":
            cands = _pull_watch_folder_candidates(Path(src.target))
            src.last_status = f"Scanned {len(cands)} file candidate(s)"
            summaries.append(await _process_candidates(src.name, src.source_type, cands))
        elif src.source_type in {"search_url", "feed_json"}:
            try:
                async with httpx.AsyncClient(timeout=15.0, headers=headers, follow_redirects=True) as client:
                    resp = await client.get(src.target)
                if resp.status_code in (401, 403, 429):
                    note = (
                        f"HTTP {resp.status_code} anti-bot/auth block from {src.platform}; "
                        "use Gmail Saved-Search Alerts or the Rentora Bookmarklet for this site."
                    )
                    src.last_status = note
                    summaries.append(
                        RefreshSourceSummary(
                            source_name=src.name,
                            source_type=src.source_type,
                            status="blocked",
                            detail=note,
                        )
                    )
                    continue
                resp.raise_for_status()

                cands: list[RawListingInput] = []
                if src.source_type == "feed_json" or "application/json" in resp.headers.get("content-type", ""):
                    payload: Any = resp.json()
                    items = payload if isinstance(payload, list) else payload.get("listings", [payload])
                    for idx, item in enumerate(items):
                        if not isinstance(item, dict):
                            continue
                        cands.append(
                            RawListingInput(
                                source_url=str(item.get("source_url") or item.get("url") or f"{src.target}#item-{idx}"),
                                source_platform=str(item.get("source_platform") or src.platform),
                                raw_text=str(item.get("raw_text") or json.dumps(item)),
                                ingest_channel="saved_search",
                            )
                        )
                else:
                    cands = _extract_candidates_from_html(resp.text, src.target, src.platform)

                src.last_status = f"Fetched {len(cands)} candidate(s)"
                summaries.append(await _process_candidates(src.name, src.source_type, cands))
            except Exception as exc:
                src.last_status = f"Error: {exc}"
                summaries.append(
                    RefreshSourceSummary(
                        source_name=src.name,
                        source_type=src.source_type,
                        status="error",
                        detail=str(exc),
                    )
                )

    # 2. Default Gmail IMAP scan if enabled and no explicit gmail_query source configured
    if not has_gmail_source and cfg.gmail_imap_enabled:
        cands, note = _pull_gmail_alert_candidates(cfg)
        summaries.append(
            await _process_candidates("Gmail Saved Search Alerts", "gmail_imap", cands, detail=note)
        )

    # 3. Default local watch folder (`./data/inbox`)
    if not has_default_folder:
        cands = _pull_watch_folder_candidates(cfg.inbox_path)
        if cands:
            summaries.append(
                await _process_candidates("Local Inbox Folder", "watch_folder", cands)
            )

    db.commit()
    sheets_synced = False
    if cfg.auto_sync_sheets and (total_new > 0 or total_dups > 0):
        sheets_synced = sync_listings_to_sheet(db, settings=cfg)

    emails_sent = (
        db.query(NotificationLog)
        .filter(
            NotificationLog.created_at >= started_at,
            NotificationLog.email_sent.is_(True),
        )
        .count()
    )

    finished_at = datetime.now(timezone.utc)
    return RefreshPullResponse(
        started_at=started_at,
        finished_at=finished_at,
        sources_checked=len(summaries),
        new_listings=total_new,
        duplicates_merged=total_dups,
        applied_matches_flagged=total_applied,
        alerts_created=total_alerts,
        emails_sent=emails_sent,
        sheets_synced=sheets_synced,
        source_summaries=summaries,
    )
