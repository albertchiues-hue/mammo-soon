import unittest
from unittest.mock import patch
from types import SimpleNamespace

import xlrd

from worklist_xls import inspect_xls, summarize_sheet


class Sheet:
    def __init__(self, *rows):
        self.rows = rows
        self.nrows = len(rows)
        self.ncols = max(map(len, rows))

    def row(self, index):
        return [SimpleNamespace(value=v, ctype=xlrd.XL_CELL_TEXT if isinstance(v, str)
                                else xlrd.XL_CELL_NUMBER) for v in self.rows[index]]

    def row_values(self, index):
        return self.rows[index]


class XlsTest(unittest.TestCase):
    def test_header_and_blanks(self):
        result = summarize_sheet(Sheet(["private-title"],
            ["檢查名稱", "病歷號", "檢查日", "檢單號"],
            ["private-exam", "000007", "private-date", "private-id"], [],
            ["private-exam", "000008", " "]))
        self.assertIn("2 筆非空白列", result)
        self.assertIn("病歷號　第 2 欄，空白或錯誤 0 筆", result)
        self.assertIn("檢查單號　第 4 欄，空白或錯誤 1 筆", result)
        self.assertIn("檢查日期　第 3 欄，空白或錯誤 1 筆", result)
        self.assertNotIn("private", result)
        self.assertNotIn("000007", result)
        self.assertNotIn("前導零", result)

    def test_duplicate_missing_and_nontext(self):
        result = summarize_sheet(Sheet(["病歷號", "檢查單號", "檢查日期", "檢查日期"],
                                       [123456, "private", "", ""]))
        self.assertIn("多個候選", result)
        self.assertIn("檢查名稱　未辨識", result)
        self.assertIn("前導零", result)
        self.assertNotIn("123456", result)

    def test_unrecognized_and_bad_files(self):
        self.assertIn("無法辨識", summarize_sheet(Sheet(["private"])))
        with patch("pathlib.Path.open") as source:
            source.return_value.__enter__.return_value.read.return_value = b"private"
            result = inspect_xls("private.xls")
        self.assertIn("無法辨識", result)
        self.assertNotIn("private", result)



class CandidatesTest(unittest.TestCase):
    def test_candidates_order_and_dedupe(self):
        from worklist_xls import candidates
        sheet = Sheet(["病歷號", "檢單號"], ["0291880", "A12345"], ["0291880", "A12346"],
                      ["0300001", "B22222"], ["0400002", "C33333"])
        self.assertEqual(candidates(sheet), [("0291880", "A12345"), ("0300001", "B22222")])

    def test_candidates_skip_invalid(self):
        from worklist_xls import candidates
        sheet = Sheet(["private-title"], ["檢查名稱", "病歷號", "檢單號"],
                      ["x", "abc", "A12345"], ["x", "", "A12345"], ["x", "0000", "A12345"],
                      ["x", "500001", "A1"], ["x", "700003", "A 12345"], ["x", 291880.0, "D44444"], ["x", "600002", 77777.0], ["x", "600003", "E55555"])
        # Numeric cells may have lost leading zeros (0291880 -> 291880.0): skipped.
        self.assertEqual(candidates(sheet), [("600003", "E55555")])

    def test_candidates_requires_unique_columns(self):
        from worklist_xls import candidates
        with self.assertRaises(ValueError):
            candidates(Sheet(["病歷號", "病歷號碼", "檢單號"], ["1234", "1234", "A12345"]))
        with self.assertRaises(ValueError):
            candidates(Sheet(["檢查名稱", "病歷號"], ["x", "1234"]))
