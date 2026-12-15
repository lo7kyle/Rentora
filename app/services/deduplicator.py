"""Entity resolution & cross-platform deduplication engine.

Handles address variance across Zillow, HotPads, Facebook Marketplace, and
Apartments.com (for example: '123 North Main Street, Apt 2' vs '123 N. Main St.')
using deterministic canonicalization paired with `rapidfuzz` token-set similarity.
"""

import json
import re
from typing import Optional, Tuple

from rapidfuzz import fuzz
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db.models import BronzePayload, NotificationLog, SilverListing
from app.schemas import ParsedRentalListing
from app.services.geo import haversine_miles

# Standard USPS street suffix & directional normalization table
_ABBREVIATION_MAP = {
    "north": "n",
    "south": "s",
    "east": "e",
    "west": "w",
    "northeast": "ne",
    "northwest": "nw",
    "southeast": "se",
    "southwest": "sw",
    "street": "st",
    "str": "st",
    "avenue": "ave",
    "av": "ave",
    "boulevard": "blvd",
    "drive": "dr",
    "road": "rd",
    "lane": "ln",
    "court": "ct",
    "circle": "cir",
    "place": "pl",
    "terrace": "ter",
    "parkway": "pkwy",
    "highway": "hwy",
    "apartment": "apt",
    "suite": "ste",
    "unit": "apt",
}


def normalize_address(address: Optional[str]) -> str:
    """Canonicalize a street address for reliable fuzzy entity resolution."""
    if not address:
        return ""

    # Lowercase and normalize unit markers / punctuation without duplicating "apt"
    cleaned = address.lower()
    cleaned = re.sub(r"(?:\b(?:apt|apartment|unit|suite|ste)\.?\s*)?#\s*", " apt ", cleaned)
    cleaned = re.sub(r"[^a-z0-9\s]", " ", cleaned)
    tokens = [t for t in cleaned.split() if t]

    normalized_tokens: list[str] = []
    for tok in tokens:
        mapped = _ABBREVIATION_MAP.get(tok, tok)
        if mapped == "apt" and normalized_tokens and normalized_tokens[-1] == "apt":
            continue
        normalized_tokens.append(mapped)
    return " ".join(normalized_tokens)


def strip_unit_from_normalized(norm_address: str) -> str:
    """Remove trailing apartment/unit qualifiers so building-level matches compare cleanly."""
    return re.sub(r"\b(?:apt|ste)\s+[a-z0-9\-]+\b", "", norm_address).strip()


def build_canonical_key(parsed: ParsedRentalListing) -> str:
    """Generate a composite canonical match key (address/city + zip + beds + baths)."""
    norm_addr = normalize_address(parsed.address)
    base = norm_addr if norm_addr else normalize_address(parsed.title)
    zip_part = parsed.zip_code or normalize_address(parsed.city) or "southbay"
    return f"{base}|{zip_part}|{parsed.bedrooms}b|{parsed.bathrooms:g}ba"


def calculate_address_similarity(address_a: str, address_b: str) -> float:
    """Return 0-100 similarity score between two addresses after canonical normalization."""
    norm_a = normalize_address(address_a)
    norm_b = normalize_address(address_b)
    if not norm_a or not norm_b:
        return 0.0

    # Combine token_set_ratio (handles omitted directionals/unit suffixes) and full ratio
    base_a = strip_unit_from_normalized(norm_a)
    base_b = strip_unit_from_normalized(norm_b)
    token_set = fuzz.token_set_ratio(base_a, base_b)
    token_sort = fuzz.token_sort_ratio(norm_a, norm_b)
    return round(max(token_set, token_sort), 2)


def extract_unit_token(norm_address: str) -> Optional[str]:
    """Return normalized unit identifier (e.g. '2b') if explicitly present, else None."""
    match = re.search(r"\b(?:apt|ste)\s+([a-z0-9\-]+)\b", norm_address)
    return match.group(1) if match else None


def find_duplicate_listing(
    db: Session,
    parsed: ParsedRentalListing,
    source_url: str,
    settings: Optional[Settings] = None,
    source_platform: Optional[str] = None,
) -> Tuple[Optional[SilverListing], float, str]:
    """Search SQLite `silver_listings` for an existing entity matching `parsed` or `source_url`.

    Deduplication rules:
    1. Exact `source_url` match -> always merge.
    2. Same/fuzzy normalized street address (>= threshold):
       - Different ZIP codes -> never merge.
       - Both have explicit unit numbers and they differ (e.g., Apt 101 vs Apt 204) -> never merge.
       - Same platform AND different bedroom count AND different rent (>$100 apart) -> keep separate
         (distinct floorplans listed by the same complex on the same platform).
       - Otherwise (same bedrooms, OR cross-platform listing for the same property/building,
         OR same rent at same address) -> merge into one master entity!

    Returns `(matched_record, similarity_score, match_reason)`.
    """
    cfg = settings or get_settings()
    candidates = db.query(SilverListing).all()

    # 1. Exact URL match across previously merged source_urls
    # Guard: if both incoming and existing have explicit street numbers that disagree
    # (e.g. a previous modal scrape accidentally attached a URL to the wrong property),
    # do not blindly merge them.
    normalized_url = source_url.strip().rstrip("/")
    incoming_num_m = re.match(r"^\s*(\d+)\b", parsed.address or "")
    for candidate in candidates:
        try:
            urls = json.loads(candidate.source_urls_json or "[]")
        except json.JSONDecodeError:
            urls = []
        if any(u.strip().rstrip("/") == normalized_url for u in urls):
            cand_num_m = re.match(r"^\s*(\d+)\b", candidate.address or "")
            if incoming_num_m and cand_num_m and incoming_num_m.group(1) != cand_num_m.group(1):
                continue
            return candidate, 100.0, "exact_source_url"

    # 2. Address fuzzy match
    incoming_norm = normalize_address(parsed.address)
    incoming_unit = extract_unit_token(incoming_norm) if incoming_norm else None
    incoming_plat = (source_platform or "").strip().lower()
    best_match: Optional[SilverListing] = None
    best_score = 0.0
    best_reason = ""

    if incoming_norm:
        for candidate in candidates:
            if not candidate.normalized_address:
                continue

            # Guard: if both have ZIP codes and they differ, skip
            if parsed.zip_code and candidate.zip_code and parsed.zip_code != candidate.zip_code:
                continue

            # Guard: distinct explicit unit numbers at same street address stay separate
            cand_unit = extract_unit_token(candidate.normalized_address)
            if incoming_unit and cand_unit and incoming_unit != cand_unit:
                continue

            score = calculate_address_similarity(incoming_norm, candidate.normalized_address)
            if score < cfg.dedup_similarity_threshold:
                continue

            # Bedroom guard: only keep different-bedroom listings separate when they are
            # distinct floorplans on the SAME platform with meaningfully different prices.
            if candidate.bedrooms != parsed.bedrooms:
                try:
                    cand_platforms = {
                        p.strip().lower()
                        for p in json.loads(candidate.source_platforms_json or "[]")
                    }
                except json.JSONDecodeError:
                    cand_platforms = set()
                same_platform = (not incoming_plat) or (incoming_plat in cand_platforms)
                price_diff = abs(candidate.price_monthly - parsed.price_monthly)
                if same_platform and price_diff > 100.0:
                    continue

            if score > best_score:
                best_match = candidate
                best_score = score
                best_reason = f"fuzzy_address ({score:.1f}%)"

        if best_match is not None:
            return best_match, best_score, best_reason

    # 3. Fallback when street number is omitted (common on Facebook Marketplace):
    # Match same city + exact beds + baths + sqft + very close title
    for candidate in candidates:
        same_city = (
            parsed.city
            and candidate.city
            and parsed.city.strip().lower() == candidate.city.strip().lower()
        )
        same_layout = (
            candidate.bedrooms == parsed.bedrooms
            and abs(candidate.bathrooms - parsed.bathrooms) < 0.01
        )
        same_sqft = (
            parsed.square_feet is not None
            and candidate.square_feet is not None
            and candidate.square_feet == parsed.square_feet
        )
        if same_city and same_layout and same_sqft:
            title_sim = fuzz.token_set_ratio(
                normalize_address(parsed.title),
                normalize_address(candidate.title),
            )
            if title_sim >= cfg.dedup_similarity_threshold:
                return candidate, float(title_sim), f"city_layout_sqft_title ({title_sim:.1f}%)"

    return None, 0.0, ""


def deduplicate_existing_listings(
    db: Session,
    settings: Optional[Settings] = None,
) -> int:
    """Merge any existing cross-platform duplicate rows already stored in `silver_listings`.

    Preserves the higher-scoring/eligible or user-tracked (APPLIED/TOURED) row as master,
    combines source URLs, platforms, price histories, notes, and repoints Bronze/Notification FKs.
    Returns the number of duplicate rows merged and removed.
    """
    cfg = settings or get_settings()
    rows = (
        db.query(SilverListing)
        .order_by(
            SilverListing.is_eligible.desc(),
            SilverListing.score.desc(),
            SilverListing.id.asc(),
        )
        .all()
    )

    kept: list[SilverListing] = []
    merged_count = 0

    for row in rows:
        norm_addr = row.normalized_address or normalize_address(row.address)
        row_unit = extract_unit_token(norm_addr) if norm_addr else None
        row_platforms = {
            p.strip().lower() for p in json.loads(row.source_platforms_json or "[]")
        }
        row_walk = json.loads(row.walkability_json or "{}")
        row_lat, row_lon = row_walk.get("latitude"), row_walk.get("longitude")
        row_exact_geo = row_walk.get("lookup_source") in {"arcgis", "openstreetmap"}

        master: Optional[SilverListing] = None
        for cand in kept:
            cand_addr = cand.normalized_address or normalize_address(cand.address)
            if row.zip_code and cand.zip_code and row.zip_code != cand.zip_code:
                continue
            cand_unit = extract_unit_token(cand_addr) if cand_addr else None
            if row_unit and cand_unit and row_unit != cand_unit:
                continue

            matched = False
            if norm_addr and cand_addr:
                sim = calculate_address_similarity(norm_addr, cand_addr)
                if sim >= cfg.dedup_similarity_threshold:
                    matched = True

            # GPS proximity fallback (~40m) for same property when one listing omits/alters street format
            if not matched and row_exact_geo and row_lat is not None and row_lon is not None:
                cand_walk = json.loads(cand.walkability_json or "{}")
                c_lat, c_lon = cand_walk.get("latitude"), cand_walk.get("longitude")
                if (
                    cand_walk.get("lookup_source") in {"arcgis", "openstreetmap"}
                    and c_lat is not None
                    and c_lon is not None
                    and haversine_miles(float(row_lat), float(row_lon), float(c_lat), float(c_lon)) <= 0.025
                    and abs(cand.price_monthly - row.price_monthly) <= 150.0
                ):
                    matched = True

            if not matched:
                continue

            if cand.bedrooms != row.bedrooms:
                cand_platforms = {
                    p.strip().lower() for p in json.loads(cand.source_platforms_json or "[]")
                }
                same_platform = bool(row_platforms & cand_platforms) and (
                    row_platforms == cand_platforms
                )
                price_diff = abs(cand.price_monthly - row.price_monthly)
                if same_platform and price_diff > 100.0:
                    continue

            master = cand
            break

        if master is None:
            kept.append(row)
            continue

        # Merge `row` into `master`
        m_urls = json.loads(master.source_urls_json or "[]")
        for u in json.loads(row.source_urls_json or "[]"):
            if u not in m_urls:
                m_urls.append(u)
        master.source_urls_json = json.dumps(m_urls)

        m_plats = json.loads(master.source_platforms_json or "[]")
        for p in json.loads(row.source_platforms_json or "[]"):
            if p not in m_plats:
                m_plats.append(p)
        master.source_platforms_json = json.dumps(m_plats)

        m_hist = json.loads(master.price_history_json or "[]")
        m_hist.extend(json.loads(row.price_history_json or "[]"))
        master.price_history_json = json.dumps(m_hist)

        # Preserve richer attributes & application tracking
        master.bedrooms = max(master.bedrooms, row.bedrooms)
        master.bathrooms = max(master.bathrooms, row.bathrooms)
        master.square_feet = master.square_feet or row.square_feet
        master.concession_deal = master.concession_deal or row.concession_deal
        master.effective_price_monthly = master.effective_price_monthly or row.effective_price_monthly
        master.deal_reasoning = master.deal_reasoning or row.deal_reasoning
        if master.application_status == "NEW" and row.application_status != "NEW":
            master.application_status = row.application_status
            master.applied_at = master.applied_at or row.applied_at
        if row.user_notes and row.user_notes not in (master.user_notes or ""):
            master.user_notes = f"{master.user_notes} | {row.user_notes}".strip(" |")

        # Re-point Bronze & Notification foreign keys before deleting duplicate row
        db.query(BronzePayload).filter(BronzePayload.listing_id == row.id).update(
            {BronzePayload.listing_id: master.id}
        )
        db.query(NotificationLog).filter(NotificationLog.listing_id == row.id).update(
            {NotificationLog.listing_id: master.id}
        )
        db.delete(row)
        merged_count += 1

    if merged_count:
        db.commit()
    return merged_count
