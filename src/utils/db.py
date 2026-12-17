from contextlib import closing
from datetime import datetime, timezone
import os
import sqlite3
from typing import Iterable, Union

DEFAULT_DB_PATH = os.path.join("data", "seen_leads.db")


def _connect(db_path: Union[str, os.PathLike]) -> sqlite3.Connection:
    return sqlite3.connect(os.fspath(db_path))


def init_db(db_path: Union[str, os.PathLike] = DEFAULT_DB_PATH) -> None:
    """Initialize the SQLite database and ensure the seen_leads table exists."""
    path_str = os.fspath(db_path)
    parent = os.path.dirname(path_str)
    if parent:
        os.makedirs(parent, exist_ok=True)

    # Clear whitespace-only placeholder files (e.g. CRLF checkouts) before SQLite opens them.
    if os.path.exists(path_str) and os.path.getsize(path_str) > 0:
        with open(path_str, "rb") as f:
            head = f.read(32)
        if not head.strip():
            os.remove(path_str)

    with closing(_connect(path_str)) as conn, conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS seen_leads (
                lead_id TEXT PRIMARY KEY,
                processed_at TEXT
            )
            """
        )
        columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(seen_leads)").fetchall()
        }
        if "processed_at" not in columns:
            conn.execute("ALTER TABLE seen_leads ADD COLUMN processed_at TEXT")


def is_lead_seen(
    lead_id: str, db_path: Union[str, os.PathLike] = DEFAULT_DB_PATH
) -> bool:
    """Return True if lead_id has already been recorded in seen_leads."""
    with closing(_connect(db_path)) as conn:
        cur = conn.execute(
            "SELECT 1 FROM seen_leads WHERE lead_id = ?", (lead_id,)
        )
        return cur.fetchone() is not None


def mark_leads_seen(
    lead_ids: Iterable[str], db_path: Union[str, os.PathLike] = DEFAULT_DB_PATH
) -> None:
    """Record a batch of lead IDs with the current UTC timestamp."""
    ids = [lead_id for lead_id in lead_ids if lead_id]
    if not ids:
        return

    processed_at = datetime.now(timezone.utc).isoformat()
    rows = [(lead_id, processed_at) for lead_id in ids]

    with closing(_connect(db_path)) as conn, conn:
        conn.executemany(
            "INSERT OR IGNORE INTO seen_leads (lead_id, processed_at) VALUES (?, ?)",
            rows,
        )
