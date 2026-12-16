// Explicit, single-patient integration test. This is NOT part of the read-only probe.
// No arbitrary patient input, no clipboard, no global key injection, no export.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Automation;

sealed class PacsTrial : PacsSession
{
    string original;
    int changes;

    PacsTrial(IntPtr client) : base(client)
    {
        minRows = 2;
    }

    void Prepare()
    {
        patient = Id(Field());
        var map = Snapshot();
        expected = new HashSet<string>(map.Keys);
        original = Selected(map);
        Check(original.Length > 0 && ReadStable(original));
        Console.WriteLine("READY rows={0} unique=true patient_match=true original_report_verified=true", map.Count);
    }

    // Passive mode. Compare dates only within the displayed patient's list.
    // This is a feasibility check, not identification of the current RIS order.
    int VerifyPrior()
    {
        patient = Id(Field());
        allowAmbiguous = true;
        var rows = Rows();
        var acc = Selected(Snapshot());
        Check(acc.Length >= 5);
        var grid = (GridPattern)list.GetCurrentPattern(GridPattern.Pattern);
        var names = new[] { "流水單號", "檢查日期", "儀器" };
        var cols = PacsLocate.Columns(list, names);
        DateTime latest = DateTime.MinValue, chosen = DateTime.MinValue;
        bool mg = false;
        for (int i = 0; i < rows.Count; i++) {
            string key = PacsLocate.CellText(grid, i, cols[0], names[0]);
            Check(key == rows[i].Key);
            var date = Regex.Split(PacsLocate.CellText(grid, i, cols[1], names[1]), @"[\sT]")[0];
            DateTime d;
            if (!DateTime.TryParseExact(date, new[] { "yyyyMMdd", "yyyy/M/d", "yyyy-M-d", "yyyy.M.d" },
                    CultureInfo.InvariantCulture, DateTimeStyles.None, out d)) continue;
            if (d > latest) latest = d;
            if (key == acc) {
                chosen = d;
                mg = String.Equals(PacsLocate.CellText(grid, i, cols[2], names[2]), "MG",
                                   StringComparison.OrdinalIgnoreCase);
            }
        }
        Check(chosen != DateTime.MinValue);
        bool stable = ReadStable(acc);
        Check(PacsLocate.SameColumns(PacsLocate.Columns(list, names), cols));
        var after = Rows();
        Check(after.Count == rows.Count);
        for (int i = 0; i < rows.Count; ++i) Check(after[i].Key == rows[i].Key);
        Check(Selected(Snapshot()) == acc);
        bool multiline = stable && (stableText.Contains("\n") || stableText.Contains("\r"));
        Console.WriteLine("PRIOR older_than_latest={0} modality_MG={1} report_verified={2} multiline={3}",
                          chosen < latest, mg, stable, multiline);
        return chosen < latest && multiline ? 0 : 5;
    }

    bool Search()
    {
        Check(Selected(Snapshot()) == original);
        var edit = Field();
        var handle = PatientBox(edit, patient);
        StructureChangedEventHandler handler = delegate(object sender, StructureChangedEventArgs args) {
            Interlocked.Increment(ref changes);
        };
        Automation.AddStructureChangedEventHandler(list, TreeScope.Subtree, handler);
        try {
            // Use the already verified, populated filter. No write to other criteria.
            Check(Id(edit) == patient);
            Interlocked.Exchange(ref changes, 0);
            PressEnter(handle);
            Console.WriteLine("QUERY submitted=true");
            bool transition = false;
            var timer = Stopwatch.StartNew();
            while (timer.ElapsedMilliseconds < 5500) {
                IntPtr count;
                if (SendMessageTimeoutW(hwnd, 0x1004, IntPtr.Zero, IntPtr.Zero, 2, 150, out count) != IntPtr.Zero) {
                    if (count.ToInt64() != expected.Count) transition = true;
                    else if (timer.ElapsedMilliseconds > 1400 && (transition || changes > 0)) break;
                }
                Thread.Sleep(15);
            }
            Thread.Sleep(400);
            Snapshot();
            Console.WriteLine("QUERY same_set=true count_transition={0} structure_change={1}",
                              transition, changes > 0);
            return transition || changes > 0;
        } finally {
            Automation.RemoveStructureChangedEventHandler(list, handler);
        }
    }

    int Run()
    {
        bool refresh = false, switched = false, verified = false, restored = false;
        try {
            refresh = Search();
            var map = Snapshot();
            string current = Selected(map);
            string other = null;
            foreach (var pair in map)
                if (pair.Key != original && pair.Key != current && !pair.Value.Current.IsOffscreen) {
                    other = pair.Key;
                    break;
                }
            Check(other != null);
            Select(other);
            switched = true;
            Console.WriteLine("SELECT changed=true");
            verified = ReadStable(other);
            Console.WriteLine("REPORT different_accession_verified={0}", verified);
        } finally {
            try {
                Select(original);
                restored = ReadStable(original);
                Console.WriteLine("RESTORE selection=true report_verified={0}", restored);
            } catch (Exception) {
                Console.WriteLine("RESTORE unconfirmed");
            }
        }
        return refresh && switched && verified && restored ? 0 : 5;
    }

    static int Main(string[] args)
    {
        try {
            long h;
            bool verifyOnly = args.Length == 2 && args[1] == "--verify-prior";
            if ((!verifyOnly && args.Length != 1) || !long.TryParse(args[0], out h)) return 2;
            var t = new PacsTrial(new IntPtr(h));
            if (verifyOnly) return t.VerifyPrior();
            t.Prepare();
            Console.Out.Flush();
            var timer = Stopwatch.StartNew();
            if (Console.ReadLine() != "RUN" || timer.Elapsed.TotalSeconds > 180) return 3;
            return t.Run();
        } catch (Exception e) {
            Console.WriteLine(StopLine(e));
            return 4;
        }
    }
}
