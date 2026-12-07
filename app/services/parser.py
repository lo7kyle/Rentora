"""Structured LLM extraction service using Google Gemini (`google-genai` SDK).

Converts messy unstructured rental listing text (Zillow, HotPads, Facebook
Marketplace, Apartments.com, or email alerts) into a validated `ParsedRentalListing`
Pydantic v2 contract. Includes:
1. Primary Gemini extraction at temperature=0.0 with `response_schema=ParsedRentalListing`.
2. Deterministic regex/heuristic fallback parser for offline testing or when
   `GEMINI_API_KEY` is not yet configured.
3. Dog weight-limit parser tailored to Toto (22 lbs).
"""

import logging
import re
from typing import Optional, Tuple

from app.config import Settings, get_settings
from app.schemas import LaundryType, ParsedRentalListing, ParkingType, RawListingInput

logger = logging.getLogger(__name__)

# Regex patterns that capture explicit weight ceilings such as:
# "dogs under 25 lbs", "max dog weight 20 pounds", "pets up to 15lb", "<= 20 lbs"
WEIGHT_LIMIT_PATTERNS = [
    re.compile(
        r"(?:dogs?|pets?)\s+(?:under|below|up\s+to|max(?:imum)?(?:\s+weight)?|<=?|less\s+than)\s*(\d+(?:\.\d+)?)\s*(?:lbs?|pounds?)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:weight\s+limit|max(?:imum)?\s+weight|pet\s+weight)\s*(?:of|:|is)?\s*(?:under|up\s+to|<=?)?\s*(\d+(?:\.\d+)?)\s*(?:lbs?|pounds?)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:under|up\s+to|max)\s*(\d+(?:\.\d+)?)\s*(?:lbs?|pounds?)\s*(?:dogs?|pets?|only)",
        re.IGNORECASE,
    ),
]


def extract_dog_weight_limit_lbs(
    dog_restrictions: Optional[str],
    raw_text: str = "",
) -> Optional[float]:
    """Inspect restriction notes and raw text for a numeric dog weight ceiling in lbs.

    Returns the tightest (lowest) weight limit found, or `None` if no numeric
    weight limit is mentioned.
    """
    combined = " ".join(part for part in (dog_restrictions or "", raw_text or "") if part)
    if not combined:
        return None

    limits: list[float] = []
    for pattern in WEIGHT_LIMIT_PATTERNS:
        for match in pattern.finditer(combined):
            try:
                lbs = float(match.group(1))
                if 1.0 <= lbs <= 250.0:
                    limits.append(lbs)
            except (TypeError, ValueError):
                continue

    return min(limits) if limits else None


def build_extraction_prompt(raw_input: RawListingInput, settings: Settings) -> str:
    """Build a focused extraction prompt anchored to Kyle, Cindy & Toto's search."""
    return (
        "You are a precision real-estate data extraction engine for South Bay, California "
        "(San Jose, North San Jose near Micron, Santa Clara, Milpitas, Sunnyvale, Campbell).\n"
        f"The renters have a {settings.toto_weight_lbs:.0f}-lb dog named Toto and a max budget "
        f"of ${settings.max_monthly_rent:,.0f}/month.\n\n"
        "Extract ONLY facts grounded in the listing text below into the exact JSON schema:\n"
        "- For missing values (e.g., square_feet or street address if omitted), return null.\n"
        "- Carefully inspect pet policy sentences for hidden breed bans, weight caps "
        "(e.g., 'small dogs under 20 lbs'), or 'no pets' clauses. If dogs are allowed with "
        "a fee/deposit, set dogs_allowed=true and capture the limits in dog_restrictions.\n"
        "- Detect whether there is a private fenced yard (has_fenced_yard=true).\n"
        "- Classify laundry (IN_UNIT, IN_BUILDING, HOOKUPS, NONE, UNKNOWN) and parking "
        "(GARAGE, DRIVEWAY, DEDICATED_SURFACE, STREET, NONE, UNKNOWN).\n"
        "- Highlight neighborhood safety, walkability, nearby parks, extra utility fees, "
        "or lease red flags in llm_cons_and_red_flags and positives in llm_pros.\n\n"
        f"Source Platform: {raw_input.source_platform}\n"
        f"Source URL: {raw_input.source_url}\n\n"
        f"--- RAW LISTING TEXT ---\n{raw_input.raw_text}"
    )


def _extract_with_gemini(
    raw_input: RawListingInput,
    settings: Settings,
) -> ParsedRentalListing:
    """Call Google Gemini `generate_content` with strict Pydantic JSON schema output."""
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=settings.gemini_api_key)
    prompt = build_extraction_prompt(raw_input, settings)

    response = client.models.generate_content(
        model=settings.gemini_model,
        contents=prompt,
        config=types.GenerateContentConfig(
            temperature=0.0,
            response_mime_type="application/json",
            response_schema=ParsedRentalListing,
        ),
    )

    if getattr(response, "parsed", None) is not None:
        if isinstance(response.parsed, ParsedRentalListing):
            return response.parsed
        return ParsedRentalListing.model_validate(response.parsed)

    if not getattr(response, "text", None):
        raise ValueError("Gemini returned an empty response payload")

    return ParsedRentalListing.model_validate_json(response.text)


def fallback_parse_listing(raw_input: RawListingInput) -> ParsedRentalListing:
    """Deterministic heuristic parser used when GEMINI_API_KEY is unset or unavailable.

    While Gemini is the primary extractor for messy natural-language descriptions,
    this rule-based fallback ensures local CLI scripts, unit tests, and offline
    workflows still produce valid `ParsedRentalListing` contracts.
    """
    text = raw_input.raw_text
    lower = text.lower()

    # 1. Price extraction (matches "$4,250/mo", "$3900 per month", "Rent: $3,600")
    price_match = re.search(
        r"\$\s*(\d{1,3}(?:,\d{3})+|\d{3,5})(?:\.\d{1,2})?\s*(?:/\s*(?:mo|month)|per\s+month|monthly)?",
        text,
        re.IGNORECASE,
    )
    price_monthly = float(price_match.group(1).replace(",", "")) if price_match else 3500.0

    # 2. Bedrooms & Bathrooms extraction (e.g. "3 bed / 2 bath", "3bd 2.5ba", "studio")
    bed_match = re.search(r"(\d+)\s*(?:bed(?:room)?s?|bd|br)\b", lower)
    bedrooms = int(bed_match.group(1)) if bed_match else (0 if "studio" in lower else 2)

    bath_match = re.search(r"(\d+(?:\.\d+)?)\+?\s*(?:bath(?:room)?s?|ba)\b", lower)
    bathrooms = float(bath_match.group(1)) if bath_match else 1.0

    # 3. Interior square footage (matches "1,650 sqft", "1750 sq ft")
    sqft_match = re.search(r"\b(\d{1,2},\d{3}|\d{3,5})\s*(?:sq\.?\s*ft\.?|sqft|sf)\b", lower)
    square_feet = int(sqft_match.group(1).replace(",", "")) if sqft_match else None

    # 4. Address, City, State, ZIP
    addr_match = re.search(
        r"\b(\d{2,6}\s+(?:[NSEW]\.?\s+)?[A-Za-z0-9][A-Za-z0-9\s\.\-]{2,40}?\s+"
        r"(?:St|Street|Ave|Avenue|Blvd|Boulevard|Dr|Drive|Rd|Road|Ln|Lane|Ct|Court|Way|Pl|Place|Cir|Circle|Ter|Terrace)\b\.?)",
        text,
        re.IGNORECASE,
    )
    address = addr_match.group(1).strip() if addr_match else None

    city = None
    for known_city in [
        "North San Jose",
        "San Jose",
        "Santa Clara",
        "Milpitas",
        "Sunnyvale",
        "Mountain View",
        "Campbell",
        "Cupertino",
        "Saratoga",
    ]:
        if known_city.lower() in lower:
            city = known_city
            break

    state_match = re.search(r",\s*([A-Z]{2})\b", text)
    state = state_match.group(1) if state_match else ("CA" if city else None)

    zip_match = re.search(r"\b(9\d{4})\b", text) or re.search(r"\b(\d{5})\b", text)
    zip_code = zip_match.group(1) if zip_match else None

    # 5. Dog policy & restrictions
    no_dogs = bool(
        re.search(r"\b(?:no\s+pets|no\s+dogs|pets\s+not\s+allowed|dogs\s+not\s+allowed)\b", lower)
    )
    dogs_yes = bool(
        re.search(
            r"\b(?:dog[\s\-]?friendly|dogs?\s+(?:allowed|ok|okay|welcome|permitted)|pet[\s\-]?friendly|pets?\s+(?:allowed|ok|welcome))\b",
            lower,
        )
    )
    dogs_allowed = dogs_yes and not no_dogs

    dog_restrictions: Optional[str] = None
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
        s_lower = sentence.lower()
        if any(kw in s_lower for kw in ("dog", "pet", "weight", "lbs", "pound", "breed")):
            dog_restrictions = sentence.strip()[:280]
            break

    # 6. Fenced yard
    has_fenced_yard = bool(
        re.search(r"\b(?:fenced[\s\-]*(?:back)?yard|private\s+fenced\s+yard|enclosed\s+yard)\b", lower)
    )

    # 7. Laundry
    if re.search(r"\b(?:in[\s\-]?unit\s+(?:washer|laundry)|washer\s*(?:/|and)\s*dryer\s+in\s+unit)\b", lower):
        laundry = LaundryType.IN_UNIT
    elif re.search(r"\b(?:shared\s+laundry|in[\s\-]?building|community\s+laundry|coin\s+laundry)\b", lower):
        laundry = LaundryType.IN_BUILDING
    elif re.search(r"\bhook[\s\-]?ups?\b", lower):
        laundry = LaundryType.HOOKUPS
    elif re.search(r"\bno\s+laundry\b", lower):
        laundry = LaundryType.NONE
    else:
        laundry = LaundryType.UNKNOWN

    # 8. Parking
    if re.search(r"\b(?:attached\s+garage|2[\s\-]?car\s+garage|1[\s\-]?car\s+garage|private\s+garage|garage)\b", lower):
        parking = ParkingType.GARAGE
    elif re.search(r"\b(?:private\s+driveway|driveway)\b", lower):
        parking = ParkingType.DRIVEWAY
    elif re.search(r"\b(?:assigned\s+parking|dedicated\s+spot|carport|covered\s+parking)\b", lower):
        parking = ParkingType.DEDICATED_SURFACE
    elif re.search(r"\bstreet\s+parking\b", lower):
        parking = ParkingType.STREET
    elif re.search(r"\bno\s+parking\b", lower):
        parking = ParkingType.NONE
    else:
        parking = ParkingType.UNKNOWN

    # 9. Title & qualitative pros / cons
    first_line = next((line.strip() for line in text.splitlines() if line.strip()), "Rental Listing")
    title = first_line[:110]
    if address and address.lower() not in title.lower():
        title = f"{address} ({bedrooms}bd/{bathrooms:g}ba)"

    pros: list[str] = []
    if dogs_allowed:
        pros.append("Dogs allowed")
    if has_fenced_yard:
        pros.append("Private fenced yard")
    if laundry == LaundryType.IN_UNIT:
        pros.append("In-unit washer/dryer")
    if parking in (ParkingType.GARAGE, ParkingType.DRIVEWAY):
        pros.append(f"Dedicated {parking.value.lower()} parking")
    if any(kw in lower for kw in ("park", "trail", "walkable", "greenbelt")):
        pros.append("Walkable / park access mentioned")

    cons: list[str] = []
    if no_dogs or not dogs_allowed:
        cons.append("Dogs not explicitly permitted")
    if dog_restrictions and extract_dog_weight_limit_lbs(dog_restrictions, text) is not None:
        cons.append(f"Pet weight/policy note: {dog_restrictions}")
    if "tenant pays all utilities" in lower or "utilities not included" in lower:
        cons.append("Tenant pays utilities")
    if parking == ParkingType.STREET:
        cons.append("Street parking only")

    summary_parts = [
        f"{bedrooms} bed / {bathrooms:g} bath rental in {city or 'South Bay'} at ${price_monthly:,.0f}/mo.",
    ]
    if pros:
        summary_parts.append("Highlights: " + ", ".join(pros[:3]) + ".")
    else:
        summary_parts.append("Extracted via local heuristic parser (set GEMINI_API_KEY for full AI summary).")

    return ParsedRentalListing(
        title=title,
        address=address,
        city=city,
        state=state,
        zip_code=zip_code,
        price_monthly=price_monthly,
        bedrooms=bedrooms,
        bathrooms=bathrooms,
        square_feet=square_feet,
        dogs_allowed=dogs_allowed,
        dog_restrictions=dog_restrictions,
        has_fenced_yard=has_fenced_yard,
        laundry=laundry,
        parking=parking,
        llm_summary=" ".join(summary_parts),
        llm_pros=pros,
        llm_cons_and_red_flags=cons,
    )


def parse_listing(
    raw_input: RawListingInput,
    settings: Optional[Settings] = None,
    allow_fallback: bool = True,
) -> Tuple[ParsedRentalListing, str]:
    """Parse raw listing text into `ParsedRentalListing`.

    Returns `(parsed_listing, parser_mode)` where `parser_mode` is `'gemini'`
    or `'heuristic_fallback'`.
    """
    cfg = settings or get_settings()

    if cfg.gemini_api_key:
        try:
            parsed = _extract_with_gemini(raw_input, cfg)
            return parsed, "gemini"
        except Exception as exc:
            logger.warning("Gemini extraction failed (%s); allow_fallback=%s", exc, allow_fallback)
            if not allow_fallback:
                raise

    return fallback_parse_listing(raw_input), "heuristic_fallback"
