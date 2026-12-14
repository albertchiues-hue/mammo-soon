from unittest import TestCase
from unittest.mock import patch

import pacs_probe as probe


class PacsProbeTest(TestCase):
    def test_shapes_only(self):
        groups = [["edit", "syslistview32", "sysheader32", "private"], ["syslistview32"]]
        result = probe.summarize_pacs(groups, [(1, 16), (0, 5)])
        self.assertIn("2 個可見視窗", result)
        self.assertIn("1 列 × 16 欄", result)
        self.assertIn("0 列 × 5 欄", result)
        self.assertNotIn("private", result)

    def test_unknown_is_not_empty(self):
        result = probe.summarize_pacs([["syslistview32"]], [(None, None)])
        self.assertIn("未知 列 × 未知 欄", result)
        self.assertNotIn("0 列", result)

    def test_missing_and_failed_are_distinct(self):
        with patch.object(probe, "g3_window_classes", return_value=([], [])):
            self.assertIn("未辨識", probe.inspect_pacs())
        with patch.object(probe, "g3_window_classes", side_effect=OSError("private")):
            result = probe.inspect_pacs()
            self.assertIn("無法檢查", result)
            self.assertNotIn("private", result)


    def test_column_statistics_only(self):
        result = probe.summarize_columns(b"120 100 97 65 99 88 94\r\n")
        self.assertIn("前 100 列", result)
        self.assertIn("94 筆可解析日期", result)
        self.assertIn("檢查描述　65", result)
        for data in [b"2 3 1 1 1 0 0", b"1 1 0 1 1 1 1", b"private"]:
            with self.assertRaises(ValueError):
                probe.summarize_columns(data)

    def test_no_reader_for_missing_or_ambiguous_lists(self):
        for handles in [[], [1, 2]]:
            with patch.object(probe, "g3_window_classes", side_effect=lambda t: t.extend(handles)), \
                    patch.object(probe.subprocess, "run") as reader:
                self.assertIn("找不到唯一的 G3PACS 查詢區", probe.inspect_columns())
                reader.assert_not_called()

    def test_reader_failure_never_echoes_details(self):
        with patch.object(probe, "g3_window_classes", side_effect=lambda t: t.append(10)), \
                patch.object(probe.subprocess, "run", side_effect=OSError("private")):
            self.assertNotIn("private", probe.inspect_columns())


    def test_report_returns_only_fixed_summary(self):
        self.assertIn("多行", probe.summarize_report(b"1 1\r\n"))
        self.assertIn("未找到", probe.summarize_report(b"0 0"))
        for data in (b"1 private", b"1 1 more", b"1 2", b""):
            with self.assertRaises(ValueError):
                probe.summarize_report(data)

    def test_report_requires_separate_request(self):
        with patch.object(probe, "g3_window_classes", side_effect=lambda t: t.append(10)), \
                patch.object(probe.subprocess, "run") as run:
            run.return_value.returncode = 8
            self.assertIn("無法唯一辨識", probe.inspect_columns(report=True))
            self.assertEqual(run.call_args.args[0][-1], "report")
            run.return_value.returncode = 5
            self.assertIn("選取列改變", probe.inspect_columns())
            self.assertNotIn("report", run.call_args.args[0])


    def test_column_error_messages_are_structural(self):
        with patch.object(probe, "g3_window_classes", side_effect=lambda t: t.append(10)), \
                patch.object(probe.subprocess, "run") as run:
            run.return_value.returncode = 3
            self.assertIn("找不到作用中的 PACS 查詢清單", probe.inspect_columns())
        for handles in [[], [1, 2]]:
            with patch.object(probe, "g3_window_classes", side_effect=lambda t: t.extend(handles)):
                self.assertNotIn("16 欄", probe.inspect_columns())
