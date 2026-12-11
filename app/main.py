"""FastAPI application entry point, REST API routes, and dashboard serving."""

import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
from typing import Optional

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db.database import SessionLocal, get_db, init_db
from app.db.models import BronzePayload, NotificationLog, SavedSearchSource, SilverListing
from app.schemas import (
    ApplicationStatus,
    ApplicationUpdateRequest,
    IngestResponse,
    ListingRecord,
    NotificationOut,
    RawListingInput,
    RefreshPullRequest,
    RefreshPullResponse,
    SavedSearchSourceCreate,
    SavedSearchSourceOut,
    SearchPreferencesSchema,
)
from app.services.deduplicator import deduplicate_existing_listings
from app.services.geo import (
    classify_neighborhood_zone,
    classify_road_type,
    estimate_drive_minutes,
    geocode_location,
    geocode_street_address,
    haversine_miles,
)
from app.services.ssl_utils import build_ssl_context
from app.services.scorer import ScoredRentalListing
from app.services.ingestor import (
    ingest_raw_listing,
    run_quick_refresh,
    seed_default_sources,
    silver_model_to_record,
)
from app.services.liveness import prune_dead_listings
from app.services.notifications import send_applied_tracking_digest
from app.services.preferences import (
    get_or_create_preferences,
    preferences_to_schema,
)
from app.services.sheets_sync import pull_notes_from_sheet, sync_listings_to_sheet

logger = logging.getLogger(__name__)
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


async def _background_refresh_loop(interval_minutes: int) -> None:
    """Optional background scheduler polling saved searches & Gmail alerts."""
    while True:
        await asyncio.sleep(interval_minutes * 60)
        db = SessionLocal()
        try:
            await run_quick_refresh(
                db,
                settings=get_settings(),
                request=RefreshPullRequest(trigger_source="scheduled"),
            )
        except Exception as exc:
            logger.warning("Background refresh pull encountered error: %s", exc)
        finally:
            db.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize SQLite tables, ensure watch directory exists, and start scheduler."""
    cfg = get_settings()
    init_db()
    cfg.inbox_path.mkdir(parents=True, exist_ok=True)
    db_seed = SessionLocal()
    try:
        seeded = seed_default_sources(db_seed, only_if_empty=True)
        if seeded:
            logger.info("Seeded %s default South Bay rental search sources", seeded)
    finally:
        db_seed.close()

    bg_task: Optional[asyncio.Task] = None
    if cfg.auto_refresh_interval_minutes > 0:
        bg_task = asyncio.create_task(
            _background_refresh_loop(cfg.auto_refresh_interval_minutes)
        )
        logger.info(
            "Started Rentora background auto-refresh every %s minutes",
            cfg.auto_refresh_interval_minutes,
        )

    yield

    if bg_task is not None:
        bg_task.cancel()
        with suppress(asyncio.CancelledError):
            await bg_task


app = FastAPI(
    title="Rentora — Rental Intelligence Pipeline",
    description=(
        "AI-powered rental ingestion, deduplication, deterministic scoring, "
        "application tracking, and Google Sheets sync for South Bay house hunting."
    ),
    version="1.0.0",
    lifespan=lifespan,
)

# Allow browser bookmarklet / Chrome extension requests from Zillow, HotPads, FB, etc.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health", tags=["System"])
def health_check() -> dict[str, str]:
    """Liveness probe for local checks and container healthchecks."""
    return {"status": "ok", "service": "rentora"}


@app.get("/", response_class=HTMLResponse, tags=["Dashboard"])
def dashboard(request: Request, cfg: Settings = Depends(get_settings)):
    """Serve the interactive Rentora Web Dashboard UI."""
    sheet_url = (
        f"https://docs.google.com/spreadsheets/d/{cfg.google_sheet_id}/edit"
        if cfg.google_sheet_id
        else None
    )
    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "app_name": cfg.app_name,
            "toto_weight_lbs": cfg.toto_weight_lbs,
            "max_monthly_rent": cfg.max_monthly_rent,
            "sheet_url": sheet_url,
            "target_cities": cfg.target_cities,
        },
    )


@app.post("/parse", response_model=IngestResponse, tags=["Ingestion"])
@app.post("/api/v1/ingest", response_model=IngestResponse, tags=["Ingestion"])
async def parse_and_ingest_listing(
    payload: RawListingInput,
    sync_sheets: Optional[bool] = Query(
        default=None,
        description="Override AUTO_SYNC_SHEETS for this request",
    ),
    db: Session = Depends(get_db),
    cfg: Settings = Depends(get_settings),
) -> IngestResponse:
    """Ingest raw listing text, extract structured facts, deduplicate, score, and alert."""
    return await ingest_raw_listing(db, payload, settings=cfg, sync_sheets=sync_sheets)


@app.post("/api/v1/refresh", response_model=RefreshPullResponse, tags=["Refresh"])
async def trigger_quick_refresh(
    payload: Optional[RefreshPullRequest] = Body(default=None),
    db: Session = Depends(get_db),
    cfg: Settings = Depends(get_settings),
) -> RefreshPullResponse:
    """Run a Quick Refresh Pull for the active criteria, city/ZIP, or map selection."""
    return await run_quick_refresh(db, settings=cfg, request=payload)


@app.get("/api/v1/preferences", response_model=SearchPreferencesSchema, tags=["Preferences"])
def get_search_preferences(
    db: Session = Depends(get_db),
    cfg: Settings = Depends(get_settings),
) -> SearchPreferencesSchema:
    """Return current editable search location, radius, home types, and website filters."""
    row = get_or_create_preferences(db, cfg)
    return preferences_to_schema(row)


@app.put("/api/v1/preferences", response_model=SearchPreferencesSchema, tags=["Preferences"])
async def update_search_preferences(
    payload: SearchPreferencesSchema,
    db: Session = Depends(get_db),
    cfg: Settings = Depends(get_settings),
) -> SearchPreferencesSchema:
    """Persist updated search criteria and geocode location_query if changed."""
    row = get_or_create_preferences(db, cfg)
    location_changed = payload.location_query.strip().lower() != row.location_query.strip().lower()

    row.location_query = payload.location_query.strip() or "San Jose, CA"
    row.radius_miles = payload.radius_miles
    if location_changed or payload.center_lat is None or payload.center_lon is None:
        geo = await geocode_location(row.location_query, settings=cfg)
        row.center_lat = geo["lat"]
        row.center_lon = geo["lon"]
    else:
        row.center_lat = payload.center_lat
        row.center_lon = payload.center_lon

    row.max_monthly_rent = payload.max_monthly_rent
    row.min_bedrooms = payload.min_bedrooms
    row.min_bathrooms = payload.min_bathrooms
    row.toto_weight_lbs = payload.toto_weight_lbs
    row.dogs_required = payload.dogs_required
    row.home_types_json = json.dumps(payload.home_types)
    row.enabled_platforms_json = json.dumps(payload.enabled_platforms)
    row.schedule_cooldown_minutes = payload.schedule_cooldown_minutes
    row.max_listings_per_source = payload.max_listings_per_source
    db.commit()
    db.refresh(row)
    return preferences_to_schema(row)


@app.get("/api/v1/geo/lookup", tags=["Preferences"])
async def lookup_location_coords(
    q: str = Query(..., min_length=2),
    cfg: Settings = Depends(get_settings),
) -> dict:
    """Geocode a city or ZIP code for framing the interactive map."""
    return await geocode_location(q, settings=cfg)


@app.get("/api/v1/listings", response_model=list[ListingRecord], tags=["Listings"])
def list_listings(
    eligible_only: bool = Query(default=False),
    applied_only: bool = Query(default=False),
    status: Optional[ApplicationStatus] = Query(default=None),
    city: Optional[str] = Query(default=None),
    min_score: Optional[int] = Query(default=None),
    max_rent: Optional[float] = Query(default=None),
    db: Session = Depends(get_db),
) -> list[ListingRecord]:
    """Return deduplicated, scored Gold listings sorted by eligibility and score."""
    query = db.query(SilverListing)
    if eligible_only:
        query = query.filter(SilverListing.is_eligible.is_(True))
    if applied_only:
        query = query.filter(
            SilverListing.application_status.in_(
                [
                    ApplicationStatus.APPLIED.value,
                    ApplicationStatus.WAITLISTED.value,
                    ApplicationStatus.TOURED.value,
                ]
            )
        )
    if status is not None:
        query = query.filter(SilverListing.application_status == status.value)
    if city:
        query = query.filter(SilverListing.city.ilike(f"%{city.strip()}%"))
    if min_score is not None:
        query = query.filter(SilverListing.score >= min_score)
    if max_rent is not None:
        query = query.filter(SilverListing.price_monthly <= max_rent)

    rows = query.order_by(
        SilverListing.is_eligible.desc(),
        SilverListing.score.desc(),
        SilverListing.updated_at.desc(),
    ).all()
    return [silver_model_to_record(row) for row in rows]


@app.post("/api/v1/listings/deduplicate", tags=["Listings"])
def run_existing_deduplication(
    db: Session = Depends(get_db),
    cfg: Settings = Depends(get_settings),
) -> dict[str, int]:
    """Merge any cross-platform duplicate rows currently stored in SQLite."""
    merged = deduplicate_existing_listings(db, settings=cfg)
    if merged and cfg.auto_sync_sheets:
        sync_listings_to_sheet(db, settings=cfg)
    return {"duplicates_merged": merged}


@app.post("/api/v1/listings/rescore", tags=["Listings"])
def rescore_all_listings(
    db: Session = Depends(get_db),
    cfg: Settings = Depends(get_settings),
) -> dict[str, int]:
    """Re-evaluate neighborhood zones, road types, Micron commute, and scores for all listings."""
    from app.db.models import BronzePayload
    from app.schemas import ParsedRentalListing, WalkabilityAssessment
    from app.services.geo import assess_rail_track_proximity
    from app.services.parser import detect_furnished_only
    from app.services.scam_detector import assess_scam_risk

    rows = db.query(SilverListing).all()
    bronze_map: dict[int, str] = {}
    for br in db.query(BronzePayload).filter(BronzePayload.listing_id.isnot(None)).all():
        if br.listing_id is not None and br.listing_id not in bronze_map:
            bronze_map[br.listing_id] = br.raw_text or ""

    for row in rows:
        raw_bronze = bronze_map.get(row.id, "") or (row.llm_summary or "")
        walk_dict = json.loads(row.walkability_json or "{}")
        walk = WalkabilityAssessment.model_validate(walk_dict)
        if walk.latitude is not None and walk.longitude is not None:
            walk.micron_distance_miles = haversine_miles(
                walk.latitude, walk.longitude, cfg.micron_lat, cfg.micron_lon
            )
            walk.micron_drive_minutes = estimate_drive_minutes(walk.micron_distance_miles)
        elif row.micron_distance_miles is not None:
            walk.micron_distance_miles = row.micron_distance_miles
            walk.micron_drive_minutes = estimate_drive_minutes(row.micron_distance_miles)

        exact_geo = walk.lookup_source in {"arcgis", "openstreetmap"}
        is_pref, tier, note, avoid_pen, avoid_reasons, fwy_mi = classify_neighborhood_zone(
            row.city, row.zip_code, walk.latitude, walk.longitude, row.llm_summary, exact_coords=exact_geo
        )
        near_rail, rail_mi, rail_corridor, _, _ = assess_rail_track_proximity(
            walk.latitude, walk.longitude, exact_coords=exact_geo, raw_text=row.llm_summary or ""
        )
        walk.is_preferred_area = is_pref
        walk.neighborhood_tier = tier
        walk.neighborhood_note = note
        walk.avoided_zone_penalty = avoid_pen
        walk.avoided_zone_reasons = avoid_reasons
        walk.nearest_freeway_miles = fwy_mi
        walk.near_train_tracks = near_rail
        walk.nearest_rail_miles = rail_mi
        walk.nearest_rail_corridor = rail_corridor
        walk.road_type = classify_road_type(row.address, row.llm_summary)

        # Re-evaluate furnished-only / Actual Home detection across stored title, summary, and URLs
        row.is_furnished_only = bool(row.is_furnished_only) or detect_furnished_only(
            raw_bronze,
            title=row.title or "",
            source_url=row.source_urls_json or "",
        )

        parsed = ParsedRentalListing(
            title=row.title,
            address=row.address,
            city=row.city,
            state=row.state,
            zip_code=row.zip_code,
            price_monthly=row.price_monthly,
            concession_deal=row.concession_deal,
            effective_price_monthly=row.effective_price_monthly,
            deal_reasoning=row.deal_reasoning,
            bedrooms=row.bedrooms,
            bathrooms=row.bathrooms,
            home_type=row.home_type,
            square_feet=row.square_feet,
            dogs_allowed=row.dogs_allowed,
            dog_restrictions=row.dog_restrictions,
            has_fenced_yard=row.has_fenced_yard,
            is_furnished_only=row.is_furnished_only,
            laundry=row.laundry,
            parking=row.parking,
            llm_summary=row.llm_summary,
            llm_pros=json.loads(row.llm_pros_json or "[]"),
            llm_cons_and_red_flags=json.loads(row.llm_cons_json or "[]"),
        )
        platforms = json.loads(row.source_platforms_json or "[]")
        scam_score, scam_level, scam_flags = assess_scam_risk(
            parsed,
            raw_text=raw_bronze,
            source_platforms=platforms,
            db=db,
            exclude_listing_id=row.id,
        )
        scored = ScoredRentalListing(
            parsed,
            raw_text=raw_bronze,
            walkability=walk,
            settings=cfg,
            scam_risk_score=scam_score,
            scam_risk_level=scam_level,
            scam_flags=scam_flags,
        )
        res = scored.to_score_result()
        row.walkability_json = walk.model_dump_json()
        row.micron_distance_miles = walk.micron_distance_miles
        row.is_eligible = res.is_eligible
        row.rejection_reasons_json = json.dumps(res.rejection_reasons)
        row.warnings_json = json.dumps(res.warnings)
        row.score = res.score
        row.score_breakdown_json = json.dumps(res.score_breakdown)
        row.price_per_sqft = res.price_per_sqft
        row.scam_risk_score = res.scam_risk_score
        row.scam_risk_level = res.scam_risk_level
        row.scam_flags_json = json.dumps(res.scam_flags)

    db.commit()
    if cfg.auto_sync_sheets:
        sync_listings_to_sheet(db, settings=cfg)
    return {"rescored": len(rows)}


@app.post("/api/v1/listings/regeocode", tags=["Listings"])
async def regeocode_all_listings(
    force_all: bool = Query(default=False, description="Re-geocode even listings already geocoded via ArcGIS/OSM"),
    db: Session = Depends(get_db),
    cfg: Settings = Depends(get_settings),
) -> dict[str, int]:
    """Re-geocode stored listing addresses to exact rooftop coordinates and rescore."""
    import httpx
    from app.schemas import WalkabilityAssessment

    rows = db.query(SilverListing).all()
    to_fix: list[tuple[SilverListing, str, WalkabilityAssessment]] = []
    for row in rows:
        walk = WalkabilityAssessment.model_validate(json.loads(row.walkability_json or "{}"))
        if not force_all and walk.lookup_source in {"arcgis", "openstreetmap"} and walk.latitude is not None:
            continue
        if not row.address and not row.zip_code:
            continue
        parts = [p for p in (row.address, row.city, row.state or "CA", row.zip_code) if p]
        if parts:
            to_fix.append((row, ", ".join(parts) + ", USA", walk))

    semaphore = asyncio.Semaphore(8)
    headers = {"User-Agent": "Rentora-SouthBay-RentalPipeline/1.0 (local-research-app)"}

    async def _lookup(client: httpx.AsyncClient, query: str):
        async with semaphore:
            return await geocode_street_address(client, query)

    geocoded_count = 0
    if to_fix:
        async with httpx.AsyncClient(
            timeout=10.0,
            headers=headers,
            verify=build_ssl_context(),
        ) as client:
            results = await asyncio.gather(*(_lookup(client, q) for _, q, _ in to_fix))

        for (row, _, walk), (coords, src) in zip(to_fix, results):
            if coords is not None:
                walk.latitude, walk.longitude = coords
                walk.lookup_source = src
                row.walkability_json = walk.model_dump_json()
                geocoded_count += 1
        db.commit()

    rescore_res = rescore_all_listings(db=db, cfg=cfg)
    return {"geocoded": geocoded_count, "rescored": rescore_res["rescored"]}


@app.post("/api/v1/listings/check-dead", tags=["Listings"])
async def check_and_prune_dead_listings(
    remove_dead: bool = Query(default=True, description="Remove listings whose links are confirmed dead/expired"),
    include_applied: bool = Query(default=False, description="Also remove APPLIED/TOURED/showing listings if dead"),
    db: Session = Depends(get_db),
    cfg: Settings = Depends(get_settings),
) -> dict:
    """Verify whether listing URLs are still live and remove expired/deleted posts."""
    report = await prune_dead_listings(
        db,
        settings=cfg,
        remove_dead=remove_dead,
        include_applied=include_applied,
    )
    if report["removed"] > 0 and cfg.auto_sync_sheets:
        sync_listings_to_sheet(db, settings=cfg)
    return report


@app.delete("/api/v1/listings/{listing_id}", tags=["Listings"])
def delete_listing(
    listing_id: int,
    db: Session = Depends(get_db),
    cfg: Settings = Depends(get_settings),
) -> dict[str, bool]:
    """Manually delete a single dead or unwanted listing."""
    row = db.query(SilverListing).filter(SilverListing.id == listing_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Listing not found")
    db.query(NotificationLog).filter(NotificationLog.listing_id == row.id).delete()
    db.query(BronzePayload).filter(BronzePayload.listing_id == row.id).update(
        {BronzePayload.listing_id: None}
    )
    db.delete(row)
    db.commit()
    if cfg.auto_sync_sheets:
        sync_listings_to_sheet(db, settings=cfg)
    return {"ok": True}


@app.get("/api/v1/listings/{listing_id}", response_model=ListingRecord, tags=["Listings"])
def get_listing(listing_id: int, db: Session = Depends(get_db)) -> ListingRecord:
    """Fetch a single listing record by ID."""
    row = db.query(SilverListing).filter(SilverListing.id == listing_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Listing not found")
    return silver_model_to_record(row)


@app.patch(
    "/api/v1/listings/{listing_id}/application",
    response_model=ListingRecord,
    tags=["Applications"],
)
def update_listing_application(
    listing_id: int,
    update: ApplicationUpdateRequest,
    db: Session = Depends(get_db),
    cfg: Settings = Depends(get_settings),
) -> ListingRecord:
    """Update application status, showing date/time, favorite flag, contact, and notes."""
    row = db.query(SilverListing).filter(SilverListing.id == listing_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Listing not found")

    if update.application_status is not None:
        row.application_status = update.application_status.value
    if update.user_notes is not None:
        row.user_notes = update.user_notes
    if update.is_favorite is not None:
        row.is_favorite = update.is_favorite
    if update.contact_info is not None:
        row.contact_info = update.contact_info.strip() or None
    if update.application_url is not None:
        row.application_url = update.application_url.strip() or None

    if update.clear_showing:
        row.showing_at = None
    elif update.showing_at is not None:
        row.showing_at = update.showing_at

    if update.applied_at is not None:
        row.applied_at = update.applied_at
    elif (
        update.application_status == ApplicationStatus.APPLIED
        and row.applied_at is None
    ):
        row.applied_at = datetime.now(timezone.utc)

    db.commit()
    db.refresh(row)

    if cfg.auto_sync_sheets:
        sync_listings_to_sheet(db, settings=cfg)

    return silver_model_to_record(row)


@app.get("/api/v1/notifications", response_model=list[NotificationOut], tags=["Notifications"])
def list_notifications(
    unread_only: bool = Query(default=False),
    db: Session = Depends(get_db),
) -> list[NotificationOut]:
    """List dashboard & email notifications (newest first)."""
    query = db.query(NotificationLog)
    if unread_only:
        query = query.filter(NotificationLog.is_read.is_(False))
    rows = query.order_by(NotificationLog.created_at.desc()).limit(100).all()
    return [
        NotificationOut(
            id=r.id,
            listing_id=r.listing_id,
            alert_type=r.alert_type,
            title=r.title,
            message=r.message,
            email_sent=r.email_sent,
            is_read=r.is_read,
            created_at=r.created_at,
        )
        for r in rows
    ]


@app.post("/api/v1/notifications/{notification_id}/read", tags=["Notifications"])
def mark_notification_read(
    notification_id: int,
    db: Session = Depends(get_db),
) -> dict[str, bool]:
    """Mark a notification as read in the dashboard."""
    row = db.query(NotificationLog).filter(NotificationLog.id == notification_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Notification not found")
    row.is_read = True
    db.commit()
    return {"ok": True}


@app.post("/api/v1/notifications/read-all", tags=["Notifications"])
def mark_all_notifications_read(db: Session = Depends(get_db)) -> dict[str, int]:
    """Dismiss (mark as read) all unread dashboard notifications."""
    updated = (
        db.query(NotificationLog)
        .filter(NotificationLog.is_read.is_(False))
        .update({NotificationLog.is_read: True})
    )
    db.commit()
    return {"dismissed": updated}


@app.delete("/api/v1/notifications", tags=["Notifications"])
def clear_all_notifications(db: Session = Depends(get_db)) -> dict[str, int]:
    """Permanently clear all notifications from the dashboard feed."""
    deleted = db.query(NotificationLog).delete()
    db.commit()
    return {"cleared": deleted}


@app.post("/api/v1/notifications/applied-digest", tags=["Notifications"])
def trigger_applied_digest(
    db: Session = Depends(get_db),
    cfg: Settings = Depends(get_settings),
) -> dict[str, object]:
    """Email a summary of all eligible listings with active applications."""
    count, email_sent = send_applied_tracking_digest(db, settings=cfg)
    return {"applied_matching_count": count, "email_sent": email_sent}


@app.get("/api/v1/sources", response_model=list[SavedSearchSourceOut], tags=["Sources"])
def list_sources(db: Session = Depends(get_db)) -> list[SavedSearchSourceOut]:
    """List configured automated listing sources."""
    rows = db.query(SavedSearchSource).order_by(SavedSearchSource.id.asc()).all()
    return [
        SavedSearchSourceOut(
            id=r.id,
            name=r.name,
            source_type=r.source_type,
            target=r.target,
            platform=r.platform,
            enabled=r.enabled,
            last_pulled_at=r.last_pulled_at,
            last_status=r.last_status,
            created_at=r.created_at,
        )
        for r in rows
    ]


@app.post("/api/v1/sources", response_model=SavedSearchSourceOut, tags=["Sources"])
def create_source(
    payload: SavedSearchSourceCreate,
    db: Session = Depends(get_db),
) -> SavedSearchSourceOut:
    """Register a new saved-search URL, JSON feed, Gmail query, or watch folder."""
    allowed_types = {"search_url", "feed_json", "gmail_query", "watch_folder"}
    if payload.source_type not in allowed_types:
        raise HTTPException(
            status_code=400,
            detail=f"source_type must be one of {sorted(allowed_types)}",
        )
    row = SavedSearchSource(
        name=payload.name,
        source_type=payload.source_type,
        target=payload.target,
        platform=payload.platform,
        enabled=payload.enabled,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return SavedSearchSourceOut(
        id=row.id,
        name=row.name,
        source_type=row.source_type,
        target=row.target,
        platform=row.platform,
        enabled=row.enabled,
        last_pulled_at=row.last_pulled_at,
        last_status=row.last_status,
        created_at=row.created_at,
    )


@app.delete("/api/v1/sources/{source_id}", tags=["Sources"])
def delete_source(source_id: int, db: Session = Depends(get_db)) -> dict[str, bool]:
    """Delete an automated listing source by ID."""
    row = db.query(SavedSearchSource).filter(SavedSearchSource.id == source_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Source not found")
    db.delete(row)
    db.commit()
    return {"ok": True}


@app.post("/api/v1/sources/seed-defaults", tags=["Sources"])
def seed_south_bay_defaults(db: Session = Depends(get_db)) -> dict[str, int]:
    """Add any missing curated South Bay rental sources (Redfin, Craigslist, Zumper, Rent.com, PadMapper, Gmail)."""
    added = seed_default_sources(db, only_if_empty=False)
    return {"added": added}


@app.post("/api/v1/sheets/sync", tags=["Google Sheets"])
def manual_sheets_sync(
    pull_notes: bool = Query(default=False, description="Also pull sheet edits back into SQLite"),
    db: Session = Depends(get_db),
    cfg: Settings = Depends(get_settings),
) -> dict[str, object]:
    """Manually synchronize Gold listings to Google Sheets (and optionally pull edits)."""
    pulled = pull_notes_from_sheet(db, settings=cfg) if pull_notes else 0
    synced = sync_listings_to_sheet(db, settings=cfg)
    return {"synced": synced, "notes_pulled": pulled, "sheet_id": cfg.google_sheet_id}
