"""Zero-dependency pure-Win32 USB-to-USB serial bridge transport for Mammo Soon.

Protocol (NDJSON lines terminated by '\\n' at 115200 bps, 8N1). Reports go left to right and
search requests right to left over the same cable at the same time:

  Left -> Right ping:       {"mammo_serial": 1, "type": "ping", "listening": true|false, "session": "<hex>", "n": <int>}
  Right -> Left pong:       {"mammo_serial": 1, "type": "pong", "app": "MammoSoonRight", "n": <of the ping>,
                             "clock": <UTC .NET ticks>}
  Left -> Right payload:    {"mammo_serial": 1, "type": "payload", "id": "<id>", "n": <int>,
                             "payload": "MAMMO_HELPER_V1:..."}
  Right -> Left received:   {"mammo_serial": 1, "type": "payload_received", "id": "<id>", "n": <of the payload>}
  Right -> Left ack:        {"mammo_serial": 1, "type": "ack", "id": "<id>", "n": <of the payload>,
                             "status": "applied|mismatch|error", "risPid": "...", "message": "..."}
  Left -> Right query:      {"mammo_serial": 1, "type": "payload_query", "id": "<id>", "n": <int>}
  Right -> Left state:      {"mammo_serial": 1, "type": "payload_state", "id": "<id>", "n": <of the query>,
                             "status": "applied|mismatch|dropped|processing|unknown", "risPid": "..."}
  Right -> Left search:     {"mammo_serial": 1, "type": "search", "id": "<request id>", "n": <int>,
                             "packet": "MAMMO_SEARCH_V1:..."}
  Left -> Right search_ack: {"mammo_serial": 1, "type": "search_ack", "id": "<request id>", "n": <of the search>,
                             "session": "<hex>",
                             "status": "accepted|duplicate|cancelled|stale|busy|paused|disabled|invalid|error"}
  Right -> Left cancel:     {"mammo_serial": 1, "type": "search_cancel", "id": "<request id>"}
  Left -> Right cancel_ack: {"mammo_serial": 1, "type": "cancel_ack", "id": "<request id>", "session": "<hex>",
                             "status": "cancelled|not_received|unknown|opening|finished|disabled|error"}
  Either way ask:           {"mammo_serial": 1, "type": "ask", "what": "<feature>", "n": <int>, ...}
  Either way answer:        {"mammo_serial": 1, "type": "answer", "what": "<feature>", "n": <of the ask>, ...}
  Either way nack:          {"mammo_serial": 1, "type": "nack", "after": "<q of the last line that arrived whole>",
                             "from": "<stream>"}

"listening" is the workstation's offer to take searches. It is repeated as a heartbeat, so the
right PC stops using COM for searches soon after the workstation stops, closes or is unplugged.
"session" is new for every run of the workstation program, which remembers searches only that long:
"I never received it" says nothing when it comes from another session than the search was sent to.
A payload is answered twice: "payload_received" at once, and "ack" when RIS has been read and the findings are in
the form or not. That may take seconds. The id stays the same however often and by whichever route the same
findings are sent, and the right PC adds them once. What became of them after a "mismatch", or when the ack was
lost, the workstation asks with "payload_query".
"n" is new for every message, and an answer repeats it: a late answer to an earlier attempt must not pass for
the one to this attempt. "clock" lets the workstation tell how old a search is, however long it took to arrive.
Either side may be an older version: unknown fields and frame types are ignored, and missing ones accepted.

Versions after the first 1.4.23 also say in ping and pong who is there:

  ping and pong: "version", "proto" and "features", the names of what this side answers when asked, and "crc".
        "stream": new every time this side opens its port
  ping: "state": "off|ready|busy|paused", what automatic retrieval is doing. Only while the workstation program
        keeps the port open; "closing": true with the last one. "skew": its clock minus the right PC's, seconds
  pong: "sender", "upto" and "wanted": the running right-PC app, the number of the last search it has made, and
        the ids of those for the order RIS shows. An earlier search of this sender that is not among them has
        been called off, also when the cancel was lost. A later one is newer than this message

An "ask" goes only to a side that has named the feature, so an older one is never asked; what happens without an
answer is up to who asks. Asked by the right PC: "status", "screen", "stop". Asked by the workstation: "open",
"result", "case", "draft", "window". See com_answers.py on either side.
Once both sides have named "crc", each line ends with a "crc" of itself, and all but heartbeats have a "q", the
place of the line in what this side sends: its stream and a number. A damaged line is answered with "nack", and the
lines after "after" are sent again as they were. Whoever gets one twice takes it once.
A side that has opened its port anew does not know what it took before. Lines are therefore repeated only to the
stream they were sent to, and only while somebody waits for what becomes of them. A line that could not be written
whole is never repeated: whoever sent it has been told that it was not sent.
That is not enough by itself: a "nack" may be held up until the program that sent it has been started again, and the
other side only hears of that with the next ping or pong. Once a side has named "to", each line with a "q" therefore
also has a "to", the stream it is meant for, and whoever opened its port anew refuses what was meant for the last one.
"""

from __future__ import annotations

from collections import Counter, OrderedDict, deque
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import itertools
import json
import queue
import re
import secrets
import sys
import threading
import time
import uuid
from typing import Any, Callable, Iterator, Mapping

from workstation import __version__
from workstation.link_health import LinkStats, add_check, check
from workstation.schema import PAYLOAD_PREFIX, decode_payload_meta
from workstation.search_packet import request_id_of, seconds, utc_ticks

DEFAULT_BAUDRATE = 115200
MAX_LINE_BYTES = 262144
APP_RIGHT_ID = "MammoSoonRight"

# The workstation repeats its "listening" ping this often; the right PC believes it this long.
HEARTBEAT_S = 2.0
LISTENING_TTL_S = 3 * HEARTBEAT_S + 0.5
# How long an idle reader waits before looking at the port again
_RX_POLL_S = 0.008
# An older right PC says nothing before it is done, or gives up after 3 s, so silence means nothing before that
ACK_TIMEOUT_S = 4.5
# After "payload_received": RIS may be slow. The answer is asked for afterwards too, see follow_payload()
RESULT_TIMEOUT_S = 20.0
FOLLOW_EVERY_S = 1.5
FOLLOW_S = 600.0
# What an older right PC answers when its window may still apply the findings later
_OLD_RIGHT_GAVE_UP = "右機處理逾時"
# Searches the right PC can still call off on the port it used for them
_REMEMBERED_SEARCHES = 32
PROTO = 2
FEATURE_CRC = "crc"
FEATURE_TO = "to"
# Lines that are not sent again: the next one comes soon, or says the same
_NOT_REPEATED = frozenset({"ping", "pong", "nack"})
_REPEATS = 2  # of one damaged line
_REPEAT_WITHIN_S = 5.0
_KEPT_LINES = 32
_MAX_NACKS = 20  # within _REPEAT_WITHIN_S: on a dead line, two sides must not answer each other for ever

_RE_COM_PORT = re.compile(r"^COM(\d+)$", re.IGNORECASE)

_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x00000080
_PURGE_RXABORT = 0x0002
_PURGE_TXCLEAR = 0x0004
_PURGE_RXCLEAR = 0x0008
_INVALID_HANDLE = ctypes.c_void_p(-1).value


class _DCB(ctypes.Structure):
    _fields_ = [
        ("DCBlength", wintypes.DWORD),
        ("BaudRate", wintypes.DWORD),
        ("fFlags", wintypes.DWORD),
        ("wReserved", wintypes.WORD),
        ("XonLim", wintypes.WORD),
        ("XoffLim", wintypes.WORD),
        ("ByteSize", wintypes.BYTE),
        ("Parity", wintypes.BYTE),
        ("StopBits", wintypes.BYTE),
        ("XonChar", ctypes.c_char),
        ("XoffChar", ctypes.c_char),
        ("ErrorChar", ctypes.c_char),
        ("EofChar", ctypes.c_char),
        ("EvtChar", ctypes.c_char),
        ("wReserved1", wintypes.WORD),
    ]


class _COMMTIMEOUTS(ctypes.Structure):
    _fields_ = [
        ("ReadIntervalTimeout", wintypes.DWORD),
        ("ReadTotalTimeoutMultiplier", wintypes.DWORD),
        ("ReadTotalTimeoutConstant", wintypes.DWORD),
        ("WriteTotalTimeoutMultiplier", wintypes.DWORD),
        ("WriteTotalTimeoutConstant", wintypes.DWORD),
    ]


class _COMSTAT(ctypes.Structure):
    _fields_ = [
        ("fFlags", wintypes.DWORD),
        ("cbInQue", wintypes.DWORD),
        ("cbOutQue", wintypes.DWORD),
    ]


def normalize_port_setting(val: str | None) -> str:
    """Normalize port setting to 'auto' or uppercased 'COMx'."""
    s = str(val or "").strip()
    if not s or s.lower() == "auto":
        return "auto"
    m = _RE_COM_PORT.match(s)
    if m:
        return f"COM{int(m.group(1))}"
    return s.upper()


def list_serial_ports() -> list[str]:
    """List Windows COM ports from HKLM\\HARDWARE\\DEVICEMAP\\SERIALCOMM sorted by port number."""
    if sys.platform != "win32":
        return []
    try:
        import winreg

        ports: dict[int, str] = {}
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DEVICEMAP\SERIALCOMM") as key:
            idx = 0
            while True:
                try:
                    _name, value, _typ = winreg.EnumValue(key, idx)
                except OSError:
                    break
                idx += 1
                m = _RE_COM_PORT.match(str(value or "").strip())
                if m:
                    num = int(m.group(1))
                    ports[num] = f"COM{num}"
        return [ports[n] for n in sorted(ports)]
    except OSError:
        return []


def encode_frame(obj: dict[str, Any]) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def decode_frame(line: str | None) -> dict[str, Any] | None:
    if not line:
        return None
    s = line.strip()
    if not s.startswith("{"):
        return None
    try:
        data = json.loads(s)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _get_kernel32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    if getattr(k32, "_mammo_serial_init", False):
        return k32
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.SetupComm.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD]
    k32.SetupComm.restype = wintypes.BOOL
    k32.PurgeComm.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    k32.PurgeComm.restype = wintypes.BOOL
    k32.GetCommState.argtypes = [ctypes.c_void_p, ctypes.POINTER(_DCB)]
    k32.GetCommState.restype = wintypes.BOOL
    k32.SetCommState.argtypes = [ctypes.c_void_p, ctypes.POINTER(_DCB)]
    k32.SetCommState.restype = wintypes.BOOL
    k32.SetCommTimeouts.argtypes = [ctypes.c_void_p, ctypes.POINTER(_COMMTIMEOUTS)]
    k32.SetCommTimeouts.restype = wintypes.BOOL
    k32.ReadFile.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    k32.ReadFile.restype = wintypes.BOOL
    k32.WriteFile.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    k32.WriteFile.restype = wintypes.BOOL
    k32.ClearCommError.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(_COMSTAT),
    ]
    k32.ClearCommError.restype = wintypes.BOOL
    k32._mammo_serial_init = True
    return k32


class Win32SerialPort:
    """Synchronous Win32 COM port wrapper requiring zero third-party packages.

    Safe for one reading thread and any number of writing threads. Windows runs the calls on a
    synchronous handle one after another, so a ReadFile that waits for data would hold up every
    writer. The reader therefore only asks for bytes that have already arrived.
    """

    def __init__(self, port: str, baudrate: int = DEFAULT_BAUDRATE) -> None:
        if sys.platform != "win32":
            raise OSError("Win32SerialPort requires Windows")
        self.port = normalize_port_setting(port)
        self.baudrate = int(baudrate)
        self._k32 = _get_kernel32()
        self._rx_buf = bytearray()
        self.driver_errors = 0  # times the driver reported a framing, parity, overrun or overflow error
        self._io_lock = threading.Lock()
        dev_path = self.port if self.port.startswith("\\\\.\\") else f"\\\\.\\{self.port}"
        handle = self._k32.CreateFileW(
            dev_path,
            _GENERIC_READ | _GENERIC_WRITE,
            0,
            None,
            _OPEN_EXISTING,
            _FILE_ATTRIBUTE_NORMAL,
            None,
        )
        if not handle or handle == _INVALID_HANDLE:
            err = ctypes.get_last_error()
            raise ctypes.WinError(err, f"Cannot open serial port {self.port}")
        self._handle: int | None = int(handle)
        try:
            self._configure()
        except Exception:
            self.close()
            raise

    def _configure(self) -> None:
        self._k32.SetupComm(self._handle, 65536, 65536)
        dcb = _DCB()
        dcb.DCBlength = ctypes.sizeof(_DCB)
        if not self._k32.GetCommState(self._handle, ctypes.byref(dcb)):
            raise ctypes.WinError(ctypes.get_last_error())
        dcb.BaudRate = self.baudrate
        dcb.ByteSize = 8
        dcb.Parity = 0
        dcb.StopBits = 0
        # fBinary=1 (bit 0), fDtrControl=ENABLE (bit 4), fRtsControl=ENABLE (bit 12); no flow control
        dcb.fFlags = (1 << 0) | (1 << 4) | (1 << 12)
        if not self._k32.SetCommState(self._handle, ctypes.byref(dcb)):
            raise ctypes.WinError(ctypes.get_last_error())

        timeouts = _COMMTIMEOUTS(
            ReadIntervalTimeout=20,
            ReadTotalTimeoutMultiplier=0,
            ReadTotalTimeoutConstant=60,
            WriteTotalTimeoutMultiplier=0,
            WriteTotalTimeoutConstant=500,
        )
        if not self._k32.SetCommTimeouts(self._handle, ctypes.byref(timeouts)):
            raise ctypes.WinError(ctypes.get_last_error())
        self.purge()

    @property
    def is_open(self) -> bool:
        return self._handle is not None

    def purge(self) -> None:
        self._rx_buf.clear()
        if self._handle is not None:
            self._k32.PurgeComm(self._handle, _PURGE_RXCLEAR | _PURGE_TXCLEAR | _PURGE_RXABORT)

    def write_line(self, text: str) -> None:
        raw = (text.rstrip("\r\n") + "\n").encode("utf-8")
        written = wintypes.DWORD(0)
        offset = 0
        with self._io_lock:
            while offset < len(raw):
                if self._handle is None:
                    raise OSError("Serial port is closed")
                chunk = raw[offset:]
                buf = ctypes.create_string_buffer(chunk, len(chunk))
                if not self._k32.WriteFile(self._handle, buf, len(chunk), ctypes.byref(written), None):
                    raise ctypes.WinError(ctypes.get_last_error())
                if written.value == 0:
                    raise OSError("Serial write timed out")
                offset += int(written.value)

    def _read_available(self) -> bytes:
        """Bytes already received, without waiting for more."""
        errors = wintypes.DWORD(0)
        stat = _COMSTAT()
        with self._io_lock:
            if self._handle is None:
                raise OSError("Serial port is closed")
            if not self._k32.ClearCommError(self._handle, ctypes.byref(errors), ctypes.byref(stat)):
                raise ctypes.WinError(ctypes.get_last_error())
            if errors.value:
                self.driver_errors += 1
            waiting = min(int(stat.cbInQue), 4096)
            if waiting == 0:
                return b""
            buf = ctypes.create_string_buffer(waiting)
            got = wintypes.DWORD(0)
            if not self._k32.ReadFile(self._handle, buf, waiting, ctypes.byref(got), None):
                raise ctypes.WinError(ctypes.get_last_error())
            return buf.raw[: int(got.value)]

    def read_line(self, timeout_s: float = 0.25) -> str | None:
        deadline = time.monotonic() + max(0.01, float(timeout_s))
        while True:
            nl_idx = self._rx_buf.find(b"\n")
            if nl_idx >= 0:
                raw_line = bytes(self._rx_buf[:nl_idx])
                del self._rx_buf[: nl_idx + 1]
                return raw_line.decode("utf-8", errors="replace").rstrip("\r\n")

            data = self._read_available()
            if data:
                self._rx_buf.extend(data)
                if len(self._rx_buf) > MAX_LINE_BYTES:
                    self._rx_buf.clear()
                    raise ValueError("Serial frame exceeded maximum line size")
                continue
            if time.monotonic() >= deadline:
                return None
            time.sleep(_RX_POLL_S)

    def close(self) -> None:
        with self._io_lock:
            handle, self._handle = self._handle, None
            if handle is not None:
                try:
                    self._k32.CloseHandle(handle)
                except Exception:
                    pass

    def __enter__(self) -> Win32SerialPort:
        return self

    def __exit__(self, *_args) -> None:
        self.close()


@dataclass
class SerialSendResult:
    ok: bool
    # "applied", "mismatch", "error", "pong"
    # "offline"           never sent
    # "unconfirmed"       sent, but nobody knows whether it arrived
    # "pending"           it arrived; the outcome is not known yet
    # "previous_applied", "previous_unknown"   not sent, see send_payload()
    # Only from follow_payload(): "dropped", "processing", "unknown"
    status: str
    port: str = ""
    ris_pid: str = ""
    message: str = ""
    error: str = ""
    fallback_needed: bool = False


_message_numbers = itertools.count(1)


def _answers(msg: dict[str, Any], number: int) -> bool:
    """Is this the answer to the message with this "n", as far as its sender tells?"""
    return msg.get("n", number) == number


# Answers one kind of question. Runs on the reading thread, so it must not block; it may keep the second
# argument and call it later, once, from any thread
Answerer = Callable[[dict[str, Any], Callable[..., None]], None]


class _Waiter:
    def __init__(self, matches: Callable[[dict[str, Any]], bool], once: bool) -> None:
        self.matches = matches
        self.once = once
        self.full = False
        self.replies: queue.SimpleQueue[dict[str, Any] | None] = queue.SimpleQueue()  # None: the port is lost


@dataclass
class _SentLine:
    place: int
    text: str
    at: float
    repeats: int = 0


class SerialChannel:
    """One open COM port shared by a process: any thread may send, exactly one thread reads.

    The reading thread iterates over lines(), takes the message of each with accept() and hands it to
    offer_reply(), which wakes the thread waiting for it in request(). Traffic in both directions can
    therefore overlap without anyone opening the port twice or reading somebody else's reply.
    """

    def __init__(self, port: str, ser: Any, stats: LinkStats | None = None) -> None:
        self.port = port
        self.stats = stats if stats is not None else LinkStats()
        self._ser = ser
        self._write_lock = threading.Lock()  # also for what is kept for repeating, and for whom
        self._waiters_lock = threading.Lock()
        self._waiters: list[_Waiter] = []
        self._closed = threading.Event()
        self.greeted = False  # the program we look for has been heard here
        # Set once the other side has said that it understands "crc", "q" and "nack"
        self.peer_checks = False
        self._peer_stream = ""  # who the kept lines were sent to; "": it does not say, so nothing is kept
        self._peer_names_us = False  # it understands "to", and its own lines have one
        self._peer: tuple[Peer, float] | None = None  # who has answered here, and until when that counts
        self.stream = secrets.token_hex(3)  # of this open port: the places start again with every one
        self._places = itertools.count(1)
        self._sent_lines: deque[_SentLine] = deque(maxlen=_KEPT_LINES)
        # What has arrived of the other side's stream: all up to a place, and some after it. Reading thread only
        self._their_stream = ""
        self._whole_to = 0
        self._ahead: set[int] = set()
        self._nacks: deque[float] = deque(maxlen=_MAX_NACKS)

    @property
    def is_open(self) -> bool:
        return not self._closed.is_set()

    @property
    def peer(self) -> Peer | None:
        """The program at the other end of this very port, as it has answered lately, or None."""
        known = self._peer
        return known[0] if known is not None and self.is_open and time.monotonic() < known[1] else None

    def note_peer(self, peer: Peer) -> None:
        """What the other side has just said about itself. One that has opened its port anew may have taken
        the lines kept here before that, without knowing it any more: they are not for it."""
        with self._write_lock:
            if peer.stream != self._peer_stream:
                self._sent_lines.clear()
                self._peer_stream = peer.stream
            self.peer_checks = FEATURE_CRC in peer.features
            self._peer_names_us = FEATURE_TO in peer.features and peer.stream != ""
        self._peer = peer, time.monotonic() + LISTENING_TTL_S

    def send(self, frame: dict[str, Any]) -> int:
        """Returns the place of the line for withdraw(). After an exception the line did not go out whole,
        and it never will."""
        with self._write_lock:
            if self._closed.is_set():
                raise OSError("Serial port is closed")
            if not self.peer_checks:
                self._write(encode_frame(frame))
                return 0
            if frame.get("type") in _NOT_REPEATED:
                self._write(add_check(encode_frame(frame)))
                return 0
            place = next(self._places)
            meant_for = {"to": self._peer_stream} if self._peer_names_us else {}
            text = add_check(encode_frame({**frame, "q": f"{self.stream}.{place}", **meant_for}))
            self._write(text)
            if self._peer_stream:
                self._sent_lines.append(_SentLine(place, text, time.monotonic()))
            return place

    def _write(self, text: str) -> None:
        """Under the write lock. After a failure nobody knows how much of the line is on its way, so nothing
        may follow it here: the port has to be opened again, and the other side has to answer there."""
        try:
            self._ser.write_line(text)
        except Exception:
            self.close()
            raise

    def withdraw(self, place: int) -> None:
        """Nobody waits any more for what becomes of this line, so it is not sent again."""
        with self._write_lock:
            for sent in self._sent_lines:
                if sent.place == place:
                    self._sent_lines.remove(sent)
                    return

    # --- received lines; reading thread only ---
    def accept(self, line: str) -> dict[str, Any] | None:
        """The message in a received line; None when it is damaged, was here before, was meant for the program
        that had this port open before, or concerns only the lines themselves."""
        msg, whole = decode_frame(line), check(line)
        if msg is not None and whole is None and self.peer_checks and msg.get("type") not in ("ping", "pong"):
            whole = False  # it has lost its check value; only a restarted program sends without one
        if msg is None or whole is False:
            if line.strip():
                self.stats.count("bad_lines")
                if self.peer_checks:
                    self._ask_again()
            return None
        if msg.get("type") == "nack":
            self._send_again(str(msg.get("from") or ""), str(msg.get("after") or ""))
            return None
        if self._for_another(msg):
            self.stats.count("misaddressed_lines")
            return None
        if self._seen_before(str(msg.get("q") or "")):
            return None
        return msg

    def _for_another(self, msg: dict[str, Any]) -> bool:
        """Was this sent to whoever had the port open before us? Heartbeats are for everybody. Without a "to" it
        comes from an older version, unless the other side has said that it gives one."""
        if msg.get("type") in ("ping", "pong"):
            return False
        return msg["to"] != self.stream if "to" in msg else self._peer_names_us

    def _ask_again(self) -> None:
        now = time.monotonic()
        if len(self._nacks) == _MAX_NACKS and now - self._nacks[0] < _REPEAT_WITHIN_S:
            return
        self._nacks.append(now)
        self.stats.count("nacks")
        self.send({
            "mammo_serial": 1, "type": "nack", "after": f"{self._their_stream}.{self._whole_to}", "from": self.stream,
        })

    def _seen_before(self, q: str) -> bool:
        stream, _, place_text = q.partition(".")
        if not place_text.isdecimal():
            return False
        if stream != self._their_stream:
            self._their_stream, self._whole_to, self._ahead = stream, 0, set()
        place = int(place_text)
        if place <= self._whole_to or place in self._ahead:
            self.stats.count("repeated_lines")
            return True
        self._ahead.add(place)
        if len(self._ahead) > _KEPT_LINES:  # what is missing before these will not be sent any more
            self._whole_to = min(self._ahead) - 1
        while self._whole_to + 1 in self._ahead:
            self._whole_to += 1
            self._ahead.remove(self._whole_to)
        return False

    def _send_again(self, asker: str, after: str) -> None:
        """`asker`: the stream of the side that asks. It may not have had a whole line of ours yet; then all
        that is kept is for it."""
        stream, _, place_text = after.partition(".")
        place = int(place_text) if stream == self.stream and place_text.isdecimal() else 0
        oldest = time.monotonic() - _REPEAT_WITHIN_S
        with self._write_lock:
            if not asker or asker != self._peer_stream:
                return
            for sent in self._sent_lines:
                if sent.place > place and sent.at >= oldest and sent.repeats < _REPEATS and self.is_open:
                    sent.repeats += 1
                    self.stats.count("resent")
                    self._write(sent.text)

    # --- questions ---
    def ask(self, what: str, timeout_s: float, **fields: Any) -> dict[str, Any] | None:
        """Ask the other side, which has to have named `what` among its features. None: no answer."""
        number = next(_message_numbers)
        return self.request(
            {"mammo_serial": 1, "type": "ask", "what": what, "n": number, **fields},
            lambda m: m.get("type") == "answer" and m.get("what") == what and m.get("n") == number,
            timeout_s,
        )

    def serve(self, msg: dict[str, Any], answers: Mapping[str, Answerer]) -> None:
        """Answer an "ask" on the reading thread, or let `answers` do it later on another one."""
        what, number = str(msg.get("what") or ""), msg.get("n")

        def reply(**fields: Any) -> None:
            try:
                self.send({"mammo_serial": 1, "type": "answer", "what": what, "n": number, **fields})
            except Exception:
                pass  # unplugged meanwhile: whoever asked knows that there is no answer

        answerer = answers.get(what)
        if answerer is None:
            reply(status="unsupported")
            return
        try:
            answerer(msg, reply)
        except Exception:
            reply(status="error")

    def request(
        self, frame: dict[str, Any], matches: Callable[[dict[str, Any]], bool], timeout_s: float
    ) -> dict[str, Any] | None:
        """Send `frame` and wait for the reply that `matches`; None on timeout or a lost port."""
        with self.replies(matches, once=True) as replies:
            place = self.send(frame)
            try:
                return replies.get(timeout=max(0.0, timeout_s))
            except queue.Empty:
                if self.greeted:  # not while looking for the port
                    self.stats.count("timeouts")
                return None
            finally:
                self.withdraw(place)

    @contextmanager
    def replies(
        self, matches: Callable[[dict[str, Any]], bool], once: bool = False
    ) -> Iterator[queue.SimpleQueue[dict[str, Any] | None]]:
        """Collects every reply that `matches` meanwhile, and None when the port is lost."""
        waiter = _Waiter(matches, once)
        with self._waiters_lock:
            self._waiters.append(waiter)
        try:
            yield waiter.replies
        finally:
            with self._waiters_lock:
                self._waiters.remove(waiter)

    def offer_reply(self, msg: dict[str, Any]) -> bool:
        with self._waiters_lock:
            for waiter in self._waiters:
                if not (waiter.once and waiter.full) and waiter.matches(msg):
                    waiter.full = True
                    waiter.replies.put(msg)
                    return True
        return False

    def lines(self) -> Iterator[str]:
        """Received lines until the port is closed. Call from the one reading thread only."""
        while not self._closed.is_set():
            line = self._ser.read_line(0.25)
            if line is not None:
                yield line

    def close(self) -> None:
        self._closed.set()
        with self._waiters_lock:
            for waiter in self._waiters:
                waiter.replies.put(None)
        self.count_driver_errors()
        try:
            self._ser.close()
        except Exception:
            pass

    def count_driver_errors(self) -> None:
        """Add what the driver has reported since the last call."""
        found, self._ser.driver_errors = getattr(self._ser, "driver_errors", 0), 0
        self.stats.count("driver_errors", found)


@dataclass(frozen=True)
class Peer:
    """What the other side has said about itself with its latest ping or pong."""

    version: str = ""  # "" for an older version, which does not tell and knows no questions
    features: frozenset[str] = frozenset()
    state: str = ""  # of automatic retrieval on the workstation; "" when it does not keep the port open
    stream: str = ""  # of its open port; "" when it does not tell

    @classmethod
    def of(cls, msg: dict[str, Any]) -> Peer:
        features = msg.get("features")
        return cls(
            str(msg.get("version") or "")[:20],
            frozenset(f for f in features if isinstance(f, str)) if isinstance(features, list) else frozenset(),
            str(msg.get("state") or "")[:20],
            str(msg.get("stream") or "")[:20],
        )

    @property
    def old(self) -> bool:
        return not self.version


def _about_us(answers: Mapping[str, Answerer], channel: SerialChannel) -> dict[str, Any]:
    return {
        "version": __version__, "proto": PROTO, "features": [FEATURE_CRC, FEATURE_TO, *sorted(answers)],
        "stream": channel.stream,
    }


@dataclass(frozen=True)
class _Listener:
    """One period of taking searches; a restart or a different port makes a new one."""

    handle: Callable[[str], str]
    port_setting: str
    cancel: Callable[[str], str] | None = None


class _Keeper:
    """What one keeper thread is there for. It ends when it is stopped and pings at once when woken."""

    def __init__(self, port_setting: str) -> None:
        self.port_setting = port_setting
        self.stopped = False
        self._wake = threading.Event()

    def wake(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self.stopped = True
        self._wake.set()

    def wait(self, timeout_s: float) -> bool:
        """True when woken early."""
        woken = self._wake.wait(timeout_s)
        self._wake.clear()
        return woken


class WorkstationComLink:
    """The workstation's only user of the COM port: sends reports and takes RIS searches.

    While listening, and all the time after keep_connected(), a keeper thread holds the port open,
    finds the right PC again after a disconnect and repeats the heartbeat; reports reuse that open
    port. Otherwise the port is opened for each report and released once its outcome is known or
    nobody waits for it any more.

    An open port is not permission to search: only start_listening() makes the heartbeat say
    "listening", and a search that comes all the same is answered with "disabled".

    start_listening(), stop_listening(), keep_connected() and close() only signal the keeper thread,
    so the GUI thread never waits for the cable.
    """

    def __init__(
        self,
        *,
        baudrate: int = DEFAULT_BAUDRATE,
        port_factory: Callable[..., Any] = Win32SerialPort,
        port_lister: Callable[[], list[str]] = list_serial_ports,
        ping_timeout_s: float = 0.25,
        ack_timeout_s: float = ACK_TIMEOUT_S,
        result_timeout_s: float = RESULT_TIMEOUT_S,
        follow_every_s: float = FOLLOW_EVERY_S,
        follow_s: float = FOLLOW_S,
        heartbeat_s: float = HEARTBEAT_S,
        rescan_s: float = 2.0,
    ) -> None:
        self._baudrate = int(baudrate)
        self._port_factory = port_factory
        self._port_lister = port_lister
        self._ping_timeout_s = float(ping_timeout_s)
        self._ack_timeout_s = float(ack_timeout_s)
        self._result_timeout_s = float(result_timeout_s)
        self._follow_every_s = float(follow_every_s)
        self._follow_s = float(follow_s)
        self._heartbeat_s = float(heartbeat_s)
        self._rescan_s = float(rescan_s)

        # Held while opening or closing the port, never while waiting for what became of a report
        self._port_lock = threading.Lock()
        self._holds = 0  # reports that still need the open port
        # One ping at a time, so that what an earlier one has brought never replaces what a later one has
        self._ping_lock = threading.Lock()
        self._channel: SerialChannel | None = None
        self._reader: threading.Thread | None = None
        self._cached_port: str | None = None

        self._listener_lock = threading.Lock()
        self._listener: _Listener | None = None
        self._kept: str | None = None  # the port setting to stay connected with, also when not listening
        self._keeper: _Keeper | None = None
        self._closed = False
        self.stats = LinkStats()
        self._answers: dict[str, Answerer] = {}
        self.retrieval_state: Callable[[], str] = lambda: "off"  # told to the right PC while kept open
        self.session = uuid.uuid4().hex  # one link per run of the program, like the searches it remembers
        # Told with every pong: the right PC's clock in .NET ticks and how long the answer took at most
        self.on_right_clock: Callable[[int, float], None] | None = None
        # Told with every pong that says so: "sender", "upto" and "wanted", see the top of this file
        self.on_right_order: Callable[[str, int, list[str]], None] | None = None

    def answer(self, what: str, answerer: Answerer) -> None:
        """Answer this question of the right PC. Before the first connection."""
        self._answers[what] = answerer

    # --- port handling (callers hold _port_lock) ---
    def _candidate_ports(self, port_setting: str) -> list[str]:
        norm = normalize_port_setting(port_setting)
        if norm != "auto":
            return [norm]
        available = list(self._port_lister())
        if self._cached_port in available:
            return [self._cached_port] + [p for p in available if p != self._cached_port]
        return available

    def _open_channel(self, port: str) -> SerialChannel:
        current = self._channel
        if current is not None:
            if current.is_open and current.port == port:
                return current
            self._drop_channel()
        channel = SerialChannel(port, self._port_factory(port, baudrate=self._baudrate), self.stats)
        self._channel = channel
        self._reader = threading.Thread(
            target=self._read_loop, args=(channel,), daemon=True, name=f"MammoCom-{port}"
        )
        self._reader.start()
        return channel

    def _drop_channel(self) -> None:
        channel, self._channel = self._channel, None
        if channel is not None:
            channel.close()
            # Notices within one read poll; there must never be two readers on one port
            if self._reader is not None and self._reader is not threading.current_thread():
                self._reader.join(timeout=0.3)

    def _release_if_idle(self) -> None:
        if self._keeper is None and self._holds == 0:
            self._drop_channel()

    def _let_go(self) -> None:
        """Without the lock: the end of one of `_holds`."""
        with self._port_lock:
            self._holds -= 1
            self._release_if_idle()

    def _reach(self, port_setting: str) -> tuple[SerialChannel | None, str]:
        """The port where the right PC has just answered, or why there is none."""
        candidates = self._candidate_ports(port_setting)
        if not candidates:
            self._cached_port = None
            return None, "NO_PORTS"
        for port in candidates:
            channel = self._find_peer(port)
            if channel is not None:
                return channel, ""
        return None, "NO_PEER"

    def _find_peer(self, port: str) -> SerialChannel | None:
        """Open `port` and return it only if the right PC answers there."""
        try:
            channel = self._open_channel(port)
            # Where it was the last time, one lost answer is not enough to give up
            if self._ping(channel) or (port == self._cached_port and self._ping(channel)):
                self._cached_port = port
                if not channel.greeted:
                    channel.greeted = True
                    if self._keeper is not None and self.stats["connections"]:
                        self.stats.count("reconnects")
                    else:
                        self.stats.count("connections")
                    self.stats.event("connected")
                return channel
        except Exception:
            pass
        if port == self._cached_port:
            self._cached_port = None
        self._drop_channel()
        return None

    def _ping(self, channel: SerialChannel, listening: bool | None = None) -> bool:
        """Does the right PC answer this very ping? Only then does what it says about itself count. The answer to
        an earlier one may have been held up and be from before it was started again. An older version repeats no
        "n", so nobody can tell; its answer counts, but not its clock."""
        with self._ping_lock:
            return self._ping_once(channel, listening)

    def _ping_once(self, channel: SerialChannel, listening: bool | None) -> bool:
        offer = self._listener is not None if listening is None else listening
        number, asked = next(_message_numbers), time.monotonic()
        ping = {
            "mammo_serial": 1, "type": "ping", "listening": offer, "session": self.session, "n": number,
            **_about_us(self._answers, channel),
        }
        if self._keeper is not None:
            ping["state"] = self._state()
        if self.stats.skew_s is not None:
            ping["skew"] = round(self.stats.skew_s)
        reply = channel.request(
            ping,
            lambda m: m.get("type") == "pong" and m.get("app") == APP_RIGHT_ID and _answers(m, number),
            self._ping_timeout_s,
        )
        if reply is None:
            return False
        took = time.monotonic() - asked
        channel.note_peer(Peer.of(reply))
        if reply.get("n") == number:
            self.stats.answered(took)
            self._note_pong(reply, took)
        return True

    def _note_pong(self, pong: dict[str, Any], took: float) -> None:
        clock, tell = pong.get("clock"), self.on_right_clock
        if type(clock) is int and clock > 0:
            self.stats.skew_s = seconds(utc_ticks() - clock) - took / 2
            if tell is not None:
                tell(clock, took)
        sender, upto, wanted, order = pong.get("sender"), pong.get("upto"), pong.get("wanted"), self.on_right_order
        if order is not None and isinstance(sender, str) and type(upto) is int and isinstance(wanted, list):
            order(sender, upto, [rid for rid in wanted if isinstance(rid, str)])

    def _state(self) -> str:
        try:
            return str(self.retrieval_state())
        except Exception:
            return "off"

    # --- questions to the right PC ---
    @property
    def peer(self) -> Peer | None:
        """The right PC as it has answered lately on the port that is open now, or None. What was heard on
        another port, or before this one was opened again, does not count: something else may be there."""
        channel = self._channel
        return channel.peer if channel is not None else None

    @property
    def port(self) -> str:
        channel = self._channel
        return channel.port if channel is not None and channel.peer is not None else ""

    def knows(self, what: str) -> bool:
        """Is there a right PC now that can be asked this?"""
        peer = self.peer
        return peer is not None and what in peer.features

    def ask(self, what: str, timeout_s: float, **fields: Any) -> dict[str, Any] | None:
        """Ask the right PC over the port that is open. None when there is none, when the right PC is a
        version that does not know the question, or does not answer. Not for the GUI thread."""
        channel = self._channel  # looked at once: the one that is asked is the one that has answered
        peer = channel.peer if channel is not None else None
        if channel is None or peer is None or what not in peer.features:
            return None
        try:
            return channel.ask(what, timeout_s, **fields)
        except Exception:
            return None

    # --- the single reader ---
    def _read_loop(self, channel: SerialChannel) -> None:
        try:
            for line in channel.lines():
                msg = channel.accept(line)
                if msg is None:
                    continue
                if msg.get("type") == "ask":
                    channel.serve(msg, self._answers)
                elif msg.get("type") == "search":
                    self._answer_search(channel, msg)
                elif msg.get("type") == "search_cancel":
                    self._answer_cancel(channel, msg)
                else:
                    channel.offer_reply(msg)
        except Exception:
            pass
        finally:
            channel.close()

    def _answer_search(self, channel: SerialChannel, msg: dict[str, Any]) -> None:
        listener = self._listener
        if listener is None:
            status = "disabled"
        else:
            try:
                status = listener.handle(str(msg.get("packet") or ""))
            except Exception:
                status = "error"
        self.stats.event("search", msg.get("id"), status)
        self._answer(channel, "search_ack", str(msg.get("id") or ""), status, msg.get("n"))

    def _answer_cancel(self, channel: SerialChannel, msg: dict[str, Any]) -> None:
        listener, rid = self._listener, str(msg.get("id") or "")
        # Never "not_received" from here: that would say for certain that nothing was opened
        try:
            status = listener.cancel(rid) if listener is not None and listener.cancel is not None else "disabled"
        except Exception:
            status = "error"
        self.stats.event("search_cancel", rid, status)
        self._answer(channel, "cancel_ack", rid, status)

    def _answer(self, channel: SerialChannel, kind: str, rid: str, status: str, number: object = None) -> None:
        frame = {"mammo_serial": 1, "type": kind, "id": rid, "status": status, "session": self.session}
        channel.send(frame if number is None else {**frame, "n": number})

    # --- taking searches ---
    def start_listening(
        self,
        handle: Callable[[str], str],
        port_setting: str = "auto",
        cancel: Callable[[str], str] | None = None,
    ) -> None:
        """Take searches from the right PC. `handle(packet)` runs on the reading thread, must not
        block, and returns the search_ack status; so does `cancel(request_id)` for the cancel_ack."""
        listener = _Listener(handle, normalize_port_setting(port_setting), cancel)
        with self._listener_lock:
            if self._closed:
                return
            old = self._listener
            if old is not None and old.port_setting == listener.port_setting and old.handle == handle:
                return
            self._listener = listener
            self._keep()

    def stop_listening(self) -> None:
        with self._listener_lock:
            if self._listener is not None:
                self._listener = None
                self._keep()

    def keep_connected(self, port_setting: str | None) -> None:
        """Hold the port open as long as the program runs, whether or not searches are taken; None: only
        while listening or sending."""
        with self._listener_lock:
            self._kept = None if port_setting is None or self._closed else normalize_port_setting(port_setting)
            self._keep()

    def close(self) -> None:
        with self._listener_lock:
            self._closed = True
            self._kept = self._listener = None
            self._keep()

    def _keep(self) -> None:
        """Under the listener lock: one keeper for what is wanted now, and it says so at once."""
        wanted = self._listener.port_setting if self._listener is not None else self._kept
        keeper = self._keeper
        if keeper is not None:
            if keeper.port_setting == wanted:
                keeper.wake()
                return
            self._keeper = None
            keeper.stop()
        if wanted is not None:
            self._keeper = _Keeper(wanted)
            threading.Thread(
                target=self._keep_open, args=(self._keeper,), daemon=True, name="MammoComKeeper"
            ).start()

    @property
    def listening_port(self) -> str:
        """The port on which the right PC can currently reach us with a search, or ""."""
        channel = self._channel
        return channel.port if self._listener is not None and channel is not None and channel.is_open else ""

    def _keep_open(self, keeper: _Keeper) -> None:
        missed = 0
        rescan_s = self._rescan_s
        while not keeper.stopped:
            channel = self._channel
            wanted = keeper.port_setting
            if channel is None or not channel.is_open or wanted not in ("auto", channel.port):
                missed = 0
                if not self._discover(keeper):
                    # Opening an unused port can be slow (Bluetooth), so ask less and less often
                    woken = keeper.wait(rescan_s)
                    rescan_s = self._rescan_s if woken else min(rescan_s * 2, self._rescan_s * 8)
                    continue
                rescan_s = self._rescan_s
            keeper.wait(self._heartbeat_s)
            if keeper.stopped:
                break
            channel = self._channel
            if channel is None:
                continue
            channel.count_driver_errors()
            try:
                missed = 0 if self._ping(channel) else missed + 1
            except Exception:
                missed = 3
            if missed >= 3:
                self.stats.event("lost")
                with self._port_lock:
                    if self._channel is channel:
                        self._drop_channel()
        with self._port_lock:
            if self._keeper is None:
                if self._channel is not None:
                    try:
                        # Tell the right PC at once instead of letting the heartbeat run out
                        self._channel.send({"mammo_serial": 1, "type": "ping", "listening": False, "closing": True})
                    except Exception:
                        pass
                self._release_if_idle()

    def _discover(self, keeper: _Keeper) -> bool:
        with self._port_lock:
            try:
                ports = self._candidate_ports(keeper.port_setting)
            except Exception:
                ports = []
        for port in ports:
            if keeper.stopped:
                return False
            # Released between ports so that a report never waits for the whole scan
            with self._port_lock:
                if self._find_peer(port) is not None:
                    return True
        return False

    # --- sending reports ---
    def test_connection(self, port_setting: str = "auto") -> SerialSendResult:
        with self._port_lock:
            try:
                channel, error = self._reach(port_setting)
                if channel is not None:
                    return SerialSendResult(
                        ok=True, status="pong", port=channel.port, message=f"序列線連線正常（{channel.port}）"
                    )
                return SerialSendResult(
                    ok=False,
                    status="offline",
                    error=error,
                    message="未偵測到任何 USB 序列埠 (COM)" if error == "NO_PORTS" else "有偵測到 COM 埠但右機未回應",
                    fallback_needed=True,
                )
            finally:
                self._release_if_idle()

    def send_payload(
        self,
        payload: str,
        *,
        port_setting: str = "auto",
        previous: str = "",
        on_received: Callable[[], None] = lambda: None,
    ) -> SerialSendResult:
        """Send findings and wait for what becomes of them. Takes as long as the right PC does, so not for
        the GUI thread; `on_received` is called when they have arrived and the outcome is still open.

        The right PC is asked for a sign of life first. Only then are they sent, on that port alone, so
        "offline" is certain: they were not sent.

        `previous`: the id of other findings that these are to take the place of and that the right PC may
        have added. If it has, or cannot tell, nothing is sent ("previous_applied", "previous_unknown")."""
        meta = decode_payload_meta(payload) or {}
        req_id = str(meta.get("id") or f"s{int(time.monotonic() * 1000)}")
        with self._port_lock:
            channel, error = self._reach(port_setting)
            if channel is None:
                self._release_if_idle()
                return self._offline(error)
            self._holds += 1
        try:
            if previous:
                before = self._query(channel, previous)
                if before is None or before.status == "processing":
                    return SerialSendResult(False, "previous_unknown", channel.port)
                if before.ok:
                    return SerialSendResult(False, "previous_applied", channel.port, before.ris_pid)
            result = self._deliver(channel, req_id, payload, on_received)
            self.stats.event("payload", req_id, result.status)
            return result
        finally:
            self._let_go()

    def _deliver(
        self, channel: SerialChannel, req_id: str, payload: str, on_received: Callable[[], None]
    ) -> SerialSendResult:
        number, received = next(_message_numbers), False
        frame = {"mammo_serial": 1, "type": "payload", "id": req_id, "n": number, "payload": payload}

        def about_this(msg: dict[str, Any]) -> bool:
            return (
                msg.get("type") in ("ack", "payload_received")
                and str(msg.get("id") or req_id) == req_id
                and _answers(msg, number)
            )

        with channel.replies(about_this) as replies:
            try:
                place = channel.send(frame)
            except Exception as exc:
                # The end of the line is missing, so nobody takes it for a message, and it is not sent again
                return self._offline(str(exc))
            try:
                deadline = time.monotonic() + self._ack_timeout_s
                while True:
                    try:
                        msg = replies.get(timeout=max(0.0, deadline - time.monotonic()))
                    except queue.Empty:
                        break
                    if msg is None:
                        break
                    if msg.get("type") == "ack":
                        result = self._payload_result(channel.port, msg)
                        if result.status == "error" and not received and result.message == _OLD_RIGHT_GAVE_UP:
                            break
                        return result
                    if not received:
                        received = True
                        deadline = time.monotonic() + self._result_timeout_s
                        on_received()
            finally:
                # Before anybody asks what became of them: after "unknown" they must not arrive any more
                channel.withdraw(place)
        if received:
            return SerialSendResult(False, "pending", channel.port, message="右機已收到，尚未回覆結果", error="NO_RESULT")
        return SerialSendResult(False, "unconfirmed", channel.port, message="右機沒有回覆", error="ACK_TIMEOUT")

    @staticmethod
    def _offline(error: str) -> SerialSendResult:
        return SerialSendResult(
            ok=False,
            status="offline",
            error=error,
            message="未偵測到序列線" if error == "NO_PORTS" else "未偵測到右機序列線連線",
            fallback_needed=True,
        )

    def follow_payload(
        self, payload_id: str, on_state: Callable[[SerialSendResult], None], *, port_setting: str = "auto"
    ) -> Callable[[], None]:
        """Ask every now and then what became of findings sent earlier, until the right PC has added or
        dropped them, for FOLLOW_S at most. `on_state` is called on another thread with every answer; an
        older right PC gives none. Returns what stops it."""
        stop = threading.Event()
        threading.Thread(
            target=self._follow, args=(payload_id, on_state, port_setting, stop), daemon=True, name="MammoComFollow"
        ).start()
        return stop.set

    def _follow(
        self, payload_id: str, on_state: Callable[[SerialSendResult], None], port_setting: str, stop: threading.Event
    ) -> None:
        with self._port_lock:
            self._holds += 1
        try:
            until, wait = time.monotonic() + self._follow_s, self._follow_every_s
            while not stop.wait(wait) and not self._closed and time.monotonic() < until:
                try:
                    with self._port_lock:
                        channel, _ = self._reach(port_setting)
                    state = None if channel is None else self._query(channel, payload_id)
                except Exception:
                    state = None
                if stop.is_set():
                    return
                if state is None:
                    wait = min(wait * 2, self._follow_every_s * 8)  # opening an unused port can be slow
                    continue
                wait = self._follow_every_s
                on_state(state)
                if state.status in ("applied", "dropped"):
                    return
        finally:
            self._let_go()

    def _query(self, channel: SerialChannel, payload_id: str) -> SerialSendResult | None:
        number = next(_message_numbers)
        try:
            reply = channel.request(
                {"mammo_serial": 1, "type": "payload_query", "id": payload_id, "n": number},
                lambda m: m.get("type") == "payload_state" and m.get("id") == payload_id and _answers(m, number),
                2 * self._ping_timeout_s,
            )
        except Exception:
            return None
        return None if reply is None else self._payload_result(channel.port, reply)

    @staticmethod
    def _payload_result(port: str, ack: dict[str, Any]) -> SerialSendResult:
        status = str(ack.get("status") or "error")
        ris_pid = str(ack.get("risPid") or "")
        message = str(ack.get("message") or "")
        if status == "applied":
            return SerialSendResult(
                ok=True,
                status="applied",
                port=port,
                ris_pid=ris_pid,
                message=message or f"已透過序列線 ({port}) 傳送",
            )
        if status == "mismatch":
            return SerialSendResult(
                ok=False,
                status="mismatch",
                port=port,
                ris_pid=ris_pid,
                message=message or f"右機 RIS 病歷號不符（RIS: {ris_pid}）",
                error="PATIENT_MISMATCH",
            )
        if status in ("dropped", "processing", "unknown"):
            return SerialSendResult(ok=False, status=status, port=port, ris_pid=ris_pid, message=message)
        return SerialSendResult(
            ok=False,
            status="error",
            port=port,
            ris_pid=ris_pid,
            message=message or "右機套用失敗",
            error="REMOTE_ERROR",
        )


# Callers that only send reports keep the old name.
SerialSender = WorkstationComLink


@dataclass(frozen=True)
class SearchSendResult:
    """What became of a search sent over COM. Anything not ok should go by clipboard instead."""

    status: str  # a search_ack status, or "no_listener" | "write_failed" | "ack_timeout"
    port: str = ""
    # Some port, not necessarily `port`, may have taken this search without us seeing its answer
    uncertain: bool = False

    @property
    def ok(self) -> bool:
        return self.status in ("accepted", "duplicate")


@dataclass(frozen=True)
class LeftPeer:
    """A workstation program that is connected now."""

    port: str
    peer: Peer
    listening: bool
    skew_s: float | None = None  # its clock minus ours, as it says


@dataclass(frozen=True)
class LeftAnswer:
    """What one connected workstation said to a question."""

    port: str
    reply: dict[str, Any] | None
    old: bool = False  # it is a version that does not know the question, so it was not asked


class _RightPort:
    """Right-PC state of one open port."""

    def __init__(self, channel: SerialChannel) -> None:
        self.channel = channel
        self.listening_until = 0.0
        self.session = ""  # of the workstation program there; an older one does not tell
        self.peer = Peer()
        self.peer_until = 0.0
        self.skew_s: float | None = None
        self.payloads: queue.Queue[tuple[str, str, object] | None] = queue.Queue()  # id, text and "n"

    @property
    def listening(self) -> bool:
        return self.channel.is_open and time.monotonic() < self.listening_until

    @property
    def connected(self) -> bool:
        """A program that only came to send findings has closed the port again by now."""
        here = self.channel.is_open and time.monotonic() < self.peer_until
        return here and (self.peer.state != "" or self.listening)

    def note_ping(self, ping: dict[str, Any]) -> None:
        now = time.monotonic()
        self.session = str(ping.get("session") or "")
        self.listening_until = now + LISTENING_TTL_S if ping.get("listening") is True else 0.0
        self.peer = Peer.of(ping)
        self.peer_until = 0.0 if ping.get("closing") is True else now + LISTENING_TTL_S
        skew = ping.get("skew")
        self.skew_s = float(skew) if type(skew) is int else None
        self.channel.stats.skew_s = self.skew_s
        self.channel.note_peer(self.peer)
        self.channel.greeted = True


# Answers that also settle an earlier, unanswered attempt with the same id: the workstation looks
# the id up before it says any of these
NOT_TAKEN = frozenset({"cancelled", "stale", "busy", "paused"})
# Answers that at least say that this very message was not taken
REFUSED = NOT_TAKEN | {"disabled", "invalid"}
# Of several answers to a cancel the first of these counts; all others say that nobody can tell
_CANCEL_ORDER = ("opening", "", "finished", "cancelled", "not_received")


@dataclass
class _SentSearch:
    """One search and one workstation that was listening when it was sent."""

    port: _RightPort
    session: str  # of the program that was there then
    sent: bool = False  # on this port; otherwise it can only have got it from the clipboard
    uncertain: bool = False


class SerialReceiverManager:
    """Background Right-PC COM port supervisor accepting ping & lesion payloads, and sending
    search requests to a workstation that says it is listening.

    Each port has one reading thread. Applying a report waits for the GUI, so it runs on a second
    thread; pongs and search replies keep flowing meanwhile.

    `on_payload(port, text)` returns the outcome, however long it takes. `payload_state(id)` tells what
    became of a report since; it runs on a reading thread and must not block.
    """

    def __init__(
        self,
        on_payload: Callable[[str, str], dict[str, Any]],
        *,
        port_setting: str = "auto",
        baudrate: int = DEFAULT_BAUDRATE,
        port_factory: Callable[..., Any] = Win32SerialPort,
        port_lister: Callable[[], list[str]] = list_serial_ports,
        scan_interval_s: float = 1.5,
        search_ack_timeout_s: float = 0.8,
        payload_state: Callable[[str], dict[str, Any]] = lambda _id: {},
        order_state: Callable[[], dict[str, Any]] = lambda: {},
        answers: Mapping[str, Answerer] | None = None,
    ) -> None:
        """`order_state()` is added to every pong: "sender", "upto" and "wanted". `answers` are the questions
        of the workstation that are answered here. All of these run on a reading thread."""
        self._order_state = order_state
        self._answers = dict(answers or {})
        self._stats: dict[str, LinkStats] = {}
        self._on_payload = on_payload
        self._payload_state = payload_state
        self._search_ack_timeout_s = float(search_ack_timeout_s)
        self._port_setting = normalize_port_setting(port_setting)
        self._baudrate = int(baudrate)
        self._port_factory = port_factory
        self._port_lister = port_lister
        self._scan_interval_s = float(scan_interval_s)

        self._ctl_lock = threading.Lock()
        self._running = False
        self._epoch = 0
        self._stop_ev = threading.Event()
        self._sup_thread: threading.Thread | None = None
        self._active_ports: dict[str, threading.Thread] = {}
        self._open_ports: dict[str, _RightPort] = {}
        # Where each recent search was sent, whether or not it was answered
        self._sent: OrderedDict[str, list[_SentSearch]] = OrderedDict()
        self._applying: Counter[str] = Counter()  # ids of reports without an outcome yet

    def stats(self) -> dict[str, LinkStats]:
        """By port; of all ports that were ever open."""
        with self._ctl_lock:
            return dict(self._stats)

    def peers(self) -> list[LeftPeer]:
        """The workstations that are connected now, whether they take searches or not."""
        with self._ctl_lock:
            return [LeftPeer(port, rp.peer, rp.listening, rp.skew_s)
                    for port, rp in sorted(self._open_ports.items()) if rp.connected]

    def ask(self, what: str, timeout_s: float, **fields: Any) -> list[LeftAnswer]:
        """Ask every connected workstation; [] when there is none. Not for the GUI thread."""
        with self._ctl_lock:
            connected = [rp for _, rp in sorted(self._open_ports.items()) if rp.connected]
        answers = []
        for rp in connected:
            if what not in rp.peer.features:
                answers.append(LeftAnswer(rp.channel.port, None, old=True))
                continue
            try:
                reply = rp.channel.ask(what, timeout_s, **fields)
            except Exception:
                reply = None
            answers.append(LeftAnswer(rp.channel.port, reply))
        return answers

    def active_ports(self) -> list[str]:
        with self._ctl_lock:
            return sorted(self._active_ports.keys())

    def start(self) -> None:
        with self._ctl_lock:
            if self._running:
                return
            self._running = True
            self._epoch += 1
            self._stop_ev = threading.Event()
            epoch = self._epoch
            stop_ev = self._stop_ev
            self._sup_thread = threading.Thread(
                target=self._supervisor_loop,
                args=(epoch, stop_ev),
                daemon=True,
                name="MammoSerialSupervisor",
            )
            self._sup_thread.start()

    def stop(self) -> None:
        with self._ctl_lock:
            if not self._running and not self._active_ports:
                return
            self._running = False
            self._epoch += 1
            self._stop_ev.set()
            open_ports = list(self._open_ports.values())
            threads = list(self._active_ports.values())
            sup = self._sup_thread
            self._sup_thread = None

        for rp in open_ports:
            rp.channel.close()
        if sup is not None and sup.is_alive():
            sup.join(timeout=1.0)
        for th in threads:
            if th.is_alive():
                th.join(timeout=0.5)
        with self._ctl_lock:
            self._active_ports.clear()
            self._open_ports.clear()

    def reconfigure(self, enabled: bool, port_setting: str) -> None:
        new_port = normalize_port_setting(port_setting)
        with self._ctl_lock:
            same = (bool(enabled) == self._running) and (new_port == self._port_setting)
        if same:
            return
        self.stop()
        with self._ctl_lock:
            self._port_setting = new_port
        if enabled:
            self.start()

    def _target_ports(self) -> list[str]:
        if self._port_setting != "auto":
            return [self._port_setting]
        return list(self._port_lister())

    def _supervisor_loop(self, epoch: int, stop_ev: threading.Event) -> None:
        while not stop_ev.is_set():
            try:
                targets = self._target_ports()
            except Exception:
                targets = []

            with self._ctl_lock:
                if epoch != self._epoch or not self._running:
                    return
                for port in targets:
                    if port not in self._active_ports:
                        th = threading.Thread(
                            target=self._reader_loop,
                            args=(port, epoch, stop_ev),
                            daemon=True,
                            name=f"MammoSerial-{port}",
                        )
                        self._active_ports[port] = th
                        th.start()

            stop_ev.wait(self._scan_interval_s)

    def _reader_loop(self, port: str, epoch: int, stop_ev: threading.Event) -> None:
        rp: _RightPort | None = None
        try:
            with self._ctl_lock:
                stats = self._stats.setdefault(port, LinkStats())
            rp = _RightPort(SerialChannel(port, self._port_factory(port, baudrate=self._baudrate), stats))
            with self._ctl_lock:
                if stop_ev.is_set() or epoch != self._epoch:
                    return
                self._open_ports[port] = rp
            threading.Thread(
                target=self._payload_loop, args=(rp,), daemon=True, name=f"MammoSerialReports-{port}"
            ).start()
            for line in rp.channel.lines():
                self._handle_line(rp, line)
        except Exception:
            pass
        finally:
            if rp is not None:
                rp.channel.close()
                rp.payloads.put(None)
            with self._ctl_lock:
                if self._open_ports.get(port) is rp:
                    self._open_ports.pop(port, None)
                if self._active_ports.get(port) is threading.current_thread():
                    self._active_ports.pop(port, None)

    def _handle_line(self, rp: _RightPort, line: str) -> None:
        """Runs on the port's reading thread and never waits for anything but a write."""
        if line.strip().startswith(PAYLOAD_PREFIX) and not rp.channel.peer_checks:
            meta = decode_payload_meta(line) or {}
            self._queue_payload(rp, str(meta.get("id") or ""), line.strip())
            return
        msg = rp.channel.accept(line)
        if msg is None:
            return
        mtype = msg.get("type")
        if mtype == "ping":
            known = rp.connected
            rp.note_ping(msg)
            if rp.connected != known:
                self._note_connection(rp, not known)
            rp.channel.count_driver_errors()
            pong = {"mammo_serial": 1, "type": "pong", "app": APP_RIGHT_ID}
            if msg.get("n") is not None:
                pong.update(n=msg["n"], clock=utc_ticks())
            if not rp.peer.old:
                pong.update({**_about_us(self._answers, rp.channel), **self._order()})
            rp.channel.send(pong)
        elif mtype == "ask":
            rp.channel.serve(msg, self._answers)
        elif mtype == "payload":
            rid = str(msg.get("id") or "")
            self._queue_payload(rp, rid, str(msg.get("payload") or ""), msg.get("n"))
            # At once: the outcome may take longer than anybody waits. An older workstation ignores this
            self._tell(rp, "payload_received", rid, msg.get("n"))
        elif mtype == "payload_query":
            rid = str(msg.get("id") or "")
            with self._ctl_lock:
                applying = self._applying[rid] > 0
            state = {"status": "processing"} if applying else self._payload_state(rid)
            self._tell(
                rp, "payload_state", rid, msg.get("n"),
                status=str(state.get("status") or "unknown"), risPid=str(state.get("risPid") or ""),
            )
        else:
            rp.channel.offer_reply(msg)

    def _order(self) -> dict[str, Any]:
        try:
            return self._order_state()
        except Exception:
            return {}

    def _log(self, rp: _RightPort, event: str, message_id: object = "", result: object = "") -> None:
        with self._ctl_lock:
            stats = self._stats.setdefault(rp.channel.port, LinkStats())
        stats.event(event, message_id, result)

    def _note_connection(self, rp: _RightPort, connected: bool) -> None:
        stats = rp.channel.stats
        if connected:
            stats.count("reconnects" if stats["connections"] else "connections")
        self._log(rp, "connected" if connected else "disconnected", "", rp.peer.state)

    def _queue_payload(self, rp: _RightPort, rid: str, text: str, number: object = None) -> None:
        with self._ctl_lock:
            self._applying[rid] += 1
        rp.payloads.put((rid, text, number))

    @staticmethod
    def _tell(rp: _RightPort, kind: str, rid: str, number: object, **what: str) -> None:
        frame = {"mammo_serial": 1, "type": kind, "id": rid, **what}
        rp.channel.send(frame if number is None else {**frame, "n": number})

    def _payload_loop(self, rp: _RightPort) -> None:
        while (item := rp.payloads.get()) is not None:
            req_id, raw_payload, number = item
            if raw_payload.strip().startswith(PAYLOAD_PREFIX):
                try:
                    res = self._on_payload(rp.channel.port, raw_payload) or {}
                except Exception:
                    res = {"status": "error", "message": "右機處理失敗"}
            else:
                res = {"status": "error", "message": "無效的病灶封包"}
            with self._ctl_lock:
                self._applying[req_id] -= 1
                if not self._applying[req_id]:
                    del self._applying[req_id]
            self._log(rp, "payload", req_id, res.get("status"))
            try:
                self._tell(
                    rp, "ack", req_id, number,
                    status=str(res.get("status") or "error"),
                    risPid=str(res.get("risPid") or ""),
                    message=str(res.get("message") or ""),
                )
            except Exception:
                # Unplugged meanwhile: the workstation asks again when it is back
                pass

    # --- searches, right to left ---
    def _listening(self) -> list[_RightPort]:
        with self._ctl_lock:
            return [rp for _, rp in sorted(self._open_ports.items()) if rp.listening]

    def listening_ports(self) -> list[str]:
        """Ports with a workstation that currently takes searches."""
        return [rp.channel.port for rp in self._listening()]

    def send_search(self, packet: str) -> SearchSendResult:
        """Send a MAMMO_SEARCH_V1 packet to the listening workstation and wait for its answer.

        When a port does not answer the next one is tried. The unanswered one may have taken the
        search all the same, which the result says, however the next one answers."""
        rid = request_id_of(packet)
        status, port = "no_listener", ""
        listening = self._listening()
        if not listening:
            # Connected, but receiving is off there: it would not look at the clipboard either
            off = [left for left in self.peers() if left.peer.state == "off"]
            return SearchSendResult("disabled", off[0].port) if off else SearchSendResult(status)
        for rp in listening:
            self._note_search(rid, rp)  # any of them may read it, if it goes to the clipboard next
        for rp in listening:
            sent = self._note_search(rid, rp)  # first: it may arrive although we see no reply
            sent.sent = True
            before, sent.uncertain = sent.uncertain, True
            port = rp.channel.port
            try:
                number = next(_message_numbers)
                reply = rp.channel.request(
                    {"mammo_serial": 1, "type": "search", "id": rid, "n": number, "packet": packet},
                    lambda m, n=number: m.get("type") == "search_ack" and str(m.get("id") or "") == rid
                    and _answers(m, n),
                    self._search_ack_timeout_s,
                )
                status = "ack_timeout" if reply is None else str(reply.get("status") or "error")
            except Exception:
                reply, status = None, "write_failed"
            self._log(rp, "search", rid, status)
            if reply is None:
                rp.listening_until = 0.0  # not trusted again until its next heartbeat
                continue
            same = bool(sent.session) and str(reply.get("session") or "") == sent.session
            if status in ("accepted", "duplicate") or (status in NOT_TAKEN and same):
                sent.uncertain = False
            elif status in REFUSED:
                sent.uncertain = before
            break
        with self._ctl_lock:
            uncertain = any(sent.uncertain for sent in self._sent.get(rid, ()))
        return SearchSendResult(status, port, uncertain)

    def _note_search(self, rid: str, rp: _RightPort) -> _SentSearch:
        """The record of this search for the program that is at this port now."""
        with self._ctl_lock:
            records = self._sent.setdefault(rid, [])
            for sent in records:
                if sent.port is rp and sent.session == rp.session:
                    return sent
            sent = _SentSearch(rp, rp.session)
            records.append(sent)
            while len(self._sent) > _REMEMBERED_SEARCHES:
                self._sent.popitem(last=False)
            return sent

    def sent_to_one(self, request_id: str) -> bool:
        """Is there just one workstation program that this search was sent to over COM? Then what that one
        reports holds for the search. False also when that is forgotten. A program that was plugged in at another
        port is still the same one; one that does not name its session may be another at every port."""
        with self._ctl_lock:
            programs = {sent.session or id(sent.port) for sent in self._sent.get(request_id, ()) if sent.sent}
        return len(programs) == 1

    def cancel_search(self, request_id: str, by_clipboard: bool = False) -> str:
        """Call off a search whose images are not open yet, on every port that may have it.

        Returns a cancel_ack status that holds for all of them: "opening" when any has begun, and
        "cancelled", "not_received" or "finished" only when each has said something of the kind and no
        other can have it. A port that is gone or does not answer makes it "no_listener", an answer
        that proves nothing makes it "unknown".

        Ports the search went out on are asked also when their reply was lost and they therefore do
        not count as listening until the next heartbeat.

        `by_clipboard`: the search has been on the shared clipboard too, where any workstation may
        have taken it. Then all that were listening at that time or are now are asked as well, but
        nobody can list who else reads the clipboard. Whatever they say, being done with it included,
        holds for themselves only, so the answer is never one of those three: "opening" is the only
        thing one workstation can say for certain, everything else leaves it "unknown" at best."""
        with self._ctl_lock:
            records = [sent for sent in self._sent.get(request_id, ()) if sent.sent or by_clipboard]
            open_ports = [rp for rp in self._open_ports.values() if rp.channel.is_open]
        answers: dict[int, tuple[str, str]] = {}  # by port: status and session

        def ask(rp: _RightPort) -> tuple[str, str]:
            if id(rp) not in answers:
                answers[id(rp)] = self._ask_to_cancel(rp, request_id)
            return answers[id(rp)]

        results = []
        for sent in records:
            rp = sent.port
            if not rp.channel.is_open:  # plugged in again: the same program at another port
                same = [other for other in open_ports if sent.session and other.session == sent.session]
                if not same:
                    results.append("no_listener")
                    continue
                rp = same[0]
            status, session = ask(rp)
            # That nothing was opened can only be said by the program the search was sent to. An older
            # version, which has no session, says "cancelled" also when it is opening the images
            if status in ("cancelled", "not_received") and not (session and session == sent.session):
                status = "unknown"
            results.append(status)
        for rp in self._listening() if by_clipboard or not records else ():
            if id(rp) in answers:
                continue
            status, _ = ask(rp)
            # Not known to have been there then: it may have had the search before it was started again
            results.append(status if status in ("opening", "finished", "no_listener") else "unknown")
        if not results:
            return "no_listener"

        def rank(status: str) -> tuple[int, bool]:
            # Of answers that prove nothing, silence first: that workstation has to be asked again
            return _CANCEL_ORDER.index(status if status in _CANCEL_ORDER else ""), status != "no_listener"

        worst = min(results, key=rank)
        return "unknown" if by_clipboard and worst in ("cancelled", "not_received", "finished") else worst

    def _ask_to_cancel(self, rp: _RightPort, request_id: str) -> tuple[str, str]:
        try:
            reply = rp.channel.request(
                {"mammo_serial": 1, "type": "search_cancel", "id": request_id},
                lambda m: m.get("type") == "cancel_ack" and str(m.get("id") or "") == request_id,
                self._search_ack_timeout_s,
            )
        except Exception:
            reply = None
        self._log(rp, "search_cancel", request_id, "no_answer" if reply is None else reply.get("status"))
        if reply is None:
            return "no_listener", ""
        return str(reply.get("status") or "unknown"), str(reply.get("session") or "")
