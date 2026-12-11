"""SQLAlchemy ORM models implementing Bronze, Silver, and Operational tables."""

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.database import Base


def utcnow() -> datetime:
    """Return timezone-aware UTC timestamp."""
    return datetime.now(timezone.utc)


class BronzePayload(Base):
    """Bronze Layer: Immutable raw listing capture (HTML/text + origin metadata)."""

    __tablename__ = "bronze_payloads"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    source_url: Mapped[str] = mapped_column(String(1024), nullable=False, index=True)
    source_platform: Mapped[str] = mapped_column(String(100), nullable=False)
    ingest_channel: Mapped[str] = mapped_column(String(50), nullable=False, default="manual")
    raw_text: Mapped[str] = mapped_column(Text, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    listing_id: Mapped[Optional[int]] = mapped_column(ForeignKey("silver_listings.id"), nullable=True)

    listing: Mapped[Optional["SilverListing"]] = relationship(back_populates="bronze_payloads")


class SilverListing(Base):
    """Silver/Gold Master Entity: Deduplicated, parsed, scored, and tracked rental listing."""

    __tablename__ = "silver_listings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    canonical_key: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    normalized_address: Mapped[Optional[str]] = mapped_column(String(512), nullable=True, index=True)

    # Core extracted attributes
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    address: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    city: Mapped[Optional[str]] = mapped_column(String(120), nullable=True, index=True)
    state: Mapped[Optional[str]] = mapped_column(String(2), nullable=True)
    zip_code: Mapped[Optional[str]] = mapped_column(String(10), nullable=True, index=True)
    price_monthly: Mapped[float] = mapped_column(Float, nullable=False)
    concession_deal: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    effective_price_monthly: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    deal_reasoning: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    bedrooms: Mapped[int] = mapped_column(Integer, nullable=False)
    bathrooms: Mapped[float] = mapped_column(Float, nullable=False)
    home_type: Mapped[str] = mapped_column(String(32), nullable=False, default="OTHER")
    square_feet: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    dogs_allowed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    dog_restrictions: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    dog_weight_limit_lbs: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    toto_eligible: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    has_fenced_yard: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_furnished_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    laundry: Mapped[str] = mapped_column(String(50), nullable=False, default="UNKNOWN")
    parking: Mapped[str] = mapped_column(String(50), nullable=False, default="UNKNOWN")
    llm_summary: Mapped[str] = mapped_column(Text, nullable=False)
    llm_pros_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    llm_cons_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")

    # Deterministic scoring fields
    is_eligible: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, index=True)
    rejection_reasons_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    warnings_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    score: Mapped[int] = mapped_column(Integer, nullable=False, default=0, index=True)
    score_breakdown_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    price_per_sqft: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Geospatial / Walkability metadata
    walkability_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    micron_distance_miles: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Cross-platform provenance & price history
    source_urls_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    source_platforms_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    price_history_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")

    # Scam Shield screening results
    scam_risk_score: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    scam_risk_level: Mapped[str] = mapped_column(String(16), nullable=False, default="LOW")
    scam_flags_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")

    # Application tracking & alerts
    application_status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="NEW",
        index=True,
    )
    applied_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    showing_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    is_favorite: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    contact_info: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    application_url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    user_notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    last_alerted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        onupdate=utcnow,
        nullable=False,
    )

    bronze_payloads: Mapped[list[BronzePayload]] = relationship(back_populates="listing")
    notifications: Mapped[list["NotificationLog"]] = relationship(back_populates="listing")


class SavedSearchSource(Base):
    """Configured automated ingestion source polled during Quick Refresh Pulls."""

    __tablename__ = "saved_search_sources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    source_type: Mapped[str] = mapped_column(String(40), nullable=False)
    target: Mapped[str] = mapped_column(String(1024), nullable=False)
    platform: Mapped[str] = mapped_column(String(80), nullable=False, default="Zillow")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    last_pulled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_status: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class NotificationLog(Base):
    """Persistent alert log for new matches and already-applied listing updates."""

    __tablename__ = "notification_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    listing_id: Mapped[Optional[int]] = mapped_column(ForeignKey("silver_listings.id"), nullable=True, index=True)
    alert_type: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    email_sent: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_read: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    listing: Mapped[Optional[SilverListing]] = relationship(back_populates="notifications")


class SearchPreferences(Base):
    """Singleton row persisting editable search location, radius, criteria, and refresh cooldown."""

    __tablename__ = "search_preferences"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    location_query: Mapped[str] = mapped_column(String(200), nullable=False, default="San Jose, CA")
    radius_miles: Mapped[float] = mapped_column(Float, nullable=False, default=10.0)
    center_lat: Mapped[Optional[float]] = mapped_column(Float, nullable=True, default=37.3861)
    center_lon: Mapped[Optional[float]] = mapped_column(Float, nullable=True, default=-121.9235)
    max_monthly_rent: Mapped[float] = mapped_column(Float, nullable=False, default=4800.0)
    min_bedrooms: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    min_bathrooms: Mapped[float] = mapped_column(Float, nullable=False, default=2.0)
    toto_weight_lbs: Mapped[float] = mapped_column(Float, nullable=False, default=22.0)
    dogs_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    home_types_json: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default='["APARTMENT", "TOWNHOUSE", "SINGLE_FAMILY", "CONDO", "DUPLEX", "OTHER"]',
    )
    enabled_platforms_json: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default='["Craigslist", "Zumper", "Redfin", "Rent.com", "PadMapper", "Gmail Alert"]',
    )
    schedule_cooldown_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=60)
    max_listings_per_source: Mapped[int] = mapped_column(Integer, nullable=False, default=8)
    last_refresh_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        onupdate=utcnow,
        nullable=False,
    )
