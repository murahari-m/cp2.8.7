"""CSV report generation (P005 §17).

CSV files are exports only -- SQLite remains the source of truth. Reports are
regenerated from the database; the files are never edited in place.
"""

from __future__ import annotations

import csv
from pathlib import Path

from ..core.logging_setup import get_logger
from ..db.database import Database

logger = get_logger(__name__)

_REPORTS = {
    "jobs_found.csv": "SELECT * FROM jobs WHERE status='FOUND'",
    "jobs_rejected.csv": "SELECT * FROM jobs WHERE status='REJECTED'",
    "jobs_matched.csv": "SELECT * FROM jobs WHERE status='MATCHED'",
    "jobs_applied.csv": "SELECT * FROM applications WHERE dry_run=0",
    "failed_jobs.csv": "SELECT * FROM failed_jobs",
}


class CSVReporter:
    def __init__(self, db: Database, report_dir: str | Path):
        self.db = db
        self.report_dir = Path(report_dir)
        self.report_dir.mkdir(parents=True, exist_ok=True)

    def generate_all(self) -> list[str]:
        written: list[str] = []
        conn = self.db.connect()
        for filename, query in _REPORTS.items():
            rows = conn.execute(query).fetchall()
            path = self.report_dir / filename
            with open(path, "w", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                if rows:
                    writer.writerow(rows[0].keys())
                    writer.writerows([tuple(r) for r in rows])
                else:
                    writer.writerow(["(no records)"])
            written.append(str(path))
        logger.info("Generated %s CSV reports", len(written))
        return written

    def daily_summary_data(self) -> dict[str, int]:
        """Structured counts for 'today' -- reusable for Telegram and files."""
        conn = self.db.connect()

        def one(sql: str) -> int:
            row = conn.execute(sql).fetchone()
            return row[0] if row else 0

        return {
            "found": one("SELECT COUNT(*) FROM jobs WHERE date(discovered_at)=date('now')"),
            "rejected": one("SELECT COUNT(*) FROM jobs WHERE status='REJECTED' "
                            "AND date(discovered_at)=date('now')"),
            "matched": one("SELECT COUNT(*) FROM jobs WHERE status='MATCHED' "
                           "AND date(discovered_at)=date('now')"),
            "applied": one("SELECT COUNT(*) FROM applications WHERE dry_run=0 "
                           "AND date(applied_at)=date('now')"),
            "manual_review": one("SELECT COUNT(*) FROM jobs WHERE status='MANUAL_REVIEW' "
                                 "AND date(updated_at)=date('now')"),
            "failed": one("SELECT COUNT(*) FROM failed_jobs "
                          "WHERE date(last_attempt)=date('now')"),
        }

    def generate_daily_summary(self) -> tuple[str, str]:
        """Write a readable daily summary file. Returns (text, file_path)."""
        from datetime import datetime, timezone
        d = self.daily_summary_data()
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        text = (
            f"CareerPilot Daily Summary - {stamp}\n"
            f"{'-' * 40}\n"
            f"Jobs found today      : {d['found']}\n"
            f"Rejected (rules)      : {d['rejected']}\n"
            f"Matched (AI)          : {d['matched']}\n"
            f"Applied (live)        : {d['applied']}\n"
            f"Manual review needed  : {d['manual_review']}\n"
            f"Failed                : {d['failed']}\n"
        )
        path = self.report_dir / f"daily_summary_{stamp}.txt"
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        logger.info("Daily summary written to %s", path)
        return text, str(path)
