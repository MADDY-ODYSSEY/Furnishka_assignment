# Furnishka Meta Lead Fetcher

A CLI tool to fetch, normalize, validate, and deduplicate Meta Lead Ads leads using the Meta Graph API (with automatic offline fallback) and local SQLite persistence.

## Setup

```bash
python -m venv venv
# Windows (PowerShell): .\venv\Scripts\Activate.ps1
# macOS/Linux:         source venv/bin/activate

pip install -r requirements.txt
```

## Configuration (`.env`)

Copy `.env.sample` to `.env` and fill in your Meta credentials:

```dotenv
META_APP_ID=your_app_id_here
META_APP_SECRET=your_app_secret_here
META_ACCESS_TOKEN=your_access_token_here
LEAD_FORM_ID=your_lead_form_id_here
```

### Live API vs. Auto-Fallback Offline Mode

- **Live API mode**: Activated automatically when both `META_ACCESS_TOKEN` and `LEAD_FORM_ID` are set to non-placeholder values. Queries:
  `GET https://graph.facebook.com/v16.0/{LEAD_FORM_ID}/leads?fields=id,created_time,field_data&access_token={META_ACCESS_TOKEN}`
  with `paging.next` pagination and exponential-backoff retries on timeouts, HTTP 429, and 5xx responses.
- **Offline mode**: Activated automatically if `.env` is missing, credentials are unset/placeholders (e.g. `<your_...>` or `your_..._here`), or when `--offline` is passed. Reads sample leads from `data/meta_leads_sample.json`.

## CLI Usage

```bash
# Fetch leads since a UTC ISO 8601 timestamp and export JSON (default)
python -m src.fetcher --since 2025-07-01T00:00:00+0000 --output json

# Export new leads as CSV
python -m src.fetcher --output csv

# Force offline mode even when .env has live credentials
python -m src.fetcher --offline --output json
```

### Flags

| Flag | Description | Default |
| --- | --- | --- |
| `--since` | ISO 8601 timestamp; excludes leads older than this time | None |
| `--output` | Export format (`json` or `csv`) | `json` |
| `--offline` | Force offline mode using `data/meta_leads_sample.json` | `False` |

## Output Format & Idempotency

- **Export files**: Writes deduplicated new leads to `new_leads.json` (pretty-printed UTF-8) or `new_leads.csv` (with header row). If 0 new leads are found, no output file is overwritten.
- **Normalized schema**:
  - `lead_id`
  - `name` (from `full_name`, or `first_name` + `last_name`)
  - `email`
  - `phone` (from `phone_number` or `phone`)
  - `timestamp` (`created_time`)
- **Validation**: Leads missing both `email` and `phone` are skipped and logged as warnings.
- **Idempotency**: Exported `lead_id` values are recorded in `data/seen_leads.db` (`seen_leads` table with `lead_id` and `processed_at`). Re-running skips previously seen leads.

## Submission Notes

- Ensure `.env`, `venv/`, `__pycache__/`, and `data/seen_leads.db` remain excluded (covered by `.gitignore`) when packaging or pushing your submission.
- Keep `.env.sample` with placeholder values only.
- Include sample CLI run logs verifying initial extraction and idempotent re-run behavior.
