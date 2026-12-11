"""Pydantic v2 data contracts for Bronze, Silver, and Gold pipeline layers.

Every schema serves two purposes:
1. Runtime validation at API and storage boundaries.
2. Zero-shot prompt engineering when passed to Gemini `response_schema`,
   because `Field(description=...)` metadata guides structured extraction.
"""

from datetime import datetime
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


class LaundryType(str, Enum):
    """Supported laundry facility classifications."""

    IN_UNIT = "IN_UNIT"
    IN_BUILDING = "IN_BUILDING"
    HOOKUPS = "HOOKUPS"
    NONE = "NONE"
    UNKNOWN = "UNKNOWN"


class ParkingType(str, Enum):
    """Supported parking configuration classifications."""

    GARAGE = "GARAGE"
    DRIVEWAY = "DRIVEWAY"
    DEDICATED_SURFACE = "DEDICATED_SURFACE"
    STREET = "STREET"
    NONE = "NONE"
    UNKNOWN = "UNKNOWN"


class ApplicationStatus(str, Enum):
    """House-hunting application & tour lifecycle states."""

    NEW = "NEW"
    INTERESTED = "INTERESTED"
    NOT_INTERESTED = "NOT_INTERESTED"
    TOURED = "TOURED"
    APPLIED = "APPLIED"
    WAITLISTED = "WAITLISTED"
    REJECTED = "REJECTED"
    ARCHIVED = "ARCHIVED"


class HomeType(str, Enum):
    """Property structure classification for map & table filtering."""

    APARTMENT = "APARTMENT"
    TOWNHOUSE = "TOWNHOUSE"
    SINGLE_FAMILY = "SINGLE_FAMILY"
    CONDO = "CONDO"
    DUPLEX = "DUPLEX"
    OTHER = "OTHER"


class RawListingInput(BaseModel):
    """Bronze Layer: Unprocessed listing content and its origin metadata."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    source_url: str = Field(min_length=1, description="Original listing URL")
    source_platform: str = Field(
        min_length=1,
        description="Origin platform, such as Zillow, HotPads, FB Marketplace, or Apartments.com",
    )
    raw_text: str = Field(
        min_length=1,
        description="Unstructured rental listing text or page content",
    )
    ingest_channel: str = Field(
        default="manual",
        description="How this payload entered Rentora (manual, bookmarklet, gmail, saved_search, watch_folder)",
    )


class ParsedRentalListing(BaseModel):
    """Silver Layer: Validated, structured facts extracted from a rental listing."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1, description="Clean listing title")
    address: Optional[str] = Field(
        default=None,
        description="Street address, if available (e.g., 2800 N First St)",
    )
    city: Optional[str] = Field(default=None, description="City name (e.g., San Jose, Santa Clara)")
    state: Optional[str] = Field(
        default=None,
        pattern=r"^[A-Z]{2}$",
        description="Two-letter state code (e.g., CA)",
    )
    zip_code: Optional[str] = Field(
        default=None,
        pattern=r"^\d{5}$",
        description="Five-digit US ZIP code",
    )
    price_monthly: float = Field(
        gt=0,
        description="Listed monthly rental price in USD before move-in concessions",
    )
    concession_deal: Optional[str] = Field(
        default=None,
        description=(
            "Move-in special or rent concession if mentioned (e.g., '1 month free on 12-month lease', "
            "'6 weeks free', '$1,000 off first month', 'look & lease bonus')"
        ),
    )
    effective_price_monthly: Optional[float] = Field(
        default=None,
        gt=0,
        description=(
            "Net effective monthly rent in USD after amortizing any move-in concession "
            "across a 12-month lease (null if no deal is offered)"
        ),
    )
    deal_reasoning: Optional[str] = Field(
        default=None,
        description=(
            "Step-by-step math and reasoning explaining how the move-in deal lowers the "
            "effective monthly rent and affects budget eligibility"
        ),
    )
    bedrooms: int = Field(ge=0, description="Number of bedrooms")
    bathrooms: float = Field(gt=0, description="Number of bathrooms")
    home_type: HomeType = Field(
        default=HomeType.OTHER,
        description="Property type: APARTMENT, TOWNHOUSE, SINGLE_FAMILY, CONDO, DUPLEX, or OTHER",
    )
    square_feet: Optional[int] = Field(
        default=None,
        gt=0,
        description="Interior square footage, if listed",
    )
    dogs_allowed: bool = Field(
        description="True if dogs are explicitly allowed or permitted with deposit/pet rent",
    )
    dog_restrictions: Optional[str] = Field(
        default=None,
        description="Notes on dog restrictions, weight caps (e.g. under 25lbs), or breed limits",
    )
    has_fenced_yard: bool = Field(
        default=False,
        description="Whether the property has a private fenced yard",
    )
    is_furnished_only: bool = Field(
        default=False,
        description=(
            "True if the listing only comes furnished (e.g., 'Actual Home' / 'Actual Homes', "
            "Blueground, Landing, or 'fully furnished' with no unfurnished option). "
            "False if unfurnished or 'furnished/unfurnished' is offered."
        ),
    )
    laundry: LaundryType = Field(
        default=LaundryType.UNKNOWN,
        description="Laundry facilities available",
    )
    parking: ParkingType = Field(
        default=ParkingType.UNKNOWN,
        description="Primary parking configuration",
    )
    llm_summary: str = Field(
        min_length=1,
        description="Concise 2-sentence summary of property highlights",
    )
    llm_pros: list[str] = Field(
        default_factory=list,
        description="Positive features extracted from the listing",
    )
    llm_cons_and_red_flags: list[str] = Field(
        default_factory=list,
        description="Potential concerns, extra costs, safety flags, or red flags",
    )

    @field_validator("price_monthly", mode="before")
    @classmethod
    def parse_monthly_price(cls, value: object) -> object:
        """Normalize formatted rent strings like '$2,500/mo' into a Decimal."""
        if not isinstance(value, str):
            return value

        import re

        normalized = re.sub(
            r"\s*(/month|/mo|monthly|per month)$",
            "",
            value.strip().lower(),
        ).strip()
        if not re.fullmatch(
            r"\$?\s*(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d{1,2})?",
            normalized,
        ):
            raise ValueError("price_monthly must be a numeric amount")
        normalized = normalized.replace("$", "").replace(",", "").strip()
        try:
            return Decimal(normalized)
        except InvalidOperation as error:
            raise ValueError("price_monthly must be a numeric amount") from error

    @field_validator("bathrooms", mode="before")
    @classmethod
    def parse_bathrooms(cls, value: object) -> object:
        """Normalize strings like '2+' into float 2.0."""
        if isinstance(value, str):
            normalized = value.strip().removesuffix("+")
            try:
                return float(normalized)
            except ValueError as error:
                raise ValueError("bathrooms must be a numeric amount") from error
        return value

    @field_validator("state", mode="before")
    @classmethod
    def normalize_state(cls, value: object) -> object:
        """Uppercase two-letter state abbreviations."""
        return value.strip().upper() if isinstance(value, str) else value


class WalkabilityAssessment(BaseModel):
    """Geospatial neighborhood walkability, park proximity, road class, and Micron commute."""

    latitude: Optional[float] = None
    longitude: Optional[float] = None
    micron_distance_miles: Optional[float] = Field(
        default=None,
        description="Straight-line distance in miles to Micron Technology North San Jose",
    )
    micron_drive_minutes: Optional[int] = Field(
        default=None,
        description="Estimated driving time in minutes to Micron Technology North San Jose",
    )
    in_north_san_jose_focus: bool = False
    is_preferred_area: bool = False
    neighborhood_tier: str = Field(
        default="Standard",
        description="Preferred, Standard, or Not Preferred (e.g. SCU, Valley Fair, South/East SJ)",
    )
    neighborhood_note: Optional[str] = Field(
        default=None,
        description="Human-readable neighborhood classification (e.g. 'Preferred: North San Jose / Rivermark' or 'Near SCU student zone')",
    )
    avoided_zone_penalty: int = Field(
        default=0,
        description="Negative score adjustment for avoided zones (university, airport, mall traffic, South/East SJ, far from freeway)",
    )
    avoided_zone_reasons: list[str] = Field(
        default_factory=list,
        description="Specific reasons any avoided-zone penalty was applied",
    )
    nearest_freeway_miles: Optional[float] = Field(
        default=None,
        description="Approximate distance in miles to nearest major South Bay freeway interchange",
    )
    near_train_tracks: bool = Field(
        default=False,
        description="True when property sits immediately adjacent to train/rail tracks (hard rejection)",
    )
    nearest_rail_miles: Optional[float] = Field(
        default=None,
        description="Distance in miles to nearest South Bay rail/train track corridor",
    )
    nearest_rail_corridor: Optional[str] = Field(
        default=None,
        description="Name of the nearest rail corridor (e.g., Caltrain, UP Freight, VTA Light Rail)",
    )
    road_type: str = Field(
        default="unknown",
        description="residential, main_road, or unknown",
    )
    nearby_parks: list[str] = Field(
        default_factory=list,
        description="Parks/dog parks discovered within walkable or <5 min drive radius",
    )
    nearest_park_name: Optional[str] = None
    nearest_park_distance_miles: Optional[float] = None
    has_walkable_or_short_drive_park: Optional[bool] = Field(
        default=None,
        description="True if a park is within 1.5 mi walk or 2.5 mi (<5 min) drive",
    )
    safety_assessment: str = Field(
        default="Not yet verified",
        description="Summary of walkability, park access, and any text-based safety signals",
    )
    lookup_source: str = Field(
        default="none",
        description="openstreetmap, heuristic, or skipped",
    )


class ScoreResult(BaseModel):
    """Serializable deterministic scoring output for API & persistence layers."""

    is_eligible: bool
    rejection_reasons: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    score: int = 0
    score_breakdown: dict[str, int] = Field(default_factory=dict)
    price_per_sqft: Optional[float] = None
    dog_weight_limit_lbs: Optional[float] = None
    toto_eligible: bool = True
    scam_risk_score: int = 0
    scam_risk_level: str = "LOW"
    scam_flags: list[str] = Field(default_factory=list)


class ListingRecord(BaseModel):
    """Gold Layer: Deduplicated, scored, and application-tracked rental record."""

    id: int
    canonical_key: str
    normalized_address: Optional[str] = None
    parsed: ParsedRentalListing
    scoring: ScoreResult
    walkability: WalkabilityAssessment
    application_status: ApplicationStatus = ApplicationStatus.NEW
    applied_at: Optional[datetime] = None
    showing_at: Optional[datetime] = None
    is_favorite: bool = False
    contact_info: Optional[str] = None
    application_url: Optional[str] = None
    user_notes: Optional[str] = None
    source_urls: list[str] = Field(default_factory=list)
    source_platforms: list[str] = Field(default_factory=list)
    price_history: list[dict[str, Any]] = Field(default_factory=list)
    last_alerted_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime


class IngestResponse(BaseModel):
    """Response returned after ingesting, parsing, deduplicating, and scoring a listing."""

    listing: ListingRecord
    is_duplicate_merge: bool = False
    price_changed: bool = False
    previous_price: Optional[float] = None
    alerts_triggered: list[str] = Field(default_factory=list)
    sheets_synced: bool = False
    parser_mode: str = "gemini"


class ApplicationUpdateRequest(BaseModel):
    """Payload for updating application status, showing schedule, favorite flag, and notes."""

    application_status: Optional[ApplicationStatus] = None
    user_notes: Optional[str] = None
    applied_at: Optional[datetime] = None
    showing_at: Optional[datetime] = None
    clear_showing: bool = False
    is_favorite: Optional[bool] = None
    contact_info: Optional[str] = None
    application_url: Optional[str] = None


class SavedSearchSourceCreate(BaseModel):
    """Create a saved-search URL, Gmail query, or watch folder source for quick refresh."""

    name: str = Field(min_length=1, max_length=120)
    source_type: str = Field(
        description="One of: search_url, feed_json, gmail_query, watch_folder",
    )
    target: str = Field(
        min_length=1,
        description="Search URL, JSON feed URL, Gmail IMAP search subject/sender, or folder path",
    )
    platform: str = Field(default="Zillow")
    enabled: bool = True


class SavedSearchSourceOut(BaseModel):
    """Persisted automated listing source configuration."""

    id: int
    name: str
    source_type: str
    target: str
    platform: str
    enabled: bool
    last_pulled_at: Optional[datetime] = None
    last_status: Optional[str] = None
    created_at: datetime


class NotificationOut(BaseModel):
    """Alert record surfaced in the dashboard and sent via email."""

    id: int
    listing_id: Optional[int] = None
    alert_type: str
    title: str
    message: str
    email_sent: bool
    is_read: bool
    created_at: datetime


class RefreshSourceSummary(BaseModel):
    """Per-source diagnostics produced by a Quick Refresh Pull."""

    source_name: str
    source_type: str
    status: str
    candidates_found: int = 0
    new_listings: int = 0
    duplicates_merged: int = 0
    applied_updates: int = 0
    detail: Optional[str] = None


class RefreshPullResponse(BaseModel):
    """Aggregated report from running a Quick Refresh Pull."""

    started_at: datetime
    finished_at: datetime
    trigger_source: str = "manual"
    skipped_reason: Optional[str] = None
    location_label: Optional[str] = None
    sources_checked: int = 0
    new_listings: int = 0
    duplicates_merged: int = 0
    applied_matches_flagged: int = 0
    alerts_created: int = 0
    emails_sent: int = 0
    sheets_synced: bool = False
    source_summaries: list[RefreshSourceSummary] = Field(default_factory=list)


class SearchPreferencesSchema(BaseModel):
    """Editable user search criteria persisted in SQLite for map & scraping control."""

    location_query: str = Field(
        default="San Jose, CA",
        description="Target city, neighborhood, or 5-digit ZIP code",
    )
    radius_miles: float = Field(
        default=10.0,
        ge=1.0,
        le=50.0,
        description="Search radius in miles around the target location",
    )
    center_lat: Optional[float] = Field(default=37.3861)
    center_lon: Optional[float] = Field(default=-121.9235)
    max_monthly_rent: float = Field(default=4800.0, gt=0)
    min_bedrooms: int = Field(default=2, ge=0)
    min_bathrooms: float = Field(default=2.0, gt=0)
    toto_weight_lbs: float = Field(default=22.0, gt=0)
    dogs_required: bool = True
    home_types: list[str] = Field(
        default_factory=lambda: ["APARTMENT", "TOWNHOUSE", "SINGLE_FAMILY", "CONDO", "DUPLEX", "OTHER"]
    )
    enabled_platforms: list[str] = Field(
        default_factory=lambda: ["Craigslist", "Zumper", "Redfin", "Rent.com", "PadMapper", "Gmail Alert"]
    )
    schedule_cooldown_minutes: int = Field(
        default=60,
        ge=5,
        le=1440,
        description="Skip scheduled runs if another refresh ran within this many minutes",
    )
    max_listings_per_source: int = Field(
        default=8,
        ge=1,
        le=50,
        description="Maximum unseen listings to fetch per website on each refresh pull",
    )
    last_refresh_at: Optional[datetime] = None


class RefreshPullRequest(BaseModel):
    """Optional parameters for a targeted location, radius, or map-bounds refresh pull."""

    trigger_source: str = Field(
        default="manual",
        description="'manual' (dashboard/map/CLI — no email) or 'scheduled' (1 consolidated batch email)",
    )
    location_query: Optional[str] = Field(
        default=None,
        description="Override city or ZIP code for this pull (e.g. 'Santa Clara, CA' or '95134')",
    )
    radius_miles: Optional[float] = Field(default=None, ge=1.0, le=50.0)
    center_lat: Optional[float] = None
    center_lon: Optional[float] = None
    platforms: Optional[list[str]] = Field(
        default=None,
        description="Optional subset of platform names to scrape on this run",
    )
    max_listings_per_source: Optional[int] = Field(
        default=None,
        ge=1,
        le=50,
        description="Override how many unseen listings to fetch per source on this pull",
    )
    force: bool = Field(
        default=False,
        description="Bypass scheduled cooldown guard when explicitly requested",
    )
