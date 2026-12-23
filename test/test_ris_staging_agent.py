"""The real RisBridgeAgent inside a small fake Swing RIS (test/java), driven over its own socket.

Needs a JDK 8 (javac that still targets 1.4) and Xvfb; skipped where either is missing. Set
MAMMO_TEST_JDK to the JDK folder to use another one. Orders and names are fictional.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "ris-probe"))

import ris_staging_probe as probe
from app.report_generator import density_line, exam_protocol, generate_birads_report, report_header, screening_report, staged_report
from bridge.handoff_store import text_mark
from bridge import (
    handoff_pipeline as pipeline,
    handoff_store as store,
    mammo_ris_inject as ris,
    prior_comparison as prior,
    prior_sync as sync,
    ris_follow,
    ris_staging as staging,
)

AGENT = ROOT / "right-pc" / "ris_bridge" / "java" / "risbridge" / "RisBridgeAgent.java"
FAKE = [ROOT / "test/java/com/oratech/ris/client/ReportMainPanel.java", ROOT / "test/java/fakeris/FakeRis.java"]
BUILD = ROOT / "right-pc" / "ris_bridge" / "Build-RisBridge.ps1"
JDK = Path(os.environ.get("MAMMO_TEST_JDK") or "/workspace/cloud-dev/tools-jdk/jdk8u514-b01")
ORDER = "自費乳房攝影"  # what the fake order list shows unless a test says otherwise
NO_PRIOR = "> Comparison with previous study: No 第一次篩檢"
MARKERS = ("> No evident mass lesion, suspicious calcification, architectural distortion are identified.\n"
           "> Small lymph nodes in the bilateral axilla, benign finding is considered.")
TEMPLATE = ("Mammography of bilateral breasts on both craniocaudal and mediolateral oblique views was performed "
            "smoothly. It reveals:\n"
            "Comparison with previous study: Yes:\n20// :\n\n" + MARKERS)
DRAFT = staged_report(ORDER, "B", NO_PRIOR)
PRIVATE = ("0012345", "合成測試病人甲", "合成醫師", "合成備註", "A100000001", "1970-01-01", "T0001", "TESTMG01")

needs_jdk = pytest.mark.skipif(not (JDK / "bin" / "javac").is_file(), reason="JDK 8 not available")
needs_x = pytest.mark.skipif(not shutil.which("xvfb-run"), reason="Xvfb not available")


# ------------------------------------------------------------------ Java 1.4


# Added in Java 5 or later. javac -target 1.4 on a newer JDK accepts them silently.
TOO_NEW = re.compile(
    r"java/lang/(?:StringBuilder|Iterable|Enum|Appendable|ProcessBuilder)|java/util/concurrent|java/lang/annotation"
    r"|java/lang/String\.(?:contains|isEmpty|format|join|replace:\(Ljava/lang/CharSequence)"
    r"|java/lang/(?:Integer|Long|Short|Byte|Double|Float|Character)\.valueOf:\([IJSBDFC]\)"
    r"|java/lang/Boolean\.parseBoolean|java/util/Arrays\.(?:toString|copyOf|deepToString)"
    r"|java/awt/Window\.getWindows|getComponentPopupMenu|java/lang/System\.nanoTime")


@needs_jdk
def test_agent_compiles_for_java_1_4(tmp_path):
    subprocess.run([JDK / "bin/javac", "-encoding", "UTF-8", "-source", "1.4", "-target", "1.4", "-Xlint:-options",
                    "-d", tmp_path, AGENT], check=True, capture_output=True)
    classes = sorted(tmp_path.rglob("*.class"))
    assert len(classes) > 5
    for path in classes:
        assert int.from_bytes(path.read_bytes()[6:8], "big") == 48, path.name
    dump = subprocess.run([JDK / "bin/javap", "-verbose", "-private", *classes], check=True, capture_output=True,
                          text=True).stdout
    assert "java/lang/StringBuffer" in dump
    assert TOO_NEW.findall(dump) == []


def _method(java: str, name: str) -> str:
    """The source of one top-level method of the agent."""
    start = re.search(rf"^    (?:private |static |final )+[\w\[\]]+ {name}\(", java, re.M).start()
    return java[start:java.index("\n    }\n", start)]


def test_agent_source_keeps_the_probe_read_only_and_the_click_single():
    java = AGENT.read_text(encoding="utf-8")
    part = java[java.index("// Staging probe (read-only)"):java.index("    // Helpers\n")]
    probe_part = part[:part.index("one staging operation".capitalize())] if "One staging operation" in part else part
    changes = r"\.(?:doClick|requestFocus\w*|set(?!Accessible)[A-Z]\w*|dispatchEvent|postEvent|select\w*|grabFocus)\("
    for name in re.findall(r"^    private \w+ (probe\w+|handleProbeStaging)\(", part, re.M):
        assert not re.search(changes, _method(java, name)), name
    assert "doClick" not in probe_part
    assert part.count(".doClick(") == 1 and "Robot" not in part
    assert not re.search(r"postEvent|getLocation|\.keyPress|setSelected|requestFocus", part)


def test_test_only_classes_stay_out_of_the_jar():
    script = BUILD.read_text(encoding="utf-8-sig")
    assert "java\\risbridge\\RisBridgeAgent.java" in script
    assert "fakeris" not in script.lower() and "test\\java" not in script.lower()


# ------------------------------------------------------------------ fake RIS


class FakeRis:
    def __init__(self, folder: Path):
        self.state_file = folder / "bridge.json"
        classes = folder / "classes"
        classes.mkdir()
        subprocess.run([JDK / "bin/javac", "-nowarn", "-encoding", "UTF-8", "-d", classes, AGENT, *FAKE],
                       check=True, capture_output=True)
        self.process = subprocess.Popen(
            ["xvfb-run", "-a", str(JDK / "bin/java"), f"-Drisbridge.stateFile={self.state_file}",
             "-cp", str(classes), "fakeris.FakeRis"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8")
        assert self.process.stdout.readline().strip() == "READY"
        self.serial = 0

    def _send(self, line: str) -> str:
        self.process.stdin.write(line + "\n")
        self.process.stdin.flush()
        return self.process.stdout.readline().rstrip("\n")

    def state(self) -> dict:
        out = dict(part.split("=", 1) for part in self._send("state").split("\t"))
        out["text"] = out["text"].replace("\\n", "\n")
        return out

    def reset(self, **options) -> ris_follow.Target:
        """A fresh fictional order: the agent never stages the same one twice in a session."""
        self.serial += 1
        options.setdefault("acc", f"Mg-{self.serial:04}")
        options = {k: str(v).replace("\n", "\\n") for k, v in options.items()}
        assert self._send("\t".join(["reset", *(f"{k}={v}" for k, v in options.items())])) == "OK"
        last = None
        for _ in range(40):  # let focus settle after a dialog of the case before
            now = self.state()
            if now == last:
                break
            last = now
            time.sleep(0.05)
        return ris_follow.Target(options.get("pid", "0012345"), options["acc"], options.get("exam", "2026-12-19"))

    def close(self) -> None:
        self.process.stdin.close()
        try:
            self.process.wait(10)
        except subprocess.TimeoutExpired:
            self.process.kill()


@pytest.fixture(scope="module")
def fake(tmp_path_factory):
    if not (JDK / "bin" / "javac").is_file() or not shutil.which("xvfb-run"):
        pytest.skip("JDK 8 or Xvfb not available")
    app = FakeRis(tmp_path_factory.mktemp("fake-ris"))
    yield app
    app.close()


@pytest.fixture
def agent(fake, monkeypatch):
    monkeypatch.setattr(ris, "STATE_FILE", str(fake.state_file))
    monkeypatch.setattr(ris, "AGENT_PROCESS_GUARD", None)
    monkeypatch.setattr(ris, "load_selectors", lambda: dict(
        json.loads((ROOT / "right-pc/ris_bridge/ris_selectors.json").read_text(encoding="utf-8"))))
    for _ in range(100):
        try:
            if ris._request("ping")["ok"]:
                break
        except OSError:
            time.sleep(0.05)
    return fake


@pytest.fixture
def profile(agent) -> dict:
    """The way the hospital makes one: probe before and after a manual 暫存, draft, then verify."""
    agent.reset(acc="Mg-PROFILE")
    before = probe.read_live()
    agent.reset(acc="Mg-PROFILE", status="T", text=DRAFT)
    doc = probe.skeleton(before, probe.read_live())
    assert doc["verified"] is False and doc["checks"] == []
    with pytest.raises(ValueError):
        staging.parse_profile(doc)
    assert len(doc["todo"]) == 1, doc["todo"]
    doc.update(verified=True, checks=["probe", "step2", "step3"])
    return doc


def stage(profile: dict, shown: ris_follow.Target, report=DRAFT, **changes) -> dict:
    sel = ris.load_selectors()
    request = dict(
        opId=store.new_op(), caseKey=shown.case.key, draftVersion=1, orderName=ORDER, report=report,
        profile=profile,
        target={"patientId": shown.pid, "accessionNo": shown.acc, "rawAccessNo": shown.acc,
                "imageAccessNo": shown.acc + "001", "examDate": shown.exam},
        patientPath=sel["patientPath"], accessionPath=sel["accessionPath"], reportPath=sel["reportPath"])
    request.update(changes)
    return ris._request("stage_draft", timeout=40, **request)


def untouched(state: dict, text: str = "") -> bool:
    return (state["text"] == text and state["edits"] == "0" and state["stageClicks"] == "0"
            and state["formalClicks"] == "0" and state["inputEvents"] == "0")


# ------------------------------------------------------------------ reading


def test_ping_and_raw_accession_fields(agent):
    ping = ris._request("ping")
    source = int(re.search(r"AGENT_VERSION = (\d+);", AGENT.read_text(encoding="utf-8"))[1])
    assert ping["agentVersion"] == source and {"stage_full_draft", "stage_verified_editor"} < set(ping["capabilities"])
    assert "stage_draft" not in ping["capabilities"]  # that promised a comparison-only write
    target = agent.reset(raw="Mg-RAW", image="Mg-IMG")
    row = pipeline.AgentPort().read_row()
    assert row["rawAccessNo"] == "Mg-RAW" and row["imageAccessNo"] == "Mg-IMG"
    assert row["visibleAccessionNo"] == target.acc and ris_follow.verify(row).error == "ACC_MISMATCH"
    target = agent.reset()
    assert ris_follow.verify(pipeline.AgentPort().read_row()).target == target


def test_probe_changes_nothing_and_leaks_nothing(agent):
    prose = "合成報告內文 private prose\n" + NO_PRIOR + "\n" + MARKERS
    agent.reset(text=prose)
    before = agent.state()
    sel = ris.load_selectors()
    raw = ris._request("probe_staging", patientPath=sel["patientPath"], accessionPath=sel["accessionPath"],
                       reportPath=sel["reportPath"])
    assert raw["ok"] is True
    assert agent.state() == before
    text = json.dumps(raw, ensure_ascii=False)
    for secret in (*PRIVATE, "private prose", "合成報告內文", "Mg-0", "2024/01/02", "2026-12-19"):
        assert secret not in text, secret
    assert raw["report"]["pureTemplate"] is False and "templateSha256" not in raw["report"]
    assert [line["kind"] for line in raw["report"]["lines"]] == ["other", "comparison", "marker1", "marker2"]
    assert raw["report"]["lines"][0] == {"len": len("合成報告內文 private prose"), "blank": False, "bullet": False, "kind": "other"}
    labels = {b["text"]: b for b in raw["buttons"] if not b["menuItem"]}
    assert labels["暫存"]["stageLabel"] and not labels["存檔(F2)"]["stageLabel"]
    assert not labels["存檔發送(F3)"]["stageLabel"] and "<len:7>" in labels  # the button with a name on it
    assert labels["簽核"]["visible"] is False
    status = {f["name"]: f["value"] for f in raw["worklist"]["statusFields"]}
    assert status == {"Reportstatus": "N", "Lockflag": "0", "Tempsavename": "<excluded>", "Statustext": "<len:11>"}
    assert raw["tables"][0]["status"] == [{"column": 1, "name": "報告狀態", "value": "已完成"}]


def test_probe_tells_an_unanswered_template(agent):
    for text, pure in ((TEMPLATE, True), (MARKERS, True), ("", False), (NO_PRIOR + "\n" + MARKERS, False),
                       (TEMPLATE.replace("20// :", "2024/05/01 :"), False), (MARKERS + "\nextra", False),
                       (MARKERS + "\n" + MARKERS, False)):
        agent.reset(text=text)
        assert probe.read_live()["report"]["pureTemplate"] is pure, text
    agent.reset(text=DRAFT)
    assert [line["kind"] for line in probe.read_live()["report"]["lines"]] == [
        "opening", "blank", "technique", "comparison", "composition", "marker1", "marker2"]
    # The physician's formal density line in every v2025 form, and the one written before it.
    lines = [density_line(side, density) for side in "BL" for density in "abcd"]
    lines.append("> Breast composition categories: c - the breast is heterogeneously dense, which may obscure small masses.")
    agent.reset(text="\n".join(lines))
    assert {line["kind"] for line in probe.read_live()["report"]["lines"]} == {"composition"}


def test_probe_pair_shows_a_row_jump_without_naming_it(agent):
    agent.reset(acc="Mg-JUMP1")
    before = probe.read_live()
    agent.reset(acc="Mg-JUMP2", status="T")
    after = probe.read_live()
    assert any("跳列" in line for line in probe.diff(before, after))
    assert any("同一張檢單" in t for t in probe.skeleton(before, after)["todo"])


# ------------------------------------------------------------------ staging


def test_blank_exam_gets_the_whole_text(agent, profile):
    target = agent.reset()
    block = prior.comparison_block(sync.Result("found", (
        sync.Prior("2024-05-01", "internal", "reported", "4A"), sync.Prior("2023-02-15", "external", "image_only"),
        sync.Prior("2022-02-15", "internal", "unknown"))))
    text = staged_report(ORDER, "B", block)
    receipt = stage(profile, target, text, draftVersion=7)
    assert receipt["outcome"] == "staged" and receipt["ok"] is True and receipt["reason"] == ""
    assert receipt["draftVersion"] == 7 and receipt["caseKey"] == target.case.key
    state = agent.state()
    assert state["text"] == text and block in text and text.endswith("\n" + MARKERS)
    assert (state["stageClicks"], state["formalClicks"], state["inputEvents"], state["status"]) == ("1", "0", "0", "T")
    assert not any(secret in json.dumps(receipt, ensure_ascii=False) for secret in (*PRIVATE, target.acc))


@pytest.mark.parametrize("order", [
    "自費乳房攝影", "高風險族群篩檢(40-74歲)", "乳房攝影", "巡迴車篩檢", "乳篩", "乳癌篩檢", "Mammography", " mammography",
    "合成其他檢查"])
def test_agent_accepts_what_python_builds_for_every_order(agent, profile, order):
    for side in "BRL":
        for block in (NO_PRIOR, "> Comparison with previous study: No 無法取得舊片",
                      "> Comparison with previous study: Yes:\n>    2024/05/01 : BI-RADS category 2\n>    2023/02/15"):
            # Refused later, for the profile, only when the text itself was accepted.
            assert stage({}, agent.reset(), staged_report(order, side, block),
                         orderName=order)["reason"] == "PROFILE_INVALID"
    target = agent.reset(orders=order)
    text = staged_report(order, "L", NO_PRIOR)
    assert stage(profile, target, text, orderName=order.strip())["outcome"] == "staged"
    assert agent.state()["text"] == text


@pytest.mark.parametrize("side", ["B", "L"])
@pytest.mark.parametrize("kind", ["1", "2", "0"])
def test_formal_report_replaces_the_staged_text_in_ris(agent, profile, side, kind):
    target = agent.reset()
    draft = staged_report(ORDER, side, NO_PRIOR)
    assert stage(profile, target, draft)["outcome"] == "staged"
    if kind == "0":
        formal = report_header(ORDER, side, NO_PRIOR, "d") + "\n" + generate_birads_report(
            [{"type": "arch", "side": "Lt"}], {}, imaged_side=side)
    else:
        formal = screening_report(side, "> Benign finding." if kind == "2" else "", NO_PRIOR, order_name=ORDER, density="d")
    result = ris.inject_mammo_report(formal, PRIVATE[0], expected_accession=target.acc)
    assert result.error == "STAGED_TEXT_EDITED" and agent.state()["text"] == draft  # nothing proves it is unchanged
    result = ris.inject_mammo_report(formal, PRIVATE[0], expected_accession=target.acc,
                                     staged=(text_mark(draft.splitlines()),))
    assert result.ok, result
    assert agent.state()["text"] == formal and formal.count("Breast density:") == 1


def test_exam_with_only_blank_space_counts_as_blank(agent, profile):
    assert stage(profile, agent.reset(text=" \n\n"))["outcome"] == "staged"
    assert agent.state()["text"] == DRAFT


def test_cases_are_compared_only_within_one_ris_session(agent):
    """M8: another RIS start counts from 1 again."""
    agent.reset(acc="Mg-SESSION")
    before = probe.read_live()
    agent.reset(acc="Mg-SESSION", status="T")
    after = probe.read_live()
    assert re.fullmatch("[0-9a-f]{32}", before["probeSession"]) and before["probeSession"] == after["probeSession"]
    assert probe.skeleton(before, after)["statusAttr"] == "Reportstatus"
    restarted = {**after, "probeSession": "0" * 32}
    assert probe.skeleton(before, restarted)["statusAttr"] == ""


def test_same_accession_on_another_exam_day_is_another_case(agent):
    """N09: the number of an order covers patient, accession and exam day."""
    agent.reset(acc="Mg-DAY", exam="2026-12-19")
    first = probe.read_live()
    agent.reset(acc="Mg-DAY", exam="2026-12-20", status="T")
    other = probe.read_live()
    agent.reset(acc="Mg-DAY", exam="2026-12-19", status="T")
    again = probe.read_live()
    assert first["worklist"]["ordinalHasExamDate"] is True
    assert first["worklist"]["caseOrdinal"] == again["worklist"]["caseOrdinal"] != other["worklist"]["caseOrdinal"]
    assert "檢單：已換到另一張檢單（跳列）" in probe.diff(first, other)
    assert "檢單：仍為同一張" in probe.diff(first, again)
    assert probe.skeleton(first, other)["statusAttr"] == ""
    assert probe.skeleton(first, again)["statusAttr"] == "Reportstatus"


def test_order_name_from_the_row_itself(agent, profile):
    target = agent.reset(orders="", orderAttr=ORDER)
    row = pipeline.AgentPort().read_row()
    assert (row["orderName"], row["orderNameAttr"], row["orderNames"]) == (ORDER, "Ordername", [ORDER])
    assert stage(profile, target)["outcome"] == "staged"
    agent.reset(orders="乳房攝影|乳房攝影", orderAttr="乳房攝影")  # the same name again is still one
    assert pipeline.AgentPort().read_row()["orderNames"] == ["乳房攝影"]


def test_late_status_is_waited_for(agent, profile):
    assert stage(profile, agent.reset(onStage="async"))["outcome"] == "staged"


@pytest.mark.parametrize("options, reason", [
    ({"text": "existing"}, "EXISTING_TEXT"),
    ({"text": NO_PRIOR + "\n" + MARKERS}, "EXISTING_TEXT"),
    ({"text": TEMPLATE}, "EXISTING_TEXT"),
    ({"text": MARKERS}, "EXISTING_TEXT"),
    ({"text": DRAFT}, "EXISTING_TEXT"),
    ({"text": "\u3000"}, "EXISTING_TEXT"),
    ({"orders": ""}, "ORDER_NAME_MISMATCH"),
    ({"orders": "乳房攝影"}, "ORDER_NAME_MISMATCH"),
    ({"orders": ORDER + "|乳房超音波"}, "ORDER_NAME_MISMATCH"),
    ({"orderAttr": "乳房攝影"}, "ORDER_NAME_MISMATCH"),
    ({"status": "T"}, "STATUS_NOT_STAGEABLE"),
    ({"status": "F"}, "STATUS_NOT_STAGEABLE"),
    ({"status": ""}, "STATUS_NOT_STAGEABLE"),
    ({"stageEnabled": 0}, "BUTTON_DISABLED"),
    ({"stageButton": 0}, "BUTTON_NOT_FOUND"),
    ({"stageText": "暫存檔"}, "BUTTON_NOT_FOUND"),
    ({"stageCommand": "tempSaveSend"}, "BUTTON_NOT_FOUND"),
    ({"twin": 1}, "BUTTON_NOT_UNIQUE"),
    ({"twin": 1, "twinCommand": "other"}, "BUTTON_NOT_UNIQUE"),  # R11, M1: another button behind the same word
    ({"caption": "History"}, "EDITOR_MISMATCH"),
    ({"editable": 0}, "REPORT_EDITOR_NOT_EDITABLE"),
    ({"noRow": 1}, "ROW_NOT_FOUND"),
    ({"rowPid": "12345"}, "PATIENT_MISMATCH"),
    ({"raw": "Mg-other"}, "ACCESSION_MISMATCH"),
    ({"image": ""}, "ACCESSION_MISMATCH"),
])
def test_refused_before_anything_is_written(agent, profile, options, reason):
    target = agent.reset(**options)
    receipt = stage(profile, target)
    assert (receipt["outcome"], receipt["reason"]) == ("not_executed", reason)
    assert not receipt["written"] and not receipt["clicked"]
    assert untouched(agent.state(), options.get("text", ""))


@pytest.mark.parametrize("field, value, reason", [
    ("patientId", "12345", "PATIENT_MISMATCH"), ("patientId", "0012346", "PATIENT_MISMATCH"),
    ("accessionNo", "{lower}", "ACCESSION_MISMATCH"), ("rawAccessNo", "{lower}", "ACCESSION_MISMATCH"),
    ("rawAccessNo", "", "ACCESSION_MISMATCH"), ("imageAccessNo", "{acc}", "ACCESSION_MISMATCH"),
    ("examDate", "2026-12-18", "EXAM_DATE_MISMATCH"), ("examDate", "2026/12/19", "TARGET_INCOMPLETE"),
    ("patientId", "", "TARGET_INCOMPLETE"), ("accessionNo", "", "TARGET_INCOMPLETE"),
])
def test_identity_is_exact(agent, profile, field, value, reason):
    target = agent.reset()
    ids = {"patientId": target.pid, "accessionNo": target.acc, "rawAccessNo": target.acc,
           "imageAccessNo": target.acc + "001", "examDate": target.exam}
    ids[field] = value.format(lower=target.acc.lower(), acc=target.acc)
    receipt = stage(profile, target, target=ids)
    assert (receipt["outcome"], receipt["reason"]) == ("not_executed", reason)
    assert untouched(agent.state())


@pytest.mark.parametrize("change, reason", [
    ({"verified": False}, "PROFILE_NOT_VERIFIED"), ({"verified": "true"}, "PROFILE_NOT_VERIFIED"),
    ({"checks": ["probe", "step2"]}, "PROFILE_NOT_VERIFIED"), ({"schema": 1}, "PROFILE_INVALID"),
    ({"schema": 2}, "PROFILE_INVALID"), ({"editor": None}, "PROFILE_INVALID"), ({"editor": {}}, "PROFILE_INVALID"),
    ({"templateSha256": ["a" * 64]}, "PROFILE_INVALID"), ({"templateSha256": []}, "PROFILE_INVALID"),
    ({"statusAttr": ""}, "PROFILE_INVALID"), ({"statusAttr": "Nosuchattr"}, "STATUS_UNREADABLE"),
    ({"stagedStatuses": []}, "PROFILE_INVALID"), ({"stagedStatuses": ["N"]}, "PROFILE_INVALID"),
    ({"guardAttrs": {"Lockflag": ["1"]}}, "STATUS_NOT_STAGEABLE"), ({"button": {}}, "PROFILE_INVALID"),
])
def test_profile_is_checked_again_by_the_agent(agent, profile, change, reason):
    target = agent.reset()
    receipt = stage({**profile, **change}, target)
    assert (receipt["outcome"], receipt["reason"]) == ("not_executed", reason)
    assert untouched(agent.state())


@pytest.mark.parametrize("label", ["存檔(F2)", "存檔發送(F3)", "暫存發送", "取消暫存", "暫存(F2)", "暫存並簽核", "全部暫存"])
def test_formal_or_mixed_buttons_are_never_accepted(agent, profile, label):
    target = agent.reset(stageText=label)
    button = {**profile["button"], "text": label}
    receipt = stage({**profile, "button": button}, target)
    assert (receipt["outcome"], receipt["reason"]) == ("not_executed", "FORBIDDEN_BUTTON")
    assert untouched(agent.state())


@pytest.mark.parametrize("options", [
    {"stageTooltip": "合成測試病人甲 簽核"}, {"stageTooltip": "<html>暫存<br>發<b>送</b> 0012345</html>"},
    {"stageCommand": "合成醫師 送出"}, {"stageCommand": "合成測試病人甲 Final"}, {"stageName": "合成 完 成"},
    {"stageText": "暫存 合成醫師 存 檔"},
])
def test_forbidden_word_is_found_behind_the_redaction(agent, profile, options):
    """H5, R10: the probe shows only "<len:N>" there, but the agent judges the real label."""
    target = agent.reset(**options)
    shown = probe.read_live()
    assert probe.stage_buttons(shown) == [] and "合成測試病人甲" not in json.dumps(shown, ensure_ascii=False)
    # Even a profile made for this very button: redacted values are refused, and so is the button.
    seen = next(b for b in shown["buttons"] if b["path"] == profile["button"]["path"])
    made = {**profile, "button": {k: seen[k] for k in profile["button"]}}
    assert any(str(v).startswith("<len:") for v in made["button"].values())
    assert stage(made, target)["reason"] == "PROFILE_INVALID"
    receipt = stage(profile, target)
    assert (receipt["outcome"], receipt["reason"]) == ("not_executed", "BUTTON_NOT_FOUND")
    assert untouched(agent.state())


def test_only_the_verified_editor_is_written(agent, profile):
    """M2: today's selectors alone do not decide where the text goes."""
    assert profile["editor"]["caption"] == "Exam" and profile["editor"]["path"].endswith("PohaiUndoableTextArea[0]")
    target = agent.reset()
    for change in ({"path": profile["editor"]["path"].replace("TextArea[0]", "TextArea[1]")}, {"class": "ui.Other"},
                   {"caption": "Impression"}):
        receipt = stage({**profile, "editor": {**profile["editor"], **change}}, target)
        assert (receipt["outcome"], receipt["reason"]) == ("not_executed", "EDITOR_MISMATCH")
    assert stage({**profile, "editor": {**profile["editor"], "caption": "<len:9>"}}, target)["reason"] == "PROFILE_INVALID"
    assert untouched(agent.state())
    assert stage({**profile, "editor": {**profile["editor"], "caption": ""}}, target)["outcome"] == "staged"


def test_button_must_be_where_it_was_verified(agent, profile):
    target = agent.reset()
    moved = {**profile["button"], "path": profile["button"]["path"].replace("[0]", "[1]", 1)}
    assert stage({**profile, "button": moved}, target)["reason"] == "BUTTON_MOVED"
    other = {**profile["button"], "listeners": ["other.Listener"]}
    assert stage({**profile, "button": other}, target)["reason"] == "BUTTON_NOT_FOUND"
    assert untouched(agent.state())


@pytest.mark.parametrize("text", [
    "", "free text", NO_PRIOR, NO_PRIOR + "\n" + MARKERS, DRAFT + "\n", DRAFT + "\nextra", " " + DRAFT,
    DRAFT.replace("\n\n", "\n"), DRAFT.replace("Mammography of", "Mammogram of", 1),
    DRAFT.replace("Mammography of", "Diagnostic mammography of", 1),  # not that title's technique
    DRAFT.replace("bilateral breasts", "both breasts"), DRAFT.replace("bilateral breasts", "left breast"),
    DRAFT.replace("density: C", "density: B"), DRAFT.replace("(3D)", "(3D) note"),
    DRAFT.replace(MARKERS, "> S/p right mastectomy, which is not included in the current study.\n" + MARKERS),
    DRAFT.replace(NO_PRIOR + "\n", ""), DRAFT.replace(NO_PRIOR, NO_PRIOR + "\nOP site: Rt"),
    *(DRAFT.replace(NO_PRIOR, block) for block in (
        "> Comparison with previous study: Yes:",
        "> Comparison with previous study: Yes:\n>    1999/05/01 : BI-RADS category 2",
        "> Comparison with previous study: Yes:\n>    2024/05/01 : BI-RADS category 2 note",
        "> Comparison with previous study: No 無法獲知是否有舊片",
        "> Comparison with previous study: Yes:" + "\n>    2024/05/01" * 4)),
])
def test_only_the_agreed_text_may_be_written(agent, profile, text):
    assert text != DRAFT
    receipt = stage(profile, agent.reset(), text)
    assert (receipt["outcome"], receipt["reason"]) == ("not_executed", "BAD_REPORT")
    assert untouched(agent.state())


def test_text_has_to_belong_to_the_order_name(agent, profile):
    """R07: every other order's title and technique are refused, not only impossible ones."""
    orders = ("自費乳房攝影", "高風險族群篩檢(40-74歲)", "乳房攝影", "Mammography", "合成其他檢查")
    for name in orders:
        target = agent.reset(orders=name)
        for other in orders:
            reason = stage({}, target, staged_report(other, "B", NO_PRIOR), orderName=name)["reason"]
            assert reason == ("PROFILE_INVALID" if name == other else "BAD_REPORT"), (name, other)
    # The same order of the rules as exam_protocol, and the same white space around a name.
    for name in ("高風險自費", "自費 高風險 乳房攝影", "高風險乳房攝影", "\u3000MAMMOGRAPHY\u3000", "Mammography 3D"):
        for other in orders:
            same = exam_protocol(name) == exam_protocol(other)
            reason = stage({}, target, staged_report(other, "R", NO_PRIOR), orderName=name)["reason"]
            assert (reason == "PROFILE_INVALID") is same, (name, other)
    assert untouched(agent.state())


def test_order_name_is_required(agent, profile):
    for name in ("", "  ", None):
        assert stage(profile, agent.reset(), orderName=name)["reason"] == "ORDER_NAME_REQUIRED"
    assert untouched(agent.state())


@pytest.mark.parametrize("reaction, reason", [
    ("focus", "FOCUS_CHANGED"), ("disable", "BUTTON_DISABLED"), ("rebuild", "BUTTON_CHANGED"),
    ("twin", "BUTTON_NOT_UNIQUE"), ("caption", "EDITOR_MISMATCH"),
    ("order", "ORDER_NAME_MISMATCH")])
def test_change_after_the_write_stops_and_restores(agent, profile, reaction, reason):
    receipt = stage(profile, agent.reset(onEdit=reaction))
    assert (receipt["outcome"], receipt["reason"]) == ("not_executed", reason)
    assert receipt["written"] and receipt["rolledBack"] and not receipt["clicked"]
    state = agent.state()
    assert state["text"] == "" and state["stageClicks"] == state["formalClicks"] == "0"


@pytest.mark.parametrize("reaction, reason", [
    ("jump", "TARGET_CHANGED"), ("type", "TEXT_CHANGED"), ("status", "STATUS_CHANGED"), ("dialog", "DIALOG_OPEN")])
def test_other_target_after_the_write_is_left_alone_and_unclear(agent, profile, reaction, reason):
    receipt = stage(profile, agent.reset(onEdit=reaction))
    assert (receipt["outcome"], receipt["reason"]) == ("ambiguous", reason)
    assert not receipt["clicked"] and not receipt["rolledBack"]
    state = agent.state()
    assert state["stageClicks"] == state["formalClicks"] == "0"
    if reaction == "jump":
        assert state["pid"] == "0099999" and state["text"] == ""
    agent.reset()


@pytest.mark.parametrize("reaction, reason", [
    ("jump", "ROW_MOVED"), ("none", "NO_RECEIPT"), ("odd", "STATUS_UNEXPECTED"), ("clear", "TEXT_CHANGED"),
    ("throw", "INTERNAL_ERROR"), ("dialog", "DIALOG_OPEN"), ("block", "EDT_OUTCOME_UNKNOWN")])
def test_unclear_after_the_click(agent, profile, reaction, reason):
    target = agent.reset(onStage=reaction)
    receipt = stage(profile, target)
    assert (receipt["outcome"], receipt["reason"], receipt["clicked"]) == ("ambiguous", reason, True)
    assert "合成" not in json.dumps(receipt, ensure_ascii=False)
    state = agent.state()
    assert state["stageClicks"] == "1" and state["formalClicks"] == "0"
    # The same order is never pressed again in this RIS session, whatever is asked.
    agent.reset(acc=target.acc)
    again = stage(profile, target, draftVersion=2)
    assert (again["outcome"], again["reason"]) == ("ambiguous", "ALREADY_ATTEMPTED")
    assert untouched(agent.state())


def test_operation_id_works_once(agent, profile):
    target, op = agent.reset(status="F"), store.new_op()
    assert stage(profile, target, opId=op)["reason"] == "STATUS_NOT_STAGEABLE"
    agent.reset(acc=target.acc)
    assert stage(profile, target, opId=op)["reason"] == "DUPLICATE_OP"
    assert stage(profile, target, opId="short")["reason"] == "BAD_REQUEST"
    assert stage(profile, target, draftVersion=0)["reason"] == "BAD_REQUEST"
    assert untouched(agent.state())
    # Known not executed, so a new operation after a re-check may go ahead.
    assert stage(profile, target)["outcome"] == "staged"


# ------------------------------------------------------------------ the whole way


def test_from_published_draft_to_receipt_through_the_production_port(agent, profile, tmp_path):
    port = staging.StagingPort(staging.parse_profile(profile))

    def publish(target):
        prepared = pipeline.prepare(target, sync.Result("first"), store.Reference(op_site="Rt UOQ", note="only_screen"))
        return pipeline.publish(tmp_path, prepared, prior_base=sync.Snapshot(target.case), draft_base=0,
                                assistant=sync.ASSISTANTS[0])

    def verify_and_stage(pub, target, **kw):
        return pipeline.verify_and_stage(tmp_path, pub, target, port, auto=True, imaged="B", **kw)

    target = agent.reset()
    pub = publish(target)
    assert verify_and_stage(pub, target).state == "saved"
    state = agent.state()
    assert state["text"] == DRAFT and "only_screen" not in state["text"] and "Rt UOQ" not in state["text"]
    assert verify_and_stage(pub, target, retry=True).state == "refused"
    assert agent.state()["stageClicks"] == "1"

    target = agent.reset(onStage="jump")
    pub = publish(target)
    assert verify_and_stage(pub, target).state == "unknown"
    assert store.receipts(tmp_path, pub.case)[-1].reason == "ROW_MOVED"

    for text in ("existing", TEMPLATE):
        target = agent.reset(text=text)
        pub = publish(target)
        out = verify_and_stage(pub, target)
        assert out.state == "failed" and "不是空白" in out.message and untouched(agent.state(), text)

    # No order name, or several: nothing is recorded or sent, the case stays manual.
    for orders in ("", "自費乳房攝影|乳房超音波"):
        target = agent.reset(orders=orders)
        pub = publish(target)
        out = verify_and_stage(pub, target)
        assert out.state == "manual" and "醫囑名稱" in out.message
        assert untouched(agent.state()) and store.receipts(tmp_path, pub.case) == []

    # RIS moved to another order before the write: nothing is sent at all.
    target = agent.reset()
    pub = publish(target)
    agent.reset()
    assert verify_and_stage(pub, target).state == "refused"
    assert untouched(agent.state()) and store.receipts(tmp_path, pub.case) == []
