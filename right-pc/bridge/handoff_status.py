"""The collaboration state table, shared by the assistant and physician views.

| event                                  | shown                    | bucket        |
|----------------------------------------|--------------------------|---------------|
| nothing published                      | 待備稿                   | 待備稿        |
| only a legacy prior_sync version       | 已有舊片                 | 待備稿        |
| draft published, no RIS receipt        | 已備妥／RIS 待人工暫存   | 已備妥待判讀  |
| durable temp-save receipt              | RIS 已暫存               | 已備妥待判讀  |
| known not executed                     | 暫存失敗                 | 需處理        |
| timeout, moved on or no receipt        | 結果待確認               | 需處理        |
| physician started                      | 判讀中                   | 判讀中        |
| only uploaded or injected              | 已送入／待確認           | 判讀中        |
| RIS reported formal completion         | 已完成                   | 已完成        |
| physician marked it by hand            | 人工確認完成             | 已完成        |
| records disagree or cannot be read     | 需核對                   | 需處理        |

An unsettled temp-save stays visible as a note next to the physician's state.

A terminal state is never rolled back: a newer draft after completion shows
需核對 while the completion record stays.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path

from . import exam_day
from . import handoff_store as store
from . import prior_sync as sync

BUCKETS = ("待備稿", "已備妥待判讀", "判讀中", "已完成", "需處理")
VIEWS = ("可判讀", "未完成", "全部")
NOT_IMPORTED = "尚未匯入名單"

PENDING = "待備稿"
PRIOR_ONLY = "已有舊片"
READY_MANUAL = "已備妥／RIS 待人工暫存"
READY_AUTO = "已備妥／RIS 待暫存"
SAVED = "RIS 已暫存"
FAILED = "暫存失敗"
UNKNOWN = "結果待確認"
READING = "判讀中"
SENT = "已送入／待確認"
DONE = "已完成"
DONE_MANUAL = "人工確認完成"
CHECK = "需核對"

ALIAS_WAITING = "PACS 單號下的舊片資料尚未納入備稿，請在助理備稿視窗核對"

BUCKET_OF = {
    PENDING: "待備稿", PRIOR_ONLY: "待備稿",
    READY_MANUAL: "已備妥待判讀", READY_AUTO: "已備妥待判讀", SAVED: "已備妥待判讀",
    READING: "判讀中", SENT: "判讀中",
    DONE: "已完成", DONE_MANUAL: "已完成",
    FAILED: "需處理", UNKNOWN: "需處理", CHECK: "需處理",
}


@dataclass(frozen=True)
class CaseState:
    key: str
    exam: str
    seq: int
    batch: int
    state: str
    draft_revision: int = 0
    note: str = ""          # e.g. why it needs checking, or a draft/RIS difference
    terminal: str = ""      # kept completion when CHECK is shown
    list_key: str = ""      # the key in the day's list, when that is the order's PACS form

    @property
    def bucket(self) -> str:
        return BUCKET_OF[self.state]


# Far longer than one temp-save can take (ris_staging.STAGE_TIMEOUT).
STAGING_LIMIT = timedelta(minutes=10)


def open_operations(receipts: list[store.Receipt]) -> list[store.Receipt]:
    """The newest receipt of every temp-save without a final result, oldest first.

    A person who checked the original order in RIS settles the unclear results before that check.
    A write that is still under way is not settled by anything but its own operation.
    """
    finals = {r.op: r for r in receipts}
    checked = max((r.revision for r in receipts if r.state == "saved" and r.source == "manual"), default=0)
    return sorted((r for r in finals.values() if r.state == "staging" or (
        r.state == "unknown" and r.revision > checked)), key=lambda r: r.revision)


def running(folder: Path, receipts: list[store.Receipt]) -> bool:
    """Whether a temp-save may be writing right now. An older one lost its receipt.

    The age comes from the shared folder's clock alone: the time inside a receipt is that of the
    computer that wrote it, and two computers may differ by more than the limit. Raises OSError
    when that clock cannot be read; then nobody may call the operation over.
    """
    return any(r.state == "staging" and store.stored_seconds(folder, r) < STAGING_LIMIT.total_seconds()
               for r in open_operations(receipts))


def unsettled(receipts: list[store.Receipt]) -> str:
    """A temp-save nobody has settled yet: its own operation has no final result."""
    pending = open_operations(receipts)
    return f"第 {pending[-1].draft_revision} 版 RIS 暫存結果待確認，請回查原單" if pending else ""


def _physician(draft: int, progress: store.Progress) -> tuple[str, str, str]:
    if progress.state in store.DONE:
        terminal = DONE if progress.state == "done_ris" else DONE_MANUAL
        if draft > progress.draft_revision:
            return CHECK, f"完成後備稿更新為第 {draft} 版，請核對", terminal
        if progress.draft_revision > draft:
            return CHECK, "完成紀錄與備稿版本不同步，請核對", terminal
        return terminal, "", ""
    if progress.draft_revision > draft:
        return CHECK, "醫師進度與備稿版本不同步，請核對", ""
    note = f"判讀開始後備稿更新為第 {draft} 版" if draft > progress.draft_revision else ""
    return (READING if progress.state == "reading" else SENT), note, ""


def classify(*, has_prior: bool, draft: int, receipts: list[store.Receipt],
             progress: store.Progress | None, auto_stage: bool = False) -> tuple[str, str, str]:
    """(state, note, kept terminal state) for one case."""
    if progress is not None:
        state, note, terminal = _physician(draft, progress)
        return state, "；".join(filter(None, [note, unsettled(receipts)])), terminal
    if not draft:
        return (PRIOR_ONLY if has_prior else PENDING), "", ""
    if any(r.draft_revision > draft for r in receipts):
        return CHECK, "RIS 回執與備稿版本不同步，請核對", ""
    pending = open_operations(receipts)
    if pending:  # before anything recorded by another operation
        last = pending[-1]
        why = f"（{store.reason_text(last.reason)}）" if last.reason else ""
        if last.draft_revision == draft:
            return UNKNOWN, "請回查原單，勿自動重試" + why, ""
        return UNKNOWN, f"第 {last.draft_revision} 版暫存結果待確認，請回查原單，勿自動重試", ""
    mine = [r for r in {r.op: r for r in receipts}.values() if r.draft_revision == draft]
    older_saved = [r for r in receipts if r.draft_revision < draft and r.state == "saved"]
    note = (f"RIS 暫存為第 {older_saved[-1].draft_revision} 版，備稿已更新，請人工處理"
            if older_saved and not mine else "")
    if mine:
        if any(r.state == "saved" for r in mine):
            return SAVED, "", ""
        why = f"（{store.reason_text(mine[-1].reason)}）" if mine[-1].reason else ""
        return FAILED, "確知未執行，核對後可單獨重試" + why, ""
    if older_saved:
        return SAVED, note, ""
    if receipts and receipts[-1].state == "failed":
        note = f"第 {receipts[-1].draft_revision} 版暫存確知未執行，核對後可單獨暫存"
    return (READY_AUTO if auto_stage else READY_MANUAL), note, ""


def case_state(folder: Path, case: sync.Case, entry: store.Entry | None = None,
               known: store.Listing | None = None, auto_stage: bool = False, *,
               alias: sync.Case | None = None, found: dict[str, exam_day.Problem] | None = None) -> CaseState:
    """`alias` is the order's PACS accession, if known. `found`: exam_day.problems() for both, if asked already."""
    known = known or store.listing(folder)
    seq, batch = (entry.seq, entry.batch) if entry else (0, 0)
    try:
        exam_day.require(folder, case, alias, known=known, found=found)
        draft = known.revision("draft", case.key)
        corrected = False
        if draft:  # verify, never trust a name alone
            corrected = known.priors.get(case.key, 0) > store.read_draft(folder, case, draft).prior.revision
        progress = store.latest(folder, "read", case, known)
        state, note, terminal = classify(
            has_prior=case.key in known.priors, draft=draft,
            receipts=store.receipts(folder, case, known), progress=progress, auto_stage=auto_stage)
        if corrected:
            note = "；".join(filter(None, ["舊片資料另有新版，請核對並重新完成備稿", note]))
    except exam_day.ExamChanged as exc:
        return CaseState(case.key, case.exam, seq, batch, CHECK, 0, str(exc))
    except (OSError, ValueError):
        return CaseState(case.key, case.exam, seq, batch, CHECK, 0, "協作檔無法讀取，請核對")
    return CaseState(case.key, case.exam, seq, batch, state, draft, note, terminal)


@dataclass(frozen=True)
class Board:
    day: str
    imported: bool
    cases: tuple[CaseState, ...]

    def counts(self) -> dict[str, int]:
        totals = dict.fromkeys(BUCKETS, 0)
        for case in self.cases:
            totals[case.bucket] += 1
        return totals

    def view(self, name: str) -> list[CaseState]:
        if name == "全部":
            chosen = list(self.cases)
        elif name == "未完成":
            chosen = [c for c in self.cases if c.bucket != "已完成"]
        else:  # 可判讀: ready for the physician or already being read
            chosen = [c for c in self.cases if c.bucket in ("已備妥待判讀", "判讀中")]
        return sorted(chosen, key=lambda c: c.seq)

    def ready_keys(self) -> frozenset[str]:
        return frozenset(c.key for c in self.cases if c.bucket == "已備妥待判讀")


def board(folder: Path, day: str, auto_stage: bool = False) -> Board:
    """The day's list in import order; every confirmed order, drafted or not."""
    known = store.listing(folder)
    work = store.read_list(folder, day, known)
    if work is None:
        return Board(sync.day(day), False, ())
    cases: dict[str, CaseState] = {}
    orders: list[tuple[store.Entry, sync.Case, sync.Case]] = []
    for entry in work.entries:
        listed = sync.Case(entry.key, entry.exam)
        try:
            orders.append((entry, listed, store.resolve(folder, listed, known)))
        except (OSError, ValueError) as exc:
            note = str(exc) if isinstance(exc, exam_day.ExamChanged) else "檢單對照無法讀取，請核對"
            cases[entry.key] = CaseState(entry.key, entry.exam, entry.seq, entry.batch, CHECK, 0, note)
    # Every exam day is looked at in one go, under both names of an order
    found = exam_day.problems(folder, {case for _entry, *both in orders for case in both}, known)
    for entry, listed, case in orders:
        if case.key not in cases or listed.key in found:  # both forms of one order may be listed
            cases[case.key] = replace(case_state(folder, case, entry, known, auto_stage, alias=listed, found=found),
                                      list_key="" if case == listed else entry.key)
        if case != listed:
            try:
                left = store.waiting(folder, listed, case, known)
            except (OSError, ValueError):
                left = None  # its own reading of the order still stands
            if left is not None:
                note = "；".join(filter(None, [ALIAS_WAITING, cases[case.key].note]))
                cases[case.key] = replace(cases[case.key], note=note)
    return Board(work.day, True, tuple(cases.values()))


def summary(counts: dict[str, int]) -> str:
    return "　".join(f"{name} {counts.get(name, 0)}" for name in BUCKETS)


def notification(previous: frozenset[str] | None, current: frozenset[str]) -> str:
    """Tray text for newly ready cases. Counts only, never an identifier."""
    if previous is None:
        return ""
    fresh = len(current - previous)
    return f"新備妥 {fresh} 筆，可開始判讀。" if fresh else ""
