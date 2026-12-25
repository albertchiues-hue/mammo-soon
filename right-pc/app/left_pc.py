"""The right PC's questions to the workstation, and what their answers mean for the user.

A missing answer is never read as a good one: it says "cannot tell". Nor does it, or an older workstation,
ever keep the physician from working.
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Sequence

from bridge.mammo_ris_inject import normalize_pid
from workstation.serial_link import LeftAnswer, LeftPeer

# How long the workstation may take: for what it knows, and for reading its screens
QUICK_ANSWER_S = 0.8
SCREEN_ANSWER_S = 3.5

_STATES = {"off": "接收關閉", "ready": "接收中", "busy": "忙碌，正在輸入或有未送出的病灶", "paused": "暫停接收"}
OLD_LEFT = ("左機是舊版程式。叫片照常進行，但舊版可能無法取消叫片，右機也無法查詢未送出的病灶與左機畫面。"
            "請更新左機程式。")
SCREEN_MISMATCH = "左機畫面上的病歷號與這份報告不同。"


class LeftQuestion:
    """A question that is being asked on another thread."""

    def __init__(self, ask: Callable[..., list[LeftAnswer]] | None, what: str, timeout_s: float,
                 done: Callable[[list[LeftAnswer]], None] = lambda _answers: None, **fields: Any) -> None:
        """`done` is called on that thread, or at once when there is nobody to `ask`."""
        self._answers: list[LeftAnswer] = []
        self._thread: threading.Thread | None = None
        if ask is None:
            done([])
            return
        self._thread = threading.Thread(
            target=self._work, args=(ask, what, timeout_s, done, fields), daemon=True, name="MammoAskLeft"
        )
        self._thread.start()

    def _work(self, ask, what, timeout_s, done, fields) -> None:
        try:
            self._answers = ask(what, timeout_s, **fields)
        except Exception:
            pass  # as if nobody was there
        try:
            done(self._answers)
        except RuntimeError:
            pass  # the program is ending

    def wait(self, timeout_s: float) -> list[LeftAnswer]:
        """The answers so far; [] when there are none in time."""
        if self._thread is None:
            return []
        self._thread.join(timeout_s)
        return [] if self._thread.is_alive() else self._answers


def describe_left(peers: Sequence[LeftPeer], enabled: bool = True) -> str:
    if not enabled:
        return "左機：未使用序列線（已在設定停用）"
    if not peers:
        return "左機：未連線"
    parts = []
    for left in peers:
        if left.peer.old:
            parts.append(f"在線（舊版程式，{left.port}）")
        else:
            state = _STATES.get(left.peer.state, "狀態不明")
            parts.append(f"在線，{state}（v{left.peer.version}，{left.port}）")
    return "左機：" + "；".join(parts)


def _why_unknown(answers: Sequence[LeftAnswer]) -> str:
    if not answers:
        return "序列線未連線"
    return "左機是舊版程式" if any(a.old for a in answers) else "左機沒有回應"


def describe_staged(answers: Sequence[LeftAnswer], ris_pid: str = "") -> tuple[str, bool]:
    """What to say about findings on the workstation that have not been sent, and whether there are any."""
    known = [a.reply for a in answers if a.reply is not None and type(a.reply.get("staged")) is int]
    staged = [reply for reply in known if reply["staged"] > 0]
    if staged:
        count, pid = sum(reply["staged"] for reply in staged), str(staged[0].get("pid") or "")
        whose = f"，病歷號 {pid}" if pid else "，病歷號未辨識"
        if pid and ris_pid and normalize_pid(pid) != normalize_pid(ris_pid):
            whose += "，與 RIS 目前的病人不同"
        return f"左機還有 {count} 個未送出的病灶（{whose[1:]}）。請確認是否屬於這份報告。", True
    if any(reply.get("open") is True for reply in known):
        return "左機的病灶輸入視窗開著，可能正在輸入病灶。", True
    if known and len(known) == len(answers):
        return "左機沒有未送出的病灶。", False
    return f"無法確認左機有無未送出的病灶（{_why_unknown(answers)}）。", False


def staged_unknown(answers: Sequence[LeftAnswer]) -> bool:
    return describe_staged(answers)[0].startswith("無法確認")


def describe_stop(answers: Sequence[LeftAnswer]) -> tuple[str, bool]:
    """What became of "stop at once", and whether the user has to look at the workstation. Everything that
    needs somebody is said, the images that may have been opened first."""
    said = [str(a.reply.get("status") or "") if a.reply is not None else "" for a in answers]
    opening = "opening" in said
    not_kept = any(a.reply is not None and a.reply.get("kept") is False for a in answers)
    unsure = not said or any(status not in ("stopped", "off", "opening") for status in said)
    parts = []
    if opening:
        parts.append("左機已關閉接收，但當時已開始開啟影像。請核對左機目前的病人。")
    if not_kept:
        parts.append(("停止設定無法存檔" if opening or unsure else "左機已停止自動換片，但無法存檔")
                     + "，左機程式重新啟動後可能恢復接收。請到左機取消勾選「接收右機 RIS 換片」，並確認磁碟空間。")
    if unsure:
        which = "其他左機" if parts else "左機"
        parts.append(f"無法確認{which}已停止自動換片（{_why_unknown(answers)}）。請到左機取消勾選「接收右機 RIS 換片」。")
    if parts:
        return "\n".join(parts), True
    return "左機已停止自動換片。要恢復時，須在左機重新勾選「接收右機 RIS 換片」。", False


def screen_verdict(answers: Sequence[LeftAnswer]) -> str:
    """"match", "mismatch" or "unsure". Only the first may be called a check that was passed."""
    said = {str(a.reply.get("status")) for a in answers if a.reply is not None}
    return "mismatch" if "mismatch" in said else "match" if said == {"match"} else "unsure"
