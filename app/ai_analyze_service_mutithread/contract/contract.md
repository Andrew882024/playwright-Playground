This is the module's building instruction for AI agent.

Each module is separate with others, so we should not depend on functions out of this module.We can use external libraries, but not code from other modules in this codebase in side app folder. If we find some interesting code from other part of this codebase, do not use their function, direct copy and paste it, or just rewrite it in this module. (Blueprint_db at repo root is allowed.)

What the service does: read posts from db, send each one to Gemini, write the answer back to db. Keep it that simple.

Code style: plain and top-to-bottom, so a person can read main() and understand the whole flow. Few functions, every function has input and output types marked (e.g. `def save_to_db(post: dict, ai: PostAnalysisAI) -> None`), no leading underscores, no shortcuts like list/dict comprehensions, generator expressions, `x if c else y` or `a or b` — write them as plain for loops and if statements, no defensive checks (isinstance, "in case it is a list") for data whose format we already know from our own code (db schema, scraper output, row_to_post), settings as constants at the top of the file, English comments.

Files (keep it to these two):
- gemini_prompt.py: everything from "we have a post dict" to "we have column values to save" — the one shared Gemini client (created once at import), image download, system prompt + user prompt, Gemini call, parsing the answer, main image choice, answer → db column values. Entry point: ask_gemini(post) -> dict of column values.
- ai_analyze.py: main + thread pool, load posts from db, row → post dict, handle_post (ask_gemini then save), save to db. It never touches Gemini directly.

Env: only GEMINI_API_KEY, read from .env (Blueprint_db loads it). If it is missing, crash.
Everything else is a constant in ai_analyze.py: model "gemini-2.5-flash", 8 workers, batch 100, max 10 failures, 90s Gemini timeout, last 50 days.

Flow:
1. load up to 100 rows with ai_analyzed = false posted in the last 50 days. If there are none, we are done.
2. put them in the thread pool, 8 workers. Each post is taken by exactly one worker.
3. a worker asks Gemini ONCE (90 second timeout). No retry inside the worker.
   important, when a post is processed it will be updated in the db immediately (ai_analyzed = true).
   If anything fails (timeout, 429, bad answer, ...), record the post and the error, and move on.
4. on the 10th failure in one run: cancel posts not started yet, let running posts finish, then raise an error that lists every failure.
5. when the queue is empty AND no worker has a post in hand (the whole batch is finished), go back to step 1.

Failed posts are NOT excluded: they stay ai_analyzed = false and the next batch picks them up again. The 10-failure limit is what stops a post that keeps failing.

No redis, no other message queue.

Do not change the Gemini prompt unless asked.

the title of an event should not be more than 50 letters long
