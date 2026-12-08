"""Tests for Right-PC RIS injection, boilerplate replacement, JRE setup, and HTTP bridge."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import sys
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RIGHT_PC = ROOT / "right-pc"
if str(RIGHT_PC) not in sys.path:
    sys.path.insert(0, str(RIGHT_PC))

from bridge import mammo_bridge_server, mammo_ris_inject, ris_bridge_setup
from installer import installer as right_pc_installer


def _make_jar(path: Path, version: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("risbridge/version.txt", str(version))
        zf.writestr("risbridge/RisBridgeAgent.class", b"\xca\xfe\xba\xbe\x00\x00\x00\x30")


# ---------------------------------------------------------------------------
# Boilerplate replacement & PID normalization
# ---------------------------------------------------------------------------
def test_normalize_pid() -> None:
    assert mammo_ris_inject.normalize_pid("0291880") == "291880"
    assert mammo_ris_inject.normalize_pid(" 000291-880 ") == "291880"
    assert mammo_ris_inject.normalize_pid("0000") == "0"
    assert mammo_ris_inject.normalize_pid("a1234") == "A1234"
    assert mammo_ris_inject.normalize_pid("") == ""


def test_replace_mammo_boilerplate_preserves_top_and_replaces_tail() -> None:
    existing = (
        "Indication: Screening mammography.\r\n"
        "Comparison: 2024-10-01\r\n"
        "> No evident mass lesion, suspicious calcification, architectural distortion are identified.\r\n"
        "> Small lymph nodes in the bilateral axilla, benign finding is considered.\r\n"
        "\r\n"
        "> BI-RADS 1: Negative.\r\n"
        "> Routine annual follow-up is recommended."
    )
    new_report = (
        "> Right breast: One 1.2 cm irregular mass in UOQ.\n"
        "> ASSESSMENT: BI-RADS 0 - Incomplete."
    )

    merged, action, idx, has_line1 = mammo_ris_inject.replace_mammo_boilerplate(existing, new_report)
    assert action == "replaced_boilerplate"
    assert idx == 2
    assert has_line1 is True
    assert merged == (
        "Indication: Screening mammography.\n"
        "Comparison: 2024-10-01\n"
        "> Right breast: One 1.2 cm irregular mass in UOQ.\n"
        "> ASSESSMENT: BI-RADS 0 - Incomplete."
    )


def test_replace_mammo_boilerplate_flexible_spacing_and_blank_line() -> None:
    existing = (
        "No evident mass lesion,   suspicious calcification, architectural distortion are identified.\n"
        "\n"
        ">  Small lymph nodes in the bilateral axilla, benign finding is considered.\n"
        "Old trailing note"
    )
    merged, action, idx, _ = mammo_ris_inject.replace_mammo_boilerplate(existing, "> New finding")
    assert action == "replaced_boilerplate"
    assert idx == 0
    assert merged == "> New finding"


def test_replace_mammo_boilerplate_empty_and_missing_anchor() -> None:
    merged, action, _, _ = mammo_ris_inject.replace_mammo_boilerplate("   \r\n", "> Report A")
    assert action == "filled_empty"
    assert merged == "> Report A"

    only_line1 = (
        "Header\n"
        "> No evident mass lesion, suspicious calcification, architectural distortion are identified.\n"
        "Something custom below"
    )
    merged2, status2, idx2, has_line1 = mammo_ris_inject.replace_mammo_boilerplate(only_line1, "> Report B")
    assert merged2 is None
    assert status2 == "ANCHOR_NOT_FOUND"
    assert idx2 == 1
    assert has_line1 is True
    assert mammo_ris_inject.replace_from_line1(only_line1, "> Report B") == "Header\n> Report B"

    custom_text = "Already typed custom findings here."
    merged3, status3, idx3, has_line1_3 = mammo_ris_inject.replace_mammo_boilerplate(custom_text, "> Report C")
    assert merged3 is None
    assert status3 == "ANCHOR_NOT_FOUND"
    assert idx3 == -1
    assert has_line1_3 is False


# ---------------------------------------------------------------------------
# Injection workflow & safety checks
# ---------------------------------------------------------------------------
def test_inject_requires_pid_and_checks_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict]] = []

    def fake_request(cmd: str, timeout: float = 4.0, **params):
        calls.append((cmd, params))
        if cmd == "ping":
            return {"ok": True, "agentVersion": 5}
        if cmd == "read_report":
            return {
                "ok": True,
                "patientId": "0291880",
                "accessionNo": "EX123",
                "reportFound": True,
                "reportPath": "F0/Exam",
                "reportText": "> No evident mass lesion, suspicious calcification, architectural distortion are identified.\n> Small lymph nodes in the bilateral axilla, benign finding is considered.",
            }
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr(mammo_ris_inject, "_request", fake_request)

    res_blank = mammo_ris_inject.inject_mammo_report("> Finding", "")
    assert not res_blank.ok
    assert res_blank.error == "PID_REQUIRED"
    assert calls == []

    res_mismatch = mammo_ris_inject.inject_mammo_report("> Finding", "9999999")
    assert not res_mismatch.ok
    assert res_mismatch.error == "PATIENT_MISMATCH"
    assert all(c[0] != "insert_text" for c in calls)


def test_inject_leading_zero_pid_match_and_inspect_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict]] = []
    existing_box = (
        "Mammo screening:\n"
        "> No evident mass lesion, suspicious calcification, architectural distortion are identified.\n"
        "> Small lymph nodes in the bilateral axilla, benign finding is considered.\n"
        "> BI-RADS 1"
    )

    def fake_request(cmd: str, timeout: float = 4.0, **params):
        calls.append((cmd, params))
        if cmd == "ping":
            return {"ok": True, "agentVersion": 5}
        if cmd == "read_report":
            if params.get("reportPath") == "F0/DiscoveredExam":
                return {
                    "ok": True,
                    "patientId": "0291880",
                    "accessionNo": "EX123",
                    "reportFound": True,
                    "reportPath": "F0/DiscoveredExam",
                    "reportText": existing_box,
                }
            return {
                "ok": True,
                "patientId": "0291880",
                "accessionNo": "EX123",
                "reportFound": False,
                "reportPath": "",
                "reportText": "",
            }
        if cmd == "inspect":
            return {
                "ok": True,
                "components": [
                    {"path": "F0/Hdr", "editable": True, "isTextInput": True, "class": "javax.swing.JTextField", "caption": "Exam"},
                    {"path": "F0/DiscoveredExam", "editable": True, "isTextInput": True, "class": "PohaiUndoableTextArea", "caption": "Exam"},
                ],
            }
        if cmd == "insert_text":
            return {"ok": True, "mode": params.get("mode"), "caption": "Exam"}
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr(mammo_ris_inject, "_request", fake_request)

    res = mammo_ris_inject.inject_mammo_report("> Mass in Rt UOQ", "291880")
    assert res.ok
    d = res.to_dict()
    assert d["action"] == "replaced_boilerplate"
    insert_calls = [p for c, p in calls if c == "insert_text"]
    assert len(insert_calls) == 1
    assert insert_calls[0]["reportPath"] == "F0/DiscoveredExam"
    assert insert_calls[0]["expectedPatientId"] == "291880"
    assert insert_calls[0]["requireIds"] is False
    assert insert_calls[0]["confirmReplaceAll"] is True
    assert insert_calls[0]["text"] == "Mammo screening:\n> Mass in Rt UOQ"


def test_inject_bridge_offline_and_old_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    def offline(_cmd: str, timeout: float = 4.0, **params):
        raise FileNotFoundError("no state file")

    monkeypatch.setattr(mammo_ris_inject, "_request", offline)
    res_off = mammo_ris_inject.inject_mammo_report("> Report", "12345")
    assert not res_off.ok
    assert res_off.error == "BRIDGE_NOT_RUNNING"

    monkeypatch.setattr(mammo_ris_inject, "_request", lambda cmd, **kw: {"ok": True, "agentVersion": 3})
    res_old = mammo_ris_inject.inject_mammo_report("> Report", "12345")
    assert not res_old.ok
    assert res_old.error == "AGENT_TOO_OLD"


# ---------------------------------------------------------------------------
# JRE setup & coexistence
# ---------------------------------------------------------------------------
def test_ris_bridge_setup_install_upgrade_and_coexistence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    jre_dir = tmp_path / "j2re1.4.2_19"
    (jre_dir / "lib" / "ext").mkdir(parents=True)
    props = jre_dir / "lib" / "accessibility.properties"
    props.write_text("# comment\nassistive_technologies=other.Agent\n", encoding="ascii")

    jar_v5 = tmp_path / "v5.jar"
    jar_v6 = tmp_path / "v6.jar"
    _make_jar(jar_v5, 5)
    _make_jar(jar_v6, 6)

    monkeypatch.setattr(ris_bridge_setup, "jre_in_use", lambda _d: False)
    monkeypatch.setattr(ris_bridge_setup, "other_owners", lambda d, me="MammoSoon": [
        n.name for n in (Path(d) / "lib" / "risbridge_users").iterdir() if n.name != me
    ] if (Path(d) / "lib" / "risbridge_users").is_dir() else [])

    # Excluded JREs must be rejected
    jre6 = tmp_path / "jre6"
    (jre6 / "lib" / "ext").mkdir(parents=True)
    assert ris_bridge_setup.install_into(str(jre6), str(jar_v5)) == "no_jre"
    jre08 = tmp_path / "j2re1.4.2_08"
    (jre08 / "lib" / "ext").mkdir(parents=True)
    assert ris_bridge_setup.install_into(str(jre08), str(jar_v5)) == "no_jre"

    # Install v5 into j2re1.4.2_19
    assert ris_bridge_setup.install_into(str(jre_dir), str(jar_v5)) == "ok"
    assert (jre_dir / "lib" / "ext" / "RisBridgeAgent.jar").is_file()
    assert (jre_dir / "lib" / "risbridge_users" / "MammoSoon").is_file()
    assert "risbridge.RisBridgeAgent" in props.read_text(encoding="ascii")
    assert "other.Agent" in props.read_text(encoding="ascii")
    assert (jre_dir / "lib" / "accessibility.properties.bak").is_file()

    # Re-running returns already; installing v5 over v6 does not downgrade
    assert ris_bridge_setup.install_into(str(jre_dir), str(jar_v5)) == "already"
    assert ris_bridge_setup.install_into(str(jre_dir), str(jar_v6)) == "ok"
    assert ris_bridge_setup.jar_version(str(jre_dir / "lib" / "ext" / "RisBridgeAgent.jar")) == 6
    assert ris_bridge_setup.install_into(str(jre_dir), str(jar_v5)) == "already"
    assert ris_bridge_setup.jar_version(str(jre_dir / "lib" / "ext" / "RisBridgeAgent.jar")) == 6

    # Coexistence: if RadSoon marker exists, uninstall keeps jar
    (jre_dir / "lib" / "risbridge_users" / "RadSoon").write_text("uses", encoding="ascii")
    res_keep = ris_bridge_setup.uninstall_from(str(jre_dir))
    assert res_keep.startswith("kept_for:")
    assert (jre_dir / "lib" / "ext" / "RisBridgeAgent.jar").is_file()

    # Once RadSoon marker is gone, uninstall removes jar & restores accessibility.properties
    (jre_dir / "lib" / "risbridge_users" / "RadSoon").unlink()
    assert ris_bridge_setup.uninstall_from(str(jre_dir)) == "removed"
    assert not (jre_dir / "lib" / "ext" / "RisBridgeAgent.jar").exists()
    assert "risbridge.RisBridgeAgent" not in props.read_text(encoding="ascii")
    assert "other.Agent" in props.read_text(encoding="ascii")


# ---------------------------------------------------------------------------
# Localhost HTTP bridge server & origin enforcement
# ---------------------------------------------------------------------------
def test_bridge_http_server_origin_and_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        mammo_ris_inject,
        "read_ris_state",
        lambda: {"ok": True, "bridgeRunning": True, "agentVersion": 5, "patientId": "0291880"},
    )
    monkeypatch.setattr(
        mammo_ris_inject,
        "inject_mammo_report",
        lambda text, pid, mode="mammo_replace": mammo_ris_inject.InjectResult(
            ok=True, message="OK", raw={"actualPatientId": pid, "mode": mode, "action": "replaced_boilerplate"}
        ),
    )

    srv = mammo_bridge_server.BridgeHttpServer("127.0.0.1", 0)
    srv.start()
    try:
        base = f"http://127.0.0.1:{srv.port}"
        with urllib.request.urlopen(f"{base}/health", timeout=2.0) as resp:
            h = json.loads(resp.read().decode("utf-8"))
        assert h["ok"] is True
        assert h["risPatientId"] == "0291880"

        # Untrusted Origin rejected with 403
        bad_req = urllib.request.Request(
            f"{base}/ris/inject",
            data=json.dumps({"text": "hi", "patientId": "0291880"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(bad_req, timeout=2.0)
        assert exc_info.value.code == 403

        # Trusted extension Origin accepted
        good_req = urllib.request.Request(
            f"{base}/ris/inject",
            data=json.dumps({"text": "> Mass", "patientId": "0291880", "mode": "mammo_replace"}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Origin": f"chrome-extension://{mammo_bridge_server.EXTENSION_ID}",
            },
            method="POST",
        )
        with urllib.request.urlopen(good_req, timeout=2.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        assert data["ok"] is True
        assert data["risPatientId"] == "0291880"
    finally:
        srv.stop()


def test_bridge_read_endpoints_not_exposed_to_web_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patient IDs from /ris/state and /health must not be readable by arbitrary websites."""
    monkeypatch.setattr(
        mammo_ris_inject,
        "read_ris_state",
        lambda: {"ok": True, "bridgeRunning": True, "agentVersion": 5, "patientId": "0291880"},
    )
    ext_origin = f"chrome-extension://{mammo_bridge_server.EXTENSION_ID}"

    srv = mammo_bridge_server.BridgeHttpServer("127.0.0.1", 0)
    srv.start()
    try:
        base = f"http://127.0.0.1:{srv.port}"

        def _get(path: str, headers: dict, method: str = "GET"):
            req = urllib.request.Request(f"{base}{path}", headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=2.0) as resp:
                    return resp.status, dict(resp.headers), resp.read().decode("utf-8")
            except urllib.error.HTTPError as exc:
                return exc.code, dict(exc.headers), exc.read().decode("utf-8")

        for path in ("/ris/state", "/health"):
            # Web page origin: rejected, no CORS grant, no patient ID in body
            code, hdrs, body = _get(path, {"Origin": "https://evil.example"})
            assert code == 403
            assert "Access-Control-Allow-Origin" not in hdrs
            assert "0291880" not in body

            # Extension origin: allowed and echoed back (never "*")
            code, hdrs, body = _get(path, {"Origin": ext_origin})
            assert code == 200
            assert hdrs.get("Access-Control-Allow-Origin") == ext_origin
            assert "0291880" in body

            # No Origin (extension service worker / local tools): allowed, no wildcard CORS
            code, hdrs, body = _get(path, {})
            assert code == 200
            assert hdrs.get("Access-Control-Allow-Origin") != "*"

            # DNS-rebinding style Host header: rejected
            code, _hdrs, body = _get(path, {"Host": f"evil.example:{srv.port}"})
            assert code == 403
            assert "0291880" not in body

        # CORS preflight from a web page gets no grant
        code, hdrs, _body = _get(
            "/ris/state",
            {
                "Origin": "https://evil.example",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Private-Network": "true",
            },
            method="OPTIONS",
        )
        assert code == 403
        assert "Access-Control-Allow-Origin" not in hdrs
        assert "Access-Control-Allow-Private-Network" not in hdrs
    finally:
        srv.stop()


# ---------------------------------------------------------------------------
# Cross-file consistency (extension key <-> Extension ID <-> installer)
# ---------------------------------------------------------------------------
def test_extension_id_consistency_and_content_hooks() -> None:
    manifest = json.loads((RIGHT_PC / "chrome-extension" / "manifest.json").read_text(encoding="utf-8"))
    der = base64.b64decode(manifest["key"])
    digest = hashlib.sha256(der).digest()[:16]
    computed_id = "".join(chr(ord("a") + (b >> 4)) + chr(ord("a") + (b & 0xF)) for b in digest)

    assert computed_id == mammo_bridge_server.EXTENSION_ID
    assert computed_id == right_pc_installer.EXTENSION_ID

    content_js = (RIGHT_PC / "chrome-extension" / "content.js").read_text(encoding="utf-8")
    for expected_token in ("mh-ris-status", "mh-ris-inject-now", "mh-ris-auto-check", "btn-copy", "ANCHOR_NOT_FOUND"):
        assert expected_token in content_js


def test_ris_features_gated_by_page_radiologist() -> None:
    """Shared reporting PC: only the allowed radiologist's mammo.html pages may touch RIS."""
    import re

    content_js = (RIGHT_PC / "chrome-extension" / "content.js").read_text(encoding="utf-8")
    allowed = re.search(r"const RIS_ALLOWED_RADIOLOGISTS = \[([^\]]*)\];", content_js)
    assert allowed is not None
    assert "'邱則誠'" in allowed.group(1)
    assert "document.getElementById('radiologist')" in content_js

    def _body(fn_name: str) -> str:
        start = content_js.index(f"function {fn_name}(")
        return content_js[start:start + 600]

    # Status polling (which can wake the bridge) and every inject path check the radiologist first
    assert "updateRisGateUi()" in _body("refreshRisStatus").split("chrome.runtime.sendMessage")[0]
    assert "isRisAllowedRadiologist()" in _body("triggerRisInject").split("sendRisInject")[0]
    copy_hook = content_js[content_js.index("closest('button.btn-copy')"):]
    assert copy_hook.index("isRisAllowedRadiologist()") < copy_hook.index("triggerRisInject(")


def test_extension_only_runs_on_hospital_mammo_page(tmp_path: Path) -> None:
    """Pages elsewhere on the internet must not get workstation findings or reach RIS."""
    import shutil
    import subprocess

    manifest = json.loads((RIGHT_PC / "chrome-extension" / "manifest.json").read_text(encoding="utf-8"))
    for pattern in manifest["content_scripts"][0]["matches"]:
        assert pattern.startswith(("http://xray1101.pohai.org.tw/", "https://xray1101.pohai.org.tw/", "file:///")), pattern
        assert "*://*" not in pattern

    content_js = (RIGHT_PC / "chrome-extension" / "content.js").read_text(encoding="utf-8")
    copy_hook = content_js[content_js.index("document.addEventListener('click', (event) => {"):]
    assert copy_hook.index("event.isTrusted") < copy_hook.index("triggerRisInject(")

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    # The harness eval()s our own background.js from the repo (not external input) so the
    # real isMammoTabUrl is exercised without exporting it from the service worker.
    harness = tmp_path / "check_urls.js"
    harness.write_text(
        "const noop = { addListener() {} };\n"
        "globalThis.chrome = { runtime: { id: 'ext', onMessage: noop, onConnect: noop, onInstalled: noop,"
        " onStartup: noop }, alarms: { onAlarm: noop } };\n"
        f"eval(require('fs').readFileSync({json.dumps(str(RIGHT_PC / 'chrome-extension' / 'background.js'))}, 'utf8')"
        " + '\\n;globalThis.__check = isMammoTabUrl; globalThis.__sender = isTrustedMammoSender;');\n"
        "const urls = JSON.parse(process.argv[2]);\n"
        "const good = 'http://xray1101.pohai.org.tw/report/mammo.html?pid=1';\n"
        "const senders = [\n"
        "  globalThis.__sender({ id: 'ext', url: good, tab: { url: good } }),\n"
        "  globalThis.__sender({ id: 'ext', url: good, tab: { url: 'https://evil.example/' } }),\n"
        "  globalThis.__sender({ id: 'ext', url: 'https://evil.example/', tab: { url: good } }),\n"
        "  globalThis.__sender({ id: 'other', url: good, tab: { url: good } }),\n"
        "  globalThis.__sender({ id: 'ext', url: good }),\n"
        "];\n"
        "console.log(JSON.stringify({ urls: urls.map((u) => globalThis.__check(u)), senders }));\n",
        encoding="utf-8",
    )
    cases = {
        "http://xray1101.pohai.org.tw/report/mammo.html?pid=1&doctor=x": True,
        "https://xray1101.pohai.org.tw/report/mammo.html": True,
        "file:///C:/test/mammo.html": True,
        "https://evil.example/mammo.html": False,
        "https://evil.example/x?u=mammo.html": False,
        "https://xray1101.pohai.org.tw.evil.example/report/mammo.html": False,
        "http://xray1101.pohai.org.tw/report/mammo.html.evil": False,
        "http://xray1101.pohai.org.tw/other/mammo.html": False,
        "": False,
    }
    out = subprocess.run(
        [node, str(harness), json.dumps(list(cases))], capture_output=True, text=True, timeout=30, check=True
    )
    result = json.loads(out.stdout.strip())
    assert result["urls"] == list(cases.values())
    # Only a hospital-page frame inside a hospital-page tab, from this extension, is trusted
    assert result["senders"] == [True, False, False, False, False]


def test_installer_native_host_and_staging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_exe = tmp_path / "MammoRisBridge.exe"
    fake_exe.write_bytes(b"MZ-stub")
    fake_jar = tmp_path / "RisBridgeAgent.jar"
    _make_jar(fake_jar, 5)
    fake_sel = tmp_path / "ris_selectors.json"
    fake_sel.write_text('{"examCaption": "Exam"}', encoding="utf-8")

    monkeypatch.setattr(
        right_pc_installer,
        "_payload_paths",
        lambda: (str(fake_exe), str(RIGHT_PC / "chrome-extension"), str(fake_jar), str(fake_sel)),
    )

    install_dir = tmp_path / "installed"
    res = right_pc_installer.perform_install(
        str(install_dir),
        enable_startup=False,
        create_shortcut=False,
        install_jre_bridge=False,
        launch_after=False,
        elevate_ris_bridge=False,
        register_system=False,
    )
    assert res["ris_bridge"] == "skipped"
    assert (install_dir / "MammoRisBridge.exe").is_file()
    assert (install_dir / "RisBridgeAgent.jar").is_file()
    assert (install_dir / "ris_selectors.json").is_file()
    assert (install_dir / "chrome-extension" / "manifest.json").is_file()
    assert (install_dir / "native_host.bat").is_file()

    nh = json.loads((install_dir / "native_host.json").read_text(encoding="utf-8"))
    assert nh["name"] == right_pc_installer.NATIVE_HOST_NAME
    assert nh["allowed_origins"] == [f"chrome-extension://{right_pc_installer.EXTENSION_ID}/"]
