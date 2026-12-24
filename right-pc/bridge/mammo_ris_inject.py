#!/usr/bin/env python3
"""
Inject Mammo Soon structured reports into the Pohai Java 1.4.2 RIS "Exam" box
via RisBridgeAgent (loaded inside the RIS JVM).

Safety & replacement rules:
  * Patient ID (chart number) is strictly required and verified both when reading
    the RIS state and atomically on the Swing EDT inside RisBridgeAgent right before
    writing.
  * When the RIS Exam box contains the default negative mammography boilerplate:
      > No evident mass lesion, suspicious calcification, architectural distortion are identified.
      > Small lymph nodes in the bilateral axilla, benign finding is considered.
    those two lines are replaced by the structured report, keeping any header/clinical lines
    above them intact. Text below them, or an answer above them that the report does not repeat,
    may have been typed by somebody: then the physician is asked first.
  * If the Exam box is empty, it is filled directly.
  * If the Exam box is non-empty and the two-line anchor is missing, nothing is
    written automatically; the caller gets ANCHOR_NOT_FOUND (with hasLine1 and
    existingLen) so the user can choose replace_from_line1 / replace_all / append.
  * The assistant's temp-saved draft (report_generator.staged_report) is replaced as a
    whole while it is exactly what the assistant staged, by the fingerprints kept at the
    temp-save (handoff_store.staged_texts), which the caller passes. Everything else that may
    come from a temp-save gives STAGED_TEXT_EDITED and the physician decides (replace_staged /
    replace_all / append): text that differs from a known fingerprint, text that looks staged
    without one, and, when a fingerprint is missing or unreadable, any text but the complete RIS
    template with nothing filled in.
  * With `verified_order` the write goes to exactly that order or nowhere: patient ID, accession
    and exam day are compared without any tolerance, last on the Swing EDT.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import sys
import tempfile
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

# v6: pinned editor, write-time text/accession compare-and-swap, cancellable EDT timeouts
MIN_AGENT_VERSION = 6
TARGET_CAPTION = "Exam"
STATE_FILE = os.path.join(tempfile.gettempdir(), "infinitt_ris_bridge.json")

# Set by the app in private-JRE mode: (agent port) -> reason the write must stop, or "".
AGENT_PROCESS_GUARD: Optional[Callable[[int], str]] = None

_ANCHOR_LINE_1 = (
    "no evident mass lesion, suspicious calcification, architectural distortion are identified."
)
_ANCHOR_LINE_2 = (
    "small lymph nodes in the bilateral axilla, benign finding is considered."
)

_DEFAULT_SELECTORS: Dict[str, str] = {
    "patientPath": "F0/JRootPane[0]/JLayeredPane[0]/JPanel[0]/JPanel[0]/CloseAndMaxTabbedPane[0]/ReportMainPanel[0]/JSplitPane[0]/ReportMainPanel$PatientBasicPanel[0]/PohaiTextField[2]",
    "accessionPath": "F0/JRootPane[0]/JLayeredPane[0]/JPanel[0]/JPanel[0]/CloseAndMaxTabbedPane[0]/ReportMainPanel[0]/JSplitPane[0]/ReportMainPanel$PatientBasicPanel[0]/PohaiTextField[1]",
    "reportPath": "F0/JRootPane[0]/JLayeredPane[0]/JPanel[0]/JPanel[0]/CloseAndMaxTabbedPane[0]/ReportMainPanel[0]/JSplitPane[0]/JPanel[0]/JPanel[0]/JSplitPane[0]/ReportMainPanel$ReportPanel[0]/JPanel[0]/JSplitPane[0]/JScrollPane[0]/JViewport[0]/PohaiUndoableTextArea[0]",
    "examCaption": TARGET_CAPTION,
}

# Nothing was written and the physician can choose another mode.
CHOICE_ERRORS = ("ANCHOR_NOT_FOUND", "STAGED_TEXT_EDITED")
# The write was sent, but what it did is not known. Never "not written" and never "written".
UNCONFIRMED_ERRORS = ("WRITTEN_UNCONFIRMED", "WRITE_OUTCOME_UNKNOWN", "EDT_OUTCOME_UNKNOWN", "EDT_ERROR")

ERROR_MESSAGES: Dict[str, str] = {
    "BRIDGE_NOT_RUNNING": "找不到 RIS 外掛連線，請確認 Java 報告系統 (RIS) 已開啟並已安裝橋接模組",
    "AGENT_TOO_OLD": "RIS 外掛版本過舊，請重新安裝 Mammo Soon 右側橋接後重開 RIS",
    "PID_REQUIRED": "網頁缺少病歷號，無法確認病人身分，已取消注入 RIS",
    "IDS_REQUIRED": "網頁缺少病歷號，已取消注入 RIS",
    "PATIENT_MISMATCH": "病歷號與 RIS 目前畫面不符，已取消注入",
    "REPORT_EDITOR_NOT_FOUND": "找不到 RIS 的 Exam 輸入欄，請先在 RIS 開啟該筆報告",
    "REPORT_EDITOR_NOT_EDITABLE": "RIS 的 Exam 欄目前無法編輯",
    "ANCHOR_NOT_FOUND": "RIS Exam 欄已有內容，且未偵測到預設兩句陰性範本",
    "STAGED_TEXT_EDITED": "RIS Exam 欄可能有助理暫存或人工輸入的內容，無法確認可以移除，未自動取代",
    "ORDER_CHANGED": "RIS 目前檢單與核對時不同，未寫入，請重新同步",
    "WRITTEN_UNCONFIRMED": "RIS 已寫入，但無法確認寫入的是核對過的檢單：請立即在 RIS 回查 Exam 欄內容，勿直接存檔或重試",
    "WRITE_OUTCOME_UNKNOWN": "寫入指令已送出，但沒有收到可用的回覆，可能已寫入：請立即在 RIS 回查 Exam 欄內容，勿直接重試",
    "EDT_ERROR": "RIS 執行寫入時發生錯誤，可能已部分寫入：請立即在 RIS 回查 Exam 欄內容，勿直接重試",
    "RIS_INSTANCE_CHANGED": "RIS 在核對期間重新啟動或換了視窗程式，已取消注入，請重新操作",
    "READ_ONLY_MODE": "RIS 外掛為唯讀模式",
    "EDT_TIMEOUT": "RIS 忙碌中沒有回應，未寫入，請再試一次",
    "EDT_OUTCOME_UNKNOWN": "RIS 回應逾時，可能已寫入：請先在 RIS 確認 Exam 欄內容，勿直接重試",
    "REPORT_CHANGED": "RIS Exam 欄內容在注入前已變動，已取消注入，請重新操作",
    "REPORT_EDITOR_CHANGED": "RIS 畫面已切換（Exam 欄或報告分頁不同），已取消注入",
    "ACCESSION_MISMATCH": "RIS 目前的檢查單號與核對時不同，已取消注入",
    "MISSING_EXPECTED_TEXT": "RIS 外掛未收到核對內容，已取消注入",
    "UNAUTHORIZED": "RIS 外掛連線驗證失敗，請重開 RIS",
    "EMPTY_TEXT": "沒有可注入的報告內容",
    "RIS_PROCESS_UNCERTAIN": "無法確認 RIS 外掛屬於正確的 RIS，已取消注入",
}


@dataclass
class InjectResult:
    ok: bool
    error: str = ""
    message: str = ""
    raw: Dict[str, Any] = field(default_factory=dict)

    @property
    def unconfirmed(self) -> bool:
        """The text may stand in RIS, perhaps in another order: somebody has to look there first."""
        return not self.ok and self.error.split(":")[0] in UNCONFIRMED_ERRORS

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "error": self.error,
            "message": self.message,
            "risPatientId": self.raw.get("actualPatientId", self.raw.get("patientId", "")),
            "risAccession": self.raw.get("actualAccession", self.raw.get("accessionNo", "")),
            "existingLen": self.raw.get("existingLen", 0),
            "existingHash": self.raw.get("existingHash", ""),
            "hasLine1": bool(self.raw.get("hasLine1", False)),
            "stagedEdited": self.error == "STAGED_TEXT_EDITED",
            "keptLines": list(self.raw.get("keptLines") or []),
            "removedLines": list(self.raw.get("removedLines") or []),
            "hasBoilerplateAnchor": bool(self.raw.get("hasBoilerplateAnchor", False)),
            "action": self.raw.get("action", ""),
            "caption": self.raw.get("caption", ""),
            "mode": self.raw.get("mode", ""),
        }


def normalize_pid(pid: Optional[str]) -> str:
    """Match RisBridgeAgent.normalizePid: strip spaces/'-', uppercase, strip leading zeros on all-digit IDs."""
    if not pid:
        return ""
    cleaned = "".join(ch for ch in str(pid).strip() if not ch.isspace() and ch != "-").upper()
    if not cleaned:
        return ""
    if cleaned.isdigit():
        return cleaned.lstrip("0") or "0"
    return cleaned


# The worklist row reports the PACS image accession, which is the RIS screen's
# accession with this exact suffix appended.
PACS_ACCESSION_SUFFIX = "001"


def same_accession(a: Optional[str], b: Optional[str]) -> bool:
    """True when two accessions name the same order: equal, or one is the other's PACS form."""
    a, b = str(a or "").strip(), str(b or "").strip()
    if not a or not b:
        return False
    return a == b or a == b + PACS_ACCESSION_SUFFIX or b == a + PACS_ACCESSION_SUFFIX


def _norm_boilerplate_line(line: str) -> str:
    s = line.strip()
    if s.startswith(">"):
        s = s[1:].strip()
    return " ".join(s.lower().split())


def find_boilerplate_anchor(existing_text: str) -> Tuple[int, bool]:
    """Locate the two-line mammography boilerplate anchor in existing_text.

    Returns (line_index, matched_both_lines). If only Line 1 is present,
    returns (line1_index, False). If neither is found, returns (-1, False).
    """
    normalized = (existing_text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")

    first_line1_idx = -1
    for i, line in enumerate(lines):
        if _norm_boilerplate_line(line) != _ANCHOR_LINE_1:
            continue
        if first_line1_idx < 0:
            first_line1_idx = i
        # Look for Line 2 as the next non-empty line (allow at most one blank line between)
        limit = min(len(lines) - 1, i + 2)
        for j in range(i + 1, limit + 1):
            if lines[j].strip() == "":
                continue
            if _norm_boilerplate_line(lines[j]) == _ANCHOR_LINE_2:
                return i, True
            break

    return first_line1_idx, False


# The lines report_generator writes, after _norm_boilerplate_line.
_OPENING = (r"(?:screening |diagnostic )?mammography of (?:the )?(?:left breast|right breast|bilateral breasts?)"
            r" on both craniocaudal and mediolateral oblique views was performed smoothly\. it reveals:")
_TECHNIQUE = (r"technique: (?:conventional 2d \+ digital breast tomosynthesis \(3d\) \+ synthesized 2d \(s2d\)"
              r"|full-field digital mammography(?: \+ digital breast tomosynthesis \(3d\))?)")
_COMPARISON = (r"comparison with previous study(?::\s*(?:yes:?|no (?:第一次篩檢|無法取得舊片|無法獲知是否有舊片"
               r"|第一次篩檢/無法取得舊片/無法獲知是否有舊片yes:)))?")
_COMPARISON_ROW = r"20\d{0,2}/\d{0,2}/\d{0,2}\s*:?\s*(?:bi-rads category\s*[0-6]?[abc]?|外院片)?"
# One row of a staged comparison, prior_comparison.block_from_rows.
_STAGED_ROW = r"20\d\d/\d\d/\d\d(?: : (?:bi-rads category (?:[0-6]|4[abc])|外院片))?"
# The RIS template and reports from before the v2025 wording.
_OLD_DENSITY = r"breast composition categories: [a-d] - [^.]+\."
# report_generator.density_line, in the assistant's temp-saved draft or a formal report.
_DENSITY = (r"breast density: [a-d] - (?:there are scattered areas of fibroglandular density"
            r"|the breasts? (?:is|are) (?:almost entirely fatty|heterogeneously dense, which may obscure small masses"
            r"|extremely dense, which lowers the sensitivity of mammography))\.")
# What must not survive above a formal report unless the physician says so.
_REPORT_PART = re.compile(r"(?:breast density|breast composition categories|technique|comparison)\b"
                          r"|\d{2,4}/\d{0,2}/\d{0,2}|.*\bon both craniocaudal and mediolateral oblique views\b")


def _looks_staged(prefix: list[str]) -> bool:
    """Lines above the two benign ones that the RIS template itself does not have.

    The template has the old density label and no technique. A formal report has all of these too,
    but it replaces the two benign lines.
    """
    lines = [_norm_boilerplate_line(line) for line in prefix]
    if any(line.startswith("breast density:") or re.fullmatch(_TECHNIQUE, line) for line in lines):
        return True
    if any(line.startswith("breast composition categories:") for line in lines):
        return False
    return (any(re.fullmatch(_OPENING, line) for line in lines)
            and any(re.fullmatch(_COMPARISON, line) for line in lines))


# The RIS template exactly as RIS fills it in, nothing chosen or typed: the only text besides a known
# fingerprint that is nobody's work. A form such as _OPENING or _OLD_DENSITY only says what kind of
# line it is, never who wrote it. Add a line here only after it was read from an untouched RIS Exam.
_BLANK_ANSWER = re.compile(r"20//\s*:?|comparison with previous study: no 第一次篩檢/無法取得舊片/無法獲知是否有舊片yes:")
_NATIVE = re.compile(
    r"mammography of bilateral breasts on both craniocaudal and mediolateral oblique views was performed smoothly\."
    r" it reveals:|comparison with previous study(?::(?: yes:?)?)?|" + _BLANK_ANSWER.pattern)
# The density sentences this program wrote before the v2025 wording.
_OLD_DENSITY_TEXT = {
    "a": "the breast is almost entirely fatty.",
    "b": "there are scattered areas of fibroglandular density.",
    "c": "the breast is heterogeneously dense, which may obscure small masses.",
    "d": "the breast is extremely dense, which lowers the sensitivity of mammography.",
}


def _said(raw: str) -> str:
    """What a line says, to compare it with the report. A density sentence says its category."""
    line = _norm_boilerplate_line(raw)
    old = re.fullmatch(r"breast composition categories: ([a-d]) - (.*)", line)
    if re.fullmatch(_DENSITY, line) or (old and old[2] == _OLD_DENSITY_TEXT[old[1]]):
        return "density " + line.split(": ", 1)[1][0]
    return re.sub(r"[\s:]", "", line)


def _part(raw: str) -> str:
    """Which part of a report the line is, or "" for any other text."""
    line = _norm_boilerplate_line(raw)
    if line in (_ANCHOR_LINE_1, _ANCHOR_LINE_2):
        return "benign"
    if not _REPORT_PART.match(line):
        return ""
    if line.startswith("breast "):
        return "density"
    if line.startswith("technique"):
        return "technique"
    return "comparison" if line.startswith("comparison") or line[0].isdigit() else "opening"


def _untouched_template(lines: list[str], idx: int) -> bool:
    """The complete RIS template with nothing filled in: the one text that is safe without any records."""
    above = [line for line in map(_norm_boilerplate_line, lines[:idx]) if line]
    return (any(_BLANK_ANSWER.fullmatch(line) for line in above) and not _below_anchor(lines, idx)
            and all(_NATIVE.fullmatch(line) for line in above if _part(line)))


def _keep_above(prefix: list[str], report: str) -> Optional[list[str]]:
    """The lines to keep above the report, or None when that is the physician's decision.

    The one place that lets a line above the benign ones go without a question. It may only go when
    it is the untouched RIS template's or the report says the same, and it may only stay when it
    does not stand next to the report's own version of the same part.
    """
    said, parts = set(), {"benign"}
    for line in report.split("\n"):
        said.add(_said(line))
        parts.add(_part(line))
    kept = []
    for raw, goes in zip(prefix, _replaced_lines(prefix, report)):
        line = _norm_boilerplate_line(raw)
        if goes:
            if not (_NATIVE.fullmatch(line) or _said(raw) in said or (line.startswith("s/p ") and line in report.lower())):
                return None
        else:
            if _part(raw) in parts - {""}:
                return None
            kept.append(raw)
    return _trimmed(kept)


def _above_staged(lines: list[str], marks) -> Optional[list[str]]:
    """The lines above the text the assistant staged, when it still stands there unchanged up to the end."""
    from .handoff_store import UNKNOWN_TEXT, text_mark

    filled = [i for i, line in enumerate(lines) if line.strip()]
    for mark in marks:
        if mark == UNKNOWN_TEXT:
            continue
        count = int(mark.split(":", 1)[0])
        if 0 < count <= len(filled) and text_mark(lines[filled[-count]:]) == mark:
            return lines[:filled[-count]]
    return None


def _below_anchor(lines: list[str], idx: int) -> list[str]:
    """Filled lines after the benign ones."""
    below = [line for line in lines[idx + 1:] if line.strip()]
    return below[1:] if below and _norm_boilerplate_line(below[0]) == _ANCHOR_LINE_2 else below


def _trimmed(lines: list[str], *, top: bool = False) -> list[str]:
    while lines and not lines[-1].strip():
        lines = lines[:-1]
    while top and lines and not lines[0].strip():
        lines = lines[1:]
    return lines


def _replaced_lines(prefix: list[str], report: str) -> list[bool]:
    """For each line above the benign ones whether it is, by its form, a part that the report replaces."""
    # Without a chosen side the report has no opening sentence but still its own density line.
    full = bool(re.match(_OPENING, report, re.I))
    if not full and not re.search(r"^> breast (?:density|composition categories): [a-d] - ", report, re.I | re.M):
        return [False] * len(prefix)
    technique = full or bool(re.search(r"^> technique: ", report, re.I | re.M))
    goes = []
    comparison = False
    for raw in prefix:
        line = _norm_boilerplate_line(raw)
        if comparison and re.fullmatch(_COMPARISON_ROW, line):
            goes.append(True)
            continue
        comparison = "> Comparison with previous study" in report and bool(re.fullmatch(_COMPARISON, line))
        goes.append(bool(comparison or (full and re.fullmatch(_OPENING, line))
                         or (technique and re.fullmatch(_TECHNIQUE, line))
                         or re.fullmatch(_OLD_DENSITY, line)
                         or re.fullmatch(_DENSITY, line)
                         or (line.startswith("s/p ") and line in report.lower())))
    return goes


def _staged_form(raw: str) -> bool:
    line = _norm_boilerplate_line(raw)
    return any(re.fullmatch(form, line) for form in (_OPENING, _TECHNIQUE, _COMPARISON, _OLD_DENSITY, _DENSITY)) or (
        raw.lstrip().startswith(">") and bool(re.fullmatch(_STAGED_ROW, line)))


def _without_staged_lines(prefix: list[str]) -> list[str]:
    """The lines somebody typed into a temp-saved draft: all but those in the form it is written in.

    Unlike _keep_above this does not depend on the formal report. A staged line that
    the report happens to lack, such as a comparison the physician removed, must not stay behind.
    """
    return _trimmed([raw for raw in prefix if not _staged_form(raw)], top=True)


def staged_edit_lines(existing_text: str) -> tuple[list[str], list[str]]:
    """(lines "replace_staged" keeps, lines it removes besides the two benign ones), to show beforehand."""
    lines = (existing_text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    idx, _ = find_boilerplate_anchor("\n".join(lines))
    if idx < 0:
        return [], []
    above = [line for line in lines[:idx] if line.strip()]
    return ([line for line in above if not _staged_form(line)],
            [line for line in above if _staged_form(line)] + _below_anchor(lines, idx))


def replace_mammo_boilerplate(
    existing_text: str, new_report: str, staged=()
) -> Tuple[Optional[str], str, int, bool]:
    """Replace the two boilerplate lines, and the template lines above that new_report has itself.

    Never on its own account text that somebody typed: see STAGED_TEXT_EDITED in the module notes.
    `staged` holds the fingerprints of what the assistant temp-saved for this case (see
    handoff_store.staged_texts): () only when it is certain that nothing was.
    Returns (merged_text_or_None, status_or_action, anchor_idx, has_line1).
    """
    from .handoff_store import UNKNOWN_TEXT

    clean_new = (new_report or "").replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if not clean_new.strip():
        return None, "EMPTY_TEXT", -1, False

    norm_existing = (existing_text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not norm_existing.strip():
        return clean_new, "filled_empty", -1, False

    idx, has_both = find_boilerplate_anchor(norm_existing)
    if idx < 0:
        return None, "ANCHOR_NOT_FOUND", idx, False
    lines = norm_existing.split("\n")
    prefix = _above_staged(lines, staged)
    if prefix is not None:  # exactly as staged; whatever stands above it was typed by somebody
        prefix = _trimmed(prefix)
        if any(_part(line) for line in prefix):
            return None, "STAGED_TEXT_EDITED", idx, True
    else:
        native = has_both and _untouched_template(lines, idx)
        prefix = _keep_above(lines[:idx], clean_new)
        if (not (native and set(staged) <= {UNKNOWN_TEXT}) and (staged or _looks_staged(lines[:idx]))) or (
                prefix is None or (has_both and _below_anchor(lines, idx))):
            # Something was or may have been temp-saved and this is not provably that text, or a line
            # that somebody may have worked on would go. What was changed does not matter: nobody can
            # tell what would be lost, so the physician looks.
            return None, "STAGED_TEXT_EDITED", idx, True
        if not has_both:
            return None, "ANCHOR_NOT_FOUND", idx, True
    merged = ("\n".join(prefix) + "\n" + clean_new) if prefix else clean_new
    return merged, "replaced_boilerplate", idx, True


def replace_from_line1(existing_text: str, new_report: str, *, staged: bool = False) -> Optional[str]:
    """Replace from Line 1 of the boilerplate downward to the end of existing_text.

    Only by the physician's own choice. Above Line 1 the RIS template lines that the report has
    itself go too, and nothing that is not provably one of those. With `staged`, or where the text
    looks like it, every line in the form of the assistant's temp-saved draft goes, whatever the
    report has.
    """
    clean_new = (new_report or "").replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if not clean_new.strip():
        return None
    norm_existing = (existing_text or "").replace("\r\n", "\n").replace("\r", "\n")
    idx, _ = find_boilerplate_anchor(norm_existing)
    if idx < 0:
        return None
    above = norm_existing.split("\n")[:idx]
    if staged or _looks_staged(above):
        prefix = _without_staged_lines(above)
    else:
        prefix = _keep_above(above, clean_new)
        prefix = _trimmed(above) if prefix is None else prefix
    return ("\n".join(prefix) + "\n" + clean_new) if prefix else clean_new


def _selector_file_candidates() -> List[str]:
    here = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
    local_app = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    right_pc_dir = os.path.dirname(here)
    cands = [
        os.path.join(local_app, "MammoSoon", "ris_selectors.json"),
        os.path.join(local_app, "MammoSoon-RisBridge", "ris_selectors.json"),
        os.path.join(here, "ris_selectors.json"),
        os.path.join(right_pc_dir, "ris_bridge", "ris_selectors.json"),
    ]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        cands.insert(2, os.path.join(meipass, "ris_selectors.json"))
    return cands


def load_selectors() -> Dict[str, str]:
    """Return default selectors overridden by the first valid ris_selectors.json found."""
    out = dict(_DEFAULT_SELECTORS)
    for path in _selector_file_candidates():
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        if isinstance(data, dict):
            for k in out:
                v = data.get(k)
                if isinstance(v, str) and v.strip():
                    out[k] = v.strip()
        break
    return out


def read_endpoint() -> Tuple[int, str]:
    """(port, token) of the agent that wrote the state file last. Each RIS start makes new ones."""
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        st = json.load(f)
    return int(st["port"]), str(st["token"])


def _request(cmd: str, timeout: float = 4.0, *, endpoint: Optional[Tuple[int, str]] = None,
             **params: Any) -> Dict[str, Any]:
    """One command. `endpoint` keeps several of them with one and the same agent."""
    port, token = endpoint or read_endpoint()
    payload: Dict[str, Any] = {"cmd": cmd, "token": token}
    payload.update({k: v for k, v in params.items() if v is not None})
    line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
        s.settimeout(timeout)
        s.sendall(line)
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    return json.loads(buf.decode("utf-8"))


def agent_process_problem(port: Optional[int] = None) -> str:
    """Why nothing may be written through the agent on `port` (default: that answers now), or ""."""
    if AGENT_PROCESS_GUARD is None:
        return ""
    try:
        return AGENT_PROCESS_GUARD(read_endpoint()[0] if port is None else port)
    except Exception as exc:
        return type(exc).__name__


def bridge_session() -> str:
    """Identifies the running RIS bridge: a new value after every RIS start, "" when there is none."""
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return str(json.load(f).get("token") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def read_worklist_row() -> Dict[str, Any]:
    """The selected worklist row next to the IDs on the opened report. Raises when RIS is away."""
    sel = load_selectors()
    return _request(
        "read_worklist_row",
        timeout=3.0,
        patientPath=sel.get("patientPath"),
        accessionPath=sel.get("accessionPath"),
    )


def _fail(code: str, raw: Optional[Dict[str, Any]] = None, extra: str = "") -> InjectResult:
    msg = ERROR_MESSAGES.get(code.split(":")[0], code)
    if extra:
        msg = f"{msg}（{extra}）"
    return InjectResult(ok=False, error=code, message=msg, raw=raw or {})


def _find_exam_path_via_inspect(exam_caption: str, endpoint: Optional[Tuple[int, str]] = None) -> Optional[str]:
    """Fallback to inspect(mask=False) to locate an editable multiline component by caption."""
    try:
        insp = _request("inspect", timeout=3.0, endpoint=endpoint, mask=False)
    except Exception:
        return None
    if not insp.get("ok"):
        return None
    comps = insp.get("components") or []
    kw = (exam_caption or TARGET_CAPTION).strip().lower()
    fallback_path: Optional[str] = None
    for c in comps:
        if not isinstance(c, dict):
            continue
        if not c.get("editable") or not c.get("isTextInput"):
            continue
        cls_name = str(c.get("class") or "")
        # Skip single-line text fields
        if "TextField" in cls_name:
            continue
        cap = str(c.get("caption") or "").strip().lower()
        path = str(c.get("path") or "").strip()
        if not path:
            continue
        if cap == kw:
            return path
        if fallback_path is None and kw in cap:
            fallback_path = path
    return fallback_path


def _read_exam_state(sel: Dict[str, str], endpoint: Optional[Tuple[int, str]] = None) -> Tuple[Dict[str, Any], str]:
    """Read current RIS patient ID, accession, and Exam editor text."""
    report_path = sel.get("reportPath") or ""
    resp = _request(
        "read_report",
        timeout=3.0,
        endpoint=endpoint,
        patientPath=sel.get("patientPath"),
        accessionPath=sel.get("accessionPath"),
        reportPath=report_path,
    )
    if resp.get("ok") and not resp.get("reportFound"):
        discovered = _find_exam_path_via_inspect(sel.get("examCaption") or TARGET_CAPTION, endpoint)
        if discovered:
            report_path = discovered
            resp = _request(
                "read_report",
                timeout=3.0,
                endpoint=endpoint,
                patientPath=sel.get("patientPath"),
                accessionPath=sel.get("accessionPath"),
                reportPath=report_path,
            )
    resolved_path = str(resp.get("reportPath") or report_path or "")
    return resp, resolved_path


def read_ris_state(*, include_hash: bool = False) -> Dict[str, Any]:
    """Query current RIS connection status, Patient ID, and boilerplate status."""
    try:
        ping = _request("ping", timeout=1.5)
    except Exception:
        return {
            "ok": False,
            "bridgeRunning": False,
            "agentVersion": 0,
            "patientId": "",
            "accessionNo": "",
            "reportFound": False,
            "reportLen": 0,
            "hasBoilerplateAnchor": False,
            "hasLine1": False,
            "error": "BRIDGE_NOT_RUNNING",
            "message": ERROR_MESSAGES["BRIDGE_NOT_RUNNING"],
        }
    if not ping.get("ok"):
        code = str(ping.get("error") or "BRIDGE_NOT_RUNNING")
        return {
            "ok": False,
            "bridgeRunning": False,
            "agentVersion": int(ping.get("agentVersion") or 0),
            "patientId": "",
            "accessionNo": "",
            "reportFound": False,
            "reportLen": 0,
            "hasBoilerplateAnchor": False,
            "hasLine1": False,
            "error": code,
            "message": ERROR_MESSAGES.get(code, code),
        }
    agent_ver = int(ping.get("agentVersion") or 0)
    if agent_ver < MIN_AGENT_VERSION:
        return {
            "ok": False,
            "bridgeRunning": True,
            "agentVersion": agent_ver,
            "patientId": "",
            "accessionNo": "",
            "reportFound": False,
            "reportLen": 0,
            "hasBoilerplateAnchor": False,
            "hasLine1": False,
            "error": "AGENT_TOO_OLD",
            "message": ERROR_MESSAGES["AGENT_TOO_OLD"],
        }

    sel = load_selectors()
    try:
        state, _ = _read_exam_state(sel)
    except Exception as exc:
        return {
            "ok": False,
            "bridgeRunning": False,
            "agentVersion": agent_ver,
            "patientId": "",
            "accessionNo": "",
            "reportFound": False,
            "reportLen": 0,
            "hasBoilerplateAnchor": False,
            "hasLine1": False,
            "error": "BRIDGE_NOT_RUNNING",
            "message": f"{ERROR_MESSAGES['BRIDGE_NOT_RUNNING']}（{exc}）",
        }

    if not state.get("ok"):
        code = str(state.get("error") or "UNKNOWN")
        return {
            "ok": False,
            "bridgeRunning": True,
            "agentVersion": agent_ver,
            "patientId": "",
            "accessionNo": "",
            "reportFound": False,
            "reportLen": 0,
            "hasBoilerplateAnchor": False,
            "hasLine1": False,
            "error": code,
            "message": ERROR_MESSAGES.get(code, code),
        }

    rep_text = str(state.get("reportText") or state.get("text") or "")
    idx, has_both = find_boilerplate_anchor(rep_text)
    return {
        "ok": True,
        "bridgeRunning": True,
        "agentVersion": agent_ver,
        "patientId": str(state.get("patientId") or "").strip(),
        "accessionNo": str(state.get("accessionNo") or "").strip(),
        "reportFound": bool(state.get("reportFound")),
        "reportLen": len(rep_text),
        **({"existingHash": report_text_hash(rep_text)} if include_hash else {}),
        "hasBoilerplateAnchor": has_both,
        "hasLine1": idx >= 0,
        "error": "",
        "message": "RIS 連線正常",
    }


_RE_RIS_DATE_YMD = re.compile(r"^(\d{4})[-./](\d{1,2})[-./](\d{1,2})(?:[T\s].*)?$")
_RE_RIS_DATE_COMPACT = re.compile(r"^(\d{4})(\d{2})(\d{2})$")


def normalize_ris_date(raw: Optional[str]) -> str:
    """Normalize RIS date strings ('YYYY.MM.DD', 'YYYY/MM/DD', 'YYYYMMDD', timestamps) to 'YYYY-MM-DD'."""
    s = str(raw or "").strip()
    if not s:
        return ""
    m = _RE_RIS_DATE_YMD.match(s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    else:
        m2 = _RE_RIS_DATE_COMPACT.match(s)
        if not m2:
            return ""
        y, mo, d = int(m2.group(1)), int(m2.group(2)), int(m2.group(3))
    if not (1900 <= y <= 2100 and 1 <= mo <= 12 and 1 <= d <= 31):
        return ""
    return f"{y:04d}-{mo:02d}-{d:02d}"


def _extract_patient_panel_name(comps: List[Dict[str, Any]]) -> str:
    """Best-effort extraction of patient name from PatientBasicPanel components (v6 fallback)."""
    panel_comps = [c for c in comps if isinstance(c, dict) and "PatientBasicPanel" in str(c.get("path") or "")]
    for lbl in panel_comps:
        cls = str(lbl.get("class") or "")
        if "Label" not in cls:
            continue
        txt = str(lbl.get("text") or "").strip()
        if "姓名" not in txt:
            continue
        for sep in (":", "："):
            if sep in txt:
                after = txt.split(sep, 1)[1].strip()
                if after:
                    return after
        lx, ly, lw, lh = int(lbl.get("x") or 0), int(lbl.get("y") or 0), int(lbl.get("w") or 0), int(lbl.get("h") or 0)
        lcx = lx + lw // 2
        best_val = ""
        best_score = 10**9
        for cand in panel_comps:
            if cand is lbl or not cand.get("isTextInput"):
                continue
            val = str(cand.get("text") or "").strip()
            if not val:
                continue
            cx = int(cand.get("x") or 0) + int(cand.get("w") or 0) // 2
            cy = int(cand.get("y") or 0)
            dy_below = cy - (ly + lh)
            if -6 <= dy_below <= 55 and abs(cx - lcx) <= max(lw, int(cand.get("w") or 0)) // 2 + 16:
                score = abs(dy_below) * 2 + abs(cx - lcx)
                if score < best_score:
                    best_score = score
                    best_val = val
            elif abs((cy + int(cand.get("h") or 0) // 2) - (ly + lh // 2)) <= 14:
                dx = int(cand.get("x") or 0) - (lx + lw)
                if -8 <= dx <= 240 and abs(dx) < best_score:
                    best_score = abs(dx)
                    best_val = val
        if best_val:
            return best_val
    return ""


def _empty_demographics(
    *,
    ok: bool = False,
    bridge_running: bool = False,
    agent_version: int = 0,
    error: str = "",
    message: str = "",
) -> Dict[str, Any]:
    return {
        "ok": ok,
        "bridgeRunning": bridge_running,
        "agentVersion": agent_version,
        "patientId": "",
        "accessionNo": "",
        "orderAccession": "",
        "screenAccession": "",
        "imageAccession": "",
        "verifiedOrder": None,
        "patientName": "",
        "nationalId": "",
        "birthDate": "",
        "examDate": "",
        "examCode": "",
        "orderName": "",
        "doctorName": "",
        "techName": "",
        "remark": "",
        "demographicsComplete": False,
        "needsRisRestartForIdDob": False,
        "error": error,
        "message": message,
    }


def order_accession(demo: Dict[str, Any]) -> str:
    """The accession this order's shared records are under, "" when screen and row disagree about it."""
    return str((demo.get("orderAccession") if "orderAccession" in demo else demo.get("accessionNo")) or "")


def read_ris_patient_demographics() -> Dict[str, Any]:
    """Read patient demographics (including nationalId & birthDate on Agent v7+) from RIS."""
    from .ris_follow import verify

    try:
        ping = _request("ping", timeout=1.5)
    except Exception:
        return _empty_demographics(error="BRIDGE_NOT_RUNNING", message=ERROR_MESSAGES["BRIDGE_NOT_RUNNING"])

    if not ping.get("ok"):
        code = str(ping.get("error") or "BRIDGE_NOT_RUNNING")
        return _empty_demographics(error=code, message=ERROR_MESSAGES.get(code, code))

    agent_ver = int(ping.get("agentVersion") or 0)
    if agent_ver < MIN_AGENT_VERSION:
        return _empty_demographics(
            bridge_running=True,
            agent_version=agent_ver,
            error="AGENT_TOO_OLD",
            message=ERROR_MESSAGES["AGENT_TOO_OLD"],
        )

    sel = load_selectors()
    if agent_ver >= 7:
        try:
            row_resp = _request(
                "read_worklist_row",
                timeout=3.0,
                patientPath=sel.get("patientPath"),
                accessionPath=sel.get("accessionPath"),
            )
        except Exception as exc:
            return _empty_demographics(
                agent_version=agent_ver,
                error="BRIDGE_NOT_RUNNING",
                message=f"{ERROR_MESSAGES['BRIDGE_NOT_RUNNING']}（{exc}）",
            )
        if not row_resp.get("ok"):
            code = str(row_resp.get("error") or "UNKNOWN")
            return _empty_demographics(
                bridge_running=True,
                agent_version=agent_ver,
                error=code,
                message=ERROR_MESSAGES.get(code, code),
            )

        vis_pid = str(row_resp.get("visiblePatientId") or "").strip()
        vis_acc = str(row_resp.get("visibleAccessionNo") or "").strip()
        row_found = bool(row_resp.get("rowFound"))
        row_matches = bool(row_resp.get("rowMatchesVisible"))
        row_pid = str(row_resp.get("patientId") or "").strip()
        effective_pid = row_pid or vis_pid

        if row_found and row_matches and effective_pid:
            row_acc = str(row_resp.get("accessionNo") or "").strip()
            # A single patient can have several orders. Never borrow another row's name.
            same_order = bool(row_pid and row_acc and (not vis_acc or same_accession(row_acc, vis_acc)))
            reading = verify(row_resp)
            return {
                "ok": True,
                "bridgeRunning": True,
                "agentVersion": agent_ver,
                "patientId": effective_pid,
                "accessionNo": row_acc or vis_acc,
                # Shared drafts are kept under the RIS screen's accession; PACS uploads use the above.
                # "" when the row names another order than the screen: neither may be looked up then.
                "orderAccession": vis_acc if row_acc in (vis_acc, vis_acc + PACS_ACCESSION_SUFFIX) else (
                    "" if row_acc and vis_acc else row_acc or vis_acc),
                # The one order that screen and row both name, checked as strictly as on the
                # assistant's side. The only thing a claim may be recorded for. None without proof.
                "verifiedOrder": {"pid": reading.target.pid, "acc": reading.target.acc, "exam": reading.target.exam,
                                  "image": reading.target.image} if reading.ok else None,
                # Only when the row agrees that the screen shows the order's own accession.
                "screenAccession": vis_acc if row_acc in (vis_acc, vis_acc + PACS_ACCESSION_SUFFIX) else "",
                "imageAccession": row_acc if vis_acc and row_acc == vis_acc + PACS_ACCESSION_SUFFIX else "",
                "orderName": str(row_resp.get("orderName") or "").strip() if same_order else "",
                "patientName": str(row_resp.get("patientName") or "").strip(),
                "nationalId": str(row_resp.get("nationalId") or "").strip().upper(),
                "birthDate": normalize_ris_date(row_resp.get("birthDate")),
                "examDate": normalize_ris_date(row_resp.get("examDate")),
                "examCode": str(row_resp.get("examCode") or "").strip(),
                "doctorName": str(row_resp.get("doctorName") or "").strip(),
                "techName": str(row_resp.get("techName") or "").strip(),
                "remark": str(row_resp.get("remark") or "").strip(),
                "demographicsComplete": True,
                "needsRisRestartForIdDob": False,
                "error": "",
                "message": "已讀取 RIS 完整病人資料",
            }

        # Stale or missing worklist row: never mix another patient's ID/DOB
        out = _empty_demographics(
            ok=True,
            bridge_running=True,
            agent_version=agent_ver,
            message="僅讀取到 RIS 畫面病歷號（未開啟或清單未對齊該筆病人）",
        )
        out["patientId"] = vis_pid
        out["accessionNo"] = out["orderAccession"] = vis_acc
        return out

    # Agent v6 fallback: visible Patient ID, Accession, and optional PatientBasicPanel name
    try:
        state, _ = _read_exam_state(sel)
    except Exception as exc:
        return _empty_demographics(
            agent_version=agent_ver,
            error="BRIDGE_NOT_RUNNING",
            message=f"{ERROR_MESSAGES['BRIDGE_NOT_RUNNING']}（{exc}）",
        )
    if not state.get("ok"):
        code = str(state.get("error") or "UNKNOWN")
        return _empty_demographics(
            bridge_running=True,
            agent_version=agent_ver,
            error=code,
            message=ERROR_MESSAGES.get(code, code),
        )

    pat_name = ""
    try:
        insp = _request("inspect", timeout=3.0, mask=False)
        if insp.get("ok"):
            pat_name = _extract_patient_panel_name(insp.get("components") or [])
    except Exception:
        pat_name = ""

    out = _empty_demographics(
        ok=True,
        bridge_running=True,
        agent_version=agent_ver,
        message="RIS 外掛尚未重開升級（v6）：已讀取病歷號／單號，請重開 RIS 以取得身分證與生日",
    )
    out["patientId"] = str(state.get("patientId") or "").strip()
    out["accessionNo"] = out["orderAccession"] = str(state.get("accessionNo") or "").strip()
    out["patientName"] = pat_name
    out["needsRisRestartForIdDob"] = True
    return out


def report_text_hash(text: str) -> str:
    """Stable fingerprint of Exam text, used to bind a user's overwrite approval to it."""
    norm = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def _read_order(sel: Dict[str, str], endpoint: Tuple[int, str]) -> Tuple[Dict[str, Any], Any]:
    """(raw worklist row reply, the one order that screen and row prove or None)."""
    from .ris_follow import verify

    row = _request("read_worklist_row", timeout=3.0, endpoint=endpoint,
                   patientPath=sel.get("patientPath"), accessionPath=sel.get("accessionPath"))
    reading = verify(row)
    return row, reading.target if reading.ok else None


def inject_mammo_report(
    text: str,
    expected_patient_id: str,
    mode: str = "mammo_replace",
    expected_accession: Optional[str] = None,
    expected_existing_hash: Optional[str] = None,
    staged=(),
    verified_order: Optional[Dict[str, str]] = None,
) -> InjectResult:
    """Inject structured mammo report into RIS Exam box after verifying Patient ID.

    The write is pinned to what was verified: the agent re-checks, on the Swing thread
    immediately before mutating, that the same editor still holds exactly the text read
    here and that the accession is unchanged. ``expected_accession`` and
    ``expected_existing_hash`` (from an earlier ``ANCHOR_NOT_FOUND`` reply) bind a user's
    overwrite/append approval to the exam and contents they were shown. ``staged`` holds the
    fingerprints of what the assistant temp-saved for this case, see replace_mammo_boilerplate.
    Every command goes to one and the same agent; a RIS that restarted meanwhile stops the write.

    ``verified_order`` is the ``verifiedOrder`` of read_ris_patient_demographics that the caller
    claimed. With it nothing is taken as equal that is not the same text: the screen has to show
    exactly that patient ID and accession, the worklist row has to prove the same examination right
    before the write, and the agent (from v17) proves it once more in the same Swing event. Older
    agents compare more loosely there, so their answer is compared afterwards; when it names another
    order the result is WRITTEN_UNCONFIRMED, never a success. Without it a PACS form of the
    accession is only accepted when the worklist row shows that pair.

    Modes:
      - ``mammo_replace`` (default): replace the 2 boilerplate lines and all text below them,
        or fill directly if Exam box is empty; fails with one of ``CHOICE_ERRORS`` otherwise.
      - ``replace_from_line1``: replace from Line 1 downward.
      - ``replace_staged``: the same, and every line in the form of the assistant's temp-saved
        draft goes as well. staged_edit_lines tells beforehand what stays.
      - ``replace_all``: overwrite entire Exam box.
      - ``append``: append to end of Exam box.
    """
    clean_new = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if not clean_new.strip():
        return _fail("EMPTY_TEXT")

    pid = (expected_patient_id or "").strip()
    if not pid:
        return _fail("PID_REQUIRED")

    if mode not in ("mammo_replace", "replace_from_line1", "replace_staged", "replace_all", "append"):
        mode = "mammo_replace"

    try:
        endpoint = read_endpoint()
        ping = _request("ping", timeout=2.0, endpoint=endpoint)
    except Exception:
        return _fail("BRIDGE_NOT_RUNNING")
    if not ping.get("ok"):
        return _fail(str(ping.get("error") or "BRIDGE_NOT_RUNNING"), ping)
    if int(ping.get("agentVersion") or 0) < MIN_AGENT_VERSION:
        return _fail("AGENT_TOO_OLD", ping)
    problem = agent_process_problem(endpoint[0])
    if problem:
        return _fail("RIS_PROCESS_UNCERTAIN", extra=problem)

    sel = load_selectors()
    try:
        state, resolved_report_path = _read_exam_state(sel, endpoint)
    except Exception as exc:
        return _fail("BRIDGE_NOT_RUNNING", extra=str(exc))

    if not state.get("ok"):
        code = str(state.get("error") or "BRIDGE_NOT_RUNNING")
        return _fail(code, state)

    actual_pid = str(state.get("patientId") or "").strip()
    shown = {"actualPatientId": actual_pid, "actualAccession": str(state.get("accessionNo") or "").strip()}
    if verified_order and (actual_pid, shown["actualAccession"]) != (verified_order["pid"], verified_order["acc"]):
        return _fail("ORDER_CHANGED", shown, extra=f"核對時 {verified_order['acc']} / RIS {shown['actualAccession'] or '空白'}")
    if not normalize_pid(actual_pid) or normalize_pid(pid) != normalize_pid(actual_pid):
        return _fail(
            "PATIENT_MISMATCH",
            {"actualPatientId": actual_pid, "actualAccession": state.get("accessionNo", "")},
            extra=f"網頁 {pid} / RIS {actual_pid or '空白'}",
        )

    if not state.get("reportFound") or not resolved_report_path:
        return _fail("REPORT_EDITOR_NOT_FOUND", state)

    existing_text = str(state.get("reportText") or state.get("text") or "")
    existing_hash = report_text_hash(existing_text)
    actual_acc = str(state.get("accessionNo") or "").strip()
    # Only the initial check may use a PACS accession. Pin writes and retries to RIS.
    write_acc = actual_acc or (expected_accession or "").strip()
    wanted = (expected_accession or "").strip().upper()
    if wanted and actual_acc and wanted != actual_acc.upper():
        paired = False
        if not verified_order and expected_existing_hash is None and same_accession(wanted, actual_acc.upper()):
            try:  # the suffix alone proves nothing, the pair has to stand in the worklist row
                _row, target = _read_order(sel, endpoint)
            except Exception:
                target = None
            paired = target is not None and target.acc == actual_acc and wanted == target.image.upper()
        if not paired:
            return _fail(
                "ACCESSION_MISMATCH",
                shown,
                extra=f"核對時 {expected_accession.strip()} / RIS {actual_acc}",
            )
    if expected_existing_hash and expected_existing_hash != existing_hash:
        return _fail(
            "REPORT_CHANGED",
            {"actualPatientId": actual_pid, "actualAccession": actual_acc, "existingLen": len(existing_text)},
        )
    action = ""
    ris_mode = "replace_all"
    final_text = clean_new

    if mode == "mammo_replace":
        merged, status, _idx, has_line1 = replace_mammo_boilerplate(existing_text, clean_new, staged)
        if merged is None:
            kept, removed = staged_edit_lines(existing_text) if status == "STAGED_TEXT_EDITED" else ([], [])
            return _fail(
                status,
                {
                    "keptLines": kept,
                    "removedLines": removed,
                    "actualPatientId": actual_pid,
                    "actualAccession": actual_acc,
                    "existingLen": len(existing_text),
                    "existingHash": existing_hash,
                    "hasLine1": has_line1,
                    "hasBoilerplateAnchor": False,
                },
                extra=f"{len(existing_text)} 字",
            )
        final_text = merged
        action = status
        ris_mode = "replace_all"
    elif mode in ("replace_from_line1", "replace_staged"):
        merged = replace_from_line1(existing_text, clean_new, staged=mode == "replace_staged")
        if merged is None:
            return _fail(
                "ANCHOR_NOT_FOUND",
                {
                    "actualPatientId": actual_pid,
                    "actualAccession": actual_acc,
                    "existingLen": len(existing_text),
                    "existingHash": existing_hash,
                    "hasLine1": False,
                    "hasBoilerplateAnchor": False,
                },
                extra=f"{len(existing_text)} 字",
            )
        final_text = merged
        action = "replaced_from_line1"
        ris_mode = "replace_all"
    elif mode == "replace_all":
        final_text = clean_new
        action = "replaced_all"
        ris_mode = "replace_all"
    else:  # append
        final_text = clean_new
        action = "appended"
        ris_mode = "append"

    exact: Dict[str, Any] = {}
    try:
        if verified_order:
            row, target = _read_order(sel, endpoint)
            if target is None or (target.pid, target.acc, target.exam) != tuple(
                    verified_order[k] for k in ("pid", "acc", "exam")):
                return _fail("ORDER_CHANGED", shown)
            raw, image = str(row.get("rawAccessNo") or ""), str(row.get("imageAccessNo") or "")
            if "insert_exact_order" in (ping.get("capabilities") or []) and (raw or image):
                exact = {"order": {"patientId": target.pid, "accessionNo": target.acc, "examDate": target.exam,
                                   "rawAccessNo": raw, "imageAccessNo": image}}
        if read_endpoint() != endpoint:
            return _fail("RIS_INSTANCE_CHANGED")
    except Exception as exc:
        return _fail("BRIDGE_NOT_RUNNING", extra=str(exc))
    try:
        resp = _request(
            "insert_text",
            endpoint=endpoint,
            text=final_text,
            mode=ris_mode,
            confirmReplaceAll=(ris_mode == "replace_all"),
            patientPath=sel.get("patientPath"),
            accessionPath=sel.get("accessionPath"),
            reportPath=resolved_report_path,
            targetCaption=sel.get("examCaption") or TARGET_CAPTION,
            expectedPatientId=pid,
            expectedAccession=write_acc or None,
            # Agent compares this with the editor on the Swing thread right before writing
            expectedText=existing_text,
            requireExpectedText=True,
            requireIds=False,
            **exact,
        )
    except (ConnectionRefusedError, FileNotFoundError) as exc:  # nobody took the command
        return _fail("BRIDGE_NOT_RUNNING", extra=str(exc))
    except Exception as exc:  # no answer is not "nothing happened"
        return _fail("WRITE_OUTCOME_UNKNOWN", shown, extra=type(exc).__name__)
    if not isinstance(resp, dict) or not (resp.get("ok") is True or resp.get("error")):
        return _fail("WRITE_OUTCOME_UNKNOWN", shown)

    if resp.get("ok") is True:
        resp_copy = dict(resp)
        resp_copy["action"] = action
        resp_copy["existingLen"] = len(existing_text)
        if verified_order and (resp.get("orderVerified") is not True if exact else (
                (str(resp.get("actualPatientId") or ""), str(resp.get("actualAccession") or ""))
                != (verified_order["pid"], verified_order["acc"]))):
            return _fail("WRITTEN_UNCONFIRMED", resp_copy)
        return InjectResult(
            ok=True,
            message="已注入 RIS Exam 欄，請在 RIS 確認後自行存檔／送出",
            raw=resp_copy,
        )

    code = str(resp.get("error") or "UNKNOWN")
    extra = ""
    if code == "PATIENT_MISMATCH":
        extra = f"網頁 {pid} / RIS {resp.get('actualPatientId') or '空白'}"
    elif code == "REPORT_NOT_EMPTY":
        extra = f"{resp.get('existingLen', 0)} 字"
    elif code == "ACCESSION_MISMATCH":
        extra = f"核對時 {write_acc} / RIS {resp.get('actualAccession') or '空白'}"
    return _fail(code, resp, extra)


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="測試或注入 Mammo 報告到 RIS Exam 欄（需核對病歷號）")
    ap.add_argument("--state", action="store_true", help="讀取 RIS 連線與病歷號狀態")
    ap.add_argument("--pid", default="", help="預期病歷號")
    ap.add_argument(
        "--mode",
        default="mammo_replace",
        choices=("mammo_replace", "replace_from_line1", "replace_staged", "replace_all", "append"),
    )
    ap.add_argument("text", nargs="?", default="")
    args = ap.parse_args()
    if args.state:
        print(json.dumps(read_ris_state(), ensure_ascii=False, indent=2))
    else:
        print(json.dumps(inject_mammo_report(args.text, args.pid, args.mode).to_dict(), ensure_ascii=False, indent=2))


def read_row_attribute_names() -> Dict[str, Any]:
    """List the current RIS worklist row's attribute names (never their values) for diagnosis."""
    empty: Dict[str, Any] = {"ok": False, "names": [], "orderNameAttr": "", "candidates": [], "error": ""}
    try:
        ping = _request("ping", timeout=1.5)
    except Exception:
        return dict(empty, error="BRIDGE_NOT_RUNNING")
    if not ping.get("ok"):
        return dict(empty, error=str(ping.get("error") or "BRIDGE_NOT_RUNNING"))
    if int(ping.get("agentVersion") or 0) < 10:
        return dict(empty, error="AGENT_TOO_OLD")
    try:
        resp = _request("row_attributes", timeout=3.0)
    except Exception:
        return dict(empty, error="BRIDGE_NOT_RUNNING")
    if not resp.get("ok") or not resp.get("rowFound"):
        return dict(empty, error=str(resp.get("error") or "ROW_NOT_FOUND"))
    names = [str(n) for n in resp.get("names") or [] if str(n).strip()]
    candidates = [str(n) for n in resp.get("orderNameCandidates") or [] if str(n).strip()]
    tables = [{"caption": str(t.get("caption") or "").strip(),
               "columns": [str(c).strip() for c in t.get("columns") or []],
               "rows": int(t.get("rows") or 0)}
              for t in resp.get("tables") or [] if isinstance(t, dict)]
    return {"ok": True, "names": names, "orderNameAttr": str(resp.get("orderNameAttr") or ""),
            "candidates": candidates, "tables": tables, "error": ""}
