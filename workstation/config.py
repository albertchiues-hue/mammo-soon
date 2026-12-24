"""Persistent JSON configuration for the Workstation Helper."""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any

ZONE_MODE_LABELS = {
    "auto": "自動 (5MP預設 左Rt/右Lt)",
    "none": "無預設 (僅OCR)",
    "full_rt": "整螢幕 Rt",
    "full_lt": "整螢幕 Lt",
    "split_x_rl": "左半 Rt / 右半 Lt (2/4-port標準)",
    "split_x_lr": "左半 Lt / 右半 Rt",
    "split_y_rl": "上半 Rt / 下半 Lt",
    "split_y_lr": "上半 Lt / 下半 Rt",
}

HOTKEY_CHOICES = ["Ctrl+S", "F2", "F3", "F4", "F6", "Alt+Q", "Ctrl+Shift+M"]
# Opens the BI-RADS window on the right PC. Off unless chosen
REPORT_HOTKEY_CHOICES = [("", "停用"), *((h, h) for h in ("F8", "F9", "Ctrl+Shift+R", "Ctrl+Alt+R"))]
MOUSE_BUTTON_CHOICES = [
    ("none", "停用"),
    ("x1", "滑鼠側鍵 1 (X1 / Back)"),
    ("x2", "滑鼠側鍵 2 (X2 / Forward)"),
]

THEME_CHOICES = [
    ("dark", "深色 (閱片室預設)"),
    ("light", "淺色 (日間)"),
]

TRANSPORT_CHOICES = [
    ("serial_then_clipboard", "優先序列線（無連線自動剪貼簿）"),
    ("serial", "僅使用序列線 (COM)"),
    ("clipboard", "僅使用剪貼簿"),
]

UI_SCALE_CHOICES = [
    ("auto", "自動依螢幕 DPI"),
    ("100%", "100%"),
    ("125%", "125%"),
    ("150%", "150%"),
    ("175%", "175%"),
    ("200%", "200%"),
]

DEFAULT_CONFIG: dict[str, Any] = {
    "hotkey": "Ctrl+S",
    "mouse_button": "none",
    "report_hotkey": "",
    "theme": "dark",
    "ui_scale": "auto",
    "transport": "serial_then_clipboard",
    "serial_port": "auto",
    # Longest side of the downscaled image used to *find* text (recognition stays native)
    "det_max_dim": 1600,
    # Retry near the cursor for missing rulers or unresolved mm/cm lines.
    "retry_crop_size": 640,
    "retry_upscale": 1.5,
    "monitor_zones": {},
    # Search and open images when the right PC's RIS moves on (tray menu; needs calibration)
    "auto_retrieval": False,
    # With auto_retrieval: also open the images, not only find the row. The user has to choose this;
    # it is not called auto_retrieval_open any more because 1.4.22 saved that one as true by default
    "auto_open_images": False,
}


def get_app_dir() -> Path:
    """Return directory containing executable (frozen) or workstation scripts."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def get_config_path() -> Path:
    return get_app_dir() / "config.json"


def load_config(path: Path | None = None) -> dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    target = path or get_config_path()
    if target.exists():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                for key, val in loaded.items():
                    if key in cfg:
                        cfg[key] = val
        except Exception:
            pass
    if not isinstance(cfg.get("monitor_zones"), dict):
        cfg["monitor_zones"] = {}
    return cfg


def save_config(cfg: dict[str, Any], path: Path | None = None) -> Path:
    target = path or get_config_path()
    merged = copy.deepcopy(DEFAULT_CONFIG)
    merged.update(cfg)
    target.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    return target
