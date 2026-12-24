"""Read only the published assistant record for this exact examination.

With a published draft (handoff_store) the newest draft revision is read with
the exact prior_sync revision it names; versions are never mixed. A legacy
prior_sync version without a draft is shown as 已有舊片 and never as ready.

The comparison is prefilled as editable rows, newest first: date and its own
grade, blank when there is none. The reference fields (OP site, surgery,
masses, mastectomy, note) are for the screen only and never part of `block`.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace

from . import prior_sync as sync


@dataclass(frozen=True)
class Lookup:
    message: str
    block: str = ""
    reference: str = ""
    imaged_side: str = ""
    mastectomy: tuple[str, ...] = ()
    case_key: str = ""          # the case this reply belongs to (late replies are compared)
    draft_revision: int = 0     # 0: no published draft
    prior_revision: int = 0
    state: str = ""             # sync.STATES key of the prior result
    rows: tuple[tuple[str, str], ...] = ()  # (YYYY/MM/DD, grade label or "")
    ready: bool = False         # a complete published draft
    asked_key: str = ""         # the key looked up, when a link named case_key instead
    unread: bool = False        # the shared folder gave no answer: nothing is known to have changed

    @property
    def token(self) -> tuple[str, int, int]:
        return self.case_key, self.draft_revision, self.prior_revision


NO_PRIOR_REASONS = {"first": "第一次篩檢", "none": "無法取得舊片", "failed": "無法獲知是否有舊片"}
MAX_PRIORS = 3
EXTERNAL_LABEL = "外院片"
GRADE_LABEL = re.compile(r"BI-RADS category (0|1|2|3|4|4A|4B|4C|5|6)")


def prior_label(prior: sync.Prior) -> str:
    if prior.label == sync.EXTERNAL:
        return EXTERNAL_LABEL
    return f"BI-RADS category {prior.grade}" if prior.grade else ""


def comparison_rows(result: sync.Result) -> tuple[tuple[str, str], ...]:
    if result.state != "found":
        return ()
    newest = sorted(result.priors, key=lambda item: item.taken, reverse=True)[:MAX_PRIORS]
    return tuple((p.taken.replace("-", "/"), prior_label(p)) for p in newest)


def block_from_rows(state: str, rows) -> str:
    """The comparison paragraph from (date, grade) rows; without rows, the checked reason."""
    rows = list(rows)
    if rows:
        lines = ["> Comparison with previous study: Yes:"]
        for taken, label in rows:
            lines.append(">    " + taken + (" : " + label if label else ""))
        return "\n".join(lines)
    if state in NO_PRIOR_REASONS:
        return "> Comparison with previous study: No " + NO_PRIOR_REASONS[state]
    return ""


def parse_row(taken: str, label: str) -> tuple[str, str]:
    """Validate one edited row. Dates YYYY/MM/DD (or YYYY-MM-DD, YYYYMMDD)."""
    day = sync.day(taken.strip().replace("/", "-"))
    label = " ".join(label.split())
    if label and label != EXTERNAL_LABEL and not GRADE_LABEL.fullmatch(label):
        raise ValueError("分級請填 BI-RADS category 0–6（含 4A/4B/4C）、外院片或留空。")
    return day.replace("-", "/"), label


def comparison_block(result: sync.Result) -> str:
    return block_from_rows(result.state, comparison_rows(result))


def imaged_side(snapshot: sync.Snapshot) -> str:
    """Derive coverage from the assistant's total mastectomy checkboxes only."""
    result = snapshot.result
    if not result or result.state == "failed":
        return ""
    if result.mastectomy == ("L",):
        return "R"
    if result.mastectomy == ("R",):
        return "L"
    if not result.mastectomy and snapshot.completion:
        return "B"
    return ""


def reference_text(result: sync.Result, notes=()) -> str:
    parts = [
        title + " " + "、".join(labels[v] for v in values)
        for title, values, labels in (
            ("腫塊", result.masses, sync.SITES), ("手術位置", result.sites, sync.SITES),
            ("手術", result.surgery, sync.SIDES), ("全乳切除", result.mastectomy, sync.SIDES),
        ) if values
    ]
    return "　".join([*parts, *notes])


SIDE_UNPROVEN = "攝影側別待確認，請自行選擇"
SIDE_CONFLICT = "本次影像側別與備稿不符，請核對並自行選擇"


def prefill_side(snapshot: sync.Snapshot, imaged: str) -> tuple[str, str]:
    """(side to offer the physician or "", why not).

    `imaged` is what PACS holds for exactly this examination, "" when unknown. "Nobody ticked a
    mastectomy" alone never means both breasts were imaged. One removed breast is a checked fact and
    leaves the other one, unless the images say otherwise.
    """
    side = imaged_side(snapshot)
    if side and imaged and imaged != side:
        return "", SIDE_CONFLICT
    if not side or (side == "B" and not imaged):
        return "", SIDE_UNPROVEN
    return side, ""


SIDE_CLEARED = "原先自動帶入的攝影側別已無法證實，已清空，請自行選擇"
SIDE_CHANGED = "攝影側別已依新資料改為"
SIDE_KEPT = "已保留您選擇的攝影側別，但備稿與影像為"
SIDE_NAMES = {"B": "雙側", "R": "右側", "L": "左側"}


def settle_side(current: str, automatic: bool, found: Lookup, *, declined: bool = False) -> tuple[str, bool, str]:
    """(side to show, whether it is this program's own choice, what to tell the physician).

    For every reply about the open case, also when its text is not applied: a side this program
    filled in lasts only as long as the newest evidence says so. The physician's own choice stays.
    """
    offered = found.imaged_side
    if found.unread:
        return current, automatic, ""
    if current and not automatic:
        return current, False, SIDE_KEPT + SIDE_NAMES[offered] if offered and offered != current else ""
    if declined and offered != current:
        offered = ""  # it belongs to a draft the physician did not take
    if current and not offered:
        return "", False, SIDE_CLEARED
    return offered, bool(offered), SIDE_CHANGED + SIDE_NAMES[offered] if current and offered != current else ""


def lookup(pid, accession, exam, image="", *, screen=False):
    """`accession` is the RIS screen's. `image` is the PACS form the same RIS row gave, if any.
    `screen` says that RIS itself shows `accession` as this order's own.

    Drafts are always kept under the RIS screen's accession. A result without a draft may be older
    or from a batch whose export had the PACS form, so that one is read too, but only for that pair.
    """
    from . import handoff_store as store

    try:
        case = asked = sync.Case.identify(pid, accession, exam)
        alias = sync.Case.identify(pid, image, exam) if image and image != accession else None
    except ValueError:
        return Lookup("檢查資料不完整或 RIS 檢單號不一致，請重新同步 RIS 並人工核對舊片")
    found = _lookup(store, case, alias, screen)
    return found if found.case_key in ("", asked.key) else replace(found, asked_key=asked.key)


def _lookup(store, case, alias, screen):
    try:
        folder = sync.configured_folder()
        if not folder:
            return Lookup("未設定舊片同步資料夾，請人工核對", case_key=case.key)
        known = store.listing(folder)
        if screen and case.key in known.links:
            return Lookup(store.LINK_CLASH, case_key=case.key)
        case = store.resolve(folder, case, known)
        published = store.read_draft(folder, case, known=known)
        # What nobody has taken over from the PACS accession yet, also after the two were linked.
        other = store.waiting(folder, alias, case, known) if alias else None
        apart = other.result if other is not None else None
        others = [store.read_side(folder, alias, other.revision, 0, known)] if other is not None else []
        if published is not None:
            snapshot, notes = published.prior, published.draft.reference.lines()
            proof = store.read_side(folder, case, snapshot.revision, published.draft.revision, known)
            newest = known.priors.get(case.key, 0)
            if newest > snapshot.revision:
                others.append(store.read_side(folder, case, newest, 0, known))
        else:
            snapshot, notes = sync.read(folder, case), ()
            if apart and snapshot.result and snapshot.result != apart:
                return Lookup("RIS 與 PACS 單號各有一份不同的舊片資料，請人工核對舊片", case_key=case.key)
            proof = store.read_side(folder, case, snapshot.revision, 0, known) if snapshot.result else None
            if not snapshot.result and other is not None:
                snapshot = other
            proof = proof or next(filter(None, others), None)
        conflict = proof is not None and any(more and more.side != proof.side for more in others)
        imaged = proof.side if proof is not None else ""
    except OSError:
        return Lookup("無法核對助理資料，請人工核對舊片", case_key=case.key, unread=True)
    except ValueError:
        return Lookup("無法核對助理資料，請人工核對舊片", case_key=case.key)
    result = snapshot.result
    if not result:
        return Lookup("尚無助理備稿，請人工核對舊片", case_key=case.key)
    block = comparison_block(result)
    if published is not None:
        message = f"已帶入助理備稿（第 {published.draft.revision} 版）"
        if result.state == "failed":
            message += "（舊片查詢失敗，請人工核對）"
        if known.priors.get(case.key, 0) > snapshot.revision:
            message += "；舊片資料另有未備稿的新版本，請人工核對"
        if apart and apart != result:  # drafted before RIS showed that the two belong together
            message += "；PACS 單號另有一份不同的舊片資料，請人工核對"
    elif result.state == "failed":
        message = "已有舊片紀錄（舊片查詢失敗，請人工核對，助理尚未完成備稿）"
    else:
        message = "已有舊片（助理尚未完成備稿），已帶入舊片資料，請人工核對"
    side, unclear = ("", SIDE_CONFLICT) if conflict else prefill_side(snapshot, imaged)
    if unclear:
        message += "；" + unclear
    return Lookup(message, block, reference_text(result, notes), side, result.mastectomy,
                  case.key, published.draft.revision if published else 0, snapshot.revision,
                  result.state, comparison_rows(result), published is not None)


def decide(applied, result: Lookup, *, doctor_text: bool = False, server_report: bool = False) -> str:
    """What to do with a lookup for the open case: "apply", "skip" or "ask".

    About the text only; settle_side() looks at the side of every reply. The
    same published version is never applied twice. A newer version, or a
    case where the physician already has text or a server report, is offered
    for the physician to choose.
    """
    if not result.block:
        return "apply" if applied is None else "skip"
    if not result.case_key:
        return "apply"
    if applied == result.token:
        return "skip"
    if applied is not None and applied[0] == result.case_key:
        return "ask"
    if doctor_text or server_report:
        return "ask"
    return "apply"
