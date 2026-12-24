"""File exchange for manually checked prior studies. No PACS/RIS dependency."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path

GRADES = ("", "0", "1", "2", "3", "4", "4A", "4B", "4C", "5", "6")
EXTERNAL = "院外片"
CHOICES = (EXTERNAL, *(f"BI-RADS {g}" for g in GRADES if g))
SOURCES = {"internal": "院內", "external": "院外", "unknown": "來源待核"}
REPORTS = {"reported": "有報告", "image_only": "僅影像", "unknown": "待核對"}
STATES = {"found": "有舊片", "first": "首篩", "none": "無舊片", "failed": "查詢失敗"}
ASSISTANTS = ("莊玉涵", "高葆鈞")
SIDES = {"R": "右乳", "L": "左乳"}
SITES = {side + code: name + position
         for side, name in (("R", "右乳"), ("L", "左乳"))
         for code, position in (("UO", "外上"), ("UI", "內上"), ("LO", "外下"),
                                ("LI", "內下"), ("C", "中央"))}
FILE = re.compile(r"ms-prior-([0-9a-f]{64})-([0-9]{8})\.json")
LIMIT = 32768


class Conflict(ValueError):
    pass


def settings_path() -> Path:
    return Path(os.environ["LOCALAPPDATA"]) / "MammoSoonRisBridge" / "prior-folder.json"


def configured_folder() -> Path | None:
    try:
        raw = json.loads(settings_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(raw, str) or (raw and not Path(raw).is_absolute()):
        raise ValueError("同步設定無效，請重選資料夾。")
    return Path(raw) if raw else None


def configure(folder: Path | None) -> None:
    if folder is not None and not folder.is_absolute():
        raise ValueError("請選擇完整資料夾路徑。")
    target = settings_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    _publish(target, json.dumps(str(folder) if folder else "").encode(), replace=True)


def assistant() -> str:
    try:
        name = settings_path().with_name("prior-assistant.txt").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""
    return name if name in ASSISTANTS else ""


def remember(name: str) -> None:
    if name not in ASSISTANTS:
        raise ValueError("請選擇打字員。")
    target = settings_path().with_name("prior-assistant.txt")
    target.parent.mkdir(parents=True, exist_ok=True)
    _publish(target, name.encode(), replace=True)


def _publish(target: Path, data: bytes, *, replace: bool = False) -> None:
    # Same volume. On Windows (including SMB) rename fails if the name exists.
    # Use an exclusive link on POSIX, where rename would overwrite a peer.
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=".ms-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        if replace:
            os.replace(name, target)
        elif os.name == "nt":
            os.rename(name, target)
        else:
            os.link(name, target)
    finally:
        Path(name).unlink(missing_ok=True)


def day(value: str) -> str:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{8}", value):
        value = f"{value[:4]}-{value[4:6]}-{value[6:]}"
    try:
        if isinstance(value, str) and date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    raise ValueError("請輸入有效的西元日期 YYYY-MM-DD 或 YYYYMMDD。")


@dataclass(frozen=True)
class Case:
    key: str
    exam: str

    @classmethod
    def identify(cls, pid: str, accession: str, exam: str) -> Case:
        pid, accession = pid.strip(), accession.strip()
        if not re.fullmatch("[0-9]{4,16}", pid) or not pid.strip("0"):
            raise ValueError("請輸入完整病歷號，保留前導零。")
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._/-]{4,63}", accession):
            raise ValueError("請輸入完整本次檢查單號。")
        key = hashlib.sha256(f"mammo-prior-v1|{pid}|{accession}".encode()).hexdigest()
        return cls(key, day(exam))

    def __post_init__(self):
        if not re.fullmatch("[0-9a-f]{64}", self.key) or day(self.exam) != self.exam:
            raise ValueError("檢查識別資料無效。")


@dataclass(frozen=True)
class Prior:
    taken: str
    source: str
    report: str
    grade: str = ""

    @property
    def label(self):
        if self.report == "image_only" and self.source == "external":
            return EXTERNAL
        return f"BI-RADS {self.grade}" if self.grade else "待核對"

    @classmethod
    def from_label(cls, taken, label, source="unknown"):
        if label not in CHOICES:
            raise ValueError("請選擇舊片結果。")
        if label == EXTERNAL:
            return cls(taken, "external", "image_only")
        return cls(taken, source, "reported", label.removeprefix("BI-RADS "))

    def __post_init__(self):
        if day(self.taken) != self.taken or self.source not in SOURCES or self.report not in REPORTS:
            raise ValueError("請確認舊片日期、來源和報告狀態。")
        if self.grade not in GRADES or (self.report != "reported" and self.grade):
            raise ValueError("只有確認有報告時才能填寫 BI-RADS。")


@dataclass(frozen=True)
class Result:
    state: str
    priors: tuple[Prior, ...] = ()
    sites: tuple[str, ...] = ()  # Legacy surgical quadrants, never masses.
    masses: tuple[str, ...] = ()
    surgery: tuple[str, ...] = ()
    mastectomy: tuple[str, ...] = ()  # Explicit total mastectomy only, never inferred from surgery.

    @property
    def operated_sides(self):
        return self.surgery or tuple(side for side in SIDES if any(s.startswith(side) for s in self.sites))

    def validate(self, case: Case) -> None:
        if len(set(self.sites)) != len(self.sites) or any(s not in SITES for s in self.sites):
            raise ValueError("請確認手術位置。")
        if len(set(self.masses)) != len(self.masses) or any(s not in SITES for s in self.masses):
            raise ValueError("請確認腫塊位置。")
        if len(set(self.surgery)) != len(self.surgery) or any(s not in SIDES for s in self.surgery):
            raise ValueError("請確認手術側別。")
        if len(set(self.mastectomy)) != len(self.mastectomy) or any(s not in SIDES for s in self.mastectomy):
            raise ValueError("請確認全乳切除側別。")
        if self.state not in STATES or (self.state == "found") != bool(self.priors):
            raise ValueError("請確認查詢結果與舊片清單一致。")
        if len(self.priors) > 100 or len(set(self.priors)) != len(self.priors):
            raise ValueError("舊片重複或超過 100 筆。")
        if any(p.taken >= case.exam for p in self.priors):
            raise ValueError("舊片攝影日必須早於本次攝影日。")


@dataclass(frozen=True)
class Completion:
    assistant: str
    at: str

    def __post_init__(self):
        if (self.assistant not in ASSISTANTS or
                datetime.fromisoformat(self.at).isoformat(timespec="seconds") != self.at):
            raise ValueError("打字員或完成時間無效。")


@dataclass(frozen=True)
class Snapshot:
    case: Case
    revision: int = 0
    result: Result | None = None
    completion: Completion | None = None


def index(folder: Path) -> dict[str, int]:
    versions = {}
    # A missing or unreadable directory must never look like an empty folder.
    with os.scandir(folder) as entries:
        for entry in entries:
            match = FILE.fullmatch(entry.name)
            if match:
                key, rev = match.groups()
                versions[key] = max(versions.get(key, 0), int(rev))
    return versions


def _path(folder: Path, key: str, revision: int) -> Path:
    return folder / f"ms-prior-{key}-{revision:08}.json"


def _encode(snapshot: Snapshot) -> bytes:
    doc = {"schema": 4, **asdict(snapshot)}
    if not snapshot.result.mastectomy:
        doc["schema"] = 3
        del doc["result"]["mastectomy"]
    if doc["schema"] == 3 and not (snapshot.result.masses or snapshot.result.surgery):
        doc["schema"] = 2
        del doc["result"]["masses"], doc["result"]["surgery"]
    if doc["schema"] == 2 and not snapshot.completion and not snapshot.result.sites and snapshot.result.state != "first":
        doc["schema"] = 1
        del doc["completion"], doc["result"]["sites"]
    return json.dumps(doc, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode()


def read(folder: Path, case: Case) -> Snapshot:
    revision = index(folder).get(case.key)
    if revision is None:
        return Snapshot(case)
    return _read_version(folder, case.key, revision, case)


def _read_version(folder: Path, key: str, revision: int, expected: Case | None = None) -> Snapshot:
    path = _path(folder, key, revision)
    if not revision or path.is_symlink() or not path.is_file():
        raise ValueError("同步檔無效，請核對資料夾。")
    with path.open("rb") as stream:
        data = stream.read(LIMIT + 1)
    try:
        doc = json.loads(data)
        case = expected or Case(key, doc["case"]["exam"])
        raw = doc["result"]
        result = Result(raw["state"], tuple(Prior(**p) for p in raw["priors"]),
                        tuple(raw.get("sites", ())), tuple(raw.get("masses", ())),
                        tuple(raw.get("surgery", ())), tuple(raw.get("mastectomy", ())))
        result.validate(case)
        completion = Completion(**doc["completion"]) if doc.get("completion") else None
        snapshot = Snapshot(case, revision, result, completion)
        # Reject wrong patient, exam day, version, extra or repeated fields,
        # and files that were not produced by this writer.
        if len(data) > LIMIT or _encode(snapshot) != data:
            raise ValueError
        return snapshot
    except (ValueError, TypeError, KeyError, RecursionError, AttributeError):
        raise ValueError("檔案損壞、版本或本次資料不符，已停止載入。") from None


def scan(folder: Path, cases: list[Case] | None = None) -> tuple[dict[str, Snapshot], set[str]]:
    """One directory listing. Never treat an invalid latest revision as pending."""
    versions = index(folder)
    expected = {case.key: case for case in cases or ()}
    snapshots, errors = {}, set()
    for key, revision in versions.items():
        if cases is not None and key not in expected:
            continue
        try:
            snapshots[key] = _read_version(folder, key, revision, expected.get(key))
        except (ValueError, OSError):
            errors.add(key)
    return snapshots, errors


def publish(folder: Path, base: Snapshot, result: Result, *, assistant: str = "") -> Snapshot:
    from . import exam_day
    from . import handoff_store as store

    result.validate(base.case)
    known = store.listing(folder)
    exam_day.require(folder, base.case, known=known)  # also when nothing would change: that is no success either
    if read(folder, base.case) != base:
        raise Conflict("已有更新，請重新載入並核對。")
    completion = base.completion
    if assistant:
        if assistant not in ASSISTANTS or result.state == "failed":
            raise ValueError("請確認打字員及查詢結果。")
        completion = completion or Completion(assistant, datetime.now().isoformat(timespec="seconds"))
    if result == base.result and completion == base.completion:
        return base
    snapshot = Snapshot(base.case, base.revision + 1, result, completion)
    data = _encode(snapshot)
    if len(data) > LIMIT or snapshot.revision > 99999999:
        raise ValueError("資料超出上限，未發布。")
    exam_day.register(folder, base.case, known)
    try:
        _publish(_path(folder, base.case.key, snapshot.revision), data)
    except FileExistsError:
        raise Conflict("另一台電腦已更新，請重新載入並核對。") from None
    return snapshot
