"""File exchange for manually checked prior studies. No PACS/RIS dependency."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path

GRADES = ("", "0", "1", "2", "3", "4", "4A", "4B", "4C", "5", "6")
SOURCES = {"internal": "院內", "external": "院外", "unknown": "來源待核"}
REPORTS = {"reported": "有報告", "image_only": "僅影像", "unknown": "待核對"}
STATES = {"found": "有舊片", "none": "已查無舊片", "failed": "查詢失敗"}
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

    def __post_init__(self):
        if day(self.taken) != self.taken or self.source not in SOURCES or self.report not in REPORTS:
            raise ValueError("請確認舊片日期、來源和報告狀態。")
        if self.grade not in GRADES or (self.report != "reported" and self.grade):
            raise ValueError("只有確認有報告時才能填寫 BI-RADS。")


@dataclass(frozen=True)
class Result:
    state: str
    priors: tuple[Prior, ...] = ()

    def validate(self, case: Case) -> None:
        if self.state not in STATES or (self.state == "found") != bool(self.priors):
            raise ValueError("請確認查詢結果與舊片清單一致。")
        if len(self.priors) > 100 or len(set(self.priors)) != len(self.priors):
            raise ValueError("舊片重複或超過 100 筆。")
        if any(p.taken >= case.exam for p in self.priors):
            raise ValueError("舊片攝影日必須早於本次攝影日。")


@dataclass(frozen=True)
class Snapshot:
    case: Case
    revision: int = 0
    result: Result | None = None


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


def _path(folder: Path, case: Case, revision: int) -> Path:
    return folder / f"ms-prior-{case.key}-{revision:08}.json"


def _encode(snapshot: Snapshot) -> bytes:
    return json.dumps({"schema": 1, **asdict(snapshot)}, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode()


def read(folder: Path, case: Case) -> Snapshot:
    revision = index(folder).get(case.key)
    if revision is None:
        return Snapshot(case)
    path = _path(folder, case, revision)
    if not revision or path.is_symlink() or not path.is_file():
        raise ValueError("同步檔無效，請核對資料夾。")
    with path.open("rb") as stream:
        data = stream.read(LIMIT + 1)
    try:
        doc = json.loads(data)
        raw = doc["result"]
        result = Result(raw["state"], tuple(Prior(**p) for p in raw["priors"]))
        result.validate(case)
        snapshot = Snapshot(case, revision, result)
        # Reject wrong patient, exam day, version, extra or repeated fields,
        # and files that were not produced by this writer.
        if len(data) > LIMIT or _encode(snapshot) != data:
            raise ValueError
        return snapshot
    except (ValueError, TypeError, KeyError, RecursionError):
        raise ValueError("檔案損壞、版本或本次資料不符，已停止載入。") from None


def publish(folder: Path, base: Snapshot, result: Result) -> Snapshot:
    result.validate(base.case)
    if read(folder, base.case) != base:
        raise Conflict("已有更新，請重新載入並核對。")
    if result == base.result:
        return base
    snapshot = Snapshot(base.case, base.revision + 1, result)
    data = _encode(snapshot)
    if len(data) > LIMIT or snapshot.revision > 99999999:
        raise ValueError("資料超出上限，未發布。")
    try:
        _publish(_path(folder, base.case, snapshot.revision), data)
    except FileExistsError:
        raise Conflict("另一台電腦已更新，請重新載入並核對。") from None
    return snapshot
