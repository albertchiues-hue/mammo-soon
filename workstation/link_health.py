"""What each side knows about the COM link: a check value for every line, counters, and a log for diagnosis.

Nothing in here may identify a patient. The log takes only the ids of messages, which are random or a time,
and short code words; anything else is left out rather than written down.
"""

from __future__ import annotations

import datetime
import json
import re
import threading
import time
import zlib
from collections import Counter, deque
from pathlib import Path
from typing import Any

# A difference between the two clocks that the user is told about. Searches allow for it by themselves
SKEW_REMINDER_S = 120.0
_KEPT_EVENTS = 500

_RE_CHECKED = re.compile(r',"crc":"([0-9a-f]{8})"\}$')
_RE_CODE = re.compile(r"[a-z_]{1,32}")
_RE_MESSAGE_ID = re.compile(r"[0-9a-f]{32}|1[0-9]{12}")  # a search; findings, named by the time in ms


# ---------------------------------------------------------------- check value


def _crc(text: str) -> str:
    return f"{zlib.crc32(text.encode('utf-8')) & 0xFFFFFFFF:08x}"


def add_check(text: str) -> str:
    """`text`, a JSON object in one line, with a CRC-32 of itself as its last field."""
    return f'{text[:-1]},"crc":"{_crc(text)}"}}'


def check(line: str) -> bool | None:
    """Did this line arrive as it was sent? None: it has no check value."""
    line = line.strip()
    match = _RE_CHECKED.search(line)
    if match is None:
        return None
    return _crc(line[: match.start()] + "}") == match.group(1)


# ---------------------------------------------------------------- counters


class LinkStats:
    """Counters of one port and the latest events on it. Any thread may use it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: Counter[str] = Counter()
        self._rtt = (0, 0.0, 0.0, 0.0)  # number, sum, largest, last
        self._events: deque[dict[str, str]] = deque(maxlen=_KEPT_EVENTS)
        self.skew_s: float | None = None  # our clock minus the other one's

    def count(self, name: str, by: int = 1) -> None:
        if by:
            with self._lock:
                self._counts[name] += by

    def answered(self, seconds: float) -> None:
        with self._lock:
            n, total, largest, _ = self._rtt
            self._rtt = (n + 1, total + seconds, max(largest, seconds), seconds)

    def event(self, name: str, message_id: object = "", result: object = "") -> None:
        """`name` and `result` are code words, `message_id` that of a search or of findings."""
        entry = {"at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds")}
        for key, value, allowed in (
            ("event", name, _RE_CODE), ("id", message_id, _RE_MESSAGE_ID), ("result", result, _RE_CODE)
        ):
            if isinstance(value, str) and allowed.fullmatch(value):
                entry[key] = value
        with self._lock:
            self._events.append(entry)

    def __getitem__(self, name: str) -> int:
        with self._lock:
            return self._counts[name]

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            n, total, largest, last = self._rtt
            return {
                "counters": dict(sorted(self._counts.items())),
                "roundTripMs": {
                    "count": n, "mean": round(1000 * total / n, 1), "max": round(1000 * largest, 1),
                    "last": round(1000 * last, 1),
                } if n else None,
                "clockDifferenceSeconds": None if self.skew_s is None else round(self.skew_s, 1),
                "events": list(self._events),
            }

    def summary(self) -> str:
        """One line for the user."""
        with self._lock:
            n, total, _, _ = self._rtt
            c = self._counts
            parts = [f"平均來回 {1000 * total / n:.0f} ms" if n else "尚無來回時間"]
            parts += [f"{label} {c[name]}" for name, label in (
                ("timeouts", "逾時"), ("bad_lines", "壞行"), ("resent", "重送"), ("reconnects", "重連"),
                ("driver_errors", "驅動程式錯誤"),
            )]
        if self.skew_s is not None:
            parts.append(f"兩機時差 {describe_skew(self.skew_s)}")
        return "，".join(parts)


def describe_skew(skew_s: float) -> str:
    seconds = abs(round(skew_s))
    return f"{seconds} 秒" if seconds < SKEW_REMINDER_S else f"約 {round(seconds / 60)} 分鐘"


def skew_reminder(skew_s: float | None) -> str:
    """What to tell the user about the clocks, or ""."""
    if skew_s is None or abs(skew_s) <= SKEW_REMINDER_S:
        return ""
    return f"左右機時間相差{describe_skew(skew_s)}。接著序列線時叫片會自動換算；仍請通知資訊人員校時。"


# ---------------------------------------------------------------- export


def write_diagnostics(folder: Path, side: str, version: str, ports: dict[str, Any], **more: Any) -> Path:
    """Write the diagnosis file and return its path. `side` is "left" or "right"."""
    now = time.strftime("%Y%m%d-%H%M%S")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"com-diagnostics-{side}-{now}.json"
    content = {
        "side": side, "version": version,
        "writtenAt": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "ports": ports, **more,
    }
    path.write_text(json.dumps(content, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path
