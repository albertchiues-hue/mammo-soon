"""Client-side ODT template filling and multi-page merging matching live mammo.html."""

from __future__ import annotations

import io
import os
import re
import sys
import zipfile
from pathlib import Path
from typing import Any

_CHECKBOX_EMPTY = "\u25a1"
_CHECKBOX_CHECKED = "\u2611"


def resolve_template_path() -> Path:
    """Locate mammo_report_template.odt across frozen PyInstaller or source layouts."""
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "assets" / "mammo_report_template.odt")
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent / "assets" / "mammo_report_template.odt")
    candidates.append(Path(__file__).resolve().parents[1] / "assets" / "mammo_report_template.odt")
    for cand in candidates:
        if cand.is_file():
            return cand
    raise FileNotFoundError(f"ODT template not found in candidates: {candidates}")


def _esc_xml(val: str) -> str:
    return (
        str(val)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _inline_checkbox_set(
    finding: dict[str, Any] | None,
    form_data: dict[str, Any],
    assoc_item: int | None = None,
) -> set[int]:
    """Build inline checkbox indices (0..85) to mark checked for one ODT page."""
    checked: set[int] = set()
    if finding and finding.get("type"):
        t = finding.get("type")
        quads_raw = finding.get("quadrant")
        quads = quads_raw if isinstance(quads_raw, list) else ([quads_raw] if quads_raw else [])
        hemi = finding.get("hemisphere")

        if t == "mass":
            side_map = {"Rt": 3, "Lt": 4, "Multiple, Unilateral": 5, "Multiple, Bilateral": 6}
            if finding.get("side") in side_map:
                checked.add(side_map[finding["side"]])
            quad_map = {"UOQ": 7, "UIQ": 8, "LOQ": 9, "LIQ": 10, "Subareolar": 11, "Axillary tail": 12}
            for q in quads:
                if q in quad_map:
                    checked.add(quad_map[q])
            hemi_map = {"Upper Hemisphere": 13, "Lower Hemisphere": 14, "Outer Hemisphere": 15, "Inner Hemisphere": 16}
            if hemi in hemi_map:
                checked.add(hemi_map[hemi])
            shape_map = {"round": 17, "oval": 18, "lobular": 19, "irregular": 20}
            sh = str(finding.get("shape") or "").lower()
            if sh in shape_map:
                checked.add(shape_map[sh])
            margin_map = {
                "circumscribed": 21,
                "microlobulated": 22,
                "obscured": 23,
                "indistinct": 24,
                "spiculated": 25,
            }
            mg = str(finding.get("margin") or "").lower()
            if mg in margin_map:
                checked.add(margin_map[mg])
            density_map = {
                "high density": 26,
                "equal density": 27,
                "low-density": 28,
                "low density": 28,
                "fat-containing": 29,
            }
            dn = str(finding.get("density") or "").lower()
            if dn in density_map:
                checked.add(density_map[dn])

        elif t == "calc":
            side_map = {"Rt": 30, "Lt": 31, "Multiple, Unilateral": 32, "Multiple, Bilateral": 33}
            if finding.get("side") in side_map:
                checked.add(side_map[finding["side"]])
            quad_map = {"UOQ": 34, "UIQ": 35, "LOQ": 36, "LIQ": 37, "Subareolar": 38, "Axillary tail": 39}
            for q in quads:
                if q in quad_map:
                    checked.add(quad_map[q])
            hemi_map = {"Upper Hemisphere": 40, "Lower Hemisphere": 41, "Outer Hemisphere": 42, "Inner Hemisphere": 43}
            if hemi in hemi_map:
                checked.add(hemi_map[hemi])
            dist_map = {"linear": 44, "segmental": 45, "regional": 46, "diffuse": 47}
            dist = str(finding.get("distribution") or "").lower()
            if dist in dist_map:
                checked.add(dist_map[dist])
            morph_map = {
                "coarse heterogeneous": 48,
                "fine pleomorphic": 49,
                "fine linear branching": 50,
            }
            morph = str(finding.get("morphology") or "").lower()
            if morph in morph_map:
                checked.add(morph_map[morph])

        elif t == "asym":
            side_map = {"Rt": 51, "Lt": 52}
            if finding.get("side") in side_map:
                checked.add(side_map[finding["side"]])
            type_map = {"asymmetry": 53, "focal asymmetry": 54, "developing asymmetry": 55}
            at = str(finding.get("asymType") or "").lower()
            if at in type_map:
                checked.add(type_map[at])
            quad_map = {"UOQ": 56, "UIQ": 57, "LOQ": 58, "LIQ": 59, "Subareolar": 60, "Axillary tail": 61}
            for q in quads:
                if q in quad_map:
                    checked.add(quad_map[q])
            hemi_map = {"Upper Hemisphere": 62, "Lower Hemisphere": 63, "Outer Hemisphere": 64, "Inner Hemisphere": 65}
            if hemi in hemi_map:
                checked.add(hemi_map[hemi])

        elif t == "arch":
            side_map = {"Rt": 66, "Lt": 67}
            if finding.get("side") in side_map:
                checked.add(side_map[finding["side"]])
            quad_map = {"UOQ": 68, "UIQ": 69, "LOQ": 70, "LIQ": 71, "Subareolar": 72, "Axillary tail": 73}
            for q in quads:
                if q in quad_map:
                    checked.add(quad_map[q])
            hemi_map = {"Upper Hemisphere": 74, "Lower Hemisphere": 75, "Outer Hemisphere": 76, "Inner Hemisphere": 77}
            if hemi in hemi_map:
                checked.add(hemi_map[hemi])

    if assoc_item is not None:
        assoc_side = form_data.get(f"item{assoc_item}-side") or ""
        base_idx = {5: 78, 6: 80, 7: 82, 8: 84}.get(assoc_item)
        if base_idx is not None:
            if assoc_side == "Rt":
                checked.add(base_idx)
            elif assoc_side == "Lt":
                checked.add(base_idx + 1)

    return checked


def _bullet_checkbox_set(
    finding: dict[str, Any] | None,
    form_data: dict[str, Any],
    assoc_item: int | None = None,
) -> set[int]:
    """Build bullet list checkbox indices (0..19) to mark checked for one ODT page."""
    checked: set[int] = {0}  # Category 0 always checked
    if finding and finding.get("type"):
        t = finding.get("type")
        if t == "mass":
            checked.add(4)
            try:
                sz = float(finding.get("size") or 0)
            except (TypeError, ValueError):
                sz = 0.0
            if sz > 0:
                if sz < 1:
                    checked.add(5)
                elif sz <= 2:
                    checked.add(6)
                elif sz <= 3:
                    checked.add(7)
                elif sz <= 4:
                    checked.add(8)
                else:
                    checked.add(9)
        elif t == "calc":
            checked.add(10)
            dist = str(finding.get("distribution") or "").lower()
            if dist == "grouped":
                checked.add(11)
            morph = str(finding.get("morphology") or "").lower()
            if morph == "punctate":
                morph = "amorphous"
            if morph == "amorphous":
                checked.add(12)
        elif t == "asym":
            checked.add(13)
        elif t == "arch":
            checked.add(14)

    if assoc_item is not None:
        bullet_map = {5: 15, 6: 16, 7: 17, 8: 18, 9: 19}
        if assoc_item in bullet_map:
            checked.add(bullet_map[assoc_item])

    return checked


def _replace_next_cell_paragraph(xml: str, label: str, replacement_text: str, *, only_empty_p6: bool = True) -> str:
    idx = xml.find(label)
    if idx <= 0:
        return xml
    cell_end = xml.find("</table:table-cell>", idx)
    if cell_end < 0:
        return xml
    next_start = xml.find("<table:table-cell", cell_end)
    if next_start < 0:
        return xml
    next_end = xml.find("</table:table-cell>", next_start)
    if next_end < 0:
        return xml
    cell = xml[next_start : next_end + 19]
    escaped = _esc_xml(replacement_text)
    if only_empty_p6:
        new_cell = re.sub(
            r'<text:p text:style-name="P6"\s*/>',
            f'<text:p text:style-name="P6">{escaped}</text:p>',
            cell,
            count=1,
        )
    else:
        new_cell = re.sub(
            r'<text:p text:style-name="([^"]*)">[\s\S]*?</text:p>',
            rf'<text:p text:style-name="\1">{escaped}</text:p>',
            cell,
            count=1,
        )
    return xml[:next_start] + new_cell + xml[next_end + 19 :]


def _fill_id_digits(xml: str, label: str, id_str: str) -> str:
    if not id_str:
        return xml
    label_idx = xml.find(label)
    if label_idx < 0:
        return xml
    search_from = xml.find("</table:table-cell>", label_idx)
    if search_from < 0:
        return xml
    for ch in id_str[:10]:
        tc_start = xml.find("<table:table-cell", search_from)
        if tc_start < 0:
            break
        tc_end = xml.find("</table:table-cell>", tc_start)
        if tc_end < 0:
            break
        cell_xml = xml[tc_start : tc_end + 19]
        cell_xml = re.sub(
            r'<text:p text:style-name="(P[68])"\s*/>',
            lambda m, c=ch: f'<text:p text:style-name="{m.group(1)}">{_esc_xml(c)}</text:p>',
            cell_xml,
            count=1,
        )
        xml = xml[:tc_start] + cell_xml + xml[tc_end + 19 :]
        new_tc_end = xml.find("</table:table-cell>", tc_start)
        if new_tc_end < 0:
            break
        search_from = new_tc_end + 19
    return xml


def _fill_birth_date(xml: str, date_str: str) -> str:
    if not date_str:
        return xml
    parts = str(date_str).strip().split("-")
    if not parts or not parts[0]:
        return xml
    try:
        roc_year = str(int(parts[0]) - 1911)
        month = str(int(parts[1])) if len(parts) > 1 and parts[1] else ""
        day = str(int(parts[2])) if len(parts) > 2 and parts[2] else ""
    except ValueError:
        return xml

    label_idx = xml.find("出生日期")
    if label_idx < 0:
        return xml
    cell_end = xml.find("</table:table-cell>", label_idx)
    next_start = xml.find("<table:table-cell", cell_end)
    next_end = xml.find("</table:table-cell>", next_start)
    if cell_end < 0 or next_start < 0 or next_end < 0:
        return xml

    cell = xml[next_start : next_end + 19]
    cell = re.sub(r'<text:s text:c="3"\s*/>年', f"{roc_year}年", cell, count=1)
    cell = re.sub(
        r'(</text:span><text:span text:style-name="T3">)<text:s text:c="3"\s*/></text:span>(<text:span text:style-name="T3">月)',
        rf"\g<1>{month}</text:span>\g<2>",
        cell,
        count=1,
    )
    cell = re.sub(
        r'(</text:span><text:span text:style-name="T3">)<text:s text:c="3"\s*/></text:span>(<text:span text:style-name="T3">日)',
        rf"\g<1>{day}</text:span>\g<2>",
        cell,
        count=1,
    )
    return xml[:next_start] + cell + xml[next_end + 19 :]


def _fill_one_odt_xml(
    template_xml: str,
    finding: dict[str, Any] | None,
    form_data: dict[str, Any],
    patient_info: dict[str, Any],
    assoc_item: int | None = None,
    comparison: str = "",
) -> str:
    """Fill one ODT page's content.xml string."""
    xml = template_xml
    inline_checked = _inline_checkbox_set(finding, form_data, assoc_item)
    bullet_checked = _bullet_checkbox_set(finding, form_data, assoc_item)
    double_gap_styles = {"T14", "T15"}

    def gap_xml(next_style: str) -> str:
        return '<text:s text:c="2"/>' if next_style in double_gap_styles else "<text:s/>"

    for style_name in ("T14", "T15"):
        xml = re.sub(
            rf'(<style:style style:name="{style_name}"[\s\S]*?<style:text-properties[^>]*fo:font-size=")11pt("[\s\S]*?style:font-size-asian=")11pt(")',
            r"\g<1>13pt\g<2>13pt\g<3>",
            xml,
            count=1,
        )

    # 1. Replace inline checkboxes (86 total)
    inline_idx = 0

    def _replace_inline(match: re.Match[str]) -> str:
        nonlocal inline_idx
        suffix = match.group(1)
        next_style = match.group(2)
        if inline_idx in inline_checked:
            res = _CHECKBOX_CHECKED + gap_xml(next_style)
        else:
            res = _CHECKBOX_EMPTY + " "
        inline_idx += 1
        return res + suffix

    xml = re.sub(
        rf'{_CHECKBOX_EMPTY}\s*(</text:span><text:span text:style-name="([^"]+)")',
        _replace_inline,
        xml,
    )

    # 2. Replace bullet list items (20 total across WW8Num1 lists)
    bullet_idx = 0

    def _replace_list_block(list_match: re.Match[str]) -> str:
        nonlocal bullet_idx
        list_block = list_match.group(0)
        open_match = re.match(
            r'^<text:list(?:\s+text:continue-numbering="true")?\s+text:style-name="WW8Num1">',
            list_block,
        )
        open_tag = open_match.group(0) if open_match else '<text:list text:style-name="WW8Num1">'

        checked_paras: list[str] = []
        unchecked_items: list[str] = []

        for item_match in re.finditer(r"<text:list-item>([\s\S]*?)</text:list-item>", list_block):
            should_check = bullet_idx in bullet_checked
            bullet_idx += 1
            item_content = item_match.group(1)
            if should_check:
                next_sm = re.search(
                    r'<text:p\s+text:style-name="[^"]*">\s*<text:span text:style-name="([^"]+)"',
                    item_content,
                )
                gap = gap_xml(next_sm.group(1) if next_sm else "")
                para = re.sub(
                    r'<text:p\s+text:style-name="([^"]*)">',
                    rf'<text:p text:style-name="\1"><text:span text:style-name="T14">{_CHECKBOX_CHECKED}{gap}</text:span>',
                    item_content,
                    count=1,
                )
                checked_paras.append(para)
            else:
                unchecked_items.append(item_match.group(0))

        output = "".join(checked_paras)
        if unchecked_items:
            output += open_tag + "".join(unchecked_items) + "</text:list>"
        return output

    xml = re.sub(
        r'<text:list(?:\s+text:continue-numbering="true")?\s+text:style-name="WW8Num1">[\s\S]*?</text:list>',
        _replace_list_block,
        xml,
    )

    # 3. Fill patient name
    if patient_info.get("patientName"):
        xml = _replace_next_cell_paragraph(xml, "姓名", str(patient_info["patientName"]), only_empty_p6=True)

    # 4. Fill nationalId & foreignId digits
    xml = _fill_id_digits(xml, "身份證統一編號", str(patient_info.get("nationalId") or ""))
    xml = _fill_id_digits(xml, "統一證號", str(patient_info.get("foreignId") or ""))

    # 5. Fill birth date (ROC)
    xml = _fill_birth_date(xml, str(patient_info.get("birthDate") or ""))

    # 6. Fill hospital name (unconditional so empty string clears template default)
    xml = _replace_next_cell_paragraph(xml, "醫院名稱", str(patient_info.get("hospital") or ""), only_empty_p6=False)

    # 7. Fill radiologist name
    if patient_info.get("radiologist"):
        xml = _replace_next_cell_paragraph(xml, "放射科醫師", str(patient_info["radiologist"]), only_empty_p6=True)

    # 8. Fill item 9 Others text
    if assoc_item == 9 and form_data.get("item9-text"):
        others_idx = xml.find("9. Others:")
        if others_idx > 0:
            p_end = xml.find("</text:p>", others_idx)
            if p_end > 0:
                insert_txt = f'<text:span text:style-name="T14"> {_esc_xml(str(form_data["item9-text"]))}</text:span>'
                xml = xml[:p_end] + insert_txt + xml[p_end:]

    # 9. Fill 病歷號 (patient ID)
    pat_id = str(patient_info.get("patientId") or "")
    if pat_id and pat_id != "unknown":
        if "病歷號：" in xml:
            xml = xml.replace("病歷號：", "病歷號：" + _esc_xml(pat_id), 1)

    # 10. The same comparison paragraph as the report text sent to RIS, below the form
    if comparison.strip():
        end = xml.rfind("</table:table>")
        if end > 0:
            end += len("</table:table>")
            xml = xml[:end] + _comparison_paragraphs(comparison) + xml[end:]

    return xml


def _comparison_paragraphs(comparison: str) -> str:
    """ODT paragraphs for the report's comparison lines (without the '>' markers)."""
    out = []
    for raw in comparison.replace("\r\n", "\n").split("\n"):
        body = raw.strip()
        if body.startswith(">"):
            body = body[1:]
        indent = len(body) - len(body.lstrip(" "))
        body = body.strip()
        if not body:
            continue
        gap = f'<text:s text:c="{indent}"/>' if indent > 1 else ""
        out.append(f'<text:p text:style-name="Standard">{gap}{_esc_xml(body)}</text:p>')
    return "".join(out)


def _extract_odt_body(content_xml: str) -> str:
    match = re.search(r"<office:text>([\s\S]*)</office:text>", content_xml)
    if not match:
        return ""
    body = match.group(1)
    body = re.sub(r"<office:forms[\s\S]*?</office:forms>", "", body, count=1)
    body = re.sub(r"<text:sequence-decls[\s\S]*?</text:sequence-decls>", "", body, count=1)
    return body.strip()


def generate_odt_bytes(
    findings: list[dict[str, Any]],
    form_data: dict[str, Any],
    patient_info: dict[str, Any],
    template_path: Path | None = None,
    comparison: str = "",
) -> bytes:
    """Generate a single- or multi-page ODT document matching mammo.html output.

    `comparison` is the comparison paragraph taken from the final report text,
    so the ODT and the text sent to RIS always agree. Reference notes for the
    physician (OP site, history, masses, notes) are never passed here.
    """
    tpl_path = template_path or resolve_template_path()
    tpl_bytes = tpl_path.read_bytes()

    with zipfile.ZipFile(io.BytesIO(tpl_bytes), "r") as zf:
        entries = [(info, zf.read(info.filename)) for info in zf.infolist()]
        template_xml = zf.read("content.xml").decode("utf-8")

    active_assoc = [i for i in (5, 6, 7, 8, 9) if form_data.get(f"item{i}-enabled")]
    page_xmls: list[str] = []

    for f in findings:
        page_xmls.append(_fill_one_odt_xml(template_xml, f, form_data, patient_info, None, comparison))
    for item_num in active_assoc:
        page_xmls.append(_fill_one_odt_xml(template_xml, None, form_data, patient_info, item_num, comparison))
    if not page_xmls:
        page_xmls.append(_fill_one_odt_xml(template_xml, None, form_data, patient_info, None, comparison))

    if len(page_xmls) == 1:
        final_xml = page_xmls[0]
    else:
        final_xml = page_xmls[0]
        pb_style_name = "P21pb"
        pb_style_def = (
            f'<style:style style:name="{pb_style_name}" style:family="paragraph" style:parent-style-name="Standard">'
            '<style:paragraph-properties fo:text-align="center" style:justify-single-word="false" fo:break-before="page"/>'
            '<style:text-properties fo:color="#000000" loext:opacity="100%"/></style:style>'
        )
        if 'style:name="P21pb"' not in final_xml:
            final_xml = final_xml.replace("</office:automatic-styles>", pb_style_def + "</office:automatic-styles>", 1)

        all_bodies = [_extract_odt_body(final_xml)]
        for page_xml in page_xmls[1:]:
            body = _extract_odt_body(page_xml)
            body = re.sub(
                r'<text:p\s+text:style-name="P21"',
                f'<text:p text:style-name="{pb_style_name}"',
                body,
                count=1,
            )
            all_bodies.append(body)

        merged_body = "".join(all_bodies)
        bp_match = re.search(r"<office:text>([\s\S]*?)(?=<text:p\b)", final_xml)
        boilerplate = bp_match.group(1) if bp_match else ""
        final_xml = re.sub(
            r"<office:text>[\s\S]*</office:text>",
            lambda _m: f"<office:text>{boilerplate}{merged_body}</office:text>",
            final_xml,
            count=1,
        )

    out_buf = io.BytesIO()
    with zipfile.ZipFile(out_buf, "w") as out_zf:
        # OpenDocument specification requires 'mimetype' as the first stored (uncompressed) entry
        for info, data in entries:
            if info.filename == "mimetype":
                zi = zipfile.ZipInfo("mimetype")
                zi.compress_type = zipfile.ZIP_STORED
                out_zf.writestr(zi, data)
                break
        for info, data in entries:
            if info.filename == "mimetype":
                continue
            payload = final_xml.encode("utf-8") if info.filename == "content.xml" else data
            out_zf.writestr(info.filename, payload, compress_type=zipfile.ZIP_DEFLATED)

    return out_buf.getvalue()
