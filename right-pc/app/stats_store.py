"""Persistent patient-deduplicated screening report counter and date-range statistics."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
import sqlite3
from typing import Optional

from app.config import data_dir
from bridge.mammo_ris_inject import normalize_pid


@dataclass(frozen=True)
class DailyStatRow:
    stat_date: str
    unique_patients: int
    positive_patients: int
    negative_patients: int
    unique_exams: int
    total_lesions: int


@dataclass(frozen=True)
class StatsSummary:
    start_date: str
    end_date: str
    date_field: str
    unique_patients: int
    positive_patients: int
    negative_patients: int
    positive_rate: Optional[float]
    unique_exams: int
    total_lesions: int
    daily_rows: list[DailyStatRow]


class StatsStore:
    """SQLite store tracking unique patients saved (zero PII: no name/national ID/DOB)."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else (data_dir() / "mammo_stats.db")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._session_pids: set[str] = set()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS report_saves (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    norm_pid TEXT NOT NULL,
                    exam_key TEXT NOT NULL,
                    accession_no TEXT NOT NULL DEFAULT '',
                    save_date TEXT NOT NULL,
                    exam_date TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL DEFAULT '0',
                    is_positive INTEGER NOT NULL DEFAULT 1,
                    finding_count INTEGER NOT NULL DEFAULT 0,
                    radiologist TEXT NOT NULL DEFAULT '',
                    save_count INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(norm_pid, exam_key)
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_report_saves_save_date ON report_saves(save_date)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_report_saves_exam_date ON report_saves(exam_date)")

    def record_save(
        self,
        patient_id: str,
        *,
        accession_no: str = "",
        exam_date: str = "",
        save_date: str | None = None,
        category: str = "0",
        is_positive: bool = True,
        finding_count: int = 0,
        radiologist: str = "",
    ) -> bool:
        """Upsert one saved report; repeated saves or multi-lesions for the same patient stay deduplicated."""
        norm_pid = normalize_pid(patient_id)
        if not norm_pid:
            return False

        eff_save_date = (save_date or date.today().isoformat()).strip()
        eff_exam_date = (exam_date or "").strip()
        acc = (accession_no or "").strip()
        # Same accession (or same day if accession absent) updates the existing exam row in place
        exam_key = f"acc:{acc.upper()}" if acc else f"day:{eff_exam_date or eff_save_date}"
        now_iso = datetime.now().isoformat(timespec="seconds")

        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO report_saves (
                    norm_pid, exam_key, accession_no, save_date, exam_date,
                    category, is_positive, finding_count, radiologist,
                    save_count, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(norm_pid, exam_key) DO UPDATE SET
                    accession_no = CASE WHEN excluded.accession_no != '' THEN excluded.accession_no ELSE report_saves.accession_no END,
                    save_date = excluded.save_date,
                    exam_date = CASE WHEN excluded.exam_date != '' THEN excluded.exam_date ELSE report_saves.exam_date END,
                    category = excluded.category,
                    is_positive = excluded.is_positive,
                    finding_count = excluded.finding_count,
                    radiologist = excluded.radiologist,
                    save_count = report_saves.save_count + 1,
                    updated_at = excluded.updated_at
                """,
                (
                    norm_pid,
                    exam_key,
                    acc,
                    eff_save_date,
                    eff_exam_date,
                    str(category or "0"),
                    1 if is_positive else 0,
                    max(0, int(finding_count)),
                    str(radiologist or ""),
                    now_iso,
                    now_iso,
                ),
            )

        self._session_pids.add(norm_pid)
        return True

    def get_today_and_session_counts(self, today_iso: str | None = None) -> tuple[int, int]:
        """Return (today_unique_patients, current_session_unique_patients)."""
        today = (today_iso or date.today().isoformat()).strip()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT COUNT(DISTINCT norm_pid) AS cnt FROM report_saves WHERE save_date = ?",
                (today,),
            ).fetchone()
            today_cnt = int(row["cnt"]) if row else 0
        return today_cnt, len(self._session_pids)

    def query_range(
        self,
        start_date: str,
        end_date: str,
        *,
        date_field: str = "save_date",
    ) -> StatsSummary:
        """Query deduplicated unique patients, positive rate, and daily breakdown for [start_date, end_date]."""
        col = "exam_date" if date_field == "exam_date" else "save_date"
        s_dt = (start_date or "").strip()
        e_dt = (end_date or "").strip()
        if s_dt > e_dt:
            s_dt, e_dt = e_dt, s_dt

        with closing(self._connect()) as conn:
            agg = conn.execute(
                f"""
                SELECT
                    COUNT(DISTINCT norm_pid) AS unique_patients,
                    COUNT(DISTINCT CASE WHEN is_positive = 1 THEN norm_pid END) AS positive_patients,
                    COUNT(*) AS unique_exams,
                    COALESCE(SUM(finding_count), 0) AS total_lesions
                FROM report_saves
                WHERE {col} != '' AND {col} >= ? AND {col} <= ?
                """,
                (s_dt, e_dt),
            ).fetchone()

            unique_patients = int(agg["unique_patients"]) if agg else 0
            positive_patients = int(agg["positive_patients"]) if agg else 0
            negative_patients = max(0, unique_patients - positive_patients)
            positive_rate = (positive_patients * 100.0 / unique_patients) if unique_patients > 0 else None
            unique_exams = int(agg["unique_exams"]) if agg else 0
            total_lesions = int(agg["total_lesions"]) if agg else 0

            daily_sql = f"""
                SELECT
                    {col} AS stat_date,
                    COUNT(DISTINCT norm_pid) AS unique_patients,
                    COUNT(DISTINCT CASE WHEN is_positive = 1 THEN norm_pid END) AS positive_patients,
                    COUNT(*) AS unique_exams,
                    COALESCE(SUM(finding_count), 0) AS total_lesions
                FROM report_saves
                WHERE {col} != '' AND {col} >= ? AND {col} <= ?
                GROUP BY {col}
                ORDER BY {col} DESC
            """
            daily_rows = []
            for r in conn.execute(daily_sql, (s_dt, e_dt)).fetchall():
                u_p = int(r["unique_patients"])
                p_p = int(r["positive_patients"])
                daily_rows.append(
                    DailyStatRow(
                        stat_date=str(r["stat_date"]),
                        unique_patients=u_p,
                        positive_patients=p_p,
                        negative_patients=max(0, u_p - p_p),
                        unique_exams=int(r["unique_exams"]),
                        total_lesions=int(r["total_lesions"]),
                    )
                )

        return StatsSummary(
            start_date=s_dt,
            end_date=e_dt,
            date_field=col,
            unique_patients=unique_patients,
            positive_patients=positive_patients,
            negative_patients=negative_patients,
            positive_rate=positive_rate,
            unique_exams=unique_exams,
            total_lesions=total_lesions,
            daily_rows=daily_rows,
        )
