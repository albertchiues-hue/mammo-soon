#!/usr/bin/env python3
"""
Mammo Soon Right-PC RIS Bridge Installer
----------------------------------------
Single-file HKCU installer (with optional UAC elevation only when writing
RisBridgeAgent.jar into Program Files (x86)\\Java\\j2re1.4.2_19):
  1. Installs MammoRisBridge.exe, RisBridgeAgent.jar, ris_selectors.json,
     and chrome-extension/ into %LOCALAPPDATA%\\MammoSoonRisBridge.
  2. Registers Microsoft Edge & Google Chrome Native Messaging Host
     (auto-launches MammoRisBridge when mammo.html triggers RIS status/inject).
  3. Installs/upgrades bundled RisBridgeAgent.jar into the Pohai RIS Java 1.4.2 JRE
     (never touches jre6 or j2re1.4.2_08; shares safely with RadSoon/PacsRisGuard).
  4. Optionally adds Windows HKCU startup background run & Desktop shortcut.
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import json
import os
import shutil
import subprocess
import sys
import time
import tkinter as tk
from typing import Dict, List, Optional, Sequence, Tuple

try:
    import winreg
except ImportError:  # pragma: no cover
    winreg = None  # type: ignore

_INST_DIR = os.path.dirname(os.path.abspath(__file__))
_RIGHT_PC_DIR = os.path.dirname(_INST_DIR)
if _RIGHT_PC_DIR not in sys.path:
    sys.path.insert(0, _RIGHT_PC_DIR)
from bridge import ris_bridge_setup


APP_NAME = "Mammo Soon RIS Bridge"
APP_VERSION = "1.3.2"
RUN_VALUE_NAME = "MammoSoonRisBridge"
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\MammoSoonRisBridge"
NATIVE_HOST_NAME = "com.pohai.mammo_soon_bridge"
EXTENSION_ID = "amajnalemjbndabgoodlpbfejkepdeke"

THEME = {
    "bg": "#F4F7FA",
    "surface": "#FFFFFF",
    "surface_hover": "#EEF2F6",
    "input_bg": "#FFFFFF",
    "border": "#CBD5E1",
    "text": "#0F172A",
    "text_muted": "#475569",
    "accent": "#0284C7",
    "accent_hover": "#0369A1",
    "accent_fg": "#FFFFFF",
    "accent_soft": "#E0F2FE",
    "ok": "#047857",
    "warn": "#B45309",
    "error": "#DC2626",
}

RIS_BRIDGE_STATUS_TEXT = {
    "ok": "內附 Java 1.4.2 RIS 橋接已安裝／更新（若 RIS 開啟中請重開 RIS 一次）",
    "already": "Java 1.4.2 RIS 橋接已是最新版",
    "no_jre": "本機未偵測到 RIS 用的 Java 1.4.2（已略過 Java 橋接安裝）",
    "pending_ris_running": "RIS 目前開啟中：背景服務將於關閉 RIS 後自動更新 Java 橋接",
    "need_admin": "Java 1.4.2 資料夾需要系統管理員權限，請按右鍵以系統管理員身分再安裝一次",
    "no_bundle": "安裝封包缺少 RisBridgeAgent.jar",
}


INSTALL_MANIFEST_NAME = "mammo_soon_install.json"
# Files earlier versions installed before the manifest existed (fallback for uninstall).
_LEGACY_INSTALLED_FILES = (
    "MammoRisBridge.exe",
    "RisBridgeAgent.jar",
    "ris_selectors.json",
    "MammoSoon-RightPC-Setup.exe",
    "native_host.bat",
    "native_host.json",
)


def _rel_files_under(root: str, rel_prefix: str) -> List[str]:
    out: List[str] = []
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            rel = os.path.relpath(os.path.join(dirpath, name), root)
            out.append(os.path.normpath(os.path.join(rel_prefix, rel)))
    return out


def _resolve_inside(install_dir: str, rel: str) -> Optional[str]:
    """Absolute path of rel inside install_dir, or None if it escapes the folder."""
    base = os.path.normcase(os.path.abspath(install_dir))
    full = os.path.abspath(os.path.join(install_dir, rel))
    try:
        if os.path.commonpath([base, os.path.normcase(full)]) != base or os.path.normcase(full) == base:
            return None
    except ValueError:
        return None
    return full


def _read_install_manifest(install_dir: str) -> Optional[List[str]]:
    try:
        with open(os.path.join(install_dir, INSTALL_MANIFEST_NAME), "r", encoding="utf-8") as f:
            data = json.load(f)
        files = data.get("files") if isinstance(data, dict) else None
        return [str(x) for x in files] if isinstance(files, list) else None
    except (OSError, ValueError):
        return None


def _write_install_manifest(install_dir: str, files: Sequence[str]) -> None:
    previous = _read_install_manifest(install_dir) or []
    merged = sorted({os.path.normpath(p) for p in list(previous) + list(files)})
    path = os.path.join(install_dir, INSTALL_MANIFEST_NAME)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"app": APP_NAME, "version": APP_VERSION, "files": merged}, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _installed_files_for_uninstall(install_dir: str) -> List[str]:
    files = _read_install_manifest(install_dir)
    if files is not None:
        return files
    # Pre-manifest install: only our own fixed file names, plus the extension folder
    # when it is recognisably ours.
    files = list(_LEGACY_INSTALLED_FILES) + [ris_bridge_setup.BRIDGE_SETTINGS_NAME]
    ext_dir = os.path.join(install_dir, "chrome-extension")
    try:
        with open(os.path.join(ext_dir, "manifest.json"), "r", encoding="utf-8") as f:
            if json.load(f).get("name") == "Mammo Soon":
                files += _rel_files_under(ext_dir, "chrome-extension")
    except (OSError, ValueError, AttributeError):
        pass
    return files


def default_install_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
    return os.path.join(base, "MammoSoonRisBridge")


def desktop_shortcut_path() -> str:
    desktop = os.path.join(os.path.expanduser("~"), "Desktop")
    return os.path.join(desktop, f"{APP_NAME}.lnk")


def build_native_host_manifest(install_dir: str) -> Dict[str, object]:
    return {
        "name": NATIVE_HOST_NAME,
        "description": "Mammo Soon RIS Bridge Native Launcher",
        "path": os.path.join(install_dir, "native_host.bat"),
        "type": "stdio",
        "allowed_origins": [f"chrome-extension://{EXTENSION_ID}/"],
    }


def _payload_paths() -> Tuple[str, str, str, str]:
    """Return (bridge_exe_src, ext_dir_src, jar_src, selectors_src)."""
    if getattr(sys, "frozen", False):
        base = os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(sys.executable)), "payload")
        return (
            os.path.join(base, "MammoRisBridge.exe"),
            os.path.join(base, "chrome-extension"),
            os.path.join(base, "RisBridgeAgent.jar"),
            os.path.join(base, "ris_selectors.json"),
        )
    right_pc_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    repo_root = os.path.dirname(right_pc_dir)
    return (
        os.path.join(repo_root, "dist", "MammoRisBridge.exe"),
        os.path.join(right_pc_dir, "chrome-extension"),
        os.path.join(right_pc_dir, "ris_bridge", "dist", "RisBridgeAgent.jar"),
        os.path.join(right_pc_dir, "ris_bridge", "ris_selectors.json"),
    )


def _stop_running_bridge() -> None:
    if sys.platform != "win32":
        return
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        subprocess.run(
            ["taskkill", "/IM", "MammoRisBridge.exe", "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            timeout=5,
        )
    except Exception:
        pass


def _cleanup_old_backups(dst: str) -> None:
    parent = os.path.dirname(dst)
    prefix = os.path.basename(dst) + ".old."
    if not parent or not os.path.isdir(parent):
        return
    try:
        for name in os.listdir(parent):
            if name.startswith(prefix):
                try:
                    os.remove(os.path.join(parent, name))
                except OSError:
                    pass
    except OSError:
        pass


def _safe_copy_exe(src: str, dst: str) -> None:
    _cleanup_old_backups(dst)
    for attempt in range(3):
        try:
            shutil.copy2(src, dst)
            return
        except PermissionError:
            _stop_running_bridge()
            time.sleep(0.25)
            if attempt == 2:
                break

    if os.path.exists(dst):
        backup = f"{dst}.old.{os.getpid()}.{int(time.time() * 1000)}"
        os.rename(dst, backup)
        shutil.copy2(src, dst)
        _stop_running_bridge()
        try:
            os.remove(backup)
        except OSError:
            pass
    else:
        shutil.copy2(src, dst)


def _write_hkcu_str(subkey: str, value_name: Optional[str], value_data: str) -> None:
    if winreg is None:
        return
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, subkey) as key:
        winreg.SetValueEx(key, value_name or "", 0, winreg.REG_SZ, value_data)


def _delete_hkcu_value(subkey: str, value_name: str) -> None:
    if winreg is None:
        return
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, value_name)
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _delete_hkcu_tree(subkey: str) -> None:
    if winreg is None:
        return
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_ALL_ACCESS) as key:
            while True:
                try:
                    child = winreg.EnumKey(key, 0)
                    _delete_hkcu_tree(f"{subkey}\\{child}")
                except OSError:
                    break
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, subkey)
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _refresh_shell_icon_cache(paths: Optional[Sequence[str]] = None) -> None:
    if sys.platform != "win32":
        return
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        for p in paths or ():
            if p and os.path.exists(p):
                shell32.SHChangeNotify(0x00002000, 0x0005 | 0x1000, ctypes.c_wchar_p(os.path.abspath(p)), None)
        shell32.SHChangeNotify(0x08000000, 0x0000 | 0x1000, None, None)
    except Exception:
        pass


def _create_desktop_shortcut(target_exe: str, work_dir: str, lnk_path: str) -> None:
    if os.path.isfile(lnk_path):
        try:
            os.remove(lnk_path)
        except OSError:
            pass
    esc = lambda s: s.replace("'", "''")
    ps_script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$sc = $ws.CreateShortcut('{esc(lnk_path)}'); "
        f"$sc.TargetPath = '{esc(target_exe)}'; "
        f"$sc.Arguments = '--minimized'; "
        f"$sc.WorkingDirectory = '{esc(work_dir)}'; "
        f"$sc.IconLocation = '{esc(target_exe)},0'; "
        f"$sc.Description = '{esc(APP_NAME)}'; "
        "$sc.Save()"
    )
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
        check=True,
    )


def install_ris_bridge(jar_src: Optional[str] = None, allow_elevate: bool = False) -> str:
    """Install bundled RisBridgeAgent.jar into detected Java 1.4.2 RIS JRE."""
    try:
        res = ris_bridge_setup.summarize(ris_bridge_setup.install_all(jar_src=jar_src))
    except Exception as exc:
        return f"error:{exc}"
    if res == "need_admin" and allow_elevate and getattr(sys, "frozen", False):
        if ris_bridge_setup.run_elevated(sys.executable, "--install-ris-bridge"):
            return "ok"
    return res


def perform_install(
    install_dir: str,
    enable_startup: bool = True,
    create_shortcut: bool = True,
    install_jre_bridge: bool = True,
    launch_after: bool = True,
    elevate_ris_bridge: bool = False,
    register_system: bool = True,
) -> Dict[str, str]:
    install_dir = os.path.abspath(install_dir)
    exe_src, ext_src, jar_src, sel_src = _payload_paths()
    if not os.path.isfile(exe_src):
        raise FileNotFoundError(f"找不到主程式檔案：{exe_src}")
    if not os.path.isdir(ext_src):
        raise FileNotFoundError(f"找不到擴充功能資料夾：{ext_src}")
    if not os.path.isfile(jar_src):
        raise FileNotFoundError(f"找不到內附 Java 橋接檔：{jar_src}")

    os.makedirs(install_dir, exist_ok=True)
    bat_path = os.path.join(install_dir, "native_host.bat")
    if os.path.exists(bat_path):
        try:
            with open(bat_path, "w", encoding="utf-8") as f:
                f.write("@echo off\r\nexit /b 0\r\n")
        except OSError:
            pass

    if register_system:
        _stop_running_bridge()

    exe_dst = os.path.join(install_dir, "MammoRisBridge.exe")
    _safe_copy_exe(exe_src, exe_dst)

    jar_dst = os.path.join(install_dir, "RisBridgeAgent.jar")
    shutil.copy2(jar_src, jar_dst)

    if os.path.isfile(sel_src):
        shutil.copy2(sel_src, os.path.join(install_dir, "ris_selectors.json"))

    ext_dst = os.path.join(install_dir, "chrome-extension")
    shutil.copytree(ext_src, ext_dst, dirs_exist_ok=True)

    setup_dst = os.path.join(install_dir, "MammoSoon-RightPC-Setup.exe")
    if register_system and getattr(sys, "frozen", False) and os.path.abspath(sys.executable).lower() != setup_dst.lower():
        try:
            _safe_copy_exe(sys.executable, setup_dst)
        except Exception:
            pass

    with open(bat_path, "w", encoding="utf-8") as f:
        f.write('@echo off\r\n"%~dp0MammoRisBridge.exe" --native-host\r\n')

    manifest_path = os.path.join(install_dir, "native_host.json")
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(build_native_host_manifest(install_dir), f, ensure_ascii=False, indent=2)

    # Persist the Java opt-in so the bridge's startup auto-install/repair honours it.
    ris_bridge_setup.write_bridge_settings(install_dir, ris_agent_auto_install=install_jre_bridge)

    # Record exactly what we put here, so uninstall never touches pre-existing files.
    installed = [
        "MammoRisBridge.exe",
        "RisBridgeAgent.jar",
        "native_host.bat",
        "native_host.json",
        ris_bridge_setup.BRIDGE_SETTINGS_NAME,
    ]
    if os.path.isfile(sel_src):
        installed.append("ris_selectors.json")
    if os.path.isfile(setup_dst):
        installed.append("MammoSoon-RightPC-Setup.exe")
    installed += _rel_files_under(ext_src, "chrome-extension")
    _write_install_manifest(install_dir, installed)

    if register_system:
        _write_hkcu_str(rf"Software\Microsoft\Edge\NativeMessagingHosts\{NATIVE_HOST_NAME}", None, manifest_path)
        _write_hkcu_str(rf"Software\Google\Chrome\NativeMessagingHosts\{NATIVE_HOST_NAME}", None, manifest_path)

        run_key = r"Software\Microsoft\Windows\CurrentVersion\Run"
        if enable_startup:
            _write_hkcu_str(run_key, RUN_VALUE_NAME, f'"{exe_dst}" --minimized')
        else:
            _delete_hkcu_value(run_key, RUN_VALUE_NAME)

        uninstall_cmd = (
            f'"{setup_dst}" --uninstall'
            if os.path.isfile(setup_dst)
            else f'"{sys.executable}" "{os.path.abspath(__file__)}" --uninstall'
        )
        _write_hkcu_str(UNINSTALL_KEY, "DisplayName", APP_NAME)
        _write_hkcu_str(UNINSTALL_KEY, "DisplayVersion", APP_VERSION)
        _write_hkcu_str(UNINSTALL_KEY, "Publisher", "Mammo Soon")
        _write_hkcu_str(UNINSTALL_KEY, "InstallLocation", install_dir)
        _write_hkcu_str(UNINSTALL_KEY, "DisplayIcon", f'"{exe_dst}",0')
        _write_hkcu_str(UNINSTALL_KEY, "UninstallString", uninstall_cmd)

        shortcut_path = desktop_shortcut_path()
        if create_shortcut:
            try:
                _create_desktop_shortcut(exe_dst, install_dir, shortcut_path)
            except Exception:
                pass

        _refresh_shell_icon_cache([exe_dst, shortcut_path])

    ris_bridge_status = "skipped"
    if install_jre_bridge:
        ris_bridge_status = install_ris_bridge(jar_src=jar_dst, allow_elevate=elevate_ris_bridge)

    if launch_after:
        flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
        subprocess.Popen([exe_dst, "--minimized"], cwd=install_dir, creationflags=flags, close_fds=True)

    return {
        "install_dir": install_dir,
        "exe_path": exe_dst,
        "ext_dir": ext_dst,
        "jar_path": jar_dst,
        "manifest_path": manifest_path,
        "ris_bridge": ris_bridge_status,
    }


def perform_uninstall(
    install_dir: Optional[str] = None,
    remove_jre_bridge: bool = True,
    elevate_ris_bridge: bool = True,
) -> None:
    _stop_running_bridge()

    if not install_dir and winreg is not None:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY) as key:
                val, _ = winreg.QueryValueEx(key, "InstallLocation")
                install_dir = str(val)
        except Exception:
            install_dir = default_install_dir()
    elif not install_dir:
        install_dir = default_install_dir()

    _delete_hkcu_tree(rf"Software\Microsoft\Edge\NativeMessagingHosts\{NATIVE_HOST_NAME}")
    _delete_hkcu_tree(rf"Software\Google\Chrome\NativeMessagingHosts\{NATIVE_HOST_NAME}")
    _delete_hkcu_value(r"Software\Microsoft\Windows\CurrentVersion\Run", RUN_VALUE_NAME)
    _delete_hkcu_tree(UNINSTALL_KEY)

    if remove_jre_bridge:
        try:
            res = ris_bridge_setup.summarize(ris_bridge_setup.uninstall_all())
            if res == "need_admin" and elevate_ris_bridge and getattr(sys, "frozen", False):
                ris_bridge_setup.run_elevated(sys.executable, "--uninstall-ris-bridge")
        except Exception:
            pass

    lnk = desktop_shortcut_path()
    if os.path.isfile(lnk):
        try:
            os.remove(lnk)
        except Exception:
            pass

    if install_dir and os.path.isdir(install_dir):
        remove_installed_files(install_dir)


def remove_installed_files(install_dir: str) -> None:
    """Delete only files this installer created; keep anything else in the folder.

    The folder itself is removed only once it is empty.
    """
    norm_dir = os.path.abspath(install_dir)
    self_exe = os.path.abspath(sys.executable) if getattr(sys, "frozen", False) else ""
    defer_self = False
    parents = set()

    rels = _installed_files_for_uninstall(norm_dir)
    try:
        # Leftover "<exe>.old.<pid>.<ms>" backups from in-place upgrades are ours too
        rels += [n for n in os.listdir(norm_dir) if n.startswith("MammoRisBridge.exe.old.")]
    except OSError:
        pass

    for rel in rels:
        full = _resolve_inside(norm_dir, rel)
        if not full or not os.path.isfile(full):
            continue
        if self_exe and os.path.normcase(full) == os.path.normcase(self_exe):
            defer_self = True
            continue
        try:
            os.remove(full)
        except OSError:
            continue
        parent = os.path.dirname(full)
        while os.path.normcase(parent) != os.path.normcase(norm_dir) and parent.startswith(norm_dir):
            parents.add(parent)
            parent = os.path.dirname(parent)

    # Remove our now-empty subfolders, deepest first; non-empty ones stay
    for d in sorted(parents, key=len, reverse=True):
        try:
            os.rmdir(d)
        except OSError:
            pass
    try:
        os.remove(os.path.join(norm_dir, INSTALL_MANIFEST_NAME))
    except OSError:
        pass

    if defer_self:
        # The running setup exe cannot delete itself; rmdir without /s only removes an empty folder
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        cmd = f'ping -n 2 127.0.0.1 >nul & del /f /q "{self_exe}" & rmdir "{norm_dir}"'
        subprocess.Popen(["cmd", "/c", cmd], creationflags=flags, close_fds=True)
    else:
        try:
            os.rmdir(norm_dir)
        except OSError:
            pass


def _asset_path(filename: str) -> str:
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    for cand in (
        os.path.join(base, "assets", filename),
        os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "workstation", filename),
    ):
        if os.path.isfile(cand):
            return cand
    return os.path.join(base, "assets", filename)


_dpi_initialized = False


def _enable_dpi_awareness() -> None:
    global _dpi_initialized
    if _dpi_initialized or sys.platform != "win32":
        return
    _dpi_initialized = True
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    try:
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except Exception:
        pass
    try:
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
        shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
        shcore.SetProcessDpiAwareness.restype = ctypes.c_long
        shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


def _get_cursor_monitor_dpi() -> int:
    if sys.platform != "win32":
        return 96
    try:
        class _POINT(ctypes.Structure):
            _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
        pt = _POINT()
        if not user32.GetCursorPos(ctypes.byref(pt)):
            pt = _POINT(0, 0)
        hmon = user32.MonitorFromPoint(pt, 2)
        if hmon:
            dx, dy = ctypes.c_uint(96), ctypes.c_uint(96)
            if shcore.GetDpiForMonitor(hmon, 0, ctypes.byref(dx), ctypes.byref(dy)) == 0 and dx.value >= 96:
                return int(dx.value)
    except Exception:
        pass
    return 96


def _apply_light_titlebar(root: tk.Tk) -> None:
    if sys.platform != "win32":
        return
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    try:
        root.update_idletasks()
        hwnd = user32.GetParent(wintypes.HWND(root.winfo_id())) or wintypes.HWND(root.winfo_id())
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        dark = ctypes.c_int(0)
        for attr in (20, 19):
            if dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(dark), ctypes.sizeof(dark)) == 0:
                break
    except Exception:
        pass


def open_edge_extensions() -> None:
    for path in (
        os.path.join(os.environ.get("PROGRAMFILES(X86)", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(os.environ.get("PROGRAMFILES", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
    ):
        if path and os.path.isfile(path):
            subprocess.Popen([path, "edge://extensions/"])
            return
    try:
        os.startfile("microsoft-edge:edge://extensions/")
    except Exception:
        pass


class InstallerApp:
    def __init__(self, uninstall_mode: bool = False) -> None:
        _enable_dpi_awareness()
        self._dpi = _get_cursor_monitor_dpi()
        self._scale = max(1.0, min(3.0, self._dpi / 96.0))
        self.root = tk.Tk()
        self.root.title(f"{APP_NAME} v{APP_VERSION} 安裝程式")
        self.root.resizable(False, False)
        self.root.configure(bg=THEME["bg"])
        ico_path = _asset_path("mammo_soon.ico")
        if os.path.isfile(ico_path):
            try:
                self.root.iconbitmap(ico_path)
            except Exception:
                pass
        _apply_light_titlebar(self.root)

        self.dir_var = tk.StringVar(value=default_install_dir())
        self.jre_bridge_var = tk.BooleanVar(value=True)
        self.startup_var = tk.BooleanVar(value=True)
        self.shortcut_var = tk.BooleanVar(value=True)
        self.status_var = tk.StringVar(value="")

        self.outer = tk.Frame(self.root, bg=THEME["bg"], padx=self._px(20), pady=self._px(18))
        self.outer.pack(fill="both", expand=True)

        if uninstall_mode:
            self._show_uninstall_view()
        else:
            self._show_install_view()

    def _px(self, val: int) -> int:
        return 0 if val <= 0 else max(1, int(round(val * self._scale)))

    def _font(self, family: str, pt_at_96: int, *styles: str) -> Tuple[object, ...]:
        px_size = max(9, int(round(pt_at_96 * (4.0 / 3.0) * self._scale)))
        return (family, -px_size, *styles)

    def _fit_geometry(self) -> None:
        self.root.update_idletasks()
        w = max(self._px(520), self.root.winfo_reqwidth())
        h = max(self._px(450), self.root.winfo_reqheight())
        self.root.geometry(f"{w}x{h}")

    def _clear_outer(self) -> None:
        for child in self.outer.winfo_children():
            child.destroy()

    def _jre_summary_line(self) -> Tuple[str, str]:
        jre_dirs = ris_bridge_setup.detect_jre_dirs()
        target = jre_dirs[0]
        jar_src = _payload_paths()[2]
        st = ris_bridge_setup.check(target, jar_src)
        if not st.get("jre_exists"):
            return f"未偵測到 Java 1.4.2 ({target})", THEME["warn"]
        if st.get("up_to_date"):
            return f"Java 1.4.2 ({target}) — 已安裝 RIS 橋接", THEME["ok"]
        return f"Java 1.4.2 ({target}) — 將安裝內附 RisBridgeAgent.jar", THEME["accent"]

    def _show_install_view(self) -> None:
        self._clear_outer()
        font_title = self._font("Segoe UI", 15, "bold")
        font_ui = self._font("Microsoft JhengHei UI", 10)
        font_bold = self._font("Microsoft JhengHei UI", 10, "bold")
        font_small = self._font("Microsoft JhengHei UI", 9)

        tk.Label(self.outer, text=f"{APP_NAME} 安裝精靈", font=font_title, fg=THEME["text"], bg=THEME["bg"]).pack(anchor="w")
        tk.Label(
            self.outer,
            text="mammo.html 結構化報告自動注入 Java RIS · 自帶所需 Java 1.4 橋接檔",
            font=font_small,
            fg=THEME["text_muted"],
            bg=THEME["bg"],
        ).pack(anchor="w", pady=(self._px(2), self._px(14)))

        card = tk.Frame(
            self.outer,
            bg=THEME["surface"],
            highlightthickness=1,
            highlightbackground=THEME["border"],
            padx=self._px(14),
            pady=self._px(12),
        )
        card.pack(fill="x", pady=(0, self._px(12)))

        tk.Label(card, text="安裝位置", font=font_small, fg=THEME["text_muted"], bg=THEME["surface"]).pack(anchor="w")
        tk.Entry(
            card,
            textvariable=self.dir_var,
            font=self._font("Segoe UI", 9),
            bg=THEME["input_bg"],
            fg=THEME["text"],
            insertbackground=THEME["accent"],
            relief="flat",
            highlightthickness=1,
            highlightbackground=THEME["border"],
        ).pack(fill="x", ipady=self._px(5), pady=(self._px(4), self._px(10)))

        jre_txt, jre_col = self._jre_summary_line()
        tk.Label(
            card,
            text=jre_txt,
            font=font_small,
            fg=jre_col,
            bg=THEME["surface"],
            anchor="w",
            wraplength=self._px(450),
            justify="left",
        ).pack(fill="x", pady=(0, self._px(8)))

        for txt, var in (
            ("安裝內附 Java 1.4.2 RIS 橋接 (RisBridgeAgent.jar，不影響 jre6)", self.jre_bridge_var),
            ("開機時自動在背景常駐（支援 Edge 開啟 mammo.html 自動喚醒）", self.startup_var),
            ("建立桌面捷徑", self.shortcut_var),
        ):
            tk.Checkbutton(
                card,
                text=txt,
                variable=var,
                font=font_small,
                bg=THEME["surface"],
                fg=THEME["text"],
                selectcolor=THEME["input_bg"],
                activebackground=THEME["surface"],
                activeforeground=THEME["text"],
                cursor="hand2",
            ).pack(anchor="w", pady=(0, self._px(2)))

        tk.Label(
            self.outer,
            textvariable=self.status_var,
            font=font_small,
            fg=THEME["error"],
            bg=THEME["bg"],
            wraplength=self._px(475),
            justify="left",
            anchor="w",
        ).pack(fill="x", pady=(0, self._px(8)))

        btn_row = tk.Frame(self.outer, bg=THEME["bg"])
        btn_row.pack(fill="x", side="bottom")

        tk.Button(
            btn_row,
            text="立即安裝並啟動",
            command=self._do_install,
            font=font_bold,
            bg=THEME["accent"],
            fg=THEME["accent_fg"],
            activebackground=THEME["accent_hover"],
            activeforeground=THEME["accent_fg"],
            relief="flat",
            pady=self._px(8),
            cursor="hand2",
        ).pack(side="left", fill="x", expand=True, padx=(0, self._px(8)))

        tk.Button(
            btn_row,
            text="解除安裝",
            command=self._show_uninstall_view,
            font=font_ui,
            bg=THEME["surface"],
            fg=THEME["text_muted"],
            activebackground=THEME["surface_hover"],
            activeforeground=THEME["text"],
            relief="flat",
            highlightthickness=1,
            highlightbackground=THEME["border"],
            padx=self._px(12),
            pady=self._px(8),
            cursor="hand2",
        ).pack(side="right")
        self._fit_geometry()

    def _do_install(self) -> None:
        try:
            res = perform_install(
                self.dir_var.get().strip() or default_install_dir(),
                enable_startup=bool(self.startup_var.get()),
                create_shortcut=bool(self.shortcut_var.get()),
                install_jre_bridge=bool(self.jre_bridge_var.get()),
                launch_after=True,
                elevate_ris_bridge=True,
            )
            self._show_done_view(res)
        except Exception as exc:
            self.status_var.set(f"安裝失敗：{exc}")

    def _show_done_view(self, res: Dict[str, str]) -> None:
        self._clear_outer()
        font_title = self._font("Segoe UI", 15, "bold")
        font_bold = self._font("Microsoft JhengHei UI", 10, "bold")
        font_small = self._font("Microsoft JhengHei UI", 9)

        tk.Label(self.outer, text="安裝完成", font=font_title, fg=THEME["ok"], bg=THEME["bg"]).pack(anchor="w")
        tk.Label(
            self.outer,
            text="MammoRisBridge 已在背景啟動。接下來只要在 Edge 載入（或重新載入）一次擴充功能即可。",
            font=font_small,
            fg=THEME["text_muted"],
            bg=THEME["bg"],
            wraplength=self._px(475),
            justify="left",
        ).pack(anchor="w", pady=(self._px(4), self._px(4)))

        ris_status = str(res.get("ris_bridge") or "")
        ris_ok = ris_status in ("ok", "already", "no_jre", "skipped")
        ris_msg = "已略過 Java RIS 橋接安裝" if ris_status == "skipped" else RIS_BRIDGE_STATUS_TEXT.get(
            ris_status, f"RIS Java 外掛安裝結果：{ris_status}"
        )
        tk.Label(
            self.outer,
            text=ris_msg,
            font=font_small,
            fg=THEME["ok"] if ris_ok else THEME["warn"],
            bg=THEME["bg"],
            wraplength=self._px(475),
            justify="left",
        ).pack(anchor="w", pady=(0, self._px(12)))

        card = tk.Frame(
            self.outer,
            bg=THEME["surface"],
            highlightthickness=1,
            highlightbackground=THEME["border"],
            padx=self._px(14),
            pady=self._px(12),
        )
        card.pack(fill="x", pady=(0, self._px(12)))

        tk.Label(card, text="Edge 擴充功能資料夾（已綁定固定 ID）：", font=font_small, fg=THEME["text_muted"], bg=THEME["surface"]).pack(anchor="w")
        tk.Label(
            card,
            text=res["ext_dir"],
            font=self._font("Segoe UI", 9, "bold"),
            fg=THEME["accent"],
            bg=THEME["surface"],
            wraplength=self._px(450),
            justify="left",
        ).pack(anchor="w", pady=(self._px(2), self._px(8)))
        tk.Label(
            card,
            text="1. 點下方按鈕開啟 edge://extensions/\n2. 開啟「開發人員模式」→「載入解壓縮」\n3. 按 Ctrl+V 貼上路徑並選擇該資料夾即可使用",
            font=font_small,
            fg=THEME["text"],
            bg=THEME["surface"],
            justify="left",
        ).pack(anchor="w")

        def copy_and_open() -> None:
            self.root.clipboard_clear()
            self.root.clipboard_append(res["ext_dir"])
            self.root.update()
            open_edge_extensions()

        btn_row = tk.Frame(self.outer, bg=THEME["bg"])
        btn_row.pack(fill="x", side="bottom")

        tk.Button(
            btn_row,
            text="複製擴充功能路徑並開啟 Edge",
            command=copy_and_open,
            font=font_bold,
            bg=THEME["accent"],
            fg=THEME["accent_fg"],
            activebackground=THEME["accent_hover"],
            activeforeground=THEME["accent_fg"],
            relief="flat",
            pady=self._px(8),
            cursor="hand2",
        ).pack(side="left", fill="x", expand=True, padx=(0, self._px(8)))

        tk.Button(
            btn_row,
            text="完成",
            command=self.root.destroy,
            font=font_bold,
            bg=THEME["surface"],
            fg=THEME["text"],
            activebackground=THEME["surface_hover"],
            relief="flat",
            highlightthickness=1,
            highlightbackground=THEME["border"],
            padx=self._px(16),
            pady=self._px(8),
            cursor="hand2",
        ).pack(side="right")
        self._fit_geometry()

    def _show_uninstall_view(self) -> None:
        self._clear_outer()
        tk.Label(self.outer, text=f"解除安裝 {APP_NAME}", font=self._font("Segoe UI", 14, "bold"), fg=THEME["text"], bg=THEME["bg"]).pack(anchor="w")
        tk.Label(
            self.outer,
            text="將移除安裝資料夾、開機啟動、桌面捷徑、瀏覽器自動喚醒登錄檔，並清理未共用之 Java RIS 外掛。",
            font=self._font("Microsoft JhengHei UI", 10),
            fg=THEME["text_muted"],
            bg=THEME["bg"],
            wraplength=self._px(475),
            justify="left",
        ).pack(anchor="w", pady=(self._px(8), self._px(16)))

        def do_uninstall() -> None:
            perform_uninstall()
            self.root.destroy()

        btn_row = tk.Frame(self.outer, bg=THEME["bg"])
        btn_row.pack(fill="x", side="bottom")
        tk.Button(
            btn_row,
            text="確認解除安裝",
            command=do_uninstall,
            font=self._font("Microsoft JhengHei UI", 10, "bold"),
            bg=THEME["error"],
            fg=THEME["accent_fg"],
            activebackground="#B91C1C",
            activeforeground=THEME["accent_fg"],
            relief="flat",
            pady=self._px(8),
            cursor="hand2",
        ).pack(side="left", fill="x", expand=True, padx=(0, self._px(8)))
        tk.Button(
            btn_row,
            text="返回",
            command=self._show_install_view,
            font=self._font("Microsoft JhengHei UI", 10),
            bg=THEME["surface"],
            fg=THEME["text"],
            activebackground=THEME["surface_hover"],
            activeforeground=THEME["text"],
            relief="flat",
            highlightthickness=1,
            highlightbackground=THEME["border"],
            padx=self._px(14),
            pady=self._px(8),
            cursor="hand2",
        ).pack(side="right")
        self._fit_geometry()

    def run(self) -> None:
        self.root.mainloop()


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description=f"{APP_NAME} Installer")
    parser.add_argument("--silent", action="store_true", help="靜默執行安裝或解除安裝")
    parser.add_argument("--uninstall", action="store_true", help="解除安裝")
    parser.add_argument("--install-dir", default=None, help="指定安裝資料夾")
    parser.add_argument("--no-startup", action="store_true", help="不安裝開機自動啟動")
    parser.add_argument("--no-shortcut", action="store_true", help="不建立桌面捷徑")
    parser.add_argument("--no-jre", action="store_true", help="不安裝 Java 1.4.2 RIS 橋接")
    parser.add_argument("--no-launch", action="store_true", help="安裝完成後不啟動背景服務")
    parser.add_argument("--install-ris-bridge", action="store_true", help="只安裝／更新 RIS Java 外掛後結束")
    parser.add_argument("--uninstall-ris-bridge", action="store_true", help="只移除 RIS Java 外掛後結束")
    args = parser.parse_args(argv)

    if args.install_ris_bridge:
        return 0 if install_ris_bridge(allow_elevate=False) in ("ok", "already", "no_jre") else 1

    if args.uninstall_ris_bridge:
        res = ris_bridge_setup.summarize(ris_bridge_setup.uninstall_all())
        return 0 if res in ("removed", "not_installed") or res.startswith("kept_for:") else 1

    if args.silent:
        if args.uninstall:
            perform_uninstall(args.install_dir, remove_jre_bridge=(not args.no_jre))
        else:
            perform_install(
                args.install_dir or default_install_dir(),
                enable_startup=(not args.no_startup),
                create_shortcut=(not args.no_shortcut),
                install_jre_bridge=(not args.no_jre),
                launch_after=(not args.no_launch),
            )
        return 0

    app = InstallerApp(uninstall_mode=args.uninstall)
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
