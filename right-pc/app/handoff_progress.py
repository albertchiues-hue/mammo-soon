"""Record physician progress for the assistant's view, off the UI thread.

Only on a PC set to the physician role. Opening a case is recorded once it has a
published draft; writing to RIS always is, see claim(). Progress never moves
backwards: once sent or completed, reopening does not write "reading" again.
Failures are silent; the board shows what is stored.
"""
from __future__ import annotations

import threading

from bridge import handoff_role
from bridge import handoff_status as status
from bridge import handoff_store as store
from bridge import prior_sync as sync

UNREADABLE = "無法讀取協作紀錄，不能確認助理端是否正在暫存這張檢單。"
ORDER = {"reading": 0, "sent": 1, "done_ris": 2, "done_manual": 2}


def record(case: sync.Case, draft_revision: int, state: str, folder=None) -> store.Progress | None:
    if handoff_role.role() != "doctor":
        return None
    folder = folder or sync.configured_folder()
    if not folder:
        return None
    known = store.listing(folder)
    current = store.latest(folder, "read", case, known)
    if current is not None and (ORDER[current.state] > ORDER[state] or
                                (current.state == state and current.draft_revision == draft_revision)):
        return current
    return store.add_progress(folder, case, draft_revision, state, base=known.revision("read", case.key))


def _claim(case: sync.Case, draft_revision: int, folder) -> str:
    known = store.listing(folder)
    case = store.resolve(folder, case, known)
    if not known.revision("read", case.key):  # any record of the physician freezes the case
        try:
            store.add_progress(folder, case, draft_revision, "reading", base=0)
        except store.Conflict:
            pass  # this program's own background record came first
    # Read after writing. The assistant writes its intent first and then looks for this record, so
    # at least one side always sees the other.
    return status.unsettled(store.receipts(folder, case))


def claim(case_key: str, exam: str, draft_revision: int = 0, *, timeout: float = 3.0) -> str:
    """Freeze the assistant's automatic temp-save right before the physician's report goes into RIS.

    `draft_revision` is the draft the physician was shown, 0 for none. "" when nothing can be in
    progress, else what has to be checked in RIS first. It covers writing through this program;
    typing in RIS itself is not seen here.
    """
    try:
        if not case_key or handoff_role.role() != "doctor":
            return ""
    except KeyError:  # no LOCALAPPDATA: this PC never chose a role
        return ""
    answer: list[str] = []

    def job():
        try:
            folder = sync.configured_folder()
            answer.append(_claim(sync.Case(case_key, exam), draft_revision, folder) if folder else "")
        except (OSError, ValueError):
            answer.append(UNREADABLE)

    worker = threading.Thread(target=job, daemon=True)
    worker.start()
    worker.join(timeout)
    return answer[0] if answer else UNREADABLE


class Recorder:
    def __init__(self, run=None):
        self.run = run or (lambda job: threading.Thread(target=job, daemon=True).start())
        self.done: set[tuple[str, int, str]] = set()

    def mark(self, case_key: str, exam: str, draft_revision: int, state: str) -> None:
        try:
            case = sync.Case(case_key, exam)
        except ValueError:
            return
        token = (case.key, draft_revision, state)
        if token in self.done:
            return
        self.done.add(token)

        def job():
            try:
                record(case, draft_revision, state)
            except (OSError, ValueError, KeyError):
                self.done.discard(token)

        self.run(job)
