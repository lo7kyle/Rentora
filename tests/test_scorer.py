"""Unit tests for deterministic scoring rubric and hard constraints."""

from app.config import Settings
from app.schemas import LaundryType, ParkingType, ParsedRentalListing, WalkabilityAssessment
from app.services.scorer import ScoredRentalListing


def _base_settings() -> Settings:
    return Settings(
        toto_weight_lbs=22.0,
        max_monthly_rent=4800.0,
        min_bedrooms=2,
        min_bathrooms=2.0,
        baseline_price_per_sqft=2.85,
        _env_file=None,
    )


def test_hard_filters_reject_too_small_layout_and_over_budget() -> None:
    cfg = _base_settings()
    small_unit = ParsedRentalListing(
        title="1bd/1ba Condo",
        city="San Jose",
        price_monthly=3000.0,
        bedrooms=1,
        bathrooms=1.0,
        dogs_allowed=True,
        llm_summary="Small unit.",
    )
    scored_small = ScoredRentalListing(small_unit, settings=cfg)
    assert scored_small.is_eligible is False
    assert scored_small.score == 0
    assert len(scored_small.rejection_reasons) == 2

    over_budget = ParsedRentalListing(
        title="Luxury 3bd/2ba",
        city="Santa Clara",
        price_monthly=5200.0,
        bedrooms=3,
        bathrooms=2.0,
        dogs_allowed=True,
        llm_summary="Too expensive.",
    )
    scored_expensive = ScoredRentalListing(over_budget, settings=cfg)
    assert scored_expensive.is_eligible is False
    assert any("budget" in r.lower() for r in scored_expensive.rejection_reasons)


def test_toto_22lb_weight_filter_rejects_under_20lb_cap_and_allows_25lb_cap() -> None:
    cfg = _base_settings()
    under_20 = ParsedRentalListing(
        title="Strict Small Dog Condo",
        city="San Jose",
        price_monthly=3600.0,
        bedrooms=2,
        bathrooms=2.0,
        dogs_allowed=True,
        dog_restrictions="Small dogs under 20 lbs only.",
        llm_summary="Clean 2bd condo.",
    )
    res_fail = ScoredRentalListing(under_20, settings=cfg)
    assert res_fail.is_eligible is False
    assert res_fail.toto_eligible is False
    assert res_fail.dog_weight_limit_lbs == 20.0

    under_25 = ParsedRentalListing(
        title="Toto Friendly Townhome",
        city="Santa Clara",
        price_monthly=3900.0,
        bedrooms=2,
        bathrooms=2.0,
        dogs_allowed=True,
        dog_restrictions="Dogs up to 25 lbs welcome.",
        llm_summary="Toto fits comfortably.",
    )
    res_pass = ScoredRentalListing(under_25, settings=cfg)
    assert res_pass.is_eligible is True
    assert res_pass.toto_eligible is True


def test_high_scoring_north_sj_house_with_all_bonuses() -> None:
    cfg = _base_settings()
    ideal = ParsedRentalListing(
        title="North SJ Dream Home",
        address="2900 N First St",
        city="North San Jose",
        state="CA",
        zip_code="95134",
        price_monthly=4100.0,
        bedrooms=3,
        bathrooms=2.5,
        square_feet=1800,
        dogs_allowed=True,
        has_fenced_yard=True,
        laundry=LaundryType.IN_UNIT,
        parking=ParkingType.GARAGE,
        llm_summary="3bd/2.5ba with fenced yard near Micron.",
    )
    walkability = WalkabilityAssessment(
        latitude=37.39,
        longitude=-121.93,
        micron_distance_miles=1.2,
        micron_drive_minutes=4,
        in_north_san_jose_focus=True,
        is_preferred_area=True,
        neighborhood_tier="Preferred",
        neighborhood_note="Preferred: North San Jose / Rivermark",
        road_type="residential",
        nearby_parks=["River Oaks Park (0.4 mi)"],
        nearest_park_name="River Oaks Park",
        nearest_park_distance_miles=0.4,
        has_walkable_or_short_drive_park=True,
        safety_assessment="Walkable park access verified: River Oaks Park (0.40 mi)",
        lookup_source="openstreetmap",
    )

    scored = ScoredRentalListing(ideal, walkability=walkability, settings=cfg)

    assert scored.is_eligible is True
    assert scored.score_breakdown["base_score"] == 50
    assert scored.score_breakdown["layout_bonus_3b2b"] == 15
    assert scored.score_breakdown["fenced_yard_bonus"] == 20
    assert scored.score_breakdown["dedicated_parking_bonus"] == 10
    assert scored.score_breakdown["in_unit_laundry_bonus"] == 10
    assert scored.score_breakdown["micron_commute_score"] == 15
    assert scored.score_breakdown["preferred_area_bonus"] == 12
    assert scored.score_breakdown["road_type_bonus"] == 6
    assert scored.score_breakdown["walkable_park_bonus"] == 10
    assert scored.score_breakdown["rent_efficiency_score"] > 0
    assert scored.score >= 145


def test_preferred_area_vs_avoided_area_and_heavy_commute_penalty() -> None:
    cfg = _base_settings()
    south_sj = ParsedRentalListing(
        title="Silver Creek 3bd House",
        address="5800 Silver Creek Valley Rd",
        city="San Jose",
        state="CA",
        zip_code="95138",
        price_monthly=4300.0,
        bedrooms=3,
        bathrooms=2.0,
        dogs_allowed=True,
        has_fenced_yard=True,
        laundry=LaundryType.IN_UNIT,
        parking=ParkingType.GARAGE,
        llm_summary="South San Jose house.",
    )
    south_walk = WalkabilityAssessment(
        latitude=37.26,
        longitude=-121.79,
        micron_distance_miles=14.5,
        micron_drive_minutes=45,
        is_preferred_area=False,
        neighborhood_tier="Avoided",
        neighborhood_note="South San Jose",
        avoided_zone_penalty=-10,
        avoided_zone_reasons=["South San Jose"],
        road_type="main_road",
    )
    scored = ScoredRentalListing(south_sj, walkability=south_walk, settings=cfg)
    assert scored.is_eligible is True
    assert scored.score_breakdown["preferred_area_bonus"] == 0
    assert scored.score_breakdown["avoided_zone_penalty"] == -10
    assert scored.score_breakdown["micron_commute_score"] == -25
    assert scored.score_breakdown["road_type_bonus"] == -8


def test_university_airport_and_freeway_avoided_zone_penalties() -> None:
    from app.services.geo import classify_neighborhood_zone

    # Right next to SCU & SJC airport flight path
    is_pref, tier, note, penalty, reasons, _ = classify_neighborhood_zone(
        "Santa Clara", "95050", 37.3505, -121.9380
    )
    assert is_pref is False
    assert tier == "Avoided"
    assert penalty <= -15
    assert any("SCU" in r for r in reasons)

    # Far from freeway in South San Jose foothills
    is_pref2, tier2, _, penalty2, reasons2, fwy_mi = classify_neighborhood_zone(
        "San Jose", "95138", 37.2700, -121.7400
    )
    assert is_pref2 is False
    assert tier2 == "Avoided"
    assert fwy_mi is not None and fwy_mi > 2.5
    assert penalty2 <= -18
    assert any("freeway" in r.lower() for r in reasons2)


def test_concession_deal_brings_base_rent_under_budget_with_reasoning() -> None:
    cfg = _base_settings()
    listing = ParsedRentalListing(
        title="North SJ Luxury Townhome w/ 1 Month Free",
        address="3100 Zanker Rd",
        city="North San Jose",
        state="CA",
        zip_code="95134",
        price_monthly=4950.0,
        concession_deal="1 month free (12-mo lease)",
        effective_price_monthly=4537.5,
        deal_reasoning="Listed at $4,950/mo with '1 month free': paying 11/12 months yields $4,537.50/mo net effective rent.",
        bedrooms=3,
        bathrooms=2.0,
        square_feet=1700,
        dogs_allowed=True,
        laundry=LaundryType.IN_UNIT,
        parking=ParkingType.GARAGE,
        llm_summary="3bd/2ba near Micron with 1 month free move-in deal.",
    )
    scored = ScoredRentalListing(listing, settings=cfg)

    assert scored.is_eligible is True
    assert scored.score_breakdown["move_in_deal_bonus"] == 5
    assert scored.price_per_sqft == round(4537.5 / 1700, 2)
    assert any("Qualifies via move-in deal" in w for w in scored.warnings)


def test_furnished_only_actual_home_listing_is_hard_rejected() -> None:
    cfg = _base_settings()
    listing = ParsedRentalListing(
        title="Actual Home - 2BR/2BA Furnished Condo in Santa Clara",
        address="20800 Homestead Rd",
        city="Santa Clara",
        state="CA",
        zip_code="95050",
        price_monthly=4100.0,
        bedrooms=2,
        bathrooms=2.0,
        dogs_allowed=True,
        is_furnished_only=True,
        laundry=LaundryType.IN_UNIT,
        parking=ParkingType.GARAGE,
        llm_summary="Fully furnished Actual Home corporate rental.",
    )
    scored = ScoredRentalListing(listing, settings=cfg)

    assert scored.is_eligible is False
    assert scored.score == 0
    assert any("Furnished-only" in r or "Actual Home" in r for r in scored.rejection_reasons)


def test_ziprent_platform_detection_and_dynamic_source_builder() -> None:
    from app.db.models import SearchPreferences
    from app.services.ingestor import _detect_platform_from_url
    from app.services.preferences import build_dynamic_location_sources

    assert _detect_platform_from_url("https://ziprent.com/listings/12345") == "ZipRent"

    prefs = SearchPreferences(
        location_query="North San Jose, CA",
        radius_miles=10.0,
        max_monthly_rent=4800.0,
        min_bedrooms=2,
        min_bathrooms=2.0,
        toto_weight_lbs=22.0,
        dogs_required=True,
    )
    sources = build_dynamic_location_sources(
        city="San Jose",
        state="CA",
        zip_code="95134",
        radius_miles=10.0,
        prefs=prefs,
        selected_platforms={"ZipRent"},
    )
    assert len(sources) == 1
    assert sources[0]["platform"] == "ZipRent"
    assert sources[0]["target"] == "https://ziprent.com/listings"


def test_train_track_proximity_hard_rejects_and_penalizes_horn_buffer() -> None:
    from app.services.geo import assess_rail_track_proximity, classify_neighborhood_zone

    # Directly next to Caltrain / UP tracks near Santa Clara Station (~0.02 mi)
    near_hard, dist, corridor, _, _ = assess_rail_track_proximity(37.3532, -121.9369, exact_coords=True)
    assert near_hard is True
    assert dist is not None and dist <= 0.15
    assert corridor is not None and "Caltrain" in corridor

    cfg = _base_settings()
    listing = ParsedRentalListing(
        title="Trackside Townhome",
        address="1001 Railroad Ave",
        city="Santa Clara",
        state="CA",
        zip_code="95050",
        price_monthly=4100.0,
        bedrooms=3,
        bathrooms=2.0,
        dogs_allowed=True,
        laundry=LaundryType.IN_UNIT,
        parking=ParkingType.GARAGE,
        llm_summary="Townhome right beside Caltrain tracks.",
    )
    walk = WalkabilityAssessment(
        latitude=37.3532,
        longitude=-121.9369,
        near_train_tracks=True,
        nearest_rail_miles=dist,
        nearest_rail_corridor=corridor,
    )
    scored = ScoredRentalListing(listing, walkability=walk, settings=cfg)
    assert scored.is_eligible is False
    assert scored.score == 0
    assert any("train tracks" in r.lower() for r in scored.rejection_reasons)

    # Horn buffer (~0.20 mi from Caltrain in Sunnyvale) -> eligible, but -12 avoided-zone penalty
    near_buf, buf_dist, _, buf_pen, buf_reason = assess_rail_track_proximity(37.3755, -122.0308, exact_coords=True)
    assert near_buf is False
    assert buf_dist is not None and 0.15 < buf_dist <= 0.25
    assert buf_pen == -12
    assert buf_reason is not None

    _, _, _, zone_pen, zone_reasons, _ = classify_neighborhood_zone(
        "Sunnyvale", "94086", 37.3755, -122.0308, exact_coords=True
    )
    assert zone_pen <= -12
    assert any("Caltrain" in r for r in zone_reasons)


def test_scam_shield_rejects_santa_clara_craigslist_scams_and_allows_legit_mls() -> None:
    from app.schemas import HomeType
    from app.services.scam_detector import assess_scam_risk

    cfg = _base_settings()

    # Classic Craigslist Santa Clara scam: $2,500 3bd/2ba house, no address, $200 app fee, truncated text
    scam_listing = ParsedRentalListing(
        title="AFFORDABLE RENTAL",
        address=None,
        city="Santa Clara",
        state="CA",
        zip_code="95050",
        price_monthly=2500.0,
        bedrooms=3,
        bathrooms=2.0,
        home_type=HomeType.SINGLE_FAMILY,
        dogs_allowed=True,
        laundry=LaundryType.IN_UNIT,
        parking=ParkingType.GARAGE,
        llm_summary="Affordable 3bd/2ba house in Santa Clara.",
    )
    raw_scam = (
        "Title: $2,500 / 3br - AFFORDABLE RENTAL (santa clara)\n"
        "Attributes: 3BR / 2Ba | application fee details: | $200/Adult\n"
        "Description:\nReady to be rented now 3 Br - 2 Ba home. Tenant is re"
    )
    risk, level, flags = assess_scam_risk(scam_listing, raw_text=raw_scam, source_platforms=["Craigslist"])
    assert level == "HIGH"
    assert risk >= 55
    assert any("application fee" in f.lower() for f in flags)
    assert any("too-good-to-be-true" in f.lower() for f in flags)

    scored_scam = ScoredRentalListing(
        scam_listing,
        raw_text=raw_scam,
        settings=cfg,
        scam_risk_score=risk,
        scam_risk_level=level,
        scam_flags=flags,
    )
    assert scored_scam.is_eligible is False
    assert scored_scam.score == 0
    assert any("scam" in r.lower() for r in scored_scam.rejection_reasons)

    # Spam-symbol obfuscated Craigslist title
    spam_title_listing = ParsedRentalListing(
        title="Beautiful 3-bedroom 2-bath",
        address=None,
        city="Santa Clara",
        state="CA",
        price_monthly=3542.0,
        bedrooms=3,
        bathrooms=2.0,
        home_type=HomeType.SINGLE_FAMILY,
        dogs_allowed=True,
        llm_summary="Nice home.",
    )
    raw_spam = "Title: $3,542 / 3br - 1340ft 2 - +beautiful&3-bedrm+, 2-bath+& (Santa Clara, CA)\nDescription:\nGreat home with"
    risk2, level2, flags2 = assess_scam_risk(spam_title_listing, raw_text=raw_spam, source_platforms=["Craigslist"])
    assert level2 == "HIGH"
    assert risk2 >= 55
    assert any("evasion" in f.lower() for f in flags2)

    # Legitimate Redfin listing should remain LOW risk (0)
    legit_listing = ParsedRentalListing(
        title="552 Mill River Ln, San Jose, CA 95134",
        address="552 Mill River Ln",
        city="North San Jose",
        state="CA",
        zip_code="95134",
        price_monthly=4350.0,
        bedrooms=3,
        bathrooms=2.5,
        home_type=HomeType.TOWNHOUSE,
        square_feet=1650,
        dogs_allowed=True,
        laundry=LaundryType.IN_UNIT,
        parking=ParkingType.GARAGE,
        llm_summary="Spacious Rivermark townhome with attached 2-car garage.",
    )
    risk3, level3, flags3 = assess_scam_risk(legit_listing, raw_text="Verified Redfin rental.", source_platforms=["Redfin"])
    assert level3 == "LOW"
    assert risk3 == 0
    assert flags3 == []
