"""HTTP client for Pohai hospital report_api.php (ODT upload to mammo_docx/ and JSON state load/save)."""

from __future__ import annotations

import base64
from datetime import date
import json
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from app.config import DEFAULT_REPORT_API_URL, EXAM_NAME


def build_odt_upload_filename(
    exam_date: str,
    patient_id: str,
    exam_name: str = EXAM_NAME,
) -> str:
    """Match mammo.html buildDocxFilename(): '{YYYYMMDD}_{pid}_mammo.odt'."""
    dt = (exam_date or date.today().isoformat()).strip().replace("-", "")
    pid = (patient_id or "").strip() or "unknown"
    return f"{dt}_{pid}_{exam_name}.odt"


def build_local_save_filename(patient_id: str, exam_date: str) -> str:
    """Match mammo.html local download name: 'MMReport_{pid}_{YYYY-MM-DD}.odt'."""
    pid = (patient_id or "").strip() or "unknown"
    dt = (exam_date or "").strip() or date.today().isoformat()
    return f"MMReport_{pid}_{dt}.odt"


def build_state_filename(
    accession_number: str,
    patient_id: str,
    exam_date: str = "",
    exam_name: str = EXAM_NAME,
) -> str:
    """Match mammo.html buildStateFilename(): '{acc}_{pid}.json' when both present."""
    acc = (accession_number or "").strip()
    pid = (patient_id or "").strip()
    if acc and pid:
        return f"{acc}_{pid}.json"
    dt = (exam_date or "").strip()
    return f"{pid}_{dt}-{exam_name.upper()}.json"


def build_state_payload(
    patient_info: dict[str, Any],
    findings: list[dict[str, Any]],
    form_data: dict[str, Any],
    text_report: str,
    category: str = "0",
) -> dict[str, Any]:
    """Match mammo.html buildState() JSON schema."""
    return {
        "source": {
            "accessionNumber": str(patient_info.get("accessionNumber") or ""),
            "patientId": str(patient_info.get("patientId") or ""),
            "patientName": str(patient_info.get("patientName") or ""),
            "nationalId": str(patient_info.get("nationalId") or ""),
            "foreignId": str(patient_info.get("foreignId") or ""),
            "birthDate": str(patient_info.get("birthDate") or ""),
            "examDate": str(patient_info.get("examDate") or ""),
            "hospital": str(patient_info.get("hospital") or ""),
            "radiologist": str(patient_info.get("radiologist") or ""),
            "category": str(category or "0"),
            "findings": list(findings),
            "formData": dict(form_data),
        },
        "review": {
            "textReport": str(text_report or ""),
        },
    }


def upload_report_and_state(
    api_url: str,
    odt_bytes: bytes,
    patient_info: dict[str, Any],
    findings: list[dict[str, Any]],
    form_data: dict[str, Any],
    text_report: str,
    *,
    exam_name: str = EXAM_NAME,
    output_subdir: str = "",
    timeout: float = 10.0,
) -> dict[str, Any]:
    """POST ODT (base64) and JSON state to report_api.php (saved to mammo_docx/ and mammo_json/)."""
    url = (api_url or DEFAULT_REPORT_API_URL).strip()
    acc = str(patient_info.get("accessionNumber") or "")
    pid = str(patient_info.get("patientId") or "")
    exam_dt = str(patient_info.get("examDate") or "")

    payload: dict[str, Any] = {
        "filename": build_odt_upload_filename(exam_dt, pid, exam_name),
        "state_filename": build_state_filename(acc, pid, exam_dt, exam_name),
        "output_subdir": output_subdir,
        "examname": exam_name,
        "state": build_state_payload(patient_info, findings, form_data, text_report),
    }
    if odt_bytes:
        payload["file_base64"] = base64.b64encode(odt_bytes).decode("ascii")

    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            data = json.loads(raw)
            return data if isinstance(data, dict) else {"ok": False, "error": "Invalid JSON response"}
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
            parsed = json.loads(body)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
        return {"ok": False, "error": f"HTTP {exc.code}: {body or exc.reason}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def load_report_state(
    api_url: str,
    accession_number: str,
    patient_id: str,
    *,
    exam_name: str = EXAM_NAME,
    timeout: float = 6.0,
) -> dict[str, Any] | None:
    """GET saved state JSON from report_api.php?action=load, or None if 404/unavailable."""
    acc = (accession_number or "").strip()
    pid = (patient_id or "").strip()
    if not acc or not pid:
        return None
    base = (api_url or DEFAULT_REPORT_API_URL).strip()
    qs = urllib.parse.urlencode(
        {
            "action": "load",
            "accession_number": acc,
            "patient_id": pid,
            "examname": exam_name,
        }
    )
    sep = "&" if "?" in base else "?"
    url = f"{base}{sep}{qs}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict) and data.get("ok"):
                state = data.get("state")
                return state if isinstance(state, dict) else None
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
    except Exception:
        return None
    return None
