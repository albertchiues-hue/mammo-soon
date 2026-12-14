// Explicit single-run trial: switch G3PACS to one patient from the RIS worklist,
// verify the list across systems, read one report, then switch back.
// Candidates arrive on stdin ("CAND <id> <accession>" lines, then "END").
// Output is counts and flags only: never IDs, accessions or report text.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Text;
using System.Threading;
using System.Windows.Automation;

sealed class PacsSwitch : PacsSession
{
    const int SettleMs = 8000, TriesForReport = 3;
    // After switching back, look again this long later: a slow query for the other
    // patient could still land after the original list was matched.
    const int RecheckMs = 2500, RecheckAfterTimeoutMs = 6000;

    string originalPatient, original, targetId, targetAcc;
    HashSet<string> originalSet;

    PacsSwitch(IntPtr client) : base(client)
    {
        // Strict for the original patient; lenient only after RUN (see Run).
        readMs = 10000;
    }

    void Prepare(List<KeyValuePair<string,string>> cands)
    {
        patient = Id(Field());
        originalPatient = patient;
        var map = Snapshot();
        originalSet = new HashSet<string>(map.Keys);
        expected = originalSet;
        original = Selected(map);
        Check(original.Length >= 5 && ReadStable(original));
        foreach (var c in cands)
            if (c.Key.TrimStart('0') != patient.TrimStart('0')) { targetId = c.Key; targetAcc = c.Value; break; }
        Check(targetId != null);
        Console.WriteLine("READY rows={0} patient_match=true original_report_verified=true target_selected=true", map.Count);
    }

    // Write `id` into the patient box, press Enter there, and wait until every row
    // belongs to `id`, none is in `avoid`, `mustContain` is listed and, if given,
    // the accession set equals `exact`.
    List<KeyValuePair<string,AutomationElement>> QueryFor(string id, HashSet<string> avoid,
                                                          string mustContain, HashSet<string> exact)
    {
        CheckLayout();
        var edit = Field();
        Check(Id(edit) == patient);
        ((ValuePattern)edit.GetCurrentPattern(ValuePattern.Pattern)).SetValue(id);
        var handle = PatientBox(edit, id);
        patient = id;
        expected = exact;
        allowAmbiguous = exact == null;
        PressEnter(handle);
        var timer = Stopwatch.StartNew();
        string last = "none";
        while (true) {
            Thread.Sleep(300);
            try {
                var rows = Rows();
                bool ok = rows.FindAll(r => r.Key == mustContain).Count == 1;
                if (avoid != null) foreach (var r in rows) if (avoid.Contains(r.Key)) ok = false;
                if (ok) return rows;
                last = "set_mismatch";
            } catch (InvalidOperationException e) {
                // List not updated yet, or still showing the previous patient.
                last = (e.Message ?? "").StartsWith("CHECK_") ? e.Message : "other";
            } catch (ElementNotAvailableException) {
                last = "element_gone";
            }
            if (timer.ElapsedMilliseconds >= SettleMs) {
                Console.WriteLine("WAIT timeout {0} last={1}", Tally(id, avoid ?? exact, mustContain), last);
                Check(false);
            }
        }
    }

    int Run()
    {
        bool switched = false, reportOk = false, noneOther = false, restored = false;
        // Other patients' lists may repeat or omit an accession (seen live).
        // READY can remain open for minutes. Never overwrite a changed screen.
        Check(Selected(Snapshot()) == original && ReadStable(original));
        try {
            var rows = QueryFor(targetId, originalSet, targetAcc, null);
            switched = true;
            var usable = Selectable(rows);
            Console.WriteLine("SWITCH rows={0} selectable={1} patient_match=true old_rows_gone=true xls_accession_found=true",
                              rows.Count, usable.Count);
            int tried = 0;
            foreach (var r in usable) {
                if (r.Key == targetAcc) continue;
                if (tried == TriesForReport) break;
                ++tried;
                if (ShowReport(r.Key)) { reportOk = true; break; }
            }
            // Only the pending exam is listed: nothing older to read, which is fine.
            noneOther = !rows.Exists(r => r.Key != targetAcc);
            Console.WriteLine("REPORT tried={0} verified={1} none_other={2} none_selectable={3}",
                              tried, reportOk, noneOther, tried == 0 && !noneOther);
        } catch (Exception e) {
            Console.WriteLine(StopLine(e));
        } finally {
            try {
                QueryFor(originalPatient, null, original, originalSet);
                Console.WriteLine("RESTORE patient=true set_match=true target_query_timed_out={0}", !switched);
                bool report = ShowReport(original);
                int wait = switched ? RecheckMs : RecheckAfterTimeoutMs;
                Thread.Sleep(wait);
                Rows();
                Check(Selected(Snapshot()) == original);
                report = report && ReadStable(original);
                restored = report;
                Console.WriteLine("RESTORE report_verified={0} still_original_after_ms={1}", report, wait);
            } catch (Exception e) {
                Console.WriteLine("RESTORE unconfirmed: check which patient G3PACS shows");
                Console.WriteLine(StopLine(e));
            }
        }
        return switched && (reportOk || noneOther) && restored ? 0 : 5;
    }

    static List<KeyValuePair<string,string>> ReadCandidates()
    {
        var cands = new List<KeyValuePair<string,string>>();
        for (string line; (line = Console.ReadLine()) != null && line != "END"; ) {
            var parts = line.Split(' ');
            Check(parts.Length == 3 && parts[0] == "CAND" && ValidId(parts[1]) && parts[2].Length >= 5);
            cands.Add(new KeyValuePair<string,string>(parts[1], parts[2]));
        }
        Check(cands.Count > 0 && cands.Count <= 2);
        return cands;
    }

    static int Main(string[] args)
    {
        try {
            Console.InputEncoding = new UTF8Encoding(false);
            Console.OutputEncoding = new UTF8Encoding(false);
            long h;
            if (args.Length != 1 || !long.TryParse(args[0], out h)) return 2;
            var cands = ReadCandidates();
            var t = new PacsSwitch(new IntPtr(h));
            t.Prepare(cands);
            Console.Out.Flush();
            var timer = Stopwatch.StartNew();
            if (Console.ReadLine() != "RUN" || timer.Elapsed.TotalSeconds > 180) {
                Console.WriteLine("CANCELLED no PACS action taken");
                return 3;
            }
            // From here on Ctrl+C must not skip switching PACS back.
            Console.CancelKeyPress += (s, e) => { e.Cancel = true; };
            return t.Run();
        } catch (Exception e) {
            Console.WriteLine(StopLine(e));
            return 4;
        }
    }
}
