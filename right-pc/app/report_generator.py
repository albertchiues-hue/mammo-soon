"""BI-RADS text report generator and validation matching live mammo.html."""

from __future__ import annotations

import re
from typing import Any

from workstation.schema import FINDING_TYPE_LABELS, validate_finding

IMAGED_BREASTS = {"B": "bilateral breasts", "R": "right breast", "L": "left breast"}
# BI-RADS v2025 wording. density_line() gives the one-breast form.
DENSITIES_2025 = {
    "A": "The breasts are almost entirely fatty.",
    "B": "There are scattered areas of fibroglandular density.",
    "C": "The breasts are heterogeneously dense, which may obscure small masses.",
    "D": "The breasts are extremely dense, which lowers the sensitivity of mammography.",
}
# Reports written before the v2025 wording carry the second label.
DENSITY_LABELS = ("> Breast density:", "> Breast composition categories:")
# RIS injection later replaces everything from these two lines down with the formal report.
BENIGN_LINES = (
    "> No evident mass lesion, suspicious calcification, architectural distortion are identified.",
    "> Small lymph nodes in the bilateral axilla, benign finding is considered.",
)
FFDM = "Full-Field Digital Mammography"
DBT = "digital breast tomosynthesis (3D)"


def exam_protocol(order_name: str) -> tuple[str, str]:
    name = (order_name or "").strip()
    if "自費" in name:
        return "Mammography", f"{FFDM} + {DBT}"
    if "高風險" in name:
        return "Screening mammography", f"conventional 2D + {DBT} + synthesized 2D (s2D)"
    if any(term in name for term in ("乳房攝影", "巡迴車", "乳篩", "乳癌篩檢")):
        return "Screening mammography", FFDM
    if name.casefold() == "mammography":
        return "Diagnostic mammography", ""
    return "Mammography", ""


def _header_top(order_name, side, comparison):
    title, technique = exam_protocol(order_name)
    lines = []
    if side in IMAGED_BREASTS:
        lines.extend([f"{title} of {IMAGED_BREASTS[side]} on both craniocaudal and mediolateral "
                      "oblique views was performed smoothly. It reveals:", ""])
    if technique:
        lines.append("> technique: " + technique)
    if comparison.strip():
        lines.append(comparison.strip())
    return lines


def report_header(order_name, side, comparison, density, mastectomy=()):
    lines = _header_top(order_name, side, comparison)
    # Unilateral imaging alone is not evidence of previous surgery.
    if (side, mastectomy) in (("L", ("R",)), ("R", ("L",))):
        removed = "right" if side == "L" else "left"
        lines.append(f"> S/p {removed} mastectomy, which is not included in the current study.")
    lines.append(density_line(side, density))
    return "\n".join(lines)


def density_line(side: str, density: str = "C") -> str:
    """Plural unless exactly one breast was imaged; the UI selectors pass a lower-case letter."""
    density = density.upper()
    text = DENSITIES_2025[density]
    if side in ("L", "R"):
        text = text.replace("The breasts are", "The breast is")
    return f"> Breast density: {density} - {text}"


def replace_density_in_report(text: str, side: str, density: str) -> str | None:
    """Rewrite only the density line of an edited report; None when it has no such line.

    The report's own opening sentence decides between one and both breasts, because a restored or
    edited report may not match the side chosen on screen.
    """
    opening = re.search(r"\bof (?:the )?(bilateral|right|left) breasts? on both craniocaudal", text, re.I)
    if opening:
        side = opening.group(1)[0].upper()
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if line.startswith(DENSITY_LABELS):
            lines[i] = density_line(side, density)
            return "\n".join(lines)
    return None


def staged_report(order_name: str, side: str, comparison: str) -> str:
    """The whole text the assistant temp-saves in a blank RIS Exam, for the physician to replace.

    exam_protocol gives an unknown order the plain title, so a missing name must stop here.
    """
    if not (order_name or "").strip() or side not in IMAGED_BREASTS or not comparison.strip():
        raise ValueError("缺少醫囑名稱、攝影側別或比較段。")
    return "\n".join([*_header_top(order_name, side, comparison), density_line(side), *BENIGN_LINES])


def comparison_from_report(text: str) -> str:
    """The comparison paragraph exactly as it stands in the final report text."""
    lines = (text or "").replace("\r\n", "\n").split("\n")
    for i, line in enumerate(lines):
        if line.startswith("> Comparison"):
            block = [line]
            for follow in lines[i + 1:]:
                if not re.match(r">\s{2,}\S", follow):
                    break
                block.append(follow)
            return "\n".join(block)
    return ""


def replace_comparison_in_report(text: str, comparison: str) -> str:
    """Replace or insert only the comparison block without touching findings or grading."""
    if not (text or "").strip():
        return text
    lines = text.replace("\r\n", "\n").split("\n")
    new_lines = comparison.strip().split("\n") if comparison.strip() else []
    for i, line in enumerate(lines):
        if line.startswith("> Comparison"):
            end = i + 1
            while end < len(lines) and re.match(r">\s{2,}\S", lines[end]):
                end += 1
            lines[i:end] = new_lines
            return "\n".join(lines)
    if not new_lines:
        return text
    for i, line in enumerate(lines):
        if line.startswith(DENSITY_LABELS):
            lines[i:i] = new_lines
            return "\n".join(lines)
    for i, line in enumerate(lines):
        if line.startswith(">"):
            lines[i:i] = new_lines
            return "\n".join(lines)
    return "\n".join(new_lines + lines)


def screening_report(side: str, benign: str, comparison: str = "", *,
                     order_name="", density="c", mastectomy=()) -> str:
    """Right-PC draft for a confirmed exam without workstation findings."""
    if side not in IMAGED_BREASTS:
        return ""
    lines = [report_header(order_name, side, comparison, density, mastectomy)]
    category = "2 - Benign" if benign.strip() else "1 - Negative"
    if benign.strip():
        lines.append(benign.strip())
    lines.extend([
        "> No suspicious mass lesion, calcification, asymmetry and architectural distortion "
        f"are found in the {IMAGED_BREASTS[side]}.",
        "> No enlarged lymph nodes in the axilla.",
        "",
        "Conclusion:",
        f"> ACR BI-RADS Category {category}. Suggest regular follow up.",
    ])
    return "\n".join(lines)


ASSOCIATED_ITEM5_DETAILS: list[tuple[str, str]] = [
    ("skin retraction", "Skin retraction"),
    ("nipple retraction", "Nipple retraction"),
    ("skin thickening", "Skin thickening"),
]

ASSOCIATED_ITEM_LABELS: list[tuple[int, str, bool]] = [
    (5, "5. Thickening or retraction of the skin and/or nipple", True),
    (6, "6. Dense or enlarged axillary LNs", True),
    (7, "7. Dilated lactiferous ducts", True),
    (8, "8. Diffuse thickening of the skin and increased density", True),
    (9, "9. Others", False),
]

_QUADRANT_MAP: dict[str, str] = {
    "UOQ": "upper outer quadrant",
    "UIQ": "upper inner quadrant",
    "LOQ": "lower outer quadrant",
    "LIQ": "lower inner quadrant",
    "Subareolar": "subareolar region",
    "Axillary tail": "axillary tail",
}

_CARD_TYPE_LABELS: dict[str, str] = {
    "mass": "Mass",
    "calc": "Calcifications",
    "asym": "Asymmetry",
    "arch": "Architectural Distortion",
}


def _cap_first(text: str) -> str:
    if not text:
        return ""
    return text[0].upper() + text[1:]


def _format_quadrants(quads: Any) -> str:
    if not quads:
        return ""
    items = quads if isinstance(quads, list) else [quads]
    return " and ".join(_QUADRANT_MAP.get(q, str(q).lower()) for q in items if q)


def _format_side(side: str | None) -> str:
    if side == "Rt":
        return "right"
    if side == "Lt":
        return "left"
    return side.lower() if side else ""


def _side_to_breast(side: str | None) -> str:
    if side == "Rt":
        return "right breast"
    if side == "Lt":
        return "left breast"
    if side and "Bilateral" in side:
        return "bilateral breasts"
    return ""


def _build_location_str(
    quadrants: Any,
    hemisphere: str | None,
    depth: str | None,
    distance: Any,
) -> str:
    parts: list[str] = []
    q_str = _format_quadrants(quadrants)
    if q_str:
        parts.append("in the " + q_str)
    elif hemisphere:
        parts.append("in the " + str(hemisphere).lower())
    if depth:
        parts.append("at the " + str(depth))
    dist = str(distance or "").strip()
    if dist:
        parts.append(f"approximately {dist} cm from the nipple")
    return ", ".join(parts)


def _build_rec_location_str(
    side: str | None,
    quadrants: Any,
    hemisphere: str | None,
) -> str:
    parts: list[str] = []
    if quadrants:
        q_list = [str(q) for q in (quadrants if isinstance(quadrants, list) else [quadrants]) if q]
        if q_list:
            parts.append("/".join(q_list))
    elif hemisphere:
        parts.append(str(hemisphere).lower())
    breast = _side_to_breast(side)
    if breast:
        parts.append(breast)
    return (" of " + " of ".join(parts)) if parts else ""


def build_form_data(
    findings: list[dict[str, Any]],
    assoc_data: dict[str, Any],
    birth_date: str = "",
    exam_date: str = "",
    category: str = "0",
) -> dict[str, Any]:
    """Assemble the exact formData payload compatible with mammo.html and ODT filling."""
    data: dict[str, Any] = {
        "findings": list(findings),
        "item5-enabled": bool(assoc_data.get("item5-enabled")),
        "item5-side": assoc_data.get("item5-side") or None,
        "item5-detail": assoc_data.get("item5-detail") or None,
        "item6-enabled": bool(assoc_data.get("item6-enabled")),
        "item6-side": assoc_data.get("item6-side") or None,
        "item7-enabled": bool(assoc_data.get("item7-enabled")),
        "item7-side": assoc_data.get("item7-side") or None,
        "item8-enabled": bool(assoc_data.get("item8-enabled")),
        "item8-side": assoc_data.get("item8-side") or None,
        "item9-enabled": bool(assoc_data.get("item9-enabled")),
        "item9-text": str(assoc_data.get("item9-text") or ""),
        "birth_date": str(birth_date or ""),
        "exam_date": str(exam_date or ""),
        "category": str(category or "0"),
    }
    return data


def validate_all_findings(findings: list[dict[str, Any]]) -> list[tuple[int, str, list[str]]]:
    """Validate each finding in order, returning [(index, label, missing_fields), ...]."""
    counters: dict[str, int] = {}
    errors: list[tuple[int, str, list[str]]] = []
    for idx, f in enumerate(findings):
        ftype = str(f.get("type") or "")
        counters[ftype] = counters.get(ftype, 0) + 1
        title = _CARD_TYPE_LABELS.get(ftype) or FINDING_TYPE_LABELS.get(ftype) or ftype or "Finding"
        label = f"{title} #{counters[ftype]}"
        missing = validate_finding(f)
        if missing:
            errors.append((idx, label, missing))
    return errors


def generate_birads_report(
    findings: list[dict[str, Any]],
    assoc_data: dict[str, Any],
    *, imaged_side: str = "B",
) -> str:
    """Generate the exact BI-RADS English text report matching mammo.html's generateReport()."""
    lines: list[str] = []
    has_findings = len(findings) > 0
    recommendations: list[str] = []
    sides: set[str] = set()

    for f in findings:
        ftype = f.get("type")
        side = f.get("side")
        quadrant = f.get("quadrant")
        hemisphere = f.get("hemisphere")
        depth = f.get("depth")
        distance = f.get("distance")
        rec_loc = _build_rec_location_str(side, quadrant, hemisphere)

        side_str = _format_side(side)
        breast_prefix = f"> {_cap_first(side_str)} breast: " if side_str else "> "
        location = _build_location_str(quadrant, hemisphere, depth, distance)

        if ftype == "mass":
            desc: list[str] = []
            sz = str(f.get("size") or "").strip()
            if sz:
                desc.append(sz + " cm")
            if f.get("shape"):
                desc.append(str(f["shape"]))
            if f.get("margin"):
                desc.append(str(f["margin"]))
            if f.get("density"):
                desc.append(str(f["density"]))
            sentence = f"A {', '.join(desc)} mass"
            if location:
                sentence += " " + location
            sentence += "."
            lines.append(breast_prefix + sentence)
            recommendations.append("Spot compression view and ultrasound" + rec_loc)
            if side:
                sides.add(str(side))
        elif ftype == "calc":
            desc_str = _cap_first(str(f["morphology"])) if f.get("morphology") else ""
            desc_str += " calcifications"
            if f.get("distribution"):
                desc_str += f" with {f['distribution']} distribution"
            if location:
                desc_str += " " + location
            desc_str += "."
            lines.append(breast_prefix + desc_str)
            recommendations.append("Spot magnification views" + rec_loc)
            if side:
                sides.add(str(side))
        elif ftype == "asym":
            asym_type = str(f.get("asymType") or "")
            desc_str = _cap_first(asym_type) if asym_type else "Asymmetry"
            if location:
                desc_str += " " + location
            desc_str += "."
            lines.append(breast_prefix + desc_str)
            recommendations.append("Spot compression view and ultrasound" + rec_loc)
            if side:
                sides.add(str(side))
        elif ftype == "arch":
            desc_str = "Architectural distortion"
            if location:
                desc_str += " " + location
            desc_str += "."
            lines.append(breast_prefix + desc_str)
            recommendations.append("Spot magnification views" + rec_loc)
            if side:
                sides.add(str(side))

    # Associated findings
    assoc_findings: list[str] = []

    if assoc_data.get("item5-enabled"):
        details = assoc_data.get("item5-detail")
        side5 = assoc_data.get("item5-side")
        side_str5 = (_format_side(side5) + " ") if side5 else ""
        if isinstance(details, list) and details:
            for d in details:
                assoc_findings.append(side_str5 + str(d))
        elif isinstance(details, str) and details:
            assoc_findings.append(side_str5 + details)
        else:
            assoc_findings.append(side_str5 + "skin/nipple thickening or retraction")

    item6_enabled = bool(assoc_data.get("item6-enabled"))
    if item6_enabled:
        side6 = assoc_data.get("item6-side")
        assoc_findings.append(((_format_side(side6) + " ") if side6 else "") + "enlarged axillary lymph node")
        if side6:
            recommendations.append("Ultrasound of the " + ("right" if side6 == "Rt" else "left") + " axilla")
        else:
            recommendations.append("Axillary ultrasound")

    if assoc_data.get("item7-enabled"):
        side7 = assoc_data.get("item7-side")
        assoc_findings.append(((_format_side(side7) + " ") if side7 else "") + "solitary dilated duct")

    if assoc_data.get("item8-enabled"):
        side8 = assoc_data.get("item8-side")
        assoc_findings.append(
            ((_format_side(side8) + " ") if side8 else "") + "diffuse skin thickening and increased density"
        )

    if assoc_findings:
        lines.append("> Associated findings: " + "; ".join(assoc_findings) + ".")

    has_item9 = bool(assoc_data.get("item9-enabled"))
    if has_item9:
        others_text = str(assoc_data.get("item9-text") or "").strip()
        lines.append("> Other findings: " + (others_text or "(see form)"))

    if not has_findings and not assoc_findings and not has_item9:
        return ""

    if not has_findings and imaged_side in IMAGED_BREASTS:
        location = "bilateral breast" if imaged_side == "B" else IMAGED_BREASTS[imaged_side]
        lines.append(
            "> No abnormal mass lesion, suspicious microcalcification, architectural distortion "
            f"are found in the {location}."
        )

    if len(sides) == 1 and imaged_side == "B":
        only_side = next(iter(sides))
        if only_side in ("Rt", "Lt"):
            contra = "Left" if only_side == "Rt" else "Right"
            lines.append(
                f"> {contra} breast: No suspicious mass lesion, microcalcification, "
                "architectural distortion are found."
            )

    if not item6_enabled:
        lines.append("> No enlarged lymph nodes are found in the bilateral axilla." if imaged_side == "B"
                     else "> No enlarged lymph nodes in the axilla.")

    lines.append("")
    lines.append("> ASSESSMENT: BI-RADS 0 - Incomplete.")

    unique_recs = list(dict.fromkeys(recommendations))
    if unique_recs:
        lines.append("> RECOMMENDATION: " + "; ".join(unique_recs) + " are recommended.")
    else:
        lines.append("> RECOMMENDATION: Additional imaging evaluation is recommended.")

    return "\n".join(lines)
