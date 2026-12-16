"""Zero-dependency pure-Win32 USB-to-USB serial bridge transport for Mammo Soon.

Protocol (NDJSON lines terminated by '\\n' at 115200 bps, 8N1):
  Left -> Right ping:    {"mammo_serial": 1, "type": "ping"}
  Right -> Left pong:    {"mammo_serial": 1, "type": "pong", "app": "MammoSoonRight"}
  Left -> Right payload: {"mammo_serial": 1, "type": "payload", "id": "<id>", "payload": "MAMMO_HELPER_V1:..."}
  Right -> Left ack:     {"mammo_serial": 1, "type": "ack", "id": "<id>", "status": "applied|mismatch|error", "risPid": "...", "message": "..."}
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import json
import re
import sys
import threading
import time
from typing import Any, Callable

from workstation.schema import PAYLOAD_PREFIX, decode_payload_meta

DEFAULT_BAUDRATE = 115200
MAX_LINE_BYTES = 262144
APP_RIGHT_ID = "MammoSoonRight"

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
    k32._mammo_serial_init = True
    return k32


class Win32SerialPort:
    """Synchronous Win32 COM port wrapper requiring zero third-party packages."""

    def __init__(self, port: str, baudrate: int = DEFAULT_BAUDRATE) -> None:
        if sys.platform != "win32":
            raise OSError("Win32SerialPort requires Windows")
        self.port = normalize_port_setting(port)
        self.baudrate = int(baudrate)
        self._k32 = _get_kernel32()
        self._rx_buf = bytearray()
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
        if self._handle is None:
            raise OSError("Serial port is closed")
        raw = (text.rstrip("\r\n") + "\n").encode("utf-8")
        written = wintypes.DWORD(0)
        offset = 0
        while offset < len(raw):
            chunk = raw[offset:]
            buf = ctypes.create_string_buffer(chunk, len(chunk))
            if not self._k32.WriteFile(self._handle, buf, len(chunk), ctypes.byref(written), None):
                raise ctypes.WinError(ctypes.get_last_error())
            if written.value == 0:
                raise OSError("Serial write timed out")
            offset += int(written.value)

    def read_line(self, timeout_s: float = 0.25) -> str | None:
        if self._handle is None:
            raise OSError("Serial port is closed")
        deadline = time.monotonic() + max(0.01, float(timeout_s))
        chunk_buf = (ctypes.c_char * 4096)()
        bytes_read = wintypes.DWORD(0)

        while True:
            nl_idx = self._rx_buf.find(b"\n")
            if nl_idx >= 0:
                raw_line = bytes(self._rx_buf[:nl_idx])
                del self._rx_buf[: nl_idx + 1]
                return raw_line.decode("utf-8", errors="replace").rstrip("\r\n")

            if time.monotonic() >= deadline:
                return None

            ok = self._k32.ReadFile(self._handle, chunk_buf, 4096, ctypes.byref(bytes_read), None)
            if not ok:
                raise ctypes.WinError(ctypes.get_last_error())
            n = int(bytes_read.value)
            if n > 0:
                self._rx_buf.extend(chunk_buf.raw[:n])
                if len(self._rx_buf) > MAX_LINE_BYTES:
                    self._rx_buf.clear()
                    raise ValueError("Serial frame exceeded maximum line size")

    def close(self) -> None:
        handle = self._handle
        self._handle = None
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
    status: str  # "applied", "mismatch", "offline", "error", "pong"
    port: str = ""
    ris_pid: str = ""
    message: str = ""
    error: str = ""
    fallback_needed: bool = False


class SerialSender:
    """Thread-safe Left-PC serial client with COM auto-discovery and port caching."""

    def __init__(
        self,
        *,
        baudrate: int = DEFAULT_BAUDRATE,
        port_factory: Callable[..., Any] = Win32SerialPort,
        port_lister: Callable[[], list[str]] = list_serial_ports,
        ping_timeout_s: float = 0.16,
        ack_timeout_s: float = 1.2,
    ) -> None:
        self._baudrate = int(baudrate)
        self._port_factory = port_factory
        self._port_lister = port_lister
        self._ping_timeout_s = float(ping_timeout_s)
        self._ack_timeout_s = float(ack_timeout_s)
        self._lock = threading.Lock()
        self._cached_port: str | None = None

    def _candidate_ports(self, port_setting: str) -> list[str]:
        norm = normalize_port_setting(port_setting)
        if norm != "auto":
            return [norm]
        available = list(self._port_lister())
        if not available:
            return []
        if self._cached_port and self._cached_port in available:
            return [self._cached_port] + [p for p in available if p != self._cached_port]
        return available

    def _ping_on_open_port(self, ser: Any) -> bool:
        try:
            ser.purge()
        except Exception:
            pass
        ser.write_line(encode_frame({"mammo_serial": 1, "type": "ping"}))
        deadline = time.monotonic() + self._ping_timeout_s
        while time.monotonic() < deadline:
            rem = max(0.02, deadline - time.monotonic())
            line = ser.read_line(rem)
            if line is None:
                break
            msg = decode_frame(line)
            if msg and msg.get("type") == "pong" and msg.get("app") == APP_RIGHT_ID:
                return True
        return False

    def _await_ack(self, ser: Any, req_id: str) -> dict[str, Any] | None:
        deadline = time.monotonic() + self._ack_timeout_s
        while time.monotonic() < deadline:
            rem = max(0.02, deadline - time.monotonic())
            line = ser.read_line(rem)
            if line is None:
                break
            msg = decode_frame(line)
            if not msg or msg.get("type") != "ack":
                continue
            msg_id = str(msg.get("id") or "")
            if req_id and msg_id and msg_id != req_id:
                continue
            return msg
        return None

    def test_connection(self, port_setting: str = "auto") -> SerialSendResult:
        with self._lock:
            norm = normalize_port_setting(port_setting)
            candidates = self._candidate_ports(norm)
            if not candidates:
                self._cached_port = None
                return SerialSendResult(
                    ok=False,
                    status="offline",
                    error="NO_PORTS",
                    message="未偵測到任何 USB 序列埠 (COM)",
                    fallback_needed=True,
                )
            for port in candidates:
                try:
                    with self._port_factory(port, baudrate=self._baudrate) as ser:
                        if self._ping_on_open_port(ser):
                            self._cached_port = port
                            return SerialSendResult(
                                ok=True,
                                status="pong",
                                port=port,
                                message=f"序列線連線正常（{port}）",
                            )
                except Exception:
                    if port == self._cached_port:
                        self._cached_port = None
            return SerialSendResult(
                ok=False,
                status="offline",
                error="NO_PEER",
                message="有偵測到 COM 埠但右機未回應",
                fallback_needed=True,
            )

    def send_payload(self, payload: str, *, port_setting: str = "auto") -> SerialSendResult:
        meta = decode_payload_meta(payload) or {}
        req_id = str(meta.get("id") or f"s{int(time.monotonic() * 1000)}")

        with self._lock:
            norm = normalize_port_setting(port_setting)
            candidates = self._candidate_ports(norm)
            if not candidates:
                self._cached_port = None
                return SerialSendResult(
                    ok=False,
                    status="offline",
                    error="NO_PORTS",
                    message="未偵測到序列線",
                    fallback_needed=True,
                )

            frame_txt = encode_frame(
                {
                    "mammo_serial": 1,
                    "type": "payload",
                    "id": req_id,
                    "payload": payload,
                }
            )
            last_err = "NO_PEER"

            for port in candidates:
                try:
                    with self._port_factory(port, baudrate=self._baudrate) as ser:
                        if port != self._cached_port:
                            if not self._ping_on_open_port(ser):
                                continue
                        else:
                            try:
                                ser.purge()
                            except Exception:
                                pass
                        ser.write_line(frame_txt)
                        ack = self._await_ack(ser, req_id)
                        if ack is None:
                            if port == self._cached_port:
                                self._cached_port = None
                            last_err = "ACK_TIMEOUT"
                            continue

                        self._cached_port = port
                        st = str(ack.get("status") or "error")
                        ris_pid = str(ack.get("risPid") or "")
                        msg_txt = str(ack.get("message") or "")
                        if st == "applied":
                            return SerialSendResult(
                                ok=True,
                                status="applied",
                                port=port,
                                ris_pid=ris_pid,
                                message=msg_txt or f"已透過序列線 ({port}) 傳送",
                            )
                        if st == "mismatch":
                            return SerialSendResult(
                                ok=False,
                                status="mismatch",
                                port=port,
                                ris_pid=ris_pid,
                                message=msg_txt or f"右機 RIS 病歷號不符（RIS: {ris_pid}）",
                                error="PATIENT_MISMATCH",
                                fallback_needed=False,
                            )
                        return SerialSendResult(
                            ok=False,
                            status="error",
                            port=port,
                            ris_pid=ris_pid,
                            message=msg_txt or "右機套用失敗",
                            error="REMOTE_ERROR",
                            fallback_needed=False,
                        )
                except Exception as exc:
                    if port == self._cached_port:
                        self._cached_port = None
                    last_err = str(exc)

            return SerialSendResult(
                ok=False,
                status="offline",
                error=last_err,
                message="未偵測到右機序列線連線",
                fallback_needed=True,
            )


class SerialReceiverManager:
    """Background Right-PC COM port supervisor accepting ping & lesion payloads."""

    def __init__(
        self,
        on_payload: Callable[[str, str], dict[str, Any]],
        *,
        port_setting: str = "auto",
        baudrate: int = DEFAULT_BAUDRATE,
        port_factory: Callable[..., Any] = Win32SerialPort,
        port_lister: Callable[[], list[str]] = list_serial_ports,
        scan_interval_s: float = 1.5,
    ) -> None:
        self._on_payload = on_payload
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
        self._open_serials: dict[str, Any] = {}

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
            serials = list(self._open_serials.values())
            threads = list(self._active_ports.values())
            sup = self._sup_thread
            self._sup_thread = None

        for ser in serials:
            try:
                ser.close()
            except Exception:
                pass
        if sup is not None and sup.is_alive():
            sup.join(timeout=1.0)
        for th in threads:
            if th.is_alive():
                th.join(timeout=0.5)
        with self._ctl_lock:
            self._active_ports.clear()
            self._open_serials.clear()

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
        ser = None
        try:
            ser = self._port_factory(port, baudrate=self._baudrate)
            with self._ctl_lock:
                if stop_ev.is_set() or epoch != self._epoch:
                    return
                self._open_serials[port] = ser

            while not stop_ev.is_set():
                line = ser.read_line(0.25)
                if line is None:
                    continue
                self._handle_line(port, ser, line)
        except Exception:
            pass
        finally:
            if ser is not None:
                try:
                    ser.close()
                except Exception:
                    pass
            with self._ctl_lock:
                self._open_serials.pop(port, None)
                if self._active_ports.get(port) is threading.current_thread():
                    self._active_ports.pop(port, None)

    def _handle_line(self, port: str, ser: Any, line: str) -> None:
        msg = decode_frame(line)
        if msg is not None:
            mtype = msg.get("type")
            if mtype == "ping":
                ser.write_line(encode_frame({"mammo_serial": 1, "type": "pong", "app": APP_RIGHT_ID}))
                return
            if mtype == "payload":
                raw_payload = str(msg.get("payload") or "")
                req_id = str(msg.get("id") or "")
                if not raw_payload.strip().startswith(PAYLOAD_PREFIX):
                    ser.write_line(
                        encode_frame(
                            {
                                "mammo_serial": 1,
                                "type": "ack",
                                "id": req_id,
                                "status": "error",
                                "risPid": "",
                                "message": "無效的病灶封包",
                            }
                        )
                    )
                    return
                res = self._on_payload(port, raw_payload) or {}
                ser.write_line(
                    encode_frame(
                        {
                            "mammo_serial": 1,
                            "type": "ack",
                            "id": req_id,
                            "status": str(res.get("status") or "error"),
                            "risPid": str(res.get("risPid") or ""),
                            "message": str(res.get("message") or ""),
                        }
                    )
                )
                return

        if line.strip().startswith(PAYLOAD_PREFIX):
            res = self._on_payload(port, line.strip()) or {}
            meta = decode_payload_meta(line) or {}
            ser.write_line(
                encode_frame(
                    {
                        "mammo_serial": 1,
                        "type": "ack",
                        "id": str(meta.get("id") or ""),
                        "status": str(res.get("status") or "error"),
                        "risPid": str(res.get("risPid") or ""),
                        "message": str(res.get("message") or ""),
                    }
                )
            )
