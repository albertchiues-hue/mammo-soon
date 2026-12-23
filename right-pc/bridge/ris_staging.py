"""The gates and the port for one automatic RIS temp-save (暫存). Off by default.

All of these are required, otherwise the case stays "RIS 待人工暫存":

* config ris_auto_stage is exactly true (default false);
* %LOCALAPPDATA%\\MammoSoon\\ris_staging_profile.json is hospital-verified: "verified": true
  and "checks" holding "probe", "step2" and "step3". tools/ris-probe/ris_staging_probe.py
  drafts it, always unverified. Schema 1 was verified for writing the comparison only, schema 2
  did not name the Exam editor; both are refused, and so is any list of acceptable templates:
  the Exam must be blank;
* the running RisBridgeAgent reports stage_full_draft and stage_verified_editor in its ping
  capabilities. The version number is not used: Rad-Soon ships builds of the same agent under
  its own numbers.

The agent does the checking and the writing on the RIS's own event thread, and answers with a
receipt. The ping, the row, the process check and the write all go to one and the same agent; a
RIS that restarted in between stops the operation. Only a complete receipt for exactly this case, draft revision and operation counts.
No receipt, a timeout or a receipt that does not add up is always ambiguous.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import mammo_ris_inject as ris
from .handoff_pipeline import AgentPort, StageAnswer, StageOrder

PROFILE_NAME = "ris_staging_profile.json"
PROFILE_SCHEMA = 3
PROFILE_LIMIT = 64 * 1024
CHECKS = ("probe", "step2", "step3")
BUTTON_KEYS = ("class", "path", "text", "tooltip", "actionCommand", "name")
EDITOR_KEYS = ("path", "class", "caption")
CAPABILITIES = ("stage_full_draft", "stage_verified_editor", "raw_accession")
# Longer than the agent's own limits (write 7 s, click 10 s, receipt about 9 s).
STAGE_TIMEOUT = 40.0

_ATTR = re.compile(r"[A-Za-z_][A-Za-z0-9_.$-]{0,60}")


def profile_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
    return Path(base) / "MammoSoon" / PROFILE_NAME


@dataclass(frozen=True)
class Profile:
    """What the hospital test confirmed about the RIS's staging button, Exam editor and status."""
    button: dict
    editor: dict
    status_attr: str
    stageable: tuple[str, ...]
    staged: tuple[str, ...]
    guards: dict = field(default_factory=dict)

    def request(self) -> dict:
        """The profile as the agent expects it; it repeats every check itself."""
        return {"schema": PROFILE_SCHEMA, "verified": True, "checks": list(CHECKS), "button": dict(self.button),
                "editor": dict(self.editor),
                "statusAttr": self.status_attr, "stageableStatuses": list(self.stageable),
                "stagedStatuses": list(self.staged),
                "guardAttrs": {k: list(v) for k, v in self.guards.items()}}


def _texts(raw, keys: tuple[str, ...], required: tuple[str, ...]) -> dict:
    """Texts to compare with. One that the probe redacted could stand for anything."""
    out = {k: raw[k] for k in keys}
    if (not all(isinstance(v, str) and not v.startswith("<") for v in out.values())
            or not all(out[k] for k in required)):
        raise ValueError
    return out


def _strings(value, *, allow_blank: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError
    # "<len:5>" and the like are the probe's redactions, never something to compare with.
    if any(v.startswith("<") or (not v and not allow_blank) for v in value):
        raise ValueError
    return tuple(value)


def parse_profile(doc) -> Profile:
    """A verified profile, or ValueError. Anything missing, extra-loose or redacted is refused."""
    if not isinstance(doc, dict) or type(doc.get("schema")) is not int or doc["schema"] != PROFILE_SCHEMA:
        raise ValueError("暫存設定檔格式不符。")
    if doc.get("verified") is not True:
        raise ValueError("暫存設定檔尚未經院內驗證。")
    if "templateSha256" in doc:
        raise ValueError("暫存設定檔含舊版範本欄位，請重新驗證。")
    checks = doc.get("checks")
    if not isinstance(checks, list) or any(c not in checks for c in CHECKS):
        raise ValueError("暫存設定檔缺少院內驗證項目。")
    try:
        raw = doc["button"]
        button = _texts(raw, BUTTON_KEYS, ("class", "path"))
        button["listeners"] = list(_strings(raw["listeners"]))
        if not button["listeners"] or "暫存" not in button["text"] + button["tooltip"]:
            raise ValueError
        editor = _texts(doc["editor"], EDITOR_KEYS, ("path", "class"))
        stageable = _strings(doc["stageableStatuses"], allow_blank=True)
        staged = _strings(doc["stagedStatuses"])
        guards = {k: _strings(v, allow_blank=True) for k, v in doc["guardAttrs"].items()}
        if (not _ATTR.fullmatch(doc["statusAttr"]) or not stageable or not staged or set(stageable) & set(staged)
                or not all(_ATTR.fullmatch(k) and v for k, v in guards.items())):
            raise ValueError
        return Profile(button, editor, doc["statusAttr"], stageable, staged, guards)
    except (KeyError, TypeError, AttributeError, ValueError):
        raise ValueError("暫存設定檔內容不完整。") from None


def load_profile(path: Path | None = None) -> Profile:
    path = path or profile_path()
    try:
        with path.open("rb") as stream:
            data = stream.read(PROFILE_LIMIT + 1)
    except FileNotFoundError:
        raise ValueError("沒有院內驗證的暫存設定檔。") from None
    except OSError:
        raise ValueError("暫存設定檔無法讀取。") from None
    try:
        if len(data) > PROFILE_LIMIT:
            raise ValueError
        doc = json.loads(data.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        raise ValueError("暫存設定檔無法解析。") from None
    return parse_profile(doc)


def local_gate(config: dict, path: Path | None = None) -> tuple[Profile | None, str]:
    """(profile, "") when this PC allows automatic staging, else (None, why). Never contacts RIS."""
    if config.get("ris_auto_stage") is not True:
        return None, "未啟用自動暫存"
    try:
        return load_profile(path), ""
    except ValueError as exc:
        return None, str(exc).rstrip("。")


def read_answer(resp, order: StageOrder) -> StageAnswer:
    """Trust a receipt only if it is for this very operation and does not contradict itself."""
    if not isinstance(resp, dict) or resp.get("receipt") is not True:
        return StageAnswer("ambiguous", "NO_RECEIPT")
    version = resp.get("draftVersion")
    if (resp.get("opId") != order.op or resp.get("caseKey") != order.target.case.key
            or type(version) is not int or version != order.draft_revision):
        return StageAnswer("ambiguous", "RECEIPT_MISMATCH")
    ok, *flags = (resp.get(k) for k in ("ok", "written", "clicked", "rolledBack"))
    flags = tuple(flags)
    outcome, reason = resp.get("outcome"), str(resp.get("reason") or "")
    if any(type(flag) is not bool for flag in (ok, *flags)):  # 0 and 1 are not an answer
        return StageAnswer("ambiguous", "RECEIPT_INCONSISTENT")
    if outcome == "staged" and ok and flags == (True, True, False) and not reason:
        return StageAnswer("staged")
    if outcome == "not_executed" and not ok and flags in ((False, False, False), (True, False, True)):
        return StageAnswer("not_executed", reason)
    if outcome == "ambiguous":
        return StageAnswer("ambiguous", reason)
    return StageAnswer("ambiguous", "RECEIPT_INCONSISTENT")


class StagingPort(AgentPort):
    """RisBridgeAgent on this PC, for exactly one verified temp-save per call.

    can_stage chooses the agent. read_row and stage_once then talk to that one only.
    """

    def __init__(self, profile: Profile):
        self.profile = profile

    @property
    def can_stage(self) -> bool:  # type: ignore[override]
        self.endpoint = None
        try:
            self.endpoint = ris.read_endpoint()
            ping = ris._request("ping", timeout=1.5, endpoint=self.endpoint)
        except Exception:
            return False
        offered = ping.get("capabilities") if isinstance(ping, dict) and ping.get("ok") is True else None
        return isinstance(offered, list) and all(c in offered for c in CAPABILITIES)

    def stage_once(self, order: StageOrder) -> StageAnswer:
        try:
            current = ris.read_endpoint()
        except Exception:
            return StageAnswer("not_executed", "BRIDGE_NOT_RUNNING")
        if current != self.endpoint:
            return StageAnswer("not_executed", "RIS_INSTANCE_CHANGED")
        if ris.agent_process_problem(current[0]):
            return StageAnswer("not_executed", "RIS_PROCESS_UNCERTAIN")
        sel = ris.load_selectors()
        target = order.target
        try:
            resp = ris._request(
                "stage_draft", timeout=STAGE_TIMEOUT, endpoint=current,
                opId=order.op, caseKey=target.case.key, draftVersion=order.draft_revision,
                target={"patientId": target.pid, "accessionNo": target.acc, "rawAccessNo": order.raw_access,
                        "imageAccessNo": order.image_access, "examDate": target.exam},
                orderName=order.order_name, report=order.report, profile=self.profile.request(),
                patientPath=sel.get("patientPath"), accessionPath=sel.get("accessionPath"),
                reportPath=sel.get("reportPath"))
        except (FileNotFoundError, ConnectionRefusedError):
            return StageAnswer("not_executed", "BRIDGE_NOT_RUNNING")  # nothing was ever sent
        except Exception:
            return StageAnswer("ambiguous", "NO_RECEIPT")
        return read_answer(resp, order)
