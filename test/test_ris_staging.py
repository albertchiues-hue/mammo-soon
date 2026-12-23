"""RIS 暫存的安全條件、版本化回執與助理畫面。全部使用虛構資料，不連線 RIS。"""
from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from app import config as rp_config
from app.report_generator import (
    DENSITIES_2025, density_line, exam_protocol, generate_birads_report, replace_comparison_in_report, report_header,
    screening_report, staged_report)
from app.ui_assistant_handoff import AssistantHandoffWindow
from bridge import (
    assistant_session as session_mod,
    handoff_pipeline as pipeline,
    handoff_role,
    handoff_status as status,
    handoff_store as store,
    mammo_ris_inject as ris,
    prior_comparison as prior,
    prior_sync as sync,
    ris_follow,
    ris_staging as staging,
)

TARGET = ris_follow.Target("0012345", "Mg-0001", "2026-12-19")
WHO = sync.ASSISTANTS[0]
FOUND = sync.Result("found", (sync.Prior("2024-05-01", "internal", "reported", "2"),
                              sync.Prior("2023-02-15", "external", "image_only")))
ORDER = "乳房攝影"
MARKERS = ("> No evident mass lesion, suspicious calcification, architectural distortion are identified.\n"
           "> Small lymph nodes in the bilateral axilla, benign finding is considered.")


def profile_doc(**changes) -> dict:
    doc = {
        "schema": 2, "verified": True, "checks": ["probe", "step2", "step3"],
        "button": {"class": "ui.PohaiButton", "path": "F0/JPanel[0]/PohaiButton[0]", "text": "暫存", "tooltip": "",
                   "actionCommand": "暫存", "name": "", "listeners": ["ui.Panel$1"]},
        "statusAttr": "Reportstatus", "stageableStatuses": ["", "N"], "stagedStatuses": ["T"],
        "guardAttrs": {"Lockflag": ["0"]},
    }
    doc.update(changes)
    return doc


def row(target=TARGET, **extra) -> dict:
    return {"ok": True, "panelFound": True, "rowFound": True, "rowMatchesVisible": True,
            "visiblePatientId": target.pid, "visibleAccessionNo": target.acc, "patientId": target.pid,
            "accessionNo": target.acc + "001", "rawAccessNo": target.acc, "imageAccessNo": target.acc + "001",
            "examDate": target.exam,
            "orderName": ORDER, "orderNameAttr": "table:醫令清單", "orderNames": [ORDER], **extra}


class Port:
    """A port that counts what reached the RIS."""
    can_stage = True

    def __init__(self, answer=("staged", ""), reply=None, before=None):
        self.answer, self.reply, self.before = answer, reply or row(), before
        self.orders: list[pipeline.StageOrder] = []

    def read_row(self):
        if self.before:
            self.before()
        return self.reply

    def stage_once(self, order):
        self.orders.append(order)
        if isinstance(self.answer, Exception):
            raise self.answer
        return pipeline.StageAnswer(*self.answer)


@pytest.fixture
def env(tmp_path, monkeypatch):
    shared = tmp_path / "shared"
    shared.mkdir()
    monkeypatch.setattr(sync, "settings_path", lambda: tmp_path / "settings" / "prior-folder.json")
    monkeypatch.setattr(sync, "configured_folder", lambda: shared)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    handoff_role.set_role("assistant")
    return shared


def publish(folder, result=None, previous=None, target=TARGET, **reference):
    prepared = pipeline.prepare(target, result or sync.Result("first"), store.Reference(**reference))
    return pipeline.publish(folder, prepared, assistant=WHO,
                            prior_base=previous.prior if previous else sync.Snapshot(target.case),
                            draft_base=previous.draft.revision if previous else 0)


def run(folder, pub, port, **kw):
    return pipeline.verify_and_stage(folder, pub, TARGET, port, **{"auto": True, **kw})


# ------------------------------------------------------------------ gates


def test_config_and_profile_gates_are_closed_by_default(tmp_path):
    assert rp_config.DEFAULT_CONFIG["ris_auto_stage"] is False
    assert rp_config.load_config(tmp_path / "none.json")["ris_auto_stage"] is False
    path = tmp_path / "profile.json"
    path.write_text(json.dumps(profile_doc()), encoding="utf-8")
    assert staging.local_gate({"ris_auto_stage": True}, path)[0] is not None
    # Only a real JSON true counts, whatever the file next to it says.
    for value in (False, None, 1, "true", "1", []):
        assert staging.local_gate({"ris_auto_stage": value}, path)[0] is None
    assert staging.local_gate({}, path)[0] is None
    profile, why = staging.local_gate({"ris_auto_stage": True}, tmp_path / "missing.json")
    assert profile is None and "暫存設定檔" in why


def test_profile_path_is_next_to_the_app_config(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert staging.profile_path() == tmp_path / "MammoSoon" / "ris_staging_profile.json"
    assert staging.profile_path().parent == rp_config.data_dir()


@pytest.mark.parametrize("change", [
    {"verified": False}, {"verified": "true"}, {"verified": 1}, {"schema": 1}, {"schema": 3}, {"schema": True}, {"checks": []},
    {"checks": ["probe", "step2"]}, {"checks": ["probe", "step3"]}, {"checks": ["step2", "step3"]},
    {"checks": "probe step2 step3"}, {"button": None}, {"statusAttr": ""}, {"stageableStatuses": []},
    {"stagedStatuses": []}, {"stagedStatuses": [""]}, {"stagedStatuses": ["N"]}, {"stagedStatuses": ["<len:3>"]},
    {"stageableStatuses": ["<excluded>"]}, {"templateSha256": ["a" * 64]}, {"templateSha256": []},
    {"guardAttrs": None}, {"guardAttrs": {"Lockflag": []}},
    {"button": {**profile_doc()["button"], "listeners": []}}, {"button": {**profile_doc()["button"], "path": ""}},
    {"button": {**profile_doc()["button"], "text": "存檔"}}, {"button": {"text": "暫存"}},
])
def test_unverified_or_incomplete_profile_is_refused(change):
    with pytest.raises(ValueError):
        staging.parse_profile(profile_doc(**change))


def test_damaged_profile_files_are_refused(tmp_path):
    path = tmp_path / "p.json"
    for data in (b"", b"[]", b"{", b"\xff\xfe", b" " * (staging.PROFILE_LIMIT + 1)):
        path.write_bytes(data)
        with pytest.raises(ValueError):
            staging.load_profile(path)


@pytest.mark.parametrize("ping, ready", [
    ({"ok": True, "agentVersion": 14, "capabilities": ["raw_accession", "probe_staging", "stage_full_draft"]}, True),
    # Agent 13 could only write the comparison.
    ({"ok": True, "agentVersion": 13, "capabilities": ["raw_accession", "probe_staging", "stage_draft"]}, False),
    # A high version number means nothing: Rad-Soon numbers its own builds.
    ({"ok": True, "agentVersion": 99}, False),
    ({"ok": True, "agentVersion": 14, "capabilities": ["raw_accession", "probe_staging"]}, False),
    ({"ok": True, "capabilities": "stage_full_draft raw_accession"}, False),
    ({"ok": False, "capabilities": ["raw_accession", "stage_full_draft"]}, False),
    (OSError(), False),
])
def test_agent_support_comes_from_ping_capabilities(monkeypatch, ping, ready):
    def request(cmd, **_kw):
        assert cmd == "ping"
        if isinstance(ping, Exception):
            raise ping
        return ping
    monkeypatch.setattr(ris, "_request", request)
    assert staging.StagingPort(staging.parse_profile(profile_doc())).can_stage is ready


def test_each_closed_gate_leaves_the_case_manual_and_writes_nothing(env):
    pub = publish(env)
    port = Port()
    port.can_stage = False
    assert run(env, pub, port).state == "manual"
    assert run(env, pub, None).state == "manual"
    assert run(env, pub, Port(), auto=False).state == "manual"
    assert run(env, pub, Port(), auto="yes").state == "manual"
    assert run(env, pub, pipeline.AgentPort()).state == "manual"
    assert store.receipts(env, pub.case) == [] and port.orders == []
    assert status.case_state(env, pub.case).state == status.READY_MANUAL


# ------------------------------------------------------------------ one write


def test_staged_once_with_the_whole_text_and_no_reference_fields(env):
    pub = publish(env, FOUND, op_site="Rt UOQ", surgery="excision", mass="Rt 2cm", note="screen_only")
    port = Port()
    out = run(env, pub, port)
    assert out.state == "saved" and len(port.orders) == 1
    order = port.orders[0]
    assert order.target == TARGET and order.draft_revision == 1
    assert (order.raw_access, order.image_access) == ("Mg-0001", "Mg-0001001")
    assert order.order_name == ORDER
    assert order.report == staged_report(ORDER, "B", prior.comparison_block(FOUND))
    assert not any(word in order.report for word in ("Rt", "excision", "screen_only"))
    receipts = store.receipts(env, pub.case)
    assert [(r.state, r.op, r.reason) for r in receipts] == [("staging", order.op, ""), ("saved", order.op, "")]
    # Same version again, with or without retry: refused, nothing reaches the RIS.
    for retry in (False, True):
        assert run(env, pub, port, retry=retry).state == "refused"
    assert len(port.orders) == 1


def test_newer_draft_after_staging_only_flags_the_difference(env):
    v1 = publish(env)
    port = Port()
    run(env, v1, port)
    v2 = publish(env, FOUND, previous=v1)
    out = run(env, v2, port)
    assert out.state == "refused" and "人工處理" in out.message
    assert run(env, v2, port, retry=True).state == "refused" and len(port.orders) == 1
    state = status.case_state(env, v2.case)
    assert state.state == status.SAVED and "第 1 版" in state.note and "人工處理" in state.note
    # The person who updated RIS by hand can record it.
    assert pipeline.mark_manual_saved(env, v2).state == "saved"
    assert status.case_state(env, v2.case).note == ""


def test_known_failure_needs_a_confirmed_retry(env):
    pub = publish(env)
    bad = Port(("not_executed", "FOCUS_CHANGED"))
    out = run(env, pub, bad)
    assert out.state == "failed" and "焦點" in out.message
    assert status.case_state(env, pub.case).state == status.FAILED
    good = Port()
    assert run(env, pub, good).state == "refused" and good.orders == []
    assert run(env, pub, good, retry=True).state == "saved" and len(good.orders) == 1
    assert good.orders[0].op != bad.orders[0].op
    assert run(env, pub, good, retry=True).state == "refused"


def test_failure_of_an_older_version_still_needs_the_re_check(env):
    v1 = publish(env)
    run(env, v1, Port(("not_executed", "EXISTING_TEXT")))
    v2 = publish(env, FOUND, previous=v1)
    port = Port()
    assert run(env, v2, port).state == "refused" and port.orders == []
    assert "第 1 版" in status.case_state(env, v2.case).note
    assert run(env, v2, port, retry=True).state == "saved"


@pytest.mark.parametrize("answer", [
    ("ambiguous", "ROW_MOVED"), ("ambiguous", "NO_RECEIPT"), ("ambiguous", ""), ("anything", "X"),
    TimeoutError(), OSError(), KeyError("x"),
])
def test_unclear_result_is_never_retried(env, answer):
    v1 = publish(env)
    port = Port(answer)
    assert run(env, v1, port).state == "unknown"
    assert status.case_state(env, v1.case).state == status.UNKNOWN
    good = Port()
    for retry in (False, True):
        assert run(env, v1, good, retry=retry).state == "refused"
    # A newer draft does not hide it and does not open the way either.
    v2 = publish(env, FOUND, previous=v1)
    state = status.case_state(env, v2.case)
    assert state.state == status.UNKNOWN and "第 1 版" in state.note
    for retry in (False, True):
        assert run(env, v2, good, retry=retry).state == "refused"
    assert good.orders == []
    # Only a person who checked the original order settles it.
    assert pipeline.mark_manual_saved(env, v2).state == "saved"
    assert status.case_state(env, v2.case).state == status.SAVED
    assert run(env, v2, good, retry=True).state == "refused" and good.orders == []


def test_crash_after_the_intent_reads_as_unclear(env):
    pub = publish(env)

    class Killed(BaseException):
        pass

    with pytest.raises(Killed):
        port = Port()
        port.stage_once = lambda _order: (_ for _ in ()).throw(Killed())
        run(env, pub, port)
    assert [r.state for r in store.receipts(env, pub.case)] == ["staging"]
    assert status.case_state(env, pub.case).state == status.UNKNOWN
    assert run(env, pub, Port(), retry=True).state == "refused"


def test_physician_or_new_draft_freezes_the_write(env):
    pub = publish(env)
    store.add_progress(env, pub.case, 1, "reading", base=0)
    port = Port()
    out = run(env, pub, port)
    assert out.state == "refused" and "醫師" in out.message and port.orders == []
    assert pipeline.mark_manual_saved(env, pub).state == "refused"


def test_physician_starting_during_the_check_stops_the_write(env):
    """The last look happens after the intent is stored and right before the agent is called."""
    pub = publish(env)
    port = Port(before=lambda: store.add_progress(env, pub.case, 1, "reading", base=0))
    out = run(env, pub, port)
    assert out.state == "failed" and "醫師" in out.message and port.orders == []
    assert [r.reason for r in store.receipts(env, pub.case)] == ["", "STOPPED_BEFORE_WRITE"]


def test_draft_changing_during_the_check_stops_the_write(env):
    v1 = publish(env)
    port = Port(before=lambda: publish(env, FOUND, previous=v1))
    assert run(env, v1, port).state == "failed" and port.orders == []


def test_two_computers_cannot_both_write(env):
    pub = publish(env)
    other = Port()
    port = Port(before=lambda: run(env, pub, other))
    assert run(env, pub, port).state == "refused"
    assert len(other.orders) == 1 and port.orders == []


@pytest.mark.parametrize("reply", [
    row(visiblePatientId="12345", patientId="12345"), row(patientId="12345"), row(rawAccessNo="mg-0001"),
    row(imageAccessNo="Mg-0002001"), row(rowAccessNo="Mg-0002"), row(examDate="2026-12-18"),
    row(visibleAccessionNo="Mg-0002", accessionNo="Mg-0002", rawAccessNo="Mg-0002", imageAccessNo=""),
    row(rawAccessNo="", imageAccessNo=""), {"ok": False, "error": "EDT_TIMEOUT"}, None,
])
def test_other_or_unclear_row_is_never_written(env, reply):
    pub = publish(env)
    port = Port(reply=reply)
    port.reply = reply
    assert run(env, pub, port).state == "refused"
    assert port.orders == [] and store.receipts(env, pub.case) == []


def test_unreachable_shared_folder_never_touches_ris(env, monkeypatch):
    pub = publish(env)
    port = Port()
    assert pipeline.verify_and_stage(env / "gone", pub, TARGET, port, auto=True).state == "refused"
    monkeypatch.setattr(store, "add_receipt", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    assert run(env, pub, port).state == "refused" and port.orders == []


def test_old_prior_dates_stay_manual(env):
    pub = publish(env, sync.Result("found", (sync.Prior("1999-05-01", "internal", "reported", "2"),)))
    port = Port()
    out = run(env, pub, port)
    assert out.state == "manual" and "2000" in out.message and port.orders == []
    with pytest.raises(ValueError):
        pipeline.stage_comparison(sync.Result("failed"))


# ------------------------------------------------------------------ the staged text


DENSITY_C = "> Breast density: C - The breasts are heterogeneously dense, which may obscure small masses."
FFDM = "> technique: Full-Field Digital Mammography"


@pytest.mark.parametrize("order, title, technique", [
    ("自費乳房攝影", "Mammography", FFDM + " + digital breast tomosynthesis (3D)"),
    ("高風險族群篩檢(40-74歲)", "Screening mammography",
     "> technique: conventional 2D + digital breast tomosynthesis (3D) + synthesized 2D (s2D)"),
    ("乳房攝影", "Screening mammography", FFDM), ("巡迴車", "Screening mammography", FFDM),
    ("乳篩", "Screening mammography", FFDM), ("乳癌篩檢", "Screening mammography", FFDM),
    ("Mammography", "Diagnostic mammography", ""), (" MAMMOGRAPHY ", "Diagnostic mammography", ""),
    ("合成其他檢查", "Mammography", ""),
])
def test_staged_text_for_each_order_name(env, order, title, technique):
    pub = publish(env)
    port = Port(reply=row(orderName=order, orderNames=[order]))
    assert run(env, pub, port).state == "saved"
    assert port.orders[0].order_name == order
    assert port.orders[0].report.split("\n") == [
        f"{title} of bilateral breasts on both craniocaudal and mediolateral oblique views was performed "
        "smoothly. It reveals:", "", *([technique] if technique else []),
        "> Comparison with previous study: No 第一次篩檢", DENSITY_C, *MARKERS.split("\n")]


@pytest.mark.parametrize("result, lines", [
    (FOUND, ["Yes:", ">    2024/05/01 : BI-RADS category 2", ">    2023/02/15 : 外院片"]),
    (sync.Result("found", tuple(sync.Prior(f"20{y}-01-02", "internal", "unknown") for y in (18, 24, 20, 22))),
     ["Yes:", ">    2024/01/02", ">    2022/01/02", ">    2020/01/02"]),
    (sync.Result("first"), ["No 第一次篩檢"]), (sync.Result("none"), ["No 無法取得舊片"]),
])
def test_staged_comparison_variants(env, result, lines):
    port = Port()
    assert run(env, publish(env, result), port).state == "saved"
    block = "> Comparison with previous study: " + "\n".join(lines)
    assert f"{FFDM}\n{block}\n{DENSITY_C}\n" in port.orders[0].report


def test_failed_lookup_is_not_staged(env):
    # publish() refuses a failed lookup; a draft that says so anyway stays manual.
    pub = publish(env)
    failed = dataclasses.replace(pub, prior=dataclasses.replace(pub.prior, result=sync.Result("failed")))
    port = Port()
    assert run(env, failed, port).state == "manual" and port.orders == []


@pytest.mark.parametrize("removed, breast", [("R", "left breast"), ("L", "right breast")])
def test_one_breast_is_singular_and_leaves_the_mastectomy_to_the_formal_report(env, removed, breast):
    port = Port()
    assert run(env, publish(env, sync.Result("first", mastectomy=(removed,))), port).state == "saved"
    text = port.orders[0].report
    assert f"mammography of {breast} on both" in text and "mastectomy" not in text
    assert "> Breast density: C - The breast is heterogeneously dense, which may obscure small masses.\n" in text


def test_unknown_side_stays_manual(env):
    port = Port()
    out = run(env, publish(env, sync.Result("first", mastectomy=("L", "R"))), port)
    assert out.state == "manual" and "側別" in out.message and port.orders == []
    assert store.receipts(env, TARGET.case) == []


@pytest.mark.parametrize("extra", [
    {"orderNames": []}, {"orderNames": None}, {"orderName": "", "orderNames": [""]}, {"orderNames": [None]},
    {"orderName": "\u3000", "orderNames": ["\u3000"]}, {"orderName": "-", "orderNames": ["-"]},
    {"orderName": "乳房攝影、乳房超音波", "orderNames": ["乳房攝影", "乳房超音波"]},
    {"orderName": "自費乳房攝影"}, {"orderName": ""}, {"orderNames": ORDER},
])
def test_missing_or_unclear_order_name_stays_manual(env, extra):
    port = Port(reply=row(**extra))
    out = run(env, publish(env), port)
    assert out.state == "manual" and "醫囑名稱" in out.message and port.orders == []
    assert store.receipts(env, TARGET.case) == []
    assert status.case_state(env, TARGET.case).state == status.READY_MANUAL


def test_order_name_of_an_agent_without_order_names_is_not_trusted(env):
    reply = row()
    del reply["orderNames"]
    assert run(env, publish(env), Port(reply=reply)).state == "manual"


def test_staged_report_needs_every_part():
    good = (ORDER, "B", "> Comparison with previous study: No 第一次篩檢")
    assert staged_report(*good)
    for i, bad in ((0, ""), (0, " "), (0, None), (1, ""), (1, "X"), (2, " ")):
        with pytest.raises(ValueError):
            staged_report(*(bad if n == i else value for n, value in enumerate(good)))


def test_staged_text_shares_the_formal_header():
    """Same title, technique, comparison and default density line as the formal report."""
    block = prior.comparison_block(FOUND)
    for order in ("自費", "高風險", ORDER, "Mammography", "other"):
        for side in "BRL":
            formal = report_header(order, side, block, "c").split("\n")
            assert staged_report(order, side, block).split("\n")[:-2] == formal
            assert formal[0].startswith(exam_protocol(order)[0] + " of ")


# ------------------------------------------------------------------ receipts


def _order(op="1" * 32):
    return pipeline.StageOrder(
        TARGET, TARGET.acc, "", ORDER, staged_report(ORDER, "B", "> Comparison with previous study: No 第一次篩檢"), 3, op)


def _reply(**changes):
    return {"ok": True, "receipt": True, "outcome": "staged", "reason": "", "opId": "1" * 32, "draftVersion": 3,
            "caseKey": TARGET.case.key, "written": True, "clicked": True, "rolledBack": False, **changes}


@pytest.mark.parametrize("resp, outcome, reason", [
    (_reply(), "staged", ""),
    (_reply(ok=False, outcome="not_executed", reason="EXISTING_TEXT", written=False, clicked=False),
     "not_executed", "EXISTING_TEXT"),
    (_reply(ok=False, outcome="not_executed", reason="FOCUS_CHANGED", clicked=False, rolledBack=True),
     "not_executed", "FOCUS_CHANGED"),
    (_reply(ok=False, outcome="ambiguous", reason="ROW_MOVED"), "ambiguous", "ROW_MOVED"),
    (_reply(opId="2" * 32), "ambiguous", "RECEIPT_MISMATCH"),
    (_reply(draftVersion=2), "ambiguous", "RECEIPT_MISMATCH"),
    (_reply(draftVersion="3"), "ambiguous", "RECEIPT_MISMATCH"),
    (_reply(caseKey="0" * 64), "ambiguous", "RECEIPT_MISMATCH"),
    (_reply(clicked=False), "ambiguous", "RECEIPT_INCONSISTENT"),
    (_reply(outcome="not_executed", ok=False), "ambiguous", "RECEIPT_INCONSISTENT"),
    (_reply(outcome="not_executed", ok=False, clicked=False), "ambiguous", "RECEIPT_INCONSISTENT"),
    (_reply(outcome="done"), "ambiguous", "RECEIPT_INCONSISTENT"),
    ({"ok": False, "error": "EDT_OUTCOME_UNKNOWN"}, "ambiguous", "NO_RECEIPT"),
    ({"ok": True}, "ambiguous", "NO_RECEIPT"), (None, "ambiguous", "NO_RECEIPT"),
])
def test_only_a_complete_matching_receipt_counts(resp, outcome, reason):
    assert staging.read_answer(resp, _order()) == pipeline.StageAnswer(outcome, reason)


@pytest.mark.parametrize("error, outcome", [
    (FileNotFoundError(), "not_executed"), (ConnectionRefusedError(), "not_executed"),
    (TimeoutError(), "ambiguous"), (ConnectionResetError(), "ambiguous"), (ValueError(), "ambiguous"),
])
def test_port_errors(monkeypatch, error, outcome):
    monkeypatch.setattr(ris, "_request", lambda *a, **k: (_ for _ in ()).throw(error))
    assert staging.StagingPort(staging.parse_profile(profile_doc())).stage_once(_order()).outcome == outcome


def test_port_sends_exact_identity_and_respects_the_process_guard(monkeypatch):
    calls = []
    monkeypatch.setattr(ris, "_request", lambda cmd, **kw: calls.append((cmd, kw)) or _reply())
    port = staging.StagingPort(staging.parse_profile(profile_doc()))
    assert port.stage_once(_order()).outcome == "staged"
    cmd, sent = calls.pop()
    assert cmd == "stage_draft" and sent["target"]["patientId"] == "0012345" and sent["target"]["accessionNo"] == "Mg-0001"
    assert sent["opId"] == "1" * 32 and sent["draftVersion"] == 3 and sent["timeout"] > 30
    assert sent["orderName"] == ORDER and sent["report"] == _order().report and "comparison" not in sent
    assert "templateSha256" not in sent["profile"] and sent["profile"]["verified"] is True and sent["patientPath"] and sent["reportPath"]
    monkeypatch.setattr(ris, "STATE_FILE", "no-such-file")
    monkeypatch.setattr(ris, "AGENT_PROCESS_GUARD", lambda _port: "other RIS")
    assert port.stage_once(_order()) == pipeline.StageAnswer("not_executed", "RIS_PROCESS_UNCERTAIN")
    assert calls == []


def test_older_receipts_keep_their_exact_bytes(env):
    """A receipt written before reasons existed is still schema 1, byte for byte."""
    pub = publish(env)
    key, op = pub.case.key, "ab" * 16
    old = (f'{{"at":"2026-12-18T09:00:00","case":{{"exam":"2026-12-19","key":"{key}"}},"draft":1,"kind":"ris",'
           f'"op":"{op}","revision":1,"schema":1,"source":"agent","state":"failed"}}').encode()
    path = env / f"ms-ris-{key}-00000001.json"
    path.write_bytes(old)
    assert store.receipts(env, pub.case)[0].reason == ""
    before = {p.name: p.read_bytes() for p in env.iterdir()}
    assert run(env, pub, Port(("not_executed", "DIALOG_OPEN")), retry=True).state == "failed"
    after = {p.name: p.read_bytes() for p in env.iterdir()}
    assert {k: after[k] for k in before} == before
    assert sorted(after.keys() - before.keys()) == [f"ms-ris-{key}-00000002.json", f"ms-ris-{key}-00000003.json"]
    newest = json.loads(after[f"ms-ris-{key}-00000003.json"])
    assert newest["schema"] == 2 and newest["reason"] == "DIALOG_OPEN"
    assert json.loads(after[f"ms-ris-{key}-00000002.json"])["schema"] == 1
    with pytest.raises(sync.Conflict):
        store.add_receipt(env, pub.case, 1, "saved", op, base=0)
    assert path.read_bytes() == old
    for name, data in after.items():
        assert b"0012345" not in data and b"Mg-0001" not in data and "0012345" not in name


@pytest.mark.parametrize("state, reason", [
    ("failed", "free text"), ("failed", "病人"), ("saved", "NO_RECEIPT"), ("staging", "X"), ("unknown", "A" * 41)])
def test_receipt_reason_is_only_a_code(state, reason):
    with pytest.raises(ValueError):
        store.Receipt(TARGET.case, 1, 1, state, "a" * 32, "2026-12-19T09:00:00", "agent", reason)


def test_schema_and_reason_must_agree(env):
    record = store.Receipt(TARGET.case, 1, 1, "failed", "a" * 32, "2026-12-19T09:00:00", "agent", "X1")
    good = store._encode(record)
    assert store._decode("ris", good, TARGET.case.key, 1, TARGET.case) == record
    for bad in (good.replace(b'"schema":2', b'"schema":1'), good.replace(b'"reason":"X1"', b'"reason":""')):
        with pytest.raises(ValueError):
            store._decode("ris", bad, TARGET.case.key, 1, TARGET.case)


# ------------------------------------------------------------------ RIS field names and final report


def test_follow_accepts_raw_access_no_and_its_alias():
    for name in ("rawAccessNo", "rowAccessNo"):
        reply = row()
        del reply["rawAccessNo"]
        assert ris_follow.verify({**reply, name: "Mg-0001"}).target == TARGET
        assert ris_follow.verify({**reply, name: "mg-0001"}).error == "ACC_MISMATCH"
        assert ris_follow.verify({**reply, name: "Mg-0001002"}).error == "ACC_MISMATCH"
    assert ris_follow.verify(row(rawAccessNo="Mg-0001", rowAccessNo="Mg-0002")).error == "ACC_MISMATCH"


FORMAL_COMPARISON = "> Comparison with previous study: Yes:\n>    2025/01/02 : BI-RADS category 1"


@pytest.mark.parametrize("result", [FOUND, sync.Result("first"), sync.Result("none")])
@pytest.mark.parametrize("order", ["自費", "高風險", "乳房攝影", "Mammography", "other"])
@pytest.mark.parametrize("side, removed", [("B", ()), ("L", ("R",)), ("R", ("L",))])
def test_formal_report_replaces_the_staged_draft_completely(result, order, side, removed):
    staged = staged_report(order, side, pipeline.stage_comparison(result))
    for formal_side in ("B", side):  # the physician may correct the side
        formal = screening_report(formal_side, "", FORMAL_COMPARISON, order_name="Mammography", density="b",
                                  mastectomy=removed)
        merged, action, _idx, _line1 = ris.replace_mammo_boilerplate(staged, formal)
        assert action == "replaced_boilerplate" and merged == formal
        assert ris.replace_from_line1(staged, formal) == formal


@pytest.mark.parametrize("density", list(DENSITIES_2025))
def test_every_v2025_density_line_is_replaced(density):
    formal = screening_report("B", "", FORMAL_COMPARISON, order_name=ORDER)
    for side in "BRL":
        staged = f"{density_line(side, density)}\n{MARKERS}"
        assert ris.replace_mammo_boilerplate(staged, formal)[0] == formal
    # Words a person added are never dropped, but two density lines are never written silently either.
    note = density_line("B", density)[:-1] + "; implant."
    assert ris.replace_mammo_boilerplate(f"{note}\n{MARKERS}", formal)[:2] == (None, "STAGED_TEXT_EDITED")
    assert ris.replace_from_line1(f"{note}\n{MARKERS}", formal) == f"{note}\n{formal}"


def _staged(comparison="> Comparison with previous study: No 第一次篩檢", order=ORDER, side="B"):
    return staged_report(order, side, comparison)


@pytest.mark.parametrize("formal", [
    report_header(ORDER, "", FORMAL_COMPARISON, "b") + "\n> Left breast: synthetic finding.",
    report_header(ORDER, "", "", "d") + "\n> Left breast: synthetic finding.",
    report_header(ORDER, "B", "", "d") + "\n> Left breast: synthetic finding.",
    report_header(ORDER, "B", "> Comparison: 首篩", "a") + "\n> Left breast: synthetic finding.",
    "> note",
])
@pytest.mark.parametrize("staged", [
    _staged(), _staged("> Comparison with previous study: No 無法取得舊片"), _staged(order="自費"), _staged(order="Mammography"),
    _staged(pipeline.stage_comparison(FOUND), side="L"),
    _staged("> Comparison with previous study: Yes:\n>    2023/03/01 : 外院片\n>    2021/02/03", side="R"),
    _staged().replace(density_line("B"), density_line("B", "d")),
    _staged().replace("\n", "  \r\n"),
])
def test_untouched_staged_draft_is_replaced_completely(staged, formal):
    """R02, R03, H8: no staged opening, density or comparison outlives the formal report."""
    assert ris.replace_mammo_boilerplate(staged, formal)[0] == formal
    assert ris.replace_from_line1(staged, formal) == formal


def test_text_typed_into_a_staged_draft_is_kept_without_the_generated_lines():
    formal = report_header(ORDER, "", FORMAL_COMPARISON, "b") + "\n> Left breast: synthetic finding."
    staged = _staged(pipeline.stage_comparison(FOUND))
    for edited in ("Clinical history: synthetic\n" + staged,
                   staged.replace(density_line("B"), "Clinical history: synthetic\n" + density_line("B")),
                   staged.replace("\n\n", "\n\nClinical history: synthetic\n")):
        merged, status, _idx, _line1 = ris.replace_mammo_boilerplate(edited, formal)
        assert (merged, status) == ("Clinical history: synthetic\n" + formal, "replaced_boilerplate")


@pytest.mark.parametrize("old, new, formal_comparison", [
    # The physician's report has no comparison, but somebody worked on the staged one.
    ("Clinical", "Clinical", ""),
    (density_line("B"), "> Breast density: B - scattered, synthetic wording.", FORMAL_COMPARISON),
    ("BI-RADS category 2", "BI-RADS category 2, synthetic remark", FORMAL_COMPARISON),
    ("performed smoothly", "performed with difficulty", FORMAL_COMPARISON),
])
def test_edited_report_parts_in_a_staged_draft_ask_the_physician(old, new, formal_comparison):
    staged = "Clinical history: synthetic\n" + _staged(pipeline.stage_comparison(FOUND))
    assert old in staged
    edited = staged.replace(old, new)
    formal = report_header(ORDER, "B", formal_comparison, "b") + "\n> Left breast: synthetic finding."
    assert ris.replace_mammo_boilerplate(edited, formal)[0:2] == (None, "STAGED_TEXT_EDITED")
    # Chosen by the physician: what somebody typed stays, the generated lines do not.
    chosen = ris.replace_from_line1(edited, formal)
    assert chosen.startswith("Clinical history: synthetic\n") and chosen.endswith("\n" + formal)
    assert chosen.count(density_line("B")) == 0


def test_ris_template_without_a_staged_density_line_is_merged_as_before():
    native = ("Indication: synthetic\nMammography of bilateral breasts on both craniocaudal and mediolateral oblique "
              "views was performed smoothly. It reveals:\n" + MARKERS)
    assert ris.replace_mammo_boilerplate(native, "> note")[0] == native.split(MARKERS)[0] + "> note"


@pytest.mark.parametrize("density", "abcd")
def test_density_typed_as_v2025_without_an_opening_stays_single(density):
    """R06: a report without an opening sentence is recognised by either density label."""
    formal = density_line("B", density) + "\n> Left breast: synthetic finding."
    native = "Clinical history: synthetic\n> Breast composition categories: c - dense.\n" + MARKERS
    assert ris.replace_mammo_boilerplate(native, formal)[0] == "Clinical history: synthetic\n" + formal


def test_edited_staged_draft_is_a_choice_and_nothing_is_written(monkeypatch):
    staged = "Clinical history: synthetic\n" + _staged()
    commands = []

    def fake_request(cmd, timeout=4.0, **params):
        commands.append(cmd)
        return {"ping": {"ok": True, "agentVersion": 15},
                "read_report": {"ok": True, "patientId": "0011111", "accessionNo": "ACC-A", "reportFound": True,
                                "reportPath": "x", "reportText": staged}}[cmd]

    monkeypatch.setattr(ris, "_request", fake_request)
    result = ris.inject_mammo_report(report_header(ORDER, "B", "", "b"), "0011111")
    assert result.error in ris.CHOICE_ERRORS and "insert_text" not in commands
    assert result.to_dict()["stagedEdited"] is True and result.to_dict()["hasLine1"] is True


def _formal(kind, side, density):
    """What the physician's right PC produces; category 3 to 5 is typed over the generated BI-RADS 0."""
    if kind in ("1", "2"):
        benign = "> Coarse calcification in the breast, benign finding is considered." if kind == "2" else ""
        return screening_report(side, benign, FORMAL_COMPARISON, order_name=ORDER, density=density)
    body = generate_birads_report([{"type": "arch", "side": "Rt" if side == "R" else "Lt"}], {}, imaged_side=side)
    return (report_header(ORDER, side, FORMAL_COMPARISON, density) + "\n" + body).replace(
        "BI-RADS 0 - Incomplete", f"BI-RADS {kind}")


@pytest.mark.parametrize("density, both, one", [
    ("a", "The breasts are almost entirely fatty.", "The breast is almost entirely fatty."),
    ("b", *["There are scattered areas of fibroglandular density."] * 2),
    ("c", "The breasts are heterogeneously dense, which may obscure small masses.",
     "The breast is heterogeneously dense, which may obscure small masses."),
    ("d", "The breasts are extremely dense, which lowers the sensitivity of mammography.",
     "The breast is extremely dense, which lowers the sensitivity of mammography."),
])
@pytest.mark.parametrize("side", ["B", "L", "R"])
@pytest.mark.parametrize("kind", ["1", "2", "0", "3", "4A", "5"])
def test_formal_report_has_one_v2025_density_line(kind, side, density, both, one):
    line = f"> Breast density: {density.upper()} - {both if side == 'B' else one}"
    formal = _formal(kind, side, density)
    assert formal.split("\n").count(line) == 1 and "composition" not in formal
    old = "> Breast composition categories: c - the breast is heterogeneously dense, which may obscure small masses."
    staged = staged_report(ORDER, side, pipeline.stage_comparison(FOUND))
    # The draft as staged now, and the same text with the line used before the v2025 wording.
    for text in (staged, staged.replace(density_line(side), old)):
        assert ris.replace_mammo_boilerplate(text, formal)[0] == formal
        assert ris.replace_from_line1(text, formal) == formal


@pytest.mark.parametrize("label", ["> Breast density: C - x.", "> Breast composition categories: c - x."])
def test_comparison_goes_above_either_density_line(label):
    assert replace_comparison_in_report(f"opening\n\n> technique: x\n{label}\n> y", FORMAL_COMPARISON) == (
        f"opening\n\n> technique: x\n{FORMAL_COMPARISON}\n{label}\n> y")


def test_density_without_a_chosen_side_uses_the_general_sentence():
    assert report_header("", "", "", "c") == DENSITY_C


# ------------------------------------------------------------------ session and window


def _session(env, tmp_path):
    session = session_mod.AssistantSession(lambda: env, lambda: [], local=tmp_path / "local")
    session.on_reading(ris_follow.Reading(True, TARGET))
    session.set_state("first")
    return session


def test_session_freezes_the_case_while_staging(env, tmp_path):
    session = _session(env, tmp_path)
    pub = session.complete(WHO)
    job = session.begin_stage(Port(), auto=True)
    assert callable(job) and session.staging
    other = ris_follow.Target("0099999", "Mg-0002", "2026-12-19")
    session.on_reading(ris_follow.Reading(True, other))
    assert session.work.target == TARGET and session.published is pub
    assert session.blocked() == session_mod.STAGING
    with pytest.raises(ValueError):
        session.set_reference(note="late")
    session.discard()
    assert session.work.target == TARGET
    assert session.begin_stage(Port(), auto=True).state == "refused"
    assert session.mark_saved().state == "refused"
    assert session.finish_stage(job()).state == "saved"
    assert not session.staging and session.ris_state[0] == status.SAVED


def test_session_refuses_offline_unpublished_dirty_and_other_roles(env, tmp_path):
    session = _session(env, tmp_path)
    port = Port()
    assert session.stage(port, auto=True).state == "refused"  # not published yet
    session.complete(WHO)
    session.set_reference(note="edited")
    assert session.stage(port, auto=True).state == "refused"  # unpublished edit
    session.complete(WHO)
    session.on_reading(ris_follow.Reading(False, offline=True))
    assert session.stage(port, auto=True).state == "refused"
    session.on_reading(ris_follow.Reading(True, TARGET))
    handoff_role.set_role("doctor")
    assert session.stage(port, auto=True).state == "refused"
    handoff_role.set_role("assistant")
    assert port.orders == []
    assert session.stage(port, auto=True).state == "saved"


@pytest.fixture
def window(env, tmp_path):
    QApplication.instance() or QApplication([])
    path = tmp_path / "profile.json"
    path.write_text(json.dumps(profile_doc()), encoding="utf-8")
    made = []

    def make(port, *, auto=True, profile=path, run_stage=lambda job: job()):
        win = AssistantHandoffWindow(
            shared=lambda: env, records=lambda: [], read_row=row, local=tmp_path / "local",
            clipboard_writer=lambda _t: None, auto_poll=False, config_getter=lambda: {"ris_auto_stage": auto},
            stage_profile=profile, stage_port=lambda _profile: port, run_stage=run_stage)
        win._on_stable_reading(ris_follow.Reading(True, TARGET))
        made.append(win)
        return win
    yield make
    for win in made:
        win.session.staging = False
        win.close()


def _finish(win):
    for _ in range(100):
        QTest.qWait(5)
        if not win.session.staging:
            return
    raise AssertionError("staging did not finish")


def test_window_manual_by_default(window, tmp_path):
    port = Port()
    for kw in ({"auto": False}, {"profile": tmp_path / "missing.json"}):
        win = window(port, **kw)
        win._set_state("first")
        win._complete()
        assert "RIS 待人工暫存" in win.ris_mode_label.text()
        assert win.btn_mark_saved.isEnabled() and win.btn_retry_stage.isHidden()
    assert port.orders == []


def test_window_stages_after_publishing_and_blocks_meanwhile(window, env):
    jobs = []
    port = Port()
    win = window(port, run_stage=jobs.append)
    win._set_state("first")
    win._complete()
    assert store.read_draft(env, TARGET.case).draft.revision == 1 and port.orders == []
    assert "暫存中" in win.ris_mode_label.text() and win.status_label.text() == session_mod.STAGING
    for button in (win.btn_complete, win.btn_mark_saved, win.btn_discard, win.btn_retry_stage, win.btn_add_prior):
        assert not button.isEnabled()
    assert not win.close()  # closing now would lose the receipt
    jobs.pop()()
    _finish(win)
    assert len(port.orders) == 1
    assert "RIS 已暫存" in win.ris_mode_label.text() and not win.btn_retry_stage.isEnabled()

    # Editing afterwards only updates the shared draft and flags the difference.
    win.ref_edits["note"].setText("changed")
    win._complete()
    assert jobs == [] and len(port.orders) == 1
    assert "人工處理" in win.status_label.text() and "第 1 版" in win.ris_mode_label.text()


def test_window_failed_publish_never_touches_ris(window, monkeypatch):
    port = Port()
    win = window(port)
    win._set_state("first")
    for error in (OSError("shared folder"), sync.Conflict("newer")):
        monkeypatch.setattr(pipeline, "publish", lambda *a, _e=error, **k: (_ for _ in ()).throw(_e))
        win._complete()
        assert win.session.published is None and not win.session.staging
    assert port.orders == [] and "版本衝突" in win.status_label.text()


def test_window_retry_only_after_the_re_check(window):
    port = Port(("not_executed", "DIALOG_OPEN"))
    win = window(port)
    win._set_state("first")
    win._complete()
    _finish(win)
    assert "暫存失敗" in win.ris_mode_label.text() and win.btn_retry_stage.isEnabled()
    asked = []
    win._confirm = lambda title, _text: asked.append(title) or False
    win._retry_stage()
    assert len(asked) == 1 and len(port.orders) == 1
    port.answer = ("staged", "")
    win._confirm = lambda *_a: True
    win._retry_stage()
    _finish(win)
    assert len(port.orders) == 2 and "RIS 已暫存" in win.ris_mode_label.text()


def test_window_unclear_result_offers_no_retry_only_a_checked_mark(window):
    port = Port(("ambiguous", "ROW_MOVED"))
    win = window(port)
    win._set_state("first")
    win._complete()
    _finish(win)
    assert "結果待確認" in win.ris_mode_label.text() and not win.btn_retry_stage.isEnabled()
    win._confirm = lambda *_a: pytest.fail("no retry may be offered")
    win._retry_stage()
    assert len(port.orders) == 1
    win._confirm = lambda *_a: False
    win._mark_manual_saved()
    assert "結果待確認" in win.ris_mode_label.text()
    win._confirm = lambda *_a: True
    win._mark_manual_saved()
    assert "RIS 已暫存" in win.ris_mode_label.text() and len(port.orders) == 1


def test_window_has_no_formal_action(window):
    from PySide6.QtWidgets import QPushButton
    labels = " ".join(b.text() for b in window(Port()).findChildren(QPushButton))
    assert not any(word in labels for word in ("存檔", "發送", "簽核", "送出"))
