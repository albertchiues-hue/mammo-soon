// Explicit, single-patient integration test. This is NOT part of the read-only probe.
// No arbitrary patient input, no clipboard, no global key injection, no export.
using System;
using System.Collections.Generic;
using System.Diagnostics;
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
            if (args.Length != 1 || !long.TryParse(args[0], out h)) return 2;
            var t = new PacsTrial(new IntPtr(h));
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
