#!/usr/bin/env python3
import argparse
import csv
from datetime import datetime, timezone
import json
import logging
import os
import re
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from dotenv import load_dotenv
import requests

try:
    from src.utils.db import DEFAULT_DB_PATH, init_db, is_lead_seen, mark_leads_seen
except ImportError:
    from utils.db import DEFAULT_DB_PATH, init_db, is_lead_seen, mark_leads_seen

GRAPH_API_BASE = "https://graph.facebook.com/v16.0"
SAMPLE_DATA_PATH = os.path.join("data", "meta_leads_sample.json")
OUTPUT_FIELDS = ("lead_id", "name", "email", "phone", "timestamp")

REQUEST_TIMEOUT_SECONDS = 15
MAX_RETRIES = 3
BASE_BACKOFF_SECONDS = 1.0

logger = logging.getLogger(__name__)


def is_valid_credential(value: Optional[str]) -> bool:
    """Return True if an env credential looks like a real value rather than a template."""
    if not value:
        return False
    cleaned = value.strip()
    if not cleaned or cleaned.startswith("<") or cleaned.endswith(">"):
        return False
    lowered = cleaned.lower()
    if lowered.startswith("your_") or lowered.endswith("_here"):
        return False
    if lowered in {"placeholder", "changeme", "replace_me", "dummy", "none", "null"}:
        return False
    return True


def parse_iso_timestamp(value: str) -> datetime:
    """Parse an ISO 8601 timestamp string into a timezone-aware UTC-comparable datetime."""
    cleaned = value.strip()
    if cleaned.endswith(("Z", "z")):
        cleaned = f"{cleaned[:-1]}+00:00"
    else:
        # Normalize compact offsets like +0000 to +00:00 for Python < 3.11 compatibility.
        cleaned = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", cleaned)

    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _sanitize_url(url: str) -> str:
    return url.split("?", 1)[0]


def _extract_error_message(resp: requests.Response) -> str:
    try:
        payload = resp.json()
        err = payload.get("error")
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])
    except ValueError:
        pass
    return resp.text.strip()[:200] or resp.reason or "Unknown error"


def _retry_delay(resp: Optional[requests.Response], attempt: int) -> float:
    if resp is not None:
        retry_after = resp.headers.get("Retry-After")
        if retry_after and retry_after.isdigit():
            return max(float(retry_after), 0.0)
    return BASE_BACKOFF_SECONDS * (2 ** attempt)


def _get_json_with_retry(
    url: str, params: Optional[Dict[str, str]] = None
) -> Dict[str, Any]:
    safe_url = _sanitize_url(url)

    for attempt in range(MAX_RETRIES + 1):
        try:
            resp = requests.get(url, params=params, timeout=REQUEST_TIMEOUT_SECONDS)
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            if attempt < MAX_RETRIES:
                delay = _retry_delay(None, attempt)
                logger.warning(
                    "Network error requesting %s (%s); retrying in %.1fs (%d/%d)",
                    safe_url,
                    exc,
                    delay,
                    attempt + 1,
                    MAX_RETRIES,
                )
                time.sleep(delay)
                continue
            raise RuntimeError(
                f"Request to {safe_url} failed after {MAX_RETRIES} retries: {exc}"
            ) from exc
        except requests.exceptions.RequestException as exc:
            raise RuntimeError(f"Request to {safe_url} failed: {exc}") from exc

        status = resp.status_code
        if status == 429 or 500 <= status < 600:
            if attempt < MAX_RETRIES:
                delay = _retry_delay(resp, attempt)
                logger.warning(
                    "HTTP %d from %s; retrying in %.1fs (%d/%d)",
                    status,
                    safe_url,
                    delay,
                    attempt + 1,
                    MAX_RETRIES,
                )
                time.sleep(delay)
                continue
            raise RuntimeError(
                f"HTTP {status} from {safe_url} after {MAX_RETRIES} retries: "
                f"{_extract_error_message(resp)}"
            )

        if 400 <= status < 500:
            raise RuntimeError(
                f"Non-retryable HTTP {status} from {safe_url}: "
                f"{_extract_error_message(resp)}"
            )

        try:
            return resp.json()
        except ValueError as exc:
            raise RuntimeError(f"Invalid JSON response from {safe_url}") from exc

    raise RuntimeError(f"Exhausted retries requesting {safe_url}")


def fetch_leads_live(access_token: str, form_id: str) -> Tuple[List[Dict[str, Any]], int]:
    """Fetch all pages of leads for a form from the Meta Graph API."""
    url: Optional[str] = f"{GRAPH_API_BASE}/{form_id}/leads"
    params: Optional[Dict[str, str]] = {
        "fields": "id,created_time,field_data",
        "access_token": access_token,
    }

    all_leads: List[Dict[str, Any]] = []
    pages_fetched = 0

    while url:
        payload = _get_json_with_retry(url, params=params)
        pages_fetched += 1
        page_data = payload.get("data") or []
        if not isinstance(page_data, list):
            raise RuntimeError("Unexpected Meta API response format: 'data' is not a list")
        all_leads.extend(page_data)

        paging = payload.get("paging") or {}
        url = paging.get("next") if isinstance(paging, dict) else None
        # paging.next already embeds query parameters and access token.
        params = None

    return all_leads, pages_fetched


def fetch_leads_offline(
    sample_path: str = SAMPLE_DATA_PATH,
) -> Tuple[List[Dict[str, Any]], int]:
    """Load sample leads from the local JSON fixture."""
    if not os.path.exists(sample_path):
        raise FileNotFoundError(f"Offline sample file not found: {sample_path}")

    with open(sample_path, "r", encoding="utf-8") as f:
        payload = json.load(f)

    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        raise ValueError(f"Invalid sample JSON schema in {sample_path}: expected 'data' list")

    return data, 1


def normalize_lead(raw: Dict[str, Any]) -> Dict[str, Optional[str]]:
    """Flatten a raw Meta lead record into the normalized output schema."""
    fields: Dict[str, str] = {}
    for entry in raw.get("field_data") or []:
        if not isinstance(entry, dict):
            continue
        field_name = entry.get("name")
        if not field_name:
            continue
        values = entry.get("values") or []
        first_val = next(
            (str(v).strip() for v in values if v is not None and str(v).strip()),
            None,
        )
        if first_val:
            fields[str(field_name)] = first_val

    name = fields.get("full_name")
    if not name:
        parts = [fields.get("first_name"), fields.get("last_name")]
        joined = " ".join(p for p in parts if p)
        name = joined or None

    email = fields.get("email")
    phone = fields.get("phone_number") or fields.get("phone")
    raw_id = raw.get("id")

    return {
        "lead_id": str(raw_id).strip() if raw_id is not None and str(raw_id).strip() else None,
        "name": name,
        "email": email,
        "phone": phone,
        "timestamp": raw.get("created_time"),
    }


def export_leads(leads: Sequence[Dict[str, Optional[str]]], output_format: str) -> str:
    """Write normalized leads to new_leads.json or new_leads.csv and return the path."""
    if output_format == "json":
        output_path = "new_leads.json"
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(list(leads), f, indent=2, ensure_ascii=False)
            f.write("\n")
        return output_path

    output_path = "new_leads.csv"
    with open(output_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=OUTPUT_FIELDS)
        writer.writeheader()
        writer.writerows(leads)
    return output_path


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fetch and deduplicate Meta Lead Ads leads."
    )
    parser.add_argument(
        "--since",
        help="Optional ISO 8601 timestamp; leads older than this are filtered out.",
    )
    parser.add_argument(
        "--output",
        choices=["json", "csv"],
        default="json",
        help="Output format for new leads (default: json).",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Force offline mode using data/meta_leads_sample.json.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    args = parse_args(argv)
    load_dotenv()

    since_dt: Optional[datetime] = None
    if args.since:
        try:
            since_dt = parse_iso_timestamp(args.since)
        except ValueError as exc:
            logger.error("Invalid --since timestamp '%s': %s", args.since, exc)
            return 1

    access_token = os.getenv("META_ACCESS_TOKEN")
    form_id = os.getenv("LEAD_FORM_ID")
    has_live_creds = is_valid_credential(access_token) and is_valid_credential(form_id)

    use_offline = args.offline or not has_live_creds
    mode_label = "OFFLINE" if use_offline else "LIVE API"

    if args.offline:
        logger.info("Active mode: OFFLINE (--offline flag specified; source=%s)", SAMPLE_DATA_PATH)
    elif not has_live_creds:
        logger.info(
            "Active mode: OFFLINE (META_ACCESS_TOKEN or LEAD_FORM_ID missing/placeholder; source=%s)",
            SAMPLE_DATA_PATH,
        )
    else:
        logger.info("Active mode: LIVE API (Meta Graph API v16.0, form_id=%s)", form_id.strip())

    try:
        init_db(DEFAULT_DB_PATH)
        if use_offline:
            raw_leads, pages_fetched = fetch_leads_offline(SAMPLE_DATA_PATH)
        else:
            raw_leads, pages_fetched = fetch_leads_live(
                access_token.strip(), form_id.strip()
            )
    except Exception as exc:
        logger.error("Failed to fetch leads: %s", exc)
        return 1

    fetched_count = len(raw_leads)
    filtered_count = 0
    invalid_count = 0
    duplicate_count = 0
    new_leads: List[Dict[str, Optional[str]]] = []
    batch_ids = set()

    for raw in raw_leads:
        if since_dt is not None:
            raw_ts = raw.get("created_time")
            if not raw_ts:
                logger.warning("Skipping lead %s: missing created_time for --since filter", raw.get("id"))
                invalid_count += 1
                continue
            try:
                lead_dt = parse_iso_timestamp(str(raw_ts))
            except ValueError:
                logger.warning("Skipping lead %s: invalid created_time '%s'", raw.get("id"), raw_ts)
                invalid_count += 1
                continue
            if lead_dt < since_dt:
                filtered_count += 1
                continue

        lead = normalize_lead(raw)
        lead_id = lead["lead_id"]

        if not lead_id:
            logger.warning("Skipping lead with missing lead_id")
            invalid_count += 1
            continue

        if not lead["email"] and not lead["phone"]:
            logger.warning("Skipping lead %s: missing both email and phone", lead_id)
            invalid_count += 1
            continue

        if lead_id in batch_ids or is_lead_seen(lead_id, DEFAULT_DB_PATH):
            duplicate_count += 1
            continue

        batch_ids.add(lead_id)
        new_leads.append(lead)

    saved_count = 0
    if new_leads:
        output_path = export_leads(new_leads, args.output)
        mark_leads_seen((lead["lead_id"] for lead in new_leads), DEFAULT_DB_PATH)
        saved_count = len(new_leads)
        logger.info("Exported %d new lead(s) to %s", saved_count, output_path)
    else:
        logger.info("0 new leads found; existing output files left untouched.")

    logger.info(
        "Summary | mode=%s | pages=%d | fetched=%d | filtered=%d | invalid=%d | duplicate=%d | saved=%d",
        mode_label,
        pages_fetched,
        fetched_count,
        filtered_count,
        invalid_count,
        duplicate_count,
        saved_count,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
