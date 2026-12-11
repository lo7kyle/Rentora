"""Deterministic preference scoring engine for Kyle, Cindy & Toto.

Separates probabilistic LLM extraction from exact mathematical evaluation:
1. Hard Constraints (binary rejection):
   - Dogs must be allowed AND Toto (22 lbs) must fit within any stated weight cap.
   - Minimum 2 bedrooms and 2.0 bathrooms.
   - Monthly rent must be strictly under/within budget ($4,800/mo).
2. Weighted Scoring Rubric (when eligible):
   - Base score: 50
   - 3+ Bed / 2+ Bath layout bonus: +15
   - Private fenced yard for Toto: +20
   - Dedicated Garage or Driveway parking: +10
   - In-unit washer/dryer: +10
   - Rent & Price/SqFt inverse linear normalization against South Bay baseline: [-10, +15]
   - North San Jose / Micron proximity bonus: +10 (<=5 mi) or +5 (<=10 mi)
   - Safe walkable neighborhood / nearby park bonus: +10 (or -10 safety red flag)
"""

from typing import Optional

from app.config import Settings, get_settings
from app.schemas import (
    LaundryType,
    ParkingType,
    ParsedRentalListing,
    ScoreResult,
    WalkabilityAssessment,
)
from app.services.parser import extract_dog_weight_limit_lbs


class ScoredRentalListing:
    """Deterministic evaluator compatible with the architecture guide blueprint."""

    def __init__(
        self,
        listing: ParsedRentalListing,
        raw_text: str = "",
        walkability: Optional[WalkabilityAssessment] = None,
        settings: Optional[Settings] = None,
        scam_risk_score: int = 0,
        scam_risk_level: str = "LOW",
        scam_flags: Optional[list[str]] = None,
    ):
        self.listing = listing
        self.raw_text = raw_text
        self.walkability = walkability
        self.settings = settings or get_settings()
        self.scam_risk_score: int = int(scam_risk_score or 0)
        self.scam_risk_level: str = (scam_risk_level or "LOW").upper()
        self.scam_flags: list[str] = list(scam_flags or [])

        self.is_eligible: bool = True
        self.rejection_reasons: list[str] = []
        self.warnings: list[str] = []
        self.score: int = 0
        self.score_breakdown: dict[str, int] = {}
        self.price_per_sqft: Optional[float] = None
        self.dog_weight_limit_lbs: Optional[float] = extract_dog_weight_limit_lbs(
            listing.dog_restrictions,
            raw_text,
        )
        self.toto_eligible: bool = True

        self._evaluate_hard_filters()
        if self.is_eligible:
            self._calculate_weighted_score()

    @property
    def active_monthly_cost(self) -> float:
        """Return net effective monthly rent when a concession lowers it, else base rent."""
        if (
            self.listing.effective_price_monthly is not None
            and self.listing.effective_price_monthly > 0
        ):
            return min(self.listing.price_monthly, self.listing.effective_price_monthly)
        return self.listing.price_monthly

    def _evaluate_hard_filters(self) -> None:
        """Enforce non-negotiable household criteria."""
        # Hard Filter 1: Dog friendliness & Toto's 22-lb weight threshold
        if not self.listing.dogs_allowed:
            self.is_eligible = False
            self.toto_eligible = False
            self.rejection_reasons.append("Dogs strictly not allowed")
        elif (
            self.dog_weight_limit_lbs is not None
            and self.dog_weight_limit_lbs < self.settings.toto_weight_lbs
        ):
            self.is_eligible = False
            self.toto_eligible = False
            self.rejection_reasons.append(
                f"Dog weight cap ({self.dog_weight_limit_lbs:g} lbs) is below Toto's "
                f"{self.settings.toto_weight_lbs:g} lbs"
            )
        elif self.listing.dog_restrictions:
            self.warnings.append(f"Check dog policy details: {self.listing.dog_restrictions}")

        # Hard Filter 2: Minimum 2 Bed / 2.0 Bath
        if self.listing.bedrooms < self.settings.min_bedrooms:
            self.is_eligible = False
            self.rejection_reasons.append(
                f"Insufficient bedrooms: {self.listing.bedrooms} "
                f"(Min required: {self.settings.min_bedrooms})"
            )
        if self.listing.bathrooms < self.settings.min_bathrooms:
            self.is_eligible = False
            self.rejection_reasons.append(
                f"Insufficient bathrooms: {self.listing.bathrooms} "
                f"(Min required: {self.settings.min_bathrooms})"
            )

        # Hard Filter 3: Monthly rent budget cap ($4,800/mo), factoring in verified deals
        effective_cost = self.active_monthly_cost
        if effective_cost > self.settings.max_monthly_rent:
            self.is_eligible = False
            self.rejection_reasons.append(
                f"Rent ${effective_cost:,.0f}/mo exceeds "
                f"${self.settings.max_monthly_rent:,.0f}/mo budget"
            )
        elif (
            self.listing.price_monthly > self.settings.max_monthly_rent
            and effective_cost <= self.settings.max_monthly_rent
        ):
            self.warnings.append(
                f"Qualifies via move-in deal: base ${self.listing.price_monthly:,.0f}/mo "
                f"drops to ${effective_cost:,.2f}/mo net effective ({self.listing.concession_deal})."
            )

        # Hard Filter 4: Reject furnished-only / "Actual Home" listings
        if self.listing.is_furnished_only:
            self.is_eligible = False
            self.rejection_reasons.append(
                "Furnished-only / Actual Home listing (unfurnished required)"
            )

        # Hard Filter 5: Reject properties directly next to train / rail tracks
        if self.walkability is not None and self.walkability.near_train_tracks:
            self.is_eligible = False
            corridor = self.walkability.nearest_rail_corridor or "train tracks"
            dist_str = (
                f" ({self.walkability.nearest_rail_miles:.2f} mi)"
                if self.walkability.nearest_rail_miles is not None
                else ""
            )
            self.rejection_reasons.append(
                f"Near train tracks: {corridor}{dist_str} (hard no)"
            )

        # Hard Filter 6: Reject HIGH scam-risk listings (Scam Shield)
        if self.scam_risk_level == "HIGH" or self.scam_risk_score >= 55:
            self.is_eligible = False
            top_flags = "; ".join(self.scam_flags[:2]) if self.scam_flags else "Multiple scam signals"
            self.rejection_reasons.append(
                f"High scam risk ({self.scam_risk_score}/100): {top_flags}"
            )
        elif self.scam_risk_level == "MEDIUM" or self.scam_risk_score >= 30:
            self.warnings.append(
                f"Scam caution ({self.scam_risk_score}/100): verify address on Zillow/Redfin before paying any fee or deposit."
            )

        # Target region advisory warning if outside South Bay list
        if self.listing.city:
            city_lower = self.listing.city.strip().lower()
            if city_lower not in self.settings.target_city_list and "san jose" not in city_lower:
                self.warnings.append(
                    f"City '{self.listing.city}' is outside primary South Bay target cities"
                )

    def _calculate_price_efficiency_points(self) -> int:
        """Inverse linear normalization against neighborhood $/sqft baseline or rent cap."""
        active_cost = self.active_monthly_cost
        if self.listing.square_feet and self.listing.square_feet > 0:
            ppsf = active_cost / self.listing.square_feet
            self.price_per_sqft = round(ppsf, 2)
            baseline = self.settings.baseline_price_per_sqft
            # Inverse linear scale: 25% cheaper -> +15, at baseline -> 0, 25% pricier -> -10
            ratio_delta = (baseline - ppsf) / baseline
            scaled = round(ratio_delta * 60)
            return max(-10, min(15, scaled))

        # Rent headroom fallback when sqft isn't published
        headroom = (self.settings.max_monthly_rent - active_cost) / self.settings.max_monthly_rent
        return max(0, min(10, round(headroom * 25)))

    def _calculate_weighted_score(self) -> None:
        """Compute deterministic additive points for eligible listings."""
        breakdown: dict[str, int] = {"base_score": 50}

        # Bonus: Preferred Layout (3 Bed / 2+ Bath)
        if self.listing.bedrooms >= 3 and self.listing.bathrooms >= 2.0:
            breakdown["layout_bonus_3b2b"] = 15
        else:
            breakdown["layout_bonus_3b2b"] = 0

        # Bonus: Private Fenced Yard for Toto
        breakdown["fenced_yard_bonus"] = 20 if self.listing.has_fenced_yard else 0

        # Bonus: Dedicated Garage or Driveway Parking
        if self.listing.parking in (ParkingType.GARAGE, ParkingType.DRIVEWAY):
            breakdown["dedicated_parking_bonus"] = 10
        else:
            breakdown["dedicated_parking_bonus"] = 0

        # Bonus: In-Unit Laundry
        breakdown["in_unit_laundry_bonus"] = (
            10 if self.listing.laundry == LaundryType.IN_UNIT else 0
        )

        # Rent & Price/SqFt inverse linear normalization
        breakdown["rent_efficiency_score"] = self._calculate_price_efficiency_points()

        # Bonus: Verified move-in deal / concession lowering effective monthly rent
        if (
            self.listing.effective_price_monthly is not None
            and self.listing.effective_price_monthly < self.listing.price_monthly
        ):
            breakdown["move_in_deal_bonus"] = 5
        else:
            breakdown["move_in_deal_bonus"] = 0

        # Geospatial: Heavy Micron Commute Scale, Preferred Area Boost, Avoided Zone Penalties, Road & Park
        commute_score = 0
        preferred_area_bonus = 0
        avoided_zone_penalty = 0
        road_type_bonus = 0
        park_bonus = 0

        if self.walkability is not None:
            dist = self.walkability.micron_distance_miles
            if dist is not None:
                if dist <= 4.0:
                    commute_score = 15
                elif dist <= 7.0:
                    commute_score = 8
                elif dist <= 10.0:
                    commute_score = 0
                elif dist <= 13.0:
                    commute_score = -15
                else:
                    commute_score = -25
            elif self.walkability.in_north_san_jose_focus:
                commute_score = 15

            preferred_area_bonus = 12 if self.walkability.is_preferred_area else 0
            avoided_zone_penalty = min(0, int(self.walkability.avoided_zone_penalty or 0))

            if self.walkability.road_type == "residential":
                road_type_bonus = 6
            elif self.walkability.road_type == "main_road":
                road_type_bonus = -8

            safety_text = self.walkability.safety_assessment.lower()
            if "red flag" in safety_text or "unsafe" in safety_text:
                park_bonus = -10
            elif self.walkability.has_walkable_or_short_drive_park is True:
                park_bonus = 10
        else:
            city_lower = (self.listing.city or "").lower()
            if "north san jose" in city_lower or (self.listing.zip_code in {"95131", "95134", "95054"}):
                commute_score = 15
                preferred_area_bonus = 12
            elif "santa clara" in city_lower:
                commute_score = 8
                preferred_area_bonus = 12
            elif any(
                c in city_lower
                for c in ("sunnyvale", "milpitas", "cupertino", "campbell", "mountain view")
            ):
                commute_score = 8
                preferred_area_bonus = 0

        breakdown["micron_commute_score"] = commute_score
        breakdown["preferred_area_bonus"] = preferred_area_bonus
        breakdown["avoided_zone_penalty"] = avoided_zone_penalty
        breakdown["road_type_bonus"] = road_type_bonus
        breakdown["walkable_park_bonus"] = park_bonus
        if self.scam_risk_level == "MEDIUM" or 30 <= self.scam_risk_score < 55:
            breakdown["scam_caution_penalty"] = -20

        self.score_breakdown = breakdown
        self.score = sum(breakdown.values())

    def to_score_result(self) -> ScoreResult:
        """Convert evaluation output into a Pydantic `ScoreResult`."""
        return ScoreResult(
            is_eligible=self.is_eligible,
            rejection_reasons=self.rejection_reasons,
            warnings=self.warnings,
            score=self.score,
            score_breakdown=self.score_breakdown,
            price_per_sqft=self.price_per_sqft,
            dog_weight_limit_lbs=self.dog_weight_limit_lbs,
            toto_eligible=self.toto_eligible,
            scam_risk_score=self.scam_risk_score,
            scam_risk_level=self.scam_risk_level,
            scam_flags=self.scam_flags,
        )
