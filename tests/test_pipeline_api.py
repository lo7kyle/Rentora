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
        # 1. Dashboard loads with separated Scrape Studio and Map & Filter sections
        dash = client.get("/")
        assert dash.status_code == 200
        assert "Scrape Studio" in dash.text
        assert "Filter Map &amp; List" in dash.text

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

        # 3. Mark listing as APPLIED, schedule a showing date, star as favorite, and save contact info
        upd = client.patch(
            f"/api/v1/listings/{listing_id}/application",
            json={
                "application_status": "APPLIED",
                "user_notes": "Submitted app on Zillow",
                "showing_at": "2026-12-10T14:30:00Z",
                "is_favorite": True,
                "contact_info": "Jane Doe (408-555-0199)",
                "application_url": "https://apply.example.com/123",
            },
        )
        assert upd.status_code == 200
        u_data = upd.json()
        assert u_data["application_status"] == "APPLIED"
        assert u_data["applied_at"] is not None
        assert u_data["showing_at"] is not None
        assert u_data["showing_at"].endswith(("Z", "+00:00"))
        assert u_data["is_favorite"] is True
        assert u_data["contact_info"] == "Jane Doe (408-555-0199)"
        assert u_data["application_url"] == "https://apply.example.com/123"

        # Verify NOT_INTERESTED status is also accepted cleanly
        not_int = client.patch(
            f"/api/v1/listings/{listing_id}/application",
            json={"application_status": "NOT_INTERESTED"},
        )
        assert not_int.status_code == 200
        assert not_int.json()["application_status"] == "NOT_INTERESTED"

        # Restore APPLIED for downstream applied-listing price-drop alert test
        client.patch(
            f"/api/v1/listings/{listing_id}/application",
            json={"application_status": "APPLIED"},
        )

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

        # 6. Verify Dismiss All & Clear All notification endpoints
        dismiss_res = client.post("/api/v1/notifications/read-all")
        assert dismiss_res.status_code == 200
        assert dismiss_res.json()["dismissed"] >= 2
        assert client.get("/api/v1/notifications?unread_only=true").json() == []

        clear_res = client.delete("/api/v1/notifications")
        assert clear_res.status_code == 200
        assert clear_res.json()["cleared"] >= 2
        assert client.get("/api/v1/notifications").json() == []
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


def test_preferences_update_consolidated_scheduled_email_and_cooldown(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from app.services import notifications as notif_module

    sent_emails: list[tuple[str, str]] = []

    def fake_send_email(subject: str, body_text: str, settings=None) -> bool:
        sent_emails.append((subject, body_text))
        return True

    monkeypatch.setattr(notif_module, "send_email_alert", fake_send_email)

    client, inbox_dir, engine = _setup_test_client(tmp_path)
    try:
        # 1. Edit search criteria via /api/v1/preferences
        prefs = client.get("/api/v1/preferences").json()
        assert prefs["radius_miles"] == 10.0
        prefs["location_query"] = "Santa Clara, CA"
        prefs["radius_miles"] = 5.0
        prefs["enabled_platforms"] = ["Craigslist", "Redfin"]
        upd = client.put("/api/v1/preferences", json=prefs)
        assert upd.status_code == 200
        assert upd.json()["location_query"] == "Santa Clara, CA"
        assert upd.json()["radius_miles"] == 5.0

        # 2. Manual refresh with 1 hit -> NO email sent
        (inbox_dir / "manual_hit.json").write_text(
            json.dumps(
                [
                    {
                        "source_url": "https://redfin.com/CA/Santa-Clara/home/101",
                        "source_platform": "Redfin",
                        "raw_text": (
                            "1200 Benton St, Santa Clara, CA 95050. "
                            "3 bed / 2 bath townhouse, 1500 sqft, $4,100/mo. "
                            "Dogs allowed, fenced yard, garage, in-unit laundry."
                        ),
                    }
                ]
            ),
            encoding="utf-8",
        )
        m_res = client.post("/api/v1/refresh", json={"trigger_source": "manual"})
        assert m_res.status_code == 200
        assert m_res.json()["new_listings"] == 1
        assert m_res.json()["emails_sent"] == 0
        assert len(sent_emails) == 0

        # 3. Scheduled refresh immediately after manual pull -> skipped by 60-min cooldown!
        s_skip = client.post("/api/v1/refresh", json={"trigger_source": "scheduled"})
        assert s_skip.status_code == 200
        assert s_skip.json()["skipped_reason"] is not None
        assert "already refreshed" in s_skip.json()["skipped_reason"].lower()
        assert len(sent_emails) == 0

        # 4. Forced scheduled refresh with 2 new hits -> EXACTLY 1 consolidated batch email
        (inbox_dir / "sched_batch.json").write_text(
            json.dumps(
                [
                    {
                        "source_url": "https://redfin.com/CA/San-Jose/home/201",
                        "source_platform": "Redfin",
                        "raw_text": (
                            "2800 N First St, North San Jose, CA 95134. "
                            "3 bed / 2 bath single family house, 1700 sqft, $4,300/mo. "
                            "Dogs allowed, fenced yard, garage, in-unit laundry."
                        ),
                    },
                    {
                        "source_url": "https://redfin.com/CA/San-Jose/home/202",
                        "source_platform": "Redfin",
                        "raw_text": (
                            "3100 Zanker Rd, North San Jose, CA 95134. "
                            "2 bed / 2 bath apartment, 1250 sqft, $3,800/mo. "
                            "Dogs allowed, garage, in-unit laundry."
                        ),
                    },
                ]
            ),
            encoding="utf-8",
        )
        s_run = client.post(
            "/api/v1/refresh",
            json={"trigger_source": "scheduled", "force": True},
        )
        assert s_run.status_code == 200
        s_data = s_run.json()
        assert s_data["new_listings"] == 2
        assert s_data["emails_sent"] == 1
        assert len(sent_emails) == 1
        assert "2 New Rental Hit" in sent_emails[0][0]
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_dead_listing_pruner_and_manual_delete(tmp_path: Path, monkeypatch) -> None:
    from app.services import liveness as liveness_module

    async def fake_check_url(client, url: str, semaphore) -> str:
        if "expired" in url:
            return "dead"
        if "zillow" in url:
            return "unverifiable"
        return "alive"

    monkeypatch.setattr(liveness_module, "check_url_status", fake_check_url)

    client, _, engine = _setup_test_client(tmp_path)
    try:
        # 1. Dead Craigslist listing (should be removed)
        r_dead = client.post(
            "/parse",
            json={
                "source_url": "https://sfbay.craigslist.org/sby/apa/d/expired-post/1.html",
                "source_platform": "Craigslist",
                "raw_text": "100 Main St, San Jose, CA 95134. 2 bed / 2 bath, $3,500/mo, dogs allowed.",
            },
        )
        dead_id = r_dead.json()["listing"]["id"]

        # 2. Bot-blocked Zillow listing (unverifiable -> must NOT be deleted)
        r_zillow = client.post(
            "/parse",
            json={
                "source_url": "https://www.zillow.com/homedetails/501-Manhattan-Pl-San-Jose-CA-95136/1_zpid/",
                "source_platform": "Zillow",
                "raw_text": "501 Manhattan Pl, San Jose, CA 95136. 3 bed / 2 bath, $4,200/mo, dogs allowed.",
            },
        )
        zillow_id = r_zillow.json()["listing"]["id"]

        # 3. Dead listing that user ALREADY APPLIED to (protected -> flagged, not deleted)
        r_applied = client.post(
            "/parse",
            json={
                "source_url": "https://sfbay.craigslist.org/sby/apa/d/expired-applied/2.html",
                "source_platform": "Craigslist",
                "raw_text": "200 Oak St, Santa Clara, CA 95054. 2 bed / 2 bath, $3,700/mo, dogs allowed.",
            },
        )
        applied_id = r_applied.json()["listing"]["id"]
        client.patch(
            f"/api/v1/listings/{applied_id}/application",
            json={"application_status": "APPLIED"},
        )

        # Run dead-link pruner
        prune_res = client.post("/api/v1/listings/check-dead?remove_dead=true")
        assert prune_res.status_code == 200
        report = prune_res.json()
        assert report["removed"] == 1
        assert report["unverifiable"] == 1
        assert report["flagged_protected"] == 1

        remaining_ids = {item["id"] for item in client.get("/api/v1/listings").json()}
        assert dead_id not in remaining_ids
        assert zillow_id in remaining_ids
        assert applied_id in remaining_ids

        # Manual delete works
        del_res = client.delete(f"/api/v1/listings/{zillow_id}")
        assert del_res.status_code == 200
        assert client.get(f"/api/v1/listings/{zillow_id}").status_code == 404
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
