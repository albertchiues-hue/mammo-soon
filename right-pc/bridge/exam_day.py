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

An order may have a second name, its PACS accession (handoff_store.link). That one has a key and a
registered day of its own. Once the two are linked, everything known about the order also counts for its
PACS name. The other way round nobody can tell from the order's key alone, so whoever knows the pair from
RIS asks about both, and linking registers the day under both names.

problems() is the only place that decides whether the exam day of an order can be trusted. Lists,
records, the review list, the progress window, the assistant's case, the automatic temp-save, the board,
the physician's lookup and the claim before writing into RIS all ask it, mostly through require().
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
LINKED = "檢單對照"
RECORDS = {"draft": "備稿", "ris": "RIS 暫存回執", "read": "判讀進度"}
_NOT_RECORDS = (REGISTERED, LISTED, IMPORTED, LINKED)
# What every screen says about it. No way to go on with another day, or to sign it again.
DAY_CLASH = "資料異常：同一張檢單號出現不同的檢查日期，已停止。請人工檢查 RIS 與匯入名單的檢查日期，勿繼續使用這筆資料。"


class ExamChanged(sync.Conflict):
    """Another exam day is known for this order. The text always starts with DAY_CLASH."""

    def __init__(self, details: str = ""):
        super().__init__(DAY_CLASH + details)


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
    nobody knows yet is fine. A PACS accession linked to an order answers for that order too."""
    from . import handoff_store as store

    cases = list(cases)
    if not cases:
        return {}
    known = known or store.listing(folder)
    days: dict[str, list[tuple[str, str]]] = {case.key: [] for case in cases}
    damaged: dict[str, list[str]] = {case.key: [] for case in cases}
    snapshots: dict[str, sync.Snapshot] = {}
    answers: dict[tuple[str, str], str | None] = {}  # an order and its PACS accession share files

    def look(key: str, name: str, where: str, read) -> None:
        """Note for `key` what the file `where` of the accession `name` says. None: damaged."""
        if (name, where) not in answers:
            try:
                answers[name, where] = read()
            except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
                answers[name, where] = None
        exam = answers[name, where]
        if exam is None:
            damaged[key].append(where)
        else:
            days[key].append((exam, where))

    def prior(name: str) -> str:
        snapshots[name] = sync._read_version(folder, name, known.priors[name])
        return snapshots[name].case.exam

    def record(name: str, kind: str, revision: int) -> str:
        data = store._read_file(store._path(folder, kind, name, revision), store.LIMIT)
        return store._decode(kind, data, name, revision, None).case.exam

    names = {key: [key] for key in days}
    for key in days:
        if key in known.links:
            try:
                target = store._read_link(folder, key)
            except ValueError:
                damaged[key].append(LINKED)
            else:
                days[key].append((target.exam, LINKED))
                names[key].append(target.key)
        for name in names[key]:
            if name in known.exams:
                look(key, name, REGISTERED, lambda: _read(folder, name, known.exams[name]))
            if name in known.priors:
                look(key, name, COMPLETED, lambda: prior(name))
            for kind, where in RECORDS.items():
                if revision := known.revision(kind, name):
                    look(key, name, where, lambda: record(name, kind, revision))
    wanted: dict[str, list[str]] = {}
    for key in days:
        for name in names[key]:
            wanted.setdefault(name, []).append(key)
    for name, exam in _listed(folder, known, wanted):
        for key in wanted[name]:
            days[key].append((exam, LISTED))

    out = {}
    for case in cases:
        # The same order twice in what is asked about counts against both
        others = {other.exam for other in cases if other.key == case.key} - {case.exam} if len(cases) > len(days) else ()
        found = (*days[case.key], *((exam, IMPORTED) for exam in sorted(others)))
        shown = next((snapshots[name] for name in names[case.key] if name in snapshots), None)
        problem = Problem(case.exam, found, tuple(damaged[case.key]), shown)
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


def require(folder, *cases: sync.Case | None, known=None, found: dict[str, Problem] | None = None) -> None:
    """Raise ExamChanged or Damaged when the exam day of one of these accessions cannot be trusted.

    An order and its PACS accession are asked about together; None is left out. `found` is the result
    of problems() for all of them, when somebody has it already."""
    cases = [case for case in cases if case is not None]
    found = problems(folder, cases, known) if found is None else found
    bad = [found[case.key] for case in cases if case.key in found]
    if bad:
        refuse(next((problem for problem in bad if problem.differs), bad[0]))


def refuse(problem: Problem) -> None:
    if problem.differs:
        raise ExamChanged(f"目前為 {problem.exam}；其他紀錄：{problem.sources()}。")
    raise Damaged(f"資料異常：這筆檢單在共用資料夾的紀錄{problem.sources()}，已停止，請人工檢查資料夾。")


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
            refuse(Problem(case.exam, ((exam, REGISTERED),)))


def hold(folder, *cases: sync.Case) -> None:
    """Call right before anything about these cases is written to the shared folder."""
    from . import handoff_store as store

    known = store.listing(folder)
    require(folder, *cases, known=known)
    for case in cases:
        register(folder, case, known)
