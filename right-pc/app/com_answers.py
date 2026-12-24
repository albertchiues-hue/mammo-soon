"""What the right PC tells the workstation when asked over COM.

SerialReceiverManager gets these as `answers` and calls them on the thread that reads the port, so
whatever waits for RIS or for the shared folder runs on a thread of its own and answers later. Nothing here
writes into RIS or changes a report.
"""

from __future__ import annotations

import hashlib
import threading
from typing import Any, Callable, Mapping

from bridge import mammo_ris_inject, prior_comparison

Reply = Callable[..., None]

# Characters. At most three bytes each, so a part stays below 1 KB and holds up the line for 0.1 s at most
PART_LENGTH = 300
_MAX_PARTS = 12


def spawn(work: Callable[[], None]) -> None:
    threading.Thread(target=work, daemon=True, name="MammoComAnswer").start()


def compare_case(demo: Mapping[str, Any], pid: str, date: str) -> dict[str, Any]:
    """The patient on the workstation against the one in RIS: chart number and examination date only.

    "unknown" while RIS is away or changing orders: that must not look like another patient."""
    ris_pid = str(demo.get("patientId") or "")
    if not demo.get("ok") or not ris_pid or not demo.get("demographicsComplete"):
        return {"status": "unknown"}
    ris_date = str(demo.get("examDate") or "")
    same_pid = mammo_ris_inject.normalize_pid(ris_pid) == mammo_ris_inject.normalize_pid(pid)
    same_date = not date or not ris_date or ris_date == mammo_ris_inject.normalize_ris_date(date)
    return {
        "status": "match" if same_pid and same_date else "mismatch",
        "samePid": same_pid, "sameDate": same_date, "pid": ris_pid, "date": ris_date,
    }


def draft_summary(found: prior_comparison.Lookup) -> str:
    """Prior dates and grades, surgery, removed breasts and masses, for reading only."""
    rows = "、".join(f"{taken} {label}".strip() for taken, label in found.rows)
    return "\n".join(filter(None, [f"舊片：{rows}" if rows else "", found.reference, found.message]))


class CaseAnswers:
    """Questions about the case that is open in RIS."""

    def __init__(
        self,
        read: Callable[[], Mapping[str, Any]] = lambda: mammo_ris_inject.read_ris_patient_demographics(),
        lookup: Callable[..., prior_comparison.Lookup] = lambda *a, **k: prior_comparison.lookup(*a, **k),
        spawn: Callable[[Callable[[], None]], None] = spawn,
    ) -> None:
        self._read = read
        self._lookup = lookup
        self._spawn = spawn
        # The draft that is being fetched in parts: for whom, its token, sides and text
        self._draft: tuple[tuple[str, str], str, list[str], list[str]] | None = None

    def _later(self, work: Callable[[], dict[str, Any]], reply: Reply) -> None:
        def run() -> None:
            try:
                answer = work()
            except Exception:
                answer = {"status": "unknown"}
            reply(**answer)

        self._spawn(run)

    def case(self, msg: dict[str, Any], reply: Reply) -> None:
        pid, date = str(msg.get("pid") or ""), str(msg.get("date") or "")
        self._later(lambda: compare_case(self._read(), pid, date), reply)

    def draft(self, msg: dict[str, Any], reply: Reply) -> None:
        pid, date, part = str(msg.get("pid") or ""), str(msg.get("date") or ""), msg.get("part")
        if type(part) is not int or part < 0:
            part = 0
        held = self._draft
        if part and held is not None and held[0] == (pid, date):
            reply(**self._part(held, part))
        elif part:
            reply(status="unknown")
        else:
            self._later(lambda: self._find_draft(pid, date), reply)

    def _find_draft(self, pid: str, date: str) -> dict[str, Any]:
        """Only for the patient and the day that RIS shows at this moment."""
        self._draft = None
        demo = self._read()
        if not pid or not date or not demo.get("examDate") or compare_case(demo, pid, date)["status"] != "match":
            return {"status": "unknown"}
        found = self._lookup(
            demo["patientId"], mammo_ris_inject.order_accession(dict(demo)), demo["examDate"],
            demo.get("imageAccession", ""), screen=bool(demo.get("screenAccession")),
        )
        text = draft_summary(found)
        usable = found.verified and not found.exam_conflict
        parts = [text[i:i + PART_LENGTH] for i in range(0, len(text), PART_LENGTH)][:_MAX_PARTS]
        token = hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
        held = ((pid, date), token, list(found.mastectomy) if usable else [], parts or [""])
        self._draft = held
        return self._part(held, 0)

    @staticmethod
    def _part(held: tuple[tuple[str, str], str, list[str], list[str]], part: int) -> dict[str, Any]:
        (pid, date), token, mastectomy, parts = held
        if part >= len(parts):
            return {"status": "unknown"}
        return {"status": "ok", "pid": pid, "date": date, "token": token, "part": part, "parts": len(parts),
                "text": parts[part], "mastectomy": mastectomy}
