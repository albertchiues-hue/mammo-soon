"""Which side this Windows user works on: assistant or physician.

Set explicitly on each PC. Never inferred from the RIS or Windows account,
since both sides may log in with the same one.
"""
from __future__ import annotations

from . import prior_sync as sync

ROLES = {"assistant": "助理", "doctor": "醫師"}


def _path():
    return sync.settings_path().with_name("handoff-role.txt")


def role() -> str:
    try:
        value = _path().read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""
    return value if value in ROLES else ""


def set_role(value: str) -> None:
    if value not in ROLES:
        raise ValueError("請選擇助理或醫師。")
    target = _path()
    target.parent.mkdir(parents=True, exist_ok=True)
    sync._publish(target, value.encode(), replace=True)
