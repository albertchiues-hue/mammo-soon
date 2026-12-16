"""Guard: G3PACS controls must be located by structure, never by geometry or slot."""
from pathlib import Path
import re
from unittest import TestCase

HERE = Path(__file__).resolve().parent
SOURCES = ["PacsLocate.cs", "PacsSession.cs", "PacsTrial.cs", "PacsColumns.cs", "PacsSwitch.cs"]
FORBIDDEN = {
    "screen geometry": r"BoundingRectangle|GetWindowRect|GetClientRect|\.(?:Left|Top|Bottom|Right|X|Y)\b",
    "fixed column count": r"[!=]=\s*16\b",
    "fixed column index": r"headers\[\d+\]|GetItem\(\s*\w+\s*,\s*\d+\s*\)",
    "slot AutomationId": r"\"26[3-9]\"|\"27[0-2]\"",
}


class PacsLayoutRulesTest(TestCase):
    def test_locator_exists(self):
        self.assertTrue((HERE / "PacsLocate.cs").is_file())

    def test_no_geometry_or_slot_rules(self):
        for name in sorted(set(SOURCES) | {p.name for p in HERE.glob("Pacs*.cs")}):
            path = HERE / name
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
            for label, pattern in FORBIDDEN.items():
                hits = [n for n, line in enumerate(text.splitlines(), 1) if re.search(pattern, line)]
                self.assertEqual(hits, [], f"{name}: {label} on lines {hits}")
