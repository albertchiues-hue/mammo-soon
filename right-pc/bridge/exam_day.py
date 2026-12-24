"""One exam day per order in the shared folder.

Every record of an order (prior revision, draft, RIS receipt, physician progress) names the exam day
it was made for and can only be read under it, and the day's list names it once more. When RIS
corrects the day, one computer may change the list while another one, with an older screen, publishes
a record for the old day. Both would succeed: they write different files.

So both first have to create the next revision of the same file, which only one of them can:

* ms-exam-<key>-<rev>.json   the exam day that counts for this order from now on. `final` once a
                             record is about to be published for it: from then on the program does
                             not change it any more.

There is no lock that a crashed program could leave behind, and nothing depends on a directory
listing being up to date, which Windows may keep for some seconds: creating a name that exists fails
on the server. An order without this file is judged by its records and, if it has none, by the newest
list that has it.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass

from . import prior_sync as sync

FILE = re.compile(r"ms-exam-([0-9a-f]{64})-([0-9]{8})\.json")
SCHEMA = 1
LIMIT = 4096
LISTS = 60   # the newest lists to look through; reviews wait 14 days at most on an assistant's computer
ATTEMPTS = 5


class ExamChanged(sync.Conflict):
    """Another exam day counts for this order in the shared folder."""


@dataclass(frozen=True)
class Claim:
    case: sync.Case
    revision: int
    final: bool


@dataclass(frozen=True)
class ExamDay:
    exam: str    # "" when there are records but none of them can be read
    final: bool  # there are records for it, or one is just being published


@dataclass(frozen=True)
class Moved:
    """An order that has another exam day in the shared folder than on this computer."""
    exam: str
    final: bool
    snapshot: sync.Snapshot | None  # the published prior studies, read under their own exam day


def _path(folder, key, revision):
    return folder / f"ms-exam-{key}-{revision:08}.json"


def _encode(claim: Claim) -> bytes:
    return json.dumps({"schema": SCHEMA, "kind": "exam", "case": asdict(claim.case), "revision": claim.revision,
                       "final": claim.final}, sort_keys=True, separators=(",", ":")).encode()


def _read(folder, key, revision) -> Claim:
    from . import handoff_store as store

    data = store._read_file(_path(folder, key, revision), LIMIT)
    try:
        doc = json.loads(data)
        claim = Claim(sync.Case(key, doc["case"]["exam"]), revision, doc["final"])
        if type(claim.final) is not bool or _encode(claim) != data:
            raise ValueError
        return claim
    except (ValueError, TypeError, KeyError, RecursionError):
        raise ValueError("檢查日期紀錄損壞，已停止載入，請核對資料夾。") from None


def _recorded(folder, key, known) -> ExamDay | None:
    """The exam day the records of this order were made for; None when it has none."""
    from . import handoff_store as store

    exists = False
    if key in known.priors:
        exists = True
        try:
            return ExamDay(sync._read_version(folder, key, known.priors[key]).case.exam, True)
        except ValueError:
            pass
    for kind in store.KIND_TYPES:
        revision = known.revision(kind, key)
        if not revision:
            continue
        exists = True
        try:
            data = store._read_file(store._path(folder, kind, key, revision), store.LIMIT)
            return ExamDay(store._decode(kind, data, key, revision, None).case.exam, True)
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            pass
    return ExamDay("", True) if exists else None


def _listed(folder, known, wanted: set[str]) -> dict[str, str]:
    """Exam day by order, from the newest list that has it."""
    from . import handoff_store as store

    out: dict[str, str] = {}
    for name in sorted(known.lists, reverse=True)[:LISTS]:
        if wanted <= out.keys():
            break
        try:
            work = store.read_list(folder, name, known)
        except ValueError:
            # An old damaged list must not stop today's work. Corrections do not depend on lists
            logging.getLogger(__name__).warning("daily list index (ms-list) %s not readable", name)
            continue
        for entry in work.entries:
            if entry.key in wanted:
                out.setdefault(entry.key, entry.exam)
    return out


def known_days(folder, keys, known=None) -> dict[str, ExamDay]:
    """The exam day that counts for each of these orders. Orders nobody knows yet are left out."""
    from . import handoff_store as store

    known = known or store.listing(folder)
    out: dict[str, ExamDay] = {}
    rest = set()
    for key in keys:
        try:
            claim = _read(folder, key, known.exams[key]) if key in known.exams else None
        except ValueError:
            out[key] = ExamDay("", True)
            continue
        if claim and claim.final:
            out[key] = ExamDay(claim.case.exam, True)
        elif found := _recorded(folder, key, known):
            out[key] = found
        elif claim:
            out[key] = ExamDay(claim.case.exam, False)
        else:
            rest.add(key)
    if rest:
        out.update((key, ExamDay(exam, False)) for key, exam in _listed(folder, known, rest).items())
    return out


def hold(folder, case: sync.Case) -> None:
    """Call right before a record is published for `case`: fixes its exam day. Raises ExamChanged when
    another one counts by now, for example because the screen is older than a correction."""
    from . import handoff_store as store

    known = store.listing(folder)
    revision = known.exams.get(case.key, 0)
    claim = _read(folder, case.key, revision) if revision else None
    day = known_days(folder, [case.key], known).get(case.key)
    for _ in range(ATTEMPTS):
        if day and not day.exam:
            raise ValueError("這筆檢單在共用資料夾的紀錄無法讀取，未發布，請核對資料夾。")
        if day and day.exam != case.exam:
            raise ExamChanged(
                f"共用資料夾中這筆檢單的檢查日期為 {day.exam}，與畫面上的 {case.exam} 不同，未發布。"
                "請重新整理，並核對 RIS 的檢查日期。")
        if claim and claim.final:
            return
        revision += 1
        try:
            sync._publish(_path(folder, case.key, revision), _encode(Claim(case, revision, True)))
            return
        except FileExistsError:
            claim = _read(folder, case.key, revision)
            day = ExamDay(claim.case.exam, claim.final)
    raise sync.Conflict("這筆檢單的檢查日期同時被更新，請重新整理並核對。")


def correct(folder, key: str, seen: str, exam: str) -> None:
    """Let `exam` count for an order that has no records yet, if `seen` still does. Otherwise nothing
    happens; what counts afterwards tells known_days()."""
    from . import handoff_store as store

    known = store.listing(folder)
    if known_days(folder, [key], known).get(key) != ExamDay(seen, False):
        return
    revision = known.exams.get(key, 0) + 1
    try:
        sync._publish(_path(folder, key, revision), _encode(Claim(sync.Case(key, exam), revision, False)))
    except FileExistsError:
        pass  # somebody was faster: a record is being published, or the day was corrected again


def moved(folder, cases, fitting=()) -> dict[str, Moved]:
    """Which of these orders have another exam day in the shared folder. Not looked at: the ones in
    `fitting`, whose records have been read under the exam day given here."""
    from . import handoff_store as store

    rest = [case for case in cases if case.key not in fitting]
    if not rest:
        return {}
    known = store.listing(folder)
    days = known_days(folder, [case.key for case in rest], known)
    out = {}
    for case in rest:
        day = days.get(case.key)
        if not day or day.exam in ("", case.exam):
            continue
        snapshot = None
        if case.key in known.priors:
            try:
                snapshot = sync._read_version(folder, case.key, known.priors[case.key])
            except ValueError:
                continue  # damaged, which is another problem
        out[case.key] = Moved(day.exam, day.final, snapshot)
    return out
