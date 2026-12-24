"""One case at a time: get the target, prepare one checked draft, publish one
version, check and temp-save in RIS, confirm the receipt.

Each step takes immutable inputs (case, draft revision, content fingerprint and
an operation id) and stops on any error, identity mismatch or unknown outcome.
Nothing is retried blindly. A later batch controller (plan C) may feed approved
drafts through the same steps one by one.

RIS temp-save stays manual by default ("RIS 待人工暫存"). An automatic write
needs the `auto` setting and a port that can stage. bridge.ris_staging offers
one only with a hospital-verified profile and an agent that has the dedicated
single-case action. The write follows a published draft, never precedes it.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from app.report_generator import staged_report

from . import exam_day
from . import handoff_store as store
from . import prior_sync as sync
from .handoff_status import STAGING_LIMIT, open_operations, running
from .prior_comparison import comparison_block, comparison_rows, imaged_side
from .ris_follow import Target, verify

ALIAS_CHANGED = "PACS 單號下的舊片資料已更新，請重新核對。"
MANUAL = "manual"
MANUAL_MESSAGE = "RIS 待人工暫存：請在 RIS 貼上比較段並按暫存，再按「標記 RIS 已人工暫存」。"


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
    case = target.case  # always the RIS screen's accession, never its PACS form
    if result.state == "failed":
        raise ValueError("查詢失敗須人工補核，請補登舊片或選擇首篩／無舊片。")
    result.validate(case)
    reference.check(target.pid, target.acc)
    return Prepared(target, result, reference, store.fingerprint(result, reference), store.new_op(), source)


def publish(folder: Path, prepared: Prepared, *, prior_base: sync.Snapshot, draft_base: int,
            assistant: str, alias_base: sync.Snapshot | None = None,
            imaged: str | None = None, batch: str = "") -> store.Published:
    """Step 3: prior version first, then the draft that makes it ready, then its image evidence.

    `alias_base` is the result under the PACS accession that the assistant started from, if any.
    `imaged` is what the PACS query of `batch` (when, see store.BATCH) showed of this examination's
    images, see prior_review.observed_side. None without a PACS query here.
    """
    alias = prepared.target.alias
    known = store.listing(folder)
    exam_day.require(folder, prepared.case, alias, known=known)
    store.refuse_alias(prepared.case, known)
    if alias_base is not None and not alias_base.revision:
        alias_base = None
    if alias_base is not None and (alias is None or alias_base.case != alias):
        # The content started from a result that RIS no longer says belongs to this order.
        raise sync.Conflict(ALIAS_CHANGED)
    replaced = tuple(store.version_in_use(folder, base.case, base.revision, known)
                     for base in (prior_base, alias_base) if base is not None)
    if alias is not None:
        # What waits under the PACS accession must be exactly what the assistant has seen, whether
        # or not the two are linked by now; nothing seen means that nothing may be waiting.
        def seen_all() -> None:
            if store.waiting(folder, alias, prepared.case) != alias_base:
                raise sync.Conflict(ALIAS_CHANGED)

        seen_all()
        if known.revision("draft", prepared.case.key) != draft_base or sync.read(folder, prepared.case) != prior_base:
            raise sync.Conflict("已有更新的備稿，請重新整理並核對。")
        store.link(folder, alias, prepared.case)
        seen_all()
    published = store.publish_draft(
        folder, prepared.case, prior_base=prior_base, draft_base=draft_base, result=prepared.result,
        reference=prepared.reference, assistant=assistant, source=prepared.source,
        pid=prepared.target.pid, acc=prepared.target.acc)
    if published.draft.fingerprint != prepared.fingerprint:
        raise sync.Conflict("發布內容與核對內容不同，請重新核對。")
    if alias is not None:  # only now, and only for the revision that was seen: a later one waits
        store.record_moved(folder, alias_base, prepared.case)
    store.publish_side(folder, prepared.case, imaged, batch, prior=published.prior.revision,
                       draft=published.draft.revision, replaced=replaced)
    return published


def stage_comparison(result: sync.Result) -> str:
    """The checked comparison paragraph of an automatic temp-save."""
    if result.state not in ("found", "first", "none"):
        raise ValueError("查詢失敗須人工補核。")
    if any(taken < "2000" for taken, _label in comparison_rows(result)):
        # The later formal report only recognises 20YY dates when it replaces the draft.
        raise ValueError("含 2000 年以前的舊片日期。")
    return comparison_block(result)


def stage_side(prior: sync.Snapshot, imaged: str) -> str:
    """The imaged side, when the draft and this examination's own images agree. Never a guess.

    The draft only has the total-mastectomy checkboxes, and without one it reads as both breasts,
    which is also what a one-breast examination without that note looks like. So `imaged`, the side
    counted in PACS for exactly this examination, has to say the same.
    """
    side = imaged_side(prior)
    if not side:
        raise ValueError("備稿無法確認攝影側別。")
    if imaged not in ("B", "R", "L"):
        raise ValueError("沒有本次影像張數可核對攝影側別。")
    if imaged != side:
        raise ValueError("本次影像的側別與備稿不符。")
    return side


def stage_order_name(row: dict) -> str:
    """The one order name the agent read for exactly this row.

    The report wording depends on it and an unknown name has a default wording, so a missing
    name, or several different ones, must stop here instead of being classified.
    """
    names = row.get("orderNames")
    if (not isinstance(names, list) or len(names) != 1 or not isinstance(names[0], str)
            or not any(ch.isalpha() for ch in names[0]) or row.get("orderName") != names[0]):
        raise ValueError("RIS 未提供這張檢單唯一的醫囑名稱。")
    return names[0]


@dataclass(frozen=True)
class StageOrder:
    """Everything one temp-save may use. Immutable, for one draft revision and one operation."""
    target: Target
    raw_access: str       # the worklist row's own accessions, exactly as read
    image_access: str
    order_name: str       # as read from this row; the agent reads it again before writing
    report: str           # the whole text, for a blank Exam only
    draft_revision: int
    op: str


@dataclass(frozen=True)
class StageAnswer:
    outcome: str          # staged | not_executed | anything else is ambiguous
    reason: str = ""      # a fixed code, never free text


class RisPort(Protocol):
    can_stage: bool

    def read_row(self) -> dict: ...

    def stage_once(self, order: StageOrder) -> StageAnswer:
        """Temp-save once. "staged" and "not_executed" only when that is known for certain."""


def _write_check(folder: Path, published: store.Published, *, retry: bool = False,
                 own_op: str = "", alias: sync.Case | None = None) -> tuple[str, int]:
    """(why this draft revision may not be written now or "", newest receipt revision).

    `alias` is the order's PACS accession when RIS gave it: its exam day has to be the same one."""
    case, revision = published.case, published.draft.revision
    known = store.listing(folder)
    base = known.revision("ris", case.key)
    try:
        exam_day.require(folder, case, alias, known=known)
    except exam_day.ExamChanged as exc:
        return str(exc), base
    if known.revision("draft", case.key) != revision:
        return "備稿版本已更動，不自動寫入 RIS，請重新核對。", base
    if store.read_draft(folder, case, revision, known) != published:  # damaged files raise
        return "備稿內容與共用資料夾不一致，請重新核對。", base
    if known.priors.get(case.key, 0) > published.prior.revision:
        return "舊片資料另有新版，請核對並重新完成備稿。", base
    if known.revision("read", case.key):
        return "醫師已開始判讀，已凍結助理端自動寫入。", base
    receipts = [r for r in store.receipts(folder, case, known) if r.op != own_op]
    if any(r.draft_revision > revision for r in receipts):
        return "RIS 回執與備稿版本不同步，請人工核對。", base
    finals = {r.op: r for r in receipts}  # last receipt of each operation
    if any(r.state == "saved" and r.draft_revision < revision for r in finals.values()):
        return "RIS 已暫存較舊版本，備稿差異請人工處理，不自動再寫。", base
    if any(r.state != "failed" for r in finals.values()):
        return "這張檢單已寫過或結果待確認，請回查原單，不自動重試。", base
    if finals and not retry:
        return "上次確知未執行，請核對後再單獨重試。", base
    if retry and not finals:
        return "沒有可重試的暫存失敗紀錄，請重新核對。", base
    return "", base


def blocked(folder: Path, published: store.Published, *, retry: bool = False,
            alias: sync.Case | None = None) -> str:
    """Why this draft revision may not be written to RIS now, or ""."""
    return _write_check(folder, published, retry=retry, alias=alias)[0]


def _shared_side(folder: Path, published: store.Published, target: Target) -> store.Evidence:
    """Everything the shared folder says about this examination's images, for this very version."""
    return store.side_evidence(folder, published.case, published.prior.revision, published.draft.revision,
                               alias=target.alias)


def verify_and_stage(folder: Path, published: store.Published, target: Target, port: RisPort | None,
                     *, auto: bool = False, retry: bool = False, imaged: str = "") -> Outcome:
    """Step 4: re-check everything, then temp-save once (or leave it to the user).

    `imaged` is the side counted in this examination's own images: B, R, L or "" when unknown.
    """
    if target.case != published.case:
        return Outcome("refused", "RIS 目前檢單與備稿不符，已停止。")
    try:
        reason, base = _write_check(folder, published, retry=retry, alias=target.alias)
    except (OSError, ValueError):
        return Outcome("refused", "無法核對共用紀錄，未寫入 RIS。")
    if reason:
        return Outcome("refused", reason)
    if auto is not True or port is None or getattr(port, "can_stage", False) is not True:
        return Outcome(MANUAL, MANUAL_MESSAGE)
    try:
        comparison, side = stage_comparison(published.result), stage_side(published.prior, imaged)
        proof = _shared_side(folder, published, target)
        if proof.state != store.NO_EVIDENCE and proof.side != side:  # another computer saw something else
            raise ValueError("共用資料夾的影像側別與本機不符，或無法判定。")
    except OSError:
        return Outcome("refused", "無法核對共用紀錄，未寫入 RIS。")
    except ValueError as exc:
        return Outcome(MANUAL, f"{exc}{MANUAL_MESSAGE}")
    try:
        row = port.read_row()
    except Exception:
        row = {}
    reading = verify(row)
    if not reading.ok or reading.target != target:
        return Outcome("refused", reading.message or "RIS 目前檢單已改變，已停止。")
    if target.image and reading.target.image != target.image:
        # The case was looked up with this pair: its prior result and image counts may come from it.
        return Outcome("refused", "RIS 已不再提供這張檢單的 PACS 單號對照，未寫入 RIS，請重新核對。")
    try:
        other = _unseen_result(folder, published, reading.target)
    except (OSError, ValueError):
        return Outcome("refused", "無法核對共用紀錄，未寫入 RIS。")
    if other is not None:
        return Outcome("refused", "PACS 單號另有一份不同的舊片資料，未寫入 RIS，請重新核對。")
    raw, image = str(row.get("rawAccessNo") or ""), str(row.get("imageAccessNo") or "")
    if not raw and not image:
        return Outcome("refused", "RIS 橋接未提供清單檢單號，無法核對，未寫入 RIS。")
    try:
        order_name = stage_order_name(row)
        report = staged_report(order_name, side, comparison)
    except ValueError as exc:
        return Outcome(MANUAL, f"{exc}{MANUAL_MESSAGE}")
    op = store.new_op()
    try:  # intent first: a crash or timeout can never look unwritten
        intent = store.add_receipt(folder, published.case, published.draft.revision, "staging", op, base=base)
    except exam_day.ExamChanged as exc:
        return Outcome("refused", f"{exc}未寫入 RIS。")
    except (sync.Conflict, OSError, ValueError):
        return Outcome("refused", "無法記錄暫存意圖，未寫入 RIS。")
    try:
        # Without its fingerprint nobody can tell later whether somebody edited the text in RIS.
        store.record_text(folder, intent, report)
        # Last look: the physician or another draft may have come in meanwhile.
        reason = _write_check(folder, published, retry=retry, own_op=op, alias=reading.target.alias)[0]
        if not reason and _shared_side(folder, published, target) != proof:
            reason = "共用資料夾的影像側別剛有更新，請重新核對。"
        if not reason and _unseen_result(folder, published, reading.target) is not None:
            reason = "PACS 單號另有一份不同的舊片資料，請重新核對。"
    except exam_day.ExamChanged as exc:
        reason = str(exc)
    except (OSError, ValueError):
        reason = "無法核對或寫入共用紀錄。"
    if reason:
        stopped = confirm(folder, published, "failed", op, source="agent", reason="STOPPED_BEFORE_WRITE")
        return Outcome(stopped.state, f"{reason}未寫入 RIS。", stopped.receipt)
    try:
        answer = port.stage_once(StageOrder(target, raw, image, order_name, report,
                                            published.draft.revision, op))
        outcome, code = answer.outcome, answer.reason
    except Exception:
        outcome, code = "ambiguous", "NO_RECEIPT"
    state = {"staged": "saved", "not_executed": "failed"}.get(outcome, "unknown")
    if state == "saved":
        code = ""
    elif not store.RIS_REASON.fullmatch(code or ""):
        code = "UNSPECIFIED"
    return confirm(folder, published, state, op, source="agent", reason=code)


def _unseen_result(folder: Path, published: store.Published, target: Target) -> sync.Result | None:
    """A different result under the order's PACS accession that no draft has taken into account."""
    other = store.waiting(folder, target.alias, published.case) if target.alias else None
    return other.result if other is not None and other.result != published.result else None


def confirm(folder: Path, published: store.Published, state: str, op: str | None = None,
            *, source: str = "manual", reason: str = "") -> Outcome:
    """Step 5: record the receipt (or the user's check of the original order)."""
    messages = {"saved": "RIS 已暫存。", "failed": "暫存失敗（確知未執行），核對後可單獨重試。",
                "unknown": "結果待確認：請回查原單，勿自動重試。"}
    try:
        base = store.listing(folder).revision("ris", published.case.key)
        receipt = store.add_receipt(folder, published.case, published.draft.revision, state,
                                    op or store.new_op(), base=base, source=source, reason=reason)
    except (sync.Conflict, OSError, ValueError):
        return Outcome("unknown", "回執未能記錄，結果待確認：請回查原單。")
    return Outcome(state, messages[state] + (f"（{store.reason_text(reason)}）" if reason else ""), receipt)


def mark_manual_saved(folder: Path, published: store.Published, alias: sync.Case | None = None) -> Outcome:
    """The assistant temp-saved in RIS by hand, or found it saved when checking the order.

    This is also how an unclear result or a newer draft after an earlier temp-save is settled. Once
    the physician has started, only an unclear result can still be settled. A write that may still
    be under way on some computer cannot: its own answer has to come first, or enough time has to
    pass on the shared folder's clock.
    """
    case, revision = published.case, published.draft.revision
    try:
        known = store.listing(folder)
        exam_day.require(folder, case, alias, known=known)
        base = known.revision("ris", case.key)
        if known.revision("draft", case.key) != revision:
            return Outcome("refused", "備稿版本已更動，請重新核對。")
        receipts = store.receipts(folder, case, known)
        pending = open_operations(receipts)
        if known.revision("read", case.key) and not pending:
            return Outcome("refused", "醫師已開始判讀，請人工核對。")
        busy = running(folder, receipts)
    except exam_day.ExamChanged as exc:
        return Outcome("refused", f"{exc}未標記。")
    except (OSError, ValueError):
        return Outcome("refused", "無法核對共用紀錄，未標記。")
    if busy:
        return Outcome("refused", "另一次自動暫存可能仍在進行，未標記。請等它的結果；"
                                  f"若滿 {STAGING_LIMIT.seconds // 60} 分鐘仍無結果，回查 RIS 原單後再標記。")
    if not pending and any(r.state == "saved" and r.draft_revision == revision for r in receipts):
        return Outcome("refused", "這一版已記錄 RIS 已暫存。")
    steps = [(r.draft_revision, "unknown", r.op, "NO_RECEIPT") for r in pending if r.state == "staging"]
    steps.append((revision, "saved", store.new_op(), ""))
    try:  # on exactly the records checked above: a write that starts now makes this stop
        for i, (version, state, op, reason) in enumerate(steps):
            receipt = store.add_receipt(folder, case, version, state, op, base=base + i, source="manual",
                                        reason=reason)
    except (sync.Conflict, OSError, ValueError):
        return Outcome("refused", "協作紀錄剛有更新或無法寫入，未標記，請重新核對。")
    return Outcome("saved", "RIS 已暫存。", receipt)


class AgentPort:
    """Read-only view of RisBridgeAgent on this PC. bridge.ris_staging adds the temp-save."""
    can_stage = False
    endpoint: tuple[int, str] | None = None  # None: whichever agent answers now

    def read_row(self) -> dict:
        from . import mammo_ris_inject as ris
        sel = ris.load_selectors()
        return ris._request("read_worklist_row", timeout=3.0, endpoint=self.endpoint,
                            patientPath=sel.get("patientPath"), accessionPath=sel.get("accessionPath"))

    def stage_once(self, order: StageOrder) -> StageAnswer:
        return StageAnswer("not_executed", "NOT_SUPPORTED")
