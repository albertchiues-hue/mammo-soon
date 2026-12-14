import io
from contextlib import redirect_stdout
from unittest import TestCase
from unittest.mock import MagicMock, patch

import pacs_switch as switch

CANDS = [("0291880", "A12345"), ("0300001", "B22222")]


def fake_process(lines):
    proc = MagicMock()
    proc.stdout = iter(lines)
    proc.wait.return_value = 0
    return proc


class PacsSwitchTest(TestCase):
    def run_main(self, areas, cands=CANDS, lines=("READY rows=3\n",), answer="RUN"):
        out = io.StringIO()
        with patch.object(switch, "load_candidates", return_value=list(cands)), \
                patch.object(switch, "g3_window_classes", side_effect=lambda t: t.extend(areas)), \
                patch.object(switch.subprocess, "Popen", return_value=fake_process(list(lines))) as popen, \
                patch("builtins.input", return_value=answer), redirect_stdout(out):
            code = switch.main(["pacs_switch.py", "list.xls"])
        return code, out.getvalue(), popen

    def test_switch_never_puts_ids_on_argv(self):
        code, out, popen = self.run_main([10])
        args = popen.call_args.args[0]
        self.assertEqual(args[-1], "10")
        self.assertFalse(any("0291880" in a or "A12345" in a for a in args))
        written = "".join(c.args[0] for c in popen.return_value.stdin.write.call_args_list)
        self.assertEqual(written, "CAND 0291880 A12345\nCAND 0300001 B22222\nEND\nRUN\n")
        self.assertNotIn("0291880", out)

    def test_answer_is_forwarded_only_after_ready(self):
        code, out, popen = self.run_main([10], lines=("STOP InvalidOperationException CHECK_x_1\n",))
        written = "".join(c.args[0] for c in popen.return_value.stdin.write.call_args_list)
        self.assertNotIn("RUN", written)
        self.assertIn("STOP", out)

    def test_switch_stops_without_unique_area(self):
        for areas in ([], [10, 11]):
            code, out, popen = self.run_main(areas)
            popen.assert_not_called()
            self.assertIn("STOP expected one visible G3PACS query area", out)
            self.assertNotEqual(code, 0)

    def test_bad_worklist_never_echoes_details(self):
        out = io.StringIO()
        with patch.object(switch, "load_candidates", side_effect=ValueError("0291880")), \
                patch.object(switch.subprocess, "Popen") as popen, redirect_stdout(out):
            code = switch.main(["pacs_switch.py", "list.xls"])
        popen.assert_not_called()
        self.assertIn("STOP worklist", out.getvalue())
        self.assertNotIn("0291880", out.getvalue())
        self.assertNotEqual(code, 0)

    def test_empty_worklist_stops(self):
        code, out, popen = self.run_main([10], cands=[])
        popen.assert_not_called()
        self.assertIn("STOP worklist", out)
