"""Multi-layer Rental Scam Screening Engine ("Scam Shield").

Protects Kyle & Cindy from Craigslist / classifieds rental scams by combining:
1. South Bay market-rate floor checks (too-good-to-be-true rent & impossible $/sqft).
2. Spam-filter evasion & obfuscation detection (e.g., `+beautiful&3-bedrm+`, typos,
   ALL-CAPS generic titles like `FAIRLY RENTAL` / `AFFORDABLE RENTAL`).
3. Classic payment, absentee-owner, and illegal California application-fee (> $75) red flags.
4. Bot-scraped MLS truncation & missing-street-address checks on unverified classifieds.
5. Cross-database clone & conflicting phone-number detection (multiple ads sharing the
   same description/address with different phone numbers or URLs).

Risk tiers:
- HIGH (`scam_risk_score >= 55`): Hard-rejected (`is_eligible = False`, `score = 0`).
- MEDIUM (`30 <= scam_risk_score < 55`): `-20` score penalty + prominent caution badge.
- LOW (`< 30`): No penalty.
"""

from difflib import SequenceMatcher
import re
from typing import Optional

from sqlalchemy.orm import Session

from app.schemas import HomeType, ParsedRentalListing

# Platforms that generally pull from verified MLS / property management feeds
VERIFIED_PLATFORMS = {
    "redfin",
    "zillow",
    "zumper",
    "rent.com",
    "apartments.com",
    "ziprent",
    "padmapper",
    "hotpads",
    "trulia",
}

UNVERIFIED_CLASSIFIED_PLATFORMS = {
    "craigslist",
    "fb marketplace",
    "facebook",
    "web",
    "watchfolder",
}

# Classic scam phrases (payment scams, absentee landlord stories, off-platform lures)
_HARD_SCAM_PHRASES = (
    "wire transfer",
    "western union",
    "moneygram",
    "zelle deposit",
    "cashapp",
    "cash app",
    "venmo deposit",
    "gift card",
    "bitcoin",
    "crypto",
    "send deposit before",
    "deposit before viewing",
    "mail the keys",
    "fedex the keys",
    "ups the keys",
    "out of state",
    "missionary",
    "drive by and look through the window",
    "look through the windows",
)

_GENERIC_SCAM_TITLES = (
    "fairly rental",
    "affordable rental",
    "affordable family home for rent",
    "cheap house for rent",
    "nice home for rent",
    "good rental",
)

# Regex for US phone numbers (standard & lightly obfuscated)
_PHONE_REGEX = re.compile(
    r"(?<!\d)(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)"
)
_OBFUSCATED_PHONE_REGEX = re.compile(
    r"\b(?:4o8|65o|51o|408|650|510)[\s.\-]*(?:zero|one|two|three|four|five|six|seven|eight|nine|[o0-9]){3,}",
    re.IGNORECASE,
)

# Application fee detector (CA statutory cap is ~$62/adult; >$75 is a major scam red flag)
_APP_FEE_REGEX = re.compile(
    r"application\s+fee[^$\n]{0,30}\$\s*(\d{2,4})",
    re.IGNORECASE,
)

# Spam-filter evasion symbols glued directly onto words (e.g. "+beautiful&3-bedrm+, 2-bath+&")
_SPAM_SYMBOL_TITLE_REGEX = re.compile(
    r"(?:[+&*~^][a-z0-9]|[a-z0-9][+&*~^]{1,2}(?:\s|,|$))",
    re.IGNORECASE,
)

# Trailing prepositions / articles / cut-off words typical of bot-scraped truncated MLS copy
_TRUNCATED_ENDING_REGEX = re.compile(
    r"\b(?:with|and|or|the|a|an|of|to|in|for|has|have|is|are|was|re|avai|featuring|including|offers)\s*$",
    re.IGNORECASE,
)


def extract_phone_numbers(text: str) -> set[str]:
    """Extract normalized 10-digit US phone numbers from raw listing text."""
    phones: set[str] = set()
    for match in _PHONE_REGEX.findall(text or ""):
        digits = re.sub(r"\D", "", match)
        if len(digits) == 11 and digits.startswith("1"):
            digits = digits[1:]
        if len(digits) == 10:
            phones.add(digits)
    return phones


def _extract_description_body(raw_text: str) -> str:
    """Pull just the description body from structured Craigslist/scraped Bronze text."""
    if not raw_text:
        return ""
    body = raw_text
    if "Description:" in body:
        body = body.split("Description:", 1)[1]
    if "Summary Context:" in body:
        body = body.split("Summary Context:", 1)[0]
    body = re.sub(r"QR Code Link to This Post", "", body, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", body).strip()


def assess_scam_risk(
    parsed: ParsedRentalListing,
    raw_text: str = "",
    source_platforms: Optional[list[str]] = None,
    db: Optional[Session] = None,
    exclude_listing_id: Optional[int] = None,
) -> tuple[int, str, list[str]]:
    """Evaluate a listing for rental scam signals.

    Returns `(scam_risk_score, scam_risk_level, scam_flags)` where:
    - `scam_risk_score` is clamped to `0..100`
    - `scam_risk_level` is `"HIGH"` (>= 55), `"MEDIUM"` (30..54), or `"LOW"` (< 30)
    - `scam_flags` is a list of human-readable reasons explaining the risk score
    """
    platforms_lower = {p.strip().lower() for p in (source_platforms or []) if p}
    is_verified_feed = bool(platforms_lower & VERIFIED_PLATFORMS)
    is_classified = bool(platforms_lower & UNVERIFIED_CLASSIFIED_PLATFORMS) and not is_verified_feed

    risk = 0
    flags: list[str] = []
    combined_lower = f"{parsed.title}\n{parsed.llm_summary}\n{raw_text}".lower()
    title_raw = parsed.title or ""
    title_lower = title_raw.lower()
    desc_body = _extract_description_body(raw_text)

    # Extract raw Craigslist title if present (Gemini often cleans up spam symbols in parsed.title)
    raw_title_match = re.search(r"^Title:\s*(.+)$", raw_text or "", re.MULTILINE)
    raw_title = raw_title_match.group(1).strip() if raw_title_match else title_raw

    # 1. Classic hard scam language (payment scams, absentee landlord stories)
    for phrase in _HARD_SCAM_PHRASES:
        if phrase in combined_lower:
            risk += 55
            flags.append(f"Scam payment/absentee red flag: '{phrase}'")
            break

    # 2. Excessive / illegal California application fee (> $75/adult)
    fee_match = _APP_FEE_REGEX.search(raw_text or "")
    if fee_match:
        fee_val = int(fee_match.group(1))
        if fee_val > 75:
            risk += 45
            flags.append(f"Excessive application fee (${fee_val}/adult — CA legal cap is ~$62)")

    # 3. Obfuscated phone number
    if _OBFUSCATED_PHONE_REGEX.search(raw_text or ""):
        risk += 35
        flags.append("Obfuscated phone number designed to evade spam filters")

    # 4. Spam-filter evasion symbols in title (e.g., `+beautiful&3-bedrm+, 2-bath+&`)
    if _SPAM_SYMBOL_TITLE_REGEX.search(raw_title) and ("+" in raw_title or "&" in raw_title):
        # Ignore normal "W/D" or "2+bd" or "Bed & Bath" with spaces around &
        stripped_normal = re.sub(r"\s&\s", " ", raw_title)
        stripped_normal = re.sub(r"\d\+", "", stripped_normal)
        if _SPAM_SYMBOL_TITLE_REGEX.search(stripped_normal):
            risk += 40
            flags.append("Spam-filter evasion symbols in title (classic scammer fingerprint)")

    # 5. Generic / broken-English scam titles (e.g. "FAIRLY RENTAL", "AFFORDABLE RENTAL")
    if any(g in title_lower or g in raw_title.lower() for g in _GENERIC_SCAM_TITLES):
        risk += 30
        flags.append("Generic/suspicious scammer title wording")

    # 6. Too-Good-To-Be-True South Bay Market Pricing
    rent = float(parsed.price_monthly)
    is_house_or_th = parsed.home_type in (HomeType.SINGLE_FAMILY, HomeType.TOWNHOUSE)
    if is_house_or_th:
        if parsed.bedrooms >= 3:
            if rent < 3400:
                risk += 45 if is_classified else 25
                flags.append(f"Too-good-to-be-true price (${rent:,.0f}/mo for 3+bd South Bay house/TH)")
            elif rent < 3850 and is_classified:
                risk += 25
                flags.append(f"Suspiciously below-market South Bay 3+bd house rent (${rent:,.0f}/mo)")
        elif parsed.bedrooms == 2:
            if rent < 2950:
                risk += 40 if is_classified else 20
                flags.append(f"Too-good-to-be-true price (${rent:,.0f}/mo for 2bd South Bay house/TH)")
            elif rent < 3300 and is_classified:
                risk += 20
                flags.append(f"Below-market South Bay 2bd house/TH rent (${rent:,.0f}/mo)")
    else:
        if parsed.bedrooms >= 3 and rent < 2900:
            risk += 35 if is_classified else 15
            flags.append(f"Suspiciously low rent (${rent:,.0f}/mo for 3+bd in South Bay)")
        elif parsed.bedrooms >= 2 and rent < 2450:
            risk += 35 if is_classified else 15
            flags.append(f"Suspiciously low rent (${rent:,.0f}/mo for 2bd in South Bay)")

    # 7. Impossible $/sqft (e.g. lot size 6,060 sqft pasted as interior sqft for $3,850 -> $0.64/sqft)
    if parsed.square_feet and parsed.square_feet > 0:
        ppsf = rent / parsed.square_feet
        if ppsf < 1.50 and parsed.square_feet >= 2500:
            risk += 35
            flags.append(
                f"Impossible South Bay $/sqft (${ppsf:.2f}/sqft for {parsed.square_feet:,} sqft — likely scraped lot size)"
            )

    # 8. Unverified classifieds (Craigslist / FB) missing street address + truncated/thin copy
    if is_classified:
        if not parsed.address or len(parsed.address.strip()) < 5:
            risk += 25 if is_house_or_th else 15
            flags.append("No street address listed on classifieds post (cannot verify real rental)")

        if desc_body:
            if len(desc_body) < 60:
                risk += 25
                flags.append("Suspiciously short/vague listing description")
            elif _TRUNCATED_ENDING_REGEX.search(desc_body) and not desc_body.endswith((".", "!", "?")):
                risk += 30
                flags.append("Description cuts off mid-sentence (bot-scraped MLS scam pattern)")

    # 9. Cross-database clone & conflicting phone number check
    if db is not None and is_classified:
        from app.db.models import BronzePayload, SilverListing

        my_phones = extract_phone_numbers(raw_text)
        my_desc_sample = desc_body[:350].lower()

        # Check recent classifieds rows in SQLite for cloned copy or conflicting phone numbers
        other_rows = (
            db.query(SilverListing)
            .filter(SilverListing.source_platforms_json.ilike("%Craigslist%"))
            .all()
        )
        other_ids = [r.id for r in other_rows if r.id != exclude_listing_id]
        if other_ids and (len(my_desc_sample) >= 80 or my_phones):
            bronze_rows = (
                db.query(BronzePayload)
                .filter(BronzePayload.listing_id.in_(other_ids))
                .all()
            )
            bronze_by_listing: dict[int, str] = {}
            for br in bronze_rows:
                if br.listing_id is not None and br.listing_id not in bronze_by_listing:
                    bronze_by_listing[br.listing_id] = br.raw_text or ""

            for other in other_rows:
                if other.id == exclude_listing_id:
                    continue
                other_raw = bronze_by_listing.get(other.id, "")
                other_desc = _extract_description_body(other_raw)[:350].lower()
                if len(my_desc_sample) >= 80 and len(other_desc) >= 80:
                    sim = SequenceMatcher(None, my_desc_sample, other_desc).ratio()
                    if sim >= 0.80:
                        other_phones = extract_phone_numbers(other_raw)
                        if my_phones and other_phones and not (my_phones & other_phones):
                            risk += 55
                            flags.append(
                                f"Cloned ad with conflicting phone number (matches Listing #{other.id})"
                            )
                        else:
                            risk += 45
                            flags.append(
                                f"Cloned description posted across multiple Craigslist ads (matches Listing #{other.id})"
                            )
                        break

    # Verified MLS/brokerage feed discount (prevents false positives on legitimate Redfin/Zillow/Zumper deals)
    if is_verified_feed and risk > 0 and not any("Scam payment" in f for f in flags):
        risk = max(0, risk - 25)

    risk = max(0, min(100, risk))
    if risk >= 55:
        level = "HIGH"
    elif risk >= 30:
        level = "MEDIUM"
    else:
        level = "LOW"

    return risk, level, flags
