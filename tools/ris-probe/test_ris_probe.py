import unittest
from unittest.mock import call, patch

import ris_probe as probe


def component(path, text="", editable=False, field=True):
    return dict(path=path, text=text, textLen=len(text), editable=editable,
                isTextInput=field, windowTitle="private-title", name="private-name")


ROOT = "F0/W0/JRootPane[0]/JPanel[0]"
PANEL = component(ROOT + "/ViewHistoryReportDialog$PatientBasicPanel[0]/PohaiTextField[0]", "private-id")
AREA = ROOT + "/JScrollPane[0]/JViewport[0]/PohaiTextArea[0]"
MAIN = component(AREA.replace("/W0", ""), "BI-RADS private-current", True)
TABLE = component("F0/ReportMainPanel$2[0]", "rows=8,cols=4,selRow=4", field=False)
PING = dict(ok=True, agentVersion=3)


def reply(*components):
    return dict(ok=True, components=list(components))


class ProbeTest(unittest.TestCase):
    def test_worklist_and_export_hint_only_in_its_own_panel(self):
        base = "F0/JRootPane[0]/ReportWorkListPanel[0]/"
        table = component(base + "JViewport[0]/ReportWorkListPanel$2[0]",
                          "rows=16,cols=31,selRow=0", field=False)
        button = component(base + "PohaiButton[0]", "匯出 private", field=False)
        button["class"] = "ui.PohaiButton"
        with patch.object(probe, "_request", side_effect=[PING, reply(table, button)]) as request:
            result = probe.diagnose()
        self.assertEqual(request.call_args_list, [call("ping"), call("inspect", mask=True)])
        self.assertIn("RIS 待報告清單　16 列 × 31 欄　選取第 1 列", result)
        self.assertIn("未執行匯出", result)
        self.assertNotIn("private", result)
        for other in (dict(button, path=button["path"].replace("F0", "F1")),
                      dict(button, text="輸出"), dict(button, isTextInput=True)):
            self.assertNotIn("匯出", probe.summarize([table, other]))

    def test_unknown_table_is_not_labeled_by_row_or_column_count(self):
        other = component("F0/Other[0]", "rows=16,cols=31,selRow=-1", field=False)
        result = probe.summarize([other, TABLE])
        self.assertIn("可見表格　16 列 × 31 欄　未選取", result)
        self.assertIn("右側歷史表格", result)
        self.assertNotIn("RIS 待報告清單", result)

    def test_masked_by_default(self):
        with patch.object(probe, "_request", side_effect=[PING, reply(
                TABLE, PANEL, MAIN, component(AREA, "<len:12>"))]) as request:
            result = probe.diagnose()
        self.assertEqual(request.call_args_list, [call("ping"), call("inspect", mask=True)])
        self.assertIn("8 列 × 4 欄", result)
        self.assertIn("第 5 列", result)
        self.assertIn("尚未檢查", result)
        self.assertNotIn("private", result)

    def test_scan_only_inside_history_window(self):
        for text in ("BI-RADS 2", "ＢＩ－ＲＡＤＳ", "bi rads", "BI‑RADS", "BIRADS"):
            with self.subTest(text=text), patch.object(probe, "_request", side_effect=[
                    PING, reply(PANEL, component(AREA, "<len:12>")),
                    reply(PANEL, MAIN, component(AREA, "private-body " + text))]) as request:
                result = probe.diagnose(True)
                self.assertIn("，找到 BI-RADS", result)
                self.assertNotIn("private", result)
                self.assertNotIn("BI-RADS 2", result)
                self.assertEqual(request.call_args_list, [call("ping"), call("inspect", mask=True),
                                                          call("inspect", mask=False)])

    def test_ignore_other_windows_and_editable_fields(self):
        result = probe.summarize([PANEL, MAIN, component(AREA, "normal"),
                                  component(AREA.replace("W0", "W1"), "BI-RADS"),
                                  component(AREA, "BI-RADS", True)], True)
        self.assertIn("未找到 BI-RADS", result)

    def test_no_unmasked_request_without_one_nonempty_history(self):
        other = dict(PANEL, path=PANEL["path"].replace("W0", "W1"))
        for data in [reply(MAIN), reply(PANEL, component(AREA)), reply(PANEL, other, component(AREA, "x")),
                     reply(PANEL, component(AREA, "x", True)), reply(PANEL, MAIN)]:
            with patch.object(probe, "_request", side_effect=[PING, data]) as request:
                self.assertNotIn("可讀取舊報告內文", probe.diagnose(True))
                self.assertEqual(request.call_args_list, [call("ping"), call("inspect", mask=True)])

    def test_no_false_success_for_masked_or_disappearing_report(self):
        masked = reply(PANEL, component(AREA, "<len:10>"))
        for response in (masked, reply(MAIN), dict(ok=False, error="private")):
            with patch.object(probe, "_request", side_effect=[PING, masked, response]):
                result = probe.diagnose(True)
                self.assertNotIn("可讀取舊報告內文", result)
                self.assertNotIn("private", result)

    def test_untrusted_labels_and_errors(self):
        for response in (OSError("private"), ValueError("private"), {"ok": False, "error": "private"},
                         reply(component("private", "rows=2,cols=1,selRow=0 private", field=False))):
            with patch.object(probe, "_request", side_effect=[PING, response]):
                result = probe.diagnose()
                self.assertNotIn("private", result)
                self.assertNotIn("列 ×", result)


if __name__ == "__main__":
    unittest.main()
