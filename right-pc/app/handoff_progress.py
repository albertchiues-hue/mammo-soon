"""Record physician progress for the assistant's view, off the UI thread.

Only on a PC set to the physician role. Opening a case is recorded once it has a
published draft; writing to RIS always is, see claim(). Progress never moves
backwards: once sent or completed, reopening does not write "reading" again.
Failures are silent; the board shows what is stored.
"""
from __future__ import annotations

import threading

from bridge import exam_day, handoff_role
from bridge import handoff_status as status
from bridge import handoff_store as store
from bridge import prior_sync as sync
from bridge.mammo_ris_inject import normalize_pid, same_accession

UNREADABLE = "無法讀取協作紀錄，不能確認助理端是否正在暫存這張檢單。"
UNIDENTIFIED = ("RIS 畫面與清單的病歷號、檢單號或攝影日不完整或不一致，無法確認是哪一張檢單，"
                "也不能確認助理端是否正在暫存。請先在 RIS 重新點選這張檢單並重新同步。")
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


def ris_case(demo: dict) -> sync.Case | None:
    """The case RIS shows in this reading, or None when screen and worklist row do not prove one.

    Matching patient IDs are not enough: the row may still be that of the patient's previous order.
    """
    order = demo.get("verifiedOrder") if demo.get("ok") else None
    try:
        return sync.Case.identify(order["pid"], order["acc"], order["exam"]) if order else None
    except (ValueError, TypeError, KeyError, AttributeError):
        return None


# What a form or a report is about, compared with what RIS shows now.
SAME, UNSURE, OTHER, CLASH = "same", "unsure", "other", "clash"


def order_of(demo: dict) -> dict | None:
    """The order in one RIS reading: {pid, acc, exam, image, shown, proven}, None without a patient.

    `acc` is the RIS screen's accession and `shown` the one for the form, which may be the PACS form.
    Without proof there is no exam day, and `acc` is "" when screen and worklist row disagree.
    """
    if not demo.get("ok") or not str(demo.get("patientId") or "").strip():
        return None
    shown = str(demo.get("accessionNo") or "").strip()
    if ris_case(demo) is not None and shown in ("", demo["verifiedOrder"]["acc"], demo["verifiedOrder"].get("image")):
        return {"image": "", **demo["verifiedOrder"], "shown": shown, "proven": True}
    acc = str((demo.get("orderAccession") if "orderAccession" in demo else shown) or "").strip()
    return {"pid": str(demo["patientId"]).strip(), "acc": acc, "exam": "", "image": "", "shown": shown,
            "proven": False}


def typed_order(pid: str, acc: str) -> dict | None:
    """An order only known from what stands in the form. Its accession may be either form."""
    if not pid and not acc:
        return None
    return {"pid": pid, "acc": acc, "exam": "", "image": "", "shown": acc, "proven": False, "typed": True}


def compare_orders(before: dict | None, now: dict | None) -> str:
    """Whether RIS still shows the order that `before` names. The one rule for syncing and writing.

    A similar accession is never the same order. Only a reading that proves an order can replace
    another one's identity; one that proves nothing leaves the question open (UNSURE).
    """
    if before is None or now is None:
        return SAME if before is None else UNSURE
    if before["proven"] and now["proven"]:
        if (before["pid"], before["acc"]) != (now["pid"], now["acc"]):
            return OTHER
        return SAME if before["exam"] == now["exam"] else CLASH
    if before["pid"] and normalize_pid(before["pid"]) != normalize_pid(now["pid"]):
        return OTHER
    old, new = before["acc"], now["acc"]
    if now["proven"]:
        return SAME if not old or old == new or (before.get("typed") and old == now["image"]) else OTHER
    if not new:
        return UNSURE
    if old == new or (not old and not before["proven"]):
        return SAME
    return UNSURE if not old or same_accession(old, new) else OTHER


def _claim(case: sync.Case, draft_revision: int, folder, screen: bool, alias: sync.Case | None) -> str:
    known = store.listing(folder)
    exam_day.require(folder, case, alias, known=known)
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
          alias: sync.Case | None = None, timeout: float = 3.0) -> str:
    """Freeze the assistant's automatic temp-save right before the physician's report goes into RIS.

    `draft_revision` is the draft the physician was shown, 0 for none. "" when nothing can be in
    progress, else what has to be checked in RIS first; not being able to tell is such a reason
    too. A second exam day of the order, or of its PACS accession `alias`, is no question: that text
    starts with exam_day.DAY_CLASH. It covers writing through this program; typing in RIS itself is not seen here.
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
            answer.append(_claim(case, draft_revision, folder, screen, alias) if folder else NO_FOLDER)
        except exam_day.ExamChanged as exc:  # found at the check, or another PC was faster just now
            answer.append(str(exc))
        except (OSError, ValueError):
            answer.append(UNREADABLE)

    worker = threading.Thread(target=job, daemon=True)
    worker.start()
    worker.join(timeout)
    return answer[0] if answer else UNREADABLE


def staged_texts(claimed, *, timeout: float = 3.0) -> tuple[str, ...]:
    """Fingerprints of what this program temp-saved for the case about to be written.

    `claimed` is (case key, exam day, revision) or None. () only when the shared records of this very
    case say that nothing was. Without them (no shared folder on this PC, no answer, case not known)
    another PC may still have temp-saved it, and store.UNKNOWN_TEXT makes the replacement ask first.
    """
    answer: list[tuple[str, ...]] = []

    def job():
        try:
            folder = sync.configured_folder()
            if folder and claimed:
                case = store.resolve(folder, sync.Case(*claimed[:2]))
                answer.append(store.staged_texts(folder, case))
        except (OSError, ValueError, KeyError):  # KeyError: no LOCALAPPDATA
            pass

    worker = threading.Thread(target=job, daemon=True)
    worker.start()
    worker.join(timeout)
    return answer[0] if answer else (store.UNKNOWN_TEXT,)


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
