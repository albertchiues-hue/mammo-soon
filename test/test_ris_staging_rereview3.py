"""第四次複審 P01–P07 的回歸測試。全部使用虛構資料，不連線 RIS。"""
from __future__ import annotations

import itertools
import threading
import time
from dataclasses import replace

import pytest

from test_ris_staging import (  # noqa: F401  (fixtures)
    ASKED, FORMAL_COMPARISON, FOUND, MARKERS, PACS_CASE, TARGET, WHO, WITH_PACS, Port, endpoint, env,
    local_record, mark, publish, row, run)
from test_ris_staging_agent import TEMPLATE, agent, fake  # noqa: F401  (fixtures)
from test_ris_staging_rereview import (  # noqa: F401  (fixtures)
    ASK, DEMO, NEWER, PACS, STAGED, physician, read, session_with)
from test_ris_staging_rereview2 import EDITS, FINDING, FORMAL, OLDER, published_with, ris_with

from app import handoff_progress
from bridge import (
    assistant_session as session_mod, handoff_pipeline as pipeline, handoff_store as store,
    mammo_ris_inject as ris, prior_comparison as prior, prior_review as review, prior_sync as sync, ris_follow)

T = "2026-12-19T{:02}:00:00".format
WANTED = dict(pid=TARGET.pid, acc=TARGET.acc, exam=TARGET.exam, image=PACS)


def corrected(env, result=NEWER, case=TARGET.case):
    """Another computer publishes a newer result."""
    return sync.publish(env, sync.read(env, case), result, assistant=WHO)


def writes(calls):
    return [text for cmd, text in calls if cmd == "insert_text"]


# ------------------------------------------------------------------ P01: saving does not settle a conflict


@pytest.mark.parametrize("change", ["prior", "draft", "alias", "batch"])
@pytest.mark.parametrize("offline_between", [False, True])
def test_p01_saving_again_keeps_the_old_basis(env, tmp_path, change, offline_between):
    corrected(env, FOUND)
    record = local_record(created=T(8))
    session, folder = session_with(env, tmp_path, record)
    shared = [env]
    session.shared = lambda: shared[0]
    session.on_reading(read(WITH_PACS))
    session.set_state("first")
    session.save_local()
    if change == "prior":
        corrected(env)
    elif change == "draft":
        pub = pipeline.prepare(TARGET, FOUND, store.Reference(note="synthetic"))
        pipeline.publish(env, pub, prior_base=sync.read(env, TARGET.case), draft_base=0, assistant=WHO)
    elif change == "alias":
        corrected(env, NEWER, PACS_CASE)
    else:
        review.save(replace(record, created=T(9), images=replace(record.images, right=0)), folder)
    for _ in range(3):  # look, decide nothing, save, come back
        shared[0] = None if offline_between else env
        session.open(WITH_PACS)
        assert session.work.result().state == "first"
        session.save_local()
        shared[0] = env
        session.open(WITH_PACS)
        assert session.work.newer is not None and session_mod.CHOOSE in session.message
        session.save_local()
    before = sync.read(env, TARGET.case)
    with pytest.raises(ValueError):
        session.complete(WHO)
    assert sync.read(env, TARGET.case) == before
    # An explicit decision settles it, and that one lasts.
    session.keep_edits(session.work.newer)
    session.save_local()
    session.open(WITH_PACS)
    assert session.work.newer is None and not session.blocked()
    assert session.complete(WHO).result.state == "first"


def test_p01_completing_offline_edits_compares_before_publishing(env, tmp_path):
    corrected(env, FOUND)
    session, _folder = session_with(env, tmp_path, local_record(created=T(8)))
    session.on_reading(read(TARGET))
    session.set_state("first")
    session.save_local()
    corrected(env)
    session.shared = lambda: None
    session.open(TARGET)
    session.save_local()
    session.shared = lambda: env  # back online with the same case still open
    with pytest.raises(sync.Conflict):
        session.complete(WHO)
    assert session.work.newer is not None and sync.read(env, TARGET.case).result == NEWER
    # Unchanged since, the same way goes through without another question.
    session.discard()
    session.set_state("first")
    session.save_local()
    session.shared = lambda: None
    session.open(TARGET)
    session.shared = lambda: env
    assert session.complete(WHO).result.state == "first"


# ------------------------------------------------------------------ P02: the link alone hides nothing


def race_after_link(monkeypatch, action):
    real = store.link

    def link(folder, alias, case):
        real(folder, alias, case)
        monkeypatch.setattr(store, "link", real)
        action()

    monkeypatch.setattr(store, "link", link)


def test_p02_correction_that_arrives_with_the_link_stays_visible(env, tmp_path, monkeypatch):
    corrected(env, FOUND, PACS_CASE)
    session, _folder = session_with(env, tmp_path, local_record(acc=PACS))
    session.on_reading(read(WITH_PACS))
    race_after_link(monkeypatch, lambda: corrected(env, NEWER, PACS_CASE))
    with pytest.raises(sync.Conflict):
        session.complete(WHO)
    assert PACS_CASE.key in store.listing(env).links and store.listing(env).revision("draft", TARGET.case.key) == 0
    # A new session, as after a restart: the correction is what it starts from.
    session, folder = session_with(env, tmp_path / "again", local_record(acc=PACS))
    session.on_reading(read(WITH_PACS))
    assert session.work.result().priors == NEWER.priors
    # Everybody else sees it too, before anything is published for the order.
    assert "2025/01/02" in prior.lookup(*ASK, PACS, screen=True).block
    stored, = review.load_all(folder)
    assert review.scan(env, [stored])[0][stored.case.key].result == NEWER
    assert session.complete(WHO).result.priors == NEWER.priors
    assert store.waiting(env, PACS_CASE, TARGET.case) is None
    assert prior.lookup(*ASK, PACS, screen=True).ready


def test_p02_failed_publication_after_the_link_can_be_repeated(env, tmp_path, monkeypatch):
    corrected(env, FOUND, PACS_CASE)
    session, _folder = session_with(env, tmp_path, local_record(acc=PACS))
    session.on_reading(read(WITH_PACS))
    with monkeypatch.context() as m:
        m.setattr(store, "publish_draft", lambda *_a, **_k: (_ for _ in ()).throw(OSError("synthetic")))
        with pytest.raises(OSError):
            session.complete(WHO)
    assert store.waiting(env, PACS_CASE, TARGET.case).result == FOUND
    session.open(WITH_PACS)
    assert session.work.result().priors == FOUND.priors
    session.complete(WHO)
    assert store.waiting(env, PACS_CASE, TARGET.case) is None


def test_p02_correction_under_a_linked_accession_is_chosen_not_ignored(env, tmp_path):
    corrected(env, FOUND, PACS_CASE)
    session, _folder = session_with(env, tmp_path, local_record(acc=PACS))
    session.on_reading(read(WITH_PACS))
    pub = session.complete(WHO)
    corrected(env, NEWER, PACS_CASE)  # an older program, or one that had not seen the link yet
    port = Port()
    out = pipeline.verify_and_stage(env, pub, WITH_PACS, port, auto=True, imaged="B")
    assert out.state == "refused" and port.orders == []
    listed = store.waiting(env, PACS_CASE, TARGET.case)
    assert listed.result == NEWER
    session.open(WITH_PACS)
    assert session.work.result().priors == FOUND.priors and session.work.newer.apart
    assert any("PACS 單號下的資料" in line and "2025-01-02" in line for line in session.difference())
    with pytest.raises(ValueError):
        session.complete(WHO)
    session.discard()  # take the other one
    assert session.work.newer is None and session.complete(WHO).result.priors == NEWER.priors
    session.open(WITH_PACS)
    assert session.work.newer is None
    # The other way round: keep what the order has.
    corrected(env, OLDER, PACS_CASE)
    session.open(WITH_PACS)
    session.keep_edits(session.work.newer)
    assert session.complete(WHO).result.priors == NEWER.priors
    session.open(WITH_PACS)
    assert session.work.newer is None and store.waiting(env, PACS_CASE, TARGET.case) is None


def test_p02_damaged_or_foreign_hand_over_proves_nothing(env):
    seen = corrected(env, FOUND, PACS_CASE)
    store.link(env, PACS_CASE, TARGET.case)
    assert store.waiting(env, PACS_CASE, TARGET.case) == seen
    store.record_moved(env, seen, TARGET.case)
    assert store.waiting(env, PACS_CASE, TARGET.case) is None
    path, = env.glob("ms-moved-*")
    assert TARGET.pid.encode() not in path.read_bytes() and TARGET.acc.encode() not in path.read_bytes()
    path.write_bytes(b"{}")
    assert store.waiting(env, PACS_CASE, TARGET.case) == seen


# ------------------------------------------------------------------ P03: no records is not "nothing staged"


@pytest.mark.parametrize("records", ["none", "no folder", "no intent"])
@pytest.mark.parametrize("edited", EDITS)
def test_p03_text_typed_in_ris_is_never_dropped_without_records(env, monkeypatch, endpoint, edited, records):
    pub = publish(env)
    marks = ()
    if records == "no folder":
        monkeypatch.setattr(sync, "configured_folder", lambda: None)
        marks = handoff_progress.staged_texts((pub.case.key, pub.case.exam, 1))
        assert marks == (store.UNKNOWN_TEXT,)
    elif records == "no intent":
        marks = handoff_progress.staged_texts((pub.case.key, pub.case.exam, 1))
        assert marks == ()
    calls = ris_with(monkeypatch, edited)
    result = ris.inject_mammo_report(FORMAL, TARGET.pid, staged=marks)
    # Only one of the two lines left: that always was a question of its own.
    assert result.error in ris.CHOICE_ERRORS and writes(calls) == []
    if result.error == "STAGED_TEXT_EDITED":
        assert FINDING in result.to_dict()["removedLines"]


REASONS = "> Comparison with previous study: No 第一次篩檢/無法取得舊片/無法獲知是否有舊片Yes:\n"
NATIVE = "Clinical history: synthetic\n" + REASONS + MARKERS


@pytest.mark.parametrize("native", [TEMPLATE, NATIVE, REASONS + MARKERS])
def test_p03_untouched_ris_template_is_still_replaced_directly(native):
    for marks in ((), (store.UNKNOWN_TEXT,)):
        merged, action = ris.replace_mammo_boilerplate(native, FORMAL, marks)[:2]
        assert action == "replaced_boilerplate" and merged.endswith(FORMAL) and MARKERS not in merged
        assert ris.replace_mammo_boilerplate(native + "\n" + FINDING, FORMAL, marks)[:2] == ASKED
    assert ris.replace_mammo_boilerplate(native, FORMAL, mark(STAGED))[:2] == ASKED  # not what was staged


@pytest.mark.parametrize("filled", [
    TEMPLATE.replace("20// :", "2019/03/04 : BI-RADS category 2"), TEMPLATE.replace("20// :", "20// : BI-RADS category 2"),
    NATIVE.replace("Clinical history: synthetic", "> Comparison with previous study: No 第一次篩檢")])
def test_p03_answers_filled_in_above_are_not_dropped(filled):
    for marks in ((), (store.UNKNOWN_TEXT,)):
        assert ris.replace_mammo_boilerplate(filled, FORMAL, marks)[:2] == ASKED


def test_p03_answer_that_the_report_repeats_needs_no_question():
    dated = NATIVE.replace("Clinical history: synthetic", FORMAL_COMPARISON)
    assert ris.replace_mammo_boilerplate(dated, FORMAL)[:2] == (FORMAL, "replaced_boilerplate")


# ------------------------------------------------------------------ P04: the claimed order and no other


def exact_ris(monkeypatch, reports, rows, *, capable=False, answer=None):
    """A RIS that shows these screens and rows one after the other (the last one stays)."""
    calls, reports, rows = [], list(reports), list(rows)

    def following(items):
        return items.pop(0) if len(items) > 1 else items[0]

    def request(cmd, timeout=4.0, **kw):
        calls.append((cmd, kw))
        if cmd == "ping":
            return {"ok": True, "agentVersion": 17, "capabilities": ["insert_exact_order"] * capable}
        if cmd == "read_worklist_row":
            return following(rows)
        if cmd == "read_report":
            pid, acc = following(reports)
            return {"ok": True, "patientId": pid, "accessionNo": acc, "reportFound": True, "reportPath": "x",
                    "reportText": ""}
        return answer or {"ok": True, "actualPatientId": TARGET.pid, "actualAccession": TARGET.acc,
                          **({"orderVerified": True} if capable else {})}

    monkeypatch.setattr(ris, "_request", request)
    return calls


SCREEN = (TARGET.pid, TARGET.acc)


@pytest.mark.parametrize("capable", [False, True])
def test_p04_strict_write_carries_the_whole_identity(monkeypatch, endpoint, capable):
    calls = exact_ris(monkeypatch, [SCREEN], [row()], capable=capable)
    assert ris.inject_mammo_report(FORMAL, TARGET.pid, expected_accession=TARGET.acc, verified_order=WANTED).ok
    sent, = [kw for cmd, kw in calls if cmd == "insert_text"]
    assert sent.get("order") == ({"patientId": TARGET.pid, "accessionNo": TARGET.acc, "examDate": TARGET.exam,
                                  "rawAccessNo": TARGET.acc, "imageAccessNo": PACS} if capable else None)


@pytest.mark.parametrize("screen", [
    (TARGET.pid, "Mg-0009"), (TARGET.pid, PACS), (TARGET.pid, TARGET.acc.replace("Mg", "Ox")),
    (TARGET.pid, TARGET.acc.upper()), (TARGET.pid.lstrip("0"), TARGET.acc), (TARGET.pid, "")])
def test_p04_similar_order_on_screen_is_another_order(monkeypatch, endpoint, screen):
    calls = exact_ris(monkeypatch, [screen], [row()])
    for extra in ({}, {"mode": "replace_all", "expected_existing_hash": ris.report_text_hash("")}):  # and after a question
        result = ris.inject_mammo_report(FORMAL, TARGET.pid, expected_accession=TARGET.acc, verified_order=WANTED, **extra)
        assert result.error == "ORDER_CHANGED"
    assert "insert_text" not in [cmd for cmd, _kw in calls]


@pytest.mark.parametrize("changes", [
    dict(accessionNo="Mg-0009", rawAccessNo="Mg-0009", imageAccessNo=""), dict(examDate="2026-12-18"),
    dict(visibleAccessionNo="Mg-0009", accessionNo="Mg-0009", rawAccessNo="Mg-0009", imageAccessNo=""),
    dict(rowFound=False), dict(ok=False)])
def test_p04_row_is_read_again_right_before_the_write(monkeypatch, endpoint, changes):
    calls = exact_ris(monkeypatch, [SCREEN], [row(**changes)])
    result = ris.inject_mammo_report(FORMAL, TARGET.pid, expected_accession=TARGET.acc, verified_order=WANTED)
    assert result.error == "ORDER_CHANGED" and "insert_text" not in [cmd for cmd, _kw in calls]


@pytest.mark.parametrize("capable, answer", [
    (False, {"ok": True, "actualPatientId": TARGET.pid, "actualAccession": TARGET.acc.replace("Mg", "Ox")}),
    (False, {"ok": True}), (True, {"ok": True, "actualPatientId": TARGET.pid, "actualAccession": TARGET.acc})])
def test_p04_unproven_write_is_never_a_success(monkeypatch, endpoint, capable, answer):
    exact_ris(monkeypatch, [SCREEN], [row()], capable=capable, answer=answer)
    result = ris.inject_mammo_report(FORMAL, TARGET.pid, expected_accession=TARGET.acc, verified_order=WANTED)
    assert not result.ok and result.error == "WRITTEN_UNCONFIRMED" and "回查" in result.message


def test_p04_suffix_without_the_row_is_refused_without_a_claim_too(monkeypatch, endpoint):
    exact_ris(monkeypatch, [SCREEN], [row(accessionNo=TARGET.acc, imageAccessNo="")])
    assert ris.inject_mammo_report(FORMAL, TARGET.pid, expected_accession=PACS).error == "ACCESSION_MISMATCH"
    exact_ris(monkeypatch, [SCREEN], [row()])
    assert ris.inject_mammo_report(FORMAL, TARGET.pid, expected_accession=PACS).ok


def other_demo(acc, image=""):
    return {**DEMO, "accessionNo": image or acc, "orderAccession": acc, "screenAccession": acc, "imageAccession": image,
            "verifiedOrder": dict(pid=TARGET.pid, acc=acc, exam=TARGET.exam, image=image)}


@pytest.mark.parametrize("acc", ["Mg-0009", PACS])
def test_p04_form_of_another_order_claims_nothing(env, physician, acc):
    """Form A, RIS shows B of the same patient: stop before B is claimed, whatever RIS does next."""
    physician.show()
    physician.win._order_name = physician.demo["orderName"]
    demos = iter([dict(physician.demo)])  # the order check still sees A
    physician.win._read_ris_demographics = lambda: next(demos, other_demo(acc))
    told = []
    physician.win._set_status = lambda text, _tone="": told.append(text)
    assert not physician.win.finish_and_submit()
    assert physician.writes == [] and physician.asked == [] and list(env.glob("ms-read-*")) == []
    assert "重新同步" in told[-1]


def test_p04_write_and_retry_name_the_claimed_order(env, physician, monkeypatch):
    publish(env)
    physician.show()
    answers = iter([ris.InjectResult(False, "ANCHOR_NOT_FOUND", raw={"actualAccession": TARGET.acc, "existingHash": "h"}),
                    ris.InjectResult(False, "ORDER_CHANGED", "RIS 目前檢單與核對時不同")])
    physician.win._inject_ris = lambda _t, _p, **kw: physician.writes.append(kw) or next(answers)
    monkeypatch.setattr(physician.win, "_prompt_anchor_not_found", lambda _d: "replace_all")
    if not physician.win.finish_and_submit() and not physician.writes:
        physician.win.finish_and_submit()
    assert [kw["mode"] for kw in physician.writes] == ["mammo_replace", "replace_all"]
    assert all(kw["verified_order"] == physician.demo["verifiedOrder"] for kw in physician.writes)
    assert store.latest(env, "read", TARGET.case).state == "reading"  # not sent


def test_p04_sync_to_an_order_with_a_similar_accession_is_a_new_case(physician):
    physician.show()
    assert physician.win._assoc_checks[7].isChecked()
    physician.win.apply_ris_demographics(other_demo(PACS))
    assert not physician.win._assoc_checks[7].isChecked() and physician.win._acc_field.text() == PACS


def test_p04_study_date_of_the_left_pc_clears_nothing(physician):
    physician.show()
    physician.win._exam_date_field.setText("2026-12-01")
    physician.win.apply_ris_demographics(dict(physician.demo))
    assert physician.win._assoc_checks[7].isChecked()


def verified(target):
    return dict(pid=target.pid, acc=target.acc, exam=target.exam, image=target.acc + "001")


def test_p04_agent_writes_the_exact_order(agent):
    target = agent.reset()
    assert "insert_exact_order" in ris._request("ping")["capabilities"]
    result = ris.inject_mammo_report(FORMAL, target.pid, expected_accession=target.acc, verified_order=verified(target))
    assert result.ok and result.raw["orderVerified"] is True and agent.state()["text"] == FORMAL


@pytest.mark.parametrize("now", [
    dict(acc="Ox-7001"), dict(acc="Mg-7001001"), dict(acc="Mg-7001", raw="Mg-7002", image=""),
    dict(acc="Mg-7001", image="Mg-7002001"), dict(acc="Mg-7001", exam="2026-12-18"),
    dict(acc="Mg-7001", rowPid="0099999"), dict(acc="Mg-7001", pid="12345"), dict(acc="Mg-7001", noRow="1")])
def test_p04_order_changed_after_the_last_look_is_refused_on_the_edt(agent, monkeypatch, now):
    target = agent.reset(acc="Mg-7001")
    real = ris._request

    def request(cmd, *args, **kw):
        if cmd == "insert_text":
            agent.reset(**now)  # RIS moves on between Python's last look and the write
        return real(cmd, *args, **kw)

    monkeypatch.setattr(ris, "_request", request)
    result = ris.inject_mammo_report(FORMAL, target.pid, expected_accession=target.acc, verified_order=verified(target))
    assert not result.ok and agent.state()["text"] == "" and agent.state()["edits"] == "0"


def test_p04_incomplete_order_is_refused_by_the_agent(agent):
    target = agent.reset()
    sel = ris.load_selectors()
    for order in ("x", {}, {"patientId": target.pid, "accessionNo": target.acc}):
        reply = ris._request("insert_text", text="x", mode="replace_all", confirmReplaceAll=True, order=order, **{
            k: sel[k] for k in ("patientPath", "accessionPath", "reportPath")})
        assert reply["error"] == "ORDER_CHANGED" and agent.state()["text"] == ""


# ------------------------------------------------------------------ P05: whichever batch is written last


def in_use(env):
    known = store.listing(env)
    revision = known.priors[TARGET.case.key]
    return store.read_side(env, TARGET.case, revision, known.revision("draft", TARGET.case.key), known)


@pytest.mark.parametrize("order", list(itertools.permutations([("B", T(8)), ("B", T(9)), ("R", T(10))])))
def test_p05_newest_batch_counts_in_any_order_of_writing(env, order):
    pub = publish(env)
    for side, batch in order:
        store.record_side(env, pub.case, side, prior=1, draft=1, batch=batch)
    assert (in_use(env).side, in_use(env).batch) == ("R", T(10))


def test_p05_older_batch_that_loses_the_race_is_weighed_again(env, monkeypatch):
    """Both PCs read 08:00; 10:00 is stored first, then 09:00 comes through."""
    pub = published_with(env, sync.Result("first"), "B", T(8))
    real = sync._publish

    def slow(path, data, **kw):
        if path.name.startswith("ms-side-"):
            monkeypatch.setattr(sync, "_publish", real)
            store.record_side(env, pub.case, "", prior=1, draft=1, batch=T(10))
        return real(path, data, **kw)

    monkeypatch.setattr(sync, "_publish", slow)
    store.record_side(env, pub.case, "B", prior=1, draft=1, batch=T(9))
    assert (in_use(env).side, in_use(env).batch) == ("", T(10))


def test_p05_many_writers_at_once(env):
    pub = publish(env)
    batches = [("B" if n % 2 else "R", T(n)) for n in range(1, 9)]
    threads = [threading.Thread(target=store.record_side, args=(env, pub.case, side),
                                kwargs=dict(prior=1, draft=1, batch=batch, attempts=50)) for side, batch in batches]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert (in_use(env).side, in_use(env).batch) == ("R", T(8))


@pytest.mark.parametrize("first, second, side", [
    (("B", T(9)), ("R", T(9)), ""), (("B", T(9)), ("B", T(9)), "B"), (("B", ""), ("R", T(9)), ""),
    (("B", T(9)), ("B", ""), "B"), (("B", ""), ("R", ""), "")])
def test_p05_contradiction_without_an_order_proves_no_side(env, first, second, side):
    pub = publish(env)
    for now, batch in (first, second):
        store.record_side(env, pub.case, now, prior=1, draft=1, batch=batch)
    assert in_use(env).side == side
    if not side:  # only later batches settle it: one without a time was seen before it was stored
        for batch in ("2999-12-19T11:00:00", "2999-12-19T12:00:00"):
            store.record_side(env, pub.case, "L", prior=1, draft=1, batch=batch)
        assert in_use(env).side == "L"


def test_p05_evidence_added_while_a_new_version_is_published_goes_along(env, monkeypatch):
    v1 = published_with(env, sync.Result("first"), "B", T(8))
    real = store.publish_draft

    def slow(*args, **kw):
        store.publish_side(env, TARGET.case, "R", T(10), prior=1, draft=1)  # the other PC, still on version 1
        return real(*args, **kw)

    monkeypatch.setattr(store, "publish_draft", slow)
    published_with(env, FOUND, "B", T(9), v1)
    assert (in_use(env).side, in_use(env).batch, in_use(env).draft) == ("R", T(10), 2)
    # And the late one of version 1 reaches version 2, which was published before it was stored.
    store.publish_side(env, TARGET.case, "", T(11), prior=1, draft=1)
    assert (in_use(env).side, in_use(env).batch, in_use(env).draft) == ("", T(11), 2)
    store.publish_side(env, TARGET.case, "B", T(7), prior=1, draft=1)
    assert in_use(env).side == ""


def test_p05_batches_are_ordered_by_the_shared_clock(env, tmp_path, monkeypatch):
    from types import SimpleNamespace

    def batch(folder, own_clock):
        monkeypatch.setattr(review, "_now", lambda: own_clock)
        out = SimpleNamespace(state="none", priors=[], reason="", study_key=lambda _row: "", sides=lambda _row: (None, ""))
        rows = [SimpleNamespace(pid=TARGET.pid, acc=TARGET.acc, exam=TARGET.exam)]
        assert review.save_batch(rows, [(TARGET.pid, "")], [out], folder=folder, shared=env)["none"] == 1
        return review.load_all(folder)[0]

    first = batch(tmp_path / "a", "2026-12-19T23:00:00.000000")  # this PC's clock is ahead
    time.sleep(0.05)
    second = batch(tmp_path / "b", "2026-12-19T09:00:00.000000")
    assert first.stamp < second.stamp and first.created > second.created
    assert store.BATCH.fullmatch(first.stamp) and first.evidence != second.evidence
    monkeypatch.setattr(store, "shared_now", lambda _f: (_ for _ in ()).throw(OSError()))
    assert store.batch_stamp(env) == ""


def test_p05_evidence_that_changes_before_the_write_stops_it(env):
    pub = published_with(env, sync.Result("first"), "B", T(8))
    port = Port(before=lambda: store.record_side(env, pub.case, "R", prior=1, draft=1, batch=T(9)))
    out = run(env, pub, port)
    assert port.orders == [] and out.state == "failed" and "影像側別" in out.message
    # Also newer evidence for the same side: it is not what was looked at.
    other = ris_follow.Target(TARGET.pid, "Mg-0055", TARGET.exam)
    pub = pipeline.publish(env, pipeline.prepare(other, sync.Result("first"), store.Reference()), assistant=WHO,
                           prior_base=sync.Snapshot(other.case), draft_base=0, imaged="B", batch=T(8))
    path = next(env.glob(f"ms-side-{other.case.key}-*"))
    path.write_bytes(b"{}")  # unreadable: nothing may be staged on it
    port = Port(reply=row(other))
    assert pipeline.verify_and_stage(env, pub, other, port, auto=True, imaged="B").state == "manual"
    assert port.orders == []


def test_p05_review_window_says_when_the_side_was_not_stored(env, tmp_path, monkeypatch):
    folder = tmp_path / "review"
    record = local_record()
    review.save(record, folder)
    monkeypatch.setattr(store, "_record_seen", lambda *_a, **_k: (_ for _ in ()).throw(store.Conflict("synthetic")))
    with pytest.raises(ValueError, match="影像側別"):
        review.publish(record, env, folder=folder, assistant=WHO)
    assert review.load_all(folder)[0].status == "pending"


# ------------------------------------------------------------------ P06: a comparison that is still owed


@pytest.mark.parametrize("failure", ["offline", "unreadable"])
def test_p06_withdrawn_pair_is_never_published_after_a_failed_reload(env, tmp_path, monkeypatch, failure):
    corrected(env, FOUND, PACS_CASE)
    session, _folder = session_with(env, tmp_path, local_record(acc=PACS))
    session.on_reading(read(WITH_PACS))
    session.set_state("first")
    before = sorted(p.name for p in env.iterdir())
    with monkeypatch.context() as m:
        if failure == "offline":
            m.setattr(session, "shared", lambda: None)
        else:
            m.setattr(sync, "read", lambda *_a: (_ for _ in ()).throw(OSError()))
        session.on_reading(read(TARGET))  # RIS takes the 001 pair back
        assert session_mod.PAIR_LOST in session.message and session.work.due
        with pytest.raises(ValueError):
            session.complete(WHO)
    session.on_reading(read(TARGET))  # no new look by itself; completing makes up for it
    assert session.work.due and not session.blocked()
    with pytest.raises(sync.Conflict):
        session.complete(WHO)
    assert sorted(p.name for p in env.iterdir()) == before  # no link, no prior, no draft
    assert session.work.newer.target.image == "" and session_mod.PAIR_LOST in session.message
    session.keep_edits()
    assert session.work.target.image == "" and session.work.imaged == ""
    session.complete(WHO)
    assert store.listing(env).links == set()


def test_p06_discard_after_a_failed_reload_opens_what_ris_shows_now(env, tmp_path, monkeypatch):
    session, _folder = session_with(env, tmp_path, local_record(acc=PACS))
    session.on_reading(read(WITH_PACS))
    session.set_state("first")
    with monkeypatch.context() as m:
        m.setattr(session, "shared", lambda: None)
        session.on_reading(read(TARGET))
        session.on_reading(read(TARGET))
    session.discard()
    assert session.work.target.image == "" and session.work.unqueried and session.work.due is None


def test_p06_pair_that_comes_back_owes_nothing(env, tmp_path, monkeypatch):
    session, _folder = session_with(env, tmp_path, local_record(acc=PACS))
    session.on_reading(read(WITH_PACS))
    session.set_state("first")
    with monkeypatch.context() as m:
        m.setattr(session, "shared", lambda: None)
        session.on_reading(read(TARGET))
    session.on_reading(read(WITH_PACS))
    assert session.work.due is None and session.work.newer is None
    assert session.complete(WHO).result.state == "first"


# ------------------------------------------------------------------ P07: nothing is left out of the comparison


def test_p07_surgical_sites_are_part_of_the_difference(env, tmp_path):
    base = dict(surgery=("L",))
    corrected(env, sync.Result("first", sites=("LUO",), **base))
    session, _folder = session_with(env, tmp_path)
    session.on_reading(read(TARGET))
    session.set_sides(masses=())
    corrected(env, sync.Result("first", sites=("LLI",), **base))
    with pytest.raises(sync.Conflict):
        session.complete(WHO)
    text = "\n".join(session.difference())
    assert "手術位置 左乳內下" in text and "手術位置 左乳外上" in text and "內容相同" not in text


def test_p07_same_is_only_said_of_the_same_content(env, tmp_path, monkeypatch):
    corrected(env, sync.Result("first"))
    session, _folder = session_with(env, tmp_path, local_record(created=T(8)))
    session.on_reading(read(TARGET))
    session.set_sides(masses=("RUO",))
    corrected(env, sync.Result("first", masses=("LUO",)))
    with pytest.raises(sync.Conflict):
        session.complete(WHO)
    monkeypatch.setattr(session_mod.Work, "summary", lambda _self: ("same",))  # a field nobody put into words
    assert "內容相同" not in "\n".join(session.difference()) and "另有差異" in session.difference()[0]


def test_p07_side_is_evidence_and_no_edit(env, tmp_path):
    record = local_record(created=T(8))
    session, folder = session_with(env, tmp_path, record)
    session.on_reading(read(TARGET))
    session.set_state("first")
    review.save(replace(record, created=T(9), images=replace(record.images, left=0)), folder)
    with pytest.raises(sync.Conflict):
        session.complete(WHO)
    assert any("影像側別" in line and "不受保留修改影響" in line for line in session.difference())
    session.keep_edits()
    assert session.work.imaged == "R" and session.work.result().state == "first"
