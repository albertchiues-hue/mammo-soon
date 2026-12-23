"""The MAMMO_SEARCH_V1 message: "show this patient's images on the left workstation".

One line of text, the same on the COM link and on the clipboard, and compatible with
tools/RisSearchSender.ps1 and tools/LocalSearchTrial.ps1:

    MAMMO_SEARCH_V1:<32 hex request id>|<UTC .NET ticks>|<patient id>|<image accession>|<yyyy-MM-dd>

The request id names one request, however often and by whichever route it is sent. The ticks also
order the requests: the right PC sends one at a time and never stamps two messages alike, so a
message with earlier ticks than one already seen is about an order RIS has left.
"""

from __future__ import annotations

import datetime
import re
import threading
import time
import uuid
from dataclasses import dataclass, field

SEARCH_PREFIX = "MAMMO_SEARCH_V1:"
_TICKS_PER_SECOND = 10_000_000
MAX_CLOCK_SKEW_TICKS = 10 * 60 * _TICKS_PER_SECOND
_UNIX_EPOCH_TICKS = 621_355_968_000_000_000  # DateTime(1970, 1, 1).Ticks

_RE_IDENTIFIER = re.compile(r"[A-Za-z0-9-]{1,40}")
_RE_REQUEST_ID = re.compile(r"[0-9a-f]{32}")
_RE_TICKS = re.compile(r"[0-9]{1,19}")
_RE_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


class PacketError(ValueError):
    """Text that claims to be a search message but must not be acted on."""


def utc_ticks() -> int:
    """C# DateTime.UtcNow.Ticks."""
    return _UNIX_EPOCH_TICKS + time.time_ns() // 100


_stamp_lock = threading.Lock()
_last_stamp = 0


def next_stamp() -> int:
    """utc_ticks(), but later than every earlier stamp also when the clock was set back a little.

    After a larger correction the clock is followed: the workstation refuses times that far off.
    """
    global _last_stamp
    with _stamp_lock:
        now = utc_ticks()
        _last_stamp = now if now > _last_stamp or _last_stamp - now > MAX_CLOCK_SKEW_TICKS else _last_stamp + 1
        return _last_stamp


def valid_identifier(value: object) -> bool:
    """Chart number or accession: 1-40 half-width letters, digits and hyphens."""
    return isinstance(value, str) and _RE_IDENTIFIER.fullmatch(value) is not None


def valid_study_date(value: object) -> bool:
    if not isinstance(value, str) or _RE_ISO_DATE.fullmatch(value) is None:
        return False
    try:
        return 1900 <= datetime.date.fromisoformat(value).year <= 2100
    except ValueError:
        return False


@dataclass(frozen=True)
class SearchRequest:
    request_id: str
    patient_id: str
    accession: str
    study_date: str
    # When the message it came in was stamped; says nothing about which request it is
    ticks: int = field(default=0, compare=False)

    @classmethod
    def create(cls, patient_id: str, accession: str, study_date: str) -> SearchRequest:
        return cls(uuid.uuid4().hex, patient_id, accession, study_date)


def encode_request(request: SearchRequest, ticks: int | None = None) -> str:
    """The message for `request`, stamped now. Re-encoding keeps the request id."""
    if not (
        _RE_REQUEST_ID.fullmatch(request.request_id)
        and valid_identifier(request.patient_id)
        and valid_identifier(request.accession)
        and valid_study_date(request.study_date)
    ):
        raise PacketError("病歷號、檢單號或攝影日期格式無效。")
    stamp = next_stamp() if ticks is None else int(ticks)
    return SEARCH_PREFIX + "|".join(
        (request.request_id, str(stamp), request.patient_id, request.accession, request.study_date)
    )


def request_id_of(text: object) -> str:
    """The request id of a search message, or "" for any other text."""
    if not isinstance(text, str) or not text.startswith(SEARCH_PREFIX):
        return ""
    rid = text[len(SEARCH_PREFIX):].split("|", 1)[0]
    return rid if _RE_REQUEST_ID.fullmatch(rid) else ""


def decode_request(text: str, now_ticks: int | None = None) -> SearchRequest:
    """Strictly parse a search message; raise PacketError for anything malformed or stale."""
    if not isinstance(text, str) or not text.startswith(SEARCH_PREFIX):
        raise PacketError("不是叫片訊息。")
    fields = text[len(SEARCH_PREFIX):].split("|")
    if len(fields) != 5 or _RE_REQUEST_ID.fullmatch(fields[0]) is None or _RE_TICKS.fullmatch(fields[1]) is None:
        raise PacketError("叫片訊息格式錯誤。")
    now = utc_ticks() if now_ticks is None else int(now_ticks)
    if abs(now - int(fields[1])) > MAX_CLOCK_SKEW_TICKS:
        raise PacketError("叫片訊息過期，或兩機時間相差超過 10 分鐘。")
    if not (valid_identifier(fields[2]) and valid_identifier(fields[3]) and valid_study_date(fields[4])):
        raise PacketError("叫片訊息的病歷號、檢單號或攝影日期格式無效。")
    return SearchRequest(fields[0], fields[2], fields[3], fields[4], int(fields[1]))
