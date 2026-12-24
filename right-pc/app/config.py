"""Configuration, constants, and radiologist/hospital rules for Right-PC App."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

DEFAULT_REPORT_API_URL = "http://xray1101.pohai.org.tw/report/report_api.php"
EXAM_NAME = "mammo"
DEFAULT_HOSPITAL = "醫療財團法人羅許基金會羅東博愛醫院"
BLANK_HOSPITAL_EXAM_CODES = ("HMAMM041A21001",)
DEFAULT_RADIOLOGIST = "邱則誠醫師"
RADIOLOGIST_OPTIONS = [
    "邱則誠醫師",
    "游勝嵐醫師",
]
RIS_ALLOWED_RADIOLOGISTS = ("邱則誠",)
ODT_ORDER_KEYWORDS = ("高風險", "乳房攝影", "巡迴車")


def odt_eligible(order_name: str, has_suspicious_finding: bool) -> bool:
    return (has_suspicious_finding and "乳房斷層攝影" not in order_name
            and any(keyword in order_name for keyword in ODT_ORDER_KEYWORDS))

DEFAULT_CONFIG: dict[str, Any] = {
    "report_api_url": DEFAULT_REPORT_API_URL,
    "default_hospital": DEFAULT_HOSPITAL,
    "default_radiologist": DEFAULT_RADIOLOGIST,
    "theme": "light",
    "ui_scale": "auto",
    "auto_clipboard": True,
    "benign_hotkey": False,
    "serial_enabled": True,
    "serial_port": "auto",
    "auto_ris_inject": True,
    "replace_on_paste": False,
    # Assistant side: temp-save one checked draft in RIS after 完成備稿. Works only together
    # with a verified ris_staging_profile.json and an agent that offers stage_verified_editor.
    "ris_auto_stage": False,
    # Ask the left workstation to open the images when RIS moves to a mammography order
    "auto_retrieval": False,
}


def data_dir() -> Path:
    """Persistent user data directory outside install_dir so upgrades preserve stats/settings."""
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
    return Path(base) / "MammoSoon"


def config_path() -> Path:
    return data_dir() / "right_pc_config.json"


def load_config(path: Path | None = None) -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    target = path or config_path()
    try:
        if target.is_file():
            raw = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k in DEFAULT_CONFIG:
                    if k in raw:
                        cfg[k] = raw[k]
    except (OSError, ValueError):
        pass
    return cfg


def save_config(cfg: dict[str, Any], path: Path | None = None) -> Path:
    target = path or config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    merged = dict(DEFAULT_CONFIG)
    for k in DEFAULT_CONFIG:
        if k in cfg:
            merged[k] = cfg[k]
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)
    return target


def normalize_doctor_name(name: str | None) -> str:
    s = str(name or "").strip()
    if s.endswith("醫師"):
        s = s[:-2].strip()
    return s


def is_radiologist_allowed(
    radiologist_name: str | None,
    allowed_list: tuple[str, ...] = RIS_ALLOWED_RADIOLOGISTS,
) -> bool:
    """Return True only when the selected radiologist is authorized for automatic RIS injection."""
    norm = normalize_doctor_name(radiologist_name)
    if not norm:
        return False
    allowed_norms = {normalize_doctor_name(a) for a in allowed_list if normalize_doctor_name(a)}
    return norm in allowed_norms


def match_radiologist_option(doctor_name: str | None, options: list[str] | None = None) -> str:
    """Match a RIS doctor string ('邱則誠' or '邱則誠醫師') to the radiologist list."""
    raw = str(doctor_name or "").strip()
    if not raw:
        return ""
    opts = options if options is not None else list(RADIOLOGIST_OPTIONS)
    for opt in opts:
        o = opt.strip()
        if o == raw or o == f"{raw}醫師" or normalize_doctor_name(o) == normalize_doctor_name(raw):
            return opt
    return raw


def resolve_hospital_for_exam_code(
    exam_code: str | None,
    default_hospital: str = DEFAULT_HOSPITAL,
) -> str:
    """Clear hospital name for special screening exam codes per mammo.html rule."""
    code = str(exam_code or "").strip().upper()
    if code in BLANK_HOSPITAL_EXAM_CODES:
        return ""
    return default_hospital
