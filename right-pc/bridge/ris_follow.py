"""Follow the RIS row the assistant has open, and verify it strictly.

Only reads: never moves the RIS selection, never logs in. RisBridgeAgent's
rowMatchesVisible compares patient IDs only, after dropping leading zeros, and
is true when the screen's ID is blank, so it is not used. Instead the screen
and the worklist row must both carry the full patient ID, the accession and the
exam day, exactly (leading zeros and letter case kept). Anything that cannot be
confirmed uniquely stops.

The RIS screen shows the order accession; the worklist row may give its PACS
image form (screen accession + "001"). The RIS export may use either. A stored
case under the PACS form belongs to this order only when the row on screen gave
that very accession; the suffix alone proves nothing.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field, replace
from typing import Callable

from . import prior_sync as sync
from .exam_day import DAY_CLASH

PACS_SUFFIX = "001"


@dataclass(frozen=True)
class Target:
    """One examination as shown in RIS. Immutable for the whole operation."""
    pid: str
    acc: str     # the RIS screen's accession
    exam: str    # YYYY-MM-DD
    # The PACS image accession this very row gave, when it did: acc + PACS_SUFFIX. Not an identity.
    image: str = field(default="", compare=False)

    @property
    def case(self) -> sync.Case:
        """Every shared record uses the RIS screen's accession."""
        return sync.Case.identify(self.pid, self.acc, self.exam)

    @property
    def alias(self) -> sync.Case | None:
        """The same order under its PACS accession, only when RIS itself showed the pair."""
        return sync.Case.identify(self.pid, self.image, self.exam) if self.image else None

    def names(self, acc: str) -> bool:
        """True when `acc` is this order's screen accession, or the PACS one this row really gave."""
        return bool(acc) and acc in (self.acc, self.image)


@dataclass(frozen=True)
class Reading:
    ok: bool
    target: Target | None = None
    error: str = ""           # code
    message: str = ""
    offline: bool = False


def _date(raw) -> str:
    from .mammo_ris_inject import normalize_ris_date
    return normalize_ris_date(raw)


def verify(resp: dict) -> Reading:
    """Strictly turn one read_worklist_row reply into a Target, or say why not."""
    if not isinstance(resp, dict) or not resp.get("ok"):
        code = str((resp or {}).get("error") or "BRIDGE_NOT_RUNNING") if isinstance(resp, dict) else "BRIDGE_NOT_RUNNING"
        return Reading(False, error=code, message="RIS 未連線，可離線編輯，不會寫入 RIS。", offline=True)
    if not resp.get("panelFound") or not resp.get("rowFound"):
        return Reading(False, error="NO_ROW", message="RIS 尚未開啟檢單。")
    visible_pid = str(resp.get("visiblePatientId") or "")
    visible_acc = str(resp.get("visibleAccessionNo") or "")
    row_pid = str(resp.get("patientId") or "")
    exam = _date(resp.get("examDate"))
    if visible_pid != visible_pid.strip() or visible_acc != visible_acc.strip() or row_pid != row_pid.strip():
        return Reading(False, error="UNCLEAR", message="RIS 欄位含多餘空白，無法唯一確認，已停止。")
    if not visible_pid or not visible_acc or not row_pid or not exam:
        return Reading(False, error="INCOMPLETE", message="RIS 畫面或檢單缺少病歷號、檢單號或攝影日，已停止。")
    if visible_pid != row_pid:
        return Reading(False, error="PID_MISMATCH", message="RIS 畫面與檢單的病歷號不一致，已停止。")
    target = Target(visible_pid, visible_acc, exam)
    # Agent v12 and later also report the raw row accessions (rowAccessNo is an
    # older alias of rawAccessNo). Every one that is present, and the resolved
    # one, must name this order exactly.
    row_accs = [str(resp.get("accessionNo") or "")]
    row_accs += [str(resp[k]) for k in ("rawAccessNo", "rowAccessNo", "imageAccessNo") if str(resp.get(k) or "")]
    pacs = target.acc + PACS_SUFFIX
    if not all(a in (target.acc, pacs) for a in row_accs):
        return Reading(False, error="ACC_MISMATCH", message="RIS 畫面與檢單的檢單號無法唯一對應，已停止。")
    if pacs in row_accs:
        target = replace(target, image=pacs)
    try:
        target.case, target.alias
    except ValueError:
        return Reading(False, error="INVALID", message="RIS 病歷號或檢單號格式無法核對，已停止。")
    return Reading(True, target)


def same(target: Target, pid: str, acc: str, exam: str) -> bool:
    """Exact comparison with a stored case (RIS export): the screen's accession, or its proven PACS form."""
    return target.pid == pid and target.names(acc) and target.exam == exam


def match(records, target: Target):
    """(record, reason). Exactly one local record, or none; never a guess."""
    # `other_exams`: the same order was imported again with another day, see prior_review.save_batch
    if any(r.pid == target.pid and target.names(r.acc) and {r.exam, *r.other_exams} != {target.exam} for r in records):
        return None, DAY_CLASH
    hits = [r for r in records if same(target, r.pid, r.acc, r.exam)]
    if len(hits) > 1:
        return None, "本機有多筆相同檢查，無法唯一確認，已停止。"
    return (hits[0] if hits else None), ""


def unproven(records, target: Target) -> bool:
    """A local record carries this accession plus the PACS suffix, but RIS never paired the two."""
    return not target.image and any(
        (r.pid, r.acc, r.exam) == (target.pid, target.acc + PACS_SUFFIX, target.exam) for r in records)


def _identical(a: Reading | None, b: Reading | None) -> bool:
    """Equal, including the PACS accession that Target leaves out of its own comparison."""
    return a == b and (a is None or a.target is None or a.target.image == b.target.image)


class Follower:
    """Poll the RIS row once per tick, one request at a time.

    A target is reported only after two consecutive identical readings. Late
    replies carry the sequence number of their request and are dropped when a
    newer state was already delivered.
    """

    def __init__(self, read: Callable[[], dict], deliver: Callable[[Reading], None],
                 run: Callable[[Callable[[], None]], None] | None = None,
                 post: Callable[[Callable[[], None]], None] | None = None):
        self.read = read
        self.deliver = deliver
        self.run = run or (lambda job: threading.Thread(target=job, daemon=True).start())
        self.post = post or (lambda job: job())
        self.busy = False
        self.seq = 0
        self.last: Reading | None = None
        self.stable: Reading | None = None

    def tick(self) -> bool:
        """Start one read unless one is already in flight. Returns whether it started."""
        if self.busy:
            return False
        self.busy = True
        self.seq += 1
        seq = self.seq

        def job():
            try:
                reading = verify(self.read())
            except Exception:
                reading = Reading(False, error="BRIDGE_NOT_RUNNING",
                                  message="RIS 未連線，可離線編輯，不會寫入 RIS。", offline=True)
            self.post(lambda: self._done(seq, reading))

        self.run(job)
        return True

    def _done(self, seq: int, reading: Reading) -> None:
        self.busy = False
        if seq != self.seq:
            return
        previous, self.last = self.last, reading
        if not _identical(reading, previous):
            return  # needs a second identical reading
        if not _identical(reading, self.stable):
            self.stable = reading
            self.deliver(reading)

    def reset(self) -> None:
        """Forget readings. A request still in flight is dropped when it returns."""
        self.seq += 1
        self.last = self.stable = None
