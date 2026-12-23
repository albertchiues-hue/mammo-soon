import contextlib
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ris_staging_probe as probe

PING = {"ok": True, "agentVersion": 16, "capabilities": ["raw_accession", "probe_staging", "stage_full_draft",
                                                            "stage_verified_editor"]}
PATH = "F0/JRootPane[0]/JPanel[0]/PohaiButton[0]"


def button(text="暫存", path=PATH, **changes):
    return {"path": path, "class": "ui.PohaiButton", "text": text, "tooltip": "", "actionCommand": text, "name": "",
            "listeners": ["ui.Panel$3"], "enabled": True, "visible": True, "menuItem": False,
            "stageLabel": text == "暫存", **changes}


def raw(status="N", ordinal=1, **changes):
    doc = {
        "ok": True, "agentVersion": 16, "probeSchema": 1, "probeSession": "5e" * 16,
        "windows": [{"path": "F0", "class": "javax.swing.JFrame", "modal": False, "active": True}],
        "buttons": [button(), button("存檔(F2)", PATH.replace("n[0]", "n[1]")),
                    button("暫存", PATH.replace("PohaiButton", "JMenuItem"), menuItem=True, visible=False)],
        "tables": [{"path": "F0/JTable[0]", "rows": 3, "cols": 5, "selectedRow": 1,
                    "status": [{"column": 2, "name": "報告狀態", "value": "未報告"}]}],
        "worklist": {"panelCount": 1, "rowFound": True, "pidMatches": True, "rawAccessForm": "same",
                     "imageAccessForm": "pacs", "examDateValid": True, "caseOrdinal": ordinal,
                     "ordinalHasExamDate": True,
                     "attributeNames": ["Patno", "Reportstatus", "Lockflag"],
                     "statusFields": [{"name": "Reportstatus", "present": True, "value": status},
                                      {"name": "Lockflag", "present": True, "value": "0"},
                                      {"name": "Savedt", "present": status != "N", "value": "<excluded>"}]},
        "report": {"found": True, "path": "F0/PohaiUndoableTextArea[0]", "class": "ui.PohaiUndoableTextArea",
                   "caption": "Exam",
                   "editable": True, "enabled": True, "length": 0, "blank": True, "textOrdinal": 1, "lineCount": 1,
                   "marker1Line": -1, "marker2Line": -1, "markersUnique": False, "pureTemplate": False,
                   "lines": [{"len": 0, "blank": True, "bullet": False, "kind": "blank"}]},
    }
    doc.update(changes)
    return doc


def work(status, **changes):
    doc = raw(status)
    doc["worklist"].update(changes)
    return doc


class StagingProbeTest(unittest.TestCase):
    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = probe.main([str(a) for a in args])
        return code, out.getvalue() + err.getvalue()

    def test_unknown_fields_and_values_never_pass(self):
        dirty = raw()
        dirty["patientId"] = "private-0012345"
        dirty["report"]["text"] = "private prose"
        dirty["probeSession"] = "private-0012345"
        dirty["report"]["caption"] = "病人 0012345"
        dirty["report"]["lines"][0]["text"] = "private prose"
        dirty["report"]["templateSha256"] = "private"  # dropped: older agents sent one
        dirty["worklist"]["attributeNames"].append("private value 0012345")
        dirty["worklist"]["statusFields"][0]["value"] = "private-0012345"
        dirty["worklist"]["caseOrdinal"] = "0012345"
        dirty["buttons"][0].update(text="病人 0012345", name="0012345", path="0012345", title="private")
        dirty["windows"][0]["title"] = "private"
        dirty["tables"][0]["status"][0].update(name="private", value="private-long")
        text = json.dumps(probe.clean(dirty), ensure_ascii=False)
        self.assertNotIn("private", text)
        self.assertNotIn("0012345", text)
        self.assertEqual(probe.clean(dirty)["buttons"][0]["text"], "<len:10>")
        for junk in (None, [], "x", {"buttons": "x", "worklist": 3, "report": []}):
            probe.summary(probe.clean(junk))

    def test_clean_is_stable(self):
        once = probe.clean(raw())
        self.assertEqual(probe.clean(copy.deepcopy(once)), once)

    def test_live_uses_only_ping_and_probe(self):
        with patch.object(probe.ris, "_request", side_effect=[PING, raw()]) as request:
            text = probe.live_summary()
        self.assertEqual([c.args[0] for c in request.call_args_list], ["ping", "probe_staging"])
        self.assertIn("暫存候選", text)
        self.assertEqual(text.count("暫存候選"), 1)
        self.assertIn("狀態欄 Reportstatus　N", text)

    def test_live_errors_are_fixed_messages(self):
        for replies in ([OSError("private")], [{"ok": False, "error": "private"}], [PING, {"ok": False, "error": "private"}],
                        [PING, OSError("private")], [{"ok": True, "agentVersion": 11}], [PING, dict(raw(), probeSchema=9)]):
            with patch.object(probe.ris, "_request", side_effect=replies) as request:
                self.assertNotIn("private", probe.live_summary())
                self.assertTrue(all(c.args[0] in ("ping", "probe_staging") for c in request.call_args_list))

    def test_diff_names_structure_changes(self):
        before = probe.clean(raw())
        after = raw("T")
        after["buttons"][0]["enabled"] = False
        after["buttons"].append(button("取消", PATH.replace("n[0]", "n[2]")))
        after["windows"].append({"path": "F0/W0", "class": "javax.swing.JDialog", "modal": True, "active": True})
        after["report"]["textOrdinal"] = 2
        lines = "\n".join(probe.diff(before, probe.clean(after)))
        for expected in ("仍為同一張", "Reportstatus：N → T", "按鈕「暫存」：可用 → 停用", "按鈕「取消」出現",
                         "出現對話框", "報告內容已改變", "Savedt：空白 → <excluded>"):
            self.assertIn(expected, lines)
        self.assertIn("跳列", "\n".join(probe.diff(before, probe.clean(raw(ordinal=2)))))

    def test_skeleton_is_never_verified(self):
        draft = probe.skeleton(probe.clean(raw()), probe.clean(raw("T")))
        self.assertIs(draft["verified"], False)
        self.assertEqual(draft["checks"], [])
        self.assertEqual(draft["button"]["path"], PATH)
        self.assertEqual((draft["statusAttr"], draft["stageableStatuses"], draft["stagedStatuses"]),
                         ("Reportstatus", ["N"], ["T"]))
        self.assertEqual(draft["guardAttrs"], {"Lockflag": ["0"]})
        self.assertEqual((draft["schema"], "templateSha256" in draft, len(draft["todo"])), (3, False, 1))
        self.assertEqual(draft["editor"], {"path": "F0/PohaiUndoableTextArea[0]", "class": "ui.PohaiUndoableTextArea",
                                           "caption": "Exam"})
        filled = raw()
        filled["report"].update(blank=False, pureTemplate=True)
        self.assertIn("空白", probe.skeleton(probe.clean(filled), probe.clean(raw("T")))["todo"][-1])
        from bridge import ris_staging
        with self.assertRaises(ValueError):
            ris_staging.parse_profile(draft)
        ris_staging.parse_profile(dict(draft, verified=True, checks=["probe", "step2", "step3"]))

    def test_skeleton_leaves_unclear_parts_empty(self):
        two = raw()
        two["buttons"].append(button(path=PATH.replace("n[0]", "n[4]")))
        self.assertEqual(probe.skeleton(probe.clean(two), probe.clean(raw("T")))["button"]["path"], "")
        for after in (raw(), raw("T", ordinal=2), raw("<len:9>"),
                      # M8: another RIS start, an old agent without one, or an order that was not identified.
                      raw("T", probeSession="6f" * 16), raw("T", probeSession=""), work("T", caseOrdinal=0),
                      work("T", pidMatches=False), work("T", rawAccessForm="other"), work("T", examDateValid=False),
                      work("T", rawAccessForm="blank", imageAccessForm="blank"), work("T", rawAccessForm="unknown"),
                      # N09: an agent whose number does not include the exam day.
                      work("T", ordinalHasExamDate=False)):
            draft = probe.skeleton(probe.clean(raw()), probe.clean(after))
            self.assertEqual((draft["statusAttr"], draft["stagedStatuses"]), ("", []))
            self.assertGreater(len(draft["todo"]), 1)

    def test_skeleton_needs_the_whole_identity_of_button_and_editor(self):
        hidden = raw()
        hidden["buttons"][0]["tooltip"] = "合成醫師 0012345"
        draft = probe.skeleton(probe.clean(hidden), probe.clean(raw("T")))
        self.assertIn("tooltip 已遮蔽", "\n".join(draft["todo"]))
        from bridge import ris_staging
        with self.assertRaises(ValueError):
            ris_staging.parse_profile(dict(draft, verified=True, checks=["probe", "step2", "step3"]))
        for change, path in (({"path": "F0/Other[0]"}, ""), ({"found": False}, ""), ({"caption": "History"}, "")):
            after = raw("T")
            after["report"].update(change)
            self.assertEqual(probe.skeleton(probe.clean(raw()), probe.clean(after))["editor"]["path"], path)
        both = raw(), raw("T")
        for doc in both:
            doc["report"]["caption"] = "合成標題 0012345"
        draft = probe.skeleton(*map(probe.clean, both))
        self.assertEqual((draft["editor"]["caption"], bool(draft["editor"]["path"])), ("", True))
        self.assertIn("沒有可辨識的標題", "\n".join(draft["todo"]))

    def test_diff_of_two_ris_sessions_claims_nothing(self):
        text = "\n".join(probe.diff(probe.clean(raw()), probe.clean(raw("T", probeSession="6f" * 16))))
        self.assertIn("無法判斷是否為同一張", text)
        self.assertIn("無法比較", text)
        self.assertNotIn("仍為同一張", text)
        self.assertNotIn("報告內容相同", text)

    def test_diff_and_skeleton_share_one_rule_for_the_same_order(self):
        """N09, M8: a number alone is not enough, and diff may not be laxer than skeleton."""
        for change in ({"pidMatches": False}, {"examDateValid": False}, {"rawAccessForm": "other"}, {"caseOrdinal": 0},
                       {"rawAccessForm": "blank", "imageAccessForm": "blank"}, {"ordinalHasExamDate": False}):
            for pair in ((raw(), work("T", **change)), (work("N", **change), raw("T"))):
                before, after = map(probe.clean, pair)
                text = "\n".join(probe.diff(before, after))
                self.assertIn("無法判斷是否為同一張", text, change)
                self.assertNotIn("仍為同一張", text)
                self.assertEqual(probe.skeleton(before, after)["statusAttr"], "")

    def test_command_line(self):
        with tempfile.TemporaryDirectory() as folder:
            before, after, out = (Path(folder) / n for n in ("a.json", "b.json", "p.json"))
            for path, reply in ((before, raw()), (after, raw("T"))):
                with patch.object(probe.ris, "_request", side_effect=[PING, dict(reply, patientId="0012345")]):
                    self.assertEqual(self.run_cli("snapshot", path)[0], 0)
                self.assertNotIn("0012345", path.read_text(encoding="utf-8"))
            kept = before.read_bytes()
            with patch.object(probe.ris, "_request", side_effect=[PING, raw("X")]):
                self.assertEqual(self.run_cli("snapshot", before)[0], 1)
            self.assertEqual(before.read_bytes(), kept)
            self.assertIn("N → T", self.run_cli("diff", before, after)[1])
            self.assertIn("暫存候選", self.run_cli("summary", before)[1])
            self.assertEqual(self.run_cli("skeleton", before, after, "-o", out)[0], 0)
            self.assertIs(json.loads(out.read_text(encoding="utf-8"))["verified"], False)
            out.write_text("{}", encoding="utf-8")
            self.assertEqual(self.run_cli("diff", before, out)[0], 1)

    def test_main_window_offers_the_check(self):
        source = Path(probe.__file__).with_name("ris_probe.py").read_text(encoding="utf-8")
        self.assertIn('text="RIS 暫存結構"', source)
        self.assertIn("ris_staging_probe.live_summary", source)


if __name__ == "__main__":
    unittest.main()
