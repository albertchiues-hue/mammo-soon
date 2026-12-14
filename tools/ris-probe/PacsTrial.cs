// Explicit, single-patient integration test. This is NOT part of the read-only probe.
// No arbitrary patient input, no clipboard, no global key injection, no export.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Automation;

sealed class PacsTrial
{
    [DllImport("user32.dll")] static extern IntPtr GetAncestor(IntPtr hwnd, uint flag);
    [DllImport("user32.dll")] static extern bool PostMessageW(IntPtr hwnd, uint msg, IntPtr key, IntPtr flags);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr hwnd, out int pid);
    [DllImport("user32.dll")] static extern IntPtr SendMessageTimeoutW(IntPtr hwnd, uint msg,
        IntPtr wp, IntPtr lp, uint flags, uint timeout, out IntPtr count);

    readonly IntPtr hwnd;
    readonly AutomationElement list, root;
    readonly GridPattern grid;
    readonly SelectionPattern selection;
    readonly int pid;
    string patient, original;
    HashSet<string> expected;
    int changes;

    static void Check(bool ok)
    {
        if (!ok) throw new InvalidOperationException();
    }

    PacsTrial(IntPtr handle)
    {
        hwnd = handle;
        list = AutomationElement.FromHandle(handle);
        pid = list.Current.ProcessId;
        using (var p = Process.GetProcessById(pid))
            Check(String.Equals(p.ProcessName, "G3PACS", StringComparison.OrdinalIgnoreCase));
        Check(list.Current.ClassName == "SysListView32");
        root = AutomationElement.FromHandle(GetAncestor(handle, 2));
        grid = (GridPattern)list.GetCurrentPattern(GridPattern.Pattern);
        selection = (SelectionPattern)list.GetCurrentPattern(SelectionPattern.Pattern);
    }

    AutomationElement Field()
    {
        var rect = list.Current.BoundingRectangle;
        Check(!list.Current.IsOffscreen && !rect.IsEmpty);
        var boxes = root.FindAll(TreeScope.Descendants, new AndCondition(
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.ComboBox),
            new PropertyCondition(AutomationElement.ProcessIdProperty, pid)));
        AutomationElement key = null, field = null;
        foreach (AutomationElement box in boxes)
        {
            var b = box.Current.BoundingRectangle;
            if (box.Current.IsOffscreen || b.Left < rect.Left || b.Right > rect.Right ||
                b.Top < rect.Top - 120 || b.Bottom > rect.Top + 2) continue;
            if (box.Current.AutomationId == "265") {
                var chosen = ((SelectionPattern)box.GetCurrentPattern(SelectionPattern.Pattern)).Current.GetSelection();
                if (chosen.Length == 1 && chosen[0].Current.Name.TrimStart('*') == "病例號") {
                    Check(key == null);
                    key = box;
                }
            }
            if (box.Current.AutomationId == "266") {
                var edit = box.FindFirst(TreeScope.Children,
                    new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Edit));
                if (edit == null || !edit.Current.IsEnabled || edit.Current.IsOffscreen) continue;
                if (Math.Abs(b.Left - rect.Left - 163) > 4 || Math.Abs(b.Top - rect.Top + 31) > 4) continue;
                Check(field == null);
                field = edit;
            }
        }
        Check(key != null && field != null && field.Current.ProcessId == pid &&
            Math.Abs(key.Current.BoundingRectangle.Left - field.Current.BoundingRectangle.Left) <= 10);
        return field;
    }

    static string Id(AutomationElement field)
    {
        string s = ((ValuePattern)field.GetCurrentPattern(ValuePattern.Pattern)).Current.Value;
        Check(Regex.IsMatch(s, @"\A[0-9]{4,16}\z") && s.Trim('0').Length > 0);
        return s;
    }

    string Cell(int row, int column)
    {
        return grid.GetItem(row, column).Current.Name.Trim();
    }

    // Do not select anything unless the entire result set still matches.
    Dictionary<string,AutomationElement> Snapshot()
    {
        Check(Id(Field()) == patient);
        var headers = ((TablePattern)list.GetCurrentPattern(TablePattern.Pattern)).Current.GetColumnHeaders();
        Check(headers.Length == 16 && headers[5].Current.Name == "病例號" &&
            headers[13].Current.Name == "流水單號" && headers[12].Current.Name == "檢查日期");
        int n = grid.Current.RowCount;
        Check(n >= 2 && n <= 100);
        var items = list.FindAll(TreeScope.Children,
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.DataItem));
        Check(items.Count == n);
        var map = new Dictionary<string,AutomationElement>();
        for (int i = 0; i < n; ++i) {
            Check(Cell(i, 5) == patient);
            var cell = grid.GetItem(i, 13);
            Check(Automation.Compare(TreeWalker.RawViewWalker.GetParent(cell), items[i]));
            var acc = cell.Current.Name.Trim();
            Check(acc.Length >= 5 && !map.ContainsKey(acc));
            map.Add(acc, items[i]);
        }
        Check(grid.Current.RowCount == n && (expected == null || expected.SetEquals(map.Keys)));
        return map;
    }

    string Selected(Dictionary<string,AutomationElement> map)
    {
        var current = selection.Current.GetSelection();
        if (current.Length == 0) return "";
        Check(current.Length == 1);
        foreach (var pair in map)
            if (Automation.Compare(current[0], pair.Value)) return pair.Key;
        throw new InvalidOperationException();
    }

    AutomationElement Document()
    {
        var r = list.Current.BoundingRectangle;
        AutomationElement doc = null;
        foreach (AutomationElement e in root.FindAll(TreeScope.Descendants, new AndCondition(
            new PropertyCondition(AutomationElement.ProcessIdProperty, pid),
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Document),
            new PropertyCondition(AutomationElement.ClassNameProperty, "RICHEDIT50W")))) {
            var b = e.Current.BoundingRectangle;
            if (e.Current.IsOffscreen || b.IsEmpty || b.Top < r.Bottom || b.Top > r.Bottom + 150 ||
                Math.Abs(b.Left - r.Left) > 8 || Math.Abs(b.Width - r.Width) > 8) continue;
            Check(doc == null);
            doc = e;
        }
        Check(doc != null);
        return doc;
    }

    bool ReadStable(string acc)
    {
        var doc = Document();
        var timer = Stopwatch.StartNew();
        string previous = "";
        var map = Snapshot();
        while (timer.ElapsedMilliseconds < 5000) {
            Check(Selected(map) == acc);
            var text = ((TextPattern)doc.GetCurrentPattern(TextPattern.Pattern)).DocumentRange.GetText(-1).Trim();
            string value = ((ValuePattern)doc.GetCurrentPattern(ValuePattern.Pattern)).Current.Value.Trim();
            bool ok = text.Length > acc.Length && Regex.IsMatch(text,
                @"(?<![0-9A-Za-z])" + Regex.Escape(acc) + @"(?![0-9A-Za-z])") &&
                Regex.Replace(text, @"\s", "") == Regex.Replace(value, @"\s", "");
            if (ok && previous == text) {
                Check(Selected(Snapshot()) == acc);
                return true;
            }
            previous = ok ? text : "";
            Thread.Sleep(220);
        }
        return false;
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
        Check(Id(edit) == patient);
        var handle = new IntPtr(edit.Current.NativeWindowHandle);
        int owner;
        Check(handle != IntPtr.Zero && GetWindowThreadProcessId(handle,out owner) != 0 && owner == pid);
        StructureChangedEventHandler handler = delegate(object sender, StructureChangedEventArgs args) {
            Interlocked.Increment(ref changes);
        };
        Automation.AddStructureChangedEventHandler(list, TreeScope.Subtree, handler);
        try {
            // Use the already verified, populated filter. No write to other criteria.
            Check(Id(edit) == patient);
            Interlocked.Exchange(ref changes, 0);
            Check(PostMessageW(handle, 0x100, new IntPtr(13), new IntPtr(0x001c0001)));
            Check(PostMessageW(handle, 0x101, new IntPtr(13), new IntPtr(unchecked((int)0xc01c0001))));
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

    void Select(string acc)
    {
        var map = Snapshot();
        if (Selected(map) == acc) return;
        var item = map[acc];
        Check(item.Current.IsEnabled && !item.Current.IsOffscreen);
        ((SelectionItemPattern)item.GetCurrentPattern(SelectionItemPattern.Pattern)).Select();
        Thread.Sleep(220);
        Check(Selected(Snapshot()) == acc);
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
            Console.WriteLine("STOP " + e.GetType().Name);
            return 4;
        }
    }
}

