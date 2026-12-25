# Overview
A project for automatically recording videos in a browser (Chromium / Playwright) based on a list of companies from a CSV file, applying smooth zoom post-processing via `ffmpeg`, and uploading videos to a containerized web service.

## Architecture & Technology Stack
- **Web Container (`web`)**: Python 3.12, Apache 2.4 + `mod_wsgi`, Flask, `ffmpeg`
- **Database Container (`db`)**: PostgreSQL 16 (`psycopg2`)
- **Orchestration**: Docker & Docker Compose (with named volumes `db_data` and `uploads` and DB healthcheck)
- **Video Recorder / Post-processor**: Python 3.9+, Playwright (Chromium), Requests, `ffmpeg` (`zoompan` + `libvpx-vp9`)

---

## Running with Docker Compose (Recommended)

### 1. Configure Environment Variables
Copy the example environment file (`.env` is git-ignored so secrets like `DB_PASSWORD` are not committed):
```bash
cp .env.example .env
```

### 2. Build and Start Containers
```bash
docker compose up --build -d
```
Web gallery: `http://localhost:8000` (data and media persist in Docker volumes `db_data` and `uploads`).

---

## Local Client Setup (Video Capture, Zoom & Upload)

1. Create an environment and install client + test dependencies (skipping Docker-only `mod-wsgi`):

Using `uv`:
```bash
uv sync
uv run playwright install chromium
```

Or with `pip`:
```bash
python -m venv .venv
.venv\Scripts\activate   # Windows
# source .venv/bin/activate  # Linux/macOS
pip install playwright requests flask psycopg2-binary pytest
playwright install chromium
```

2. Run video capture with upload and preview against the Dockerized web service:
```bash
# Automatic programmatic zoom during recording
python capture_video.py --server http://localhost:8000 --view-seconds 5 --zoom

# Visible browser window for manual F5 zoom testing
python capture_video.py --headed --server http://localhost:8000
```

Parameters:
- `--server`: Web service base URL (`http://localhost:8000`). If omitted, videos are saved only locally in `video/`.
- `--view-seconds`: Preview duration in seconds (default `5.0`; `0` = wait for Enter).
- `--csv`: Path to CSV file (default `input.csv`).
- `--zoom`: Enable programmatic zoom-in/out events during the scenario.
- `--headed`: Open a visible browser window (`HEADLESS=0`) for manual cursor control and `F5` zoom.

### Zoom Behavior (`qscript.py`)
- **`F5` toggle**: 1st press starts zoom-in (green ring), 2nd press starts zoom-out (orange ring) without reloading the page. If recording ends while zoomed in, zoom holds to the end.
- **User vs. script cursor (`--headed`)**: User mouse/F5 activity pauses automation (`2.0s` cooldown), then the script smoothly resumes from the user's cursor position.
- **Programmatic zoom (`ZoomAt` / `window.__zoomAt`)**: Scenario calls use explicit `state="in"` / `state="out"` so manual `F5` presses never invert the script's zoom phase (`window.__zoomAt(x, y)` without state toggles).
- **Timeline sync & sidecar**: Each zoom event flashes a `6×6` px top-left sync marker so `qscript.py` aligns timestamps to Playwright's actual first recorded frame before writing `<video>.zoom.json` (written only when events exist).

### Standalone Zoom Post-Processing (`apply_zoom.py`)
```bash
# Preview the generated ffmpeg command without encoding (works even without local ffmpeg)
python apply_zoom.py --video "video/Acme E-Commerce.webm" --dry-run

# Render zoomed .webm locally (<stem>_zoomed.webm)
python apply_zoom.py --video "video/Acme E-Commerce.webm"

# Specify an explicit ffmpeg binary when not on PATH
python apply_zoom.py --video "video/Acme E-Commerce.webm" --ffmpeg /path/to/ffmpeg
```

---

## Web Service API

- `GET /` — Web interface (video gallery displaying zoomed videos when processed).
- `POST /upload` — video upload (`multipart/form-data` with `file`, `company_name`, and optional `sidecar` `.zoom.json`). When a sidecar is provided, creates a processing job and automatically starts zoom post-processing in the background (or synchronously with `?sync=1`).
- `POST /jobs/<id>/process` — runs (or re-runs) zoom post-processing for job `<id>`, storing `processed_video_url` in PostgreSQL (`jobs` and `videos` tables). Supports optional `sidecar` upload and `?async=1`.
- `POST /videos/<id>/process` — creates and runs a zoom post-processing job for video `<id>`.
- `GET /jobs` / `GET /jobs/<id>` — returns all jobs or status/URL details for a specific job.
- `GET /get_video_url?company_name=...` — retrieves `video_url`, `processed_video_url`, `processing_status`, and `job_id` for a company.
- `GET /media/<filename>` — serves uploaded and processed video files directly via Apache `Alias /media /app/uploads` (or Flask fallback when running standalone).
- `GET /videos` — returns a list of all registered videos in JSON.
- `GET /upload_companies` — minimal HTML form for uploading a semicolon-delimited companies CSV.
- `POST /upload_companies` — imports/upserts companies from CSV (`multipart/form-data`, field `file`) without overwriting existing enrichment fields. Returns `{"imported": N, "updated": M, "total_rows": K}`.
- `GET /companies` — returns all companies as a JSON array (optional `?status=N` filter).
- `GET /companies/<company_name>` — returns a single company (including extracted Impressum fields) or `404`.

---

## Company Enrichment (`enrich_companies.py`)

Set `DEEPSEEK_API_KEY` in `.env`, optionally override `DEEPSEEK_MODEL` (default `deepseek-chat`).

1. Upload `companies.csv` via `http://localhost:8000/upload_companies` or `curl`:
```bash
curl -F "file=@companies.csv" http://localhost:8000/upload_companies
```

2. Run the enrichment script (inside the Docker container or locally with `DB_HOST=127.0.0.1`):
```bash
# Dry run: fetch Impressum pages and inspect optimized text/token counts without calling DeepSeek
docker compose exec web python enrich_companies.py --dry-run

# Process all not-yet-OK companies (default: status IS NULL OR status <> 0)
docker compose exec web python enrich_companies.py

# Target one company, limit count, or filter by status
docker compose exec web python enrich_companies.py --company "nutrimmun GmbH"
docker compose exec web python enrich_companies.py --limit 5 --status 4
```

Status codes (`companies.status`): `NULL` pending, `0` `OK`, `1` `NO_IMPRESSUM_LINK_FOUND`, `2` `PARSING_FAILED`, `3` `ADDRESS_INCOMPLETE`, `4` `ERROR`, `5` `NO_WEBSITE`.

---

## Running Tests

```bash
uv run pytest -v   # or pytest -v inside an activated .venv
```

---

## Magento Cart & Checkout AI Agent (`magento_cart_agent.py`)

An AI browser agent built on **Playwright**, **Browser-Use 1.0 (`browser-use==1.0.6`)**, and **DeepSeek** (`deepseek:deepseek-flash` via Pydantic AI) that drives a shared Chromium instance over CDP to:
1. Inspect any unfamiliar shop URL (no URL-type `if/else` branching in code), detect Cloudflare protection and the e-commerce platform (Magento vs Shopify / WooCommerce / Shopware / JTL).
2. Dismiss cookie banners / consent overlays (Usercentrics, CookieFirst, eRecht24, etc., preferring "Accept all" / "Alle akzeptieren").
3. Navigate to a product, select required options, and click Add to Cart.
4. Call the custom `verify_magento_cart` tool (reading `localStorage['mage-cache-storage']` over CDP, scoped to the current site's domain).
5. Proceed to checkout and stop on the delivery/shipping address form without filling it.
6. Independently re-verify `mage-cache-storage` (ground truth) and capture a screenshot of the checkout form under `checkout_screenshots/<NN>_<domain>.png`.

### Setup

```bash
pip install -r requirements.txt
# Or with uv:
uv sync

cp .env.example .env
# Edit .env and set DEEPSEEK_API_KEY=sk-...
```

### Usage

```bash
# Process all URLs in urls.txt (bare domains are normalized to https://)
python magento_cart_agent.py --urls urls.txt

# Use an already-installed Chrome or Edge if Playwright Chromium is not installed
python magento_cart_agent.py --urls urls.txt --channel chrome
python magento_cart_agent.py --urls urls.txt --channel msedge

# Run with a visible browser window and stop after the first verified Magento cart
python magento_cart_agent.py --urls urls.txt --no-headless --stop-on-success

# Pass proxy, cookies, custom output path, or custom .env file
python magento_cart_agent.py \
  --urls urls.txt \
  --env-file .env \
  --proxy http://user:pass@proxy.example:8080 \
  --cookies cookies.json \
  --max-steps 25 \
  --timeout 180 \
  --screenshot-dir checkout_screenshots \
  --output magento_cart_results.json
```

### Key Options & Environment Variables

| CLI Flag | Env Variable | Default | Description |
| :--- | :--- | :--- | :--- |
| `--urls` | `MAGENTO_URLS` | `urls.txt` | Plain-text file with one URL/domain per line (`#` comments and blank lines ignored) |
| `--llm` | `MAGENTO_LLM` | `auto` | `auto`, `deepseek`, `openai`, `anthropic`, `google` (auto-detects `DEEPSEEK_API_KEY`) |
| `--model` | `MAGENTO_MODEL` | `deepseek-flash` | Model override (`deepseek:<model>` for DeepSeek) |
| `--api-key` | `MAGENTO_API_KEY` | — | Explicit API key override (default reads `DEEPSEEK_API_KEY` / provider env var) |
| `--cdp-port` | `MAGENTO_CDP_PORT` | `0` (auto) | Local CDP remote-debugging port |
| `--profile-dir` | `MAGENTO_PROFILE_DIR` | temp dir | Persistent Chromium `user_data_dir` (auto-cleaned temp dir when omitted) |
| `--channel` | `MAGENTO_CHANNEL` | — | Playwright browser channel (`chrome`, `msedge`) |
| `--executable-path` | `MAGENTO_EXECUTABLE_PATH` | — | Explicit Chromium/Chrome/Edge executable path |
| `--headless` / `--no-headless` | `MAGENTO_HEADLESS` | `true` | Headless or visible browser window |
| `--proxy` | `MAGENTO_PROXY` | — | Optional proxy (`scheme://[user:pass@]host[:port]`) |
| `--cookies` | `MAGENTO_COOKIES` | — | Optional JSON cookies file |
| `--stealth-js` | `MAGENTO_STEALTH_JS` | built-in | Custom stealth init JS path (or `off`) |
| `--max-steps` | `MAGENTO_MAX_STEPS` | `25` | Maximum agent steps per URL |
| `--timeout` | `MAGENTO_TIMEOUT` | `180` | Timeout in seconds per URL |
| `--stop-on-success` | `MAGENTO_STOP_ON_SUCCESS` | `false` | Stop after the first verified Magento cart |
| `--screenshot-dir` | `MAGENTO_SCREENSHOT_DIR` | `checkout_screenshots` | Output directory for checkout PNG screenshots |
| `--output` | `MAGENTO_OUTPUT` | `magento_cart_results.json` | JSON results file with per-URL verdict, platform, Cloudflare status, cart, and screenshot path |
| `--env-file` | — | `.env` | `.env` file loaded before CLI defaults |

---

## Checkout Address Video Capture with QWFV Extension (`capture_address_video.py`)

Records a screen-capture (`page.screencast`) of postal-address entry on a Magento checkout form using the **QWFV integration Chrome extension** inside a **headed persistent Chromium profile**.

### 1. Install the QWFV Extension

Download and extract the unpacked extension into `./extensions/qwfv-integration-chrome-extension-1.0.0/` (the directory must contain `manifest.json`):

```bash
mkdir -p extensions
curl -fSL -o extensions/qwfv-integration-chrome-extension-1.0.0.zip \
  https://download.qaddress.com/test/qwfv-integration-chrome-extension-1.0.0.zip
unzip -o extensions/qwfv-integration-chrome-extension-1.0.0.zip \
  -d extensions/qwfv-integration-chrome-extension-1.0.0
```

> **Important:** Unpacked extensions require **Playwright's bundled Chromium** (`playwright install chromium`), a **headed** browser (`headless=False`), and a **persistent profile** (`launch_persistent_context(user_data_dir=...)`). Do not pass `--channel chrome` or `--channel msedge`, as Google Chrome and Microsoft Edge disable side-loading unpacked extensions via CLI flags.

### 2. Run with a Chrome Profile

Ensure PostgreSQL and the web service are running and `.env` has `DB_*` and `DEEPSEEK_API_KEY`:

```bash
# Process all companies without a video, record checkout address entry, and upload
python capture_address_video.py --server http://localhost:8000

# Process a single company with a fresh Chrome profile
python capture_address_video.py --company "ACME GmbH" --clean-profile --server http://localhost:8000

# Cap the batch and stop after the first successful recording
python capture_address_video.py --limit 5 --stop-on-first --server http://localhost:8000
```

### 3. CLI Options & Environment Variables

| CLI Flag | Env Variable | Default | Description |
| :--- | :--- | :--- | :--- |
| `--company` | — | — | Process a single `company_name` |
| `--limit` | — | — | Maximum number of companies without video to process |
| `--extension-dir` | `QWFV_EXTENSION_DIR` | `./extensions/qwfv-integration-chrome-extension-1.0.0` | Unpacked extension directory (`manifest.json`) |
| `--profile-dir` | `QWFV_PROFILE_DIR` | `./.chrome-profile` | Persistent Chromium `user_data_dir` |
| `--clean-profile` | — | `false` | Delete `--profile-dir` before launching |
| `--server` | `QWFV_SERVER_URL` | — | Web service base URL for `POST /upload` |
| `--video-dir` | `QWFV_VIDEO_DIR` | `./video` | Output directory for recorded `.webm` files |
| `--width` / `--height` | `QWFV_VIDEO_WIDTH` / `QWFV_VIDEO_HEIGHT` | `1280` / `720` | Screencast resolution |
| `--stop-on-first` | — | `false` | Stop after the first successfully recorded company |
| `--output` | `QWFV_OUTPUT` | `address_video_results.json` | Output JSON summary path |
| `--suggestion-selector` | `QWFV_SUGGESTION_SELECTOR` | `.q-autocomplete-suggestions .q-autocomplete-suggestion` | CSS selector override for extension dropdown options |
| `--env-file` | — | `.env` | `.env` file loaded before CLI defaults |

---

## Shareable HTML5 Video Player (Task 6)

Serves uploaded company videos at `GET /watch?id=<token>` using an opaque `HMAC-SHA256(VIDEO_LINK_SECRET, str(company_id))` token stored in `companies.link_token`.

### Environment Variables

| Env Variable | Required | Default | Description |
| :--- | :--- | :--- | :--- |
| `VIDEO_LINK_SECRET` | Yes | — | Long random HMAC key used to generate link tokens (never commit) |
| `VIDEO_BASE_URL` | No | `http://localhost:8000` | Base URL printed by `make_video_links.py` |

Generate a secret and add it to `.env`:

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

### Generate Shareable Links

```bash
python make_video_links.py [--company "ACME GmbH"] [--base-url http://localhost:8000] [--force]
docker compose exec web python make_video_links.py
```

Re-running is idempotent: companies that already have `link_token` are skipped unless `--force` is passed (use `--force` after rotating `VIDEO_LINK_SECRET`).

### Endpoints

- `GET /watch?id=<token>` — renders a native HTML5 `<video controls>` page for the matching company, with a hidden end screen (`"Try our Demo Shop"` link to `https://demo.magento.qaddress.com`) shown on `ended`. Missing `id` returns `400`; unknown tokens or companies without videos return a generic `404`.
- `POST /watch_progress` — accepts `{"token": "<link_token>", "seconds": <float>}`. Views `<= 5` seconds are ignored (`200`); views `> 5` seconds update `companies.video_opened` using `GREATEST(video_opened, %s)` so the longest observed view time is preserved. Unknown tokens return `404`.

---

## End-to-End Pipeline Orchestrator (`run_pipeline.py`, Task 7)

Drives companies in PostgreSQL through `enrich -> record -> link` by reusing `enrich_companies.py`, `capture_address_video.py`, and `make_video_links.py` via `--company`, persisting per-company per-stage progress in `pipeline_state` and batch summaries in `pipeline_runs`.

### Usage

```bash
# Side-effect-free plan preview (no DB writes, no browser, no DeepSeek calls)
python run_pipeline.py --dry-run

# Run full pipeline across all companies (enrich may run in parallel; record/link stay serial)
python run_pipeline.py --workers 3 --retries 1

# Target one company, limit count, resume from record, or force re-run
python run_pipeline.py --company "ACME GmbH"
python run_pipeline.py --limit 5 --from-stage record
python run_pipeline.py --force-stage record --company "ACME GmbH"
python run_pipeline.py --force --company "ACME GmbH"
```

### CLI Options & Environment Variables

| CLI Flag | Env Variable | Default | Description |
| :--- | :--- | :--- | :--- |
| `--company` | `PIPELINE_COMPANY` | — | Limit to a single `company_name` |
| `--limit` | `PIPELINE_LIMIT` | — | Maximum number of companies to process |
| `--stages` | `PIPELINE_STAGES` | `enrich,record,link` | Comma-separated subset of stages |
| `--from-stage` | `PIPELINE_FROM_STAGE` | — | Drop stages before the given stage |
| `--force` | `PIPELINE_FORCE` | `0` | Re-run all selected stages even if `done`/`skipped` |
| `--force-stage` | `PIPELINE_FORCE_STAGE` | — | Re-run only the named stage |
| `--retries` | `PIPELINE_RETRIES` | `1` | Retry attempts for transient (`status = 4`) failures |
| `--stop-on-first` | `PIPELINE_STOP_ON_FIRST` | `0` | Abort the batch on the first failed stage |
| `--workers` | `PIPELINE_WORKERS` | `1` | Parallel worker threads for `enrich` only (`record`/`link` stay serial) |
| `--dry-run` | — | `false` | Print per-company plan and write report without side effects |
| `--output` | `PIPELINE_OUTPUT` | `pipeline_report.json` | Machine-readable JSON report path |
| `--env-file` | — | `.env` | `.env` file loaded before CLI defaults |

### Interpreting `pipeline_report.json`

Each stage is counted in one of four mutually exclusive buckets in `summary`:
- `done` — stage ran and was verified in PostgreSQL.
- `skipped` — already satisfied (`done`/complete address/existing video/`link_token`) or `no_website` (`status = 5`).
- `failed` — stage failed verification or subprocess execution.
- `blocked` — skipped because an upstream stage failed for that company (not counted as a failure).

The same `summary` object is stored in `pipeline_runs.summary`.
