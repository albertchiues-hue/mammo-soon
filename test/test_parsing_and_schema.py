"""Unit, contract, and synthetic 5MP 2-port/4-port RapidOCR tests."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFont

from workstation import ocr_engine
from workstation.config import DEFAULT_CONFIG, HOTKEY_CHOICES, load_config
from workstation.main import parse_hotkey_win32
from workstation.ocr_engine import (
    MonitorInfo,
    OcrBox,
    OcrEngine,
    _convert_to_cm,
    _ocr_detect_once,
    _ocr_local_retry,
    analyze_image_2pass,
    parse_laterality_from_boxes,
    parse_measurements_from_boxes,
    parse_pid_candidates_from_boxes,
    parse_study_date_from_boxes,
    resolve_zone_fallback,
)
from workstation.schema import (
    ASYM_TYPE_OPTIONS,
    CALC_DISTRIBUTION_OPTIONS,
    CALC_MORPHOLOGY_OPTIONS,
    DEPTH_OPTIONS,
    HEMISPHERE_OPTIONS,
    MASS_DENSITY_OPTIONS,
    MASS_MARGIN_OPTIONS,
    MASS_SHAPE_OPTIONS,
    QUADRANT_OPTIONS,
    SIDE_OPTIONS_2,
    SIDE_OPTIONS_4,
    decode_payload,
    decode_payload_meta,
    encode_payload,
    validate_finding,
)


def _box(x: float, y: float, text: str, score: float = 0.98, source_pass: str = "monitor") -> OcrBox:
    quad = [[x - 20, y - 10], [x + 20, y - 10], [x + 20, y + 10], [x - 20, y + 10]]
    return OcrBox(quad=quad, text=text, score=score, cx=x, cy=y, source_pass=source_pass)


def test_schema_validation_all_types() -> None:
    valid_mass = {
        "type": "mass",
        "side": "Rt",
        "quadrant": ["UOQ", "UIQ"],
        "depth": "middle third",
        "distance": "4.5",
        "size": "1.2",
        "shape": "oval",
        "margin": "spiculated",
        "density": "high density",
    }
    assert validate_finding(valid_mass) == []

    # Mutual exclusion check
    both_loc = dict(valid_mass)
    both_loc["hemisphere"] = "Upper Hemisphere"
    assert any("cannot both" in err for err in validate_finding(both_loc))

    # Missing fields for mass
    bad_mass = {"type": "mass", "side": "Lt"}
    missing = validate_finding(bad_mass)
    assert "Size (cm)" in missing
    assert "Shape" in missing
    assert "Distance (cm)" in missing

    valid_calc = {
        "type": "calc",
        "side": "Lt",
        "hemisphere": "Outer Hemisphere",
        "depth": "anterior third",
        "distance": "2.1",
        "distribution": "grouped",
        "morphology": "fine pleomorphic",
    }
    assert validate_finding(valid_calc) == []

    valid_asym = {
        "type": "asym",
        "side": "Rt",
        "quadrant": ["LOQ"],
        "depth": "posterior third",
        "distance": "5.0",
        "asymType": "focal asymmetry",
    }
    assert validate_finding(valid_asym) == []

    valid_arch = {
        "type": "arch",
        "side": "Lt",
        "quadrant": ["Subareolar"],
        "depth": "anterior third",
        "distance": "1.5",
    }
    assert validate_finding(valid_arch) == []

    encoded = encode_payload([valid_mass, valid_calc, valid_asym, valid_arch])
    decoded = decode_payload(encoded)
    assert decoded is not None and len(decoded) == 4
    assert decoded[0]["quadrant"] == ["UOQ", "UIQ"]
    assert decoded[2]["asymType"] == "focal asymmetry"


def test_contract_with_content_js() -> None:
    root = Path(__file__).resolve().parents[1]
    content_js = (root / "right-pc" / "chrome-extension" / "content.js").read_text(encoding="utf-8")
    for field_suffix in ("-side", "-quadrant", "-hemisphere", "-depth", "-distance", "-size", "-shape", "-margin", "-density", "-distribution", "-morphology", "-type"):
        assert field_suffix in content_js, f"Missing DOM field mapping {field_suffix} in content.js"

    # Verify all option sets are non-empty and match lowercase/capitalized conventions from mammo.html
    assert {v for v, _ in SIDE_OPTIONS_4} == {"Rt", "Lt", "Multiple, Unilateral", "Multiple, Bilateral"}
    assert {v for v, _ in SIDE_OPTIONS_2} == {"Rt", "Lt"}
    assert {v for v, _ in QUADRANT_OPTIONS} == {"UOQ", "UIQ", "LOQ", "LIQ", "Subareolar", "Axillary tail"}
    assert {v for v, _ in HEMISPHERE_OPTIONS} == {"Upper Hemisphere", "Lower Hemisphere", "Outer Hemisphere", "Inner Hemisphere"}
    assert {v for v, _ in DEPTH_OPTIONS} == {"anterior third", "middle third", "posterior third"}
    assert {v for v, _ in MASS_SHAPE_OPTIONS} == {"oval", "round", "irregular"}
    assert {v for v, _ in MASS_MARGIN_OPTIONS} == {"circumscribed", "obscured", "microlobulated", "indistinct", "spiculated"}
    assert {v for v, _ in MASS_DENSITY_OPTIONS} == {"high density", "equal density", "low density", "fat-containing"}
    assert {v for v, _ in CALC_DISTRIBUTION_OPTIONS} == {"grouped", "linear", "segmental", "regional", "diffuse"}
    assert {v for v, _ in CALC_MORPHOLOGY_OPTIONS} == {"amorphous", "coarse heterogeneous", "fine pleomorphic", "fine linear branching", "punctate"}
    assert {v for v, _ in ASYM_TYPE_OPTIONS} == {"asymmetry", "focal asymmetry", "developing asymmetry"}


def test_laterality_4up_and_2up() -> None:
    w, h = 2048.0, 2560.0
    boxes = [
        _box(120, 80, "R-CC"),
        _box(1900, 80, "L-CC"),
        _box(120, 1340, "R-MLO"),
        _box(1900, 1340, "L-MLO"),
    ]
    assert parse_laterality_from_boxes(boxes, 400, 500, w, h).side == "Rt"
    assert parse_laterality_from_boxes(boxes, 1600, 500, w, h).side == "Lt"
    assert parse_laterality_from_boxes(boxes, 400, 1900, w, h).side == "Rt"
    assert parse_laterality_from_boxes(boxes, 1600, 1900, w, h).side == "Lt"

    # Corner single R / L
    corner_boxes = [_box(80, 80, "R"), _box(1960, 80, "L")]
    assert parse_laterality_from_boxes(corner_boxes, 500, 600, w, h).side == "Rt"
    assert parse_laterality_from_boxes(corner_boxes, 1500, 600, w, h).side == "Lt"

    # Fallback on 5MP portrait when OCR finds nothing
    mon = MonitorInfo(index=1, left=-2048, top=0, width=2048, height=2560)
    cfg = load_config()
    assert resolve_zone_fallback(mon, 400, 1200, cfg)[0] == "Rt"
    assert resolve_zone_fallback(mon, 1600, 1200, cfg)[0] == "Lt"


def test_measurement_parsing_and_filtering() -> None:
    w, h = 2048.0, 2560.0
    bare_boxes = [
        _box(350, 1500, "12.4 mm"),
        _box(380, 420, "4,5 cm"),
        _box(1600, 500, "2.5 cm"),  # Contralateral breast
        _box(120, 2400, "Th: 52 mm"),
        _box(120, 2440, "Thick 48 mm"),
        _box(120, 2480, "SID 660 mm"),
        _box(120, 2510, "28 kVp 90 mAs"),
    ]
    # Default require_act=True strictly rejects bare mm/cm numbers without (ACT)
    assert (
        parse_measurements_from_boxes(
            bare_boxes,
            cursor_x=360,
            cursor_y=1520,
            img_w=w,
            img_h=h,
            left_half_side="Rt",
            right_half_side="Lt",
        )
        == []
    )

    # Manual snip mode (require_act=False) still parses bare mm/cm while filtering tech keywords
    cands = parse_measurements_from_boxes(
        bare_boxes,
        cursor_x=360,
        cursor_y=1520,
        img_w=w,
        img_h=h,
        left_half_side="Rt",
        right_half_side="Lt",
        require_act=False,
    )
    vals = [c.value_cm for c in cands]
    assert vals == ["1.2", "4.5"]
    assert cands[0].scope == "viewport"
    assert cands[1].scope == "same_side"

    # SecurView (ACT) requirement + split-box "15.2 mm" + "(ACT)" pairing
    act_boxes = [
        _box(350, 1500, "12 mm(ACT)"),
        _box(380, 420, "45.6 mm (Act.)"),
        _box(390, 460, "18 mmIAct)"),
        _box(390, 500, "1.4 cm (ACT)"),
        _box(350, 1600, "15.2 mm"),
        _box(405, 1600, "(ACT)"),
        _box(120, 2400, "52 mm"),
        _box(1600, 500, "25 mm(ACT)"),
    ]
    act_cands = parse_measurements_from_boxes(
        act_boxes,
        cursor_x=360,
        cursor_y=1520,
        img_w=w,
        img_h=h,
        left_half_side="Rt",
        right_half_side="Lt",
    )
    assert [c.value_cm for c in act_cands] == ["1.2", "1.5", "1.4", "1.8", "4.6"]
    assert all(c.is_act for c in act_cands)

    # Exact Decimal ROUND_HALF_UP mm -> cm conversion
    assert _convert_to_cm("45.5", "mm") == "4.6"
    assert _convert_to_cm("12", "mm") == "1.2"
    assert _convert_to_cm("40", "mm") == "4"
    assert _convert_to_cm("0.5", "mm") is None  # < 0.1 cm out of range

    # Phantom 10mm suppression tests:
    # 1) Blurry monitor-pass "10 mm(Act)" overlapping sharp local-pass "40 mm(Act)" -> only "4"
    ghost_over_real = [
        _box(350, 1500, "10 mm(Act)", score=0.90, source_pass="monitor"),
        _box(355, 1502, "40 mm(Act)", score=0.97, source_pass="local"),
    ]
    res_ghost1 = parse_measurements_from_boxes(
        ghost_over_real, cursor_x=360, cursor_y=1520, img_w=w, img_h=h
    )
    assert [c.value_cm for c in res_ghost1] == ["4"]

    # 2) Blurry monitor-pass "10 mm(Act)" overlapping sharp local-pass bare "10 mm" scale bar -> []
    ghost_over_scale = [
        _box(350, 1500, "10 mm(Act)", score=0.90, source_pass="monitor"),
        _box(352, 1500, "10 mm", score=0.97, source_pass="local"),
    ]
    assert (
        parse_measurements_from_boxes(
            ghost_over_scale, cursor_x=360, cursor_y=1520, img_w=w, img_h=h
        )
        == []
    )

    # 3) Low-confidence, missing-delimiter ("Act" / "Active"), and distant "(ACT)" rejections
    noisy = [
        _box(350, 1500, "10 mm(Act)", score=0.45, source_pass="local"),
        _box(350, 1560, "10 mm Active", score=0.98, source_pass="local"),
        _box(350, 1620, "10 mm Act", score=0.98, source_pass="local"),
        _box(350, 1680, "10 mm", score=0.98, source_pass="local"),
        _box(470, 1680, "(ACT)", score=0.98, source_pass="local"),  # dx = 80px -> too far
    ]
    assert (
        parse_measurements_from_boxes(
            noisy, cursor_x=360, cursor_y=1520, img_w=w, img_h=h
        )
        == []
    )

    # 4) Tight adjacent split-box "15.2 mm" + "(ACT)" (dx = 15px) -> accepted as "1.5"
    tight_split = [
        _box(350, 1600, "15.2 mm", score=0.96, source_pass="local"),
        _box(405, 1600, "(ACT)", score=0.96, source_pass="local"),
    ]
    res_split = parse_measurements_from_boxes(
        tight_split, cursor_x=360, cursor_y=1520, img_w=w, img_h=h
    )
    assert [c.value_cm for c in res_split] == ["1.5"]

    # 5) Bottom / border PACS calibration scale-bar exclusions (phantom 10 mm (Act))
    scale_bar_cases = [
        # Bottom-right PACS scale bar on 5.8MP portrait (2100x2800) & 12MP (4200x2800)
        ([_box(2016, 2600, "10 mm (Act)", score=0.96, source_pass="monitor")], 2100.0, 2800.0),
        ([_box(2016, 2600, "10 mm (Act)", score=0.96, source_pass="monitor")], 4200.0, 2800.0),
        # Bottom-center scale bar on 5MP portrait (2048x2560)
        ([_box(1024, 2440, "10 mm (Act)", score=0.96, source_pass="monitor")], 2048.0, 2560.0),
        # Upper 2x2 quadrant bottom-corner scale bar
        ([_box(960, 1220, "10 mm (Act)", score=0.96, source_pass="viewport")], 2048.0, 2560.0),
        # Split-box bottom scale bar ("10 mm" + "(Act)")
        (
            [
                _box(1970, 2600, "10 mm", score=0.96, source_pass="monitor"),
                _box(2025, 2600, "(Act)", score=0.96, source_pass="monitor"),
            ],
            2100.0,
            2800.0,
        ),
        # Zoomed bottom-corner scale ticks (20 mm / 50 mm)
        (
            [
                _box(2016, 2600, "20 mm (Act)", score=0.96, source_pass="monitor"),
                _box(80, 2600, "50 mm (Act)", score=0.96, source_pass="monitor"),
            ],
            2100.0,
            2800.0,
        ),
    ]
    for boxes, case_w, case_h in scale_bar_cases:
        assert (
            parse_measurements_from_boxes(
                boxes, cursor_x=450, cursor_y=1450, img_w=case_w, img_h=case_h
            )
            == []
        )

    # Real interior lesion measuring 10 mm (Act) must STILL be preserved
    interior_10mm = [_box(450, 1450, "10 mm (Act)", score=0.96, source_pass="local")]
    res_interior = parse_measurements_from_boxes(
        interior_10mm, cursor_x=460, cursor_y=1460, img_w=2100.0, img_h=2800.0
    )
    assert [c.value_cm for c in res_interior] == ["1"]

    # Manual snip mode reading 10 mm (Act) must STILL be preserved
    snip_10mm = [_box(120, 60, "10 mm (Act)", score=0.96, source_pass="snip")]
    res_snip = parse_measurements_from_boxes(
        snip_10mm, cursor_x=120, cursor_y=60, img_w=300.0, img_h=120.0, require_act=False
    )
    assert [c.value_cm for c in res_snip] == ["1"]


@pytest.mark.parametrize("text", ["20mm(ACT)", "7mm(ACT)", "32.5 mm (Act)", "2,7 cm (Act)"])
def test_zoom_scale_uses_position_not_value(text: str) -> None:
    interior = _box(500, 2000, text, source_pass="native")
    boxes = [
        interior,
        _box(500, 2440, text, source_pass="native"),
        _box(1024, 2340, "37 mm (ACT)", source_pass="local"),
        _box(1970, 2370, "14.6 mm"), _box(2025, 2370, "(Act)"),
        _box(470, 2480, "28 mm (Aot)", source_pass="native"),
        _box(470, 2520, "31 mm", source_pass="native"),
    ]
    img = Image.new("RGB", (2048, 2560))
    mon = MonitorInfo(1, 0, 0, *img.size)
    result = ocr_engine._finalize_capture(boxes, img, 500, 2380, mon, DEFAULT_CONFIG, False)
    assert [(m.cx, m.cy) for m in result.measurements] == [(500, 2000)]
    assert result.measurement_boxes == [interior]
    assert ocr_engine._ruler_retry_targets(result, *img.size, 640) == ([], [])
    snip = _box(500, 2440, text, source_pass="snip")
    assert parse_measurements_from_boxes([snip], 500, 2440, *img.size, require_act=False)


def test_zoom_scale_at_upper_row_footer_requires_two_rows() -> None:
    mid = _box(510, 1240, "37 mm (Act)", source_pass="native")
    boxes = [_box(50, 40, "R-CC"), _box(1100, 40, "L-CC"), mid]
    assert [m.value_cm for m in parse_measurements_from_boxes(boxes, 510, 1240, 2048, 2560)] == ["3.7"]
    boxes.append(_box(50, 1320, "R-MLO"))
    assert not parse_measurements_from_boxes(boxes, 510, 1240, 2048, 2560)


def test_hotkey_defaults_and_win32_parser() -> None:
    assert DEFAULT_CONFIG["hotkey"] == "Ctrl+S"
    assert parse_hotkey_win32("Ctrl+S") == (0x4002, 0x53)
    for choice in HOTKEY_CHOICES:
        parsed = parse_hotkey_win32(choice)
        assert parsed is not None, f"Failed to parse hotkey choice {choice}"


def test_end_to_end_synthetic_rapidocr() -> None:
    img = Image.new("RGB", (1400, 1750), (14, 14, 18))
    draw = ImageDraw.Draw(img)
    draw.line([(700, 0), (700, 1750)], fill=(90, 90, 90), width=3)
    draw.line([(0, 875), (1400, 875)], fill=(90, 90, 90), width=3)
    try:
        font_lg = ImageFont.truetype("arial.ttf", 36)
        font_md = ImageFont.truetype("arial.ttf", 28)
    except Exception:
        font_lg = ImageFont.load_default()
        font_md = ImageFont.load_default()

    draw.text((40, 35), "R-CC", fill=(245, 245, 245), font=font_lg)
    draw.text((200, 35), "PID: 0291880", fill=(220, 220, 220), font=font_md)
    draw.text((40, 80), "DOB: 1969-08-29", fill=(200, 200, 200), font=font_md)
    draw.text((280, 380), "12 mm(Act)", fill=(255, 255, 255), font=font_md)
    draw.text((40, 810), "52 mm  29 kVp", fill=(210, 210, 210), font=font_md)
    draw.text((40, 910), "R-MLO", fill=(245, 245, 245), font=font_lg)
    draw.text((220, 910), "Study: 2026/12/01", fill=(230, 230, 230), font=font_md)
    draw.text((310, 1300), "48 mm(Act)", fill=(255, 255, 255), font=font_md)
    draw.text((1220, 35), "L-CC", fill=(245, 245, 245), font=font_lg)
    draw.text((880, 35), "2024/11/10", fill=(210, 210, 210), font=font_md)
    draw.text((920, 420), "25 mm(Act)", fill=(255, 255, 255), font=font_md)

    mon = MonitorInfo(index=1, left=0, top=0, width=1400, height=1750)
    cfg = load_config()
    engine = OcrEngine.get_instance()

    res = analyze_image_2pass(img, 330.0, 1320.0, mon, cfg, engine=engine)
    vals = [m.value_cm for m in res.measurements]
    assert res.ocr_mode.startswith("detect_once")
    assert res.elapsed_ms > 0
    assert res.side == "Rt"
    assert "4.8" in vals
    assert "1.2" in vals
    assert "5.2" not in vals
    assert "2.5" not in vals
    assert res.study_date == "2026-12-01"
    assert "0291880" in res.pid_candidates


def _make_5mp_4up_screen() -> Image.Image:
    """2048x2560 portrait 4-up with small overlay text: view tag, PID, date at each viewport top."""
    w, h = 2048, 2560
    img = Image.new("RGB", (w, h), (8, 8, 10))
    draw = ImageDraw.Draw(img)
    draw.line([(w // 2, 0), (w // 2, h)], fill=(90, 90, 90), width=3)
    draw.line([(0, h // 2), (w, h // 2)], fill=(90, 90, 90), width=3)
    try:
        font = ImageFont.truetype("arial.ttf", 17)
        font_tag = ImageFont.truetype("arialbd.ttf", 26)
    except Exception:
        font = font_tag = ImageFont.load_default()

    views = {(0, 0): "R-CC", (1, 0): "L-CC", (0, 1): "R-MLO", (1, 1): "L-MLO"}
    for (ix, iy), tag in views.items():
        x0, y0 = ix * w // 2, iy * h // 2
        x1, y1 = x0 + w // 2, y0 + h // 2
        for i, line in enumerate(["PID: 0291880", "DOB: 1969-08-29", "Study: 2026/12/01"]):
            draw.text((x0 + 14, y0 + 12 + i * 22), line, fill=(225, 225, 225), font=font)
        draw.text((x0 + (x1 - x0) // 2 - 40, y0 + 14), tag, fill=(245, 245, 245), font=font_tag)
        draw.text((x0 + 14, y1 - 56), "Thick: 52 mm  29 kVp", fill=(210, 210, 210), font=font)
        # Scale labels change independently as each view is zoomed.
        tick = (17, 10, 20, 27)[2 * iy + ix]
        draw.text((x0 + (x1 - x0) // 2 - 40, y1 - 40), f"{tick} mm (Act)", fill=(200, 200, 200), font=font)

    draw.text((770, 1890), "48 mm (Act)", fill=(255, 255, 255), font=font)  # R-MLO
    draw.text((420, 700), "12 mm (Act)", fill=(255, 255, 255), font=font)  # R-CC
    draw.text((1460, 640), "25 mm (Act)", fill=(255, 255, 255), font=font)  # L-CC
    return img


def test_detect_once_5mp_small_text_reads_header_and_rulers() -> None:
    img = _make_5mp_4up_screen()
    mon = MonitorInfo(index=1, left=0, top=0, width=2048, height=2560)
    cfg = load_config()
    engine = OcrEngine.get_instance()

    res = analyze_image_2pass(img, 800.0, 1890.0, mon, cfg, engine=engine)
    vals = [m.value_cm for m in res.measurements]
    assert res.side == "Rt" and "R-MLO" in res.side_source
    # Exclude contralateral L-CC, both zoom-dependent scales and compression thickness.
    assert set(vals) == {"4.8", "1.2"}
    assert res.study_date == "2026-12-01"
    assert res.pid_candidates[:1] == ["0291880"]
    # Ruler found in the cursor viewport -> no local retry, single detection pass only
    assert res.ocr_mode == "detect_once"
    assert res.all_boxes and all(b.source_pass == "native" for b in res.all_boxes)

    res_l = analyze_image_2pass(img, 1500.0, 650.0, mon, cfg, engine=engine)
    assert res_l.side == "Lt"
    assert [m.value_cm for m in res_l.measurements] == ["2.5"]


def test_array_input_matches_pil_input() -> None:
    """analyze_at_cursor now passes the grabbed RGB array straight in; results must not change."""
    img = _make_5mp_4up_screen()
    arr = np.asarray(img).copy()
    mon = MonitorInfo(index=1, left=0, top=0, width=2048, height=2560)
    cfg = load_config()
    engine = OcrEngine.get_instance()

    res_pil = analyze_image_2pass(img, 800.0, 1890.0, mon, cfg, engine=engine, include_preview=True)
    res_arr = analyze_image_2pass(arr, 800.0, 1890.0, mon, cfg, engine=engine, include_preview=True)
    assert [b.text for b in res_arr.all_boxes] == [b.text for b in res_pil.all_boxes]
    assert [m.value_cm for m in res_arr.measurements] == [m.value_cm for m in res_pil.measurements]
    assert (res_arr.side, res_arr.study_date) == (res_pil.side, res_pil.study_date)
    assert res_arr.preview_image is not None and res_arr.preview_image.size == res_pil.preview_image.size


def test_grab_rgb_converts_bgra_to_rgb(monkeypatch: pytest.MonkeyPatch) -> None:
    """mss returns BGRA; _grab_rgb must hand OCR a contiguous RGB array with the right channel order."""
    w, h = 3, 2
    bgra = np.zeros((h, w, 4), dtype=np.uint8)
    bgra[..., 0], bgra[..., 1], bgra[..., 2], bgra[..., 3] = 10, 20, 30, 255  # B, G, R, X

    class _Shot:
        width, height = w, h
        raw = bytearray(bgra.tobytes())

    class _Sct:
        def __enter__(self) -> "_Sct":
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def grab(self, region: dict[str, int]) -> _Shot:
            return _Shot()

    monkeypatch.setattr(ocr_engine.mss, "mss", _Sct)
    out = ocr_engine._grab_rgb({"left": 0, "top": 0, "width": w, "height": h})
    assert out.shape == (h, w, 3) and out.dtype == np.uint8 and out.flags["C_CONTIGUOUS"]
    assert out[0, 0].tolist() == [30, 20, 10]
    assert ocr_engine._grab_pil({"left": 0, "top": 0, "width": w, "height": h}).getpixel((0, 0)) == (30, 20, 10)


def test_openvino_backend_engages_when_installed() -> None:
    """With OpenVINO installed the engine must use it, not silently fall back to ONNX Runtime.

    Regression: on AVX-512 BF16 / AMX CPUs (Xeon, Ryzen 9000) OpenVINO defaulted to bf16, the
    rec output drifted ~0.03 from ORT and the match check refused the ~3x faster backend.
    """
    pytest.importorskip("openvino")
    if os.environ.get("MAMMO_OCR_BACKEND", "").strip().lower() == "onnxruntime":
        pytest.skip("ONNX Runtime forced by MAMMO_OCR_BACKEND")
    assert OcrEngine.get_instance().backend == "openvino"


def test_pid_candidates_prefer_cursor_viewport() -> None:
    """Two chart numbers on screen: the cursor viewport's comes first, the other stays a candidate."""
    w, h = 2048, 2560
    img = Image.new("RGB", (w, h), (8, 8, 10))
    draw = ImageDraw.Draw(img)
    font = ImageFont.truetype("arial.ttf", 17)
    font_id = ImageFont.truetype("arial.ttf", 22)
    draw.text((40, 40), "PID: 1111111", fill=(225, 225, 225), font=font_id)  # upper-left viewport
    draw.text((1760, 2500), "PID: 2222222", fill=(225, 225, 225), font=font_id)  # lower-right
    draw.text((420, 700), "12 mm (Act)", fill=(255, 255, 255), font=font)
    draw.text((1460, 2000), "25 mm (Act)", fill=(255, 255, 255), font=font)
    mon = MonitorInfo(index=1, left=0, top=0, width=w, height=h)
    cfg = load_config()
    engine = OcrEngine.get_instance()

    res_ul = analyze_image_2pass(img, 450.0, 705.0, mon, cfg, engine=engine)
    assert res_ul.pid_candidates == ["1111111", "2222222"]
    res_lr = analyze_image_2pass(img, 1500.0, 2005.0, mon, cfg, engine=engine)
    assert res_lr.pid_candidates == ["2222222", "1111111"]
    # No PID in the cursor viewport: the one elsewhere on screen is still offered first
    res_ll = analyze_image_2pass(img, 450.0, 2005.0, mon, cfg, engine=engine)
    assert res_ll.pid_candidates == ["1111111", "2222222"]


def test_pid_anywhere_on_screen_is_used() -> None:
    """The PACS shows one patient at a time, so a PID in another column or row still counts."""
    img = np.zeros((2560, 2048, 3), dtype=np.uint8)
    mon = MonitorInfo(1, 0, 0, 2048, 2560)
    boxes = [_box(1200, 40, "MRN: 2222222"), _box(300, 40, "R-CC"), _box(1300, 1400, "L-MLO")]
    res = ocr_engine._finalize_capture(boxes, img, 400, 2000, mon, DEFAULT_CONFIG, False)
    assert res.pid_candidates == ["2222222"]


def test_plain_id_is_preserved_next_to_qualified_ids():
    boxes = [
        _box(50, 50, "Study ID: 7654321"),
        _box(50, 90, "ID: 0291880"),
        _box(50, 130, "9876543"),
    ]
    img = np.zeros((480, 640, 3), dtype=np.uint8)
    mon = MonitorInfo(1, 0, 0, 640, 480)
    res = ocr_engine._finalize_capture(boxes, img, 100, 100, mon, DEFAULT_CONFIG, False)
    assert res.pid_candidates == ["0291880"]
    assert parse_pid_candidates_from_boxes([_box(50, 50, "Study ID: 7654321 | ID: 0291880")]) == ["0291880"]


@pytest.mark.parametrize("label", ["Study ID", "Operator ID", "Station ID", "Device ID", "Series ID", "Accession ID"])
def test_other_ids_do_not_hide_bare_pid(label):
    boxes = [_box(100, 100, "0291880"), _box(1200, 50, f"{label}: 7654321")]
    img = np.zeros((2560, 2048, 3), dtype=np.uint8)
    mon = MonitorInfo(1, 0, 0, 2048, 2560)
    res = ocr_engine._finalize_capture(boxes, img, 400, 200, mon, DEFAULT_CONFIG, False)
    assert res.pid_candidates == ["0291880"]


def test_pid_candidate_ranking_is_order_independent() -> None:
    w, h = 2048.0, 2560.0
    boxes = [
        _box(1800, 2500, "PID: 2222222"),
        _box(1100, 40, "PID: 3333333"),
        _box(60, 1400, "PID: 4444444"),
        _box(60, 40, "PID: 1111111"),
        _box(60, 80, "9876543"),
    ]
    expected = ["1111111", "4444444", "3333333", "2222222", "9876543"]
    assert parse_pid_candidates_from_boxes(boxes, 400, 600, w, h) == expected
    assert parse_pid_candidates_from_boxes(list(reversed(boxes)), 400, 600, w, h) == expected


@pytest.mark.parametrize(("size", "gray"), [(10, 215), (10, 150), (9, 150), (8, 215), (11, 100)])
def test_detect_once_recovers_small_dim_ruler_near_cursor(size: int, gray: int) -> None:
    """Rulers too small/dim for the downscaled detector are recovered by the local retry."""
    w, h = 2048, 2560
    img = Image.new("RGB", (w, h), (8, 8, 10))
    ImageDraw.Draw(img).text(
        (770, 700), "48 mm (Act)", fill=(gray, gray, gray), font=ImageFont.truetype("arial.ttf", size)
    )
    mon = MonitorInfo(index=1, left=0, top=0, width=w, height=h)
    cfg = load_config()
    res = analyze_image_2pass(img, 800.0, 700.0, mon, cfg, engine=OcrEngine.get_instance())
    assert [m.value_cm for m in res.measurements] == ["4.8"]


@pytest.mark.parametrize("second_line", ["R-CC", "12 mm (Act)"])
def test_retry_recovers_misread_act_beside_another_line(second_line: str) -> None:
    # The downscaled detector can place the box correctly but read "48 mm (Aot)".
    img = Image.new("RGB", (2048, 2560), (8, 8, 10))
    draw = ImageDraw.Draw(img)
    small = ImageFont.truetype("arial.ttf", 9)
    large = ImageFont.truetype("arial.ttf", 22)
    draw.text((40, 40), "PID: 0291880", fill=(150, 150, 150), font=small)
    draw.text((1100, 40), "PID: 2222222", fill=(240, 240, 240), font=large)
    draw.text((770, 700), "48 mm (Act)", fill=(150, 150, 150), font=small)
    draw.text((750, 740), second_line, fill=(240, 240, 240), font=large)
    mon = MonitorInfo(1, 0, 0, *img.size)
    result = analyze_image_2pass(img, 800, 700, mon, DEFAULT_CONFIG)
    expected = ["4.8"] if second_line == "R-CC" else ["4.8", "1.2"]
    assert [m.value_cm for m in result.measurements] == expected


@pytest.mark.parametrize("tag", ["Aot", "4ct", "Hct", "Aci"])
def test_retry_targets_only_unresolved_rulers_near_cursor(monkeypatch: pytest.MonkeyPatch, tag: str) -> None:
    boxes = [
        _box(800, 700, f"48 mm ({tag})", source_pass="native"),
        _box(800, 740, "12 mm (Act)", source_pass="native"),
        _box(800, 790, "Thick: 52 mm", source_pass="native"),
        _box(140, 100, "30 mm", source_pass="native"),
        _box(1080, 700, "25 mm", source_pass="native"),
        _box(800, 850, "25 mm", source_pass="native"),
    ]
    monkeypatch.setattr(ocr_engine, "_ocr_detect_once", lambda *args: boxes)
    calls = []

    def retry(full, x, y, config, engine, known):
        calls.append(known)
        return [_box(800, 700, "48 mm (Act)", source_pass="local")]

    monkeypatch.setattr(ocr_engine, "_ocr_local_retry", retry)
    img = np.zeros((2560, 2048, 3), dtype=np.uint8)
    mon = MonitorInfo(1, 0, 0, 2048, 2560)
    result = analyze_image_2pass(img, 800, 700, mon, DEFAULT_CONFIG)
    assert calls == [boxes[1:-1]]
    assert [m.value_cm for m in result.measurements] == ["4.8", "1.2"]
    boxes.pop(0)
    result = analyze_image_2pass(img, 800, 700, mon, DEFAULT_CONFIG)
    assert result.ocr_mode == "detect_once"
    assert len(calls) == 1


def test_missing_tag_uses_extended_line_only(monkeypatch):
    img = Image.new("RGB", (2048, 2560), "black")
    draw = ImageDraw.Draw(img)
    draw.text((770, 700), "48 mm (Act)", font=ImageFont.truetype("arial.ttf", 20), fill="white")
    bare = OcrBox([[767, 700], [834, 700], [834, 724], [767, 724]], "48 mm", .98, 800, 712, "native")
    boxes = [bare, _box(800, 760, "12 mm (Act)", source_pass="native")]
    for i, suffix in enumerate(["(CC)", "(MLO)", "(Pixel)", "(Mag 1.5x)"]):
        boxes.append(_box(800, 820 + i * 40, "25 mm " + suffix, source_pass="native"))
    monkeypatch.setattr(ocr_engine, "_ocr_detect_once", lambda *args: boxes)
    res = analyze_image_2pass(img, 800, 700, MonitorInfo(1, 0, 0, *img.size), DEFAULT_CONFIG)
    assert res.ocr_mode == "detect_once+line_reread"
    assert [m.value_cm for m in res.measurements] == ["4.8", "1.2"]

    # A rejected reread still cost time, and a changed value must not be accepted.
    monkeypatch.setattr(OcrEngine, "recognize_crops", lambda self, crops: [("49 mm (Act)", .99)])
    res = analyze_image_2pass(img, 800, 700, MonitorInfo(1, 0, 0, *img.size), DEFAULT_CONFIG)
    assert res.ocr_mode == "detect_once+line_reread"
    assert [m.value_cm for m in res.measurements] == ["1.2"]


def test_retry_rereads_both_parts_of_split_act(monkeypatch: pytest.MonkeyPatch) -> None:
    boxes = [
        _box(800, 700, "48 mm", source_pass="native"),
        _box(855, 700, "(Aot)", score=0.6, source_pass="native"),
        _box(800, 740, "12 mm (Act)", source_pass="native"),
    ]
    monkeypatch.setattr(ocr_engine, "_ocr_detect_once", lambda *args: boxes)

    def retry(full, x, y, config, engine, known):
        assert known == [boxes[2]]
        return [_box(800, 700, "48 mm", source_pass="local"),
                _box(855, 700, "(Act)", source_pass="local")]

    monkeypatch.setattr(ocr_engine, "_ocr_local_retry", retry)
    img = np.zeros((2560, 2048, 3), dtype=np.uint8)
    result = analyze_image_2pass(img, 800, 700, MonitorInfo(1, 0, 0, 2048, 2560), DEFAULT_CONFIG)
    assert [m.value_cm for m in result.measurements] == ["4.8", "1.2"]


def test_local_retry_skips_text_the_main_pass_already_read() -> None:
    """The no-ruler retry only recognises lines the main pass missed (keeps the retry cheap)."""
    import numpy as np

    w, h = 2048, 2560
    img = Image.new("RGB", (w, h), (8, 8, 10))
    ImageDraw.Draw(img).text(
        (770, 700), "PID: 0291880", fill=(225, 225, 225), font=ImageFont.truetype("arial.ttf", 22)
    )
    full = np.asarray(img)
    cfg = load_config()
    engine = OcrEngine.get_instance()

    main_boxes = _ocr_detect_once(full, engine, int(cfg["det_max_dim"]))
    assert any("0291880" in b.text for b in main_boxes)
    assert _ocr_local_retry(full, 800.0, 700.0, cfg, engine, main_boxes) == []
    fresh = _ocr_local_retry(full, 800.0, 700.0, cfg, engine, [])
    assert any("0291880" in b.text and b.source_pass == "local" for b in fresh)


def test_fast_det_preprocess_matches_rapidocr() -> None:
    """The cv2 blob det normalisation must be numerically identical to RapidOCR's own."""
    import numpy as np
    from rapidocr_onnxruntime.ch_ppocr_det.utils import DetPreProcess

    det = OcrEngine.get_instance()._stage(OcrEngine.get_instance()._ocr, "text_det", "text_detector")
    img = np.random.default_rng(3).integers(0, 256, (1600, 1280, 3), dtype=np.uint8)
    ours = det.get_preprocess(1600)(img)
    ref = DetPreProcess(det.limit_side_len, det.limit_type, det.mean, det.std)(img)
    assert ours.shape == ref.shape and ours.dtype == np.float32
    assert np.allclose(ours, ref, atol=1e-5)


def test_default_config_has_only_detect_once_settings(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "missing.json")
    assert "ocr_mode" not in cfg and "pid_layout" not in cfg
    assert cfg["det_max_dim"] == 1600
    assert cfg["retry_crop_size"] == 640 and cfg["retry_upscale"] == 1.5


def test_study_date_and_pid_parsing() -> None:
    w, h = 2048.0, 2560.0
    boxes = [
        _box(120, 80, "DOB: 1969/08/29"),
        _box(120, 120, "PID: 0291880"),
        _box(120, 160, "2024/06/15"),
        _box(220, 1400, "Study 01-Dec-2026"),
        _box(1800, 120, "20251103"),
    ]
    d, _ = parse_study_date_from_boxes(boxes, 300, 1500, w, h)
    assert d == "2026-12-01"

    # Compact YYYYMMDD + named month MDY
    d2, _ = parse_study_date_from_boxes(
        [_box(200, 200, "20261125"), _box(200, 240, "Birth: 19801212")],
        200, 200, w, h,
    )
    assert d2 == "2026-11-25"

    pids = parse_pid_candidates_from_boxes(
        [
            _box(100, 100, "20261201"),
            _box(100, 120, "Acc No: 88123456"),
            _box(100, 140, "Patient ID: 0291880"),
            _box(100, 160, "病例號: 1234567"),
            _box(100, 180, "DOB: 19690829"),
        ]
    )
    assert pids == ["0291880", "1234567"]
    assert "88123456" not in pids

    encoded = encode_payload(
        [{"type": "arch", "side": "Rt", "quadrant": ["UOQ"], "depth": "middle third", "distance": "3.0"}],
        study_date="2026-12-01",
        pid_candidates=["0291880"],
    )
    meta = decode_payload_meta(encoded)
    assert meta is not None
    assert meta["studyDate"] == "2026-12-01"
    assert meta["pidCandidates"] == ["0291880"]
    assert meta["id"]


def test_extension_mv3_structure() -> None:
    ext_dir = Path(__file__).resolve().parents[1] / "right-pc" / "chrome-extension"
    manifest = json.loads((ext_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == 3
    for perm in ("clipboardRead", "offscreen", "tabs", "alarms"):
        assert perm in manifest["permissions"]
    assert manifest["background"]["service_worker"] == "background.js"

    cs = manifest["content_scripts"][0]
    assert cs.get("all_frames") is True
    for pat in cs["matches"]:
        assert ":*" not in pat, f"Illegal port wildcard in manifest match pattern: {pat}"

    bg = (ext_dir / "background.js").read_text(encoding="utf-8")
    assert ":*" not in bg, "Illegal port wildcard in background.js MAMMO_URL_PATTERNS"
    off_html = (ext_dir / "offscreen.html").read_text(encoding="utf-8")
    off_js = (ext_dir / "offscreen.js").read_text(encoding="utf-8")
    content_js = (ext_dir / "content.js").read_text(encoding="utf-8")

    assert "offscreen.js" in off_html
    for token in (
        "CLIPBOARD_PAYLOAD",
        "GET_PAGE_INFO",
        "AUTO_APPLY_PAYLOAD",
        "PENDING_CONFIRM_PAYLOAD",
        "CLEAR_PENDING_CONFIRM",
        "CONFIRM_PENDING_APPLIED",
        "MANUAL_READ_CLIPBOARD",
        "mammo-tab",
    ):
        assert token in bg, f"{token} missing in background.js"
    assert "CLIPBOARD_PAYLOAD" in off_js and "READ_CLIPBOARD_NOW" in off_js
    assert "pid_mismatch" in bg and "pidCheckEnabled" in bg and "setBadgeText" in bg and "DISMISS_PENDING_CONFIRM" in bg
    assert (
        "GET_PAGE_INFO" in content_js
        and "PENDING_CONFIRM_PAYLOAD" in content_js
        and "examDate" in content_js
        and "mh-pid-check" in content_js
        and "mh-pid-status" in content_js
        and "mh-mismatch-banner" in content_js
        and "ensureDock" in content_js
        and "pid_mismatch" in content_js
    )



def test_every_program_reports_the_version_file() -> None:
    """VERSION is the single release number: each program's own constant must match it."""
    import re

    root = Path(__file__).resolve().parents[1]
    version = (root / "VERSION").read_text(encoding="utf-8").strip()
    assert re.fullmatch(r"\d+\.\d+\.\d+", version)

    from workstation import __version__

    assert __version__ == version
    manifest = json.loads((root / "right-pc" / "chrome-extension" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == version
    for rel in ("right-pc/installer/installer.py", "right-pc/bridge/mammo_bridge_server.py"):
        text = (root / rel).read_text(encoding="utf-8")
        assert f'APP_VERSION = "{version}"' in text, rel


@pytest.mark.parametrize("x", [100, 512, 760, 1300, 1536, 1900])
@pytest.mark.parametrize("y", [2260, 2350, 2540])
def test_scale_label_anywhere_in_footer_band_is_ignored(x: int, y: int) -> None:
    """The zoom scale is always at the bottom of the screen, whatever its x position."""
    lesion = _box(500, 1500, "39 mm (Act)", source_pass="native")
    scale = _box(x, y, "48 mm (Act)", source_pass="native")
    found = parse_measurements_from_boxes([lesion, scale], 500, 1500, 2048, 2560)
    assert [m.value_cm for m in found] == ["3.9"]


def test_two_up_column_is_one_viewport() -> None:
    """In 2-up the whole column is the cursor's image; in 4-up only the quadrant is."""
    upper = _box(500, 600, "39 mm (Act)", source_pass="native")
    lower = _box(500, 1800, "12 mm (Act)", source_pass="native")
    img = np.zeros((2560, 2048, 3), dtype=np.uint8)
    mon = MonitorInfo(1, 0, 0, 2048, 2560)
    two_up = [_box(300, 40, "R-MLO"), _box(1300, 40, "L-MLO"), upper, lower]
    res = ocr_engine._finalize_capture(two_up, img, 500, 600, mon, DEFAULT_CONFIG, False)
    assert {(m.value_cm, m.scope) for m in res.measurements} == {("3.9", "viewport"), ("1.2", "viewport")}

    four_up = two_up + [_box(300, 1320, "R-CC")]
    res = ocr_engine._finalize_capture(four_up, img, 500, 600, mon, DEFAULT_CONFIG, False)
    assert {(m.value_cm, m.scope) for m in res.measurements} == {("3.9", "viewport"), ("1.2", "same_side")}

    # 4-up whose upper-left tag was missed: only the lower tag is left, keep the quadrant
    missed_upper = [_box(300, 1320, "R-CC"), _box(1300, 40, "L-MLO"), _box(1300, 1320, "L-CC"), upper, lower]
    res = ocr_engine._finalize_capture(missed_upper, img, 500, 600, mon, DEFAULT_CONFIG, False)
    assert {(m.value_cm, m.scope) for m in res.measurements} == {("3.9", "viewport"), ("1.2", "same_side")}

    # No view tag in the column: the layout is unknown, keep the quadrant
    res = ocr_engine._finalize_capture([upper, lower], img, 500, 600, mon, DEFAULT_CONFIG, False)
    assert {(m.value_cm, m.scope) for m in res.measurements} == {("3.9", "viewport"), ("1.2", "same_side")}


def test_grab_is_separate_from_analysis(monkeypatch: pytest.MonkeyPatch) -> None:
    """The popup grabs the screen first and analyses that grab later, after it is drawn."""
    img = np.zeros((1750, 1400, 3), dtype=np.uint8)
    mon = MonitorInfo(2, -1400, 0, 1400, 1750)
    monkeypatch.setattr(ocr_engine, "get_monitors", lambda: [mon])
    monkeypatch.setattr(ocr_engine, "_grab_rgb", lambda region: img)
    grab = ocr_engine.grab_monitor_at(-1000, 300)
    assert (grab.monitor, grab.cursor_x, grab.cursor_y) == (mon, 400.0, 300.0)
    assert grab.image is img
    res = ocr_engine.analyze_grab(grab, load_config())
    assert res.error is None and res.monitor_info == mon
