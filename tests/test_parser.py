"""Unit tests for Gemini structured extraction, fallback parser, and Toto weight detection."""

from types import SimpleNamespace

from app.config import Settings
from app.schemas import LaundryType, ParkingType, ParsedRentalListing, RawListingInput
from app.services import parser as parser_module
from app.services.parser import (
    detect_furnished_only,
    extract_address_from_url,
    extract_dog_weight_limit_lbs,
    fallback_parse_listing,
    parse_listing,
)


def test_extract_dog_weight_limit_lbs_detects_caps() -> None:
    assert extract_dog_weight_limit_lbs("Small dogs under 25 lbs allowed") == 25.0
    assert extract_dog_weight_limit_lbs(None, "Pets ok, max weight 20 pounds.") == 20.0
    assert extract_dog_weight_limit_lbs("Dogs welcome with $300 deposit") is None


def test_fallback_parser_extracts_south_bay_listing_facts() -> None:
    raw = RawListingInput(
        source_url="https://www.zillow.com/homedetails/sample",
        source_platform="Zillow",
        raw_text=(
            "Spacious North San Jose townhome at 2850 N First St, San Jose, CA 95134. "
            "3 bed / 2.5 bath, 1,650 sqft for $4,250/mo. "
            "Dog-friendly! Private fenced backyard for your pup, 2-car attached garage, "
            "and in-unit washer/dryer. Quiet walkable neighborhood near creek trail."
        ),
    )

    parsed = fallback_parse_listing(raw)

    assert parsed.city == "North San Jose"
    assert parsed.state == "CA"
    assert parsed.zip_code == "95134"
    assert parsed.price_monthly == 4250.0
    assert parsed.bedrooms == 3
    assert parsed.bathrooms == 2.5
    assert parsed.square_feet == 1650
    assert parsed.square_feet == 1650
    assert parsed.dogs_allowed is True
    assert parsed.has_fenced_yard is True
    assert parsed.laundry is LaundryType.IN_UNIT
    assert parsed.parking is ParkingType.GARAGE


def test_parse_listing_uses_gemini_when_api_key_present(monkeypatch) -> None:
    expected = ParsedRentalListing(
        title="Sunny Santa Clara Home",
        address="1500 Homestead Rd",
        city="Santa Clara",
        state="CA",
        zip_code="95050",
        price_monthly=4100.0,
        bedrooms=3,
        bathrooms=2.0,
        square_feet=1500,
        dogs_allowed=True,
        dog_restrictions="Dogs up to 35 lbs allowed",
        has_fenced_yard=True,
        laundry=LaundryType.IN_UNIT,
        parking=ParkingType.DRIVEWAY,
        llm_summary="Well-kept 3bd/2ba home in Santa Clara with fenced yard.",
        llm_pros=["Fenced yard", "In-unit laundry"],
        llm_cons_and_red_flags=[],
    )

    def fake_extract(raw_input, settings):
        return expected

    monkeypatch.setattr(parser_module, "_extract_with_gemini", fake_extract)
    cfg = Settings(gemini_api_key="test-fake-key", _env_file=None)
    raw = RawListingInput(
        source_url="https://example.com/1",
        source_platform="HotPads",
        raw_text="1500 Homestead Rd Santa Clara CA 95050",
    )

    parsed, mode = parse_listing(raw, settings=cfg)

    assert mode == "gemini"
    assert parsed == expected


def test_parse_listing_falls_back_on_gemini_error(monkeypatch) -> None:
    def boom(raw_input, settings):
        raise RuntimeError("Transient API error")

    monkeypatch.setattr(parser_module, "_extract_with_gemini", boom)
    cfg = Settings(gemini_api_key="test-fake-key", _env_file=None)
    raw = RawListingInput(
        source_url="https://example.com/2",
        source_platform="Zillow",
        raw_text="2 bed / 2 bath in San Jose, CA 95131 for $3,600/mo. Dogs allowed.",
    )

    parsed, mode = parse_listing(raw, settings=cfg, allow_fallback=True)

    assert mode == "heuristic_fallback"
    assert parsed.bedrooms == 2
    assert parsed.dogs_allowed is True


def test_fallback_parser_detects_one_month_free_concession_math() -> None:
    raw = RawListingInput(
        source_url="https://www.zumper.com/apartment-buildings/p123/north-sj",
        source_platform="Zumper",
        raw_text=(
            "3000 River Oaks Pkwy, North San Jose, CA 95134. "
            "2 bed / 2 bath, 1,250 sqft, $4,920/mo. "
            "Move-in special: 1 month free on a 12-month lease! Dogs allowed, in-unit laundry, garage."
        ),
    )

    parsed = fallback_parse_listing(raw, max_budget=4800.0)

    assert parsed.price_monthly == 4920.0
    assert parsed.concession_deal is not None
    assert "1 month free" in parsed.concession_deal.lower()
    assert parsed.effective_price_monthly == 4510.0
    assert parsed.deal_reasoning is not None
    assert "4,510.00" in parsed.deal_reasoning


def test_extract_address_from_zillow_redfin_and_zumper_urls() -> None:
    zillow = extract_address_from_url(
        "https://www.zillow.com/homedetails/501-Manhattan-Pl-San-Jose-CA-95136/19706848_zpid/"
    )
    assert zillow == {
        "address": "501 Manhattan Pl",
        "city": "San Jose",
        "state": "CA",
        "zip_code": "95136",
    }

    redfin = extract_address_from_url(
        "https://www.redfin.com/CA/San-Jose/552-Mill-River-Ln-95134/home/577670"
    )
    assert redfin == {
        "address": "552 Mill River Ln",
        "city": "San Jose",
        "state": "CA",
        "zip_code": "95134",
    }

    zumper = extract_address_from_url(
        "https://www.zumper.com/address/99-bassett-st-san-jose-ca-95110-usa"
    )
    assert zumper == {
        "address": "99 Bassett St",
        "city": "San Jose",
        "state": "CA",
        "zip_code": "95110",
    }


def test_detect_furnished_only_flags_actual_homes_and_allows_unfurnished_option() -> None:
    assert detect_furnished_only("Hosted by Actual Home - turnkey 2bd/2ba corporate rental") is True
    assert detect_furnished_only("Move-in ready Actual Homes townhouse in Santa Clara") is True
    assert detect_furnished_only("Executive 2BR/2BA Fully Furnished Condo in North San Jose") is True
    assert detect_furnished_only("Beautiful 2bd/2ba home, comes furnished, dogs allowed") is True
    # Listings that explicitly allow unfurnished must NOT be rejected
    assert detect_furnished_only("Cozy furnished/unfurnished 3bd/2ba house with yard") is False
    assert detect_furnished_only("Available unfurnished or furnished upon request") is False
    assert detect_furnished_only("Standard 3bd/2ba townhome with garage and fenced patio") is False
