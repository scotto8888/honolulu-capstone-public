# Honolulu 311 Explorer

A Flask + PostgreSQL + Leaflet civic open-data web application that ingests, geocodes, visualizes, and analyzes **City and County of Honolulu 311** service requests across Oʻahu. Deployed on Railway with automated daily SODA3 ingestion, rolling retention maintenance, and historical monthly rollups.

---

## Features

### Interactive Map & Search UX
- **Marker Clustering & Heatmap Toggle**: Powered by `Leaflet.markercluster` and `Leaflet.heat` for smooth island-wide exploration.
- **Color-Coded Status Pins & Basemaps**: Distinct markers for `Received / Open`, `In Progress`, `Closed`, `Canceled`, and `Aged Out` with Street (OpenStreetMap), Dark (CARTO), and Satellite (Esri) basemaps.
- **Structured Filters & Shareable URLs**: Dynamic Category, Status, Area/Town, and ZIP dropdowns, multi-field search (street, description, or request ID like `R2026-...`), quick date presets (`7d` / `30d` / `90d` / `All`), custom date range, and automatic URL query-parameter sync.
- **Oʻahu Local Utilities**: Toggleable **Honolulu Neighborhood Board** polygon overlay (click any board to filter & zoom), **Near Me** geolocation zoom, and one-click **CSV / GeoJSON** export of filtered requests.

### Civic Insights & Lifecycle Tracking
- **Request Status Timeline**: Clicking any pin fetches its ordered `StatusChangeLog` transition history (recorded by PostgreSQL triggers) along with open age or measured time-to-close.
- **Collapsible Insights Drawer**: Chart.js visualizations combining live 30-day data with archived monthly rollups (`MonthlyRequestSummary`) for KPIs, Top Categories, Status Breakdown, Historical Monthly Volume (2025 – present), and Average Resolution Time by Category.
- **Sync Health Monitoring**: Live `"Synced ..."` indicator in the header backed by `/api/health` and `IngestionRunLog`.

### Automated SODA3 Ingestion & Retention Maintenance
- **Honolulu Open Data SODA3 Client**: Paginates the City's active **HNL 311 Reports** dataset (`jdy7-ftwe`) via `POST https://data.honolulu.gov/api/v3/views/jdy7-ftwe/query.json` using `X-App-Token`, retries, and HST → UTC timestamp parsing.
- **Multi-Tier Address Geocoding**: Because `jdy7-ftwe` publishes street/city/ZIP rather than coordinates, the ingestion service resolves Oʻahu coordinates via:
  1. **US Census Batch Geocoder** (`Public_AR_Current`) cached in `GeocodeCache`
  2. **Bounded Nominatim** fallback (capped politely per run, cached in `GeocodeCache`)
  3. **Oʻahu ZIP / Town Centroid** fallback with deterministic micro-jitter
- **Daily Rolling Retention Policy**:
  - Open tickets missing from the City's 30-day rolling feed (>3 days absent & >30 days old) automatically transition to `Aged Out`.
  - `Closed` detail records older than **30 days** and all detail records older than **90 days** are atomically aggregated into `MonthlyRequestSummary` and pruned (`StatusChangeLog` cascades cleanly), followed by `VACUUM ANALYZE`.

---

## Project Structure

```text
honolulu-capstone/
├── app/
│   ├── __init__.py                        # Flask app factory
│   ├── db_connect.py                      # App PostgreSQL connection
│   ├── routes.py                          # REST API (/api/requests, /filters, /timeline, /analytics, /health)
│   ├── static/
│   │   ├── css/styles.css                 # Responsive v2 styles
│   │   ├── data/neighborhood_boards.geojson  # Official Honolulu Neighborhood Board boundaries
│   │   └── js/map.js                      # Leaflet map, clustering, heatmap, timeline & Chart.js drawer
│   └── templates/index.html               # Main application template
│
├── ingestion/                             # Self-contained Railway cron service (rootDirectory="ingestion")
│   ├── db_connect.py                      # Ingestion DB connection
│   ├── geocoder.py                        # Multi-tier Oahu geocoder + GeocodeCache
│   ├── ingest_311_data.py                 # Paginated SODA3 ingestion + daily retention maintenance
│   ├── schema_and_migrate.py              # v2 schema initializer + atomic v1 -> v2 migration
│   └── requirements.txt                   # Minimal ingestion dependencies
│
├── scripts/
│   ├── initialize_schema.py               # CLI wrapper for ensure_v2_schema_and_migrate()
│   ├── migrate_v2.py                      # Manual v1 -> v2 migration entrypoint
│   └── test_connection.py                 # DB connectivity check
│
├── tests/
│   ├── test_milestone1.py                 # Ingestion, date parsing, geocoder & health tests
│   └── test_milestone2.py                 # Filters, CSV/GeoJSON export, timeline, analytics & GeoJSON tests
│
├── run.py                                 # Gunicorn/Flask entry point
├── Procfile                               # Railway web start command
├── requirements.txt                       # Full application dependencies
├── .env.example                           # Environment variable template
└── LICENSE                                # MIT License
```

---

## REST API Endpoints

| Endpoint | Description |
| --- | --- |
| `GET /api/requests` | GeoJSON `FeatureCollection` (or `?format=csv` / `?format=geojson` download). Supports `category`, `type`, `status` (`active`, `open_only`, `all`, or exact status), `city`, `zip`, `desc`, `start`, `end`. |
| `GET /api/filters` | Distinct live categories, statuses, cities, and ZIP codes with active counts. |
| `GET /api/requests/<id>/timeline` | Ordered `StatusChangeLog` transition history and open age / measured resolution time. |
| `GET /api/analytics` | KPIs, top categories, status breakdown, measured resolution benchmarks, and 24-month historical volume trends combining live + archived rollups. |
| `GET /api/health` | Schema version, active/archived/geocode-cache counts, and latest `IngestionRunLog` status + staleness flag. |

---

## Getting Started (Local Development)

1. **Clone the repository**
   ```bash
   git clone https://github.com/scotto8888/honolulu-capstone-public.git
   cd honolulu-capstone-public
   ```

2. **Create a Python 3.12 virtual environment and install dependencies**
   ```bash
   python -m venv .venv
   # Windows: .venv\Scripts\activate  |  macOS/Linux: source .venv/bin/activate
   pip install -r requirements.txt
   ```

3. **Configure environment variables**
   Copy `.env.example` to `.env` and fill in your PostgreSQL `DATABASE_URL` and free Socrata App Token (generated at `https://data.honolulu.gov/profile/edit/developer_settings`):
   ```env
   DATABASE_URL=postgresql://username:password@hostname:port/dbname
   FLASK_ENV=development
   SOCRATA_APP_TOKEN=your_socrata_app_token_here
   ```

4. **Initialize schema & ingest data**
   ```bash
   python scripts/initialize_schema.py
   python ingestion/ingest_311_data.py
   ```

5. **Run the web app & tests**
   ```bash
   python run.py
   # Open http://localhost:5000

   pytest -v
   ```

---

## Deployment on Railway

1. **PostgreSQL Service**: Provision a Railway PostgreSQL 16 database.
2. **Web App Service**:
   - Connect this repo (Root Directory `/`), start command from `Procfile` (`web: gunicorn run:app --bind 0.0.0.0:$PORT`).
   - Set `DATABASE_URL` and `FLASK_ENV=production`.
3. **Ingestion Cron Service**:
   - Create a second service from the same repo with **Root Directory** set to `ingestion`, **Start Command** set to `python ingest_311_data.py`, and **Cron Schedule** set to `0 10 * * *` (daily midnight HST / 10:00 UTC).
   - Set `DATABASE_URL` and `SOCRATA_APP_TOKEN`.
   - On its first run, `ingest_311_data.py` automatically initializes (or atomically migrates from v1 to v2) the database schema and seeds the latest 30 days of Honolulu 311 data.
