"""One case at a time: get the target, prepare one checked draft, publish one
version, check and temp-save in RIS, confirm the receipt.

Each step takes immutable inputs (case, draft revision, content fingerprint and
an operation id) and stops on any error, identity mismatch or unknown outcome.
Nothing is retried blindly. A later batch controller (plan C) may feed approved
drafts through the same steps one by one.

RIS temp-save stays manual by default ("RIS 待人工暫存"). An automatic write
needs both the `auto` setting and an agent that offers a dedicated single-case
temp-save action; RisBridgeAgent has none until it is validated in the
hospital's authorised test environment, so production never writes here.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from . import handoff_store as store
from . import prior_sync as sync
from .prior_comparison import comparison_block
from .ris_follow import Target, verify

# The RIS template the physician's formal report replaces later. Kept below the
# staged comparison so mammo_ris_inject finds its anchor and removes the draft.
TEMPLATE = ("> No evident mass lesion, suspicious calcification, architectural distortion are identified.\n"
            "> Small lymph nodes in the bilateral axilla, benign finding is considered.")
# Exam texts confirmed on site to be the untouched template. Empty until the
# authorised test environment confirms them, so only a blank Exam is accepted.
VERIFIED_TEMPLATES: tuple[str, ...] = ()

MANUAL = "manual"


@dataclass(frozen=True)
class Prepared:
    target: Target
    result: sync.Result
    reference: store.Reference
    fingerprint: str
    op: str
    source: str = "review"

    @property
    def case(self) -> sync.Case:
        return self.target.case


@dataclass(frozen=True)
class Outcome:
    state: str            # manual | saved | failed | unknown | refused
    message: str
    receipt: store.Receipt | None = None


def acquire(read_row) -> Target:
    """Step 1: one read of the current RIS row, strictly verified."""
    reading = verify(read_row())
    if not reading.ok:
        raise ValueError(reading.message)
    return reading.target


def prepare(target: Target, result: sync.Result, reference: store.Reference,
            source: str = "review") -> Prepared:
    """Step 2: one checked, immutable draft for exactly this target."""
    case = target.case
    if result.state == "failed":
        raise ValueError("查詢失敗須人工補核，請補登舊片或選擇首篩／無舊片。")
    result.validate(case)
    reference.check(target.pid, target.acc)
    return Prepared(target, result, reference, store.fingerprint(result, reference), store.new_op(), source)


def publish(folder: Path, prepared: Prepared, *, prior_base: sync.Snapshot, draft_base: int,
            assistant: str) -> store.Published:
    """Step 3: prior version first, then the draft that makes it ready."""
    published = store.publish_draft(
        folder, prepared.case, prior_base=prior_base, draft_base=draft_base, result=prepared.result,
        reference=prepared.reference, assistant=assistant, source=prepared.source,
        pid=prepared.target.pid, acc=prepared.target.acc)
    if published.draft.fingerprint != prepared.fingerprint:
        raise sync.Conflict("發布內容與核對內容不同，請重新核對。")
    return published


def staged_text(result: sync.Result) -> str:
    """Only the checked comparison, above the template the final report replaces."""
    block = comparison_block(result)
    if not block:
        raise ValueError("查詢失敗須人工補核。")
    return block + "\n" + TEMPLATE


class RisPort(Protocol):
    can_stage: bool

    def read_row(self) -> dict: ...

    def read_exam_text(self, target: Target) -> str: ...

    def stage_once(self, target: Target, text: str, expected_text: str, op: str) -> str:
        """"saved" with a durable receipt, "not_executed" when known not done; anything else is unknown."""


def _ops(receipts: list[store.Receipt], draft_revision: int) -> dict[str, str]:
    """Final state per operation for one draft revision."""
    finals: dict[str, str] = {}
    for receipt in receipts:
        if receipt.draft_revision == draft_revision:
            finals[receipt.op] = receipt.state
    return finals


def blocked(folder: Path, published: store.Published, *, retry: bool = False) -> str:
    """Why this draft revision may not be written to RIS now, or ""."""
    case = published.case
    known = store.listing(folder)
    if known.revision("draft", case.key) != published.draft.revision:
        return "備稿版本已更動，不自動寫入 RIS，請重新核對。"
    if known.revision("read", case.key):
        return "醫師已開始判讀，已凍結助理端自動寫入。"
    receipts = store.receipts(folder, case, known)
    if any(r.draft_revision > published.draft.revision for r in receipts):
        return "RIS 回執與備稿版本不同步，請人工核對。"
    if any(r.state == "saved" and r.draft_revision < published.draft.revision for r in receipts):
        return "RIS 已暫存較舊版本，備稿差異請人工處理，不自動再寫。"
    finals = _ops(receipts, published.draft.revision)
    if any(state in ("staging", "saved", "unknown") for state in finals.values()):
        return "這一版已寫過或結果待確認，請回查原單，不自動重試。"
    if finals and not retry:
        return "上次確知未執行，請核對後再單獨重試。"
    return ""


def verify_and_stage(folder: Path, published: store.Published, target: Target, port: RisPort | None,
                     *, auto: bool = False, retry: bool = False) -> Outcome:
    """Step 4: re-check everything, then temp-save once (or leave it to the user)."""
    if target.case != published.case:
        return Outcome("refused", "RIS 目前檢單與備稿不符，已停止。")
    reason = blocked(folder, published, retry=retry)
    if reason:
        return Outcome("refused", reason)
    if not auto or port is None or not getattr(port, "can_stage", False):
        return Outcome(MANUAL, "RIS 待人工暫存：請在 RIS 貼上比較段並按暫存，再按「已人工暫存」。")
    reading = verify(port.read_row())
    if not reading.ok or reading.target != target:
        return Outcome("refused", reading.message or "RIS 目前檢單已改變，已停止。")
    current = port.read_exam_text(target)  # fresh read, never the text seen when opened
    if current.strip() and current not in VERIFIED_TEMPLATES:
        return Outcome("refused", "RIS 已有內容（既有暫存、完成、鎖定或未知文字），交人工處理。")
    text = staged_text(published.result)
    known = store.listing(folder)
    base = known.revision("ris", published.case.key)
    op = store.new_op()
    try:  # intent first: a crash or timeout can never look unwritten
        store.add_receipt(folder, published.case, published.draft.revision, "staging", op, base=base)
    except (sync.Conflict, OSError, ValueError):
        return Outcome("refused", "無法記錄暫存意圖，未寫入 RIS。")
    try:
        answer = port.stage_once(target, text, current, op)
    except Exception:
        answer = "unknown"
    state = {"saved": "saved", "not_executed": "failed"}.get(answer, "unknown")
    return confirm(folder, published, state, op, source="agent")


def confirm(folder: Path, published: store.Published, state: str, op: str | None = None,
            *, source: str = "manual") -> Outcome:
    """Step 5: record the receipt (or the user's check of the original order)."""
    messages = {"saved": "RIS 已暫存。", "failed": "暫存失敗（確知未執行），核對後可單獨重試。",
                "unknown": "結果待確認：請回查原單，勿自動重試。"}
    try:
        base = store.listing(folder).revision("ris", published.case.key)
        receipt = store.add_receipt(folder, published.case, published.draft.revision, state,
                                    op or store.new_op(), base=base, source=source)
    except (sync.Conflict, OSError, ValueError):
        return Outcome("unknown", "回執未能記錄，結果待確認：請回查原單。")
    return Outcome(state, messages[state], receipt)


def mark_manual_saved(folder: Path, published: store.Published) -> Outcome:
    """The assistant temp-saved in RIS by hand and checked the order."""
    if store.listing(folder).revision("draft", published.case.key) != published.draft.revision:
        return Outcome("refused", "備稿版本已更動，請重新核對。")
    return confirm(folder, published, "saved", source="manual")


class AgentPort:
    """RisBridgeAgent on this PC. Reads only; it has no dedicated temp-save action yet."""
    can_stage = False

    def read_row(self) -> dict:
        from . import mammo_ris_inject as ris
        sel = ris.load_selectors()
        return ris._request("read_worklist_row", timeout=3.0, patientPath=sel.get("patientPath"),
                            accessionPath=sel.get("accessionPath"))

    def read_exam_text(self, target: Target) -> str:
        raise NotImplementedError

    def stage_once(self, target, text, expected_text, op) -> str:
        raise NotImplementedError
