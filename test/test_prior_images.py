"""Synthetic Gemini summaries. No running PACS or network required."""
import hashlib
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "right-pc"))
from bridge import prior_batch as batch, prior_images as images, prior_sync as sync, prior_review as review


def summary(**update):
    row = dict(Success=True, StudyKey="9876", Modality="MG", TotalImageCount=2,
               RightCount=2, LeftCount=0, UnknownCount=0, BilateralCount=0)
    row.update(update)
    return row


@pytest.mark.parametrize("right,left,both,unknown,expected", [
    (1, 0, 0, 0, ("L",)), (0, 1, 0, 0, ("R",)), (3, 0, 0, 0, ("L",)),
    (2, 1, 0, 0, ()), (1, 2, 0, 0, ()), (1, 1, 0, 0, ()), (0, 0, 1, 0, ()),
    (1, 0, 1, 0, ()), (0, 1, 0, 1, ()), (0, 0, 0, 3, ())])
def test_one_view_counts(right, left, both, unknown, expected):
    row = summary(RightCount=right, LeftCount=left, BilateralCount=both, UnknownCount=unknown,
                  TotalImageCount=right + left + both + unknown)
    card = dict(StudyKey=9876, ImageLaterality="L", WholeStudy=row)
    assert images.parse(json.dumps(card))["9876"].suggested == expected


@pytest.mark.parametrize("bad", [
    dict(ImageLaterality="R"), dict(StudyKey=5, WholeStudy=summary()), summary(Success=False),
    summary(RightCount=-1), summary(RightCount=True), summary(Modality="CT"),
    summary(StudyDesc="Weekly QC"), summary(TotalImageCount=0, RightCount=0),
    summary(TotalImageCount=3), summary(Images=[]),
    summary(Images=[{"Side": "Right"}, {"Side": "Right", "ImageLaterality": "L"}]),
    [summary(), summary(RightCount=0, LeftCount=2)]])
def test_never_guess(bad):
    with pytest.raises(ValueError):
        images.parse(json.dumps(bad))


BLOCK = """=== 整筆檢查彙整 (WDO, 123 ms) ===
  StudyKey  : 9876  |  Modality: MG  |  BodyPart: BREAST
  整筆左右側: Right Only (僅右側)  (共 2 張影像)
  統計明細  : 右側 2 張 (CC, MLO) | 左側 0 張 | 略過 SR/PR 1
"""


def test_console_and_json_lines(tmp_path):
    assert images.parse(BLOCK)["9876"].suggested == ("L",)
    for bad in (BLOCK + BLOCK, BLOCK.replace("共 2", "共 3"), BLOCK.split("統計明細")[0]):
        with pytest.raises(ValueError):
            images.parse(bad)
    file = tmp_path / "test.jsonl"
    file.write_text(json.dumps(summary()) + "\n" + json.dumps(summary(StudyKey=22)), encoding="utf-16")
    assert set(images.read(file)) == {"9876", "22"}


def test_join_on_patient_date_accession_and_study(tmp_path):
    rows = [batch.Row("00001", acc, "20261215") for acc in ("SYN-001", "SYN-002")]
    people = batch.patients(rows)
    assert "20261215:SYN-001 20261215:SYN-002" in batch.stdin_lines(people, rows)
    out = batch.Outcome()
    digest = hashlib.sha256(rows[0].acc.encode()).hexdigest().upper()
    batch.parse(f"STUDY 0 20261215 {digest} 9876", [out])
    batch.parse(f"SIDES 0 20261215 {digest} 9876 2 0 0 0", [out])
    batch.parse("CASE 0 done 0", [out])
    review.save_batch(rows, people, [out], folder=tmp_path)
    records = {r.acc: r for r in review.load_all(tmp_path)}
    first, second = (records[r.acc] for r in rows)
    assert not second.images and not second.study_key
    assert first.for_review(None, first.images).mastectomy == ("L",)
    assert not first.for_review(None, images.Images("9876", 1, 0, day="20241215")).mastectomy
    assert not second.for_review(None, first.images).mastectomy
    work = first.for_review(None, first.images)
    work.surgery = ("R",)
    sync.publish(tmp_path, sync.Snapshot(work.case), work.result(), assistant=sync.ASSISTANTS[0])
    stored = sync.read(tmp_path, work.case)
    assert stored.result.mastectomy == ("L",) and stored.result.surgery == ("R",)
    assert "study_key" not in next(tmp_path.glob("ms-prior-*.json")).read_text()
    batch.parse(f"STUDY 0 20261215 {digest} 2345", [out])
    assert out.study_key(rows[0]) == "conflict"


def test_preflight_includes_column_or_xls_key():
    row = batch.Row("00001", "SYN-001", "20261215")
    ready = "READY site=True study_column=False"
    assert "未偵測到" in batch.side_check(ready, [row])
    assert "從預覽自動統計" in batch.side_check(ready + " preview=True", [row])
    assert "自動統計" in batch.side_check("READY study_column=True site=True", [row])
    assert "自動統計" in batch.side_check(ready, [batch.Row(row.pid, row.acc, row.exam, "23")])
    assert "未設定" in batch.side_check("READY site=False study_column=True", [row])


@pytest.mark.parametrize("sides,reason", [
    ("SIDES 0 {} 23 1 0 0 0", ""),
    ("SIDES 0 {} 24 1 0 0 0", "INVALID"),
    ("SIDES 0 {} 23 0 0 0 0", "INVALID"),
    ("SIDES 0 {} 23 1 -1 0 0", "INVALID"),
    ("NO_SIDES 0 {} AUTH", "AUTH"),
    ("NO_SIDES 0 {} TLS", "TLS"),
    ("NO_SIDES 0 {} UNEXPECTED", "INVALID"),
])
def test_independent_of_prior_reports(sides, reason):
    row = batch.Row("00001", "SYN-001", "20261215")
    ref = " ".join(batch.Outcome.ref(row))
    out = batch.Outcome()
    for line in ("CASE 0 start", "PRIOR 0 20251101 reported 2 -", f"STUDY 0 {ref} 23",
                 sides.format(ref), "CASE 0 done 1"):
        batch.parse(line, [out])
    image, error = out.sides(row)
    assert error == reason
    assert out.priors == [("20251101", "reported", "2", "")]
    if reason:
        assert not image
    else:
        assert image.suggested == ("L",)
    batch.parse("CASE 0 failed CHECK_stale_list", [out])
    assert not out.sides(row)[0]
