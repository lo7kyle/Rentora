# Rentora — Rental Intelligence Pipeline

![Python](https://img.shields.io/badge/Python-3.9%2B-blue)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688)
![Pydantic](https://img.shields.io/badge/Pydantic-v2-E92063)
![Gemini API](https://img.shields.io/badge/Google-Gemini%20API-4285F4)

Automated rental ingestion, structured LLM extraction, cross-platform deduplication, deterministic scoring, application tracking, and Google Sheets sync built for South Bay house hunting (**San Jose / North San Jose near Micron / Santa Clara**) with **Toto (22 lbs)** and a **$\le\$4,800$/mo** budget.

---

## System Architecture (Medallion Flow)

```text
[ Unstructured & Automated Sources ]
  - Gmail Saved-Search Alerts (Zillow / HotPads / Apartments.com / Redfin)
  - Saved-Search URLs / JSON Feeds / Local Inbox Watch Folder (./data/inbox)
  - 1-Click Browser Bookmarklet & Dashboard Paste Modal
        │
        ▼
┌────────────────────────────────────────────────────────────────────┐
│ BRONZE LAYER: Raw Capture & Provenance                             │
│  - Immutable RawListingInput payload + SHA-256 deduplication hash  │
│  - Origin tracking (source_url, source_platform, ingest_channel)   │
└───────────────────────────────┬────────────────────────────────────┘
                                │
                                ▼
┌────────────────────────────────────────────────────────────────────┐
│ SILVER LAYER: Core Processing (FastAPI + Gemini + OpenStreetMap)   │
│                                                                    │
│  1. Structured Extraction (`app/services/parser.py`)               │
│     - Gemini API (`temperature=0.0`, `response_json_schema`)       │
│     - Concession deal math ("1 month free" -> net effective rent)  │
│     - Deterministic fallback parser when offline/no API key        │
│  2. Geospatial Park & Micron Check (`app/services/geo.py`)         │
│     - Free OSM Nominatim + Overpass API (parks <=1.5mi / <5min)    │
│  3. Fuzzy Entity Resolution (`app/services/deduplicator.py`)       │
│     - Address canonicalization + rapidfuzz token-set matching      │
│  4. Deterministic Scoring (`app/services/scorer.py`)               │
│     - Hard filters (Toto 22lb, >=2bd/2ba, <=$4,800/mo) + weights   │
└───────────────────────────────┬────────────────────────────────────┘
                                │
                                ▼
┌────────────────────────────────────────────────────────────────────┐
│ GOLD LAYER: Decision Matrix, Application Tracking & Alerts         │
│  - SQLite Master Matrix (`./data/rentora.db`)                      │
│  - Web Dashboard UI (`http://localhost:8000`)                      │
│  - Google Sheets Two-Way Sync (`app/services/sheets_sync.py`)      │
│  - Email + Dashboard Alerts for New Matches & Applied Listings     │
└────────────────────────────────────────────────────────────────────┘
```

---

## Key Technical Features

- **Deterministic Data Contracts (`app/schemas.py`):** Strict Pydantic v2 models (`RawListingInput`, `ParsedRentalListing`, `ListingRecord`) with field descriptions that guide zero-shot Gemini extraction.
- **Toto & Household Rubric (`app/services/scorer.py`):**
  - **Hard Filters:** Dogs must be allowed, detected weight limits must fit **22 lbs** (`TOTO_WEIGHT_LBS`), **$\ge 2$ beds / $\ge 2.0$ baths**, and **net effective rent $\le \$4,800$/mo**.
  - **Move-In Deal & Concession Math (`app/services/parser.py`):** Detects specials like `"1 month free"`, `"6 weeks free"`, or `"$1,500 off"`, computes amortized net effective monthly rent over the lease term, evaluates budget eligibility on effective rent, awards `+5` deal bonus, and records step-by-step `deal_reasoning`.
  - **Weighted Bonuses:** 3bd/2+ba (`+15`), Private Fenced Yard (`+20`), Garage/Driveway (`+10`), In-Unit Laundry (`+10`), Inverse-Linear Rent/SqFt Scale (`-10` to `+15`), Move-In Deal (`+5`), Micron North San Jose Proximity (`+5` to `+10`), and Walkable/Short-Drive Park Verification (`+10` or `-10` safety red flag).
- **Multi-Site South Bay Aggregation & Deduplication (`app/services/ingestor.py`, `app/services/deduplicator.py`):** Pre-seeded South Bay sources across **Craigslist, Zumper, Redfin, Rent.com, PadMapper**, plus **Gmail Alerts** (Zillow, Apartments.com, HotPads, Trulia, Realtor.com, FB Marketplace) and 1-click bookmarklet capture. Merges cross-platform duplicates (e.g., `123 North Main Street` vs `123 N. Main St.`) while tracking multi-platform URLs and price history.
- **Quick Refresh Pull & Auto-Ingestion (`app/services/ingestor.py`):** Press **Quick Refresh Pull** in the Web UI or run `scripts/quick_refresh.py` / `.\refresh.ps1` to pull Gmail alert emails, saved search URLs/feeds, and `./data/inbox` files automatically.
- **Application Tracking & Notifications (`app/services/notifications.py`):** Track listing statuses (`NEW`, `INTERESTED`, `TOURED`, `APPLIED`, `WAITLISTED`, `REJECTED`, `ARCHIVED`) and get dashboard + email alerts (`lo7kyle@gmail.com`) for new high-scoring matches and price drops or re-appearances of listings you already applied for.

---

## Quickstart & Setup

### 1. Local Python Setup

```powershell
# Clone & enter repo
git clone https://github.com/lo7kyle/Rentora.git
cd Rentora

# Create & activate virtual environment
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt

# Configure local environment
Copy-Item .env.example .env
```

Edit `.env` to add your `GEMINI_API_KEY` (from Google AI Studio) and optionally your Gmail App Password (`SMTP_PASSWORD` / `GMAIL_IMAP_PASSWORD`) for automated email alerts and Gmail saved-search ingestion.

### 2. Run the Web Dashboard & API

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload
```

- **Web Dashboard:** `http://localhost:8000`
- **Interactive Swagger API Docs:** `http://localhost:8000/docs`

### 3. Quick Refresh Pull (Button or Script)

- **UI Button:** Click **Quick Refresh Pull** in the top bar of `http://localhost:8000`.
- **Terminal / Task Scheduler:**
  ```powershell
  .\refresh.ps1
  # or directly:
  .\.venv\Scripts\python.exe scripts\quick_refresh.py
  ```
- **Phase 1 Sample CLI:**
  ```powershell
  .\.venv\Scripts\python.exe parse_sample.py --text "2850 N First St, North San Jose, CA 95134. 3 bed / 2 bath, $4,100/mo, dogs allowed, fenced yard, garage, in-unit laundry."
  ```

### 4. Docker Setup

```bash
docker build -t rentora .
docker run -p 8000:8000 --env-file .env rentora
```

### 5. Run Tests

```powershell
.\.venv\Scripts\python.exe -m pytest
```

---

## Sample Transformation

**Input (`POST /parse`):**

```json
{
  "source_url": "https://www.zillow.com/homedetails/sample",
  "source_platform": "Zillow",
  "raw_text": "2850 North First Street, North San Jose, CA 95134. 3 bed / 2 bath, 1750 sqft for $4,100/mo. Dogs allowed! Private fenced backyard, 2-car garage, in-unit washer/dryer."
}
```

**Output (Extracted & Scored Gold Record):**

```json
{
  "is_duplicate_merge": false,
  "alerts_triggered": ["New Match (Score 120): 2850 North First Street (3bd/2ba)"],
  "listing": {
    "application_status": "NEW",
    "scoring": {
      "is_eligible": true,
      "toto_eligible": true,
      "score": 120,
      "price_per_sqft": 2.34,
      "score_breakdown": {
        "base_score": 50,
        "layout_bonus_3b2b": 15,
        "fenced_yard_bonus": 20,
        "dedicated_parking_bonus": 10,
        "in_unit_laundry_bonus": 10,
        "rent_efficiency_score": 11,
        "micron_proximity_bonus": 10
      }
    }
  }
}
```
