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
from app.db.models import SilverListing
from app.schemas import ParsedRentalListing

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


def find_duplicate_listing(
    db: Session,
    parsed: ParsedRentalListing,
    source_url: str,
    settings: Optional[Settings] = None,
) -> Tuple[Optional[SilverListing], float, str]:
    """Search SQLite `silver_listings` for an existing entity matching `parsed` or `source_url`.

    Returns `(matched_record, similarity_score, match_reason)`.
    """
    cfg = settings or get_settings()
    candidates = db.query(SilverListing).all()

    # 1. Exact URL match across previously merged source_urls
    normalized_url = source_url.strip().rstrip("/")
    for candidate in candidates:
        try:
            urls = json.loads(candidate.source_urls_json or "[]")
        except json.JSONDecodeError:
            urls = []
        if any(u.strip().rstrip("/") == normalized_url for u in urls):
            return candidate, 100.0, "exact_source_url"

    # 2. Address fuzzy match (with bedroom/city guard to avoid false positives on multi-unit)
    incoming_norm = normalize_address(parsed.address)
    best_match: Optional[SilverListing] = None
    best_score = 0.0
    best_reason = ""

    if incoming_norm:
        for candidate in candidates:
            if not candidate.normalized_address:
                continue

            # Guard: avoid merging 2-bed and 4-bed units at the same apartment complex
            if candidate.bedrooms != parsed.bedrooms:
                continue

            # Guard: if both have ZIP codes and they differ, skip
            if parsed.zip_code and candidate.zip_code and parsed.zip_code != candidate.zip_code:
                continue

            score = calculate_address_similarity(incoming_norm, candidate.normalized_address)
            if score >= cfg.dedup_similarity_threshold and score > best_score:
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
