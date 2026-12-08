"""Unit tests for address normalization and fuzzy entity resolution."""

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.db.database import Base
from app.db.models import SilverListing
from app.schemas import ParsedRentalListing
from app.services.deduplicator import (
    calculate_address_similarity,
    find_duplicate_listing,
    normalize_address,
)


def _make_session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    return Session()


def test_address_normalization_and_similarity_threshold() -> None:
    assert normalize_address("123 North Main Street, Apt #2") == "123 n main st apt 2"
    similarity = calculate_address_similarity("123 North Main Street", "123 N. Main St.")
    assert similarity >= 85.0


def test_find_duplicate_listing_merges_cross_platform_address() -> None:
    db = _make_session()
    existing = SilverListing(
        canonical_key="123 n main st|95134|3b|2ba",
        normalized_address=normalize_address("123 North Main Street"),
        title="North SJ Home",
        address="123 North Main Street",
        city="San Jose",
        state="CA",
        zip_code="95134",
        price_monthly=4100.0,
        bedrooms=3,
        bathrooms=2.0,
        dogs_allowed=True,
        llm_summary="Nice home.",
        source_urls_json='["https://zillow.com/homedetails/123"]',
        source_platforms_json='["Zillow"]',
    )
    db.add(existing)
    db.commit()

    incoming = ParsedRentalListing(
        title="FB Listing on Main",
        address="123 N. Main St., Unit B",
        city="San Jose",
        state="CA",
        zip_code="95134",
        price_monthly=3950.0,
        bedrooms=3,
        bathrooms=2.0,
        dogs_allowed=True,
        llm_summary="Cross-posted on Facebook.",
    )
    cfg = Settings(dedup_similarity_threshold=85.0, _env_file=None)

    match, score, reason = find_duplicate_listing(
        db,
        incoming,
        "https://facebook.com/marketplace/item/999",
        settings=cfg,
    )

    assert match is not None
    assert match.id == existing.id
    assert score >= 85.0
    assert "fuzzy_address" in reason


def test_find_duplicate_listing_respects_bedroom_guard() -> None:
    db = _make_session()
    existing = SilverListing(
        canonical_key="500 river oaks pkwy|95134|2b|2ba",
        normalized_address=normalize_address("500 River Oaks Pkwy"),
        title="River Oaks 2bd",
        address="500 River Oaks Pkwy",
        city="San Jose",
        state="CA",
        zip_code="95134",
        price_monthly=3700.0,
        bedrooms=2,
        bathrooms=2.0,
        dogs_allowed=True,
        llm_summary="2 bed unit.",
        source_urls_json='["https://apartments.com/river-oaks-2bd"]',
        source_platforms_json='["Apartments.com"]',
    )
    db.add(existing)
    db.commit()

    incoming_3bd = ParsedRentalListing(
        title="River Oaks 3bd",
        address="500 River Oaks Parkway",
        city="San Jose",
        state="CA",
        zip_code="95134",
        price_monthly=4400.0,
        bedrooms=3,
        bathrooms=2.0,
        dogs_allowed=True,
        llm_summary="3 bed unit in same complex.",
    )
    cfg = Settings(_env_file=None)
    match, _, _ = find_duplicate_listing(
        db,
        incoming_3bd,
        "https://apartments.com/river-oaks-3bd",
        settings=cfg,
        source_platform="Apartments.com",
    )
    assert match is None


def test_find_duplicate_listing_merges_cross_platform_same_address_even_if_beds_differ() -> None:
    """E.g. Rent.com says 3bd while Redfin says 2bd for the exact same house (552 Mill River Ln)."""
    db = _make_session()
    existing = SilverListing(
        canonical_key="552 mill river ln|95134|3b|2ba",
        normalized_address=normalize_address("552 Mill River Ln"),
        title="552 Mill River Ln",
        address="552 Mill River Ln",
        city="San Jose",
        state="CA",
        zip_code="95134",
        price_monthly=4800.0,
        bedrooms=3,
        bathrooms=2.0,
        dogs_allowed=True,
        llm_summary="3bd house on Mill River Ln.",
        source_urls_json='["https://www.rent.com/r/552-mill-river-ln-san-jose-ca-577670"]',
        source_platforms_json='["Rent.com"]',
    )
    db.add(existing)
    db.commit()

    incoming_redfin = ParsedRentalListing(
        title="552 Mill River Ln - San Jose",
        address="552 Mill River Ln",
        city="San Jose",
        state="CA",
        zip_code="95134",
        price_monthly=4800.0,
        bedrooms=2,
        bathrooms=2.0,
        dogs_allowed=True,
        llm_summary="Redfin listing for 552 Mill River Ln.",
    )
    cfg = Settings(_env_file=None)
    match, score, _ = find_duplicate_listing(
        db,
        incoming_redfin,
        "https://www.redfin.com/CA/San-Jose/552-Mill-River-Ln-95134/home/577670",
        settings=cfg,
        source_platform="Redfin",
    )
    assert match is not None
    assert match.id == existing.id
    assert score == 100.0
