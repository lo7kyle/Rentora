"""Application configuration loaded from environment variables and `.env`.

Centralizes all runtime settings for the Rentora pipeline:
- Gemini API structured extraction settings
- Household hard-filter thresholds (Toto's 22 lb weight, $4,800/mo budget)
- South Bay / North San Jose Micron proximity & price/sqft baseline
- OpenStreetMap Nominatim/Overpass geospatial walkability lookup
- Google Sheets Gold-layer synchronization
- Email & dashboard notification preferences
- Automated Gmail IMAP / Saved Search URL refresh settings
"""

from functools import lru_cache
from pathlib import Path
from typing import Optional

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Typed application settings backed by `.env` and OS environment."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Project Metadata ---
    app_name: str = "Rentora — Rental Intelligence Pipeline"
    app_version: str = "1.0.0"

    # --- AI / Gemini Extraction ---
    gemini_api_key: Optional[str] = Field(
        default=None,
        description="Google Gemini API key for zero-temperature structured extraction",
    )
    gemini_model: str = Field(
        default="gemini-3.5-flash-lite",
        description="Gemini model identifier supporting JSON response_json_schema",
    )

    # --- Local SQLite / SQLAlchemy Persistence ---
    database_url: str = Field(
        default="sqlite:///./data/rentora.db",
        description="SQLAlchemy database connection URI",
    )

    # --- Kyle, Cindy & Toto Search Criteria ---
    toto_weight_lbs: float = Field(
        default=22.0,
        gt=0,
        description="Toto's weight in pounds used to detect disqualifying weight caps",
    )
    max_monthly_rent: float = Field(
        default=4800.0,
        gt=0,
        description="Maximum acceptable monthly rent in USD",
    )
    min_bedrooms: int = Field(
        default=2,
        ge=0,
        description="Minimum required bedroom count",
    )
    min_bathrooms: float = Field(
        default=2.0,
        gt=0,
        description="Minimum required bathroom count",
    )
    baseline_price_per_sqft: float = Field(
        default=2.85,
        gt=0,
        description="South Bay neighborhood baseline $/sqft for inverse linear normalization",
    )
    micron_lat: float = Field(
        default=37.3861,
        description="Latitude of Micron Technology North San Jose anchor",
    )
    micron_lon: float = Field(
        default=-121.9235,
        description="Longitude of Micron Technology North San Jose anchor",
    )
    target_cities: str = Field(
        default="San Jose,North San Jose,Santa Clara,Milpitas,Sunnyvale,Campbell,Mountain View",
        description="Comma-separated target South Bay cities",
    )

    # --- Geospatial Park & Walkability Verification (OpenStreetMap) ---
    enable_geo_lookup: bool = Field(
        default=True,
        description="Whether to query Nominatim & Overpass API for nearby parks",
    )
    walkable_park_radius_miles: float = Field(
        default=1.5,
        gt=0,
        description="Walking distance radius (1-2 miles) for safe park verification",
    )
    driveable_park_radius_miles: float = Field(
        default=2.5,
        gt=0,
        description="Short (<5 min) drive radius for nearby parks",
    )
    geo_timeout_seconds: float = Field(
        default=8.0,
        gt=0,
        description="HTTP timeout for Nominatim/Overpass calls",
    )

    # --- Entity Resolution ---
    dedup_similarity_threshold: float = Field(
        default=85.0,
        ge=0,
        le=100,
        description="Minimum rapidfuzz token_set_ratio (0-100) to treat two addresses as duplicates",
    )

    # --- Google Sheets Gold-Layer Sync ---
    google_sheet_id: Optional[str] = Field(
        default=None,
        description="Target Google Spreadsheet ID",
    )
    google_service_account_json: Optional[str] = Field(
        default=None,
        description="Path to Google Cloud Service Account credentials JSON file",
    )
    sheets_use_cli_fallback: bool = Field(
        default=False,
        description="If true and no service account is configured, invoke `gsheets` CLI",
    )
    auto_sync_sheets: bool = Field(
        default=True,
        description="Automatically push eligible/applied updates to Google Sheets",
    )

    # --- Notifications (Email + Dashboard) ---
    alert_recipients: str = Field(
        default="lo7kyle@gmail.com",
        description="Comma-separated email addresses to alert on matches/applied updates",
    )
    min_alert_score: int = Field(
        default=65,
        description="Minimum composite score required to trigger a NEW_MATCH alert",
    )
    smtp_host: str = Field(default="smtp.gmail.com")
    smtp_port: int = Field(default=587)
    smtp_user: Optional[str] = Field(default=None)
    smtp_password: Optional[str] = Field(default=None)
    smtp_from: Optional[str] = Field(default=None)

    # --- Automated Refresh Pull (Gmail IMAP, Saved Search URLs, Inbox Folder) ---
    gmail_imap_enabled: bool = Field(default=False)
    gmail_imap_host: str = Field(default="imap.gmail.com")
    gmail_imap_user: Optional[str] = Field(default=None)
    gmail_imap_password: Optional[str] = Field(default=None)
    gmail_search_days_back: int = Field(default=7, ge=1, le=90)
    auto_refresh_interval_minutes: int = Field(
        default=0,
        ge=0,
        description="Background auto-refresh interval in minutes (0 disables background loop)",
    )
    inbox_watch_dir: str = Field(
        default="./data/inbox",
        description="Local folder scanned during refresh pulls for .txt/.html/.json listing files",
    )

    @field_validator("target_cities", mode="before")
    @classmethod
    def _clean_cities(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @property
    def target_city_list(self) -> list[str]:
        """Return normalized lowercase list of target South Bay cities."""
        return [c.strip().lower() for c in self.target_cities.split(",") if c.strip()]

    @property
    def recipient_list(self) -> list[str]:
        """Return cleaned list of email alert recipients."""
        return [e.strip() for e in self.alert_recipients.split(",") if e.strip()]

    @property
    def inbox_path(self) -> Path:
        """Resolved Path for local drop-folder ingestion."""
        return Path(self.inbox_watch_dir)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return a cached Settings instance (call `.cache_clear()` in tests if overriding)."""
    return Settings()
