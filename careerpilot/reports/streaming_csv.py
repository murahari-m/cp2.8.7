"""Streaming CSV reporter.

Writes per-state CSV files live -- a row is appended the instant a job changes
state, not at the end of the scan. So you can tail the files while CareerPilot
runs, and if it crashes everything processed so far is already on disk.

Files (under the report dir):
  FoundJobs.csv     -- every job discovered
  RejectedJobs.csv  -- rejected by the Rule Engine (with reason)
  SelectedJobs.csv  -- passed the Rule Engine
  MatchedJobs.csv   -- scored by the AI Engine (score + chosen profile)
  AppliedJobs.csv   -- application submitted / dry-run

Append-only with a header written on first touch; flushed every write.
"""

from __future__ import annotations

import csv
from pathlib import Path

from ..core.logging_setup import get_logger

logger = get_logger(__name__)

_COLUMNS = ["job_id", "portal", "job_title", "company", "location", "salary",
            "experience", "job_url", "status", "detail"]


class StreamingCSVReporter:
    def __init__(self, report_dir: str | Path):
        self.dir = Path(report_dir)
        self.dir.mkdir(parents=True, exist_ok=True)

    def _row(self, job, status: str, detail: str = "") -> dict:
        return {
            "job_id": getattr(job, "job_id", "") or "",
            "portal": getattr(job, "portal", ""),
            "job_title": getattr(job, "job_title", ""),
            "company": getattr(job, "company", ""),
            "location": getattr(job, "location", ""),
            "salary": getattr(job, "salary", ""),
            "experience": getattr(job, "experience", ""),
            "job_url": getattr(job, "job_url", ""),
            "status": status,
            "detail": detail,
        }

    def _append(self, filename: str, row: dict) -> None:
        path = self.dir / filename
        new_file = not path.exists()
        try:
            with path.open("a", newline="", encoding="utf-8") as fh:
                writer = csv.DictWriter(fh, fieldnames=_COLUMNS)
                if new_file:
                    writer.writeheader()
                writer.writerow(row)
                fh.flush()
        except Exception as exc:  # noqa: BLE001 - reporting must never crash a scan
            logger.warning("Streaming CSV write failed (%s): %s", filename, exc)

    # ---- one method per lifecycle event ---------------------------------

    def found(self, job) -> None:
        self._append("FoundJobs.csv", self._row(job, "FOUND"))

    def rejected(self, job, reason: str) -> None:
        self._append("RejectedJobs.csv", self._row(job, "REJECTED", reason))

    def selected(self, job) -> None:
        self._append("SelectedJobs.csv", self._row(job, "SELECTED"))

    def matched(self, job, score, profile: str) -> None:
        self._append("MatchedJobs.csv",
                     self._row(job, "MATCHED", f"score={score} profile={profile}"))

    def applied(self, job, dry_run: bool) -> None:
        self._append("AppliedJobs.csv",
                     self._row(job, "DRY_RUN" if dry_run else "APPLIED"))

    def failed(self, job, reason: str) -> None:
        # Live mirror of the end-of-run failed_jobs.csv so no job is stranded.
        self._append("FailedJobs.csv", self._row(job, "FAILED", reason))
