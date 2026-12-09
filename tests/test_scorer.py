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
        neighborhood_tier="Not Preferred",
        neighborhood_note="South San Jose (farther from Micron)",
        road_type="main_road",
    )
    scored = ScoredRentalListing(south_sj, walkability=south_walk, settings=cfg)
    assert scored.is_eligible is True
    assert scored.score_breakdown["preferred_area_bonus"] == 0
    assert scored.score_breakdown["micron_commute_score"] == -25
    assert scored.score_breakdown["road_type_bonus"] == -8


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
