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
MOUSE_BUTTON_CHOICES = [
    ("none", "停用"),
    ("x1", "滑鼠側鍵 1 (X1 / Back)"),
    ("x2", "滑鼠側鍵 2 (X2 / Forward)"),
]

THEME_CHOICES = [
    ("dark", "深色 (閱片室預設)"),
    ("light", "淺色 (日間)"),
]

UI_SCALE_CHOICES = [
    ("auto", "自動依螢幕 DPI"),
    ("100%", "100%"),
    ("125%", "125%"),
    ("150%", "150%"),
    ("175%", "175%"),
    ("200%", "200%"),
]

OCR_MODE_CHOICES = [
    ("detect_once", "快速 (偵測一次 + 原解析度辨識)"),
    ("legacy_2pass", "舊版 (游標放大 + 全螢幕多次掃描)"),
]

DEFAULT_CONFIG: dict[str, Any] = {
    "hotkey": "Ctrl+S",
    "mouse_button": "none",
    "theme": "dark",
    "ui_scale": "auto",
    # OCR pipeline: "detect_once" (fast) or "legacy_2pass" (original multi-pass)
    "ocr_mode": "detect_once",
    # detect_once: longest side of the downscaled image used to *find* text (recognition stays native)
    "det_max_dim": 1600,
    # detect_once: when the cursor viewport has no ruler, re-detect this square around the
    # cursor upscaled by retry_upscale to catch tiny / dim labels (640 @ 1.5x ~= 90 ms)
    "retry_crop_size": 640,
    "retry_upscale": 1.5,
    # legacy_2pass tuning
    "local_crop_size": 960,
    "upscale_local": 1.75,
    "max_monitor_dim": 1600,
    "monitor_zones": {},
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
