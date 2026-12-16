"""Preview a RIS worklist export before the PACS batch (assistant PC).

Every order in the export is listed with its row number, order name, modality
and order code. Orders whose name contains a keyword, or whose order code is
listed, are preselected; the assistant confirms the selection before any PACS
query. Nothing here touches PACS, RIS or the shared folder. Patient IDs and
accessions never appear in exception messages.
"""
from __future__ import annotations

import json
import os
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from . import prior_sync as sync

DEFAULT_KEYWORDS = ("乳", "篩", "巡迴", "mammography")
BAD_RULES = "本機篩選規則無法讀取，已改用預設關鍵字。"


@dataclass(frozen=True)
class Rules:
    keywords: tuple[str, ...] = DEFAULT_KEYWORDS
    codes: tuple[str, ...] = ()


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", str(text)).casefold()


def parse_lines(text: str) -> tuple[str, ...]:
    """One rule per line; blank lines dropped, order kept, repeats removed."""
    return tuple(dict.fromkeys(line.strip() for line in str(text).splitlines() if line.strip()))


def hit(name: str, code: str, rules: Rules, use_name: bool = True, use_code: bool = True) -> str:
    """Why this order is preselected, or "" when no rule matches."""
    reasons = []
    if use_name:
        folded = _fold(name)
        for keyword in rules.keywords:
            if keyword.strip() and _fold(keyword.strip()) in folded:
                reasons.append(f"名稱含「{keyword}」")
                break
    if use_code and str(code).strip() and str(code).strip() in (c.strip() for c in rules.codes):
        reasons.append("醫令代碼相符")
    return "；".join(reasons)


def rules_path() -> Path:
    return Path(os.environ["LOCALAPPDATA"]) / "MammoSoonRisBridge" / "worklist-rules.json"


def load_rules(path: Path | None = None) -> tuple[Rules, str]:
    """Saved rules and a notice; the defaults when missing or unreadable."""
    try:
        raw = json.loads((path or rules_path()).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Rules(), ""
    except (OSError, ValueError):
        return Rules(), BAD_RULES
    if (not isinstance(raw, dict)
            or not all(isinstance(raw.get(k), list) for k in ("keywords", "codes"))
            or not all(isinstance(v, str) for k in ("keywords", "codes") for v in raw[k])):
        return Rules(), BAD_RULES
    return Rules(parse_lines("\n".join(raw["keywords"])), parse_lines("\n".join(raw["codes"]))), ""


def save_rules(rules: Rules, path: Path | None = None) -> None:
    target = path or rules_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps({"keywords": list(rules.keywords), "codes": list(rules.codes)}, ensure_ascii=False)
    sync._publish(target, data.encode("utf-8"), replace=True)
