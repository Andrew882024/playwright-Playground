"""
Analyze Instagram posts with Gemini, 8 at a time, and write the results back to the database.

How it works:
  1. Load up to 100 posts that are not analyzed yet (ai_analyzed = false, posted in the last 50 days).
     If there are none, we are done.
  2. Give them to 8 workers. Each worker takes one post at a time, asks Gemini once
     (gemini_prompt.ask_gemini, 90 second timeout), and writes the answer to the database right away.
     If anything goes wrong, the post is recorded as a failure and the worker moves on.
  3. On the 10th failure we stop: posts not started yet are cancelled, posts already
     running are allowed to finish, then we raise an error listing every failure.
  4. When all posts of the batch are finished, go back to step 1.

Failed posts stay ai_analyzed = false, so the next batch (or next run) tries them again.

This file owns the database and the thread pool. Everything about Gemini is in gemini_prompt.py.

Run from the repo root:
  python app/ai_analyze_service_mutithread/ai_analyze.py

Needs GEMINI_API_KEY in .env (loaded by Blueprint_db).
"""

import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select

# Make the repo root importable when this file is run directly.
REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

# Blueprint_db must be imported first: it loads .env, and gemini_prompt needs GEMINI_API_KEY on import.
from Blueprint_db import InstagramPosts, SessionLocal  # noqa: E402

from app.ai_analyze_service_mutithread.gemini_prompt import ask_gemini  # noqa: E402

WORKERS = 8
BATCH_SIZE = 100
MAX_FAILURES = 10
RECENT_DAYS = 50


def load_unanalyzed_posts(limit: int) -> list[dict]:
    """Return up to `limit` posts from the last RECENT_DAYS days that are not analyzed yet."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=RECENT_DAYS)
    query = (
        select(InstagramPosts)
        .where(InstagramPosts.ai_analyzed.is_(False))
        .where(InstagramPosts.posted_time >= cutoff)
        .order_by(InstagramPosts.id)
        .limit(limit)
    )
    with SessionLocal() as session:
        rows = session.execute(query).scalars().all()
        posts = []
        for row in rows:
            posts.append(row_to_post(row))
        return posts


def row_to_post(row: InstagramPosts) -> dict:
    """Copy the columns the prompt needs into a plain dict (safe to hand to another thread)."""
    comments = []
    if isinstance(row.comments_json, dict) and isinstance(row.comments_json.get("comments"), list):
        comments = row.comments_json["comments"]

    media_urls = {}
    if isinstance(row.additional_image_urls, dict):
        media_urls = row.additional_image_urls

    taken_at = None
    if row.posted_unix_seconds is not None:
        taken_at = int(row.posted_unix_seconds)

    title = ""
    if row.post_title:
        title = row.post_title

    return {
        "id": row.id,
        "shortcode": row.post_shortcode,
        "permalink": row.post_url,
        "title": title,
        "taken_at": taken_at,
        "from_username": row.profile_username,
        "comments": comments,
        "openable_media_urls": media_urls,
    }


def save_to_db(post_id: int, values: dict) -> None:
    """Write the column values onto the post's row. `values` always sets ai_analyzed = true."""
    with SessionLocal() as session:
        row = session.get(InstagramPosts, post_id)
        for column, value in values.items():
            setattr(row, column, value)
        row.updated_at = datetime.now(timezone.utc)
        session.commit()


def handle_post(post: dict) -> dict:
    """One worker job: ask Gemini about one post, then save the answer."""
    values = ask_gemini(post)
    save_to_db(post["id"], values)
    return values


def summary_line(shortcode: str, values: dict) -> str:
    """One line for the terminal describing what was saved for a post."""
    if not values["is_event"]:
        return f"  OK [{shortcode}] not an event: {values['post_description'][:100]}"

    start = "no start time"
    if values["event_start_at"] is not None:
        start = values["event_start_at"].strftime("%Y-%m-%d %H:%M")
    location = "no location"
    if values["location"]:
        location = values["location"]
    return f'  OK [{shortcode}] event: "{values["event_title"]}" by {values["provider_name"]} | {start} | {location}'


def main() -> None:
    pool = ThreadPoolExecutor(max_workers=WORKERS)
    succeeded = 0
    failures = []  # list of (shortcode, error message)
    stopping = False

    while not stopping:
        # Step 1: load the next batch. Nothing left means we are done.
        posts = load_unanalyzed_posts(BATCH_SIZE)
        if not posts:
            break
        print(f"Loaded {len(posts)} post(s). Analyzing with {WORKERS} workers...")

        # Step 2: hand every post to the pool. Each post is picked up by exactly one worker.
        # `jobs` maps each submitted job back to its post, so we know which post finished.
        jobs = {}
        for post in posts:
            job = pool.submit(handle_post, post)
            jobs[job] = post

        # Step 3: wait for the batch, handling each post as soon as it finishes.
        for job in as_completed(jobs):
            if job.cancelled():
                continue
            post = jobs[job]
            try:
                values = job.result()
                succeeded += 1
                print(summary_line(post["shortcode"], values))
            except Exception as error:
                message = f"{type(error).__name__}: {error}"[:300]
                failures.append((post["shortcode"], message))
                print(f"  FAILED [{post['shortcode']}] {message}")

            # Step 4: on the 10th failure, cancel posts that have not started.
            # Posts already running keep going; we still wait for them in this loop.
            if len(failures) >= MAX_FAILURES and not stopping:
                stopping = True
                print(f"Reached {MAX_FAILURES} failures, stopping after running posts finish...")
                for other_job in jobs:
                    other_job.cancel()

    pool.shutdown()
    print(f"Succeeded: {succeeded}, failed: {len(failures)}")

    if stopping:
        lines = []
        for shortcode, message in failures:
            lines.append(f"  {shortcode}: {message}")
        raise RuntimeError(f"AI analyze stopped after {len(failures)} failures:\n" + "\n".join(lines))

    # We only get here when a batch came back empty, so every post that failed earlier
    # was picked up again by a later batch and succeeded.
    if failures:
        print("Failures during this run (all retried in a later batch and succeeded):")
        for shortcode, message in failures:
            print(f"  {shortcode}: {message}")
    print("All done.")


if __name__ == "__main__":
    main()
