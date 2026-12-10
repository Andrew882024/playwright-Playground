"""What we ask Gemini and how we read its answer.

Prompt text, the response schema + validation, main-image selection, and the mapping
from a validated answer to ``instagram_posts`` column values. No I/O lives here.
"""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime
from typing import Any, Literal, Optional
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, model_validator

MAX_IMAGES = 6

_POST_DESC_MIN_WORDS = 50
_POST_DESC_MAX_WORDS = 200
_EVENT_TITLE_MAX_CHARS = 50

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


# ---------------------------------------------------------------------------
# Response schema
# ---------------------------------------------------------------------------


class DateTimeParts(BaseModel):
    model_config = ConfigDict(extra="ignore")

    year: Optional[int] = None
    month: Optional[int] = None
    day: Optional[int] = None
    hour: Optional[int] = None
    minute: Optional[int] = None
    timezone: Optional[str] = None
    timezone_iana: Optional[str] = None
    assumptions_note: Optional[str] = None


def _word_count(text: str) -> int:
    """Count whitespace-delimited tokens (Gemini word targets)."""
    return len(re.findall(r"\S+", (text or "").strip()))


class PostAnalysisAI(BaseModel):
    """Validated Gemini output for one post."""

    model_config = ConfigDict(extra="ignore")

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
    # Best cover image among those loaded for this request; finalized by resolve_main_image_url.
    main_image_url: Optional[str] = None
    # Set by the analyzer after a successful API call (not returned by Gemini JSON).
    gemini_model: Optional[str] = None

    @model_validator(mode="after")
    def _validate_branch(self) -> PostAnalysisAI:
        if self.is_event:
            if not (self.event_title or "").strip():
                raise ValueError("event_title is required when is_event is true")
            if not (self.provider_name or "").strip():
                raise ValueError("provider_name is required when is_event is true")
            body = (self.event_description or "").strip()
            if not body:
                raise ValueError("event_description is required when is_event is true")
        else:
            body = (self.description or "").strip()
            if not body:
                raise ValueError("description is required when is_event is false")
        field = "event_description" if self.is_event else "description"
        wc = _word_count(body)
        if wc < _POST_DESC_MIN_WORDS or wc > _POST_DESC_MAX_WORDS:
            raise ValueError(
                f"{field} must be {_POST_DESC_MIN_WORDS}–{_POST_DESC_MAX_WORDS} words (got {wc})"
            )
        return self


def parse_response(text: str) -> PostAnalysisAI:
    """Parse Gemini's text (optionally fenced) into a validated PostAnalysisAI.

    Raises json.JSONDecodeError or pydantic.ValidationError (a ValueError) on bad output.
    """
    text = (text or "").strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if fence:
        text = fence.group(1).strip()
    return PostAnalysisAI.model_validate(json.loads(text))


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------


def image_urls_from_post(post: dict[str, Any], limit: int = MAX_IMAGES) -> list[str]:
    """Image (not video) CDN URLs from the scrape bundle, in carousel order, deduped."""
    omu = post.get("openable_media_urls")
    urls: list[str] = []
    if isinstance(omu, dict):
        largest = omu.get("largest")
        if isinstance(largest, list):
            urls.extend(str(u) for u in largest if isinstance(u, str))
    elif isinstance(omu, list):
        urls.extend(str(u) for u in omu if isinstance(u, str))
    out: list[str] = []
    for u in urls:
        low = u.lower()
        if ".mp4" in low or "/v/t16/" in low or "video" in low:
            continue
        base = low.split("?", 1)[0]
        looks_like_image = base.endswith((".jpg", ".jpeg", ".png", ".webp", ".gif")) or (
            "/v/t51." in u and (".jpg" in base or "jpg" in u)
        )
        if not looks_like_image:
            continue
        if u not in out:
            out.append(u)
        if len(out) >= limit:
            break
    return out


def _taken_at_reference_line(taken_at: Any, tz: ZoneInfo) -> str:
    if taken_at is None:
        return "Post taken_at: (missing) — use caption only for dates."
    try:
        ts = int(taken_at)
    except (TypeError, ValueError):
        return f"Post taken_at: (invalid {taken_at!r}) — use caption only for dates."
    dt = datetime.fromtimestamp(ts, tz=tz)
    utc = datetime.fromtimestamp(ts, tz=ZoneInfo("UTC"))
    return (
        f"Post taken_at (Unix seconds): {ts}\n"
        f"Same instant in {tz.key}: {dt.strftime('%Y-%m-%d %H:%M:%S %Z')}\n"
        f"Same instant in UTC: {utc.strftime('%Y-%m-%d %H:%M:%S UTC')}\n"
        "Use this to resolve relative phrases like 'this Saturday' or 'tomorrow'."
    )


def _caption_text_from_post(post: dict[str, Any]) -> str:
    raw = post.get("comments")
    if isinstance(raw, list):
        for c in raw:
            if isinstance(c, dict) and c.get("kind") == "caption":
                return (c.get("text") or "").strip()
    leg = post.get("caption") or post.get("comment")
    return (leg.strip() if isinstance(leg, str) else "") or ""


def build_user_prompt(
    post: dict[str, Any],
    tz: ZoneInfo,
    loaded_image_urls: list[str],
) -> str:
    """User-turn text sent after the images. ``loaded_image_urls`` = images actually attached."""
    ref_line = _taken_at_reference_line(post.get("taken_at"), tz)
    num_images = len(loaded_image_urls)
    title = post.get("title") or ""
    caption = _caption_text_from_post(post)
    user = post.get("from_username") or ""
    link = post.get("permalink") or ""
    shortcode = post.get("shortcode") or ""
    comments_block = ""
    raw_comments = post.get("comments")
    if isinstance(raw_comments, list) and raw_comments:
        lines: list[str] = []
        n = 0
        for c in raw_comments:
            if not isinstance(c, dict):
                continue
            kind = c.get("kind")
            if kind == "caption":
                who = (c.get("username") or user or "?").strip()
                body = (c.get("text") or "").strip()
                n += 1
                lines.append(f"{n}. [caption] @{who}: {body}")
            elif kind == "reply" or kind is None:
                who = (c.get("username") or "?").strip()
                body = (c.get("text") or "").strip()
                n += 1
                lines.append(f"{n}. [reply] @{who}: {body}")
        if lines:
            comments_block = "comments:\n" + "\n".join(lines) + "\n\n"
    text_block = (
        comments_block
        if comments_block
        else f"comments:\n1. [caption] @{user or '?'}: {caption}\n\n"
        if caption
        else ""
    )
    img_note = (
        f"{num_images} image(s) are attached after this text (flyer/carousel)."
        if num_images
        else "No images could be loaded; use title and comments text only."
    )
    schema = f"""
Respond with JSON only, with these keys:
- is_event (boolean)
If is_event is true:
  - event_title (string): at most {_EVENT_TITLE_MAX_CHARS} characters (letters, digits, spaces, punctuation all count); keep it short and headline-style.
  - provider_name (string)
  - start (object or null): year, month, day, hour, minute, timezone?, timezone_iana?, assumptions_note?
  - end (object or null): same shape as start; null if unknown
  - duration (string or null): e.g. "7:00 PM – 9:00 PM"
  - duration_minutes (integer or null)
  - event_description (string): prose summary of the activity for a student feed;
    must be {_POST_DESC_MIN_WORDS}–{_POST_DESC_MAX_WORDS} words inclusive (count words as whitespace-separated tokens).
If is_event is false:
  - description (string): what this post is about;
    must be {_POST_DESC_MIN_WORDS}–{_POST_DESC_MAX_WORDS} words inclusive (count words as whitespace-separated tokens).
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
    url_block = ""
    if loaded_image_urls:
        lines = "\n".join(f"  - {u}" for u in loaded_image_urls)
        url_block = (
            "\nImage URLs loaded for analysis (main_image_url must be one of these or null):\n"
            f"{lines}\n"
        )
    return (
        f"{schema}\n\n"
        f"{ref_line}\n\n"
        f"from_username: {user}\n"
        f"shortcode: {shortcode}\n"
        f"permalink: {link}\n"
        f"title: {title}\n"
        f"{text_block}"
        f"{img_note}"
        f"{url_block}"
    )


# ---------------------------------------------------------------------------
# Main image selection
# ---------------------------------------------------------------------------


def _cdn_url_match_key(url: str) -> str:
    """Compare CDN URLs ignoring query/fragment and trivial scheme/host casing."""
    u = (url or "").strip()
    if not u:
        return ""
    parsed = urlparse(u)
    scheme = (parsed.scheme or "https").lower()
    if scheme == "http":
        scheme = "https"
    netloc = (parsed.netloc or "").lower()
    path = (parsed.path or "").rstrip("/")
    return f"{scheme}://{netloc}{path}"


def resolve_main_image_url(
    cand_raw: str | None,
    loaded: list[str],
    *,
    shortcode_label: str,
) -> tuple[str | None, str | None]:
    """Pick canonical main_image_url from model output and loaded URLs.

    Returns (url_or_none, extra_raw_notes_line). When images were loaded we always return a
    non-null URL (first in carousel order if the model omits or picks an unmatched string).
    """
    if not loaded:
        return None, None
    if len(loaded) == 1:
        return loaded[0], None

    cand = (cand_raw or "").strip()
    if cand in set(loaded):
        return cand, None

    key_to_canonical: dict[str, str] = {}
    for u in loaded:
        k = _cdn_url_match_key(u)
        if k and k not in key_to_canonical:
            key_to_canonical[k] = u

    if cand:
        kc = _cdn_url_match_key(cand)
        if kc and kc in key_to_canonical:
            chosen = key_to_canonical[kc]
            if chosen != cand:
                msg = "main_image_url matched a loaded image after URL normalization (model string differed)."
                print(f"  AI [{shortcode_label}]: {msg}", file=sys.stderr)
                return chosen, msg
            return chosen, None

    if cand:
        msg = (
            "main_image_url not in loaded set after normalization; "
            "defaulted to first loaded image (Instagram cover order)."
        )
    else:
        msg = "main_image_url omitted by model; defaulted to first loaded image (Instagram cover order)."
    print(f"  AI [{shortcode_label}]: {msg}", file=sys.stderr)
    return loaded[0], msg


# ---------------------------------------------------------------------------
# Answer → DB columns
# ---------------------------------------------------------------------------


def _zone_for_datetime_parts(parts: DateTimeParts, default_tz: ZoneInfo) -> ZoneInfo:
    iana = (parts.timezone_iana or "").strip()
    hint = (parts.timezone or "").strip()
    # timezone_iana is trusted as-is; free-text timezone only if it looks like Area/City.
    for name in (iana, hint if "/" in hint else ""):
        if name:
            try:
                return ZoneInfo(name)
            except ZoneInfoNotFoundError:
                pass
    return default_tz


def _datetime_from_parts(parts: DateTimeParts | None, default_tz: ZoneInfo) -> datetime | None:
    """Full calendar date required (y/m/d); hour/minute default to 0. No invented year."""
    if parts is None:
        return None
    y, mo, d = parts.year, parts.month, parts.day
    if y is None or mo is None or d is None:
        return None
    h = 0 if parts.hour is None else int(parts.hour)
    mi = 0 if parts.minute is None else int(parts.minute)
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        return None
    try:
        return datetime(y, mo, d, h, mi, tzinfo=_zone_for_datetime_parts(parts, default_tz))
    except (ValueError, TypeError, OSError):
        return None


def ai_to_db_update_values(ai: PostAnalysisAI, default_tz: ZoneInfo) -> dict[str, Any]:
    """Column → value for the analyzed instagram_posts row (always sets ai_analyzed=True)."""
    start_at = _datetime_from_parts(ai.start, default_tz) if ai.is_event else None
    end_at = _datetime_from_parts(ai.end, default_tz) if ai.is_event else None
    chosen = (ai.main_image_url or "").strip()
    loc = (ai.location or "").strip()
    event_title = (ai.event_title or "").strip() if ai.is_event else None
    if event_title and len(event_title) > _EVENT_TITLE_MAX_CHARS:
        event_title = event_title[:_EVENT_TITLE_MAX_CHARS].rstrip()
    body = (ai.event_description if ai.is_event else ai.description) or ""
    words = re.findall(r"\S+", body.strip())
    return {
        "is_event": ai.is_event,
        "event_title": event_title,
        "provider_name": (ai.provider_name or "").strip() if ai.is_event else None,
        "post_description": " ".join(words[:_POST_DESC_MAX_WORDS]),
        "duration_in_minutes": ai.duration_minutes,
        "confidence": ai.confidence,
        "ai_model": ai.gemini_model,
        "ai_analyzed": True,
        "event_start_at": start_at,
        "event_end_at": end_at,
        "main_image_url": chosen or None,
        "location": loc or None,
    }


# ---------------------------------------------------------------------------
# Terminal output
# ---------------------------------------------------------------------------


def _clip_one_line(s: str, max_len: int) -> str:
    t = " ".join((s or "").split())
    return t if len(t) <= max_len else t[: max_len - 1] + "…"


def format_ai_terminal_summary(shortcode: str, ai: PostAnalysisAI) -> str:
    """Human-readable one-line summary of a successful analysis (stdout)."""
    conf = ai.confidence or "?"
    sc = shortcode or "?"
    mod = ai.gemini_model or "?"
    if ai.is_event:
        parts = [
            f'title="{_clip_one_line(ai.event_title or "", 72)}"',
            f'provider="{_clip_one_line(ai.provider_name or "", 48)}"',
        ]
        if ai.duration:
            parts.append(f'when="{_clip_one_line(ai.duration, 40)}"')
        elif ai.start and ai.start.year and ai.start.month and ai.start.day:
            y, m, d = ai.start.year, ai.start.month, ai.start.day
            parts.append(f"start={y:04d}-{m:02d}-{d:02d}")
        if (ai.location or "").strip():
            parts.append(f'loc="{_clip_one_line(ai.location or "", 56)}"')
        return f"  AI [{sc}] model={mod} {conf}: event — {' | '.join(parts)}"
    desc = _clip_one_line(ai.description or "", 110)
    return f"  AI [{sc}] model={mod} {conf}: not an event — {desc}"
