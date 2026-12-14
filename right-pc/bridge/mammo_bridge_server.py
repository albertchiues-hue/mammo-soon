#!/usr/bin/env python3
"""
Mammo Soon Right-PC Local RIS Bridge & Native Messaging Host
------------------------------------------------------------
Runs lightweight in the Windows system tray on the reporting PC (right PC):
  * Serves localhost HTTP API on 127.0.0.1:18766 for the Mammo Soon Edge extension.
  * Accepts only the Mammo Soon extension Origin (no wildcard CORS, Host-checked), so
    web pages cannot read RIS patient IDs; POST /ris/inject requires the extension Origin.
  * Bridges structured mammography report text from mammo.html into Pohai Java 1.4.2 RIS
    with mandatory Patient ID confirmation and boilerplate-tail replacement.
  * Auto-keeps RisBridgeAgent.jar installed/updated in the RIS 1.4.2 JRE.
  * Supports Chrome/Edge Native Messaging (--native-host) for automatic background launch.
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import struct
import subprocess
import sys
import threading
import time
import urllib.request
from urllib.parse import urlparse
from typing import Any, Callable, Dict, Optional, Set, Tuple

if __package__ in (None, ""):
    _BRIDGE_DIR = os.path.dirname(os.path.abspath(__file__))
    _RIGHT_PC_DIR = os.path.dirname(_BRIDGE_DIR)
    if _RIGHT_PC_DIR not in sys.path:
        sys.path.insert(0, _RIGHT_PC_DIR)
    from bridge import mammo_ris_inject, ris_bridge_setup, prior_sync
else:
    from . import mammo_ris_inject, ris_bridge_setup, prior_sync


APP_VERSION = "1.3.2"
APP_TITLE = "Mammo Soon RIS Bridge"
BRIDGE_HOST = "127.0.0.1"
BRIDGE_PORT = 18766
EXTENSION_ID = "amajnalemjbndabgoodlpbfejkepdeke"
ALLOWED_ORIGINS: Set[str] = {f"chrome-extension://{EXTENSION_ID}"}
MUTEX_NAME = "Local\\MammoSoonRisBridge"

ERROR_ALREADY_EXISTS = 183
WM_NULL = 0x0000
WM_USER = 0x0400
WM_TRAYICON = WM_USER + 20
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002
NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
MF_STRING = 0x00000000
MF_GRAYED = 0x00000001
MF_SEPARATOR = 0x00000800
TPM_RIGHTBUTTON = 0x0002
TPM_RETURNCMD = 0x0100
IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
LR_DEFAULTSIZE = 0x00000040
IDI_APPLICATION = 32512

LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uTimeoutOrVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", GUID),
        ("hBalloonIcon", wintypes.HICON),
    ]


user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
user32.RegisterClassW.restype = wintypes.ATOM
user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
user32.UnregisterClassW.restype = wintypes.BOOL
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = wintypes.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.TranslateMessage.restype = wintypes.BOOL
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.PostQuitMessage.restype = None
user32.CreatePopupMenu.argtypes = []
user32.CreatePopupMenu.restype = wintypes.HMENU
user32.DestroyMenu.argtypes = [wintypes.HMENU]
user32.DestroyMenu.restype = wintypes.BOOL
user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
user32.AppendMenuW.restype = wintypes.BOOL
user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.TrackPopupMenu.argtypes = [
    wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, wintypes.HWND, ctypes.c_void_p,
]
user32.TrackPopupMenu.restype = wintypes.BOOL
user32.LoadImageW.argtypes = [
    wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
    ctypes.c_int, ctypes.c_int, wintypes.UINT,
]
user32.LoadImageW.restype = wintypes.HANDLE
user32.LoadIconW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
user32.LoadIconW.restype = wintypes.HICON
user32.DestroyIcon.argtypes = [wintypes.HICON]
user32.DestroyIcon.restype = wintypes.BOOL
user32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
user32.MessageBoxW.restype = ctypes.c_int
shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
shell32.Shell_NotifyIconW.restype = wintypes.BOOL
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE
kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL


def _resolve_icon_path() -> Optional[str]:
    candidates = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(os.path.join(meipass, "assets", "app.ico"))
        candidates.append(os.path.join(meipass, "mammo_soon.ico"))
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        candidates.append(os.path.join(exe_dir, "assets", "app.ico"))
        candidates.append(os.path.join(exe_dir, "mammo_soon.ico"))
    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    candidates.append(os.path.join(repo_root, "workstation", "mammo_soon.ico"))
    for p in candidates:
        if p and os.path.isfile(p):
            return p
    return None


class BridgeHttpServer:
    """Localhost HTTP server handling /health, /ris/state, and /ris/inject."""

    def __init__(
        self,
        host: str = BRIDGE_HOST,
        port: int = BRIDGE_PORT,
        allowed_origins: Optional[Set[str]] = None,
        on_inject: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.host = host
        self.port = port
        self.allowed_origins = set(allowed_origins) if allowed_origins is not None else set(ALLOWED_ORIGINS)
        self.on_inject = on_inject
        self._ris_lock = threading.Lock()
        self._op_results: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._last_status_summary = "待機中"
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def _origin(self) -> str:
                return str(self.headers.get("Origin") or "").rstrip("/")

            def _is_trusted_request(self) -> bool:
                """Only the Mammo Soon extension (or Origin-less local clients) may talk to us.

                Web pages always send an Origin on cross-origin fetches, so any foreign Origin
                is refused. The Host check blocks DNS-rebinding pages posing as 127.0.0.1.
                """
                host = str(self.headers.get("Host") or "").strip().lower()
                if host not in server_ref.allowed_hosts:
                    return False
                origin = self._origin()
                return not origin or origin in server_ref.allowed_origins

            def _reject_untrusted(self) -> None:
                self._send_json(
                    403,
                    {"ok": False, "error": "FORBIDDEN_ORIGIN", "message": "只接受 Mammo Soon 擴充功能"},
                )

            def _send_cors_headers(self) -> None:
                origin = self._origin()
                if origin and origin in server_ref.allowed_origins:
                    # Never "*": RIS patient IDs must not be readable by arbitrary websites.
                    self.send_header("Access-Control-Allow-Origin", origin)
                    self.send_header("Vary", "Origin")
                    self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                    self.send_header("Access-Control-Allow-Headers", "Content-Type")
                    self.send_header("Access-Control-Allow-Private-Network", "true")
                self.send_header("Cache-Control", "no-store")

            def _send_json(self, code: int, data: Any) -> None:
                raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self._send_cors_headers()
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_json_body(self) -> Dict[str, Any]:
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    return {}
                if length <= 0 or length > 2 * 1024 * 1024:
                    return {}
                raw = self.rfile.read(length)
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                    return parsed if isinstance(parsed, dict) else {}
                except Exception:
                    return {}

            def do_OPTIONS(self) -> None:
                if not self._is_trusted_request():
                    self._reject_untrusted()
                    return
                self.send_response(204)
                self._send_cors_headers()
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self) -> None:
                if not self._is_trusted_request():
                    self._reject_untrusted()
                    return
                path = urlparse(self.path).path
                if path == "/health":
                    st = mammo_ris_inject.read_ris_state()
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "version": APP_VERSION,
                            "port": server_ref.port,
                            "bridgeRunning": bool(st.get("bridgeRunning")),
                            "agentVersion": int(st.get("agentVersion") or 0),
                            "risPatientId": str(st.get("patientId") or ""),
                        },
                    )
                    return
                if path == "/ris/state":
                    self._send_json(200, mammo_ris_inject.read_ris_state())
                    return
                self._send_json(404, {"ok": False, "error": "Not found"})

            def do_POST(self) -> None:
                path = urlparse(self.path).path
                if path != "/ris/inject":
                    self._send_json(404, {"ok": False, "error": "Not found"})
                    return

                # Inject is stricter than reads: the extension Origin is mandatory.
                if not self._is_trusted_request() or self._origin() not in server_ref.allowed_origins:
                    self._reject_untrusted()
                    return

                body = self._read_json_body()
                text = str(body.get("text") or "")
                pid = str(body.get("patientId") or "").strip()
                mode = str(body.get("mode") or "mammo_replace")
                expected_acc = str(body.get("expectedAccession") or "").strip() or None
                expected_hash = str(body.get("expectedExistingHash") or "").strip() or None
                op_id = str(body.get("opId") or "").strip()[:80]

                with server_ref._ris_lock:
                    cached = server_ref._cached_op_result(op_id)
                    if cached is not None:
                        # A retry of an operation we already ran: never write twice
                        res = dict(cached)
                        res["deduplicated"] = True
                    else:
                        try:
                            res = mammo_ris_inject.inject_mammo_report(
                                text,
                                pid,
                                mode=mode,
                                expected_accession=expected_acc,
                                expected_existing_hash=expected_hash,
                            ).to_dict()
                        except Exception as exc:
                            res = {"ok": False, "error": "INTERNAL", "message": f"注入失敗：{exc}"}
                        server_ref._remember_op_result(op_id, res)

                if res.get("ok"):
                    server_ref._last_status_summary = f"上次成功注入：{pid}"
                else:
                    server_ref._last_status_summary = f"上次失敗：{res.get('error') or 'ERROR'}"
                if server_ref.on_inject is not None:
                    try:
                        server_ref.on_inject(res)
                    except Exception:
                        pass
                self._send_json(200, res)

        self._httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        self._httpd.daemon_threads = True
        self.port = int(self._httpd.server_address[1])
        self.allowed_hosts: Set[str] = {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    OP_RESULT_TTL_SEC = 600.0

    def _cached_op_result(self, op_id: str) -> Optional[Dict[str, Any]]:
        """Result of an already-executed inject with this opId (call with _ris_lock held)."""
        now = time.monotonic()
        for key in [k for k, (ts, _r) in self._op_results.items() if now - ts > self.OP_RESULT_TTL_SEC]:
            del self._op_results[key]
        if not op_id:
            return None
        hit = self._op_results.get(op_id)
        return hit[1] if hit else None

    def _remember_op_result(self, op_id: str, res: Dict[str, Any]) -> None:
        if op_id:
            self._op_results[op_id] = (time.monotonic(), dict(res))

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


class Win32TrayApp:
    """Lightweight Win32 notification-area tray host without Qt/Tkinter overhead."""

    _CMD_TEST = 1001
    _CMD_REPAIR_JAVA = 1002
    _CMD_QUIT = 1003
    _CMD_PRIORS = 1004

    def __init__(self, http_server: BridgeHttpServer) -> None:
        self.http_server = http_server
        self._hwnd: Optional[int] = None
        self._hicon: Optional[int] = None
        self._owns_icon = False
        self._class_name = f"MammoSoonBridgeTray_{os.getpid()}"
        self._wndproc = WNDPROC(self._proc)
        self._closing = False
        self._ris_bridge_status = "檢查中..."
        self._prior_status = "未設定"
        self._prior_window = threading.Lock()
        self._prior_scan = 0

    def refresh_priors(self):
        self._prior_scan += 1
        scan = self._prior_scan
        def worker():
            try:
                folder = prior_sync.configured_folder()
                status = f"索引 {len(prior_sync.index(folder))} 筆" if folder else "未設定"
            except (OSError, ValueError):
                status = "無法讀取，請檢查資料夾"
            if self._prior_scan == scan:
                self._prior_status = status
        self._prior_status = "載入中"
        threading.Thread(target=worker, daemon=True).start()

    def _open_priors(self):
        if not self._prior_window.acquire(blocking=False):
            return
        try:
            args = [sys.executable]
            if not getattr(sys, "frozen", False):
                args.append(os.path.abspath(__file__))
            subprocess.run(args + ["--prior-sync"], check=True,
                           env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"),
                           creationflags=subprocess.CREATE_NO_WINDOW)
        except (OSError, subprocess.CalledProcessError):
            user32.MessageBoxW(None, "無法啟動舊片同步。", APP_TITLE, 0x10)
        finally:
            self._prior_window.release()
            self.refresh_priors()


    def create(self) -> None:
        hinst = kernel32.GetModuleHandleW(None)
        wc = WNDCLASSW()
        wc.lpfnWndProc = self._wndproc
        wc.hInstance = hinst
        wc.lpszClassName = self._class_name
        user32.RegisterClassW(ctypes.byref(wc))

        self._hwnd = user32.CreateWindowExW(
            0, self._class_name, APP_TITLE, 0, 0, 0, 0, 0, None, None, hinst, None
        )
        ico_path = _resolve_icon_path()
        if ico_path:
            loaded = user32.LoadImageW(
                None, ico_path, IMAGE_ICON, 32, 32, LR_LOADFROMFILE | LR_DEFAULTSIZE
            )
            if loaded:
                self._hicon = loaded
                self._owns_icon = True
        if not self._hicon:
            self._hicon = user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION))

        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = self._hicon
        nid.szTip = f"{APP_TITLE} (Port {self.http_server.port})"
        shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))

    def destroy(self) -> None:
        self._closing = True
        if self._hwnd:
            nid = NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            nid.hWnd = self._hwnd
            nid.uID = 1
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
            user32.DestroyWindow(self._hwnd)
            self._hwnd = None
        hinst = kernel32.GetModuleHandleW(None)
        user32.UnregisterClassW(self._class_name, hinst)
        if self._owns_icon and self._hicon:
            user32.DestroyIcon(self._hicon)
        self._hicon = None

    def run_loop(self) -> None:
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    def _show_menu(self) -> None:
        if not self._hwnd:
            return
        st = mammo_ris_inject.read_ris_state()
        if st.get("ok"):
            ris_line = f"RIS 已連線 · 病歷號：{st.get('patientId') or '未開啟病人'}"
        elif st.get("bridgeRunning"):
            ris_line = f"RIS 狀態：{st.get('message') or st.get('error')}"
        else:
            ris_line = "RIS 未啟動或尚未載入 Java 橋接"

        hmenu = user32.CreatePopupMenu()
        try:
            user32.AppendMenuW(hmenu, MF_STRING | MF_GRAYED, 0, f"{APP_TITLE} v{APP_VERSION}")
            user32.AppendMenuW(hmenu, MF_STRING | MF_GRAYED, 0, ris_line)
            user32.AppendMenuW(
                hmenu, MF_STRING | MF_GRAYED, 0, f"Java 橋接：{self._ris_bridge_status}"
            )
            user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            label = "舊片同步視窗已開啟" if self._prior_window.locked() else f"舊片同步…（{self._prior_status}）"
            user32.AppendMenuW(hmenu, MF_STRING, self._CMD_PRIORS, label)
            user32.AppendMenuW(hmenu, MF_STRING, self._CMD_TEST, "測試 RIS 連線與病歷號讀取")
            user32.AppendMenuW(hmenu, MF_STRING, self._CMD_REPAIR_JAVA, "安裝／修復 Java RIS 外掛")
            user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(hmenu, MF_STRING, self._CMD_QUIT, "結束 Mammo Soon RIS Bridge")

            pt = POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            user32.SetForegroundWindow(self._hwnd)
            cmd = user32.TrackPopupMenu(
                hmenu, TPM_RIGHTBUTTON | TPM_RETURNCMD, pt.x, pt.y, 0, self._hwnd, None
            )
            user32.PostMessageW(self._hwnd, WM_NULL, 0, 0)
            if cmd == self._CMD_TEST:
                threading.Thread(target=self._test_ris_popup, daemon=True).start()
            elif cmd == self._CMD_REPAIR_JAVA:
                threading.Thread(target=self._repair_java_popup, daemon=True).start()
            elif cmd == self._CMD_PRIORS:
                threading.Thread(target=self._open_priors, daemon=True).start()
            elif cmd == self._CMD_QUIT:
                user32.PostQuitMessage(0)
        finally:
            user32.DestroyMenu(hmenu)

    def _test_ris_popup(self) -> None:
        st = mammo_ris_inject.read_ris_state()
        if st.get("ok"):
            anchor_txt = "偵測到預設兩句陰性範本" if st.get("hasBoilerplateAnchor") else "未偵測到兩句陰性範本"
            msg = (
                f"RIS Java 橋接連線正常（Agent v{st.get('agentVersion')}）\n\n"
                f"目前 RIS 病歷號：{st.get('patientId') or '(空白)'}\n"
                f"檢查單號：{st.get('accessionNo') or '(空白)'}\n"
                f"Exam 欄字數：{st.get('reportLen', 0)} 字（{anchor_txt}）"
            )
            user32.MessageBoxW(None, msg, APP_TITLE, 0x00000040)
        else:
            user32.MessageBoxW(None, str(st.get("message") or st.get("error")), APP_TITLE, 0x00000030)

    def _repair_java_popup(self) -> None:
        results = ris_bridge_setup.install_all()
        summary = ris_bridge_setup.summarize(results)
        if summary == "need_admin" and getattr(sys, "frozen", False):
            if ris_bridge_setup.run_elevated(sys.executable, "--install-ris-bridge"):
                summary = "ok"
        self._ris_bridge_status = summary
        msg_map = {
            "ok": "Java 1.4.2 RIS 橋接已安裝／更新，請重新啟動一次 RIS 報告系統。",
            "already": "Java 1.4.2 RIS 橋接已是最新版本。",
            "no_jre": "本機未偵測到 Java 1.4.2 JRE（例如 j2re1.4.2_19）。",
            "pending_ris_running": "RIS 目前開啟中，無法覆寫 JAR；請先關閉 RIS 再試一次。",
            "need_admin": "需要系統管理員權限才能寫入 Program Files (x86)\\Java。",
            "no_bundle": "找不到內建的 RisBridgeAgent.jar。",
        }
        user32.MessageBoxW(None, msg_map.get(summary, f"安裝結果：{summary}"), APP_TITLE, 0x00000040)

    def ris_bridge_install_loop(self) -> None:
        while not self._closing:
            try:
                res = ris_bridge_setup.summarize(ris_bridge_setup.install_all())
            except Exception as exc:
                res = f"error:{exc}"
            self._ris_bridge_status = res
            if res in ("ok", "already", "no_jre", "no_bundle", "need_admin"):
                return
            if res == "pending_ris_running":
                for _ in range(180):
                    if self._closing:
                        return
                    time.sleep(1.0)
                continue
            return

    def _proc(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if msg == WM_TRAYICON:
            if lparam == WM_RBUTTONUP or lparam == WM_LBUTTONDBLCLK:
                self._show_menu()
                return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)


def _settings_dir() -> str:
    """Folder holding the installer's bridge_settings.json (next to the installed exe)."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def acquire_single_instance_mutex() -> Tuple[Optional[int], bool]:
    if sys.platform != "win32":
        return None, False
    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if not handle:
        return None, False
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return None, True
    return int(handle), False


def _is_bridge_running(port: int = BRIDGE_PORT) -> bool:
    try:
        with urllib.request.urlopen(f"http://{BRIDGE_HOST}:{port}/health", timeout=0.6) as resp:
            return resp.status == 200
    except Exception:
        return False


def _launch_minimized() -> None:
    if getattr(sys, "frozen", False):
        cmd = [sys.executable, "--minimized"]
    else:
        cmd = [sys.executable, os.path.abspath(__file__), "--minimized"]
    flags = (
        getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    )
    subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
        close_fds=True,
    )


def run_native_host(port: int = BRIDGE_PORT) -> int:
    """Edge / Chrome Native Messaging entrypoint to wake MammoRisBridge in background."""
    try:
        import msvcrt

        if sys.stdin is not None:
            msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
        if sys.stdout is not None:
            msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)
    except Exception:
        pass

    try:
        if sys.stdin is not None and sys.stdin.buffer is not None:
            hdr = sys.stdin.buffer.read(4)
            if len(hdr) == 4:
                msg_len = struct.unpack("<I", hdr)[0]
                if 0 < msg_len <= 1024 * 1024:
                    sys.stdin.buffer.read(msg_len)
    except Exception:
        pass

    ready = _is_bridge_running(port)
    if not ready:
        try:
            _launch_minimized()
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if _is_bridge_running(port):
                    ready = True
                    break
                time.sleep(0.15)
        except Exception:
            ready = False

    reply = json.dumps({"ok": True, "running": ready}).encode("utf-8")
    try:
        if sys.stdout is not None and sys.stdout.buffer is not None:
            sys.stdout.buffer.write(struct.pack("<I", len(reply)) + reply)
            sys.stdout.buffer.flush()
    except Exception:
        pass
    return 0


def run_self_test() -> int:
    srv = BridgeHttpServer(BRIDGE_HOST, 0)
    tray = Win32TrayApp(srv)
    try:
        srv.start()
        tray.create()
        with urllib.request.urlopen(f"http://{BRIDGE_HOST}:{srv.port}/health", timeout=2.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        assert data.get("ok") is True, f"Unexpected /health payload: {data}"
        print(f"SELF_TEST_OK bridge_port={srv.port} tray_hwnd={tray._hwnd is not None}")
        return 0
    finally:
        tray.destroy()
        srv.stop()


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description=APP_TITLE)
    parser.add_argument("--minimized", action="store_true", help="背景常駐啟動")
    parser.add_argument("--native-host", action="store_true", help="Edge/Chrome Native Messaging 喚醒進入點")
    parser.add_argument("--install-ris-bridge", action="store_true", help="安裝／更新 Java RIS 外掛後結束")
    parser.add_argument("--self-test", action="store_true", help="自我測試 HTTP Bridge 與系統匣後結束")
    parser.add_argument("--prior-sync", action="store_true", help="僅開啟舊片同步，不啟動 RIS 橋接")
    args = parser.parse_args(argv)

    if args.prior_sync:
        from bridge import prior_window
        prior_window.main()
        return 0

    if args.install_ris_bridge:
        res = ris_bridge_setup.summarize(ris_bridge_setup.install_all())
        return 0 if res in ("ok", "already", "no_jre") else 1

    if args.self_test:
        return run_self_test()

    if args.native_host:
        return run_native_host()

    mutex, already_exists = acquire_single_instance_mutex()
    if already_exists:
        if not args.minimized:
            user32.MessageBoxW(None, f"{APP_TITLE} 已經在執行中。", APP_TITLE, 0x00000040)
        return 0

    srv = BridgeHttpServer(BRIDGE_HOST, BRIDGE_PORT)
    tray = Win32TrayApp(srv)
    try:
        srv.start()
        tray.create()
        tray.refresh_priors()
        if ris_bridge_setup.ris_agent_auto_install_enabled(_settings_dir()):
            threading.Thread(target=tray.ris_bridge_install_loop, daemon=True).start()
        else:
            # Installer opted out of the Java bridge: never write to the RIS JRE on our own.
            # The tray menu "安裝／修復 Java RIS 外掛" still installs on explicit request.
            tray._ris_bridge_status = "未自動安裝（可由選單手動安裝）"
        tray.run_loop()
    finally:
        tray.destroy()
        srv.stop()
        if mutex is not None:
            kernel32.CloseHandle(wintypes.HANDLE(mutex))
    return 0


if __name__ == "__main__":
    sys.exit(main())
