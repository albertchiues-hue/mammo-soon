"""Read only the published assistant record for this exact examination."""
from dataclasses import dataclass
from . import exam_day
from . import prior_sync as sync


@dataclass(frozen=True)
class Lookup:
    message: str
    block: str = ""
    reference: str = ""
    imaged_side: str = ""
    mastectomy: tuple[str, ...] = ()
    verified: bool = True  # False: the shared folder gave no usable answer, not even "no draft"
    exam_conflict: bool = False  # the order has two exam days: a data anomaly, not a failed connection


NO_PRIOR_REASONS = {"first": "第一次篩檢", "none": "無法取得舊片", "failed": "無法獲知是否有舊片"}
MAX_PRIORS = 3


def comparison_block(result: sync.Result) -> str:
    if result.state in NO_PRIOR_REASONS:
        return "> Comparison with previous study: No " + NO_PRIOR_REASONS[result.state]
    if result.state != "found":
        return ""
    lines = ["> Comparison with previous study: Yes:"]
    newest = sorted(result.priors, key=lambda item: item.taken, reverse=True)[:MAX_PRIORS]
    for prior in newest:
        label = "外院片" if prior.label == sync.EXTERNAL else (f"BI-RADS category {prior.grade}" if prior.grade else "")
        lines.append(">    " + prior.taken.replace("-", "/") + (" : " + label if label else ""))
    return "\n".join(lines)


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


def lookup(pid, accession, exam):
    try:
        case = sync.Case.identify(pid, accession, exam)
    except ValueError:
        return Lookup("檢查資料不完整，請人工核對舊片", verified=False)
    try:
        folder = sync.configured_folder()
        if not folder:
            return Lookup("未設定舊片同步資料夾，請人工核對", verified=False)
        problem = exam_day.problems(folder, [case]).get(case.key)
        if problem and problem.differs:
            return Lookup(f"資料異常：RIS 檢查日期 {case.exam} 與 NAS 不同：{problem.sources()}。未帶入備稿，請人工檢查 RIS 與匯入名單",
                          verified=False, exam_conflict=True)
        if problem:
            return Lookup("NAS 紀錄損壞，無法核對檢查日期，未帶入備稿，請人工核對舊片", verified=False)
        snapshot = sync.read(folder, case)
    except (ValueError, OSError):
        return Lookup("無法核對助理資料，請人工核對舊片", verified=False)
    result = snapshot.result
    if not result:
        return Lookup("尚無助理備稿，請人工核對舊片")
    reference = "　".join(
        title + " " + "、".join(labels[v] for v in values)
        for title, values, labels in (
            ("腫塊", result.masses, sync.SITES), ("手術位置", result.sites, sync.SITES),
            ("手術", result.surgery, sync.SIDES), ("全乳切除", result.mastectomy, sync.SIDES),
        ) if values
    )
    block = comparison_block(result)
    message = ("已帶入助理備稿（舊片查詢失敗，請人工核對）" if result.state == "failed"
               else "已帶入助理備稿" if block else "舊片查詢失敗，請人工核對")
    return Lookup(message, block, reference, imaged_side(snapshot), result.mastectomy)
