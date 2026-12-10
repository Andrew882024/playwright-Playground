"""
Everything between "we have a post from the database" and "we have values to save".

ask_gemini(post):
  1. downloads the post's images,
  2. sends system prompt + images + the post (as JSON) to Gemini once,
  3. parses the answer into PostAnalysisAI,
  4. returns the instagram_posts column values to write.

Needs GEMINI_API_KEY in the environment when this file is imported
(ai_analyze.py imports Blueprint_db first, which loads .env).
"""

import json
import os
import re
from datetime import datetime
from typing import Literal, Optional
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from google import genai
from google.genai import types
from pydantic import BaseModel

MODEL = "gemini-2.5-flash"
GEMINI_TIMEOUT_SECONDS = 90
IMAGE_TIMEOUT_SECONDS = 30
MAX_IMAGES = 6
TIMEZONE = ZoneInfo("America/Los_Angeles")

POST_DESC_MIN_WORDS = 50
POST_DESC_MAX_WORDS = 200
EVENT_TITLE_MAX_CHARS = 50

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# One client for the whole program. This line runs once, when the file is first imported;
# every worker thread then shares this same client.
client = genai.Client(
    api_key=os.environ["GEMINI_API_KEY"],
    http_options=types.HttpOptions(api_version="v1beta", timeout=GEMINI_TIMEOUT_SECONDS * 1000),
)


# ---------------------------------------------------------------------------
# Prompt (do not change the wording without asking)
# ---------------------------------------------------------------------------

SYSTEM_INSTRUCTION = """You analyze Instagram posts for a campus/student-audience feed.
Return a single JSON object matching the user's schema. No markdown, no code fences.

Event vs not:
- An EVENT is a scheduled happening with a specific date/time window people can attend
  (workshops, fairs, meetings, performances, deadlines for in-person activities, etc.).
- NOT an event: general announcements, tips, memes, ticket-sale windows without the main event
  date in the post, reposts that are purely promotional text, or vague content with no
  schedulable occurrence.

Rules:
- Use the post's title, comments array (caption + thread replies), and any attached images (flyers).
- Resolve relative dates ("this Saturday", "tomorrow") using the reference datetime provided.
- If you cannot resolve year/month/day or time from the text, use null for those fields and
  explain in raw_notes. Do not invent a year.
- For events, provider_name is the organizing host (student council, department, etc.); use
  from_username only if no clearer host is named.
- duration should be human-readable when possible (e.g. "7:00 PM – 9:00 PM"). Include
  duration_minutes when you can compute it.
- Times: use 24-hour fields in start/end (hour 0-23, minute 0-59). If only 12h text is given,
  convert and note ambiguity in raw_notes.
- For non-events, description must be prose; for events, event_description must be prose.
  Each must be 50–200 words (count whitespace-separated tokens), inclusive.
- location: when the post states where something happens (room, building, campus, address,
  city/neighborhood, or "Online" / a meeting link), output a short human-readable string; use null
  if no place is given or it does not apply.
- main_image_url (when images are provided): pick the single image that best represents this post
  in a small feed card. For events, prefer the slide/flyer with the clearest title, date, time, and
  location; avoid a purely decorative slide if another slide has the schedule. For non-events,
  prefer the strongest visual summary (hero graphic, infographic, or clearest message). Prefer
  legible text and the slide that would make someone understand the post without reading the caption.
  The value must be exactly one of the listed loaded image URL strings when multiple URLs exist.
"""

SCHEMA_TEXT = f"""
Respond with JSON only, with these keys:
- is_event (boolean)
If is_event is true:
  - event_title (string): at most {EVENT_TITLE_MAX_CHARS} characters (letters, digits, spaces, punctuation all count); keep it short and headline-style.
  - provider_name (string)
  - start (object or null): year, month, day, hour, minute, timezone?, timezone_iana?, assumptions_note?
  - end (object or null): same shape as start; null if unknown
  - duration (string or null): e.g. "7:00 PM – 9:00 PM"
  - duration_minutes (integer or null)
  - event_description (string): prose summary of the activity for a student feed;
    must be {POST_DESC_MIN_WORDS}–{POST_DESC_MAX_WORDS} words inclusive (count words as whitespace-separated tokens).
If is_event is false:
  - description (string): what this post is about;
    must be {POST_DESC_MIN_WORDS}–{POST_DESC_MAX_WORDS} words inclusive (count words as whitespace-separated tokens).
Always include when possible:
  - confidence: "low" | "medium" | "high"
  - raw_notes (string or null): ambiguities or missing info
  - location (string or null): venue, building/room, campus, neighborhood, address, or Online / meeting link
    if clearly stated; otherwise null
  - main_image_url (string or null): when "Image URLs loaded for analysis" lists URLs below, set this
    to exactly one of those strings (copy verbatim) — the single image that best represents the post
    in a feed (events: clearest title/date/time/location on a flyer; non-events: strongest visual hook
    or clearest message; prefer legible text over decorative-only slides). If that list is empty, use null.
"""


# ---------------------------------------------------------------------------
# Output format (what Gemini must return; matches SCHEMA_TEXT)
# ---------------------------------------------------------------------------


class DateTimeParts(BaseModel):
    year: Optional[int] = None
    month: Optional[int] = None
    day: Optional[int] = None
    hour: Optional[int] = None
    minute: Optional[int] = None
    timezone: Optional[str] = None
    timezone_iana: Optional[str] = None
    assumptions_note: Optional[str] = None


class PostAnalysisAI(BaseModel):
    is_event: bool
    event_title: Optional[str] = None
    provider_name: Optional[str] = None
    description: Optional[str] = None
    start: Optional[DateTimeParts] = None
    end: Optional[DateTimeParts] = None
    duration: Optional[str] = None
    duration_minutes: Optional[int] = None
    event_description: Optional[str] = None
    confidence: Optional[Literal["low", "medium", "high"]] = None
    raw_notes: Optional[str] = None
    location: Optional[str] = None
    main_image_url: Optional[str] = None


# ---------------------------------------------------------------------------
# Input: images and the post
# ---------------------------------------------------------------------------


def image_urls_from_post(post: dict) -> list[str]:
    """Up to MAX_IMAGES image URLs of the post, in the order of its "largest" list. Videos are skipped.

    post["openable_media_urls"] is {"largest": [...], "other": [...]} as written by the scraper,
    or {} when the post has no media (see row_to_post in ai_analyze.py).
    """
    image_urls = []
    for url in post["openable_media_urls"].get("largest", []):
        # Instagram video links are .mp4 files under /v/t16/; Gemini only gets images.
        if ".mp4" in url or "/v/t16/" in url:
            continue
        image_urls.append(url)
        if len(image_urls) == MAX_IMAGES:
            break
    return image_urls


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


def post_for_gemini(post: dict) -> dict:
    """The post fields Gemini reads. posted_at is the reference datetime for relative dates."""
    posted_at = None
    if post["taken_at"] is not None:
        posted_at = datetime.fromtimestamp(post["taken_at"], tz=TIMEZONE).strftime("%Y-%m-%d %H:%M %Z (%A)")

    return {
        "from_username": post["from_username"],
        "permalink": post["permalink"],
        "title": post["title"],
        "posted_at": posted_at,
        "comments": post["comments"],
    }


def build_prompt(post: dict, sent_image_urls: list[str]) -> str:
    """The text Gemini gets after the images: output format, the post as JSON, and the image list."""
    post_json = json.dumps(post_for_gemini(post), ensure_ascii=False, indent=2)
    prompt = SCHEMA_TEXT
    prompt += "\nPost (posted_at is the reference datetime for 'this Saturday', 'tomorrow', ...):\n"
    prompt += post_json + "\n"

    if sent_image_urls:
        prompt += "\nImage URLs loaded for analysis (main_image_url must be one of these or null):\n"
        for url in sent_image_urls:
            prompt += f"  - {url}\n"
    else:
        prompt += "\nNo images could be loaded; use title and comments text only.\n"
    return prompt


# ---------------------------------------------------------------------------
# Answer -> database column values
# ---------------------------------------------------------------------------


def pick_main_image_url(ai_choice: str | None, sent_urls: list[str]) -> str | None:
    """Use Gemini's pick if it is one of the images we sent; otherwise use the first one."""
    if not sent_urls:
        return None
    if ai_choice in sent_urls:
        return ai_choice
    return sent_urls[0]


def datetime_from_parts(parts: DateTimeParts | None) -> datetime | None:
    """Build an event time from Gemini's start/end object.

    Needs year, month and day (we never guess them); hour and minute default to 0.
    Time zone: timezone_iana if valid, else `timezone` if it looks like "Area/City", else TIMEZONE.
    """
    if parts is None or parts.year is None or parts.month is None or parts.day is None:
        return None

    hour = 0
    if parts.hour is not None:
        hour = parts.hour
    minute = 0
    if parts.minute is not None:
        minute = parts.minute

    zone_names = []
    if parts.timezone_iana:
        zone_names.append(parts.timezone_iana.strip())
    if parts.timezone and "/" in parts.timezone:
        zone_names.append(parts.timezone.strip())
    zone = TIMEZONE
    for name in zone_names:
        try:
            zone = ZoneInfo(name)
            break
        except (ZoneInfoNotFoundError, ValueError):
            continue

    try:
        return datetime(parts.year, parts.month, parts.day, hour, minute, tzinfo=zone)
    except ValueError:
        return None  # e.g. February 30 or hour 25


def to_db_values(ai: PostAnalysisAI, main_image_url: str | None) -> dict:
    """instagram_posts column -> value for an analyzed post (always sets ai_analyzed = True)."""
    if ai.is_event:
        body = ai.event_description
    else:
        body = ai.description
    if body is None:
        body = ""
    words = re.findall(r"\S+", body)
    post_description = " ".join(words[:POST_DESC_MAX_WORDS])

    location = None
    if ai.location and ai.location.strip():
        location = ai.location.strip()

    values = {
        "is_event": ai.is_event,
        "event_title": None,
        "provider_name": None,
        "event_start_at": None,
        "event_end_at": None,
        "post_description": post_description,
        "duration_in_minutes": ai.duration_minutes,
        "confidence": ai.confidence,
        "location": location,
        "main_image_url": main_image_url,
        "ai_model": MODEL,
        "ai_analyzed": True,
    }

    if ai.is_event:
        title = ""
        if ai.event_title:
            title = ai.event_title.strip()
        values["event_title"] = title[:EVENT_TITLE_MAX_CHARS].rstrip()

        provider = ""
        if ai.provider_name:
            provider = ai.provider_name.strip()
        values["provider_name"] = provider

        values["event_start_at"] = datetime_from_parts(ai.start)
        values["event_end_at"] = datetime_from_parts(ai.end)

    return values


# ---------------------------------------------------------------------------
# Ask Gemini (one worker job, minus the database write)
# ---------------------------------------------------------------------------


def ask_gemini(post: dict) -> dict:
    """Send one post (images + text) to Gemini once and return the column values to save."""
    # 1. Download the images. Each one is sent right after a line naming its URL.
    image_urls = image_urls_from_post(post)
    contents = []
    sent_image_urls = []
    for url in image_urls:
        image = download_image(url)
        if image is None:
            continue  # skip images that fail to download
        data, mime_type = image
        contents.append(f"Image URL: {url}")
        contents.append(types.Part.from_bytes(data=data, mime_type=mime_type))
        sent_image_urls.append(url)

    # 2. Then the text: output format + the post as JSON + the list of image URLs.
    contents.append(build_prompt(post, sent_image_urls))

    # 3. Ask once. response_schema makes Gemini answer in the PostAnalysisAI shape.
    #    Any error (timeout, 429, invalid answer, ...) is raised to the caller.
    response = client.models.generate_content(
        model=MODEL,
        contents=contents,
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_INSTRUCTION,
            temperature=0.2,
            response_mime_type="application/json",
            response_schema=PostAnalysisAI,
        ),
    )
    ai = PostAnalysisAI.model_validate_json(response.text)

    # 4. Main image: Gemini's pick if valid. If no image could be downloaded at all,
    #    still store the post's first image URL so the feed card has a picture.
    main_image_url = pick_main_image_url(ai.main_image_url, sent_image_urls)
    if main_image_url is None and image_urls:
        main_image_url = image_urls[0]

    return to_db_values(ai, main_image_url)
