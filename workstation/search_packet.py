"""The MAMMO_SEARCH_V1 message: "show this patient's images on the left workstation".

One line of text, the same on the COM link and on the clipboard, and compatible with
tools/RisSearchSender.ps1 and tools/LocalSearchTrial.ps1:

    MAMMO_SEARCH_V1:<32 hex request id>|<UTC .NET ticks>|<patient id>|<image accession>|<yyyy-MM-dd>

The request id names one request, however often and by whichever route it is sent. Ids made here are
UUIDs of version 8 (the version for one's own layout) that also say which run of the right-PC app
sent the request and the how manieth it is:

    <12 hex sender><8><000><8><15 hex number>

Requests of one sender are ordered by that number, which a retry keeps, so neither a renewed time nor
a corrected clock changes the order. Other programs send random ids; those are ordered by the ticks.
"""

from __future__ import annotations

import datetime
import itertools
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import NamedTuple

SEARCH_PREFIX = "MAMMO_SEARCH_V1:"
_TICKS_PER_SECOND = 10_000_000
# The clocks of the two computers may differ by almost ten minutes and cannot be set. A workstation that does
# not know by how much takes the difference for less than this; one that knows does not need a limit
MAX_CLOCK_SKEW_S = 15 * 60
# Both computers go by these. A workstation starts no search for a message older than REQUEST_TTL_S and does
# not click on the patient once it is older than OPEN_TTL_S, wherever the message waited meanwhile
REQUEST_TTL_S = 60.0
OPEN_TTL_S = 90.0
# The longest delay that a difference between the clocks can hide from a workstation that does not know it: the
# stamp looks MAX_CLOCK_SKEW_S + REQUEST_TTL_S old at most, and the clocks may differ the other way round
LONGEST_HIDDEN_DELAY_S = 2.0 * MAX_CLOCK_SKEW_S + REQUEST_TTL_S
# How old a message is the workstation knows from its own clock and from the right PC's, see SearchReceiver,
# but not always: without COM a shared clipboard may deliver the very first message late, and nothing tells.
# The last seconds are for the double click and for loading the images
LATEST_OPEN_S = LONGEST_HIDDEN_DELAY_S + OPEN_TTL_S + 10.0
_UNIX_EPOCH_TICKS = 621_355_968_000_000_000  # DateTime(1970, 1, 1).Ticks

_RE_IDENTIFIER = re.compile(r"[A-Za-z0-9-]{1,40}")
_RE_REQUEST_ID = re.compile(r"[0-9a-f]{32}")
_RE_ORDERED_ID = re.compile(r"([0-9a-f]{12})80008([0-9a-f]{15})")
_RE_SENDER = re.compile(r"[0-9a-f]{12}")
_RE_TICKS = re.compile(r"[0-9]{1,19}")
_RE_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


class PacketError(ValueError):
    """Text that claims to be a search message but must not be acted on."""


def may_still_open(age_s: float) -> bool:
    """Can a workstation still open the images of a message that was sent this long ago?"""
    return age_s <= LATEST_OPEN_S


def utc_ticks() -> int:
    """C# DateTime.UtcNow.Ticks."""
    return _UNIX_EPOCH_TICKS + time.time_ns() // 100


_SENDER = uuid.uuid4().hex[:12]  # this run of the program
_numbers = itertools.count(1)


class Origin(NamedTuple):
    """Which run of the right-PC app made a request, and its place among the requests of that run."""

    sender: str
    number: int


def this_sender() -> str:
    """The name of this run of the program in its request ids."""
    return _SENDER


def valid_sender(value: object) -> bool:
    return isinstance(value, str) and _RE_SENDER.fullmatch(value) is not None


def new_request_id() -> str:
    return f"{_SENDER}80008{next(_numbers):015x}"


def origin_of(request_id: str) -> Origin | None:
    """None for the random id of another program."""
    match = _RE_ORDERED_ID.fullmatch(request_id)
    return Origin(match.group(1), int(match.group(2), 16)) if match else None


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
        return cls(new_request_id(), patient_id, accession, study_date)


def seconds(ticks: int) -> float:
    return ticks / _TICKS_PER_SECOND


def to_ticks(seconds_: float) -> int:
    return round(seconds_ * _TICKS_PER_SECOND)


def could_be_new(behind_s: float) -> bool:
    """Can a message whose stamp is this far behind our clock (negative: ahead of it) be new, when nobody
    knows by how much the clocks differ? No: it is certainly too old, or the clocks differ too much."""
    return -MAX_CLOCK_SKEW_S <= behind_s <= MAX_CLOCK_SKEW_S + REQUEST_TTL_S


def encode_request(request: SearchRequest, ticks: int | None = None) -> str:
    """The message for `request`, stamped now. Re-encoding keeps the request id.

    The stamp is the plain clock, the one that pongs tell the workstation too: it says how old the message
    is. The order of the requests is in their ids."""
    if not (
        _RE_REQUEST_ID.fullmatch(request.request_id)
        and valid_identifier(request.patient_id)
        and valid_identifier(request.accession)
        and valid_study_date(request.study_date)
    ):
        raise PacketError("病歷號、檢單號或攝影日期格式無效。")
    stamp = utc_ticks() if ticks is None else int(ticks)
    return SEARCH_PREFIX + "|".join(
        (request.request_id, str(stamp), request.patient_id, request.accession, request.study_date)
    )


def request_id_of(text: object) -> str:
    """The request id of a search message, or "" for any other text."""
    if not isinstance(text, str) or not text.startswith(SEARCH_PREFIX):
        return ""
    rid = text[len(SEARCH_PREFIX):].split("|", 1)[0]
    return rid if _RE_REQUEST_ID.fullmatch(rid) else ""


def decode_request(text: str) -> SearchRequest:
    """Strictly parse a search message; raise PacketError for anything malformed. Whether it is too old can
    only be told with the difference between the two clocks, see SearchReceiver."""
    if not isinstance(text, str) or not text.startswith(SEARCH_PREFIX):
        raise PacketError("不是叫片訊息。")
    fields = text[len(SEARCH_PREFIX):].split("|")
    if len(fields) != 5 or _RE_REQUEST_ID.fullmatch(fields[0]) is None or _RE_TICKS.fullmatch(fields[1]) is None:
        raise PacketError("叫片訊息格式錯誤。")
    if not (valid_identifier(fields[2]) and valid_identifier(fields[3]) and valid_study_date(fields[4])):
        raise PacketError("叫片訊息的病歷號、檢單號或攝影日期格式無效。")
    return SearchRequest(fields[0], fields[2], fields[3], fields[4], int(fields[1]))
