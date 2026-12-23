"""RIS 暫存結構：唯讀探測、前後比較、摘要與暫存設定檔草稿。

    snapshot  讀取目前 RIS 畫面結構，存成新檔（不覆寫）
    diff      比較人工暫存前後兩份結構
    summary   以文字顯示一份檔案，或目前畫面
    skeleton  由前後兩份結構產生暫存設定檔草稿（一律為未驗證）

The agent's probe_staging uses getters only and already redacts. This side keeps a fixed list
of structural fields and checks every value again, both when reading live and from a file, so
nothing else can reach a file or the screen. Nothing here clicks, writes to RIS or stages.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "right-pc"))

from bridge import mammo_ris_inject as ris

SCHEMA = 1
FILE_LIMIT = 4 * 1024 * 1024
REDACTED = re.compile(r"<(?:len:[0-9]{1,6}|excluded)>")
PATH = re.compile(r"F[0-9]+(?:/[A-Za-z_][A-Za-z0-9_$]*(?:\[(?:[0-9]+|hidden)\])?)*")
CLASS = re.compile(r"[A-Za-z_][A-Za-z0-9_.$]{0,200}")
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.$-]{0,60}")
STATUS = re.compile(r"[A-Za-z0-9_-]{1,5}|[一-鿿]{1,4}")
DIGITS = re.compile(r"[0-9]{4,}")
KINDS = ("blank", "marker1", "marker2", "comparison", "comparison_item", "opening", "technique",
         "composition", "other")
FORMS = ("same", "pacs", "blank", "unknown", "other")
SESSION = re.compile(r"[0-9a-f]{32}")
IDENTITY = ("class", "path", "text", "tooltip", "actionCommand", "name")


# ------------------------------------------------------------------ whitelist


def _flag(value) -> bool:
    return value is True


def _count(value) -> int:
    return value if type(value) is int and -1 <= value <= 10_000_000 else -1


def _match(pattern: re.Pattern):
    def check(value) -> str:
        return value if isinstance(value, str) and pattern.fullmatch(value) else ""
    return check


def _choice(options):
    return lambda value: value if value in options else ""


def _text(pattern: re.Pattern | None, limit: int):
    """A short control word, or the length only."""
    def check(value) -> str:
        if not isinstance(value, str) or not value:
            return ""
        if REDACTED.fullmatch(value):
            return value
        if len(value) > limit or DIGITS.search(value) or "\n" in value or (pattern and not pattern.fullmatch(value)):
            return f"<len:{len(value)}>"
        return value
    return check


def _list(check, limit: int = 2000):
    return lambda value: [check(v) for v in value[:limit]] if isinstance(value, list) else []


def _record(**fields):
    def check(value) -> dict:
        value = value if isinstance(value, dict) else {}
        return {name: rule(value.get(name)) for name, rule in fields.items()}
    return check


_label = _text(None, 24)
_status = _text(STATUS, 5)

clean = _record(
    probeSchema=_count,
    probeSession=_match(SESSION),
    agentVersion=_count,
    windows=_list(_record(**{"path": _match(PATH), "class": _match(CLASS), "modal": _flag, "active": _flag})),
    buttons=_list(_record(**{
        "path": _match(PATH), "class": _match(CLASS), "text": _label, "tooltip": _label,
        "actionCommand": _label, "name": _text(NAME, 61), "listeners": _list(_match(CLASS), 20),
        "enabled": _flag, "visible": _flag, "menuItem": _flag, "stageLabel": _flag})),
    tables=_list(_record(
        path=_match(PATH), rows=_count, cols=_count, selectedRow=_count,
        status=_list(_record(column=_count, name=_text(re.compile("[一-鿿]{1,12}"), 12), value=_status), 50))),
    worklist=_record(
        panelCount=_count, rowFound=_flag, pidMatches=_flag, rawAccessForm=_choice(FORMS),
        imageAccessForm=_choice(FORMS), examDateValid=_flag, caseOrdinal=_count,
        ordinalHasExamDate=_flag,
        attributeNames=_list(_match(NAME)),
        statusFields=_list(_record(name=_match(NAME), present=_flag, value=_status))),
    report=_record(**{
        "found": _flag, "path": _match(PATH), "class": _match(CLASS), "caption": _label, "editable": _flag, "enabled": _flag,
        "length": _count, "blank": _flag, "textOrdinal": _count, "lineCount": _count,
        "marker1Line": _count, "marker2Line": _count, "markersUnique": _flag, "pureTemplate": _flag,
        "lines": _list(_record(len=_count, blank=_flag, bullet=_flag, kind=_choice(KINDS)), 60)}),
)


# ------------------------------------------------------------------ reading


class ProbeError(Exception):
    """A fixed message, safe to show."""


def read_live() -> dict:
    """One read-only probe of the RIS on this PC, whitelisted."""
    try:
        ping = ris._request("ping", timeout=2.0)
        if not isinstance(ping, dict) or ping.get("ok") is not True:
            raise ProbeError("RIS 橋接未就緒，請確認已開啟 RIS。")
        if "probe_staging" not in (ping.get("capabilities") or []):
            raise ProbeError("RIS 橋接版本不支援暫存結構檢查，請更新橋接並重開 RIS。")
        sel = ris.load_selectors()
        reply = ris._request("probe_staging", timeout=20.0, patientPath=sel.get("patientPath"),
                             accessionPath=sel.get("accessionPath"), reportPath=sel.get("reportPath"))
    except ProbeError:
        raise
    except (OSError, ValueError, TypeError):
        raise ProbeError("無法連線。請確認這台電腦已安裝 RIS 橋接，並在同一帳號下開啟 RIS。") from None
    if not isinstance(reply, dict) or reply.get("ok") is not True or reply.get("probeSchema") != SCHEMA:
        raise ProbeError("無法取得暫存結構，請等 RIS 載入完成後重試。")
    return clean(reply)


def read_file(path: Path) -> dict:
    try:
        with path.open("rb") as stream:
            data = stream.read(FILE_LIMIT + 1)
        doc = json.loads(data.decode("utf-8"))
        if len(data) > FILE_LIMIT or not isinstance(doc, dict) or doc.get("probeSchema") != SCHEMA:
            raise ValueError
    except (OSError, ValueError, RecursionError):
        raise ProbeError("無法讀取結構檔，請使用 snapshot 產生的檔案。") from None
    return clean(doc)


def write_new(path: Path, doc: dict) -> None:
    """Never overwrites, so a before/after pair cannot be mixed up."""
    try:
        with path.open("x", encoding="utf-8", newline="\n") as out:
            json.dump(doc, out, ensure_ascii=False, indent=2, sort_keys=True)
            out.write("\n")
    except FileExistsError:
        raise ProbeError("檔案已存在，未覆寫。請改用其他檔名。") from None
    except OSError:
        raise ProbeError("無法寫入檔案，請確認資料夾。") from None


# ------------------------------------------------------------------ compare


def _status_map(snap: dict) -> dict[str, tuple[bool, str]]:
    return {f["name"]: (f["present"], f["value"]) for f in snap["worklist"]["statusFields"] if f["name"]}


def _button_key(button: dict) -> tuple:
    return tuple(button[k] for k in IDENTITY) + tuple(button["listeners"])


def _button_name(button: dict) -> str:
    label = button["text"] or button["tooltip"] or button["actionCommand"] or "無文字"
    return f"{'選單' if button['menuItem'] else '按鈕'}「{label}」"


def _same_session(before: dict, after: dict) -> bool:
    """The case and text numbers start at 1 again with every RIS start."""
    return bool(before["probeSession"]) and before["probeSession"] == after["probeSession"]


def _identified(snap: dict) -> bool:
    """The screen and the worklist row name the same order, and its number covers all three parts."""
    work = snap["worklist"]
    forms = {work["rawAccessForm"], work["imageAccessForm"]}
    return (work["rowFound"] and work["pidMatches"] and work["examDateValid"] and work["caseOrdinal"] > 0
            and work["ordinalHasExamDate"] and forms != {"blank"} and forms <= {"same", "pacs", "blank"})


def same_case(before: dict, after: dict) -> tuple[bool | None, str]:
    """(whether both snapshots show one order, None when that cannot be told, and why not)."""
    if not _same_session(before, after):
        return None, "不是同一次開啟的 RIS"
    if not all(snap["worklist"]["ordinalHasExamDate"] for snap in (before, after)):
        return None, "橋接版本的檢單序號未包含攝影日"
    if not (_identified(before) and _identified(after)):
        return None, "畫面與清單的病歷號、檢單號或攝影日未核對一致"
    return before["worklist"]["caseOrdinal"] == after["worklist"]["caseOrdinal"], ""


def diff(before: dict, after: dict) -> list[str]:
    """What changed between two snapshots, in structural terms only."""
    out = []
    a, b = before["worklist"], after["worklist"]
    if a["rowFound"] != b["rowFound"]:
        out.append(f"清單列：{'有' if a['rowFound'] else '無'} → {'有' if b['rowFound'] else '無'}")
    elif a["rowFound"]:
        same, why = same_case(before, after)
        out.append(f"檢單：{why}，無法判斷是否為同一張" if same is None else
                   "檢單：仍為同一張" if same else "檢單：已換到另一張檢單（跳列）")
    old, new = _status_map(before), _status_map(after)
    for name in sorted(old.keys() | new.keys()):
        if old.get(name) != new.get(name):
            show = ["無此欄" if v is None else (v[1] or "有值") if v[0] else "空白" for v in (old.get(name), new.get(name))]
            out.append(f"狀態欄 {name}：{show[0]} → {show[1]}")
    olds = {_button_key(x): x for x in before["buttons"]}
    news = {_button_key(x): x for x in after["buttons"]}
    out += [f"{_button_name(olds[k])}消失" for k in olds if k not in news]
    out += [f"{_button_name(news[k])}出現" for k in news if k not in olds]
    for key in olds:
        if key in news:
            for field, yes, no in (("enabled", "可用", "停用"), ("visible", "顯示", "隱藏")):
                x, y = olds[key][field], news[key][field]
                if x != y:
                    out.append(f"{_button_name(olds[key])}：{yes if x else no} → {yes if y else no}")
    count = [len(x["windows"]) for x in (before, after)]
    if count[0] != count[1]:
        out.append(f"視窗數：{count[0]} → {count[1]}")
    if sum(w["modal"] for w in after["windows"]) > sum(w["modal"] for w in before["windows"]):
        out.append("出現對話框")
    ra, rb = before["report"], after["report"]
    if not _same_session(before, after) or min(ra["textOrdinal"], rb["textOrdinal"]) < 1:
        out.append(f"報告內容：無法比較（{ra['lineCount']} 行、{rb['lineCount']} 行）")
    elif ra["textOrdinal"] != rb["textOrdinal"]:
        out.append(f"報告內容已改變：{ra['lineCount']} 行 → {rb['lineCount']} 行")
    else:
        out.append("報告內容相同")
    if ra["markersUnique"] != rb["markersUnique"]:
        out.append(f"範本標記：{'完整' if ra['markersUnique'] else '不完整'} → {'完整' if rb['markersUnique'] else '不完整'}")
    if ra["editable"] != rb["editable"]:
        out.append(f"報告欄：{'可編輯' if ra['editable'] else '唯讀'} → {'可編輯' if rb['editable'] else '唯讀'}")
    return out


def stage_buttons(snap: dict) -> list[dict]:
    """Showing buttons that say 暫存 and nothing formal. Menu items cannot be used."""
    return [b for b in snap["buttons"] if b["stageLabel"] and b["visible"] and not b["menuItem"]]


def summary(snap: dict) -> str:
    work, report = snap["worklist"], snap["report"]
    lines = [f"RIS Bridge v{snap['agentVersion']}　視窗 {len(snap['windows'])}　按鈕與選單 {len(snap['buttons'])}", ""]
    named = [b for b in snap["buttons"] if b["text"] and not REDACTED.fullmatch(b["text"])]
    lines.append("可辨識的按鈕與選單")
    for b in named:
        mark = "　← 暫存候選" if b in stage_buttons(snap) else ""
        state = ("可用" if b["enabled"] else "停用") + ("" if b["visible"] else "、未顯示")
        lines.append(f"　{_button_name(b)}　{state}{mark}")
    if not named:
        lines.append("　無")
    lines.append(f"　其他文字未列出 {len(snap['buttons']) - len(named)} 個")
    lines += ["", "工作清單"]
    if work["rowFound"]:
        lines.append(f"　病歷號{'一致' if work['pidMatches'] else '不一致'}　Accessno {work['rawAccessForm']}　"
                     f"Imageaccessno {work['imageAccessForm']}　攝影日{'有效' if work['examDateValid'] else '無效'}")
        for f in work["statusFields"]:
            lines.append(f"　狀態欄 {f['name']}　{f['value'] or ('有值' if f['present'] else '空白')}")
    else:
        lines.append("　未取得目前檢單")
    lines += ["", "報告欄"]
    if report["found"]:
        kind = "空白" if report["blank"] else "僅含已知範本" if report["pureTemplate"] else "含其他文字"
        lines.append(f"　{kind}　{report['lineCount']} 行　{'可編輯' if report['editable'] else '唯讀'}　"
                     f"範本標記{'完整' if report['markersUnique'] else '不完整'}")
        lines.append("　行型態　" + "、".join(f"{s['kind']}:{s['len']}" for s in report["lines"][:20]))
    else:
        lines.append("　找不到報告欄")
    lines += ["", "只讀取結構，未按任何按鈕，未顯示病人資料或報告內容。"]
    return "\n".join(lines)


def live_summary() -> str:
    """For the GUI: fixed messages and whitelisted structure only."""
    try:
        return summary(read_live())
    except ProbeError as exc:
        return str(exc)
    except Exception:
        return "無法解析橋接回覆，請確認版本與目前畫面。"


# ------------------------------------------------------------------ profile draft


def skeleton(before: dict, after: dict) -> dict:
    """A ris_staging_profile.json draft. Always unverified; what is unclear is left empty."""
    todo = ["完成院內驗證項目 2、3 後，才可由負責人填入 checks 並將 verified 改為 true。"]
    found = stage_buttons(before)
    button = {k: "" for k in IDENTITY} | {"listeners": []}
    if len(found) == 1:
        button = {k: found[0][k] for k in (*IDENTITY, "listeners")}
        if not button["listeners"]:
            todo.append("暫存按鈕沒有 ActionListener，單筆暫存無法使用。")
        hidden = [k for k in IDENTITY if REDACTED.fullmatch(button[k])]
        if hidden:
            todo.append(f"暫存按鈕的 {'、'.join(hidden)} 已遮蔽，無法核對，不能用於自動暫存。")
    else:
        todo.append(f"可用的暫存按鈕候選有 {len(found)} 個，須為 1 個。")
    editor = {k: before["report"][k] for k in ("path", "class", "caption")}
    if not (before["report"]["found"] and after["report"]["found"] and editor["path"] and editor["class"]
            and all(editor[k] == after["report"][k] for k in editor)):
        editor = dict.fromkeys(editor, "")
        todo.append("找不到 Exam 欄，或前後不是同一個欄位。")
    elif not editor["caption"] or REDACTED.fullmatch(editor["caption"]):
        editor["caption"] = ""
        todo.append("Exam 欄沒有可辨識的標題，只會核對位置與類別，請人工確認 path 就是 Exam 欄。")
    same, why = same_case(before, after)
    if same is None:
        todo.append(f"{why}，無法確認為同一張檢單，請重新取得兩份結構。")
    elif not same:
        todo.append("前後不是同一張檢單：RIS 可能會跳下一筆，自動暫存只會得到「結果待確認」。")
    old, new = _status_map(before), _status_map(after)

    def usable(value: tuple[bool, str]) -> bool:
        return not value[1].startswith("<") and bool(value[1]) == value[0]

    changed = [n for n in old if same and n in new and old[n] != new[n]
               and usable(old[n]) and usable(new[n]) and new[n][1]]
    attr, stageable, staged = "", [], []
    if len(changed) == 1:
        attr = changed[0]
        stageable, staged = [old[attr][1]], [new[attr][1]]
    else:
        todo.append(f"暫存前後改變且可比對的狀態欄有 {len(changed)} 個（{'、'.join(changed) or '無'}），須人工選定 1 個。")
    guards = {n: [old[n][1]] for n in sorted(old)
              if same and n not in changed and old.get(n) == new.get(n) and usable(old[n])}
    if not before["report"]["blank"]:
        todo.append("暫存前的報告欄不是空白：自動暫存只寫入空白的 Exam，有任何內容都會停止。")
    return {"schema": 3, "verified": False, "checks": [], "button": button, "editor": editor, "statusAttr": attr,
            "stageableStatuses": stageable, "stagedStatuses": staged, "guardAttrs": guards,
            "todo": todo}


# ------------------------------------------------------------------ command line


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RIS 暫存結構唯讀檢測（不按按鈕、不寫入 RIS）")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("snapshot", help="讀取目前 RIS 畫面結構並存成新檔")
    p.add_argument("output", type=Path)
    p = sub.add_parser("diff", help="比較前後兩份結構")
    p.add_argument("before", type=Path)
    p.add_argument("after", type=Path)
    p = sub.add_parser("summary", help="顯示一份結構檔；未指定時讀取目前畫面")
    p.add_argument("file", type=Path, nargs="?")
    p = sub.add_parser("skeleton", help="產生未驗證的暫存設定檔草稿")
    p.add_argument("before", type=Path)
    p.add_argument("after", type=Path)
    p.add_argument("-o", "--output", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "snapshot":
            write_new(args.output, read_live())
            print("已儲存結構檔。")
        elif args.command == "diff":
            print("\n".join(diff(read_file(args.before), read_file(args.after))))
        elif args.command == "summary":
            print(summary(read_file(args.file) if args.file else read_live()))
        else:
            draft = skeleton(read_file(args.before), read_file(args.after))
            if args.output:
                write_new(args.output, draft)
                print("已儲存草稿（未驗證，不會啟用自動暫存）。")
                print("\n".join("- " + t for t in draft["todo"]))
            else:
                print(json.dumps(draft, ensure_ascii=False, indent=2))
    except ProbeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
