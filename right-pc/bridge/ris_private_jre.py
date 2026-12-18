#!/usr/bin/env python3
"""
Private RIS JRE: run Pohai RIS on a per-user copy of the Java 1.4.2_19 JRE so RisBridgeAgent.jar
can be installed without administrator rights (docs/RIS-Private-JRE.md).

* The copy lives in %LOCALAPPDATA%\\MammoSoon\\RIS-Private (jre, Deployment, JNLP copy).
* The system JRE, its accessibility.properties, the original shortcuts, %APPDATA% Web Start
  settings, the registry and JAVA_HOME are only ever read.
* RIS is started through the original shortcut's Java Web Start (read-only) with a private
  Deployment home whose only registered JRE is the private copy, so Web Start cannot pick
  the system JRE again.
* The JNLP comes from the user's own Web Start cache, found through an existing RIS
  shortcut, and keeps its original codebase, signatures and trust checks.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

try:
    from bridge import ris_bridge_setup
except ImportError:  # pragma: no cover - run as a script from right-pc/bridge
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from bridge import ris_bridge_setup


SOURCE_JRE = ris_bridge_setup.DEFAULT_JRE_DIR
JAVA_ROOT = os.path.dirname(SOURCE_JRE)
WEBSTART_FILES = ("javaws.exe", "javaws.jar", "javaws-l10n.jar", "javaws.policy")
JRE_PLATFORM = "1.4"
JRE_PRODUCT = "1.4.2_19"
AUTODL_LOCATION = "http://java.sun.com/products/autodl/j2se"
MAIN_CLASS = "com.pohai.client.application.Application"
ROOT_MARKER = "mammo_private_ris.txt"
LAUNCHERS_FILE = "ris_launchers.json"
LAUNCHER_SUFFIX = "（Mammo Soon）"
LAUNCHER_ICON = "ris_launcher.ico"
# RIS names itself "...RIS Application" or "PohaiRisTest"; CRIS ("Pohai His Application",
# crisReport.jar) must not match, so CRIS never gets a launcher.
_RIS_WORD = re.compile(r"\bRIS\b", re.IGNORECASE)
_RIS_CAMEL = re.compile(r"(?<=[a-z])Ris(?=[A-Z0-9._]|$)")
_REPARSE_POINT = 0x400
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


class PrivateRisError(RuntimeError):
    """A user-facing reason the private RIS cannot be prepared or started."""


@dataclass(frozen=True)
class Descriptor:
    shortcut: str
    jnlp_path: str
    data: bytes
    title: str
    href: str
    initial_heap: str
    max_heap: str
    webstart_dir: str


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
def private_root() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
    return os.path.join(base, "MammoSoon", "RIS-Private")


def private_jre(root: Optional[str] = None) -> str:
    return os.path.join(root or private_root(), "jre")


def deployment_dir(root: Optional[str] = None) -> str:
    return os.path.join(root or private_root(), "Deployment")


def _cache_for_reference(ref: str, appdata: Optional[str]) -> str:
    """Choose the original shortcut's cache, never search another cache by filename."""
    if appdata is not None:
        bases = [appdata]
    else:
        profile = os.path.join(os.path.expanduser("~"), "AppData")
        bases = [os.environ.get("APPDATA") or os.path.join(profile, "Roaming"),
                 os.path.join(profile, "LocalLow"),
                 os.environ.get("LOCALAPPDATA") or os.path.join(profile, "Local")]
    for base in bases:
        if not os.path.isabs(base):
            continue
        root = os.path.realpath(base)
        cache = os.path.realpath(os.path.join(root, "Sun", "Java", "Deployment", "javaws", "cache"))
        if (_inside(cache, root) and _same(os.path.dirname(ref), os.path.join(cache, "indirect"))
                and ref.lower().endswith(".ind")):
            return cache
    raise PrivateRisError("捷徑的 .ind 不在本帳號的 Roaming、LocalLow 或 Local Web Start 快取。")


def _same(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _inside(path: str, base: str) -> bool:
    p = os.path.normcase(os.path.abspath(path))
    b = os.path.normcase(os.path.abspath(base))
    try:
        return os.path.commonpath([p, b]) == b and p != b
    except ValueError:
        return False


def _is_reparse(path: str) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return bool(getattr(st, "st_file_attributes", 0) & _REPARSE_POINT) or os.path.islink(path)


# ---------------------------------------------------------------------------
# JNLP descriptor from an existing RIS shortcut
# ---------------------------------------------------------------------------
_LIST_SHORTCUTS_PS = r"""
$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$ws = New-Object -ComObject WScript.Shell
$out = @()
foreach ($item in ($env:MAMMO_LNK_PATHS -split "`n")) {
    $item = $item.Trim()
    if (-not $item) { continue }
    if (Test-Path -LiteralPath $item -PathType Container) {
        $files = Get-ChildItem -LiteralPath $item -Filter *.lnk -File -Recurse -Depth 2
    } elseif (Test-Path -LiteralPath $item -PathType Leaf) {
        $files = @(Get-Item -LiteralPath $item)
    } else { continue }
    foreach ($f in $files) {
        $s = $ws.CreateShortcut($f.FullName)
        if ([IO.Path]::GetFileName($s.TargetPath) -ieq 'javaws.exe') {
            $out += [pscustomobject]@{ path = $f.FullName; target = $s.TargetPath; args = $s.Arguments }
        }
    }
}
ConvertTo-Json -Compress -InputObject @($out)
"""


def _shortcut_search_paths() -> List[str]:
    env = os.environ
    home = os.path.expanduser("~")
    paths = [
        _desktop_dir(),  # the user's real desktop (often OneDrive\Desktop) first
        os.path.join(home, "Desktop"),
        os.path.join(home, "OneDrive", "Desktop"),
        os.path.join(env.get("PUBLIC", r"C:\Users\Public"), "Desktop"),
        os.path.join(env.get("APPDATA", ""), "Microsoft", "Windows", "Start Menu", "Programs"),
        os.path.join(env.get("ProgramData", r"C:\ProgramData"), "Microsoft", "Windows", "Start Menu", "Programs"),
    ]
    out: List[str] = []
    for p in paths:
        if p and os.path.isdir(p) and not any(_same(p, q) for q in out):
            out.append(p)
    return out


def read_shortcuts(paths: Sequence[str]) -> List[Tuple[str, str, str]]:
    """(lnk path, target, arguments) of every javaws.exe shortcut in the given files/folders."""
    if sys.platform != "win32" or not paths:
        return []
    env = dict(os.environ, MAMMO_LNK_PATHS="\n".join(paths))
    try:
        res = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", _LIST_SHORTCUTS_PS],
            capture_output=True, env=env, timeout=30, creationflags=_NO_WINDOW,
        )
        res.check_returncode()
        data = json.loads(res.stdout.decode("utf-8", "replace").strip())
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise PrivateRisError("PowerShell 無法讀取捷徑，請確認執行權限。") from exc
    if isinstance(data, dict):
        data = [data]
    out: List[Tuple[str, str, str]] = []
    for row in data if isinstance(data, list) else []:
        if isinstance(row, dict) and row.get("path"):
            out.append((str(row["path"]), str(row.get("target") or ""), str(row.get("args") or "")))
    return out


def _version_parts(text: str) -> List[object]:
    return [int(p) if p.isdigit() else p for p in re.split(r"[._\-]", text) if p]


def _version_ge(have: List[object], want: List[object]) -> bool:
    for a, b in zip(have, want):
        if a == b:
            continue
        if isinstance(a, int) and isinstance(b, int):
            return a > b
        return str(a) > str(b)
    return len(have) >= len(want)


def version_matches(spec: str, version: str) -> bool:
    """JNLP version string (space separated; 1.4 prefix, 1.4.2+ at least, 1.4* prefix)."""
    have = _version_parts(version)
    for item in spec.split():
        if item.endswith("+"):
            if _version_ge(have, _version_parts(item[:-1])):
                return True
            continue
        want = _version_parts(item.rstrip("*"))
        if want and have[: len(want)] == want:
            return True
    return False


def _heap(value: Optional[str]) -> str:
    value = (value or "").strip()
    return value if re.fullmatch(r"\d+[kKmMgG]?", value) else ""


def _internal_host(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return bool(host) and "." not in host
    return ip.is_private or ip.is_loopback


def is_ris_jnlp(doc: ET.Element) -> bool:
    """Whether the JNLP is the Pohai RIS (not CRIS/HIS), judged by its title, description and href."""
    words = [doc.findtext("information/title") or ""]
    words += [el.text or "" for el in doc.findall("information/description")]
    if any(_RIS_WORD.search(w) for w in words):
        return True
    return any(_RIS_CAMEL.search(w) for w in (words[0], doc.get("href") or ""))


def parse_jnlp(data: bytes) -> Dict[str, str]:
    """Validate a cached Pohai RIS JNLP and pick the j2se entry the private JRE satisfies."""
    if b"<!DOCTYPE" in data.upper():
        raise PrivateRisError("RIS 的 JNLP 含有 DOCTYPE，已停止。")
    try:
        doc = ET.fromstring(data)
    except ET.ParseError as exc:
        raise PrivateRisError("RIS 的 JNLP 檔案無法讀取。") from exc
    if doc.tag != "jnlp":
        raise PrivateRisError("RIS 捷徑指向的不是 JNLP 檔案。")
    codebase = doc.get("codebase") or ""
    href = doc.get("href") or ""
    parts = urlsplit(codebase)
    if parts.scheme not in ("http", "https") or not _internal_host(parts.hostname or ""):
        raise PrivateRisError("RIS 的 JNLP 來源不是院內伺服器，已停止。")
    if not href or "/" in href or "\\" in href or not href.lower().endswith(".jnlp"):
        raise PrivateRisError("RIS 的 JNLP 名稱不符，已停止。")
    app = doc.find("application-desc")
    if app is None or app.get("main-class") != MAIN_CLASS:
        raise PrivateRisError("RIS 捷徑的應用程式已變更，請先確認版本。")
    if not is_ris_jnlp(doc):
        raise PrivateRisError("這個捷徑開的不是 RIS（例如 CRIS），不以私人 JRE 開啟。")
    chosen = None
    resources = doc.find("resources")
    for el in list(resources) if resources is not None else []:
        if el.tag not in ("j2se", "java"):
            continue
        # With an href the version names a JRE product; without one, a Java platform.
        target = JRE_PRODUCT if el.get("href") else JRE_PLATFORM
        if version_matches(el.get("version") or "", target):
            chosen = el
            break
    if chosen is None:
        raise PrivateRisError(f"RIS 要求的 Java 版本與私人 JRE {JRE_PRODUCT} 不符，已停止。")
    title = (doc.findtext("information/title") or "").strip()
    return {
        "codebase": codebase,
        "host": parts.hostname or "",
        "port": str(parts.port or (443 if parts.scheme == "https" else 80)),
        "scheme": parts.scheme,
        "href": href,
        "title": title,
        "initial_heap": _heap(chosen.get("initial-heap-size")),
        "max_heap": _heap(chosen.get("max-heap-size")),
    }


def _webstart_dir(target: str) -> str:
    """Only load Web Start code and policy from a system Java 1.4.2 installation."""
    version = os.path.basename(os.path.dirname(os.path.dirname(target)))
    if not re.fullmatch(r"j2re1\.4\.2_[0-9]+", version, re.IGNORECASE):
        raise PrivateRisError("RIS 捷徑必須使用 Java 1.4.2 的 Java Web Start。")
    jre = os.path.join(JAVA_ROOT, version)
    ws = os.path.join(jre, "javaws")
    if (not os.path.isabs(target) or not _same(target, os.path.join(ws, "javaws.exe"))
            or _is_reparse(jre) or _is_reparse(ws)):
        raise PrivateRisError("RIS 捷徑必須使用系統 Java 1.4.2 的 Java Web Start。")
    for name in WEBSTART_FILES:
        path = os.path.join(ws, name)
        if not os.path.isfile(path) or _is_reparse(path):
            raise PrivateRisError(f"Java Web Start 檔案缺失或無效：{path}")
    return ws


def parse_descriptor(
    shortcut: str,
    target: str,
    arguments: str,
    appdata: Optional[str] = None,
) -> Descriptor:
    """Follow a javaws.exe "@...indirect...ind" shortcut to its cached JNLP and validate it."""
    ws = _webstart_dir(target)
    arg = arguments.strip().strip('"').strip()
    if not arg.startswith("@"):
        raise PrivateRisError("RIS 捷徑沒有 Web Start 快取參照。")
    ref = os.path.realpath(arg[1:])
    cache = _cache_for_reference(ref, appdata)
    try:
        with open(ref, "r", encoding="mbcs" if sys.platform == "win32" else "utf-8") as f:
            src = os.path.realpath(f.read().strip())
        if not _inside(src, cache) or not src.lower().endswith(".jnlp"):
            raise PrivateRisError("捷徑指向的 JNLP 不在同一個 Web Start 快取內。")
        with open(src, "rb") as f:
            data = f.read()
    except PermissionError as exc:
        raise PrivateRisError("沒有權限讀取 RIS 快取，請使用平常開啟 RIS 的帳號。") from exc
    except ValueError as exc:
        raise PrivateRisError("無法解析 RIS 快取的 .ind 路徑。") from exc
    except OSError as exc:
        raise PrivateRisError("找不到 RIS 捷徑指向的 Web Start 快取，請先用原捷徑開啟一次 RIS。") from exc
    info = parse_jnlp(data)
    rel = os.path.relpath(src, cache).split(os.sep)
    expected = [info["scheme"], "D" + info["host"], "P" + info["port"]]
    if [p.lower() for p in rel[:3]] != [p.lower() for p in expected] or rel[-1].lower() != ("am" + info["href"]).lower():
        raise PrivateRisError("RIS 的快取位置與 JNLP 來源不符，已停止。")
    return Descriptor(
        shortcut=shortcut,
        jnlp_path=src,
        data=data,
        title=info["title"] or os.path.splitext(info["href"])[0],
        href=info["href"],
        initial_heap=info["initial_heap"],
        max_heap=info["max_heap"],
        webstart_dir=ws,
    )


def descriptor_from_shortcut(shortcut: str, appdata: Optional[str] = None) -> Descriptor:
    rows = read_shortcuts([shortcut])
    if not rows:
        raise PrivateRisError("找不到原本的 RIS 捷徑，請確認桌面上的 RIS 捷徑仍在。")
    path, target, args = rows[0]
    return parse_descriptor(path, target, args, appdata=appdata)


def find_descriptors(paths: Optional[Sequence[str]] = None, appdata: Optional[str] = None) -> List[Descriptor]:
    """Every RIS shortcut on the desktops and Start Menu that passes validation."""
    return scan_shortcuts(paths, appdata)[0]


def scan_shortcuts(paths: Optional[Sequence[str]] = None,
                   appdata: Optional[str] = None) -> Tuple[List[Descriptor], str]:
    """Report the most relevant rejection when no usable RIS shortcut was found."""
    out: List[Descriptor] = []
    seen = set()
    try:
        rows = read_shortcuts(list(paths) if paths is not None else _shortcut_search_paths())
    except PrivateRisError as exc:
        return [], str(exc)
    reason = "桌面與開始功能表中找不到 Java Web Start 捷徑。"
    priority = -1
    for path, target, args in rows:
        try:
            desc = parse_descriptor(path, target, args, appdata=appdata)
        except PrivateRisError as exc:
            name = os.path.basename(path)
            # Prefer PohaiRisTest over CRIS or a generic Web Start control panel.
            rank = 2 if re.search(r"(?<!c)ris", name, re.I) else int("@" in args)
            if rank > priority:
                reason = f"{name}：{exc}"
                priority = rank
            continue
        key = (os.path.normcase(desc.jnlp_path), os.path.basename(path).lower())
        if key not in seen:
            seen.add(key)
            out.append(desc)
    return out, "" if out else reason


# ---------------------------------------------------------------------------
# Private JRE preparation
# ---------------------------------------------------------------------------
def _check_layout(root: str, source: str = SOURCE_JRE) -> None:
    jre = private_jre(root)
    for p in (root, jre, os.path.join(jre, "lib"), os.path.join(jre, "lib", "ext"), deployment_dir(root)):
        if _is_reparse(p):
            raise PrivateRisError("私人 RIS 資料夾含有連結或 junction，已停止。")
    if os.path.exists(jre):
        real = os.path.realpath(jre)
        if _same(real, os.path.realpath(source)) or not _inside(real, os.path.realpath(root)):
            raise PrivateRisError("私人 JRE 指回系統 JRE，已停止。")


def _clear_read_only(func, path, _exc_info) -> None:
    os.chmod(path, stat.S_IWRITE)
    func(path)


def _rmtree(path: str) -> None:
    """rmtree that also deletes read-only files; the JRE ships several (CHANGES, LICENSE...)."""
    shutil.rmtree(path, onerror=_clear_read_only)


def _jre_complete(jre: str) -> bool:
    return os.path.isfile(os.path.join(jre, "bin", "javaw.exe")) and os.path.isdir(os.path.join(jre, "lib", "ext"))


def require_closed(root: Optional[str] = None, source: str = SOURCE_JRE) -> None:
    """Both RIS copies share the agent's connection file in TEMP: never run them together."""
    if ris_bridge_setup.jre_in_use(source) or ris_bridge_setup.jre_in_use(private_jre(root)):
        raise PrivateRisError("請先儲存工作並關閉原 RIS 或私人 RIS，再重新開啟。其他院內程式可照常使用。")


def seed_jre(root: Optional[str] = None, source: str = SOURCE_JRE) -> bool:
    """Copy the system JRE once; later runs reuse it so the private agent is never overwritten.

    A copy missing javaw.exe (an interrupted delete or copy) is replaced, not reused.
    """
    root = root or private_root()
    jre = private_jre(root)
    _check_layout(root, source)
    if _jre_complete(jre):
        return False
    if not _jre_complete(source):
        raise FileNotFoundError(source)
    if os.path.isdir(jre):
        if ris_bridge_setup.jre_in_use(jre):
            raise PrivateRisError("私人 RIS 仍在執行，請先關閉後再開啟。")
        _rmtree(jre)
    os.makedirs(root, exist_ok=True)
    marker = os.path.join(root, ROOT_MARKER)
    if not os.path.isfile(marker):
        with open(marker, "w", encoding="utf-8") as f:
            f.write("Mammo Soon private RIS JRE. Safe to delete while RIS is closed.\n")
    staging = tempfile.mkdtemp(prefix="jre-", dir=root)
    try:
        copy = os.path.join(staging, "jre")
        shutil.copytree(source, copy)
        os.rename(copy, jre)
    finally:
        try:
            _rmtree(staging)
        except OSError:
            pass
    _check_layout(root, source)
    return True


def install_private_agent(
    jar_src: Optional[str] = None,
    root: Optional[str] = None,
    source: str = SOURCE_JRE,
) -> str:
    """Seed the private JRE if needed and install the bundled agent into it; never elevates.

    Returns install_into's codes (ok | already | pending_ris_running | no_bundle | error:...),
    or no_jre when the system JRE to copy from is missing.
    """
    root = root or private_root()
    try:
        seed_jre(root, source)
    except FileNotFoundError:
        return "no_jre"
    except PrivateRisError as exc:
        return f"error:{exc}"
    except OSError as exc:
        return f"error:{exc}"
    return ris_bridge_setup.install_into(private_jre(root), jar_src=jar_src)


def private_status(jar_src: Optional[str] = None, root: Optional[str] = None) -> Dict[str, object]:
    jre = private_jre(root)
    st: Dict[str, object] = {"root": root or private_root(), "seeded": os.path.isdir(jre)}
    if st["seeded"]:
        st.update(ris_bridge_setup.check(jre, jar_src))
    return st


def _prop_escape(value: str) -> str:
    out = []
    for ch in value:
        code = ord(ch)
        if ch == "\\":
            out.append("\\\\")
        elif code < 0x20 or code > 0x7E:
            raw = ch.encode("utf-16-be")
            out.extend("\\u%04x" % int.from_bytes(raw[i:i + 2], "big") for i in range(0, len(raw), 2))
        else:
            out.append(ch)
    return "".join(out)


def deployment_properties(java_exe: str) -> str:
    fields = (
        ("platform", JRE_PLATFORM),
        ("product", JRE_PRODUCT),
        ("enabled", "true"),
        ("registered", "false"),
        ("location", AUTODL_LOCATION),
        ("osname", "Windows"),
        ("osarch", "x86"),
        ("path", java_exe.replace("\\", "/")),
    )
    lines = ["deployment.javaws.whenInstall=0"]
    lines += [f"deployment.javaws.jre.0.{k}={_prop_escape(v)}" for k, v in fields]
    return "\n".join(lines) + "\n"


def build_args(root: str, desc: Descriptor, jnlp_copy: str) -> List[str]:
    java = os.path.join(private_jre(root), "bin", "javaw.exe")
    system = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "Sun", "Java", "Deployment")
    ws = desc.webstart_dir
    args = [java]
    if desc.initial_heap:
        args.append(f"-Xms{desc.initial_heap}")
    if desc.max_heap:
        args.append(f"-Xmx{desc.max_heap}")
    args += [
        f"-Xbootclasspath/a:{os.path.join(ws, 'javaws.jar')}",
        "-classpath", os.path.join(ws, "javaws-l10n.jar"),
        f"-Djnlpx.home={ws}",
        f'-Djnlpx.jvm="{java}"',
        "-Djnlpx.remove=false",
        f"-Djava.security.policy=file:{os.path.join(ws, 'javaws.policy')}",
        "-DtrustProxy=true",
    ]
    if desc.initial_heap and desc.max_heap:
        args.append(f"-Djnlpx.heapsize={desc.initial_heap},{desc.max_heap}")
    args += [
        f"-Djnlpx.deployment.system.home={system}",
        f"-Djnlpx.deployment.user.home={deployment_dir(root)}",
        "com.sun.javaws.Main",
        jnlp_copy,
    ]
    return args


def prepare(desc: Descriptor, jar_src: Optional[str] = None, root: Optional[str] = None,
            source: str = SOURCE_JRE) -> List[str]:
    """Seed the JRE, install the agent, write the private Deployment and JNLP; return the JVM args."""
    _webstart_dir(os.path.join(desc.webstart_dir, "javaws.exe"))
    root = root or private_root()
    status = install_private_agent(jar_src, root, source)
    if status == "no_jre":
        raise PrivateRisError(f"找不到系統的 Java {JRE_PRODUCT}，無法建立私人 JRE。")
    if status == "no_bundle":
        raise PrivateRisError("找不到 Mammo Soon 內附的 RisBridgeAgent.jar，請重新安裝右側程式。")
    if status == "pending_ris_running":
        raise PrivateRisError("私人 RIS 仍在執行，請先關閉後再開啟。")
    if status not in ("ok", "already"):
        raise PrivateRisError(f"私人 JRE 外掛安裝失敗：{status.partition(':')[2] or status}")
    home = deployment_dir(root)
    _check_layout(root, source)
    os.makedirs(home, exist_ok=True)
    java = os.path.join(private_jre(root), "bin", "javaw.exe")
    _write_atomic(os.path.join(home, "deployment.properties"), deployment_properties(java).encode("ascii"))
    jnlp_copy = os.path.join(root, desc.href)
    _write_atomic(jnlp_copy, desc.data)
    return build_args(root, desc, jnlp_copy)


def _write_atomic(path: str, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(prefix="mammo_", suffix=".tmp", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def launch(shortcut: str, jar_src: Optional[str] = None, root: Optional[str] = None,
           wait_s: float = 6.0, expect_href: Optional[str] = None) -> subprocess.Popen:
    """Start RIS on the private JRE using the JNLP behind an original RIS shortcut.

    ``expect_href`` pins a launcher to the environment it was made for (PohaiTest vs
    PohaiRisTest): if the original shortcut now leads elsewhere, stop instead of switching.
    """
    root = root or private_root()
    require_closed(root)
    desc = descriptor_from_shortcut(shortcut)
    if expect_href and desc.href.lower() != expect_href.lower():
        raise PrivateRisError(
            f"原 RIS 捷徑現在指向 {desc.href}，不是此捷徑建立時的 {expect_href}。"
            "請重新建立 RIS 私人捷徑，不會自動切換環境。"
        )
    args = prepare(desc, jar_src, root)
    require_closed(root)
    proc = subprocess.Popen(args, cwd=root, close_fds=True)
    try:
        code = proc.wait(timeout=wait_s)
    except subprocess.TimeoutExpired:
        return proc
    raise PrivateRisError(f"Java Web Start 提早結束（代碼 {code}）。請確認是否已出現 RIS 視窗。")


def offline_check(shortcut: str, jar_src: Optional[str] = None) -> str:
    """Prepare a disposable private JRE and ask Web Start which JRE it would pick. Never starts RIS."""
    desc = descriptor_from_shortcut(shortcut)
    with tempfile.TemporaryDirectory(prefix="MammoRisCheck-") as folder:
        args = prepare(desc, jar_src, folder)
        java = os.path.join(private_jre(folder), "bin", "java.exe")
        probe = [java, *args[1:-2], "com.sun.javaws.JRELocator"]
        res = subprocess.run(probe, cwd=folder, capture_output=True, timeout=30, creationflags=_NO_WINDOW)
        out = (res.stdout + res.stderr).decode("mbcs" if sys.platform == "win32" else "utf-8", "replace")
        if JRE_PRODUCT not in out:
            raise PrivateRisError(f"Web Start 沒有選到私人 JRE {JRE_PRODUCT}。")
        agent = ris_bridge_setup.jar_version(os.path.join(private_jre(folder), "lib", "ext", ris_bridge_setup.JAR_NAME))
        return f"{desc.title}：私人 JRE {JRE_PRODUCT} 離線檢查完成（Agent v{agent}），未啟動 RIS。"


# ---------------------------------------------------------------------------
# Desktop launchers and cleanup
# ---------------------------------------------------------------------------
def _desktop_dir() -> str:
    if sys.platform == "win32":
        try:
            import ctypes

            buf = ctypes.create_unicode_buffer(260)
            if ctypes.windll.shell32.SHGetFolderPathW(None, 0x0010, None, 0, buf) == 0 and buf.value:
                return buf.value
        except Exception:
            pass
    return os.path.join(os.path.expanduser("~"), "Desktop")


def launcher_path(desc: Descriptor, desktop: Optional[str] = None) -> str:
    stem = os.path.splitext(os.path.basename(desc.shortcut))[0]
    return os.path.join(desktop or _desktop_dir(), f"{stem}{LAUNCHER_SUFFIX}.lnk")


# Fixed script: every value arrives through the environment, never in the command text
# (the description carries the JNLP title, and PowerShell also ends strings at curly quotes).
_CREATE_SHORTCUT_PS = r"""
$ErrorActionPreference = 'Stop'
$sc = (New-Object -ComObject WScript.Shell).CreateShortcut($env:MAMMO_SC_LNK)
$sc.TargetPath = $env:MAMMO_SC_TARGET
$sc.Arguments = $env:MAMMO_SC_ARGS
$sc.WorkingDirectory = $env:MAMMO_SC_DIR
$sc.IconLocation = $env:MAMMO_SC_ICON
$sc.Description = $env:MAMMO_SC_DESC
$sc.Save()
"""


def _create_shortcut(lnk: str, target: str, arguments: str, work_dir: str, icon: str, description: str) -> None:
    env = dict(
        os.environ,
        MAMMO_SC_LNK=lnk,
        MAMMO_SC_TARGET=target,
        MAMMO_SC_ARGS=arguments,
        MAMMO_SC_DIR=work_dir,
        MAMMO_SC_ICON=icon,
        MAMMO_SC_DESC=description,
    )
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", _CREATE_SHORTCUT_PS],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, creationflags=_NO_WINDOW, check=True, timeout=30,
    )


def create_launchers(app_exe: str, work_dir: str, descriptors: Optional[Sequence[Descriptor]] = None,
                     desktop: Optional[str] = None) -> List[str]:
    """One desktop shortcut per valid RIS shortcut, running "<app> --launch-ris <original.lnk>"."""
    descs = list(descriptors) if descriptors is not None else find_descriptors()
    made: List[str] = []
    own_icon = os.path.join(os.path.dirname(os.path.abspath(app_exe)), LAUNCHER_ICON)
    for desc in descs:
        icon = (own_icon if os.path.isfile(own_icon) else os.path.join(desc.webstart_dir, "javaws.exe")) + ",0"
        lnk = launcher_path(desc, desktop)
        try:
            _create_shortcut(lnk, app_exe, f'--launch-ris "{desc.shortcut}" --ris-jnlp "{desc.href}"', work_dir, icon,
                             f"以私人 JRE 開啟 {desc.title}（免系統管理員）")
        except (OSError, subprocess.SubprocessError):
            continue
        made.append(lnk)
    return made


def create_detected_launchers(app_exe: str, work_dir: str) -> Tuple[List[str], str]:
    descs, reason = scan_shortcuts()
    if not descs:
        return [], reason
    made = create_launchers(app_exe, work_dir, descs)
    return made, "" if made else "已辨識 RIS，但無法建立桌面捷徑，請確認桌面寫入權限。"


def write_launchers(settings_dir: str, launchers: Sequence[str]) -> None:
    _write_atomic(os.path.join(settings_dir, LAUNCHERS_FILE),
                  json.dumps({"launchers": list(launchers)}, ensure_ascii=False).encode("utf-8"))


def read_launchers(settings_dir: str) -> List[str]:
    try:
        with open(os.path.join(settings_dir, LAUNCHERS_FILE), "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    items = data.get("launchers") if isinstance(data, dict) else None
    return [str(x) for x in items] if isinstance(items, list) else []


_SHORTCUT_TARGET_PS = r"""
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
(New-Object -ComObject WScript.Shell).CreateShortcut($env:MAMMO_LNK_PATHS).TargetPath
"""


def shortcut_target(lnk: str) -> str:
    if sys.platform != "win32":
        return ""
    try:
        res = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", _SHORTCUT_TARGET_PS],
            capture_output=True, env=dict(os.environ, MAMMO_LNK_PATHS=lnk), timeout=15, creationflags=_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return res.stdout.decode("utf-8", "replace").strip()


def remove_launchers(settings_dir: str, app_exe: Optional[str] = None) -> None:
    """Delete the launchers this install recorded, only if they still run our MammoSoonRight.exe."""
    app_exe = app_exe or os.path.join(settings_dir, "MammoSoonRight.exe")
    for lnk in read_launchers(settings_dir):
        if not lnk.lower().endswith(f"{LAUNCHER_SUFFIX}.lnk".lower()) or not os.path.isfile(lnk):
            continue
        target = shortcut_target(lnk)
        if not target or not _same(target, app_exe):
            continue
        try:
            os.remove(lnk)
        except OSError:
            pass
    try:
        os.remove(os.path.join(settings_dir, LAUNCHERS_FILE))
    except OSError:
        pass


def remove_private_root(root: Optional[str] = None) -> str:
    """Delete Mammo's private RIS folder. Returns removed | absent | in_use | not_ours | error:<msg>."""
    root = root or private_root()
    if not os.path.isdir(root):
        return "absent"
    if _is_reparse(root) or not os.path.isfile(os.path.join(root, ROOT_MARKER)):
        return "not_ours"
    if ris_bridge_setup.jre_in_use(private_jre(root)):
        return "in_use"
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            if _is_reparse(os.path.join(dirpath, name)):
                return "not_ours"
    try:
        _rmtree(root)
    except OSError as exc:
        return f"error:{exc}"
    return "removed"


def _listening_pid(port: int) -> Optional[int]:
    """PID owning a listening IPv4 TCP port (GetExtendedTcpTable, TCP_TABLE_OWNER_PID_LISTENER)."""
    if sys.platform != "win32":
        return None
    import ctypes
    import socket
    from ctypes import wintypes

    iphlp = ctypes.windll.iphlpapi
    size = wintypes.DWORD(0)
    iphlp.GetExtendedTcpTable(None, ctypes.byref(size), False, 2, 3, 0)
    for _ in range(3):
        buf = ctypes.create_string_buffer(size.value + 4096)
        size = wintypes.DWORD(len(buf))
        if iphlp.GetExtendedTcpTable(buf, ctypes.byref(size), False, 2, 3, 0) == 0:
            break
    else:
        return None
    count = wintypes.DWORD.from_buffer(buf).value
    rows = (wintypes.DWORD * (1 + 6 * count)).from_buffer(buf)
    for i in range(count):
        row = 1 + 6 * i  # state, localAddr, localPort, remoteAddr, remotePort, pid
        if socket.ntohs(rows[row + 2] & 0xFFFF) == port:
            return int(rows[row + 5])
    return None


def _process_path(pid: int) -> str:
    if sys.platform != "win32":
        return ""
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        return buf.value if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)) else ""
    finally:
        k32.CloseHandle(h)


def agent_process_problem(port: int, root: Optional[str] = None, source: str = SOURCE_JRE) -> str:
    """Why an automatic RIS write must not go through the agent on ``port``; "" when safe.

    A ping or a version number cannot tell which RIS answered, so check the listening process:
    it must be javaw/java from the private JRE, and the original RIS must not also be open.
    """
    if ris_bridge_setup.jre_in_use(source):
        return "原 RIS 也在執行中，無法確認外掛屬於 Mammo Soon 私人 RIS。請先關閉多餘的 RIS 視窗。"
    pid = _listening_pid(port)
    exe = _process_path(pid) if pid else ""
    if not exe or not _inside(exe, os.path.join(private_jre(root), "bin")):
        return "RIS 外掛不是由 Mammo Soon 私人 RIS 提供。請關閉 RIS，改用「（Mammo Soon）」捷徑開啟。"
    return ""


def _main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Mammo Soon private RIS JRE")
    parser.add_argument("--list", action="store_true", help="列出可用的 RIS 捷徑")
    parser.add_argument("--check", metavar="LNK", help="以暫存目錄離線檢查，不啟動 RIS")
    parser.add_argument("--launch", metavar="LNK", help="以私人 JRE 開啟 RIS")
    args = parser.parse_args(argv)
    try:
        if args.check:
            print(offline_check(args.check))
        elif args.launch:
            launch(args.launch)
            print("已用私人 JRE 啟動 RIS。")
        else:
            for desc in find_descriptors():
                print(f"{desc.title}\t{desc.shortcut}\t{desc.href}\t{desc.initial_heap},{desc.max_heap}")
    except PrivateRisError as exc:
        print(f"私人 RIS：{exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(_main())
