# fomo_align contract

This is the module's building instruction for AI agent.

Each module is separate from the others, so we do not depend on functions outside this module. We can use external libraries, but not code from other modules inside the app folder. If code from another module is useful, copy it or rewrite it here instead of importing it. The only shared code this module uses is `Blueprint_db` at the project root (the `instagram_posts` model and `SessionLocal`).

This module can be run as a script from the repo root:

```
python app/fomo_align/align_from_fomo.py
```

## Purpose

FOMO (the remote backend) is the source of truth for `instagram_posts`. The scraper pipeline can run on any machine, so before the pipeline does any work, the local table must become exactly the same as FOMO, ids included. That way a new machine does not re-scrape or re-analyze posts that FOMO already has. After the pipeline pushes new rows, this module runs again so the new local rows take the ids FOMO assigned.

Direction is only FOMO -> local. This module never writes to FOMO.

## Input

Settings, read directly from `.env` at the repo root (the script crashes if one is missing):

- `FOMO_SYNC_URL`: the full FOMO ingest URL, for example `http://localhost:8002/sync/instagram-posts`.
- `FOMO_SYNC_API_KEY`: sent as `Authorization: Bearer <key>`.

From FOMO:

- `GET  {FOMO_SYNC_URL}/manifest` returns `{"rows": [{"id", "profile_username", "post_shortcode", "updated_at"}, ...]}`, one entry per FOMO row.
- `POST {FOMO_SYNC_URL}/fetch` with body `{"ids": [...]}` (at most 50 ids) returns `{"rows": [...]}` with all 27 columns of those rows. Datetimes are ISO strings.

From the local database: `id, profile_username, post_shortcode, updated_at` of every `instagram_posts` row.

## Output

- The local `instagram_posts` table has exactly the same rows as FOMO, and every column is equal, including `id`, `created_at` and `updated_at`.
- The local id sequence (`instagram_posts_id_seq`) is set to FOMO's max id.
- One printed summary line: how many rows were unchanged, deleted and pulled.

## Rules

1. Two posts are the same post when `(profile_username, post_shortcode)` is equal.
2. A local row is kept only if FOMO has the same post with the same `id` and the same `updated_at` (compared as datetimes; NULL equals NULL).
3. Every other local row is deleted. That includes posts FOMO does not have, so local work that was never pushed is dropped. FOMO wins.
4. Every FOMO row whose post was not kept locally is pulled and inserted with FOMO's `id` and all of FOMO's values.
5. Download every row to pull before changing anything locally. If any request fails, or FOMO returns a different number of rows than asked, stop with an error and leave the local table untouched.
6. Apply the deletes, the inserts and the sequence update in one transaction.
7. If FOMO returns 0 rows while the local table has rows, refuse to run (most likely a wrong URL or a broken FOMO) and leave the local table untouched.
8. Running this module twice in a row must report `deleted 0, pulled 0` the second time.
