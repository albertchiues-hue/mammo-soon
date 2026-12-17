#!/usr/bin/env python3
"""
Install / update RisBridgeAgent.jar (the RIS Java 1.4.2 bridge) shipped with Mammo Soon.

* Targets the Pohai RIS runtime JRE (C:\\Program Files (x86)\\Java\\j2re1.4.2_19 or detected
  1.4.2 runtime JRE; never touches jre6 or the WebStart launcher j2re1.4.2_08).
* Copies the jar into <JRE>\\lib\\ext and registers it in <JRE>\\lib\\accessibility.properties.
* Never touches the jar while that JRE is running (reports ``pending_ris_running``).
* Shares RisBridgeAgent.jar safely with RadSoon and PacsRisGuard via version stamping
  (upgrade-only) and <JRE>\\lib\\risbridge_users\\<owner> markers.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import os
import shutil
import sys
import tempfile
import zipfile
from typing import Dict, List, Optional

try:
    import winreg
except ImportError:  # pragma: no cover
    winreg = None  # type: ignore

AGENT_CLASS = "risbridge.RisBridgeAgent"
JAR_NAME = "RisBridgeAgent.jar"
DEFAULT_JRE_DIR = r"C:\Program Files (x86)\Java\j2re1.4.2_19"
USERS_DIR_NAME = "risbridge_users"
OWNER_MAMMO = "MammoSoon"
OWNER_RADSOON = "RadSoon"
OWNER_GUARD = "PacsRisGuard"


BRIDGE_SETTINGS_NAME = "bridge_settings.json"


def write_bridge_settings(settings_dir: str, ris_agent_auto_install: bool, private_jre: bool = False) -> None:
    """Persist installer choices for the bridge (next to MammoSoonRight.exe)."""
    import json

    path = os.path.join(settings_dir, BRIDGE_SETTINGS_NAME)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"risAgentAutoInstall": bool(ris_agent_auto_install), "risPrivateJre": bool(private_jre)}, f)
    os.replace(tmp, path)


def _read_bridge_settings(settings_dir: str) -> dict:
    import json

    try:
        with open(os.path.join(settings_dir, BRIDGE_SETTINGS_NAME), "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def ris_agent_auto_install_enabled(settings_dir: str) -> bool:
    """Whether the bridge may install/repair RisBridgeAgent.jar on its own.

    Only an explicit installer opt-in enables it; a missing or unreadable settings
    file (source runs, pre-settings installs) means "do not touch the RIS JRE".
    """
    return _read_bridge_settings(settings_dir).get("risAgentAutoInstall") is True


def ris_private_jre_enabled(settings_dir: str) -> bool:
    """Whether the agent goes into the per-user private RIS JRE instead of the system JRE.

    In private mode nothing may touch the system JRE or ask for elevation.
    """
    return _read_bridge_settings(settings_dir).get("risPrivateJre") is True


def _has_valid_jre_ext(jre_dir: Optional[str]) -> bool:
    return bool(jre_dir and os.path.isdir(os.path.join(jre_dir, "lib", "ext")))


def _is_excluded_jre(jre_dir: str) -> bool:
    """Never modify jre6 or the j2re1.4.2_08 WebStart launcher JRE."""
    name = os.path.basename(os.path.normpath(jre_dir)).lower()
    if name == "jre6" or name.startswith("jre6") or "1.6" in name:
        return True
    if name == "j2re1.4.2_08":
        return True
    return False


def _is_legacy_14_jre_path(path: str) -> bool:
    low = path.lower()
    return ("j2re1.4" in low or "jre1.4" in low or "1.4.2" in low) and not _is_excluded_jre(path)


def detect_jre_dirs() -> List[str]:
    """Detect Pohai RIS Java 1.4.2 runtime JRE directory (excluding jre6 and j2re1.4.2_08)."""
    found: List[str] = []

    def _add(path: Optional[str]) -> None:
        if not path:
            return
        norm = os.path.normpath(path)
        if _is_excluded_jre(norm) or not _has_valid_jre_ext(norm):
            return
        if not any(os.path.normcase(existing) == os.path.normcase(norm) for existing in found):
            found.append(norm)

    # 1. Running legacy javaw.exe processes
    for exe in _running_exe_paths(("javaw.exe",)):
        if exe and _is_legacy_14_jre_path(exe):
            bin_dir = os.path.dirname(exe)
            root_dir = os.path.dirname(bin_dir) if bin_dir else ""
            _add(root_dir)

    # 2. Standard Pohai RIS runtime JRE path
    _add(DEFAULT_JRE_DIR)

    # 3. Scan common Java install directories (prefer higher version numbers first)
    for base in (r"C:\Program Files (x86)\Java", r"C:\Program Files\Java", r"C:\Java"):
        if not os.path.isdir(base):
            continue
        try:
            subdirs = sorted(os.listdir(base), reverse=True)
        except OSError:
            continue
        for name in subdirs:
            low = name.lower()
            if low.startswith("j2re1.4") or low.startswith("jre1.4"):
                _add(os.path.join(base, name))

    # 4. Windows JavaSoft JRE 1.4 registry keys (32-bit and 64-bit views)
    if winreg is not None:
        views = (
            getattr(winreg, "KEY_WOW64_32KEY", 0),
            getattr(winreg, "KEY_WOW64_64KEY", 0),
        )
        reg_path = r"SOFTWARE\JavaSoft\Java Runtime Environment"
        for view in views:
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, reg_path, 0, winreg.KEY_READ | view) as rk:
                    idx = 0
                    while True:
                        try:
                            sub_name = winreg.EnumKey(rk, idx)
                            idx += 1
                        except OSError:
                            break
                        if not sub_name.startswith("1.4"):
                            continue
                        try:
                            with winreg.OpenKey(rk, sub_name, 0, winreg.KEY_READ | view) as sub:
                                java_home, _ = winreg.QueryValueEx(sub, "JavaHome")
                                if isinstance(java_home, str):
                                    _add(java_home)
                        except OSError:
                            continue
            except OSError:
                continue

    return found if found else [DEFAULT_JRE_DIR]


def jar_version(path: str) -> int:
    """AGENT_VERSION stamped in the jar; 0 when missing/unreadable."""
    try:
        with zipfile.ZipFile(path) as zf:
            return int(zf.read("risbridge/version.txt").decode("ascii").strip() or "0")
    except Exception:
        return 0


def _users_dir(jre_dir: str) -> str:
    return os.path.join(jre_dir, "lib", USERS_DIR_NAME)


def _add_owner(jre_dir: str, owner: str) -> None:
    d = _users_dir(jre_dir)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, owner), "w", encoding="ascii") as f:
        f.write("uses RisBridgeAgent.jar\n")


def _registry_has(root: int, path: str, views: tuple = (0,)) -> bool:
    if winreg is None:
        return False
    for view in views:
        try:
            with winreg.OpenKey(root, path, 0, winreg.KEY_READ | view):
                return True
        except OSError:
            continue
    return False


def other_owners(jre_dir: str, me: str = OWNER_MAMMO) -> List[str]:
    """Other apps still relying on RisBridgeAgent.jar via markers or uninstall registry."""
    out: List[str] = []
    d = _users_dir(jre_dir)
    if os.path.isdir(d):
        out += [n for n in os.listdir(d) if n != me]
    if winreg is not None:
        wow_views = (
            getattr(winreg, "KEY_WOW64_64KEY", 0),
            getattr(winreg, "KEY_WOW64_32KEY", 0),
        )
        if me != OWNER_GUARD and OWNER_GUARD not in out:
            if _registry_has(
                winreg.HKEY_LOCAL_MACHINE,
                r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\RadSoonPacsRisGuard",
                wow_views,
            ):
                out.append(OWNER_GUARD)
        if me != OWNER_RADSOON and OWNER_RADSOON not in out:
            if _registry_has(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Uninstall\LDCTNoduleHelper",
            ):
                out.append(OWNER_RADSOON)
        if me != OWNER_MAMMO and OWNER_MAMMO not in out:
            if (
                _registry_has(
                    winreg.HKEY_CURRENT_USER,
                    r"Software\Microsoft\Windows\CurrentVersion\Uninstall\MammoSoonRisBridge",
                )
                or _registry_has(
                    winreg.HKEY_LOCAL_MACHINE,
                    r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\MammoSoonRisBridge",
                    wow_views,
                )
            ):
                out.append(OWNER_MAMMO)
    return out


def bundled_jar_path() -> str:
    """Resolve RisBridgeAgent.jar shipped in frozen PyInstaller bundle or source tree."""
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", "")
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        for cand in (
            os.path.join(meipass, "ris_bridge", JAR_NAME) if meipass else "",
            os.path.join(meipass, "payload", JAR_NAME) if meipass else "",
            os.path.join(exe_dir, JAR_NAME),
            os.path.join(exe_dir, "ris_bridge", JAR_NAME),
        ):
            if cand and os.path.isfile(cand):
                return cand
        return os.path.join(exe_dir, JAR_NAME)
    right_pc_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(right_pc_dir, "ris_bridge", "dist", JAR_NAME)


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _props_path(jre_dir: str) -> str:
    return os.path.join(jre_dir, "lib", "accessibility.properties")


def _props_registered(jre_dir: str) -> bool:
    p = _props_path(jre_dir)
    if not os.path.isfile(p):
        return False
    with open(p, "r", encoding="latin-1") as f:
        for ln in f:
            k, sep, v = ln.partition("=")
            if sep and k.strip() == "assistive_technologies":
                if AGENT_CLASS in [x.strip() for x in v.split(",")]:
                    return True
    return False


def _register_props(jre_dir: str) -> None:
    p = _props_path(jre_dir)
    lines: List[str] = []
    if os.path.isfile(p):
        bak = p + ".bak"
        if not os.path.exists(bak):
            shutil.copy2(p, bak)
        with open(p, "r", encoding="latin-1") as f:
            lines = f.read().splitlines()
    out: List[str] = []
    found = False
    for ln in lines:
        k, sep, v = ln.partition("=")
        if sep and k.strip() == "assistive_technologies":
            found = True
            items = [x.strip() for x in v.split(",") if x.strip()]
            if AGENT_CLASS not in items:
                items.append(AGENT_CLASS)
            out.append("assistive_technologies=" + ",".join(items))
        else:
            out.append(ln)
    if not found:
        out.append("assistive_technologies=" + AGENT_CLASS)
    _write_props_atomic(p, out)


def _write_props_atomic(path: str, lines: List[str]) -> None:
    """Rewrite a Java .properties file without ever leaving it truncated.

    Java reads .properties as ISO-8859-1, so we keep that encoding (non-ASCII comments
    survive) and swap the file in with os.replace only after the new copy is fully written.
    """
    data = ("\r\n".join(lines) + ("\r\n" if lines else "")).encode("latin-1")
    fd, tmp = tempfile.mkstemp(prefix="accessibility_", suffix=".tmp", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


def _running_exe_paths(names: tuple = ("java.exe", "javaw.exe")) -> List[str]:
    if sys.platform != "win32":
        return []
    k32 = ctypes.windll.kernel32
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
    if not snap or snap == wintypes.HANDLE(-1).value:
        return []
    paths: List[str] = []
    try:
        pe = _PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = k32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            if pe.szExeFile.lower() in names:
                h = k32.OpenProcess(0x1000, False, pe.th32ProcessID)
                if h:
                    try:
                        buf = ctypes.create_unicode_buffer(1024)
                        size = wintypes.DWORD(len(buf))
                        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                            paths.append(buf.value)
                        else:
                            paths.append("")
                    finally:
                        k32.CloseHandle(h)
                else:
                    paths.append("")
            ok = k32.Process32NextW(snap, ctypes.byref(pe))
    finally:
        k32.CloseHandle(snap)
    return paths


def _jar_locked(path: str) -> bool:
    if sys.platform != "win32" or not os.path.isfile(path):
        return False
    k32 = ctypes.windll.kernel32
    k32.CreateFileW.restype = wintypes.HANDLE
    h = k32.CreateFileW(path, 0x80000000, 0, None, 3, 0, None)
    if not h or h == wintypes.HANDLE(-1).value:
        return k32.GetLastError() == 32
    k32.CloseHandle(h)
    return False


def jre_in_use(jre_dir: str) -> bool:
    prefix = os.path.normcase(os.path.abspath(jre_dir)) + os.sep
    for p in _running_exe_paths():
        if p and os.path.normcase(p).startswith(prefix):
            return True
    return _jar_locked(os.path.join(jre_dir, "lib", "ext", JAR_NAME))


def check(jre_dir: str, jar_src: Optional[str] = None) -> Dict[str, object]:
    jar_src = jar_src or bundled_jar_path()
    jar_dst = os.path.join(jre_dir, "lib", "ext", JAR_NAME)
    st: Dict[str, object] = {
        "jre": jre_dir,
        "jre_exists": os.path.isdir(jre_dir) and not _is_excluded_jre(jre_dir),
        "bundled": os.path.isfile(jar_src),
    }
    if not st["jre_exists"] or not st["bundled"]:
        st["up_to_date"] = False
        return st
    st["bundled_version"] = jar_version(jar_src)
    st["installed_version"] = jar_version(jar_dst) if os.path.isfile(jar_dst) else -1
    st["jar_current"] = os.path.isfile(jar_dst) and (
        st["installed_version"] >= st["bundled_version"] or _sha256(jar_dst) == _sha256(jar_src)
    )
    st["props_ok"] = _props_registered(jre_dir)
    st["up_to_date"] = bool(st["jar_current"] and st["props_ok"])
    return st


def install_into(jre_dir: str, jar_src: Optional[str] = None, owner: str = OWNER_MAMMO) -> str:
    """Returns: ok | already | no_jre | no_bundle | pending_ris_running | need_admin | error:<msg>"""
    jar_src = jar_src or bundled_jar_path()
    st = check(jre_dir, jar_src)
    if not st["jre_exists"]:
        return "no_jre"
    if not st["bundled"]:
        return "no_bundle"
    try:
        if not os.path.isfile(os.path.join(_users_dir(jre_dir), owner)):
            _add_owner(jre_dir, owner)
    except PermissionError:
        if st["up_to_date"]:
            return "already"
        return "need_admin"
    except Exception:
        pass
    if st["up_to_date"]:
        return "already"
    try:
        if not st.get("jar_current"):
            if jre_in_use(jre_dir):
                return "pending_ris_running"
            ext_dir = os.path.join(jre_dir, "lib", "ext")
            os.makedirs(ext_dir, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix="RisBridgeAgent_", suffix=".tmp", dir=ext_dir)
            os.close(fd)
            try:
                shutil.copyfile(jar_src, tmp)
                os.replace(tmp, os.path.join(ext_dir, JAR_NAME))
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
        if not _props_registered(jre_dir):
            _register_props(jre_dir)
        return "ok"
    except PermissionError:
        return "need_admin"
    except Exception as exc:
        return f"error:{exc}"


def install_all(jar_src: Optional[str] = None, jre_dirs: Optional[List[str]] = None) -> Dict[str, str]:
    targets = jre_dirs if jre_dirs is not None else detect_jre_dirs()
    return {d: install_into(d, jar_src) for d in targets}


def _unregister_props(jre_dir: str) -> None:
    p = _props_path(jre_dir)
    if not os.path.isfile(p):
        return
    with open(p, "r", encoding="latin-1") as f:
        lines = f.read().splitlines()
    out: List[str] = []
    for ln in lines:
        k, sep, v = ln.partition("=")
        if sep and k.strip() == "assistive_technologies":
            items = [x.strip() for x in v.split(",") if x.strip() and x.strip() != AGENT_CLASS]
            if items:
                out.append("assistive_technologies=" + ",".join(items))
            continue
        out.append(ln)
    _write_props_atomic(p, out)


def uninstall_from(jre_dir: str, owner: str = OWNER_MAMMO) -> str:
    """Drop our owner marker; delete jar only when no other app relies on it."""
    if not os.path.isdir(jre_dir) or _is_excluded_jre(jre_dir):
        return "not_installed"
    try:
        marker = os.path.join(_users_dir(jre_dir), owner)
        if os.path.isfile(marker):
            os.remove(marker)
        others = other_owners(jre_dir, owner)
        if others:
            return "kept_for:" + ",".join(sorted(set(others)))
        jar = os.path.join(jre_dir, "lib", "ext", JAR_NAME)
        if os.path.isfile(jar):
            if jre_in_use(jre_dir):
                return "pending_ris_running"
            os.remove(jar)
        _unregister_props(jre_dir)
        try:
            os.rmdir(_users_dir(jre_dir))
        except OSError:
            pass
        return "removed"
    except PermissionError:
        return "need_admin"
    except Exception as exc:
        return f"error:{exc}"


def uninstall_all(jre_dirs: Optional[List[str]] = None) -> Dict[str, str]:
    targets = jre_dirs if jre_dirs is not None else detect_jre_dirs()
    return {d: uninstall_from(d) for d in targets}


def run_elevated(exe: str, args: str, wait_ms: int = 60000) -> bool:
    """Run an executable elevated via UAC and return True when exit code is 0."""
    if sys.platform != "win32":
        return False

    class SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("fMask", ctypes.c_ulong),
            ("hwnd", wintypes.HWND),
            ("lpVerb", wintypes.LPCWSTR),
            ("lpFile", wintypes.LPCWSTR),
            ("lpParameters", wintypes.LPCWSTR),
            ("lpDirectory", wintypes.LPCWSTR),
            ("nShow", ctypes.c_int),
            ("hInstApp", wintypes.HINSTANCE),
            ("lpIDList", ctypes.c_void_p),
            ("lpClass", wintypes.LPCWSTR),
            ("hkeyClass", wintypes.HKEY),
            ("dwHotKey", wintypes.DWORD),
            ("hIconOrMonitor", wintypes.HANDLE),
            ("hProcess", wintypes.HANDLE),
        ]

    sei = SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(sei)
    sei.fMask = 0x00000040  # SEE_MASK_NOCLOSEPROCESS
    sei.lpVerb = "runas"
    sei.lpFile = exe
    sei.lpParameters = args
    sei.nShow = 0
    if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(sei)) or not sei.hProcess:
        return False
    try:
        ctypes.windll.kernel32.WaitForSingleObject(sei.hProcess, wait_ms)
        code = wintypes.DWORD(1)
        ctypes.windll.kernel32.GetExitCodeProcess(sei.hProcess, ctypes.byref(code))
        return code.value == 0
    finally:
        ctypes.windll.kernel32.CloseHandle(sei.hProcess)


def summarize(results: Dict[str, str]) -> str:
    vals = set(results.values())
    if vals <= {"ok", "already", "no_jre"}:
        return "ok" if "ok" in vals else ("already" if "already" in vals else "no_jre")
    for key in ("need_admin", "pending_ris_running", "no_bundle"):
        if key in vals:
            return key
    return next((v for v in results.values() if v.startswith("error")), "error:unknown")


if __name__ == "__main__":
    import json

    res = install_all()
    print(json.dumps(res, ensure_ascii=False, indent=2))
    sys.exit(0 if summarize(res) in ("ok", "already", "no_jre") else 1)
