"""Align the local instagram_posts table to FOMO. FOMO is the source of truth.

Run from the repo root:  python app/fomo_align/align_from_fomo.py

See contract/contract.md for the full rules.

Direction is only FOMO -> local:
- A local row is kept only if FOMO has the same (profile_username, post_shortcode)
  with the same id and the same updated_at.
- Every other local row is deleted.
- Every FOMO row that is not kept locally is pulled, with FOMO's id and timestamps.
- The local id sequence is set to FOMO's max id.

All needed rows are downloaded first; local changes happen in one transaction afterwards,
so a network failure never leaves the local table half changed.
"""

from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv
from sqlalchemy import delete, insert, select, text

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from Blueprint_db import InstagramPosts, SessionLocal  # noqa: E402

load_dotenv(REPO_ROOT / ".env")

# Full FOMO ingest URL, e.g. http://localhost:8002/sync/instagram-posts
FOMO_SYNC_URL = os.environ["FOMO_SYNC_URL"].strip().rstrip("/")
FOMO_SYNC_API_KEY = os.environ["FOMO_SYNC_API_KEY"].strip()
MANIFEST_URL = FOMO_SYNC_URL + "/manifest"
FETCH_URL = FOMO_SYNC_URL + "/fetch"
HEADERS = {"Authorization": f"Bearer {FOMO_SYNC_API_KEY}"}
TIMEOUT_SECONDS = 300

# Must not exceed MAX_FETCH_IDS on the FOMO side.
FETCH_IDS_PER_REQUEST = 50

# Columns that FOMO sends as ISO strings and the local table stores as datetimes.
DATETIME_COLUMNS = ["posted_time", "event_start_at", "event_end_at", "created_at", "updated_at"]


def parse_datetime(value: str | None) -> datetime | None:
    if value is None:
        return None
    return datetime.fromisoformat(value)


def main() -> None:
    print(f"FOMO: {FOMO_SYNC_URL}")

    # Step 1: FOMO's manifest -> (profile_username, post_shortcode) -> (id, updated_at).
    with httpx.Client(timeout=TIMEOUT_SECONDS) as client:
        resp = client.get(MANIFEST_URL, headers=HEADERS)
        resp.raise_for_status()
        remote_rows = resp.json()["rows"]

    remote_by_key: dict[tuple[str, str], tuple[int, datetime | None]] = {}
    max_remote_id = 0
    for r in remote_rows:
        key = (r["profile_username"], r["post_shortcode"])
        remote_by_key[key] = (r["id"], parse_datetime(r["updated_at"]))
        if r["id"] > max_remote_id:
            max_remote_id = r["id"]

    # Step 2: the same four fields from the local table.
    with SessionLocal() as session:
        local_rows = session.execute(
            select(
                InstagramPosts.id,
                InstagramPosts.profile_username,
                InstagramPosts.post_shortcode,
                InstagramPosts.updated_at,
            )
        ).all()

    if len(remote_rows) == 0 and len(local_rows) > 0:
        raise RuntimeError(
            f"FOMO returned 0 rows but local has {len(local_rows)}; refusing to empty the local "
            "table. Check FOMO_SYNC_URL and the FOMO server."
        )

    # Step 3: decide which local rows stay, which go, and which FOMO rows to pull.
    kept_keys: set[tuple[str, str]] = set()
    delete_ids: list[int] = []
    for row_id, username, shortcode, updated_at in local_rows:
        key = (username, shortcode)
        remote = remote_by_key.get(key)
        if remote is not None and remote[0] == row_id and remote[1] == updated_at:
            kept_keys.add(key)
        else:
            delete_ids.append(row_id)

    pull_ids: list[int] = []
    for key, remote in remote_by_key.items():
        if key not in kept_keys:
            pull_ids.append(remote[0])
    pull_ids.sort()

    print(
        f"FOMO rows: {len(remote_rows)}, local rows: {len(local_rows)} -> "
        f"unchanged {len(kept_keys)}, delete {len(delete_ids)}, pull {len(pull_ids)}"
    )

    # Step 4: download every row to pull before touching the local table.
    pulled_rows: list[dict[str, Any]] = []
    with httpx.Client(timeout=TIMEOUT_SECONDS) as client:
        for start in range(0, len(pull_ids), FETCH_IDS_PER_REQUEST):
            chunk = pull_ids[start : start + FETCH_IDS_PER_REQUEST]
            resp = client.post(FETCH_URL, headers=HEADERS, json={"ids": chunk})
            resp.raise_for_status()
            rows = resp.json()["rows"]
            if len(rows) != len(chunk):
                raise RuntimeError(
                    f"Asked FOMO for {len(chunk)} rows but got {len(rows)}; FOMO changed during "
                    "the align. Nothing was changed locally; run again."
                )
            for row in rows:
                for column in DATETIME_COLUMNS:
                    row[column] = parse_datetime(row[column])
                pulled_rows.append(row)
    if pull_ids:
        print(f"Downloaded {len(pulled_rows)} row(s) from FOMO.")

    # Step 5 + 6: apply everything in one transaction, then move the id sequence.
    with SessionLocal() as session:
        if delete_ids:
            session.execute(delete(InstagramPosts).where(InstagramPosts.id.in_(delete_ids)))
        if pulled_rows:
            session.execute(insert(InstagramPosts), pulled_rows)
        if max_remote_id > 0:
            session.execute(
                text("SELECT setval(pg_get_serial_sequence('instagram_posts', 'id'), :value)"),
                {"value": max_remote_id},
            )
        session.commit()

    print(
        f"Aligned: unchanged {len(kept_keys)}, deleted {len(delete_ids)}, pulled {len(pulled_rows)}; "
        f"local id sequence set to {max_remote_id}."
    )


if __name__ == "__main__":
    main()
