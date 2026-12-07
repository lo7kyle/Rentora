"""End-to-end FastAPI & pipeline integration tests (isolated temp SQLite DB)."""

import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.db.database import create_engine_and_sessionmaker, get_db, init_db
from app.main import app


def _setup_test_client(tmp_path: Path):
    db_path = tmp_path / "test_rentora.db"
    inbox_dir = tmp_path / "inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)

    test_settings = Settings(
        database_url=f"sqlite:///{db_path}",
        enable_geo_lookup=False,
        auto_sync_sheets=False,
        inbox_watch_dir=str(inbox_dir),
        gemini_api_key=None,
        _env_file=None,
    )
    engine, factory = create_engine_and_sessionmaker(test_settings.database_url)
    init_db(engine)

    def override_db():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_settings] = lambda: test_settings
    client = TestClient(app)
    return client, inbox_dir, engine


def test_full_ingest_dedup_application_tracking_and_alerts(tmp_path: Path) -> None:
    client, _, engine = _setup_test_client(tmp_path)
    try:
        # 1. Dashboard loads
        dash = client.get("/")
        assert dash.status_code == 200
        assert "Quick Refresh Pull" in dash.text

        # 2. Ingest high-scoring eligible North SJ listing via /parse
        payload1 = {
            "source_url": "https://zillow.com/homedetails/2850-n-first",
            "source_platform": "Zillow",
            "raw_text": (
                "2850 North First Street, North San Jose, CA 95134. "
                "3 bed / 2 bath, 1750 sqft for $4,100/mo. "
                "Dogs allowed! Private fenced backyard, 2-car garage, in-unit washer/dryer, "
                "quiet walkable neighborhood near park."
            ),
        }
        r1 = client.post("/parse", json=payload1)
        assert r1.status_code == 200
        d1 = r1.json()
        listing_id = d1["listing"]["id"]
        assert d1["listing"]["scoring"]["is_eligible"] is True
        assert d1["listing"]["scoring"]["score"] >= 65
        assert len(d1["alerts_triggered"]) == 1  # NEW_MATCH alert created

        # 3. Mark listing as APPLIED with personal notes
        upd = client.patch(
            f"/api/v1/listings/{listing_id}/application",
            json={"application_status": "APPLIED", "user_notes": "Submitted app on Zillow"},
        )
        assert upd.status_code == 200
        assert upd.json()["application_status"] == "APPLIED"
        assert upd.json()["applied_at"] is not None

        # 4. Ingest cross-platform duplicate with price drop on FB Marketplace
        payload2 = {
            "source_url": "https://facebook.com/marketplace/item/555111",
            "source_platform": "FB Marketplace",
            "raw_text": (
                "2850 N. First St., San Jose, CA 95134. "
                "3 bed / 2 bath, 1750 sqft now $3,900/mo! "
                "Dog friendly with fenced yard, garage, in-unit laundry."
            ),
        }
        r2 = client.post("/parse", json=payload2)
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["is_duplicate_merge"] is True
        assert d2["price_changed"] is True
        assert d2["previous_price"] == 4100.0
        assert d2["listing"]["id"] == listing_id
        assert len(d2["listing"]["source_urls"]) == 2
        assert any("Price Dropped" in a for a in d2["alerts_triggered"])

        # 5. Verify notifications endpoint tracks both NEW_MATCH and APPLIED_PRICE_CHANGE
        notifs = client.get("/api/v1/notifications").json()
        alert_types = {n["alert_type"] for n in notifs}
        assert "NEW_MATCH" in alert_types
        assert "APPLIED_PRICE_CHANGE" in alert_types
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_quick_refresh_pull_reads_local_inbox_folder(tmp_path: Path) -> None:
    client, inbox_dir, engine = _setup_test_client(tmp_path)
    try:
        sample = [
            {
                "source_url": "https://hotpads.com/santa-clara-pad-1",
                "source_platform": "HotPads",
                "raw_text": (
                    "3100 Benton St, Santa Clara, CA 95051. "
                    "2 bed / 2 bath, 1200 sqft, $3,400/mo. Dogs allowed, driveway, in-unit laundry."
                ),
            }
        ]
        (inbox_dir / "batch.json").write_text(json.dumps(sample), encoding="utf-8")

        res = client.post("/api/v1/refresh")
        assert res.status_code == 200
        data = res.json()
        assert data["new_listings"] == 1
        assert data["alerts_created"] == 1

        # Second refresh should skip unchanged content hash
        res2 = client.post("/api/v1/refresh")
        assert res2.status_code == 200
        assert res2.json()["new_listings"] == 0
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
