"""Tests for Right-PC RIS injection, demographics reading, boilerplate replacement, and JRE setup."""

from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RIGHT_PC = ROOT / "right-pc"
if str(RIGHT_PC) not in sys.path:
    sys.path.insert(0, str(RIGHT_PC))

from app import config as right_pc_config
from bridge import handoff_store, mammo_ris_inject, ris_bridge_setup
from installer import installer as right_pc_installer


@pytest.fixture(autouse=True)
def _one_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests fake the replies; the agent behind them stays the same one."""
    monkeypatch.setattr(mammo_ris_inject, "read_endpoint", lambda: (4001, "t"))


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

    # Text below the two lines may be somebody's: never removed without asking.
    assert mammo_ris_inject.replace_mammo_boilerplate(existing, new_report)[:2] == (None, "STAGED_TEXT_EDITED")
    existing = existing.split("\r\n\r\n")[0]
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
    )
    assert mammo_ris_inject.replace_mammo_boilerplate(existing + "Old trailing note", "> New finding")[1] == (
        "STAGED_TEXT_EDITED")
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
            return {"ok": True, "agentVersion": mammo_ris_inject.MIN_AGENT_VERSION}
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
        "> Small lymph nodes in the bilateral axilla, benign finding is considered."
    )

    def fake_request(cmd: str, timeout: float = 4.0, **params):
        calls.append((cmd, params))
        if cmd == "ping":
            return {"ok": True, "agentVersion": mammo_ris_inject.MIN_AGENT_VERSION}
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
# RIS demographics reading (Agent v7 read_worklist_row + v6 fallback)
# ---------------------------------------------------------------------------
def test_read_ris_patient_demographics_v7_and_stale_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_v7(cmd: str, timeout: float = 4.0, **params):
        if cmd == "ping":
            return {"ok": True, "agentVersion": 7}
        if cmd == "read_worklist_row":
            return {
                "ok": True,
                "panelFound": True,
                "rowFound": True,
                "rowMatchesVisible": True,
                "visiblePatientId": "0291880",
                "visibleAccessionNo": "EX123",
                "patientId": "0291880",
                "accessionNo": "HX-260301197",
                "patientName": "王小明",
                "nationalId": "a123456789",
                "birthDate": "1975/05/06 00:00:00",
                "examDate": "2026.12.15",
                "examCode": "HMAMM041A21001",
                "doctorName": "邱則誠",
                "techName": "林技師",
                "remark": "病人左側曾開刀，請注意疤痕",
            }
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr(mammo_ris_inject, "_request", fake_v7)
    demo = mammo_ris_inject.read_ris_patient_demographics()
    assert demo["ok"] is True
    assert demo["demographicsComplete"] is True
    assert demo["patientId"] == "0291880"
    assert demo["accessionNo"] == "HX-260301197"
    assert demo["patientName"] == "王小明"
    assert demo["nationalId"] == "A123456789"
    assert demo["birthDate"] == "1975-05-06"
    assert demo["examDate"] == "2026-12-15"
    assert demo["examCode"] == "HMAMM041A21001"
    assert demo["doctorName"] == "邱則誠"
    assert demo["remark"] == "病人左側曾開刀，請注意疤痕"

    # Stale worklist row (rowMatchesVisible=False) must NOT leak another patient's ID/DOB
    def fake_stale(cmd: str, timeout: float = 4.0, **params):
        if cmd == "ping":
            return {"ok": True, "agentVersion": 7}
        if cmd == "read_worklist_row":
            return {
                "ok": True,
                "panelFound": True,
                "rowFound": True,
                "rowMatchesVisible": False,
                "visiblePatientId": "0291880",
                "visibleAccessionNo": "EX123",
                "patientId": "9999999",
                "nationalId": "B999999999",
                "birthDate": "1990-01-01",
                "remark": "別人的備註不應顯示",
            }
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr(mammo_ris_inject, "_request", fake_stale)
    stale_demo = mammo_ris_inject.read_ris_patient_demographics()
    assert stale_demo["ok"] is True
    assert stale_demo["demographicsComplete"] is False
    assert stale_demo["patientId"] == "0291880"
    assert stale_demo["accessionNo"] == "EX123"
    assert stale_demo["nationalId"] == ""
    assert stale_demo["birthDate"] == ""
    assert stale_demo["remark"] == ""


def test_read_ris_patient_demographics_v6_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_v6(cmd: str, timeout: float = 4.0, **params):
        if cmd == "ping":
            return {"ok": True, "agentVersion": 6}
        if cmd == "read_report":
            return {"ok": True, "patientId": "0291880", "accessionNo": "EX123", "reportFound": True, "reportText": ""}
        if cmd == "inspect":
            return {
                "ok": True,
                "components": [
                    {"path": "F0/ReportMainPanel$PatientBasicPanel[0]/JLabel[0]", "class": "javax.swing.JLabel", "text": "姓名", "x": 100, "y": 10, "w": 40, "h": 20},
                    {"path": "F0/ReportMainPanel$PatientBasicPanel[0]/PohaiTextField[0]", "class": "com.pohai.PohaiTextField", "isTextInput": True, "text": "王小明", "x": 95, "y": 34, "w": 60, "h": 24},
                ],
            }
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr(mammo_ris_inject, "_request", fake_v6)
    demo = mammo_ris_inject.read_ris_patient_demographics()
    assert demo["ok"] is True
    assert demo["demographicsComplete"] is False
    assert demo["needsRisRestartForIdDob"] is True
    assert demo["patientId"] == "0291880"
    assert demo["patientName"] == "王小明"


def test_ris_features_gated_by_radiologist() -> None:
    assert "邱則誠" in right_pc_config.RIS_ALLOWED_RADIOLOGISTS
    assert right_pc_config.is_radiologist_allowed("邱則誠醫師") is True
    assert right_pc_config.is_radiologist_allowed("邱則誠") is True
    assert right_pc_config.is_radiologist_allowed("游勝嵐醫師") is False


def test_installer_right_pc_staging_and_legacy_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_exe = tmp_path / "MammoSoonRight.exe"
    fake_exe.write_bytes(b"MZ-stub")
    fake_jar = tmp_path / "RisBridgeAgent.jar"
    _make_jar(fake_jar, 7)
    fake_sel = tmp_path / "ris_selectors.json"
    fake_sel.write_text('{"examCaption": "Exam"}', encoding="utf-8")

    monkeypatch.setattr(
        right_pc_installer,
        "_payload_paths",
        lambda: (str(fake_exe), str(fake_jar), str(fake_sel)),
    )

    install_dir = tmp_path / "installed"
    # Simulate legacy v1.3.x artifacts inside install_dir before upgrade
    (install_dir / "chrome-extension").mkdir(parents=True)
    (install_dir / "chrome-extension" / "manifest.json").write_text('{"name": "Mammo Soon"}', encoding="utf-8")
    (install_dir / "MammoRisBridge.exe").write_bytes(b"old")
    (install_dir / "native_host.bat").write_text("old", encoding="utf-8")
    (install_dir / "native_host.json").write_text("{}", encoding="utf-8")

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
    assert (install_dir / "MammoSoonRight.exe").is_file()
    assert (install_dir / "RisBridgeAgent.jar").is_file()
    assert (install_dir / "ris_selectors.json").is_file()
    # Legacy v1.3.x files cleaned up on upgrade
    assert not (install_dir / "chrome-extension").exists()
    assert not (install_dir / "MammoRisBridge.exe").exists()
    assert not (install_dir / "native_host.bat").exists()
    assert not (install_dir / "native_host.json").exists()

    assert ris_bridge_setup.ris_agent_auto_install_enabled(str(install_dir)) is False

    # Uninstall removes only what the installer put there
    (install_dir / "my_notes.txt").write_text("keep me", encoding="utf-8")
    right_pc_installer.remove_installed_files(str(install_dir))
    assert (install_dir / "my_notes.txt").read_text(encoding="utf-8") == "keep me"
    assert not (install_dir / "MammoSoonRight.exe").exists()
    assert not (install_dir / right_pc_installer.INSTALL_MANIFEST_NAME).exists()


def test_installer_removes_empty_folder_and_ignores_escaping_manifest(tmp_path: Path) -> None:
    install_dir = tmp_path / "inst"
    (install_dir / "sub").mkdir(parents=True)
    (install_dir / "sub" / "a.txt").write_text("x", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("do not delete", encoding="utf-8")
    right_pc_installer._write_install_manifest(str(install_dir), ["sub/a.txt", "../outside.txt"])

    right_pc_installer.remove_installed_files(str(install_dir))
    assert outside.read_text(encoding="utf-8") == "do not delete"
    assert not install_dir.exists()


def test_bridge_settings_default_off(tmp_path: Path) -> None:
    assert ris_bridge_setup.ris_agent_auto_install_enabled(str(tmp_path)) is False
    ris_bridge_setup.write_bridge_settings(str(tmp_path), True)
    assert ris_bridge_setup.ris_agent_auto_install_enabled(str(tmp_path)) is True
    ris_bridge_setup.write_bridge_settings(str(tmp_path), False)
    assert ris_bridge_setup.ris_agent_auto_install_enabled(str(tmp_path)) is False
    (tmp_path / ris_bridge_setup.BRIDGE_SETTINGS_NAME).write_text("{broken", encoding="utf-8")
    assert ris_bridge_setup.ris_agent_auto_install_enabled(str(tmp_path)) is False


def test_accessibility_properties_keeps_latin1_and_other_agents(tmp_path: Path) -> None:
    jre_dir = tmp_path / "jre"
    (jre_dir / "lib").mkdir(parents=True)
    props = jre_dir / "lib" / "accessibility.properties"
    original = "# Konfiguration für Zugänglichkeit\r\nassistive_technologies=other.Agent\r\nscreen_magnifier_present=true\r\n"
    props.write_bytes(original.encode("latin-1"))

    ris_bridge_setup._register_props(str(jre_dir))
    text = props.read_bytes().decode("latin-1")
    assert "für Zugänglichkeit" in text
    assert "screen_magnifier_present=true" in text
    assert "other.Agent" in text and "risbridge.RisBridgeAgent" in text

    ris_bridge_setup._unregister_props(str(jre_dir))
    text2 = props.read_bytes().decode("latin-1")
    assert "für Zugänglichkeit" in text2
    assert "other.Agent" in text2
    assert "risbridge.RisBridgeAgent" not in text2
    leftovers = {p.name for p in (jre_dir / "lib").iterdir()} - {"accessibility.properties", "accessibility.properties.bak"}
    assert leftovers == set()


# ---------------------------------------------------------------------------
# Write is pinned to the verified editor, contents and exam
# ---------------------------------------------------------------------------
def _fake_agent(existing: str, accession: str = "EX123"):
    calls: list[tuple[str, dict]] = []

    def fake_request(cmd: str, timeout: float = 4.0, **params):
        calls.append((cmd, params))
        if cmd == "ping":
            return {"ok": True, "agentVersion": mammo_ris_inject.MIN_AGENT_VERSION}
        if cmd == "read_report":
            return {
                "ok": True,
                "patientId": "0291880",
                "accessionNo": accession,
                "reportFound": True,
                "reportPath": "F0/Exam",
                "reportText": existing,
            }
        if cmd == "insert_text":
            return {"ok": True, "mode": params.get("mode")}
        raise AssertionError(f"Unexpected cmd: {cmd}")

    return calls, fake_request


@pytest.mark.parametrize("ris_acc", ["EX123", "EX123001"])
def test_inject_pins_visible_accession(monkeypatch, ris_acc):
    calls, fake = _fake_agent("", accession=ris_acc)
    row = {"ok": True, "panelFound": True, "rowFound": True, "visiblePatientId": "0291880",
           "visibleAccessionNo": ris_acc, "patientId": "0291880", "accessionNo": ris_acc, "examDate": "2026-12-15"}
    monkeypatch.setattr(mammo_ris_inject, "_request",
                        lambda cmd, *a, **kw: dict(row) if cmd == "read_worklist_row" else fake(cmd, *a, **kw))
    inject = mammo_ris_inject.inject_mammo_report
    # The PACS form counts only when the worklist row gives that very pair.
    assert inject("> New", "291880", mode="replace_all", expected_accession=ris_acc + "001").error == (
        "ACCESSION_MISMATCH")
    row["accessionNo"] = ris_acc + "001"
    retry = inject("> New", "291880", mode="replace_all", expected_accession=ris_acc + "001",
                   expected_existing_hash=mammo_ris_inject.report_text_hash(""))
    assert retry.error == "ACCESSION_MISMATCH"
    assert inject("> New", "291880", mode="replace_all", expected_accession=ris_acc + "001").ok
    assert [p["expectedAccession"] for c, p in calls if c == "insert_text"] == [ris_acc]


def test_inject_sends_compare_and_swap_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    existing = "Custom text typed by the doctor"
    calls, fake = _fake_agent(existing)
    monkeypatch.setattr(mammo_ris_inject, "_request", fake)

    first = mammo_ris_inject.inject_mammo_report("> New", "291880")
    assert not first.ok and first.error == "ANCHOR_NOT_FOUND"
    d = first.to_dict()
    assert d["existingHash"] == mammo_ris_inject.report_text_hash(existing)
    assert d["risAccession"] == "EX123"

    res = mammo_ris_inject.inject_mammo_report(
        "> New", "291880", mode="replace_all",
        expected_accession=d["risAccession"], expected_existing_hash=d["existingHash"],
    )
    assert res.ok
    insert = [p for c, p in calls if c == "insert_text"][0]
    assert insert["expectedText"] == existing
    assert insert["requireExpectedText"] is True
    assert insert["expectedAccession"] == "EX123"
    assert insert["reportPath"] == "F0/Exam"


def test_inject_refuses_when_exam_or_contents_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    calls, fake = _fake_agent("Edited after the prompt", accession="EX123")
    monkeypatch.setattr(mammo_ris_inject, "_request", fake)
    changed = mammo_ris_inject.inject_mammo_report(
        "> New", "291880", mode="replace_all",
        expected_accession="EX123",
        expected_existing_hash=mammo_ris_inject.report_text_hash("What the user saw"),
    )
    assert not changed.ok and changed.error == "REPORT_CHANGED"

    other_exam = mammo_ris_inject.inject_mammo_report(
        "> New", "291880", mode="append", expected_accession="EX999",
    )
    assert not other_exam.ok and other_exam.error == "ACCESSION_MISMATCH"
    assert all(c != "insert_text" for c, _ in calls)


def test_agent_version_matches_java_source() -> None:
    assert mammo_ris_inject.MIN_AGENT_VERSION >= 6
    java = (RIGHT_PC / "ris_bridge" / "java" / "risbridge" / "RisBridgeAgent.java").read_text(encoding="utf-8")
    assert "AGENT_VERSION = 17;" in java
    # Raw row accessions under the same names as Rad-Soon's agent v12.
    assert 'result.put("rawAccessNo", accessNo)' in java and 'result.put("imageAccessNo", imgAcc)' in java
    assert '"row_attributes".equals(cmd)' in java
    # The report path trusts only exact, known order-name attributes; a fuzzy
    # order+name match (an ordering doctor, say) is only ever a probe hint.
    read_row = java.split("private void handleReadWorklistRow", 1)[1].split("private ", 1)[0]
    assert "findKnownOrderNameAttr(row)" in read_row
    assert "findOrderNameCandidates" not in read_row
    # Pohai keeps the order name in the report panel's 醫令清單 table, not the worklist row.
    assert "readOrderListTable(panel)" in read_row
    assert 'ORDER_LIST_TITLE = "\\u91ab\\u4ee4\\u6e05\\u55ae"' in java
    assert 'result.put("orderName", orderName)' in java
    assert '"read_worklist_row".equals(cmd)' in java


def test_order_name_bound_to_ris_worklist_row(monkeypatch):
    row = dict(ok=True, rowFound=True, rowMatchesVisible=True, visiblePatientId="00012",
               patientId="00012", accessionNo="A00123", visibleAccessionNo="A00123",
               orderName=" 乳房攝影 ", examCode="OTHER")
    def request(cmd, **kwargs):
        return dict(ok=True, agentVersion=9) if cmd == "ping" else dict(row)
    monkeypatch.setattr(mammo_ris_inject, "_request", request)
    assert mammo_ris_inject.read_ris_patient_demographics()["orderName"] == "乳房攝影"
    row["visibleAccessionNo"] = "OTHER"
    assert not mammo_ris_inject.read_ris_patient_demographics()["orderName"]
    row.update(visibleAccessionNo="A00123", rowMatchesVisible=False)
    assert not mammo_ris_inject.read_ris_patient_demographics()["orderName"]
    row.update(rowMatchesVisible=True, examCode="高風險")
    del row["orderName"]
    assert not mammo_ris_inject.read_ris_patient_demographics()["orderName"]



def test_same_accession_accepts_only_the_pacs_suffix():
    same = mammo_ris_inject.same_accession
    assert same("MG-123456789", "MG-123456789")
    assert same("MG-123456789001", "MG-123456789") and same("MG-123456789", "MG-123456789001")
    assert not same("MG-123456789002", "MG-123456789")
    assert not same("MG-123456790", "MG-123456789")
    assert not same("MG-12345678", "MG-123456789")
    assert not same("", "") and not same(None, "MG-1")


def test_order_name_kept_when_row_gives_pacs_accession(monkeypatch):
    row = dict(ok=True, rowFound=True, rowMatchesVisible=True, visiblePatientId="00012",
               patientId="00012", accessionNo="MG-123456789001", visibleAccessionNo="MG-123456789",
               orderName="高風險族群篩檢(40-74歲)(乳癌防治活動3D+s2D)", orderNameAttr="table:醫令清單")
    monkeypatch.setattr(mammo_ris_inject, "_request",
                        lambda cmd, **kw: dict(ok=True, agentVersion=11) if cmd == "ping" else dict(row))
    got = mammo_ris_inject.read_ris_patient_demographics()
    assert got["orderName"] == "高風險族群篩檢(40-74歲)(乳癌防治活動3D+s2D)"
    assert got["accessionNo"] == "MG-123456789001"  # PACS still gets the image accession
    row["accessionNo"] = "MG-123456789002"
    assert not mammo_ris_inject.read_ris_patient_demographics()["orderName"]


def test_benign_case_check_matches_pacs_accession():
    from app.main import RightPcController as C
    screen = C._exam_key(dict(ok=True, patientId="00012", accessionNo="MG-123456789"))
    row = C._exam_key(dict(ok=True, patientId="12", accessionNo="MG-123456789001"))
    assert C._same_exam(row, screen)
    assert not C._same_exam(C._exam_key(dict(ok=True, patientId="13", accessionNo="MG-123456789001")), screen)
    assert not C._same_exam(None, screen)

def test_ris_full_header_replaces_template_once():
    from app.report_generator import screening_report
    old = screening_report("B", "", "> Comparison with previous study: Yes:\n>    2023/03/01 : BI-RADS category 2",
                           order_name="高風險").split("> No suspicious")[0]
    existing = ("Clinical history: example\n" + old +
                "> No evident mass lesion, suspicious calcification, architectural distortion are identified.\n"
                "> Small lymph nodes in the bilateral axilla, benign finding is considered.")
    new = screening_report("L", "", "> Comparison with previous study: No 第一次篩檢",
                           order_name="Mammography", mastectomy=("R",))
    expected = "Clinical history: example\n" + new
    # It may be a temp-saved draft: only its fingerprint shows that nobody changed it since.
    mark = handoff_store.text_mark(existing.splitlines()[1:])
    assert mammo_ris_inject.replace_mammo_boilerplate(existing, new, (mark,))[0] == expected
    assert mammo_ris_inject.replace_mammo_boilerplate(existing, new)[:2] == (None, "STAGED_TEXT_EDITED")
    assert mammo_ris_inject.replace_from_line1(existing, new) == expected


def test_row_attribute_names_report_names_only(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def fake_request(cmd, **kw):
        calls.append(cmd)
        if cmd == "ping":
            return {"ok": True, "agentVersion": 10}
        return {"ok": True, "rowFound": True, "names": ["Patno", "Ordercode", "Ordername"],
                "orderNameAttr": "Ordername", "orderNameCandidates": ["Ordername"],
                "tables": [{"caption": "", "columns": ["醫令清單"], "rows": 1}, "junk"],
                "patientId": "0012345"}

    monkeypatch.setattr(mammo_ris_inject, "_request", fake_request)
    got = mammo_ris_inject.read_row_attribute_names()
    assert calls == ["ping", "row_attributes"]
    assert got == {"ok": True, "names": ["Patno", "Ordercode", "Ordername"],
                   "orderNameAttr": "Ordername", "candidates": ["Ordername"],
                   "tables": [{"caption": "", "columns": ["醫令清單"], "rows": 1}], "error": ""}


def test_row_attribute_names_need_agent_10(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mammo_ris_inject, "_request", lambda cmd, **kw: {"ok": True, "agentVersion": 9})
    got = mammo_ris_inject.read_row_attribute_names()
    assert got["ok"] is False and got["error"] == "AGENT_TOO_OLD" and got["names"] == []


def test_row_attribute_names_report_written_without_values(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app import main as right_pc_main

    monkeypatch.setattr(mammo_ris_inject, "read_row_attribute_names", lambda: {
        "ok": True, "names": ["Patno", "OrderdrName"], "orderNameAttr": "",
        "candidates": ["OrderdrName"], "error": "",
        "tables": [{"caption": "", "columns": ["醫令清單"], "rows": 2}]})
    out = tmp_path / "attrs.txt"
    assert right_pc_main.main(["--ris-row-attributes", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    assert "醫囑名稱欄位：未找到" in text and "可能的欄位：OrderdrName" in text and "Patno" in text
    assert "「無標題」 醫令清單 （2 列）" in text


def test_row_attribute_report_to_missing_folder_fails_quietly(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app import main as right_pc_main

    monkeypatch.setattr(mammo_ris_inject, "read_row_attribute_names", lambda: {
        "ok": True, "names": ["Patno"], "orderNameAttr": "", "candidates": [], "error": ""})
    assert right_pc_main.main(["--ris-row-attributes", str(tmp_path / "no-such-dir" / "a.txt")]) == 1
