"""Read only the published assistant record for this exact examination.

With a published draft (handoff_store) the newest draft revision is read with
the exact prior_sync revision it names; versions are never mixed. A legacy
prior_sync version without a draft is shown as 已有舊片 and never as ready.

The comparison is prefilled as editable rows, newest first: date and its own
grade, blank when there is none. The reference fields (OP site, surgery,
masses, mastectomy, note) are for the screen only and never part of `block`.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, replace

from . import exam_day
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
    source_key: str = ""        # whose prior result `prior_revision` counts, e.g. the PACS accession's
    verified: bool = True       # False: no usable answer, not even "no draft". Always so when unread
    exam_conflict: bool = False  # the order has two exam days: a data anomaly, nothing of it may be used

    @property
    def token(self) -> tuple[str, int, str, int, str]:
        """What was applied: (case, draft revision, then the prior result by name, number and content).

        Revisions count per accession, so the same numbers may stand for different content.
        """
        content = json.dumps([self.block, self.reference, self.state, self.rows, self.mastectomy], ensure_ascii=False)
        return (self.case_key, self.draft_revision, self.source_key or self.case_key, self.prior_revision,
                hashlib.sha256(content.encode("utf-8")).hexdigest())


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


def prefill_side(snapshot: sync.Snapshot, images) -> tuple[str, str]:
    """(side to offer the physician or "", why not).

    `images` is the store.Evidence of exactly this examination. "Nobody ticked a mastectomy" alone
    never means both breasts were imaged. One removed breast is a checked fact and leaves the other
    one, but only while nobody has seen any images: images that are unclear or contradict each
    other are not "no images".
    """
    side = imaged_side(snapshot)
    if images.state == "contradicted" or (side and images.side and images.side != side):
        return "", SIDE_CONFLICT
    if side and (images.side or (images.state == "none" and side != "B")):
        return side, ""
    return "", SIDE_UNPROVEN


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
        return Lookup("檢查資料不完整或 RIS 檢單號不一致，請重新同步 RIS 並人工核對舊片", verified=False)
    found = _lookup(store, case, alias, screen)
    return found if found.case_key in ("", asked.key) else replace(found, asked_key=asked.key)


def _lookup(store, case, alias, screen):
    try:
        folder = sync.configured_folder()
        if not folder:
            return Lookup("未設定舊片同步資料夾，請人工核對", case_key=case.key, verified=False)
        known = store.listing(folder)
        exam_day.require(folder, case, alias, known=known)
        if screen and case.key in known.links:
            return Lookup(store.LINK_CLASH, case_key=case.key, verified=False)
        case = store.resolve(folder, case, known)
        published = store.read_draft(folder, case, known=known)
        # What nobody has taken over from the PACS accession yet, also after the two were linked.
        other = store.waiting(folder, alias, case, known) if alias else None
        apart = other.result if other is not None else None
        if published is not None:
            snapshot, notes = published.prior, published.draft.reference.lines()
        else:
            snapshot, notes = sync.read(folder, case), ()
            if apart and snapshot.result and snapshot.result != apart:
                return Lookup("RIS 與 PACS 單號各有一份不同的舊片資料，請人工核對舊片", case_key=case.key,
                              verified=False)
            if not snapshot.result and other is not None:
                snapshot = other
        images = store.side_evidence(folder, case, snapshot.revision, published.draft.revision if published else 0,
                                     known, alias)
        if snapshot is other:  # bound to the version that is shown, under the name it has
            images = replace(images, bound=store.side_evidence(folder, alias, other.revision, 0, known).bound)
    except OSError:
        return Lookup("無法核對助理資料，請人工核對舊片", case_key=case.key, unread=True, verified=False)
    except exam_day.ExamChanged as exc:
        return Lookup(str(exc), case_key=case.key, verified=False, exam_conflict=True)
    except exam_day.Damaged:
        return Lookup("NAS 紀錄損壞，無法核對檢查日期，未帶入備稿，請人工核對舊片", case_key=case.key, verified=False)
    except ValueError:
        return Lookup("無法核對助理資料，請人工核對舊片", case_key=case.key, verified=False)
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
    side, unclear = prefill_side(snapshot, images)
    if unclear:
        message += "；" + unclear
    return Lookup(message, block, reference_text(result, notes), side, result.mastectomy,
                  case.key, published.draft.revision if published else 0, snapshot.revision,
                  result.state, comparison_rows(result), published is not None, source_key=snapshot.case.key)


UNSUPPORTED = "先前帶入的舊片資料目前已無法由共用資料證實，請人工核對比較段"


def unsupported(applied, result: Lookup) -> str:
    """What to tell the physician when the comparison on screen is no longer what the folder shows.

    Its text stays, removing it is the physician's decision. No answer from the folder is no news.
    """
    return UNSUPPORTED if applied is not None and not result.block and not result.unread else ""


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
    if applied is not None and applied[0] in (result.case_key, result.asked_key):
        return "ask"  # the same order: another version, or the same number for other content
    if doctor_text or server_report:
        return "ask"
    return "apply"
