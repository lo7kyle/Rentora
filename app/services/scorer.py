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
    ):
        self.listing = listing
        self.raw_text = raw_text
        self.walkability = walkability
        self.settings = settings or get_settings()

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

        # Hard Filter 3: Monthly rent budget cap ($4,800/mo)
        if self.listing.price_monthly > self.settings.max_monthly_rent:
            self.is_eligible = False
            self.rejection_reasons.append(
                f"Rent ${self.listing.price_monthly:,.0f}/mo exceeds "
                f"${self.settings.max_monthly_rent:,.0f}/mo budget"
            )

        # Target region advisory warning if outside South Bay list
        if self.listing.city:
            city_lower = self.listing.city.strip().lower()
            if city_lower not in self.settings.target_city_list and "san jose" not in city_lower:
                self.warnings.append(
                    f"City '{self.listing.city}' is outside primary South Bay target cities"
                )

    def _calculate_price_efficiency_points(self) -> int:
        """Inverse linear normalization against neighborhood $/sqft baseline or rent cap.

        - If square footage is known: compares `price_per_sqft` against
          `settings.baseline_price_per_sqft` ($2.85/sqft in North San Jose/Santa Clara).
          Lower $/sqft yields up to +15 points; much higher yields down to -10 points.
        - If square footage is missing: linearly rewards rent headroom below the
          $4,800/mo budget ceiling (0 to +10 points).
        """
        if self.listing.square_feet and self.listing.square_feet > 0:
            ppsf = self.listing.price_monthly / self.listing.square_feet
            self.price_per_sqft = round(ppsf, 2)
            baseline = self.settings.baseline_price_per_sqft
            # Inverse linear scale: 25% cheaper -> +15, at baseline -> 0, 25% pricier -> -10
            ratio_delta = (baseline - ppsf) / baseline
            scaled = round(ratio_delta * 60)
            return max(-10, min(15, scaled))

        # Rent headroom fallback when sqft isn't published
        headroom = (self.settings.max_monthly_rent - self.listing.price_monthly) / self.settings.max_monthly_rent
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

        # Geospatial: North San Jose / Micron Proximity & Walkable Park Check
        micron_bonus = 0
        park_bonus = 0
        if self.walkability is not None:
            dist = self.walkability.micron_distance_miles
            if self.walkability.in_north_san_jose_focus or (dist is not None and dist <= 5.0):
                micron_bonus = 10
            elif dist is not None and dist <= 10.0:
                micron_bonus = 5

            safety_text = self.walkability.safety_assessment.lower()
            if "red flag" in safety_text or "unsafe" in safety_text:
                park_bonus = -10
            elif self.walkability.has_walkable_or_short_drive_park is True:
                park_bonus = 10
        else:
            city_lower = (self.listing.city or "").lower()
            if "north san jose" in city_lower or (self.listing.zip_code in {"95131", "95134"}):
                micron_bonus = 10
            elif any(c in city_lower for c in ("san jose", "santa clara", "milpitas")):
                micron_bonus = 5

        breakdown["micron_proximity_bonus"] = micron_bonus
        breakdown["walkable_park_bonus"] = park_bonus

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
        )
