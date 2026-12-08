"""Google Sheets Gold-Layer Synchronization Service.

Publishes deduplicated, scored, and application-tracked listings to a shared
Google Sheet for Kyle & Cindy's mobile house-hunting workflow.

Supports two authentication paths:
1. Google Cloud Service Account JSON (`GOOGLE_SERVICE_ACCOUNT_JSON`) via `gspread`.
2. Local `gsheets` CLI fallback (`SHEETS_USE_CLI_FALLBACK=true`) using the user's
   connected Antigravity Google account when no Service Account JSON exists.

Also supports two-way sync (`pull_notes_from_sheet`) so manual status or note
edits made in Google Sheets flow back into SQLite.
"""

from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db.models import SilverListing
from app.schemas import ApplicationStatus

logger = logging.getLogger(__name__)

LISTINGS_HEADERS = [
    "ID",
    "Score",
    "Eligible",
    "App Status",
    "Title",
    "Address",
    "City",
    "Listed Rent ($/mo)",
    "Effective Rent ($/mo)",
    "Move-In Deal",
    "Deal Reasoning",
    "Beds",
    "Baths",
    "Home Type",
    "SqFt",
    "$/SqFt",
    "Dogs OK (22lb Toto)",
    "Dog Notes",
    "Fenced Yard",
    "Laundry",
    "Parking",
    "Walk/Park Check",
    "Micron Dist (mi)",
    "Summary",
    "Pros",
    "Cons & Red Flags",
    "Source URLs",
    "Applied Date",
    "Showing Date",
    "Favorite",
    "Contact Info",
    "Notes",
    "Updated At",
]

APPLICATIONS_HEADERS = [
    "Listing ID",
    "App Status",
    "Title",
    "Address",
    "Rent ($/mo)",
    "Score",
    "Applied Date",
    "Last Alerted At",
    "Notes",
    "Source URL",
]


def _format_listing_row(row: SilverListing) -> list[Any]:
    """Convert a SilverListing ORM record into a flat Google Sheets row."""
    pros = json.loads(row.llm_pros_json or "[]")
    cons = json.loads(row.llm_cons_json or "[]")
    urls = json.loads(row.source_urls_json or "[]")
    walkability = json.loads(row.walkability_json or "{}")

    return [
        row.id,
        row.score,
        "YES" if row.is_eligible else "NO",
        row.application_status,
        row.title,
        row.address or "",
        row.city or "",
        round(row.price_monthly, 2),
        round(row.effective_price_monthly, 2) if row.effective_price_monthly else round(row.price_monthly, 2),
        row.concession_deal or "",
        row.deal_reasoning or "",
        row.bedrooms,
        row.bathrooms,
        row.home_type,
        row.square_feet or "",
        row.price_per_sqft if row.price_per_sqft is not None else "",
        "YES" if (row.dogs_allowed and row.toto_eligible) else "NO",
        row.dog_restrictions or "",
        "YES" if row.has_fenced_yard else "NO",
        row.laundry,
        row.parking,
        walkability.get("safety_assessment", ""),
        row.micron_distance_miles if row.micron_distance_miles is not None else "",
        row.llm_summary,
        " | ".join(pros),
        " | ".join(cons),
        "\n".join(urls),
        row.applied_at.strftime("%Y-%m-%d") if row.applied_at else "",
        row.showing_at.strftime("%Y-%m-%d %H:%M") if row.showing_at else "",
        "YES" if row.is_favorite else "",
        row.contact_info or "",
        row.user_notes or "",
        row.updated_at.strftime("%Y-%m-%d %H:%M") if row.updated_at else "",
    ]


def _format_application_row(row: SilverListing) -> list[Any]:
    """Convert an active/applied listing into a row for the Applications tab."""
    urls = json.loads(row.source_urls_json or "[]")
    return [
        row.id,
        row.application_status,
        row.title,
        row.address or "",
        round(row.price_monthly, 2),
        row.score,
        row.applied_at.strftime("%Y-%m-%d") if row.applied_at else "",
        row.last_alerted_at.strftime("%Y-%m-%d %H:%M") if row.last_alerted_at else "",
        row.user_notes or "",
        urls[0] if urls else "",
    ]


def _build_sheet_matrices(db: Session) -> tuple[list[list[Any]], list[list[Any]]]:
    """Query SQLite and assemble 2D matrices for `Listings` and `Applications` tabs."""
    all_listings = (
        db.query(SilverListing)
        .order_by(SilverListing.is_eligible.desc(), SilverListing.score.desc(), SilverListing.id.desc())
        .all()
    )
    listings_matrix = [LISTINGS_HEADERS] + [_format_listing_row(r) for r in all_listings]

    tracked_statuses = {
        ApplicationStatus.APPLIED.value,
        ApplicationStatus.TOURED.value,
        ApplicationStatus.WAITLISTED.value,
        ApplicationStatus.INTERESTED.value,
    }
    tracked = [r for r in all_listings if r.application_status in tracked_statuses]
    apps_matrix = [APPLICATIONS_HEADERS] + [_format_application_row(r) for r in tracked]
    return listings_matrix, apps_matrix


def _sync_via_gspread(
    sheet_id: str,
    creds_path: str,
    listings_matrix: list[list[Any]],
    apps_matrix: list[list[Any]],
) -> bool:
    """Push matrices to Google Sheets using `gspread` and a Service Account JSON."""
    import gspread

    client = gspread.service_account(filename=creds_path)
    spreadsheet = client.open_by_key(sheet_id)

    def _upsert_tab(title: str, data: list[list[Any]]) -> None:
        try:
            ws = spreadsheet.worksheet(title)
        except gspread.WorksheetNotFound:
            ws = spreadsheet.add_worksheet(title=title, rows=max(len(data) + 10, 50), cols=len(data[0]))
        ws.clear()
        ws.update(range_name="A1", values=data)

    _upsert_tab("Listings", listings_matrix)
    _upsert_tab("Applications", apps_matrix)
    return True


def _find_gsheets_executable() -> Optional[str]:
    """Locate `gsheets` on PATH or inside Antigravity's plugin bin directory."""
    on_path = shutil.which("gsheets")
    if on_path:
        return on_path
    home = Path.home()
    cmd_shim = home / ".gemini" / "antigravity" / "bin" / "gsheets.cmd"
    if cmd_shim.exists():
        return str(cmd_shim)
    bin_dir = home / ".gemini" / "antigravity" / "plugin_data" / "gsheets" / "bin"
    if bin_dir.exists():
        for exe in sorted(bin_dir.glob("gsheets-*.exe"), reverse=True):
            return str(exe)
    return None


def _sync_via_cli(
    sheet_id: str,
    listings_matrix: list[list[Any]],
    apps_matrix: list[list[Any]],
) -> bool:
    """Push matrices to Google Sheets using `gsheets mutate batch`."""
    gsheets_bin = _find_gsheets_executable()
    if not gsheets_bin:
        logger.info("gsheets CLI not found on PATH; skipping CLI sync fallback")
        return False

    ops = [
        {"op": "clear", "range": "Listings!A1:AG1000"},
        {"op": "write", "range": "Listings!A1", "data": listings_matrix},
        {"op": "clear", "range": "Applications!A1:J1000"},
        {"op": "write", "range": "Applications!A1", "data": apps_matrix},
    ]
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tmp:
        json.dump(ops, tmp)
        tmp_path = tmp.name

    try:
        proc = subprocess.run(
            [gsheets_bin, "mutate", "batch", sheet_id, "-f", tmp_path],
            capture_output=True,
            text=True,
            timeout=45,
            check=False,
        )
        if proc.returncode == 0:
            logger.info("Synced Rentora Gold matrix via gsheets CLI to %s", sheet_id)
            return True
        logger.warning("gsheets CLI sync returned code %s: %s", proc.returncode, proc.stderr)
        return False
    except FileNotFoundError:
        logger.info("gsheets CLI not found on PATH; skipping CLI sync fallback")
        return False
    except Exception as exc:
        logger.warning("gsheets CLI sync failed: %s", exc)
        return False
    finally:
        Path(tmp_path).unlink(missing_ok=True)


def sync_listings_to_sheet(
    db: Session,
    settings: Optional[Settings] = None,
) -> bool:
    """Synchronize Silver/Gold listings and active applications to Google Sheets."""
    cfg = settings or get_settings()
    if not cfg.google_sheet_id:
        logger.info("GOOGLE_SHEET_ID not set; skipping Google Sheets sync")
        return False

    listings_matrix, apps_matrix = _build_sheet_matrices(db)

    if cfg.google_service_account_json and Path(cfg.google_service_account_json).exists():
        try:
            return _sync_via_gspread(
                cfg.google_sheet_id,
                cfg.google_service_account_json,
                listings_matrix,
                apps_matrix,
            )
        except Exception as exc:
            logger.warning("gspread sync failed: %s", exc)
            return False

    if cfg.sheets_use_cli_fallback:
        return _sync_via_cli(cfg.google_sheet_id, listings_matrix, apps_matrix)

    logger.info("No Google Service Account JSON found and CLI fallback disabled; skipping sync")
    return False


def pull_notes_from_sheet(
    db: Session,
    settings: Optional[Settings] = None,
) -> int:
    """Two-way sync: read manual App Status & Notes edits from Google Sheets into SQLite."""
    cfg = settings or get_settings()
    if not cfg.google_sheet_id:
        return 0

    rows: list[dict[str, Any]] = []
    if cfg.google_service_account_json and Path(cfg.google_service_account_json).exists():
        try:
            import gspread

            client = gspread.service_account(filename=cfg.google_service_account_json)
            ws = client.open_by_key(cfg.google_sheet_id).worksheet("Listings")
            rows = ws.get_all_records()
        except Exception as exc:
            logger.warning("Failed reading notes via gspread: %s", exc)
            return 0
    else:
        return 0

    updated_count = 0
    valid_statuses = {status.value for status in ApplicationStatus}
    for record in rows:
        listing_id = record.get("ID")
        if not listing_id:
            continue
        listing = db.query(SilverListing).filter(SilverListing.id == int(listing_id)).first()
        if not listing:
            continue

        sheet_status = str(record.get("App Status", "")).strip().upper()
        sheet_notes = str(record.get("Notes", "")).strip() or None
        changed = False

        if sheet_status in valid_statuses and sheet_status != listing.application_status:
            listing.application_status = sheet_status
            if sheet_status == ApplicationStatus.APPLIED.value and listing.applied_at is None:
                listing.applied_at = datetime.now(timezone.utc)
            changed = True

        if sheet_notes is not None and sheet_notes != listing.user_notes:
            listing.user_notes = sheet_notes
            changed = True

        if changed:
            updated_count += 1

    if updated_count:
        db.commit()
    return updated_count
