"""Run the whole pipeline in order, one step after another.

Run from the repo root:  python app/run_all.py

Steps:
  start Postgres -> create tables -> align from FOMO -> scrape Instagram -> AI analyze
  -> deduplicate events -> S3 image backfill -> push changes to FOMO -> align from FOMO

FOMO is the source of truth. The first align makes the local table match FOMO before any
work starts (so already scraped/analyzed posts are skipped). The push sends only new or
changed rows. The last align pulls those rows back so local ids match FOMO's ids.

If a step fails, the pipeline stops there and reports which step failed.
"""

import subprocess
import sys
from pathlib import Path

# This file lives in app/, so the repo root is one level up.
REPO_ROOT = Path(__file__).resolve().parents[1]

# sys.executable is the Python running this file, so every step uses the same venv.
PYTHON = sys.executable

# Each step is (name, command). Every command runs from the repo root so .env is found.
STEPS: list[tuple[str, list[str]]] = [
    # --wait blocks until the Postgres healthcheck passes, so the next steps can connect.
    ("Start Postgres", ["docker", "compose", "up", "-d", "--wait"]),
    ("Create tables", [PYTHON, "Blueprint_db.py"]),
    ("Align from FOMO", [PYTHON, "app/fomo_align/align_from_fomo.py"]),
    ("Scrape Instagram", [PYTHON, "app/instagram_scraper/sync_ins.py"]),
    ("AI analyze", [PYTHON, "app/ai_analyze_service_mutithread/ai_analyze.py"]),
    ("Deduplicate events", [PYTHON, "app/event_deduplication_module/deduplicate_events.py"]),
    ("S3 image backfill", [PYTHON, "app/add_our_own_s3_url/add_our_own_s3_url.py"]),
    ("Push changes to FOMO", [PYTHON, "app/fomo_sync/sync_service.py"]),
    # Pull the pushed rows back so new rows take FOMO's ids.
    ("Align from FOMO (after push)", [PYTHON, "app/fomo_align/align_from_fomo.py"]),
]


def main() -> None:
    total = len(STEPS)
    step_number = 0

    for name, command in STEPS:
        step_number += 1
        print(f"\n===== Step {step_number}/{total}: {name} =====", flush=True)

        # The step's own output (prints, tracebacks) goes straight to this terminal.
        completed = subprocess.run(command, cwd=REPO_ROOT)

        if completed.returncode != 0:
            raise RuntimeError(
                f"Pipeline stopped at step {step_number}/{total}: {name} "
                f"(exit code {completed.returncode}). See the output above for the error."
            )

        print(f"----- Step {step_number}/{total} done: {name} -----", flush=True)

    print(f"\nAll {total} steps finished successfully.")


if __name__ == "__main__":
    main()
