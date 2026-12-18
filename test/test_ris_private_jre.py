"""Tests for the private (per-user, no-admin) RIS JRE."""

from __future__ import annotations

import os
import stat
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RIGHT_PC = ROOT / "right-pc"
if str(RIGHT_PC) not in sys.path:
    sys.path.insert(0, str(RIGHT_PC))

from bridge import ris_bridge_setup, ris_private_jre as priv
from installer import installer as right_pc_installer

RIS_TEST_JNLP = b"""<?xml version="1.0" encoding="utf-8"?>
<jnlp spec="1.0+" codebase="http://10.0.0.35:8888/PohaiRisTest/" href="PohaiRisTest.jnlp">
  <information><title>PohaiRisTest</title></information>
  <resources>
    <java href="http://java.sun.com/products/autodl/j2se" version="1.4.2+" initial-heap-size="256m" max-heap-size="512m" />
    <j2se href="http://java.sun.com/products/autodl/j2se" version="1.4.2_19" initial-heap-size="128m" max-heap-size="256m" />
    <jar href="lib/pohai.jar"/>
  </resources>
  <application-desc main-class="com.pohai.client.application.Application"/>
</jnlp>"""

# CRIS: same main class and server as RIS, but it is not RIS.
CRIS_JNLP = b"""<?xml version="1.0" encoding="utf-8"?>
<jnlp spec="1.0+" codebase="http://10.0.0.35:8888/PohaiTest/" href="PohaiTest.jnlp">
  <information><title>Pohai</title><description>Pohai His Application</description></information>
  <resources>
    <j2se version="1.4.8" initial-heap-size="512m" max-heap-size="1024m" />
    <j2se version="1.4.5" initial-heap-size="512m" max-heap-size="1024m" />
    <j2se version="1.4" initial-heap-size="512m" max-heap-size="1024m" />
  </resources>
  <application-desc main-class="com.pohai.client.application.Application"/>
</jnlp>"""
CRIS_JNLP = CRIS_JNLP.replace(b"</resources>", b'<jar href="lib/crisReport.jar"/><jar href="lib/ReportCris.jar"/></resources>')
# A production-style RIS JNLP asking only for Java platform versions.
RIS_PLATFORM_JNLP = (CRIS_JNLP.replace(b"Pohai His Application", b"Pohai RIS Application")
                     .replace(b"PohaiTest", b"PohaiRis"))


def _make_jar(path: Path, version: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("risbridge/version.txt", str(version))
        zf.writestr("risbridge/RisBridgeAgent.class", b"\xca\xfe\xba\xbe")


def _make_system_jre(base: Path) -> Path:
    jre = base / "j2re1.4.2_19"
    (jre / "bin").mkdir(parents=True)
    (jre / "bin" / "javaw.exe").write_bytes(b"MZ")
    (jre / "lib" / "ext").mkdir(parents=True)
    (jre / "lib" / "accessibility.properties").write_text("assistive_technologies=other.Agent\n", encoding="latin-1")
    _make_jar(jre / "lib" / "ext" / "RisBridgeAgent.jar", 9)
    return jre


def _make_webstart(base: Path, version: str = "j2re1.4.2_08") -> Path:
    ws = base / version / "javaws"
    ws.mkdir(parents=True)
    for name in ("javaws.exe", "javaws.jar", "javaws-l10n.jar", "javaws.policy"):
        (ws / name).write_bytes(b"x")
    return ws


def _make_cache(appdata: Path, jnlp: bytes, host_dir: str = "D10.0.0.35", name: str = "AMPohaiRisTest.jnlp") -> Path:
    cache = appdata / "Sun" / "Java" / "Deployment" / "javaws" / "cache"
    src = cache / "http" / host_dir / "P8888" / "DMPohaiRisTest" / name
    src.parent.mkdir(parents=True)
    src.write_bytes(jnlp)
    ind = cache / "indirect" / "indirect2338.ind"
    ind.parent.mkdir(parents=True)
    ind.write_text(str(src), encoding="mbcs" if sys.platform == "win32" else "utf-8")
    return ind


@pytest.fixture(autouse=True)
def _no_running_java(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ris_bridge_setup, "jre_in_use", lambda _d: False)


def test_version_matching_follows_jnlp_rules() -> None:
    assert priv.version_matches("1.4.2+", "1.4.2_19")
    assert priv.version_matches("1.4.2_19", "1.4.2_19")
    assert priv.version_matches("1.4", "1.4")
    assert priv.version_matches("1.3 1.4*", "1.4")
    assert not priv.version_matches("1.4.8", "1.4")
    assert not priv.version_matches("1.5+", "1.4.2_19")
    assert not priv.version_matches("1.4.2_20", "1.4.2_19")


def test_parse_jnlp_picks_first_entry_the_private_jre_satisfies() -> None:
    info = priv.parse_jnlp(RIS_TEST_JNLP)
    assert (info["href"], info["initial_heap"], info["max_heap"]) == ("PohaiRisTest.jnlp", "256m", "512m")
    info = priv.parse_jnlp(RIS_PLATFORM_JNLP)
    assert (info["href"], info["initial_heap"], info["max_heap"]) == ("PohaiRis.jnlp", "512m", "1024m")


def test_cris_is_not_ris() -> None:
    with pytest.raises(priv.PrivateRisError, match="CRIS"):
        priv.parse_jnlp(CRIS_JNLP)
    for title, desc, href in (("PohaiRisTest", "", "x.jnlp"), ("Pohai", "Pohai RIS Application", "x.jnlp"),
                              ("Pohai", "", "PohaiRis.jnlp"), ("ris", "", "x.jnlp")):
        doc = priv.ET.fromstring(f'<jnlp href="{href}"><information><title>{title}</title>'
                                 f'<description>{desc}</description></information></jnlp>')
        assert priv.is_ris_jnlp(doc), (title, desc, href)
    for title, desc, href in (("Pohai", "Pohai His Application", "PohaiTest.jnlp"), ("CRIS", "CRIS report", "Cris.jnlp"),
                              ("PohaiCris", "", "ReportCris.jnlp")):
        doc = priv.ET.fromstring(f'<jnlp href="{href}"><information><title>{title}</title>'
                                 f'<description>{desc}</description></information></jnlp>')
        assert not priv.is_ris_jnlp(doc), (title, desc, href)


def test_launchers_use_the_installed_icon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    made = []
    monkeypatch.setattr(priv, "_create_shortcut", lambda lnk, target, args, wd, icon, desc: made.append((lnk, args, icon)))
    app = tmp_path / "MammoSoonRight.exe"
    desc = priv.Descriptor("C:/x/PohaiRisTest.lnk", "c", RIS_TEST_JNLP, "PohaiRisTest", "PohaiRisTest.jnlp", "256m", "512m", str(tmp_path / "javaws"))
    priv.create_launchers(str(app), str(tmp_path), [desc], desktop=str(tmp_path))
    assert made[0][2].endswith("javaws.exe,0")  # no icon installed yet: fall back to Web Start's
    (tmp_path / priv.LAUNCHER_ICON).write_bytes(b"ico")
    priv.create_launchers(str(app), str(tmp_path), [desc], desktop=str(tmp_path))
    assert made[1] == (str(tmp_path / f"PohaiRisTest{priv.LAUNCHER_SUFFIX}.lnk"),
                       '--launch-ris "C:/x/PohaiRisTest.lnk" --ris-jnlp "PohaiRisTest.jnlp"',
                       str(tmp_path / priv.LAUNCHER_ICON) + ",0")


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.replace(b"10.0.0.35", b"evil.example.com"),
        lambda d: d.replace(b"com.pohai.client.application.Application", b"other.Main"),
        lambda d: d.replace(b'version="1.4.2+"', b'version="1.5+"').replace(b'version="1.4.2_19"', b'version="1.6"'),
        lambda d: d.replace(b'href="PohaiRisTest.jnlp"', b'href="../x.jnlp"'),
        lambda d: d.replace(b"<jnlp", b'<!DOCTYPE jnlp [<!ENTITY x "y">]><jnlp', 1),
    ],
)
def test_parse_jnlp_refuses_changed_descriptors(mutate) -> None:
    with pytest.raises(priv.PrivateRisError):
        priv.parse_jnlp(mutate(RIS_TEST_JNLP))


def test_parse_descriptor_follows_the_indirect_reference(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(priv, "JAVA_ROOT", str(tmp_path / "java"))
    ws = _make_webstart(tmp_path / "java")
    appdata = tmp_path / "appdata"
    ind = _make_cache(appdata, RIS_TEST_JNLP)
    desc = priv.parse_descriptor("C:/x/PohaiRisTest.lnk", str(ws / "javaws.exe"), f'"@{ind}"',
                                 appdata=str(appdata))
    assert desc.href == "PohaiRisTest.jnlp" and desc.data == RIS_TEST_JNLP

    with pytest.raises(priv.PrivateRisError):  # not the Web Start launcher
        priv.parse_descriptor("x.lnk", str(tmp_path / "javaw.exe"), f"@{ind}", appdata=str(appdata))
    with pytest.raises(priv.PrivateRisError):  # reference outside the user's cache
        other = tmp_path / "elsewhere.ind"
        other.write_text(str(ind), encoding="utf-8")
        priv.parse_descriptor("x.lnk", str(ws / "javaws.exe"), f"@{other}", appdata=str(appdata))


def test_parse_descriptor_refuses_cache_entry_from_another_host(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(priv, "JAVA_ROOT", str(tmp_path / "java"))
    ws = _make_webstart(tmp_path / "java")
    appdata = tmp_path / "appdata"
    ind = _make_cache(appdata, RIS_TEST_JNLP, host_dir="D10.0.0.99")
    with pytest.raises(priv.PrivateRisError):
        priv.parse_descriptor("x.lnk", str(ws / "javaws.exe"), f"@{ind}", appdata=str(appdata))


@pytest.fixture
def shortcut_env(tmp_path, monkeypatch):
    profile = tmp_path / "User Profile"
    base = profile / "AppData"
    monkeypatch.setenv("USERPROFILE", str(profile))
    monkeypatch.setenv("HOME", str(profile))
    monkeypatch.setenv("APPDATA", str(base / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(base / "Local"))
    monkeypatch.setattr(priv, "JAVA_ROOT", str(tmp_path / "Java"))
    ws = _make_webstart(tmp_path / "Java", "j2re1.4.2_19")
    rows = []
    monkeypatch.setattr(priv, "read_shortcuts", lambda paths: rows)
    return base, str(ws / "javaws.exe"), rows


@pytest.mark.parametrize("folder", ["Roaming", "LocalLow", "Local"])
def test_scan_and_launch_use_original_cache(shortcut_env, folder, monkeypatch):
    base, exe, rows = shortcut_env
    ind = _make_cache(base / folder, RIS_TEST_JNLP)
    rows.append(("PohaiRisTest.lnk", exe, f'"@{ind}"'))
    descs, reason = priv.scan_shortcuts(["desktop"])
    assert reason == ""
    assert descs == [priv.descriptor_from_shortcut(rows[0][0])]
    assert Path(descs[0].jnlp_path).is_relative_to(base / folder)
    monkeypatch.setattr(priv, "create_launchers", lambda *args: [])
    assert "桌面寫入" in priv.create_detected_launchers("app", "work")[1]


def test_reject_cross_cache_and_other_user(shortcut_env, tmp_path):
    base, exe, rows = shortcut_env
    ind = _make_cache(base / "LocalLow", RIS_TEST_JNLP)
    other = _make_cache(base / "Roaming", RIS_TEST_JNLP)
    ind.write_bytes(other.read_bytes())
    rows.extend([("Java.lnk", exe, ""), ("PohaiRisTest.lnk", exe, f'"@{ind}"')])
    descs, reason = priv.scan_shortcuts(["desktop"])
    assert not descs and "同一個" in reason and "PohaiRisTest" in reason
    outside = _make_cache(tmp_path / "Other" / "AppData" / "LocalLow", RIS_TEST_JNLP)
    with pytest.raises(priv.PrivateRisError, match="本帳號"):
        priv.parse_descriptor("RIS.lnk", exe, f"@{outside}")


def test_shortcut_diagnostics(shortcut_env, monkeypatch):
    base, exe, rows = shortcut_env
    assert "開始功能表" in priv.scan_shortcuts(["desktop"])[1]
    ind = _make_cache(base / "LocalLow", RIS_TEST_JNLP)
    rows.append(("PohaiRisTest.lnk", exe, f"@{ind}"))
    ind.unlink()
    assert "快取" in priv.create_detected_launchers("app", "work")[1]

    def fail(paths):
        raise priv.PrivateRisError("PowerShell 無法讀取捷徑")

    monkeypatch.setattr(priv, "read_shortcuts", fail)
    assert "PowerShell" in priv.scan_shortcuts(["desktop"])[1]


def test_webstart_is_selected_per_shortcut(tmp_path: Path, monkeypatch) -> None:
    java = tmp_path / "java"
    monkeypatch.setattr(priv, "JAVA_ROOT", str(java))
    appdata = tmp_path / "appdata"
    ind = _make_cache(appdata, RIS_TEST_JNLP)
    old = _make_webstart(java)
    new = _make_webstart(java, "j2re1.4.2_19")
    invalid = [_make_webstart(tmp_path / "user"), _make_webstart(java, "jre6"),
               _make_webstart(java, "j2re1.4.2_fake")]
    rows = [(f"RIS{i}.lnk", str(ws / "javaws.exe"), f"@{ind}")
            for i, ws in enumerate([old, new, *invalid])]
    monkeypatch.setattr(priv, "read_shortcuts", lambda paths: rows)
    descs = priv.find_descriptors(["desktop"], str(appdata))
    assert [d.webstart_dir for d in descs] == [str(old), str(new)]
    icons = []
    monkeypatch.setattr(priv, "_create_shortcut", lambda *args: icons.append(args[4]))
    priv.create_launchers(str(tmp_path / "app.exe"), str(tmp_path), descs, str(tmp_path))
    assert icons == [f"{ws / 'javaws.exe'},0" for ws in (old, new)]

    # Missing files must never trigger a fallback to the other installation.
    (new / "javaws.policy").unlink()
    assert priv.find_descriptors(["desktop"], str(appdata)) == descs[:1]
    with pytest.raises(priv.PrivateRisError, match="javaws.policy"):
        priv.prepare(descs[1], root=str(tmp_path / "private"))


@pytest.mark.parametrize("version", ["j2re1.4.2_08", "j2re1.4.2_19", "j2re1.4.2_12"])
def test_prepare_seeds_once_installs_agent_and_isolates_web_start(tmp_path: Path, monkeypatch, version) -> None:
    java = tmp_path / "java"
    source = _make_system_jre(java)
    monkeypatch.setattr(priv, "JAVA_ROOT", str(java))
    ws = _make_webstart(java, version)
    jar = tmp_path / "bundle" / "RisBridgeAgent.jar"
    _make_jar(jar, 11)
    source_props = (source / "lib" / "accessibility.properties").read_bytes()
    source_jar = (source / "lib" / "ext" / "RisBridgeAgent.jar").read_bytes()
    root = tmp_path / "local" / "MammoSoon" / "RIS-Private"
    appdata = tmp_path / "appdata"
    ind = _make_cache(appdata, RIS_TEST_JNLP)
    shortcut = "C:/x/PohaiRisTest.lnk"
    monkeypatch.setattr(priv, "read_shortcuts", lambda paths: [(shortcut, str(ws / "javaws.exe"), f'"@{ind}"')])
    desc = priv.descriptor_from_shortcut(shortcut, str(appdata))
    assert priv.find_descriptors([shortcut], str(appdata)) == [desc]
    assert desc.webstart_dir == str(ws)

    args = priv.prepare(desc, str(jar), str(root), source=str(source))

    private = root / "jre"
    assert ris_bridge_setup.jar_version(str(private / "lib" / "ext" / "RisBridgeAgent.jar")) == 11
    assert ris_bridge_setup._props_registered(str(private))
    assert "other.Agent" in (private / "lib" / "accessibility.properties").read_text(encoding="latin-1")
    # The system JRE is only read.
    assert (source / "lib" / "accessibility.properties").read_bytes() == source_props
    assert (source / "lib" / "ext" / "RisBridgeAgent.jar").read_bytes() == source_jar
    props = (root / "Deployment" / "deployment.properties").read_text(encoding="ascii")
    assert "deployment.javaws.jre.0.product=1.4.2_19" in props
    assert f"deployment.javaws.jre.0.path={(private / 'bin' / 'javaw.exe').as_posix()}" in props
    assert (root / "PohaiRisTest.jnlp").read_bytes() == RIS_TEST_JNLP
    assert f"-Djnlpx.home={ws}" in args
    assert f"-Xbootclasspath/a:{ws / 'javaws.jar'}" in args
    assert str(ws / "javaws-l10n.jar") in args
    assert f"-Djava.security.policy=file:{ws / 'javaws.policy'}" in args
    assert args[0] == str(private / "bin" / "javaw.exe")
    assert "-Xms256m" in args and "-Xmx512m" in args and "-Djnlpx.heapsize=256m,512m" in args
    assert f"-Djnlpx.deployment.user.home={root / 'Deployment'}" in args
    assert args[-2:] == ["com.sun.javaws.Main", str(root / "PohaiRisTest.jnlp")]

    # Reused, never re-copied: a newer private agent survives a second prepare.
    _make_jar(private / "lib" / "ext" / "RisBridgeAgent.jar", 12)
    priv.prepare(desc, str(jar), str(root), source=str(source))
    assert ris_bridge_setup.jar_version(str(private / "lib" / "ext" / "RisBridgeAgent.jar")) == 12


def test_install_private_agent_reports_missing_system_jre(tmp_path: Path) -> None:
    jar = tmp_path / "RisBridgeAgent.jar"
    _make_jar(jar, 11)
    assert priv.install_private_agent(str(jar), str(tmp_path / "root"), source=str(tmp_path / "missing")) == "no_jre"
    assert not (tmp_path / "root" / "jre").exists()


def test_require_closed_checks_both_ris_copies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []
    monkeypatch.setattr(ris_bridge_setup, "jre_in_use", lambda d: seen.append(d) or d.endswith("jre"))
    with pytest.raises(priv.PrivateRisError):
        priv.require_closed(str(tmp_path), source=str(tmp_path / "sys"))
    assert str(tmp_path / "sys") in seen


def test_properties_escape_non_ascii_paths() -> None:
    text = priv.deployment_properties("C:\\Users\\王小明\\jre\\bin\\javaw.exe")
    assert "path=C:/Users/\\u738b\\u5c0f\\u660e/jre/bin/javaw.exe" in text
    text.encode("ascii")


def test_remove_private_root_deletes_read_only_files(tmp_path: Path) -> None:
    # The copied JRE has read-only files (CHANGES, LICENSE...). A plain rmtree deleted bin\ and
    # then stopped on them, leaving a private JRE with no javaw.exe.
    root = tmp_path / "RIS-Private"
    jre = root / "jre"
    (jre / "bin").mkdir(parents=True)
    (jre / "bin" / "javaw.exe").write_bytes(b"MZ")
    (jre / "CHANGES").write_text("x", encoding="utf-8")
    os.chmod(jre / "CHANGES", stat.S_IREAD)
    (root / priv.ROOT_MARKER).write_text("x", encoding="utf-8")
    assert priv.remove_private_root(str(root)) == "removed"
    assert not root.exists()


def test_seed_replaces_a_half_deleted_private_jre(tmp_path: Path) -> None:
    source = _make_system_jre(tmp_path / "sys")
    root = tmp_path / "RIS-Private"
    jre = root / "jre"
    (jre / "lib" / "ext").mkdir(parents=True)
    (jre / "CHANGES").write_text("x", encoding="utf-8")
    os.chmod(jre / "CHANGES", stat.S_IREAD)
    (root / priv.ROOT_MARKER).write_text("x", encoding="utf-8")
    assert priv.seed_jre(str(root), str(source)) is True
    assert (jre / "bin" / "javaw.exe").read_bytes() == b"MZ"
    assert not (jre / "CHANGES").exists()
    assert [p.name for p in root.iterdir() if p.name.startswith("jre-")] == []
    assert priv.seed_jre(str(root), str(source)) is False


def test_remove_private_root_only_deletes_marked_folder(tmp_path: Path) -> None:
    root = tmp_path / "RIS-Private"
    (root / "jre").mkdir(parents=True)
    assert priv.remove_private_root(str(root)) == "not_ours"
    assert root.exists()
    (root / priv.ROOT_MARKER).write_text("x", encoding="utf-8")
    assert priv.remove_private_root(str(root)) == "removed"
    assert not root.exists()
    assert priv.remove_private_root(str(root)) == "absent"


def test_bridge_settings_private_flag(tmp_path: Path) -> None:
    assert ris_bridge_setup.ris_private_jre_enabled(str(tmp_path)) is False
    ris_bridge_setup.write_bridge_settings(str(tmp_path), True, private_jre=True)
    assert ris_bridge_setup.ris_private_jre_enabled(str(tmp_path)) is True
    assert ris_bridge_setup.ris_agent_auto_install_enabled(str(tmp_path)) is True
    ris_bridge_setup.write_bridge_settings(str(tmp_path), True)
    assert ris_bridge_setup.ris_private_jre_enabled(str(tmp_path)) is False


def test_installer_private_mode_never_touches_system_jre(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_exe = tmp_path / "payload" / "MammoSoonRight.exe"
    fake_exe.parent.mkdir()
    fake_exe.write_bytes(b"MZ")
    fake_jar = tmp_path / "payload" / "RisBridgeAgent.jar"
    _make_jar(fake_jar, 11)
    monkeypatch.setattr(right_pc_installer, "_payload_paths", lambda: (str(fake_exe), str(fake_jar), str(tmp_path / "none.json")))

    calls = []
    monkeypatch.setattr(ris_bridge_setup, "install_all", lambda *a, **k: calls.append("system") or {})
    monkeypatch.setattr(ris_bridge_setup, "uninstall_all", lambda *a, **k: calls.append("system-uninstall") or {})
    monkeypatch.setattr(ris_bridge_setup, "run_elevated", lambda *a, **k: calls.append("uac") or False)
    monkeypatch.setattr(priv, "install_private_agent", lambda jar_src=None, *a, **k: calls.append(("private", jar_src)) or "ok")
    removed = []
    monkeypatch.setattr(priv, "remove_private_root", lambda *a, **k: removed.append(True) or "removed")
    # perform_uninstall would otherwise kill the real app and edit the real HKCU / Desktop.
    for name in ("_stop_running_bridge", "_cleanup_legacy_registry_and_shortcuts", "_delete_hkcu_value", "_delete_hkcu_tree"):
        monkeypatch.setattr(right_pc_installer, name, lambda *a, **k: None)
    monkeypatch.setattr(right_pc_installer, "desktop_shortcut_path", lambda: str(tmp_path / "no.lnk"))

    install_dir = tmp_path / "inst"
    res = right_pc_installer.perform_install(
        str(install_dir), enable_startup=False, create_shortcut=False, install_jre_bridge=True,
        launch_after=False, elevate_ris_bridge=True, register_system=False, private_jre=True,
    )
    assert res["ris_bridge"] == "ok" and res["private_jre"] is True
    assert (install_dir / priv.LAUNCHER_ICON).is_file()
    assert priv.LAUNCHER_ICON in right_pc_installer._read_install_manifest(str(install_dir))
    assert calls == [("private", str(install_dir / "RisBridgeAgent.jar"))]
    assert ris_bridge_setup.ris_private_jre_enabled(str(install_dir))

    right_pc_installer.perform_uninstall(str(install_dir))
    assert "system-uninstall" not in calls and "uac" not in calls
    assert removed == [True]


def test_launcher_refuses_when_original_shortcut_changed_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    desc = priv.Descriptor("C:/x/Pohai.lnk", "c", RIS_PLATFORM_JNLP, "Pohai", "PohaiTest.jnlp", "512m", "1024m", str(tmp_path / "javaws"))
    monkeypatch.setattr(priv, "descriptor_from_shortcut", lambda _lnk: desc)
    monkeypatch.setattr(priv, "prepare", lambda *a, **k: pytest.fail("must not prepare"))
    with pytest.raises(priv.PrivateRisError, match="不會自動切換"):
        priv.launch("C:/x/Pohai.lnk", root=str(tmp_path), expect_href="PohaiRisTest.jnlp")


def test_agent_process_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "RIS-Private"
    private_javaw = str(root / "jre" / "bin" / "javaw.exe")
    monkeypatch.setattr(priv, "_listening_pid", lambda port: 42 if port == 5000 else None)
    monkeypatch.setattr(priv, "_process_path", lambda pid: private_javaw)
    assert priv.agent_process_problem(5000, str(root), source=str(tmp_path / "sys")) == ""
    assert "私人 RIS" in priv.agent_process_problem(5001, str(root), source=str(tmp_path / "sys"))
    monkeypatch.setattr(priv, "_process_path", lambda pid: str(tmp_path / "sys" / "bin" / "javaw.exe"))
    assert "私人 RIS" in priv.agent_process_problem(5000, str(root), source=str(tmp_path / "sys"))
    monkeypatch.setattr(priv, "_process_path", lambda pid: private_javaw)
    monkeypatch.setattr(ris_bridge_setup, "jre_in_use", lambda d: d == str(tmp_path / "sys"))
    assert "原 RIS 也在執行中" in priv.agent_process_problem(5000, str(root), source=str(tmp_path / "sys"))


def test_inject_stops_when_guard_cannot_confirm_the_ris(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bridge import mammo_ris_inject as inj

    state = tmp_path / "state.json"
    state.write_text('{"port": 5000, "token": "t"}', encoding="utf-8")
    monkeypatch.setattr(inj, "STATE_FILE", str(state))
    monkeypatch.setattr(inj, "_request", lambda cmd, **k: {"ok": True, "agentVersion": 11})
    monkeypatch.setattr(inj, "_read_exam_state", lambda sel: pytest.fail("must not read or write the editor"))
    monkeypatch.setattr(inj, "AGENT_PROCESS_GUARD", lambda port: "原 RIS 也在執行中" if port == 5000 else "")
    res = inj.inject_mammo_report("report", "123")
    assert not res.ok and res.error == "RIS_PROCESS_UNCERTAIN" and "原 RIS" in res.message


def test_remove_launchers_keeps_shortcuts_that_are_not_ours(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ours = tmp_path / f"PohaiRisTest{priv.LAUNCHER_SUFFIX}.lnk"
    foreign = tmp_path / f"Pohai{priv.LAUNCHER_SUFFIX}.lnk"
    for p in (ours, foreign):
        p.write_bytes(b"lnk")
    app = tmp_path / "MammoSoonRight.exe"
    priv.write_launchers(str(tmp_path), [str(ours), str(foreign)])
    monkeypatch.setattr(priv, "shortcut_target", lambda lnk: str(app) if lnk == str(ours) else "C:/other.exe")
    priv.remove_launchers(str(tmp_path))
    assert not ours.exists() and foreign.exists()
    assert priv.read_launchers(str(tmp_path)) == []
