"""
Analyze Instagram posts with Gemini, 8 at a time, and write the results back to the database.

How it works:
  1. Load up to 100 posts that are not analyzed yet (ai_analyzed = false, posted in the last 50 days).
     If there are none, we are done.
  2. Give them to 8 workers. Each worker takes one post at a time, asks Gemini once
     (90 second timeout), and writes the answer to the database right away.
     If anything goes wrong, the post is recorded as a failure and the worker moves on.
  3. On the 10th failure we stop: posts not started yet are cancelled, posts already
     running are allowed to finish, then we raise an error listing every failure.
  4. When all posts of the batch are finished, go back to step 1.

Failed posts stay ai_analyzed = false, so the next batch (or next run) tries them again.

Run from the repo root:
  python app/ai_analyze_service_mutithread/ai_analyze.py

Needs GEMINI_API_KEY in .env (loaded by Blueprint_db).
"""

import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from google import genai
from google.genai import types
from sqlalchemy import select

# Make the repo root importable when this file is run directly.
REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from Blueprint_db import InstagramPosts, SessionLocal  # noqa: E402  (also loads .env)

from app.ai_analyze_service_mutithread.gemini_prompt import (  # noqa: E402
    SYSTEM_INSTRUCTION,
    PostAnalysisAI,
    ai_to_db_update_values,
    build_user_prompt,
    format_ai_terminal_summary,
    image_urls_from_post,
    parse_response,
    resolve_main_image_url,
)

MODEL = "gemini-2.5-flash"
WORKERS = 8
BATCH_SIZE = 100
MAX_FAILURES = 10
GEMINI_TIMEOUT_SECONDS = 90
IMAGE_TIMEOUT_SECONDS = 30
RECENT_DAYS = 50
TIMEZONE = ZoneInfo("America/Los_Angeles")

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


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


def download_image(url: str) -> tuple[bytes, str] | None:
    """Return (bytes, mime_type), or None if the download fails."""
    try:
        request = Request(url, headers={"User-Agent": USER_AGENT})
        with urlopen(request, timeout=IMAGE_TIMEOUT_SECONDS) as response:
            data = response.read()
            mime_type = response.headers.get_content_type()
    except Exception:
        return None
    if not mime_type.startswith("image/"):
        mime_type = "image/jpeg"
    return data, mime_type


def ask_gemini(client: genai.Client, post: dict) -> PostAnalysisAI:
    """Send one post (text + images) to Gemini once and return the validated answer."""
    # 1. Download the post's images. Skip any that fail.
    image_urls = image_urls_from_post(post)
    image_parts = []
    loaded_urls = []
    failed_urls = []
    for url in image_urls:
        image = download_image(url)
        if image is None:
            failed_urls.append(url)
            continue
        data, mime_type = image
        image_parts.append(types.Part.from_bytes(data=data, mime_type=mime_type))
        loaded_urls.append(url)

    # 2. Ask Gemini. Any error (timeout, 429, bad JSON, ...) is raised to the caller.
    prompt = build_user_prompt(post, TIMEZONE, loaded_urls)
    # Gemini gets the images first, then the text prompt.
    contents = []
    for image_part in image_parts:
        contents.append(image_part)
    contents.append(prompt)
    response = client.models.generate_content(
        model=MODEL,
        contents=contents,
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_INSTRUCTION,
            temperature=0.2,
            response_mime_type="application/json",
        ),
    )
    ai = parse_response(response.text)

    # 3. Pick the main image: it must be one of the images we actually sent.
    #    If no image could be downloaded, fall back to the first image URL of the post
    #    so the feed card still has a picture.
    main_image_url, main_image_note = resolve_main_image_url(
        ai.main_image_url, loaded_urls, shortcode_label=post["shortcode"]
    )
    if main_image_url is None and image_urls:
        main_image_url = image_urls[0]

    # 4. Keep a note of anything that went wrong along the way.
    notes = []
    if ai.raw_notes:
        notes.append(ai.raw_notes.strip())
    if main_image_note:
        notes.append(main_image_note)
    if failed_urls:
        failed_messages = []
        for url in failed_urls:
            failed_messages.append(f"failed to fetch image: {url[:80]}…")
        notes.append("Images: " + "; ".join(failed_messages))

    raw_notes = None
    if notes:
        raw_notes = "\n".join(notes)

    return ai.model_copy(update={
        "gemini_model": MODEL,
        "main_image_url": main_image_url,
        "raw_notes": raw_notes,
    })


def save_to_db(post: dict, ai: PostAnalysisAI) -> None:
    """Write the analysis onto the post's row. This also sets ai_analyzed = true."""
    values = ai_to_db_update_values(ai, TIMEZONE)

    with SessionLocal() as session:
        row = session.get(InstagramPosts, post["id"])
        for column, value in values.items():
            setattr(row, column, value)
        row.updated_at = datetime.now(timezone.utc)
        session.commit()


def handle_post(client: genai.Client, post: dict) -> PostAnalysisAI:
    """One worker job: analyze one post, then save it."""
    ai = ask_gemini(client, post)
    save_to_db(post, ai)
    return ai


def main() -> None:
    client = genai.Client(
        api_key=os.environ["GEMINI_API_KEY"],
        http_options=types.HttpOptions(api_version="v1beta", timeout=GEMINI_TIMEOUT_SECONDS * 1000),
    )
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
            job = pool.submit(handle_post, client, post)
            jobs[job] = post

        # Step 3: wait for the batch, handling each post as soon as it finishes.
        for job in as_completed(jobs):
            if job.cancelled():
                continue
            post = jobs[job]
            try:
                ai = job.result()
                succeeded += 1
                print(format_ai_terminal_summary(post["shortcode"], ai))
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
