"""The SecurView procedure against a drawn, reacting screen: it may only open the right patient."""

from __future__ import annotations

import numpy as np
import pytest
from fake_securview import LIST, NOTEPAD, ROW_H, ROWS, FakeSecurView, LineReader, calibration

from workstation import local_search
from workstation.local_search import LocalSearch, parse_date
from workstation.search_calibration import Rect
from workstation.search_packet import SearchRequest

REQUEST = SearchRequest("a" * 32, "0012345", "123456789001", "2026-12-17")
CAL = calibration()


@pytest.fixture
def desk() -> FakeSecurView:
    return FakeSecurView()


@pytest.fixture
def reader() -> LineReader:
    return LineReader("0012345", "0012346", "2026-12-17", "2026-12-16", "1000001", "7777777", "2020-01-01")


def run(desk, reader, request=REQUEST, **kwargs):
    return LocalSearch(desk, reader).run(CAL, request, **kwargs)


# ---------------------------------------------------------------- the normal case


def test_opens_the_requested_patient_from_the_viewer(desk, reader) -> None:
    out = run(desk, reader)
    assert (out.status, out.double_clicked, out.safe_to_continue) == ("opened", True, True)
    assert desk.typed == REQUEST.accession
    assert desk.keys[0] == 0x47  # G brings the list to the front
    # First row, both clicks on the same spot
    points = {p for _, p in desk.clicks[-2:]}
    assert len(points) == 1 and ROWS.y <= points.pop()[1] < ROWS.y + ROW_H
    # Two readings of the row, then at least two each of chart number and date on the images
    assert reader.calls >= 2 + 4


def test_g_is_not_pressed_when_the_list_is_already_shown(desk, reader) -> None:
    desk.list_shown, desk.front = True, LIST
    assert run(desk, reader).status == "opened"
    assert 0x47 not in desk.keys[:1]


def test_search_to_double_click_is_shorter_than_the_trials_fixed_waits(desk, reader) -> None:
    """The trial slept 100 ms before looking, 100 ms between readings and 100 ms on the row."""
    for appears_after in (0.0, 0.12, 0.4, 1.3):
        desk = FakeSecurView()
        desk.result_delay = appears_after
        out = run(desk, reader)
        assert out.status == "opened"
        own_waiting = desk.row_clicks[0] - (desk.searched_at + appears_after)
        assert 0.04 <= own_waiting < 0.1


def test_slow_result_is_waited_for_and_missing_result_times_out(desk, reader) -> None:
    desk.result_delay = 5.0
    assert run(desk, reader).status == "opened"
    late = FakeSecurView()
    late.result_delay = 30.0
    out = run(late, reader)
    assert out.status == "failed" and "逾時" in out.summary and not late.row_clicks


def test_search_only_mode_never_clicks_the_row(desk, reader) -> None:
    out = run(desk, reader, open_images=False)
    assert out.status == "found" and not desk.row_clicks


# ---------------------------------------------------------------- first and second PID check


def test_row_of_another_patient_is_not_opened(desk, reader) -> None:
    desk.found = ("0012346", "123456789001", "2026-12-17")
    out = run(desk, reader)
    assert out.status == "failed" and not desk.row_clicks
    assert "0012346" in out.detail and "0012346" not in out.summary  # the summary goes to a balloon


@pytest.mark.parametrize("bad_reading", [1, 2])
@pytest.mark.parametrize("value", ["", "0012346", "12345"])
def test_both_row_readings_must_be_the_requested_number(desk, reader, bad_reading, value) -> None:
    reader.override = lambda call, text: value if call == bad_reading else text
    assert run(desk, reader).status == "failed"
    assert not desk.row_clicks


def test_the_two_row_readings_use_separate_screen_grabs(desk, reader) -> None:
    images = []
    original = reader.__call__

    def keep(image: np.ndarray) -> str:
        images.append(image)
        return original(image)

    LocalSearch(desk, keep).run(CAL, REQUEST)
    assert not np.shares_memory(images[0], images[1])


# ---------------------------------------------------------------- stale, unclear or moving rows


def test_unchanged_first_row_is_never_opened(desk, reader) -> None:
    """Nothing found: SecurView keeps the old list, whose first row was already selected."""
    desk.rows, desk.selected, desk.found = [desk.found], 0, None
    out = run(desk, reader)
    assert out.status == "failed" and "未變" in out.summary and not desk.row_clicks


def test_selected_row_must_be_the_first(desk, reader) -> None:
    normal = desk.show_result

    def second_row() -> None:
        normal()
        desk.rows, desk.selected = [("1000001", "1", "2026-01-01"), desk.found], 1

    desk.show_result = second_row
    out = run(desk, reader)
    assert out.status == "failed" and "第一列" in out.summary and not desk.row_clicks


def test_row_that_changes_after_the_readings_is_not_clicked(desk, reader) -> None:
    desk.on_move = lambda: desk.searched_at and desk.list_shown and not desk.dialog_open and setattr(
        desk, "rows", [("0012346", "5", "2026-12-17")]
    )
    out = run(desk, reader)
    assert out.status == "failed" and not desk.row_clicks


def test_flickering_row_has_to_settle_first(desk, reader) -> None:
    """Another patient's row for a moment, then the right one: only the settled row counts."""
    good = desk.found
    desk.found = ("1000001", "4", "2026-01-01")
    desk.result_delay = 0.2
    original = desk.show_result

    def show() -> None:
        original()
        desk.after(0.03, desk.set(rows=[good]))

    desk.show_result = show
    out = run(desk, reader)
    assert out.status == "opened" and out.detail.count("0012345") == 2


def test_ambiguous_selection_before_the_search_stops_before_touching_the_dialog(desk, reader) -> None:
    desk.list_shown, desk.front = True, LIST
    desk.on_grab = lambda rect: setattr(desk, "selected", None) if rect.h == ROWS.h else None
    desk.rows = []  # neither rows nor a selection: not recognisable as a list
    out = run(desk, reader)
    assert out.status == "failed" and out.safe_to_continue and not desk.clicks and not desk.keys


# ---------------------------------------------------------------- windows, mouse and keyboard


def test_other_program_in_front_is_left_alone(desk, reader) -> None:
    desk.front = NOTEPAD
    out = run(desk, reader)
    assert out.status == "failed" and out.safe_to_continue and not desk.keys and not desk.clicks


def test_covered_row_is_not_clicked(desk, reader) -> None:
    desk.cover_row = True
    out = run(desk, reader)
    assert out.status == "failed" and not desk.row_clicks


def test_held_mouse_or_modifier_stops(desk, reader) -> None:
    desk.on_move = lambda: setattr(desk, "held", True)
    out = run(desk, reader)
    assert out.status == "failed" and not desk.clicks


def test_escape_cancels_and_needs_attention(desk, reader) -> None:
    desk.after(0.6, desk.set(escape=True))
    out = run(desk, reader)
    assert out.status == "cancelled" and not out.safe_to_continue and not desk.row_clicks


def test_nothing_typed_means_search_is_not_pressed(desk, reader) -> None:
    desk.press = lambda key, shift=False: desk.keys.append(key) or (
        FakeSecurView.press(desk, key, shift) if key == 0x47 else None
    )
    out = run(desk, reader)
    assert out.status == "failed" and desk.searched_at is None
    assert not out.safe_to_continue  # the dialog is still open


def test_changed_screen_layout_or_missing_calibration(desk, reader) -> None:
    from dataclasses import replace

    moved = replace(CAL, desktop=Rect(0, 0, 1400, 700))
    assert LocalSearch(desk, reader).run(moved, REQUEST).status == "failed"
    half = replace(CAL, viewer_pid=None)
    assert LocalSearch(desk, reader).run(half, REQUEST).status == "failed"
    assert not desk.keys and not desk.clicks
    assert LocalSearch(desk, reader).run(half, REQUEST, open_images=False).status == "found"


def test_a_grab_that_fails_is_a_failure_not_a_crash(desk, reader) -> None:
    def broken(_rect: Rect) -> None:
        raise OSError("no desktop")

    desk.on_grab = broken
    assert run(desk, reader).status == "failed"


# ---------------------------------------------------------------- newer request


def test_superseded_before_the_double_click_does_not_open(desk, reader) -> None:
    out = run(desk, reader, superseded=lambda: desk.searched_at is not None)
    assert out.status == "superseded" and out.safe_to_continue and not desk.row_clicks


def test_superseded_before_starting_touches_nothing(desk, reader) -> None:
    out = run(desk, reader, superseded=lambda: True)
    assert out.status == "superseded" and out.safe_to_continue and not desk.keys and not desk.clicks


def test_cancelled_between_the_two_clicks_does_not_finish_the_double_click(desk, reader) -> None:
    out = run(desk, reader, superseded=lambda: len(desk.row_clicks) == 1)
    assert len(desk.row_clicks) == 1 and not out.double_clicked
    assert out.status == "failed" and not out.safe_to_continue and "人工確認" in out.summary


def test_opening_switched_off_while_the_row_is_read_only_finds_the_patient(desk, reader) -> None:
    allowed = [True]

    def read(call: int, text: str) -> str:
        allowed[0] = False  # the user takes the tick away while OCR is running
        return text

    reader.override = read
    out = run(desk, reader, may_open=lambda: allowed[0])
    assert (out.status, out.double_clicked, out.safe_to_continue) == ("found", False, True) and not desk.row_clicks


def test_opening_switched_off_right_before_the_click_does_not_open(desk, reader) -> None:
    moves = []
    desk.on_move = lambda: moves.append(desk.mouse)
    out = run(desk, reader, may_open=lambda: len(moves) < 3)  # list button, Search, then the row
    assert len(moves) == 3 and not desk.row_clicks
    assert (out.status, out.double_clicked, out.safe_to_continue) == ("superseded", False, True)


def test_opening_switched_off_between_the_clicks_does_not_finish_the_double_click(desk, reader) -> None:
    out = run(desk, reader, may_open=lambda: not desk.row_clicks)
    assert len(desk.row_clicks) == 1 and not out.double_clicked and not out.safe_to_continue


def test_called_off_at_the_last_question_does_not_click(desk, reader) -> None:
    out = run(desk, reader, begin_opening=lambda: False)
    assert out.status == "superseded" and out.safe_to_continue and not desk.row_clicks


# ---------------------------------------------------------------- a list without a selection


@pytest.mark.parametrize("covered", [0.2, 0.5, 0.6])
def test_partly_covered_list_does_not_pass_for_one_without_a_selection(desk, covered) -> None:
    desk.list_shown, desk.selected = True, None
    table = desk.picture()[ROWS.y:ROWS.bottom, ROWS.x:ROWS.right].copy()
    assert local_search.locate_selected_row(table, CAL) == []
    table[round(ROWS.h * (1 - covered)):] = (60, 60, 60)
    assert local_search.locate_selected_row(table, CAL) is None


def test_list_still_loading_is_not_searched(desk, reader) -> None:
    """Half of the list area is still blank and dark, and no row is highlighted yet."""
    desk.list_shown, desk.front, desk.selected = True, LIST, None
    whole = desk._draw

    def half() -> np.ndarray:
        image = whole().copy()
        image[ROWS.y + ROWS.h // 2:ROWS.bottom, ROWS.x:ROWS.right] = (60, 60, 60)
        return image

    desk._draw = half
    out = run(desk, reader)
    assert out.status == "failed" and out.safe_to_continue and not desk.clicks


# ---------------------------------------------------------------- check after opening


@pytest.mark.parametrize("shown", [("0012346", "2026-12-17"), ("0012345", "2026-12-16")])
def test_wrong_images_raise_the_alarm(desk, reader, shown) -> None:
    desk.viewed = shown
    out = run(desk, reader)
    assert out.status == "failed" and out.double_clicked and not out.safe_to_continue
    assert "人工確認" in out.summary


def test_images_that_never_appear_or_cannot_be_read_raise_the_alarm(desk, reader) -> None:
    desk.open_delay = 60.0
    out = run(desk, reader)
    assert out.status == "failed" and out.double_clicked and not out.safe_to_continue
    unreadable = FakeSecurView()
    unreadable.viewed = ("######", "??")
    out = run(unreadable, reader)
    assert out.status == "failed" and not out.safe_to_continue


def test_one_matching_reading_of_the_images_is_not_enough(desk, reader) -> None:
    reader.override = lambda call, text: text if call <= 4 else ""
    out = run(desk, reader)
    assert out.status == "failed" and not out.safe_to_continue


# ---------------------------------------------------------------- text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2026-12-17", "2026-12-17"), ("2026/1/7", "2026-01-07"), ("2026.12.17", "2026-12-17"),
        ("20261217", "2026-12-17"), ("17-Dec-2026", "2026-12-17"), ("17DEC2026", "2026-12-17"),
        ("Dec-17-2026", "2026-12-17"), ("Dec17,2026", "2026-12-17"), ("2026一12一17", "2026-12-17"),
        ("2026-13-01", ""), ("2026-12/17", ""), ("17-Foo-2026", ""), ("x2026-12-17", ""), ("", ""),
        ("12/11/2026", ""),
    ],
)
def test_parse_date(text: str, expected: str) -> None:
    assert parse_date(text) == expected


def test_prepare_line_turns_light_on_dark_into_dark_on_white() -> None:
    desk = FakeSecurView()
    desk.list_shown = True
    row = desk.picture()[ROWS.y + ROW_H:ROWS.y + 2 * ROW_H, 40:170]
    line = local_search.prepare_line(row)
    assert line is not None and line[0, 0].tolist() == [255, 255, 255] and line.min() < 60
    assert local_search.prepare_line(np.zeros((20, 60, 3), np.uint8)) is None
