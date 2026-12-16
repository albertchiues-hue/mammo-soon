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


class Interrupted:
    """stdout that raises Ctrl+C once, then keeps delivering the exe's lines."""
    def __init__(self, lines):
        self.lines, self.fired = list(lines), False

    def __iter__(self):
        return self

    def __next__(self):
        if not self.fired:
            self.fired = True
            raise KeyboardInterrupt
        if not self.lines:
            raise StopIteration
        return self.lines.pop(0)


class InterruptTest(TestCase):
    def test_ctrl_c_keeps_relaying_until_restore(self):
        proc = fake_process([])
        proc.stdout = Interrupted(["READY rows=3\n", "RESTORE patient=true\n"])
        out = io.StringIO()
        with patch.object(switch, "load_candidates", return_value=list(CANDS)), \
                patch.object(switch, "g3_window_classes", side_effect=lambda t: t.extend([10])), \
                patch.object(switch.subprocess, "Popen", return_value=proc), \
                patch("builtins.input", return_value="RUN"), redirect_stdout(out):
            switch.main(["pacs_switch.py", "list.xls"])
        self.assertIn("RESTORE patient=true", out.getvalue())
        self.assertIn("換回原病人", out.getvalue())
