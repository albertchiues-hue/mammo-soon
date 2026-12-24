"""Exact schema, validation, and payload codec matching mammo.html."""

from __future__ import annotations

import json
import re
import time
from typing import Any

PAYLOAD_PREFIX = "MAMMO_HELPER_V1:"

FINDING_TYPES = ("mass", "calc", "asym", "arch")
FINDING_TYPE_LABELS = {
    "mass": "1. Mass",
    "calc": "2. Calcifications",
    "asym": "3. Asymmetry",
    "arch": "4. Arch. Distortion",
}

SIDE_OPTIONS_4 = [
    ("Rt", "Rt."),
    ("Lt", "Lt."),
    ("Multiple, Unilateral", "Multiple, Unilateral"),
    ("Multiple, Bilateral", "Multiple, Bilateral"),
]

SIDE_OPTIONS_2 = [
    ("Rt", "Rt."),
    ("Lt", "Lt."),
]

QUADRANT_OPTIONS = [
    ("UOQ", "UOQ"),
    ("UIQ", "UIQ"),
    ("LOQ", "LOQ"),
    ("LIQ", "LIQ"),
    ("Subareolar", "Subareolar"),
    ("Axillary tail", "Axillary tail"),
]

HEMISPHERE_OPTIONS = [
    ("Upper Hemisphere", "Upper Hemisphere"),
    ("Lower Hemisphere", "Lower Hemisphere"),
    ("Outer Hemisphere", "Outer Hemisphere"),
    ("Inner Hemisphere", "Inner Hemisphere"),
]

DEPTH_OPTIONS = [
    ("anterior third", "Anterior third"),
    ("middle third", "Middle third"),
    ("posterior third", "Posterior third"),
]

MASS_SHAPE_OPTIONS = [
    ("oval", "Oval"),
    ("round", "Round"),
    ("irregular", "Irregular"),
]

MASS_MARGIN_OPTIONS = [
    ("circumscribed", "Circumscribed"),
    ("obscured", "Obscured"),
    ("microlobulated", "Microlobulated"),
    ("indistinct", "Indistinct"),
    ("spiculated", "Spiculated"),
]

MASS_DENSITY_OPTIONS = [
    ("high density", "High density"),
    ("equal density", "Equal density"),
    ("low density", "Low density"),
    ("fat-containing", "Fat-containing"),
]

CALC_DISTRIBUTION_OPTIONS = [
    ("grouped", "Grouped"),
    ("linear", "Linear"),
    ("segmental", "Segmental"),
    ("regional", "Regional"),
    ("diffuse", "Diffuse"),
]

CALC_MORPHOLOGY_OPTIONS = [
    ("amorphous", "Amorphous"),
    ("coarse heterogeneous", "Coarse Heterogeneous"),
    ("fine pleomorphic", "Fine Pleomorphic"),
    ("fine linear branching", "Fine Linear Branching"),
    ("punctate", "Punctate"),
]

ASYM_TYPE_OPTIONS = [
    ("asymmetry", "Asymmetry"),
    ("focal asymmetry", "Focal asymmetry"),
    ("developing asymmetry", "Developing asymmetry"),
]


def _valid_values(options: list[tuple[str, str]]) -> set[str]:
    return {val for val, _ in options}


def _is_valid_positive_number(val: Any) -> bool:
    if val is None:
        return False
    s = str(val).strip()
    if not s:
        return False
    try:
        return float(s) >= 0.0
    except ValueError:
        return False


def validate_finding(finding: dict[str, Any]) -> list[str]:
    """Validate a finding dict against mammo.html's validateFindings() rules.

    Returns a list of missing or invalid field descriptions (empty if valid).
    """
    missing: list[str] = []
    ftype = finding.get("type")
    if ftype not in FINDING_TYPES:
        return ["Finding type"]

    side = finding.get("side")
    allowed_sides = _valid_values(SIDE_OPTIONS_4 if ftype in ("mass", "calc") else SIDE_OPTIONS_2)
    if not side or side not in allowed_sides:
        missing.append("Side")

    quads = finding.get("quadrant") or []
    if isinstance(quads, str):
        quads = [quads] if quads else []
    quad_set = _valid_values(QUADRANT_OPTIONS)
    quads = [q for q in quads if q in quad_set]
    hemi = finding.get("hemisphere")
    if hemi not in _valid_values(HEMISPHERE_OPTIONS):
        hemi = None

    has_quad = len(quads) > 0
    has_hemi = bool(hemi)
    if has_quad and has_hemi:
        missing.append("Quadrant and One view only cannot both be selected")
    elif not has_quad and not has_hemi:
        missing.append("Quadrant or One view only")

    depth = finding.get("depth")
    if not depth or depth not in _valid_values(DEPTH_OPTIONS):
        missing.append("Depth")

    if not _is_valid_positive_number(finding.get("distance")):
        missing.append("Distance (cm)")

    if ftype == "mass":
        if not _is_valid_positive_number(finding.get("size")):
            missing.append("Size (cm)")
        if finding.get("shape") not in _valid_values(MASS_SHAPE_OPTIONS):
            missing.append("Shape")
        if finding.get("margin") not in _valid_values(MASS_MARGIN_OPTIONS):
            missing.append("Margin")
        if finding.get("density") not in _valid_values(MASS_DENSITY_OPTIONS):
            missing.append("Density")
    elif ftype == "calc":
        if finding.get("distribution") not in _valid_values(CALC_DISTRIBUTION_OPTIONS):
            missing.append("Distribution")
        if finding.get("morphology") not in _valid_values(CALC_MORPHOLOGY_OPTIONS):
            missing.append("Morphology")
    elif ftype == "asym":
        if finding.get("asymType") not in _valid_values(ASYM_TYPE_OPTIONS):
            missing.append("Type")

    return missing


def normalize_finding(finding: dict[str, Any]) -> dict[str, Any]:
    """Return a clean copy containing only schema-defined keys."""
    ftype = finding.get("type", "")
    out: dict[str, Any] = {"type": ftype}
    if finding.get("side"):
        out["side"] = finding["side"]

    quads = finding.get("quadrant")
    if isinstance(quads, str):
        quads = [quads] if quads else []
    if quads:
        out["quadrant"] = list(quads)
    elif finding.get("hemisphere"):
        out["hemisphere"] = finding["hemisphere"]

    if finding.get("depth"):
        out["depth"] = finding["depth"]
    if finding.get("distance") not in (None, ""):
        out["distance"] = str(finding["distance"]).strip()

    if ftype == "mass":
        for k in ("size", "shape", "margin", "density"):
            if finding.get(k) not in (None, ""):
                out[k] = str(finding[k]).strip()
    elif ftype == "calc":
        for k in ("distribution", "morphology"):
            if finding.get(k):
                out[k] = finding[k]
    elif ftype == "asym":
        if finding.get("asymType"):
            out["asymType"] = finding["asymType"]
    return out


_RE_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def encode_payload(
    findings: list[dict[str, Any]],
    study_date: str | None = None,
    pid_candidates: list[str] | None = None,
) -> str:
    """Serialize findings and study metadata into the cross-PC clipboard protocol, under a new id."""
    cleaned = [normalize_finding(f) for f in findings]
    payload: dict[str, Any] = {
        "version": 1,
        "id": str(time.time_ns() // 1_000_000),
        "findings": cleaned,
    }
    if study_date and _RE_ISO_DATE.match(study_date.strip()):
        payload["studyDate"] = study_date.strip()
    if pid_candidates:
        payload["pidCandidates"] = [str(p).strip() for p in pid_candidates if str(p).strip()]
    return PAYLOAD_PREFIX + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def payload_content(text: str) -> str:
    """All of a payload but its id. The same findings sent again have to keep the id they were sent under
    before: the right PC adds each id only once."""
    data = json.loads(text[len(PAYLOAD_PREFIX):])
    data.pop("id", None)
    return json.dumps(data, ensure_ascii=False, sort_keys=True)


def payload_key(meta: dict[str, Any], text: str) -> str:
    """What the right PC tells one payload from another by."""
    return f"id:{meta['id']}" if meta.get("id") else text.strip()


def decode_payload_meta(text: str) -> dict[str, Any] | None:
    """Parse a clipboard payload string into its metadata + findings dict."""
    if not text or not isinstance(text, str):
        return None
    trimmed = text.strip()
    if not trimmed.startswith(PAYLOAD_PREFIX):
        return None
    raw_json = trimmed[len(PAYLOAD_PREFIX):].strip()
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError:
        return None
    if isinstance(data, dict) and isinstance(data.get("findings"), list):
        return {
            "version": data.get("version", 1),
            "id": data.get("id"),
            "studyDate": data.get("studyDate"),
            "pidCandidates": data.get("pidCandidates") or [],
            "findings": [f for f in data["findings"] if isinstance(f, dict)],
        }
    return None


def decode_payload(text: str) -> list[dict[str, Any]] | None:
    """Parse a clipboard payload string back into a list of findings, or None if invalid."""
    meta = decode_payload_meta(text)
    return meta["findings"] if meta is not None else None


def summarize_finding(finding: dict[str, Any]) -> str:
    """Create a compact single-line summary for the queued-findings list."""
    ftype = finding.get("type", "?")
    side = finding.get("side") or "?"
    loc = ""
    quads = finding.get("quadrant")
    if quads:
        loc = "/".join(quads) if isinstance(quads, list) else str(quads)
    elif finding.get("hemisphere"):
        loc = str(finding["hemisphere"])
    dist = f"{finding['distance']}cm" if finding.get("distance") else ""

    if ftype == "mass":
        parts = [p for p in (
            f"{finding['size']}cm" if finding.get("size") else "",
            finding.get("shape", ""),
            finding.get("margin", ""),
        ) if p]
        detail = " ".join(parts)
        return f"Mass | {side} {loc} | {detail} | d={dist}".strip(" |")
    if ftype == "calc":
        detail = " ".join(p for p in (finding.get("morphology", ""), finding.get("distribution", "")) if p)
        return f"Calc | {side} {loc} | {detail} | d={dist}".strip(" |")
    if ftype == "asym":
        detail = finding.get("asymType") or "asymmetry"
        return f"Asym | {side} {loc} | {detail} | d={dist}".strip(" |")
    if ftype == "arch":
        return f"Arch | {side} {loc} | d={dist}".strip(" |")
    return f"{ftype} | {side}"
