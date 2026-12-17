from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RIGHT_PC = ROOT / "right-pc"
if str(RIGHT_PC) not in sys.path:
    sys.path.insert(0, str(RIGHT_PC))

from bridge import prior_comparison as prior  # noqa: E402
from bridge import prior_sync as sync  # noqa: E402

IDS = ("0012345", "MG-000001", "2026-12-16")


def _publish(folder, result):
    case = sync.Case.identify(*IDS)
    signer = "" if result.state == "failed" else sync.ASSISTANTS[0]
    sync.publish(folder, sync.Snapshot(case), result, assistant=signer)


def test_block_lists_only_the_three_newest_priors():
    result = sync.Result("found", (
        sync.Prior("2021-01-04", "internal", "reported", "1"),
        sync.Prior("2025-03-01", "internal", "reported", "2"),
        sync.Prior("2022-01-05", "internal", "unknown"),
        sync.Prior("2023-01-10", "external", "image_only"),
        sync.Prior("2024-02-15", "internal", "reported", "4A"),
    ))
    assert prior.comparison_block(result) == (
        "> Comparison with previous study: Yes:\n"
        ">    2025/03/01 : BI-RADS category 2\n"
        ">    2024/02/15 : BI-RADS category 4A\n"
        ">    2023/01/10 : 外院片"
    )


def test_failed_query_is_written_as_unknown_prior():
    assert prior.comparison_block(sync.Result("failed")) == (
        "> Comparison with previous study: No 無法獲知是否有舊片"
    )
    assert prior.comparison_block(sync.Result("first")) == (
        "> Comparison with previous study: No 第一次篩檢"
    )
    assert prior.comparison_block(sync.Result("none")) == (
        "> Comparison with previous study: No 無法取得舊片"
    )


def test_failed_lookup_prefills_and_still_asks_for_manual_check(tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "configured_folder", lambda: tmp_path)
    _publish(tmp_path, sync.Result("failed"))
    got = prior.lookup(*IDS)
    assert got.block == "> Comparison with previous study: No 無法獲知是否有舊片"
    assert "人工核對" in got.message
    assert got.imaged_side == ""  # a failed query never picks the imaged side


def test_missing_draft_still_prefills_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "configured_folder", lambda: tmp_path)
    got = prior.lookup(*IDS)
    assert got.block == ""
    assert "尚無助理備稿" in got.message
