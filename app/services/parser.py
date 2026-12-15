"""Structured LLM extraction service using Google Gemini (`google-genai` SDK).

Converts messy unstructured rental listing text (Zillow, Redfin, Craigslist,
Zumper, Rent.com, HotPads, Facebook Marketplace, Apartments.com, or email alerts)
into a validated `ParsedRentalListing` Pydantic v2 contract. Includes:
1. Primary Gemini extraction at temperature=0.0 with `response_schema=ParsedRentalListing`.
2. Deterministic concession & move-in deal analyzer (`detect_concession_and_effective_rent`)
   to compute net effective monthly rent (e.g., '1 month free', '6 weeks free',
   '$1,000 off first month') with transparent step-by-step reasoning.
3. Deterministic regex/heuristic fallback parser for offline testing or when
   `GEMINI_API_KEY` is not yet configured.
4. Dog weight-limit parser tailored to Toto (22 lbs).
"""

import logging
import re
from typing import Dict, Optional, Tuple
from urllib.parse import urlparse

from app.config import Settings, get_settings
from app.schemas import HomeType, LaundryType, ParsedRentalListing, ParkingType, RawListingInput
from app.services.ssl_utils import ensure_ca_bundle_env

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

# Word-to-number map for common English promotion phrases ("one month free", etc.)
_WORD_NUMBERS = {
    "one": 1.0,
    "two": 2.0,
    "three": 3.0,
    "half": 0.5,
}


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


def detect_concession_and_effective_rent(
    base_price: float,
    text: str,
    max_budget: float = 4800.0,
) -> Tuple[Optional[str], Optional[float], Optional[str]]:
    """Detect move-in rent concessions and calculate amortized net effective monthly rent.

    Supports common Bay Area apartment specials:
    - 'N month(s) free' / 'one month free' -> base * (lease_months - N) / lease_months
    - 'N week(s) free' -> base * (52 - N) / 52
    - 'half off first month' / '50% off 1st month' -> base * 11.5 / 12
    - '$X off' / '$X move-in credit' / '$X gift card' -> base - (X / 12)
    """
    if not text or base_price <= 0:
        return None, None, None

    # Check if listing states an explicit lease term (e.g. "on a 12-month lease", "13-month lease")
    lease_match = re.search(r"\b(1[2-8])\s*[\-\s]?month\s+lease\b", text, re.IGNORECASE)
    lease_months = int(lease_match.group(1)) if lease_match else 12

    # 1. "N month(s) free" or "one/two month(s) free"
    month_free_match = re.search(
        r"\b(one|two|three|half|\d+(?:\.\d+)?)\s*months?\s+(?:of\s+)?free(?:\s+rent)?\b",
        text,
        re.IGNORECASE,
    )
    if month_free_match:
        token = month_free_match.group(1).lower()
        free_months = _WORD_NUMBERS.get(token) or float(token)
        if 0 < free_months < lease_months:
            effective = round(base_price * (lease_months - free_months) / lease_months, 2)
            savings = round(base_price - effective, 2)
            deal = f"{month_free_match.group(0).strip()} ({lease_months}-mo lease)"
            budget_note = (
                f"Brings monthly cost under your ${max_budget:,.0f}/mo budget!"
                if base_price > max_budget >= effective
                else f"Saves ${savings:,.2f}/mo vs. ${base_price:,.0f}/mo base rent."
            )
            reasoning = (
                f"Listed at ${base_price:,.0f}/mo with '{month_free_match.group(0).strip()}': "
                f"paying {lease_months - free_months:g}/{lease_months} months yields "
                f"${effective:,.2f}/mo net effective rent (-${savings:,.2f}/mo). {budget_note}"
            )
            return deal, effective, reasoning

    # 2. "N weeks free" (e.g., "6 weeks free", "4 weeks free")
    weeks_free_match = re.search(
        r"\b(\d+(?:\.\d+)?)\s*weeks?\s+(?:of\s+)?free(?:\s+rent)?\b",
        text,
        re.IGNORECASE,
    )
    if weeks_free_match:
        free_weeks = float(weeks_free_match.group(1))
        if 0 < free_weeks < 52:
            effective = round(base_price * (52.0 - free_weeks) / 52.0, 2)
            savings = round(base_price - effective, 2)
            deal = f"{weeks_free_match.group(0).strip()}"
            budget_note = (
                f"Brings monthly cost under your ${max_budget:,.0f}/mo budget!"
                if base_price > max_budget >= effective
                else f"Saves ${savings:,.2f}/mo vs. ${base_price:,.0f}/mo base rent."
            )
            reasoning = (
                f"Listed at ${base_price:,.0f}/mo with '{deal}': "
                f"amortizing {free_weeks:g} free weeks across 52 weeks yields "
                f"${effective:,.2f}/mo net effective rent (-${savings:,.2f}/mo). {budget_note}"
            )
            return deal, effective, reasoning

    # 3. "half off first month" or "50% off first month"
    half_match = re.search(
        r"\b(?:half|50%)\s+off\s+(?:the\s+)?(?:1st|first)\s+month\b",
        text,
        re.IGNORECASE,
    )
    if half_match:
        effective = round(base_price * (lease_months - 0.5) / lease_months, 2)
        savings = round(base_price - effective, 2)
        deal = half_match.group(0).strip()
        reasoning = (
            f"Listed at ${base_price:,.0f}/mo with '{deal}': "
            f"amortized over {lease_months} months = ${effective:,.2f}/mo net effective (-${savings:,.2f}/mo)."
        )
        return deal, effective, reasoning

    # 4. "$X off" / "$X move-in bonus" / "$X credit" / "$X look and lease"
    dollar_off_match = re.search(
        r"\$\s*(\d{3,4}(?:,\d{3})?)\s*(?:off|move[\-\s]?in\s+(?:special|credit|bonus)|look\s*(?:&|and)\s*lease|concession|gift\s*card)\b",
        text,
        re.IGNORECASE,
    )
    if dollar_off_match:
        credit = float(dollar_off_match.group(1).replace(",", ""))
        if 100.0 <= credit <= base_price * 4:
            effective = round(max(1.0, base_price - (credit / lease_months)), 2)
            savings = round(base_price - effective, 2)
            deal = dollar_off_match.group(0).strip()
            budget_note = (
                f"Brings net effective rent under your ${max_budget:,.0f}/mo budget!"
                if base_price > max_budget >= effective
                else f"Reduces effective rent by ${savings:,.2f}/mo."
            )
            reasoning = (
                f"Listed at ${base_price:,.0f}/mo with ${credit:,.0f} concession ('{deal}'): "
                f"amortized over {lease_months} months = ${effective:,.2f}/mo net effective. {budget_note}"
            )
            return deal, effective, reasoning

    # 5. Generic special phrase without quantifiable dollar math
    special_match = re.search(
        r"\b(move[\-\s]?in\s+special|look\s*(?:&|and)\s*lease\s+special|rent\s+concession|waived\s+application\s+fee)\b",
        text,
        re.IGNORECASE,
    )
    if special_match:
        return (
            special_match.group(0).strip(),
            None,
            f"Listing mentions '{special_match.group(0).strip()}' — verify exact dollar credit with leasing office.",
        )

    return None, None, None


def build_extraction_prompt(raw_input: RawListingInput, settings: Settings) -> str:
    """Build a focused extraction prompt anchored to Kyle, Cindy & Toto's search."""
    url_parts = extract_address_from_url(raw_input.source_url)
    url_focus_line = ""
    if url_parts.get("address"):
        target_label = ", ".join(
            p for p in (url_parts["address"], url_parts["city"], url_parts["state"], url_parts["zip_code"]) if p
        )
        url_focus_line = (
            f"- IMPORTANT: The Source URL is specifically for the property at '{target_label}'. "
            "Extract ONLY details for THIS exact property and ignore any background search results "
            "or nearby/similar homes that may appear in the raw page text.\n"
        )
    return (
        "You are a precision real-estate data extraction engine for South Bay, California "
        "(San Jose, North San Jose near Micron, Santa Clara, Milpitas, Sunnyvale, Campbell).\n"
        f"The renters have a {settings.toto_weight_lbs:.0f}-lb dog named Toto and a max budget "
        f"of ${settings.max_monthly_rent:,.0f}/month.\n\n"
        "Extract ONLY facts grounded in the listing text below into the exact JSON schema:\n"
        f"{url_focus_line}"
        "- For missing values (e.g., square_feet or street address if omitted), return null.\n"
        "- Inspect promotions/concessions carefully! Look for deals such as '1 month free', "
        "'6 weeks free', '$1,500 off move-in', or 'look & lease special'. Put the deal text in "
        "concession_deal, compute the net effective monthly rent over a 12-month lease in "
        "effective_price_monthly, and write the step-by-step math and budget impact in deal_reasoning.\n"
        "- Carefully inspect pet policy sentences for hidden breed bans, weight caps "
        "(e.g., 'small dogs under 20 lbs'), or 'no pets' clauses. If dogs are allowed with "
        "a fee/deposit, set dogs_allowed=true and capture the limits in dog_restrictions.\n"
        "- Detect whether there is a private fenced yard (has_fenced_yard=true).\n"
        "- Set is_furnished_only=true if the home ONLY comes furnished (including 'Actual Home' / "
        "'Actual Homes', Blueground, Landing, or 'fully furnished' with no unfurnished option). "
        "Set is_furnished_only=false if unfurnished or 'furnished/unfurnished' is offered.\n"
        "- Classify home_type as one of: APARTMENT, TOWNHOUSE, SINGLE_FAMILY, CONDO, DUPLEX, or OTHER.\n"
        "- Classify laundry (IN_UNIT, IN_BUILDING, HOOKUPS, NONE, UNKNOWN) and parking "
        "(GARAGE, DRIVEWAY, DEDICATED_SURFACE, STREET, NONE, UNKNOWN).\n"
        "- Highlight neighborhood safety, walkability, nearby parks, extra utility fees, "
        "or lease red flags in llm_cons_and_red_flags and positives in llm_pros.\n\n"
        f"Source Platform: {raw_input.source_platform}\n"
        f"Source URL: {raw_input.source_url}\n\n"
        f"--- RAW LISTING TEXT ---\n{raw_input.raw_text}"
    )


# Street suffix tokens used when splitting URL slugs into street address vs. city
_URL_STREET_SUFFIXES = {
    "st", "street", "ave", "avenue", "blvd", "boulevard", "dr", "drive",
    "rd", "road", "ln", "lane", "ct", "court", "pl", "place", "way",
    "cir", "circle", "ter", "terrace", "pkwy", "parkway", "loop", "trl", "trail",
}


def extract_address_from_url(source_url: str) -> Dict[str, Optional[str]]:
    """Parse `{address, city, state, zip_code}` from Zillow, Redfin, Zumper, or Rent.com URLs.

    Examples:
    - https://www.zillow.com/homedetails/501-Manhattan-Pl-San-Jose-CA-95136/19706848_zpid/
    - https://www.redfin.com/CA/San-Jose/552-Mill-River-Ln-95134/home/577670
    - https://www.zumper.com/address/99-bassett-st-san-jose-ca-95110-usa
    """
    result: Dict[str, Optional[str]] = {
        "address": None,
        "city": None,
        "state": None,
        "zip_code": None,
    }
    if not source_url:
        return result

    parsed_url = urlparse(source_url.strip())
    host = parsed_url.netloc.lower()
    path = parsed_url.path.strip("/")

    # 1. Redfin: /CA/San-Jose/552-Mill-River-Ln-95134/home/577670
    redfin_match = re.match(
        r"^([A-Z]{2})/([^/]+)/(\d+[^/]+?)-(\d{5})/(?:home|apartment)/",
        path,
        re.IGNORECASE,
    )
    if "redfin.com" in host and redfin_match:
        result["state"] = redfin_match.group(1).upper()
        result["city"] = redfin_match.group(2).replace("-", " ").title()
        result["address"] = redfin_match.group(3).replace("-", " ").title()
        result["zip_code"] = redfin_match.group(4)
        return result

    # 2. Zillow / Zumper / Rent.com slug containing street + city + state + zip
    slug: Optional[str] = None
    zillow_match = re.search(r"homedetails/([^/]+)/", path, re.IGNORECASE)
    zumper_match = re.search(r"address/([^/]+)", path, re.IGNORECASE)
    rent_match = re.search(r"r/([^/]+)", path, re.IGNORECASE)

    if zillow_match:
        slug = zillow_match.group(1)
    elif zumper_match:
        slug = re.sub(r"-usa$", "", zumper_match.group(1), flags=re.IGNORECASE)
    elif "rent.com" in host and rent_match:
        slug = re.sub(r"-\d+$", "", rent_match.group(1))

    if not slug:
        return result

    tokens = [t for t in slug.split("-") if t]
    if len(tokens) < 4 or not tokens[0].isdigit():
        return result

    # Extract trailing 5-digit ZIP and 2-letter state
    if re.fullmatch(r"\d{5}", tokens[-1]):
        result["zip_code"] = tokens.pop()
    if tokens and re.fullmatch(r"[A-Za-z]{2}", tokens[-1]):
        result["state"] = tokens.pop().upper()

    # Split remaining tokens into street address and city using the last street suffix
    split_idx = -1
    for idx, tok in enumerate(tokens):
        if idx >= 1 and tok.lower() in _URL_STREET_SUFFIXES:
            split_idx = idx
    if split_idx != -1 and split_idx < len(tokens) - 1:
        # Include optional unit token right after street suffix (e.g. "Unit-2" / "Apt-B")
        end_addr = split_idx + 1
        if (
            end_addr + 1 < len(tokens)
            and tokens[end_addr].lower() in {"apt", "unit", "ste", "suite"}
        ):
            end_addr += 2
        result["address"] = " ".join(tokens[:end_addr]).title()
        city_tokens = tokens[end_addr:]
        if city_tokens:
            result["city"] = " ".join(city_tokens).title()

    return result


def detect_furnished_only(text: str, title: str = "", source_url: str = "") -> bool:
    """Return True if a listing is furnished-only (including 'Actual Home' / corporate furnished units).

    Returns False if the listing explicitly offers an unfurnished option (e.g., 'furnished/unfurnished').
    """
    combined = f"{title} {text} {source_url}".lower()
    if not combined.strip():
        return False

    # If unfurnished is explicitly available, it is NOT furnished-only
    if re.search(
        r"\b(?:unfurnished|furnished\s*/\s*unfurnished|furnished\s+or\s+unfurnished|optional\s+furnish)",
        combined,
    ):
        return False

    # Corporate / furnished-only providers ("Actual Home", Blueground, Landing, etc.)
    if re.search(
        r"\b(?:actual\s+homes?|blueground|hellolanding|zeus\s+living|furnished\s+finder)\b",
        combined,
    ):
        return True

    # Explicit furnished-only phrasing
    if re.search(
        r"\b(?:furnished\s+only|comes?\s+furnished|fully\s+furnished|executive\s+[\w\s/]{0,20}furnished|"
        r"furnished\s+(?:home|house|condo|apartment|apt|townhome|townhouse|unit|rental))\b",
        combined,
    ):
        return True

    return False


def _enrich_from_url(parsed: ParsedRentalListing, source_url: str) -> ParsedRentalListing:
    """Fill missing or mismatched address/city/state/zip from authoritative property detail URLs."""
    url_parts = extract_address_from_url(source_url)
    url_addr = url_parts.get("address")
    if url_addr:
        url_num_m = re.match(r"^\s*(\d+)\b", url_addr)
        parsed_num_m = re.match(r"^\s*(\d+)\b", parsed.address or "")
        # If the URL explicitly names a street number and parsed.address is missing or picked up
        # a different street number from a background search card, trust the detail URL.
        if not parsed.address or (
            url_num_m and parsed_num_m and url_num_m.group(1) != parsed_num_m.group(1)
        ):
            parsed.address = url_addr
            if url_parts["city"]:
                parsed.city = url_parts["city"]
            if url_parts["state"]:
                parsed.state = url_parts["state"]
            if url_parts["zip_code"]:
                parsed.zip_code = url_parts["zip_code"]
            if parsed_num_m and url_num_m and url_num_m.group(1) != parsed_num_m.group(1):
                parsed.title = f"{url_addr}, {parsed.city or ''}, {parsed.state or 'CA'} {parsed.zip_code or ''}".strip(" ,")
    if not parsed.city and url_parts["city"]:
        parsed.city = url_parts["city"]
    if not parsed.state and url_parts["state"]:
        parsed.state = url_parts["state"]
    if not parsed.zip_code and url_parts["zip_code"]:
        parsed.zip_code = url_parts["zip_code"]
    return parsed


def _enrich_concessions(
    parsed: ParsedRentalListing,
    raw_text: str,
    settings: Settings,
) -> ParsedRentalListing:
    """Ensure concession math and reasoning are populated if deals appear in text."""
    deal, effective, reasoning = detect_concession_and_effective_rent(
        parsed.price_monthly,
        raw_text,
        max_budget=settings.max_monthly_rent,
    )
    if not parsed.concession_deal and deal:
        parsed.concession_deal = deal
    if not parsed.is_furnished_only and detect_furnished_only(raw_text, parsed.title):
        parsed.is_furnished_only = True
    if parsed.effective_price_monthly is None and effective is not None:
        parsed.effective_price_monthly = effective
    if not parsed.deal_reasoning and reasoning:
        parsed.deal_reasoning = reasoning
    elif parsed.concession_deal and not parsed.deal_reasoning and parsed.effective_price_monthly:
        savings = round(parsed.price_monthly - parsed.effective_price_monthly, 2)
        parsed.deal_reasoning = (
            f"Listed ${parsed.price_monthly:,.0f}/mo with '{parsed.concession_deal}' -> "
            f"${parsed.effective_price_monthly:,.2f}/mo net effective (-${savings:,.2f}/mo)."
        )
    return parsed


def _extract_with_gemini(
    raw_input: RawListingInput,
    settings: Settings,
) -> ParsedRentalListing:
    """Call Google Gemini `generate_content` with strict Pydantic JSON schema output."""
    ensure_ca_bundle_env()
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
            response_json_schema=ParsedRentalListing.model_json_schema(),
        ),
    )

    if getattr(response, "parsed", None) is not None:
        if isinstance(response.parsed, ParsedRentalListing):
            parsed = _enrich_from_url(response.parsed, raw_input.source_url)
            return _enrich_concessions(parsed, raw_input.raw_text, settings)
        parsed = ParsedRentalListing.model_validate(response.parsed)
        parsed = _enrich_from_url(parsed, raw_input.source_url)
        return _enrich_concessions(parsed, raw_input.raw_text, settings)

    if not getattr(response, "text", None):
        raise ValueError("Gemini returned an empty response payload")

    parsed = ParsedRentalListing.model_validate_json(response.text)
    parsed = _enrich_from_url(parsed, raw_input.source_url)
    return _enrich_concessions(parsed, raw_input.raw_text, settings)


def fallback_parse_listing(
    raw_input: RawListingInput,
    max_budget: float = 4800.0,
) -> ParsedRentalListing:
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
    bathrooms = float(bath_match.group(1)) if bath_match else 2.0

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

    # Fill missing address/city/state/zip from structured Zillow/Redfin/Zumper/Rent.com URLs
    url_parts = extract_address_from_url(raw_input.source_url)
    address = address or url_parts["address"]
    city = city or url_parts["city"]
    state = state or url_parts["state"]
    zip_code = zip_code or url_parts["zip_code"]

    # 5. Dog policy & restrictions
    no_dogs = bool(
        re.search(r"\b(?:no\s+pets|no\s+dogs|pets\s+not\s+allowed|dogs\s+not\s+allowed)\b", lower)
    )
    dogs_yes = bool(
        re.search(
            r"\b(?:dog[\s\-]?friendly|dogs?\s+(?:allowed|ok|okay|welcome|permitted|are\s+ok)|pet[\s\-]?friendly|pets?\s+(?:allowed|ok|welcome))\b",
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

    # 6. Fenced yard & Furnished-only detection ("Actual Home" / furnished-only)
    has_fenced_yard = bool(
        re.search(r"\b(?:fenced[\s\-]*(?:back)?yard|private\s+fenced\s+yard|enclosed\s+yard)\b", lower)
    )
    is_furnished_only = detect_furnished_only(text, source_url=raw_input.source_url)

    # 7. Laundry
    if re.search(r"\b(?:in[\s\-]?unit\s+(?:washer|laundry)|washer\s*(?:/|and)\s*dryer\s+in\s+unit|w/d\s+in\s+unit)\b", lower):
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

    # 8b. Home type classification (Apartment, Townhouse, Single Family, Condo, Duplex)
    if re.search(r"\b(?:townhome|townhouse|town\s+home|town\s+house)\b", lower):
        home_type = HomeType.TOWNHOUSE
    elif re.search(
        r"\b(?:single[\s\-]?family|sfh|detached\s+home|bungalow|house\s+for\s+rent|private\s+house)\b",
        lower,
    ):
        home_type = HomeType.SINGLE_FAMILY
    elif re.search(r"\b(?:condo|condominium)\b", lower):
        home_type = HomeType.CONDO
    elif re.search(r"\b(?:duplex|triplex|fourplex)\b", lower):
        home_type = HomeType.DUPLEX
    elif re.search(r"\b(?:apartment|apt|apartments|flat|community|leasing\s+office)\b", lower):
        home_type = HomeType.APARTMENT
    else:
        home_type = HomeType.OTHER

    # 9. Concessions & effective rent calculation
    concession_deal, effective_price, deal_reasoning = detect_concession_and_effective_rent(
        price_monthly,
        text,
        max_budget=max_budget,
    )

    # 10. Title & qualitative pros / cons
    first_line = next((line.strip() for line in text.splitlines() if line.strip()), "Rental Listing")
    title = first_line[:110]
    if address and address.lower() not in title.lower():
        title = f"{address} ({bedrooms}bd/{bathrooms:g}ba)"

    pros: list[str] = []
    if concession_deal:
        pros.append(f"Move-in deal: {concession_deal}")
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
    if effective_price and effective_price < price_monthly:
        summary_parts.append(f"Net effective ${effective_price:,.2f}/mo with {concession_deal}.")
    elif pros:
        summary_parts.append("Highlights: " + ", ".join(pros[:3]) + ".")

    return ParsedRentalListing(
        title=title,
        address=address,
        city=city,
        state=state,
        zip_code=zip_code,
        price_monthly=price_monthly,
        concession_deal=concession_deal,
        effective_price_monthly=effective_price,
        deal_reasoning=deal_reasoning,
        bedrooms=bedrooms,
        bathrooms=bathrooms,
        home_type=home_type,
        square_feet=square_feet,
        dogs_allowed=dogs_allowed,
        dog_restrictions=dog_restrictions,
        has_fenced_yard=has_fenced_yard,
        is_furnished_only=is_furnished_only,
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

    return fallback_parse_listing(raw_input, max_budget=cfg.max_monthly_rent), "heuristic_fallback"
