// Batch prior lookup for the prior-sync window (right-pc/bridge/prior_batch.py).
// For each worklist patient: empty the other query fields, search G3PACS by 病例號
// only, list MG studies dated before this exam and read up to ReadLimit of their
// reports. No patient needs to be open beforehand, and PACS is left on the last
// patient afterwards (nothing is switched back).
//
// stdin : "CASE <i> <病歷號> <YYYYMMDD>" lines, "END", then "RUN" after READY.
// stdout: READY / CASE <i> start|done <n>|failed <code> /
//         PRIOR <i> <YYYYMMDD> reported <BI-RADS category or -> <base64 UTF-8 Impression or -> |
//         PRIOR <i> <YYYYMMDD> unread / STOP ... / DONE
// Reports are graded here (BiRads.cs). Only the category and the Impression
// section go to the parent process, over the pipe; the rest of the report is
// never written out. IDs and accessions are never written out.
// `PacsBatch.exe --selftest` checks the BI-RADS rules on synthetic text only.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Automation;

sealed class PacsBatch : PacsSession
{
    const int SettleMs = 30000, ReadLimit = 3, MaxCases = 300;
    static readonly string[] DateFormats = { "yyyyMMdd", "yyyy/M/d", "yyyy-M-d", "yyyy.M.d" };

    HashSet<string> listed;   // accessions of the list as last verified, or null
    const string Modality = "MG";

    struct Case { public string Id; public DateTime Exam; }

    PacsBatch(IntPtr client) : base(client)
    {
        readMs = 10000;
    }

    static List<Case> ReadCases()
    {
        var cases = new List<Case>();
        for (string line; (line = Console.ReadLine()) != null && line != "END"; ) {
            var p = line.Split(' ');
            Check(p.Length == 4 && p[0] == "CASE" && p[1] == cases.Count.ToString(CultureInfo.InvariantCulture)
                  && ValidId(p[2]));
            DateTime exam;
            Check(DateTime.TryParseExact(p[3], "yyyyMMdd", CultureInfo.InvariantCulture, DateTimeStyles.None, out exam));
            cases.Add(new Case { Id = p[2], Exam = exam });
        }
        Check(cases.Count > 0 && cases.Count <= MaxCases);
        return cases;
    }

    static DateTime? Day(string cell)
    {
        var text = (cell ?? "").Trim().Split(' ')[0];
        DateTime d;
        if (DateTime.TryParseExact(text, DateFormats, CultureInfo.InvariantCulture, DateTimeStyles.None, out d)) return d;
        return null;
    }

    static bool IsMammo(string modality)
    {
        foreach (var part in Regex.Split(modality ?? "", "[^A-Za-z]+"))
            if (String.Equals(part, "MG", StringComparison.OrdinalIgnoreCase)) return true;
        return false;
    }

    static string Code(Exception e)
    {
        string m = e.Message ?? "";
        return m.StartsWith("CHECK_") || m.StartsWith("LOCATE_") ? m : e.GetType().Name;
    }

    static string Value(AutomationElement field)
    {
        return (((ValuePattern)field.GetCurrentPattern(ValuePattern.Pattern)).Current.Value ?? "").Trim();
    }

    // Only the screen is checked: one query screen, one worklist with the needed
    // columns and exactly one query field set to 病例號. Its value may be anything.
    void Prepare(int count)
    {
        CheckLayout();
        patient = Value(Field());
        bool modality = false;
        foreach (var line in PacsLocate.DescribeQuery(list))
            if (line.StartsWith("FIELD label=[" + PacsLocate.ModalityKey + "]") || line.StartsWith("FIELD label=[*" + PacsLocate.ModalityKey + "]"))
                modality = true;
        Console.WriteLine("READY cases={0} patient_field=true modality_field={1}", count, modality);
    }

    // Search `id` by 病例號 alone and wait until every listed row is that patient's,
    // none of `avoid` is listed and, if given, `mustContain` is listed once.
    List<KeyValuePair<string,AutomationElement>> QueryFor(string id, HashSet<string> avoid, string mustContain)
    {
        CheckLayout();
        var edit = Field();
        Check(Value(edit) == patient);   // nobody typed into PACS since our last step
        if (!PacsLocate.ClearOthers(list, Modality))
            throw new InvalidOperationException("LOCATE_MODALITY");
        ((ValuePattern)edit.GetCurrentPattern(ValuePattern.Pattern)).SetValue(id);
        var handle = PatientBox(edit, id);
        patient = id;
        expected = null;
        allowAmbiguous = true;
        PressEnter(handle);
        var timer = Stopwatch.StartNew();
        while (true) {
            Thread.Sleep(300);
            try {
                var rows = Rows();
                bool ok = mustContain == null || rows.FindAll(r => r.Key == mustContain).Count == 1;
                if (avoid != null) foreach (var r in rows) if (avoid.Contains(r.Key)) ok = false;
                if (ok) {
                    listed = new HashSet<string>();
                    foreach (var r in rows) listed.Add(r.Key);
                    return rows;
                }
            } catch (InvalidOperationException) {
                // Not updated yet, still the previous patient, or empty.
            } catch (ElementNotAvailableException) {
            }
            if (timer.ElapsedMilliseconds >= SettleMs)
                // Counts only (see Tally): why the list never became this patient's.
                throw new InvalidOperationException("CHECK_timeout " + Tally(id, avoid, mustContain ?? ""));
        }
    }

    // MG studies older than the exam, newest first: day -> a selectable accession or null.
    List<KeyValuePair<DateTime,string>> Priors(List<KeyValuePair<string,AutomationElement>> rows, DateTime exam)
    {
        var usable = new HashSet<string>();
        foreach (var r in Selectable(rows)) usable.Add(r.Key);
        var byDay = new SortedDictionary<DateTime,string>(Comparer<DateTime>.Create((a, b) => b.CompareTo(a)));
        for (int i = 0; i < rows.Count; ++i) {
            Check(Text(i, "流水單號") == rows[i].Key);
            Check(IsMammo(Text(i, "儀器")));
            var day = Day(Text(i, "檢查日期"));
            Check(day.HasValue);
            if (day.Value >= exam) continue;
            string acc = usable.Contains(rows[i].Key) ? rows[i].Key : null;
            if (!byDay.ContainsKey(day.Value)) byDay[day.Value] = acc;
            else byDay[day.Value] = null; // Same day, multiple studies: review manually.
        }
        return new List<KeyValuePair<DateTime,string>>(byDay);
    }

    void LookUp(int index, Case c)
    {
        Console.WriteLine("CASE {0} start", index);
        Console.Out.Flush();
        List<KeyValuePair<string,AutomationElement>> rows;
        try {
            rows = QueryFor(c.Id, c.Id == patient ? null : listed, null);
        } catch (InvalidOperationException e) {
            if ((e.Message ?? "").StartsWith("LOCATE_")) throw;   // screen changed: stop the batch
            Console.WriteLine("CASE {0} failed {1}", index, Code(e));
            return;
        }
        try {
            var priors = Priors(rows, c.Exam);
            int read = 0;
            foreach (var p in priors) {
                string day = p.Key.ToString("yyyyMMdd", CultureInfo.InvariantCulture);
                if (p.Value != null && read < ReadLimit) {
                    ++read;
                    if (ShowReport(p.Value) && !String.IsNullOrEmpty(stableText)) {
                        var grade = BiRads.Of(stableText);
                        var impression = BiRads.Impression(stableText);
                        stableText = null;
                        Console.WriteLine("PRIOR {0} {1} reported {2} {3}", index, day, grade.Length > 0 ? grade : "-",
                            impression.Length > 0 ? Convert.ToBase64String(Encoding.UTF8.GetBytes(impression)) : "-");
                        continue;
                    }
                }
                Console.WriteLine("PRIOR {0} {1} unread", index, day);
            }
            var current = Rows();
            Check(current.Count == rows.Count);
            for (int i = 0; i < rows.Count; ++i) Check(current[i].Key == rows[i].Key);
            var confirmed = Priors(current, c.Exam);
            Check(confirmed.Count == priors.Count);
            for (int i = 0; i < priors.Count; ++i) Check(confirmed[i].Equals(priors[i]));
            Console.WriteLine("CASE {0} done {1}", index, priors.Count);
        } catch (InvalidOperationException e) {
            if ((e.Message ?? "").StartsWith("LOCATE_")) throw;
            Console.WriteLine("CASE {0} failed {1}", index, Code(e));
        }
        Console.Out.Flush();
    }

    // A patient whose rows are already on screen is searched last, after another
    // patient's search has replaced the list. If the list still shows them then,
    // the search cannot be verified as fresh: report it as failed, never as a result.
    int Run(List<Case> cases)
    {
        try {
            var later = new List<int>();
            for (int i = 0; i < cases.Count; ++i) {
                if (ListShows(cases[i].Id)) later.Add(i);
                else LookUp(i, cases[i]);
            }
            foreach (int i in later) {
                if (ListShows(cases[i].Id)) {
                    Console.WriteLine("CASE {0} start", i);
                    Console.WriteLine("CASE {0} failed CHECK_stale_list", i);
                } else {
                    LookUp(i, cases[i]);
                }
            }
        } catch (Exception e) {
            Console.WriteLine(StopLine(e));
        }
        Console.WriteLine("DONE");
        Console.Out.Flush();
        return 0;
    }

    static int Main(string[] args)
    {
        try {
            Console.InputEncoding = new UTF8Encoding(false);
            Console.OutputEncoding = new UTF8Encoding(false);
            if (args.Length == 1 && args[0] == "--selftest") return BiRads.SelfTest();
            long h;
            if (args.Length == 2 && args[1] == "--fields" && long.TryParse(args[0], out h)) {
                // Read-only: describe the query fields and exit.
                var child = PacsLocate.ActiveChild(new IntPtr(h));
                var l = PacsLocate.List(child, PacsLocate.PatientKey, "流水單號", "檢查日期");
                foreach (var line in PacsLocate.DescribeQuery(l)) Console.WriteLine(line);
                return 0;
            }
            if (args.Length != 1 || !long.TryParse(args[0], out h)) return 2;
            var cases = ReadCases();
            var t = new PacsBatch(new IntPtr(h));
            t.Prepare(cases.Count);
            Console.Out.Flush();
            var timer = Stopwatch.StartNew();
            if (Console.ReadLine() != "RUN" || timer.Elapsed.TotalSeconds > 600) {
                Console.WriteLine("CANCELLED no PACS action taken");
                return 3;
            }
            Console.CancelKeyPress += (s, e) => { e.Cancel = true; };
            return t.Run(cases);
        } catch (Exception e) {
            Console.WriteLine(StopLine(e));
            return 4;
        }
    }
}
