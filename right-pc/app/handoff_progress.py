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
UNIDENTIFIED = "RIS 目前檢單缺少病歷號、檢單號或攝影日，不能確認助理端是否正在暫存這張檢單。"
NO_FOLDER = "這台電腦未設定共用資料夾，不能確認助理端是否正在暫存這張檢單。"
MOVED = "RIS 目前檢單與這份報告載入時的檢單不同。"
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


def is_physician() -> bool:
    try:
        return handoff_role.role() == "doctor"
    except KeyError:  # no LOCALAPPDATA: this PC never chose a role
        return False


def ris_case(demo: dict) -> tuple[sync.Case | None, bool]:
    """(the case RIS shows in this reading or None, whether its accession is the screen's own)."""
    try:
        if not demo.get("ok"):
            return None, False
        return sync.Case.identify(str(demo.get("patientId") or ""),
                                  str(demo.get("orderAccession") or demo.get("accessionNo") or ""),
                                  str(demo.get("examDate") or "")), bool(demo.get("screenAccession"))
    except ValueError:
        return None, False


def _claim(case: sync.Case, draft_revision: int, folder, screen: bool) -> str:
    known = store.listing(folder)
    if screen and case.key in known.links:
        return store.LINK_CLASH
    case = store.resolve(folder, case, known)
    if not known.revision("read", case.key):  # any record of the physician freezes the case
        try:
            store.add_progress(folder, case, draft_revision, "reading", base=0)
        except store.Conflict:
            pass  # this program's own background record came first
    # Read after writing. The assistant writes its intent first and then looks for this record, so
    # at least one side always sees the other.
    return status.unsettled(store.receipts(folder, case))


def claim(case_key: str, exam: str, draft_revision: int = 0, *, screen: bool = False,
          timeout: float = 3.0) -> str:
    """Freeze the assistant's automatic temp-save right before the physician's report goes into RIS.

    `draft_revision` is the draft the physician was shown, 0 for none. "" when nothing can be in
    progress, else what has to be checked in RIS first; not being able to tell is such a reason
    too. It covers writing through this program; typing in RIS itself is not seen here.
    """
    if not is_physician():
        return ""
    try:
        case = sync.Case(case_key, exam)
    except (TypeError, ValueError):
        return UNIDENTIFIED
    answer: list[str] = []

    def job():
        try:
            folder = sync.configured_folder()
            answer.append(_claim(case, draft_revision, folder, screen) if folder else NO_FOLDER)
        except (OSError, ValueError):
            answer.append(UNREADABLE)

    worker = threading.Thread(target=job, daemon=True)
    worker.start()
    worker.join(timeout)
    return answer[0] if answer else UNREADABLE


def staged_texts(claimed, *, timeout: float = 3.0) -> tuple[str, ...]:
    """Fingerprints of what this program temp-saved for the case about to be written, if any.

    `claimed` is (case key, exam day, revision) or None. () also when they cannot be read: then only
    text that nobody can have edited is still replaced without a question.
    """
    if not claimed:
        return ()
    answer: list[tuple[str, ...]] = []

    def job():
        try:
            folder = sync.configured_folder()
            if folder:
                case = store.resolve(folder, sync.Case(*claimed[:2]))
                answer.append(store.staged_texts(folder, case))
        except (OSError, ValueError, KeyError):
            pass

    worker = threading.Thread(target=job, daemon=True)
    worker.start()
    worker.join(timeout)
    return answer[0] if answer else ()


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
