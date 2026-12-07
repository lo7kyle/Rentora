"""Quick Refresh Pull CLI script.

Run directly from terminal or Windows Task Scheduler to pull new listings
from Gmail alerts, saved search URLs, and `./data/inbox`, score & deduplicate
them, trigger alerts (including applied-listing tracking), and sync to Sheets.

Usage:
    .\.venv\Scripts\python.exe scripts/quick_refresh.py
"""

import asyncio
import json
from pathlib import Path
import sys

# Ensure repository root is importable when invoked as `python scripts/quick_refresh.py`
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.config import get_settings
from app.db.database import SessionLocal, init_db
from app.services.ingestor import run_quick_refresh, seed_default_sources


async def _run() -> int:
    cfg = get_settings()
    init_db()
    cfg.inbox_path.mkdir(parents=True, exist_ok=True)
    db = SessionLocal()
    try:
        seed_default_sources(db, only_if_empty=True)
        summary = await run_quick_refresh(db, settings=cfg)
        print(json.dumps(summary.model_dump(mode="json"), indent=2))
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_run()))
