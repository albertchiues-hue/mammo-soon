"""Single-run G3PACS patient-switch trial driven by a RIS worklist XLS.

Usage: py -3.11 -B tools/ris-probe/pacs_switch.py <worklist.xls>

Patient IDs and accessions go to PacsSwitch.exe on stdin, never on the command
line, and are never printed. The user's answer is forwarded only after READY.
"""
import io
from pathlib import Path
import subprocess
import sys

import xlrd

from pacs_probe import g3_window_classes
from worklist_xls import MAX_BYTES, candidates

EXE = Path(__file__).resolve().parents[2] / "build" / "ris-probe" / "PacsSwitch.exe"


def load_candidates(path):
    with Path(path).open("rb") as source:
        data = source.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("size")
    with xlrd.open_workbook(file_contents=data, logfile=io.StringIO(),
                            on_demand=True, ragged_rows=True) as book:
        if book.nsheets != 1:
            raise ValueError("sheets")
        return candidates(book.sheet_by_index(0))


def main(argv):
    try:
        return _run(argv)
    except (OSError, EOFError, UnicodeError):
        print("STOP PACS 工具通訊中斷，請確認目前病人與報告。")
        return 1


def _run(argv):
    if len(argv) != 2:
        print("usage: pacs_switch.py <worklist.xls>")
        return 2
    try:
        cands = load_candidates(argv[1])
    except Exception:
        # xlrd and our own errors may carry cell values: print a fixed line only.
        cands = None
    if not cands:
        print("STOP worklist unreadable or has no usable 病歷號/檢單號 rows")
        return 1
    areas = []
    g3_window_classes(areas)
    if len(areas) != 1:
        print("STOP expected one visible G3PACS query area")
        return 1
    proc = subprocess.Popen([str(EXE), str(areas[0])], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, text=True, encoding="utf-8")
    for pid, acc in cands:
        proc.stdin.write(f"CAND {pid} {acc}\n")
    proc.stdin.write("END\n")
    proc.stdin.flush()
    lines = iter(proc.stdout)
    while True:
        try:
            line = next(lines)
        except StopIteration:
            break
        except KeyboardInterrupt:
            # The exe ignores Ctrl+C after RUN so that it always switches PACS back.
            print("仍在執行：程式會先換回原病人再結束，請稍候。", flush=True)
            continue
        print(line, end="", flush=True)
        if line.startswith("READY"):
            answer = input("確認畫面後輸入大寫 RUN 開始，其他輸入取消：").strip()
            proc.stdin.write(answer + "\n")
            proc.stdin.close()
    return proc.wait()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
