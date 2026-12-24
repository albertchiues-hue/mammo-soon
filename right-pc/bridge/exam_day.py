"""One exam day per order, for good.

The same order of the same patient never has two exam days. When two turn up, one of the sources is
wrong and the program cannot know which. Such an order is a data anomaly: nothing is published for it,
it is shown as one, and a person has to look into it. There is no way to change the day from here.

Every record of an order (prior revision, draft, RIS receipt, physician progress) names the exam day it
was made for, and so does every day's list. They are different files, so two computers could each write
one for another day at the same moment, and both would succeed. That is why both first have to create
the same file, which only one of them can:

* ms-exam-<key>-00000001.json   the exam day of this order. Registered before the first list entry or
                                record is written, never changed afterwards. It does not say that any
                                record exists: writing that may still have failed.

There is no lock that a crashed program could leave behind, and nothing depends on a directory listing
being up to date, which Windows may keep for some seconds: creating a name that exists fails on the
server.

problems() is the only place that decides whether the exam day of an order can be trusted. Lists,
records, the review list, the progress window and the physician's lookup all ask it.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass
from functools import lru_cache

from . import prior_sync as sync

FILE = re.compile(r"ms-exam-([0-9a-f]{64})-([0-9]{8})\.json")
SCHEMA = 1
LIMIT = 4096
LISTS = 60   # the newest lists to look through; reviews wait 14 days at most on an assistant's computer

REGISTERED, LISTED, COMPLETED, IMPORTED = "日期登記", "名單", "舊片完成紀錄", "本機匯入紀錄"
RECORDS = {"draft": "備稿", "ris": "RIS 暫存回執", "read": "判讀進度"}
_NOT_RECORDS = (REGISTERED, LISTED, IMPORTED)


class ExamChanged(sync.Conflict):
    """Another exam day is known for this order."""


class Damaged(ValueError):
    """What is stored about this order cannot be read, so nobody knows its exam day."""


@dataclass(frozen=True)
class Problem:
    """Why the exam day of an order cannot be trusted."""
    exam: str                                  # the one that was asked about
    known: tuple[tuple[str, str], ...]         # (exam day, where) for everything that could be read
    damaged: tuple[str, ...] = ()              # where something could not be read
    snapshot: sync.Snapshot | None = None      # the published prior studies, under their own exam day

    @property
    def differs(self) -> bool:
        """False: nothing contradicts `exam`, but not everything could be read."""
        return any(day != self.exam for day, _ in self.known)

    @property
    def recorded(self) -> bool:
        """Something was published for the order, and not only its day registered or listed."""
        return any(where not in _NOT_RECORDS for _, where in self.known) or any(
            where not in _NOT_RECORDS for where in self.damaged)

    def sources(self) -> str:
        """The exam days and where they are from, the ones that differ first."""
        days: dict[str, list[str]] = {}
        for day, where in sorted(self.known, key=lambda item: item[0] == self.exam):
            if where not in days.setdefault(day, []):
                days[day].append(where)
        parts = [f"{day}（{'、'.join(where)}）" for day, where in days.items()]
        if self.damaged:
            parts.append(f"無法讀取：{'、'.join(dict.fromkeys(self.damaged))}")
        return "；".join(parts)


def _path(folder, key, revision=1):
    return folder / f"ms-exam-{key}-{revision:08}.json"


def _encode(case: sync.Case, revision: int = 1, final: bool = True) -> bytes:
    """`final` has no meaning any more: a registered day never changes."""
    return json.dumps({"schema": SCHEMA, "kind": "exam", "case": asdict(case), "revision": revision,
                       "final": final}, sort_keys=True, separators=(",", ":")).encode()


def _read(folder, key, revision=1) -> str:
    from . import handoff_store as store

    data = store._read_file(_path(folder, key, revision), LIMIT)
    try:
        case = sync.Case(key, json.loads(data)["case"]["exam"])
        if data not in (_encode(case, revision), _encode(case, revision, False)):
            raise ValueError
        return case.exam
    except (ValueError, TypeError, KeyError, RecursionError):
        raise Damaged("檢查日期登記損壞，已停止載入，請核對資料夾。") from None


def problems(folder, cases, known=None) -> dict[str, Problem]:
    """By case key, the orders among `cases` whose exam day cannot be trusted. Everything the shared
    folder has about an order has to name the exam day given here and has to be readable. An order that
    nobody knows yet is fine."""
    from . import handoff_store as store

    cases = list(cases)
    if not cases:
        return {}
    known = known or store.listing(folder)
    days: dict[str, list[tuple[str, str]]] = {case.key: [] for case in cases}
    damaged: dict[str, list[str]] = {case.key: [] for case in cases}
    snapshots: dict[str, sync.Snapshot] = {}

    def look(key: str, where: str, read) -> None:
        try:
            days[key].append((read(), where))
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            damaged[key].append(where)

    def prior(key: str) -> str:
        snapshots[key] = sync._read_version(folder, key, known.priors[key])
        return snapshots[key].case.exam

    def record(key: str, kind: str, revision: int) -> str:
        data = store._read_file(store._path(folder, kind, key, revision), store.LIMIT)
        return store._decode(kind, data, key, revision, None).case.exam

    for key in days:
        if key in known.exams:
            look(key, REGISTERED, lambda: _read(folder, key, known.exams[key]))
        if key in known.priors:
            look(key, COMPLETED, lambda: prior(key))
        for kind, where in RECORDS.items():
            if revision := known.revision(kind, key):
                look(key, where, lambda: record(key, kind, revision))
    for key, exam in _listed(folder, known, days):
        days[key].append((exam, LISTED))

    out = {}
    for case in cases:
        # The same order twice in what is asked about counts against both
        others = {other.exam for other in cases if other.key == case.key} - {case.exam} if len(cases) > len(days) else ()
        found = (*days[case.key], *((exam, IMPORTED) for exam in sorted(others)))
        problem = Problem(case.exam, found, tuple(damaged[case.key]), snapshots.get(case.key))
        if problem.differs or problem.damaged:
            out[case.key] = problem
    return out


def _listed(folder, known, wanted):
    """(case key, exam day) for every entry of the newest lists that is about one of these orders."""
    from . import handoff_store as store

    for name in sorted(known.lists, reverse=True)[:LISTS]:
        try:
            file = store._list_path(folder, name, known.lists[name]).stat()
            entries = _entries(folder, name, known.lists[name], file.st_size, file.st_mtime_ns)
        except ValueError:
            # Nobody can tell whom it was about, and an old damaged list must not stop today's work
            logging.getLogger(__name__).warning("daily list index (ms-list) %s not readable", name)
            continue
        for key, exam in entries:
            if key in wanted:
                yield key, exam


@lru_cache(maxsize=2 * LISTS)
def _entries(folder, name, revision, _size, _changed) -> tuple[tuple[str, str], ...]:
    """A list file never changes, and this is asked before every record that is published."""
    from . import handoff_store as store

    work = store.read_list(folder, name, store.Listing(lists={name: revision}))
    return tuple((entry.key, entry.exam) for entry in work.entries)


def require(folder, case: sync.Case, known=None) -> None:
    """Raise when the exam day of this order cannot be trusted."""
    if problem := problems(folder, [case], known).get(case.key):
        _refuse(problem)


def _refuse(problem: Problem) -> None:
    if problem.differs:
        raise ExamChanged(
            f"資料異常：這筆檢單的檢查日期不一致，未發布。畫面為 {problem.exam}，共用資料夾為 {problem.sources()}。"
            "同一檢單不會有不同檢查日期，請人工檢查 RIS 與匯入名單。")
    raise Damaged(f"資料異常：這筆檢單在共用資料夾的紀錄{problem.sources()}，未發布，請人工檢查資料夾。")


def register(folder, case: sync.Case, known=None) -> None:
    """Make `case.exam` the exam day of this order, or raise when it already has another one. `known`:
    a listing that `case` has been checked against with require()."""
    if known and case.key in known.exams:
        return
    try:
        sync._publish(_path(folder, case.key), _encode(case))
    except FileExistsError:
        exam = _read(folder, case.key)
        if exam != case.exam:
            _refuse(Problem(case.exam, ((exam, REGISTERED),)))


def hold(folder, case: sync.Case) -> None:
    """Call right before anything about `case` is written to the shared folder."""
    from . import handoff_store as store

    known = store.listing(folder)
    require(folder, case, known)
    register(folder, case, known)
