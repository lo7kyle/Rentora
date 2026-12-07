"""Quick Refresh Pull CLI script.

Run directly from terminal or Windows Task Scheduler to pull new listings
for your target city/ZIP & selected websites, score & deduplicate them,
and sync to Google Sheets.

Email Behavior:
- Manual run (default): logs alerts to the dashboard, sends NO email.
- Scheduled run (`--scheduled`): enforces the 1-hour cooldown guard and sends
  ONE consolidated batch digest email if any new matches or applied updates hit.

Usage:
    .\.venv\Scripts\python.exe scripts/quick_refresh.py
    .\.venv\Scripts\python.exe scripts/quick_refresh.py --scheduled
    .\.venv\Scripts\python.exe scripts/quick_refresh.py --location "Santa Clara, CA" --radius 5
"""

import argparse
import asyncio
import json
from pathlib import Path
import sys

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.config import get_settings
from app.db.database import SessionLocal, init_db
from app.schemas import RefreshPullRequest
from app.services.ingestor import run_quick_refresh, seed_default_sources


async def _run(args: argparse.Namespace) -> int:
    cfg = get_settings()
    init_db()
    cfg.inbox_path.mkdir(parents=True, exist_ok=True)
    db = SessionLocal()
    try:
        seed_default_sources(db, only_if_empty=True)
        req = RefreshPullRequest(
            trigger_source="scheduled" if args.scheduled else "manual",
            location_query=args.location,
            radius_miles=args.radius,
            force=args.force,
        )
        summary = await run_quick_refresh(db, settings=cfg, request=req)
        print(json.dumps(summary.model_dump(mode="json"), indent=2))
        return 0
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Rentora Quick Refresh Pull.")
    parser.add_argument(
        "--scheduled",
        action="store_true",
        help="Run in scheduled mode (enforces cooldown and sends 1 batch email if new hits).",
    )
    parser.add_argument("--location", default=None, help="Target city or ZIP code (e.g. '95134').")
    parser.add_argument("--radius", type=float, default=None, help="Search radius in miles.")
    parser.add_argument("--force", action="store_true", help="Bypass scheduled cooldown window.")
    args = parser.parse_args()
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
