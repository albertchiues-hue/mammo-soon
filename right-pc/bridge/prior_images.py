"""Validate whole-study MG image counts and derive an editable review suggestion."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

LIMIT = 16 * 1024 * 1024
INVALID = "整筆影像統計不完整。"
ERRORS = {
    "NO_KEY": "清單缺少 Study Key",
    "NO_PREVIEW": "未取得本次預覽",
    "MISMATCH": "檢查識別碼不符",
    "NOT_FOUND": "無法唯一比對本次乳攝",
    "NO_SERVICE": "此版本未設定院內影像服務",
    "OFFLINE": "院內影像服務無法連線",
    "SERVICE": "院內影像服務未完成查詢",
    "AUTH": "影像服務未授權",
    "TLS": "無法驗證影像服務連線",
    "INVALID": "本次影像資料不符或不完整",
}


@dataclass(frozen=True)
class Images:
    key: str
    right: int
    left: int
    both: int = 0
    unknown: int = 0
    day: str = ""

    def __post_init__(self):
        if (not re.fullmatch("[1-9][0-9]{0,19}", self.key)
                or any(type(n) is not int or n < 0 for n in
                       (self.right, self.left, self.both, self.unknown))):
            raise ValueError(INVALID)

    @property
    def suggested(self) -> tuple[str, ...]:
        # Presence, not the number or mix of views, establishes each imaged side.
        if self.both or self.unknown or bool(self.right) == bool(self.left):
            return ()
        return ("L",) if self.right else ("R",)

    @property
    def label(self):
        text = f"本次影像　右 {self.right} 張、左 {self.left} 張"
        if self.both:
            text += f"、雙側 {self.both} 張"
        if self.unknown:
            text += f"、側別不明 {self.unknown} 張"
        return text


def _summary(data) -> Images:
    if not isinstance(data, dict):
        raise ValueError(INVALID)
    s = data.get("WholeStudy", data)
    if (not isinstance(s, dict) or s.get("Success") is not True or s.get("Error")
            or data.get("Error") or s.get("Modality") != "MG"
            or str(data.get("StudyKey")) != str(s.get("StudyKey"))
            or re.search(r"phantom|\bQC\b", f"{s.get('StudyDesc')} {s.get('Warning')}", re.I)):
        raise ValueError(INVALID)
    day = re.sub(r"[-./]", "", str(data.get("AcqDateTime") or ""))[:8]
    if day and not re.fullmatch("[0-9]{8}", day):
        raise ValueError(INVALID)
    result = Images(str(s.get("StudyKey")), s.get("RightCount"), s.get("LeftCount"),
                    s.get("BilateralCount", 0), s.get("UnknownCount", 0), day)
    total = s.get("TotalImageCount")
    if (type(total) is not int or total <= 0 or s.get("MidlineCount", 0)
            or total != result.right + result.left + result.both + result.unknown):
        raise ValueError(INVALID)
    if "Images" in s:
        rows = s["Images"]
        if not isinstance(rows, list) or len(rows) != total:
            raise ValueError(INVALID)
        counts = {"Right": 0, "Left": 0, "Bilateral": 0}
        for item in rows:
            if not isinstance(item, dict) or item.get("Modality", "MG") != "MG":
                raise ValueError(INVALID)
            side = item.get("Side")
            direct = {"R": "Right", "L": "Left", "B": "Bilateral"}.get(str(item.get("ImageLaterality")))
            if direct and direct != side:
                raise ValueError(INVALID)
            if side in counts:
                counts[side] += 1
        if tuple(counts.values()) != (result.right, result.left, result.both):
            raise ValueError(INVALID)
    return result


def _console(text: str) -> Images:
    """A directly copied whole-study block from Start-PreviewReader.bat."""
    if (text.count("整筆檢查彙整") != 1 or text.count("統計明細") != 1
            or re.search(r"phantom|\bQC\b|查詢失敗", text, re.I)):
        raise ValueError(INVALID)
    key = re.search(r"StudyKey\s*:\s*(\d+)\s*\|\s*Modality:\s*MG\b", text)
    total = re.search(r"整筆左右側[：:][^\n]*共\s*(\d+)\s*張影像", text)
    line = re.search(r"統計明細\s*:\s*右側\s*(\d+)\s*張[^|\n]*\|\s*左側\s*(\d+)\s*張([^\n]*)", text)
    if not key or not total or not line:
        raise ValueError(INVALID)
    def number(label):
        found = re.search(label + r"\s*(\d+)\s*張", line[3])
        return int(found[1]) if found else 0
    return _summary(dict(Success=True, StudyKey=key[1], Modality="MG", TotalImageCount=int(total[1]),
                         RightCount=int(line[1]), LeftCount=int(line[2]), BilateralCount=number("雙側標記"),
                         UnknownCount=number("未判定"), MidlineCount=number("中線")))


def parse(text: str) -> dict[str, Images]:
    text = text.lstrip("\ufeff \n\r\t")
    if len(text) > LIMIT:
        raise ValueError(INVALID)
    if not text.startswith(("{", "[")):
        row = _console(text)
        return {row.key: row}
    try:
        try:
            values = json.loads(text)
        except json.JSONDecodeError:
            values = [json.loads(line) for line in text.splitlines() if line.strip()]
        result = {}
        for value in values if isinstance(values, list) else [values]:
            row = _summary(value)
            if result.setdefault(row.key, row) != row:
                raise ValueError("同一 StudyKey 有不同的整筆影像統計，請重新核對。")
        if not result:
            raise ValueError(INVALID)
        return result
    except (TypeError, RecursionError, json.JSONDecodeError):
        raise ValueError(INVALID) from None


def read(path: Path) -> dict[str, Images]:
    with path.open("rb") as stream:
        raw = stream.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError("預覽工具彙整超過 16 MB，請分批提供。")
    encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    return parse(raw.decode(encoding))
