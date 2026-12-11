"""End-to-end Medallion Ingestion & Quick-Refresh Pull Orchestrator.

Coordinates:
1. Bronze capture (`BronzePayload` immutable archive with SHA-256 content hash).
2. Silver parsing (Gemini `ParsedRentalListing` or heuristic fallback, including
   move-in deal/concession math) + OpenStreetMap walkability/park/Micron distance
   lookup + Fuzzy entity resolution (`deduplicator.py`) + Deterministic scoring.
3. Gold persistence, alert evaluation (`notifications.py`), and Google Sheets sync.
4. Automated Quick-Refresh Pull (`run_quick_refresh`) polling:
   - South Bay rental sites (Craigslist, Zumper, Redfin, Rent.com, PadMapper)
   - Gmail saved-search alert emails via IMAP (Zillow, Apartments.com, HotPads,
     Trulia, Realtor.com, Redfin, Facebook Marketplace)
   - User-added Saved-Search URLs & JSON feeds (`SavedSearchSource`)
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
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
import httpx
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db.models import BronzePayload, NotificationLog, SavedSearchSource, SilverListing
from app.schemas import (
    ApplicationStatus,
    HomeType,
    IngestResponse,
    ListingRecord,
    ParsedRentalListing,
    RawListingInput,
    RefreshPullRequest,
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
from app.services.geo import (
    assess_walkability_and_location,
    fallback_city_coords,
    geocode_location,
    reverse_geocode_coords,
)
from app.services.notifications import (
    evaluate_listing_notifications,
    send_consolidated_refresh_email,
)
from app.services.parser import parse_listing
from app.services.preferences import (
    apply_preferences_to_settings,
    build_dynamic_location_sources,
    get_or_create_preferences,
)
from app.services.scam_detector import assess_scam_risk
from app.services.scorer import ScoredRentalListing
from app.services.sheets_sync import sync_listings_to_sheet
from app.services.ssl_utils import build_ssl_context

logger = logging.getLogger(__name__)

# Patterns for pulling candidate listing URLs out of saved-search alert emails or HTML pages
LISTING_URL_REGEX = re.compile(
    r"https?://(?:www\.|sfbay\.)?(?:"
    r"zillow\.com/homedetails/[^\s\"'<>]+|"
    r"zillow\.com/apartments/[^\s\"'<>]+|"
    r"hotpads\.com/[^\s\"'<>]+/pad[^\s\"'<>]*|"
    r"apartments\.com/[^\s\"'<>]+/[a-z0-9]{5,}/?[^\s\"'<>]*|"
    r"redfin\.com/CA/[^\s\"'<>]+/(?:home|apartment)/\d+[^\s\"'<>]*|"
    r"zumper\.com/apartment-buildings/[^\s\"'<>]+|"
    r"padmapper\.com/buildings/[^\s\"'<>]+|"
    r"craigslist\.org/(?:[a-z]+/)?(?:apa/)?d/[^\s\"'<>]+|"
    r"sfbay\.craigslist\.org/[^\s\"'<>]+\.html|"
    r"ziprent\.com/(?:listings|property|rental)/[^\s\"'<>]+|"
    r"facebook\.com/marketplace/item/\d+[^\s\"'<>]*"
    r")",
    re.IGNORECASE,
)

MAX_DETAIL_FETCHES_PER_SOURCE = 4

# Curated South Bay sources (Houses, Townhomes, Condos & Apartments)
DEFAULT_SOUTH_BAY_SOURCES: list[dict[str, str]] = [
    {
        "name": "Craigslist Houses/TH — San Jose / North SJ (2+bd, Dogs OK, <=$4800)",
        "source_type": "search_url",
        "target": "https://sfbay.craigslist.org/search/sby/apa?min_bedrooms=2&max_price=4800&pets_dog=1&housing_type=6&housing_type=9&housing_type=2&housing_type=3&query=san+jose",
        "platform": "Craigslist",
    },
    {
        "name": "Craigslist Houses/TH — Santa Clara / Sunnyvale (2+bd, Dogs OK)",
        "source_type": "search_url",
        "target": "https://sfbay.craigslist.org/search/sby/apa?min_bedrooms=2&max_price=4800&pets_dog=1&housing_type=6&housing_type=9&housing_type=2&housing_type=3&query=sunnyvale",
        "platform": "Craigslist",
    },
    {
        "name": "Craigslist South Bay — San Jose / North SJ (All 2+bd, Dogs OK)",
        "source_type": "search_url",
        "target": "https://sfbay.craigslist.org/search/sby/apa?min_bedrooms=2&max_price=4800&pets_dog=1&query=san+jose",
        "platform": "Craigslist",
    },
    {
        "name": "Redfin Houses/TH/Condos — San Jose (2+bd/2+ba, Dogs OK, <=$4800)",
        "source_type": "search_url",
        "target": "https://www.redfin.com/city/17420/CA/San-Jose/apartments-for-rent/filter/property-type=house+townhouse+condo,max-price=4.8k,min-beds=2,min-baths=2,dogs-allowed",
        "platform": "Redfin",
    },
    {
        "name": "Redfin Houses/TH/Condos — Sunnyvale (2+bd/2+ba, Dogs OK, <=$4800)",
        "source_type": "search_url",
        "target": "https://www.redfin.com/city/19457/CA/Sunnyvale/apartments-for-rent/filter/property-type=house+townhouse+condo,max-price=4.8k,min-beds=2,min-baths=2,dogs-allowed",
        "platform": "Redfin",
    },
    {
        "name": "Redfin Houses/TH/Condos — Santa Clara (2+bd/2+ba, Dogs OK, <=$4800)",
        "source_type": "search_url",
        "target": "https://www.redfin.com/city/17675/CA/Santa-Clara/apartments-for-rent/filter/property-type=house+townhouse+condo,max-price=4.8k,min-beds=2,min-baths=2,dogs-allowed",
        "platform": "Redfin",
    },
    {
        "name": "Zumper Houses/TH — San Jose (2+bd, Pet Friendly, <=$4800)",
        "source_type": "search_url",
        "target": "https://www.zumper.com/houses-for-rent/san-jose-ca/2-beds/under-4800/pet-friendly",
        "platform": "Zumper",
    },
    {
        "name": "Zumper Houses/TH — Sunnyvale (2+bd, Pet Friendly, <=$4800)",
        "source_type": "search_url",
        "target": "https://www.zumper.com/houses-for-rent/sunnyvale-ca/2-beds/under-4800/pet-friendly",
        "platform": "Zumper",
    },
    {
        "name": "Rent.com Houses — San Jose (2+bd/2+ba, Pet Friendly, <=$4800)",
        "source_type": "search_url",
        "target": "https://www.rent.com/california/san-jose-houses/2-bedroom_2-bathroom_max-price-4800_pet-friendly",
        "platform": "Rent.com",
    },
    {
        "name": "Rent.com Houses — Sunnyvale (2+bd/2+ba, Pet Friendly, <=$4800)",
        "source_type": "search_url",
        "target": "https://www.rent.com/california/sunnyvale-houses/2-bedroom_2-bathroom_max-price-4800_pet-friendly",
        "platform": "Rent.com",
    },
    {
        "name": "Zumper Apts — San Jose (2+bd, Pet Friendly, <=$4800)",
        "source_type": "search_url",
        "target": "https://www.zumper.com/apartments-for-rent/san-jose-ca/2-beds/under-4800/pet-friendly",
        "platform": "Zumper",
    },
    {
        "name": "Redfin Apts — San Jose (2+bd/2+ba, Dogs OK, <=$4800)",
        "source_type": "search_url",
        "target": "https://www.redfin.com/city/17420/CA/San-Jose/apartments-for-rent/filter/max-price=4.8k,min-beds=2,min-baths=2,dogs-allowed",
        "platform": "Redfin",
    },
    {
        "name": "ZipRent — Bay Area / South Bay Rentals",
        "source_type": "search_url",
        "target": "https://ziprent.com/listings",
        "platform": "ZipRent",
    },
    {
        "name": "Gmail Alerts — Zillow / ZipRent / Apartments.com / HotPads / Trulia / Realtor / FB",
        "source_type": "gmail_query",
        "target": "zillow|ziprent|hotpads|apartments|redfin|trulia|realtor|facebook",
        "platform": "Gmail Alert",
    },
]


def seed_default_sources(db: Session, only_if_empty: bool = True) -> int:
    """Ensure curated South Bay rental sources are registered in SQLite."""
    existing_count = db.query(SavedSearchSource).count()
    if only_if_empty and existing_count > 0:
        return 0

    existing_targets = {row.target for row in db.query(SavedSearchSource).all()}
    added = 0
    for item in DEFAULT_SOUTH_BAY_SOURCES:
        if item["target"] in existing_targets:
            continue
        db.add(
            SavedSearchSource(
                name=item["name"],
                source_type=item["source_type"],
                target=item["target"],
                platform=item["platform"],
                enabled=True,
            )
        )
        added += 1

    if added:
        db.commit()
    return added


def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """Attach UTC tzinfo to naive datetimes read back from SQLite."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def silver_model_to_record(row: SilverListing) -> ListingRecord:
    """Serialize a `SilverListing` ORM row into a Gold `ListingRecord` schema."""
    parsed = ParsedRentalListing(
        title=row.title,
        address=row.address,
        city=row.city,
        state=row.state,
        zip_code=row.zip_code,
        price_monthly=row.price_monthly,
        concession_deal=row.concession_deal,
        effective_price_monthly=row.effective_price_monthly,
        deal_reasoning=row.deal_reasoning,
        bedrooms=row.bedrooms,
        bathrooms=row.bathrooms,
        home_type=HomeType(row.home_type) if row.home_type in {h.value for h in HomeType} else HomeType.OTHER,
        square_feet=row.square_feet,
        dogs_allowed=row.dogs_allowed,
        dog_restrictions=row.dog_restrictions,
        has_fenced_yard=row.has_fenced_yard,
        is_furnished_only=bool(row.is_furnished_only),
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
        scam_risk_score=int(row.scam_risk_score or 0),
        scam_risk_level=row.scam_risk_level or "LOW",
        scam_flags=json.loads(row.scam_flags_json or "[]"),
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
        applied_at=_ensure_utc(row.applied_at),
        showing_at=_ensure_utc(row.showing_at),
        is_favorite=bool(row.is_favorite),
        contact_info=row.contact_info,
        application_url=row.application_url,
        user_notes=row.user_notes,
        source_urls=json.loads(row.source_urls_json or "[]"),
        source_platforms=json.loads(row.source_platforms_json or "[]"),
        price_history=json.loads(row.price_history_json or "[]"),
        last_alerted_at=_ensure_utc(row.last_alerted_at),
        created_at=_ensure_utc(row.created_at),
        updated_at=_ensure_utc(row.updated_at),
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
    if walkability.latitude is None or walkability.longitude is None:
        fallback_ll = fallback_city_coords(parsed.city, parsed.zip_code)
        if fallback_ll is not None:
            walkability.latitude, walkability.longitude = fallback_ll
    scam_score, scam_level, scam_flags = assess_scam_risk(
        parsed,
        raw_text=raw_input.raw_text,
        source_platforms=[raw_input.source_platform],
        db=db,
    )
    scored = ScoredRentalListing(
        parsed,
        raw_text=raw_input.raw_text,
        walkability=walkability,
        settings=cfg,
        scam_risk_score=scam_score,
        scam_risk_level=scam_level,
        scam_flags=scam_flags,
    )
    score_result = scored.to_score_result()

    # 3. ENTITY RESOLUTION: Check for cross-platform duplicate
    existing, similarity, match_reason = find_duplicate_listing(
        db,
        parsed,
        raw_input.source_url,
        settings=cfg,
        source_platform=raw_input.source_platform,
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

        # Fill in previously missing attributes & concessions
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
        existing.is_furnished_only = bool(existing.is_furnished_only) or bool(parsed.is_furnished_only)
        existing.concession_deal = existing.concession_deal or parsed.concession_deal
        existing.effective_price_monthly = (
            existing.effective_price_monthly or parsed.effective_price_monthly
        )
        existing.deal_reasoning = existing.deal_reasoning or parsed.deal_reasoning
        if existing.home_type == HomeType.OTHER.value and parsed.home_type != HomeType.OTHER:
            existing.home_type = parsed.home_type.value
        # Keep the richer/larger floorplan when cross-platform aggregators disagree (e.g. 1bd min vs 2bd unit)
        if parsed.bedrooms > existing.bedrooms:
            existing.bedrooms = parsed.bedrooms
        if parsed.bathrooms > existing.bathrooms:
            existing.bathrooms = parsed.bathrooms

        # Re-evaluate score after merge
        merged_parsed = ParsedRentalListing(
            title=existing.title,
            address=existing.address,
            city=existing.city,
            state=existing.state,
            zip_code=existing.zip_code,
            price_monthly=existing.price_monthly,
            concession_deal=existing.concession_deal,
            effective_price_monthly=existing.effective_price_monthly,
            deal_reasoning=existing.deal_reasoning,
            bedrooms=existing.bedrooms,
            bathrooms=existing.bathrooms,
            home_type=existing.home_type,
            square_feet=existing.square_feet,
            dogs_allowed=existing.dogs_allowed or parsed.dogs_allowed,
            dog_restrictions=existing.dog_restrictions,
            has_fenced_yard=existing.has_fenced_yard,
            is_furnished_only=bool(existing.is_furnished_only),
            laundry=existing.laundry if existing.laundry != "UNKNOWN" else parsed.laundry.value,
            parking=existing.parking if existing.parking != "UNKNOWN" else parsed.parking.value,
            llm_summary=existing.llm_summary,
            llm_pros=json.loads(existing.llm_pros_json or "[]"),
            llm_cons_and_red_flags=json.loads(existing.llm_cons_json or "[]"),
        )
        m_scam_score, m_scam_level, m_scam_flags = assess_scam_risk(
            merged_parsed,
            raw_text=raw_input.raw_text,
            source_platforms=platforms,
            db=db,
            exclude_listing_id=existing.id,
        )
        re_scored = ScoredRentalListing(
            merged_parsed,
            raw_text=raw_input.raw_text,
            walkability=walkability,
            settings=cfg,
            scam_risk_score=m_scam_score,
            scam_risk_level=m_scam_level,
            scam_flags=m_scam_flags,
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
        existing.scam_risk_score = re_result.scam_risk_score
        existing.scam_risk_level = re_result.scam_risk_level
        existing.scam_flags_json = json.dumps(re_result.scam_flags)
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
            concession_deal=parsed.concession_deal,
            effective_price_monthly=parsed.effective_price_monthly,
            deal_reasoning=parsed.deal_reasoning,
            bedrooms=parsed.bedrooms,
            bathrooms=parsed.bathrooms,
            home_type=parsed.home_type.value,
            square_feet=parsed.square_feet,
            dogs_allowed=parsed.dogs_allowed,
            dog_restrictions=parsed.dog_restrictions,
            dog_weight_limit_lbs=score_result.dog_weight_limit_lbs,
            toto_eligible=score_result.toto_eligible,
            has_fenced_yard=parsed.has_fenced_yard,
            is_furnished_only=parsed.is_furnished_only,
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
            scam_risk_score=score_result.scam_risk_score,
            scam_risk_level=score_result.scam_risk_level,
            scam_flags_json=json.dumps(score_result.scam_flags),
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

    # 4. GOLD LAYER: Notifications (dashboard-only per hit; batch email handled by scheduled refresh)
    alerts_triggered = evaluate_listing_notifications(
        db,
        listing=master_row,
        is_new=not is_duplicate_merge,
        is_duplicate_merge=is_duplicate_merge,
        price_changed=price_changed,
        previous_price=previous_price,
        settings=cfg,
        send_immediate_email=False,
    )

    db.commit()
    db.refresh(master_row)

    should_sync = cfg.auto_sync_sheets if sync_sheets is None else sync_sheets
    sheets_synced = False
    if should_sync and (
        master_row.is_eligible or master_row.application_status != ApplicationStatus.NEW.value
    ):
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
    if "craigslist.org" in lower:
        return "Craigslist"
    if "zumper.com" in lower:
        return "Zumper"
    if "padmapper.com" in lower:
        return "PadMapper"
    if "ziprent.com" in lower:
        return "ZipRent"
    if "rent.com" in lower:
        return "Rent.com"
    if "trulia.com" in lower:
        return "Trulia"
    return default


def _is_url_captured(db: Session, url: str) -> bool:
    """Return True if this exact URL has already been ingested into Bronze."""
    return (
        db.query(BronzePayload.id)
        .filter(BronzePayload.source_url == url)
        .first()
        is not None
    )


def _iter_jsonld_objects(data: Any) -> list[dict[str, Any]]:
    """Flatten nested JSON-LD arrays, @graph blocks, and ItemList elements."""
    results: list[dict[str, Any]] = []
    if isinstance(data, list):
        for elem in data:
            results.extend(_iter_jsonld_objects(elem))
    elif isinstance(data, dict):
        if "@graph" in data and isinstance(data["@graph"], list):
            results.extend(_iter_jsonld_objects(data["@graph"]))
        if "itemListElement" in data and isinstance(data["itemListElement"], list):
            for entry in data["itemListElement"]:
                if isinstance(entry, dict) and isinstance(entry.get("item"), dict):
                    results.append(entry["item"])
                else:
                    results.extend(_iter_jsonld_objects(entry))
        results.append(data)
    return results


def _extract_candidates_from_html(
    html: str,
    base_url: str,
    default_platform: str,
) -> list[RawListingInput]:
    """Extract structured JSON-LD listings and direct property links from HTML search pages."""
    soup = BeautifulSoup(html, "html.parser")
    candidates: list[RawListingInput] = []
    seen_urls: set[str] = set()
    host = urlparse(base_url).netloc.lower()

    # 1. Craigslist static result cards (cleanest URL + price + title pairs)
    if "craigslist.org" in host:
        for card in soup.select("li.cl-static-search-result"):
            anchor = card.find("a", href=True)
            if not anchor:
                continue
            full_url = urljoin(base_url, anchor["href"])
            if full_url in seen_urls:
                continue
            seen_urls.add(full_url)
            card_text = card.get_text(" | ", strip=True)
            candidates.append(
                RawListingInput(
                    source_url=full_url,
                    source_platform="Craigslist",
                    raw_text=f"{card_text}\nDogs allowed (filtered search). Source: {full_url}",
                    ingest_channel="saved_search",
                )
            )
        if candidates:
            return candidates

    # 2. Zumper property building/house links (both /address/ for houses/TH and /apartment-buildings/)
    if "zumper.com" in host:
        for anchor in soup.find_all("a", href=True):
            href = anchor["href"]
            if (
                "/address/" in href
                or "/apartment-buildings/" in href
                or re.search(r"/(?:apartments|houses)-for-rent/[^/]+/\d+", href)
            ):
                full_url = urljoin(base_url, href)
                if full_url in seen_urls:
                    continue
                seen_urls.add(full_url)
                card_text = (
                    anchor.parent.get_text(" ", strip=True)
                    if anchor.parent
                    else anchor.get_text(" ", strip=True)
                )
                kind_hint = "Single-family house / townhome" if "/houses-for-rent/" in base_url or "/address/" in href else "Apartment"
                candidates.append(
                    RawListingInput(
                        source_url=full_url,
                        source_platform="Zumper",
                        raw_text=f"{card_text[:2000]}\nProperty Type Hint: {kind_hint}. Pet friendly search match. URL: {full_url}",
                        ingest_channel="saved_search",
                    )
                )
        if candidates:
            return candidates

    # 3. JSON-LD schema.org objects (Redfin arrays, Rent.com ApartmentComplex, etc.)
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            raw_json = json.loads(script.string or "{}")
        except json.JSONDecodeError:
            continue
        for item in _iter_jsonld_objects(raw_json):
            item_type = str(item.get("@type", "")).lower()
            if not any(
                k in item_type
                for k in (
                    "residence",
                    "apartment",
                    "house",
                    "accommodation",
                    "product",
                    "realestatelisting",
                )
            ):
                continue
            item_url = str(item.get("url") or "").strip()
            if not item_url:
                name_slug = re.sub(r"[^a-z0-9]+", "-", str(item.get("name", "listing")).lower()).strip("-")
                item_url = f"{base_url}#{name_slug}"
            else:
                item_url = urljoin(base_url, item_url)
            if item_url in seen_urls:
                continue
            seen_urls.add(item_url)

            # Enrich JSON-LD summary with search filter context (e.g. Redfin/Rent.com dogs-allowed filter)
            summary_lines = [json.dumps(item, indent=2)]
            if "dogs" in base_url.lower() or "pet-friendly" in base_url.lower():
                summary_lines.append("Note: Matched dog-friendly search filter.")
            candidates.append(
                RawListingInput(
                    source_url=item_url,
                    source_platform=_detect_platform_from_url(item_url, default_platform),
                    raw_text="\n".join(summary_lines)[:6000],
                    ingest_channel="saved_search",
                )
            )

    # 4. Fallback direct listing links matched inside HTML
    for anchor in soup.find_all("a", href=True):
        full_url = urljoin(base_url, anchor["href"])
        if LISTING_URL_REGEX.search(full_url) and full_url not in seen_urls:
            seen_urls.add(full_url)
            card_text = (
                anchor.parent.get_text(" ", strip=True)
                if anchor.parent
                else anchor.get_text(" ", strip=True)
            )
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


async def _enrich_candidates_with_detail_pages(
    db: Session,
    client: httpx.AsyncClient,
    candidates: list[RawListingInput],
    max_fetches: int = MAX_DETAIL_FETCHES_PER_SOURCE,
) -> list[RawListingInput]:
    """Fetch detail pages for unseen candidates (Craigslist, Zumper, etc.) to get full text & deals."""
    enriched: list[RawListingInput] = []
    fetches_done = 0

    for cand in candidates:
        if _is_url_captured(db, cand.source_url):
            continue

        should_fetch_detail = (
            fetches_done < max_fetches
            and cand.source_url.startswith("http")
            and "#" not in cand.source_url
            and any(
                domain in cand.source_url.lower()
                for domain in (
                    "craigslist.org/",
                    "zumper.com/apartment-buildings/",
                    "zumper.com/address/",
                )
            )
        )

        if not should_fetch_detail:
            enriched.append(cand)
            if len(enriched) >= max_fetches:
                break
            continue

        try:
            resp = await client.get(cand.source_url)
            fetches_done += 1
            if resp.status_code == 200 and len(resp.text) > 500:
                soup = BeautifulSoup(resp.text, "html.parser")
                if "craigslist.org" in cand.source_url.lower():
                    title_el = soup.select_one("#titletextonly, span.postingtitletext")
                    price_el = soup.select_one("span.price")
                    body_el = soup.select_one("#postingbody")
                    attrs = [el.get_text(" ", strip=True) for el in soup.select(".attrgroup span")]
                    addr_el = soup.select_one(".mapaddress")
                    parts = [
                        f"Title: {title_el.get_text(' ', strip=True) if title_el else ''}",
                        f"Price: {price_el.get_text(' ', strip=True) if price_el else ''}",
                        f"Address: {addr_el.get_text(' ', strip=True) if addr_el else ''}",
                        f"Attributes: {' | '.join(attrs)}",
                        f"Description:\n{body_el.get_text(' ', strip=True) if body_el else ''}",
                        f"Summary Context: {cand.raw_text}",
                    ]
                    enriched.append(
                        RawListingInput(
                            source_url=cand.source_url,
                            source_platform=cand.source_platform,
                            raw_text="\n".join(parts)[:8000],
                            ingest_channel="saved_search",
                        )
                    )
                    continue
                if "zumper.com" in cand.source_url.lower():
                    jsonld_chunks = [
                        sc.string.strip()
                        for sc in soup.find_all("script", type="application/ld+json")
                        if sc.string
                    ]
                    page_text = soup.get_text(" ", strip=True)[:5500]
                    enriched.append(
                        RawListingInput(
                            source_url=cand.source_url,
                            source_platform="Zumper",
                            raw_text=(
                                f"Structured JSON-LD:\n{' '.join(jsonld_chunks[:3])}\n\n"
                                f"Property Details:\n{page_text}"
                            )[:8000],
                            ingest_channel="saved_search",
                        )
                    )
                    continue
        except Exception as exc:
            logger.debug("Detail fetch skipped for %s: %s", cand.source_url, exc)

        enriched.append(cand)
        if len(enriched) >= max_fetches:
            break

    return enriched


def _pull_gmail_alert_candidates(
    settings: Settings,
    query_filter: Optional[str] = None,
) -> tuple[list[RawListingInput], Optional[str]]:
    """Fetch recent rental alert emails from Gmail IMAP and extract listing payloads."""
    imap_user = settings.gmail_imap_user or settings.smtp_user
    imap_password = settings.gmail_imap_password or settings.smtp_password

    if not settings.gmail_imap_enabled:
        return [], "Gmail IMAP disabled in .env (set GMAIL_IMAP_ENABLED=true to auto-pull Zillow/Apartments.com alerts)"
    if not imap_user or not imap_password:
        return [], "Gmail IMAP credentials missing (set GMAIL_IMAP_PASSWORD or SMTP_PASSWORD)"

    since_date = (
        datetime.now(timezone.utc) - timedelta(days=settings.gmail_search_days_back)
    ).strftime("%d-%b-%Y")
    candidates: list[RawListingInput] = []
    seen_urls: set[str] = set()

    mail = imaplib.IMAP4_SSL(settings.gmail_imap_host)
    try:
        mail.login(imap_user, imap_password)
        mail.select("INBOX")
        criteria = f'(SINCE "{since_date}")'
        status, data = mail.search(None, criteria)
        if status != "OK" or not data or not data[0]:
            return [], "No recent emails in search window"

        msg_ids = data[0].split()[-50:]
        rental_senders = (
            "zillow",
            "hotpads",
            "apartments.com",
            "redfin",
            "trulia",
            "rent.com",
            "realtor",
            "zumper",
            "craigslist",
            "ziprent",
            "facebook",
        )
        filter_terms = (
            [t.strip().lower() for t in query_filter.split("|") if t.strip()]
            if query_filter
            else list(rental_senders)
        )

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

            if not any(term in sender or term in subject.lower() for term in filter_terms):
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
                            raw_text=f"Email Subject: {subject}\n\n{body_text[:4500]}",
                            ingest_channel="gmail",
                        )
                    )
            elif len(body_text.strip()) > 60:
                synthetic_url = f"gmail://message/{msg_id.decode('utf-8', errors='ignore')}"
                candidates.append(
                    RawListingInput(
                        source_url=synthetic_url,
                        source_platform="Gmail Alert",
                        raw_text=f"Email Subject: {subject}\n\n{body_text[:4500]}",
                        ingest_channel="gmail",
                    )
                )
    except Exception as exc:
        return [], f"Gmail IMAP error: {exc}"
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
            candidates.extend(
                _extract_candidates_from_html(content, f"file://{file_path.name}", "WatchFolder")
            )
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
    request: Optional[RefreshPullRequest] = None,
) -> RefreshPullResponse:
    """Execute a Quick Refresh Pull across selected websites & target location/map area.

    - Supports manual pulls (dashboard button, map 'Search This Area', CLI) with NO email spam.
    - Supports scheduled pulls (`trigger_source='scheduled'`) with a cooldown guard
      (default 60 min) and ONE consolidated batch email when new hits are found.
    """
    base_cfg = settings or get_settings()
    req = request or RefreshPullRequest()
    started_at = datetime.now(timezone.utc)

    prefs = get_or_create_preferences(db, base_cfg)
    cfg = apply_preferences_to_settings(base_cfg, prefs)

    # 1. Scheduled Cooldown Guard: skip if manually/automatically refreshed within cooldown window
    if req.trigger_source == "scheduled" and not req.force and prefs.last_refresh_at is not None:
        last_dt = prefs.last_refresh_at
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=timezone.utc)
        elapsed_min = (started_at - last_dt).total_seconds() / 60.0
        if elapsed_min < prefs.schedule_cooldown_minutes:
            reason = (
                f"Skipped scheduled run: already refreshed {elapsed_min:.0f} min ago "
                f"(cooldown: {prefs.schedule_cooldown_minutes} min)."
            )
            return RefreshPullResponse(
                started_at=started_at,
                finished_at=datetime.now(timezone.utc),
                trigger_source=req.trigger_source,
                skipped_reason=reason,
                location_label=prefs.location_query,
            )

    # 2. Resolve checked websites/platforms
    if req.platforms is not None:
        selected_platforms = {p.strip() for p in req.platforms if p.strip()}
    else:
        selected_platforms = set(json.loads(prefs.enabled_platforms_json or "[]"))
    selected_lower = {p.lower() for p in selected_platforms}

    # 3. Resolve target location (map coordinates, explicit city/ZIP, or saved preferences)
    location_label = prefs.location_query
    target_radius = req.radius_miles or prefs.radius_miles
    dynamic_source_dicts: list[dict[str, str]] = []

    if req.center_lat is not None and req.center_lon is not None:
        geo_info = await reverse_geocode_coords(req.center_lat, req.center_lon, settings=cfg)
        location_label = f"{geo_info['label']} ({target_radius:g} mi)"
        dynamic_source_dicts = build_dynamic_location_sources(
            city=geo_info["city"],
            state=geo_info["state"],
            zip_code=geo_info["zip_code"],
            radius_miles=target_radius,
            prefs=prefs,
            selected_platforms=selected_platforms,
        )
    elif req.location_query:
        geo_info = await geocode_location(req.location_query, settings=cfg)
        location_label = f"{geo_info['label']} ({target_radius:g} mi)"
        dynamic_source_dicts = build_dynamic_location_sources(
            city=geo_info["city"],
            state=geo_info["state"],
            zip_code=geo_info["zip_code"],
            radius_miles=target_radius,
            prefs=prefs,
            selected_platforms=selected_platforms,
        )

    # 4. Assemble execution list: dynamic location sources + enabled SavedSearchSources matching checkboxes
    db_sources = db.query(SavedSearchSource).filter(SavedSearchSource.enabled.is_(True)).all()
    filtered_db_sources = [
        s
        for s in db_sources
        if not selected_lower or s.platform.lower() in selected_lower or s.source_type == "watch_folder"
    ]

    # When targeting a custom map area or location query, prefer dynamic sources for built-in
    # platforms while still keeping any custom user-added sources / watch folders / Gmail alerts.
    built_in_platforms = {"craigslist", "zumper", "redfin", "rent.com", "padmapper"}
    run_queue: list[tuple[Optional[SavedSearchSource], str, str, str, str]] = []
    seen_targets: set[str] = set()

    if dynamic_source_dicts:
        for d in dynamic_source_dicts:
            seen_targets.add(d["target"])
            run_queue.append((None, d["name"], d["source_type"], d["target"], d["platform"]))
        for s in filtered_db_sources:
            if s.platform.lower() not in built_in_platforms and s.target not in seen_targets:
                seen_targets.add(s.target)
                run_queue.append((s, s.name, s.source_type, s.target, s.platform))
    else:
        for s in filtered_db_sources:
            seen_targets.add(s.target)
            run_queue.append((s, s.name, s.source_type, s.target, s.platform))

    summaries: list[RefreshSourceSummary] = []
    total_new = 0
    total_dups = 0
    total_applied = 0
    total_alerts = 0
    has_gmail_source = any(item[2] == "gmail_query" for item in run_queue)
    has_default_folder = any(
        item[2] == "watch_folder" and Path(item[3]) == cfg.inbox_path for item in run_queue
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

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    ssl_ctx = build_ssl_context()

    for db_row, src_name, src_type, src_target, src_platform in run_queue:
        if db_row is not None:
            db_row.last_pulled_at = datetime.now(timezone.utc)

        if src_type == "gmail_query":
            cands, note = _pull_gmail_alert_candidates(cfg, query_filter=src_target)
            if db_row is not None:
                db_row.last_status = note or f"Pulled {len(cands)} email candidate(s)"
            summaries.append(
                await _process_candidates(
                    src_name,
                    src_type,
                    cands,
                    detail=note,
                    status="skipped" if note and not cands else "ok",
                )
            )
        elif src_type == "watch_folder":
            cands = _pull_watch_folder_candidates(Path(src_target))
            if db_row is not None:
                db_row.last_status = f"Scanned {len(cands)} file candidate(s)"
            summaries.append(await _process_candidates(src_name, src_type, cands))
        elif src_type in {"search_url", "feed_json"}:
            try:
                async with httpx.AsyncClient(
                    timeout=18.0,
                    headers=headers,
                    follow_redirects=True,
                    verify=ssl_ctx,
                ) as client:
                    resp = await client.get(src_target)
                    if resp.status_code in (202, 401, 403, 429):
                        note = (
                            f"HTTP {resp.status_code} challenge/rate-limit from {src_platform}; "
                            "Gmail Saved-Search Alerts or the Bookmarklet still capture this site."
                        )
                        if db_row is not None:
                            db_row.last_status = note
                        summaries.append(
                            RefreshSourceSummary(
                                source_name=src_name,
                                source_type=src_type,
                                status="blocked",
                                detail=note,
                            )
                        )
                        continue
                    resp.raise_for_status()

                    cands: list[RawListingInput] = []
                    if (
                        src_type == "feed_json"
                        or "application/json" in resp.headers.get("content-type", "")
                    ):
                        payload: Any = resp.json()
                        items = (
                            payload
                            if isinstance(payload, list)
                            else payload.get("listings", [payload])
                        )
                        for idx, item in enumerate(items):
                            if not isinstance(item, dict):
                                continue
                            cands.append(
                                RawListingInput(
                                    source_url=str(
                                        item.get("source_url")
                                        or item.get("url")
                                        or f"{src_target}#item-{idx}"
                                    ),
                                    source_platform=str(
                                        item.get("source_platform") or src_platform
                                    ),
                                    raw_text=str(item.get("raw_text") or json.dumps(item)),
                                    ingest_channel="saved_search",
                                )
                            )
                    else:
                        raw_cands = _extract_candidates_from_html(
                            resp.text, src_target, src_platform
                        )
                        cands = await _enrich_candidates_with_detail_pages(
                            db,
                            client,
                            raw_cands,
                            max_fetches=req.max_listings_per_source or prefs.max_listings_per_source or MAX_DETAIL_FETCHES_PER_SOURCE,
                        )

                if db_row is not None:
                    db_row.last_status = f"Fetched {len(cands)} listing candidate(s)"
                summaries.append(await _process_candidates(src_name, src_type, cands))
            except Exception as exc:
                if db_row is not None:
                    db_row.last_status = f"Error: {exc}"
                summaries.append(
                    RefreshSourceSummary(
                        source_name=src_name,
                        source_type=src_type,
                        status="error",
                        detail=str(exc),
                    )
                )

    if not has_gmail_source and cfg.gmail_imap_enabled and (not selected_lower or "gmail alert" in selected_lower):
        cands, note = _pull_gmail_alert_candidates(cfg)
        summaries.append(
            await _process_candidates("Gmail Saved Search Alerts", "gmail_imap", cands, detail=note)
        )

    if not has_default_folder:
        cands = _pull_watch_folder_candidates(cfg.inbox_path)
        if cands:
            summaries.append(
                await _process_candidates("Local Inbox Folder", "watch_folder", cands)
            )

    # Record last refresh timestamp so scheduled runs respect the 1-hour cooldown
    prefs.last_refresh_at = datetime.now(timezone.utc)
    db.commit()

    sheets_synced = False
    if cfg.auto_sync_sheets and (total_new > 0 or total_dups > 0):
        sheets_synced = sync_listings_to_sheet(db, settings=cfg)

    # Send ONE consolidated batch email ONLY on scheduled runs when new alerts exist
    emails_sent = 0
    if req.trigger_source == "scheduled" and total_alerts > 0:
        if send_consolidated_refresh_email(
            db,
            started_at=started_at,
            location_label=location_label or "South Bay",
            settings=cfg,
        ):
            emails_sent = 1

    finished_at = datetime.now(timezone.utc)
    return RefreshPullResponse(
        started_at=started_at,
        finished_at=finished_at,
        trigger_source=req.trigger_source,
        location_label=location_label,
        sources_checked=len(summaries),
        new_listings=total_new,
        duplicates_merged=total_dups,
        applied_matches_flagged=total_applied,
        alerts_created=total_alerts,
        emails_sent=emails_sent,
        sheets_synced=sheets_synced,
        source_summaries=summaries,
    )
