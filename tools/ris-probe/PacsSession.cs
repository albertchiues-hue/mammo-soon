// Shared state and checks for G3PACS integration tests (PacsTrial, PacsSwitch).
// Locates everything through PacsLocate (structure only). Every check that fails
// throws a fixed code; no patient ID, accession or report text is ever printed.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Runtime.CompilerServices;
using System.Runtime.InteropServices;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Automation;

class PacsSession
{
    [DllImport("user32.dll")] static extern bool PostMessageW(IntPtr hwnd, uint msg, IntPtr key, IntPtr flags);
    [DllImport("user32.dll")] static extern IntPtr GetAncestor(IntPtr hwnd, uint flags);
    [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr hwnd);
    [DllImport("user32.dll")] static extern bool BringWindowToTop(IntPtr hwnd);
    [DllImport("user32.dll")] static extern bool AttachThreadInput(uint attach, uint to, bool on);
    [DllImport("kernel32.dll")] static extern uint GetCurrentThreadId();
    [DllImport("user32.dll")] protected static extern uint GetWindowThreadProcessId(IntPtr hwnd, out int pid);
    [DllImport("user32.dll")] protected static extern IntPtr SendMessageTimeoutW(IntPtr hwnd, uint msg,
        IntPtr wp, IntPtr lp, uint flags, uint timeout, out IntPtr count);

    static readonly string[] Needed = { PacsLocate.PatientKey, "流水單號", "檢查日期" };
    const int PatientColumn = 0, AccessionColumn = 1;

    protected readonly IntPtr mdiClient, hwnd;
    protected readonly AutomationElement child, list;
    protected readonly int pid;
    readonly GridPattern grid;
    readonly SelectionPattern selection;
    readonly int[] columns;

    // What the worklist must show right now: whose rows, and (if known) which set.
    protected string patient;
    protected HashSet<string> expected;
    protected int minRows = 1;
    // PacsSwitch: other patients' lists may repeat or omit an accession. Such rows are
    // still checked for the patient ID but are never selected or used as keys.
    protected bool allowAmbiguous;
    protected int readMs = 5000;

    protected static void Check(bool ok, [CallerMemberName] string member = "", [CallerLineNumber] int line = 0)
    {
        if (!ok) throw new InvalidOperationException("CHECK_" + member + "_" + line);
    }

    // Only our own fixed codes are printed; never other exception text.
    protected static string StopLine(Exception e)
    {
        string code = e.Message ?? "";
        return "STOP " + e.GetType().Name +
            (code.StartsWith("LOCATE_") || code.StartsWith("CHECK_") ? " " + code : "");
    }

    protected PacsSession(IntPtr client)
    {
        mdiClient = client;
        int owner;
        Check(GetWindowThreadProcessId(mdiClient, out owner) != 0);
        using (var p = Process.GetProcessById(owner))
            Check(String.Equals(p.ProcessName, "G3PACS", StringComparison.OrdinalIgnoreCase));
        child = PacsLocate.ActiveChild(mdiClient);
        list = PacsLocate.List(child, Needed);
        pid = list.Current.ProcessId;
        Check(pid == owner);
        hwnd = new IntPtr(list.Current.NativeWindowHandle);
        Check(hwnd != IntPtr.Zero);
        columns = PacsLocate.Columns(list, Needed);
        grid = (GridPattern)list.GetCurrentPattern(GridPattern.Pattern);
        selection = (SelectionPattern)list.GetCurrentPattern(SelectionPattern.Pattern);
    }

    // The query screen, worklist and column order must stay as they were at start.
    void CheckLayout()
    {
        Check(Automation.Compare(PacsLocate.ActiveChild(mdiClient), child));
        Check(!list.Current.IsOffscreen);
        Check(PacsLocate.SameColumns(PacsLocate.Columns(list, Needed), columns));
    }

    protected AutomationElement Field()
    {
        return PacsLocate.PatientField(list);
    }

    public static bool ValidId(string s)
    {
        return s != null && Regex.IsMatch(s, @"\A[0-9]{4,16}\z") && s.Trim('0').Length > 0;
    }

    protected static string Id(AutomationElement field)
    {
        string s = ((ValuePattern)field.GetCurrentPattern(ValuePattern.Pattern)).Current.Value;
        Check(ValidId(s));
        return s;
    }

    string Cell(int row, int column)
    {
        return PacsLocate.CellText(grid, row, columns[column], Needed[column]);
    }

    // Do not select anything unless the entire result set still matches.
    // Rows are keyed by accession, in worklist order.
    protected List<KeyValuePair<string,AutomationElement>> Rows()
    {
        CheckLayout();
        Check(Id(Field()) == patient);
        int n = grid.Current.RowCount;
        Check(n >= minRows && n <= 100);
        var items = list.FindAll(TreeScope.Children,
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.DataItem));
        Check(items.Count == n);
        var rows = new List<KeyValuePair<string,AutomationElement>>();
        var seen = new HashSet<string>();
        for (int i = 0; i < n; ++i) {
            Check(Cell(i, PatientColumn) == patient);
            var acc = Cell(i, AccessionColumn);
            var cell = grid.GetItem(i, columns[AccessionColumn]);
            Check(Automation.Compare(TreeWalker.RawViewWalker.GetParent(cell), items[i]));
            bool fresh = seen.Add(acc);
            if (!allowAmbiguous) Check(acc.Length >= 5 && fresh);
            rows.Add(new KeyValuePair<string,AutomationElement>(acc, items[i]));
        }
        Check(grid.Current.RowCount == n && (expected == null || expected.SetEquals(seen)));
        return rows;
    }

    // Counts only, for diagnostics: never IDs or accessions.
    protected string Tally(string id, ICollection<string> old, string must)
    {
        try {
            int n = grid.Current.RowCount, mine = 0, others = 0, stale = 0;
            bool found = false;
            for (int i = 0; i < n && i < 100; ++i) {
                if (Cell(i, PatientColumn) == id) ++mine; else ++others;
                var acc = Cell(i, AccessionColumn);
                if (old != null && old.Contains(acc)) ++stale;
                if (acc == must) found = true;
            }
            return String.Format("rows={0} target_id_rows={1} other_id_rows={2} original_acc_rows={3} xls_acc_found={4} box_matches={5}",
                                 n, mine, others, stale, found, Id(Field()) == id);
        } catch (Exception e) {
            return "unreadable " + e.GetType().Name;
        }
    }

    // Rows that can be selected safely: accession present and listed once, in list order.
    protected static List<KeyValuePair<string,AutomationElement>> Selectable(List<KeyValuePair<string,AutomationElement>> rows)
    {
        var counts = new Dictionary<string,int>();
        foreach (var r in rows) { int c; counts.TryGetValue(r.Key, out c); counts[r.Key] = c + 1; }
        return rows.FindAll(r => r.Key.Length >= 5 && counts[r.Key] == 1);
    }

    protected Dictionary<string,AutomationElement> Snapshot()
    {
        var map = new Dictionary<string,AutomationElement>();
        foreach (var row in Selectable(Rows())) map.Add(row.Key, row.Value);
        return map;
    }

    protected string Selected(Dictionary<string,AutomationElement> map)
    {
        var current = selection.Current.GetSelection();
        if (current.Length == 0) return "";
        Check(current.Length == 1);
        foreach (var pair in map)
            if (Automation.Compare(current[0], pair.Value)) return pair.Key;
        if (allowAmbiguous) return "*";
        throw new InvalidOperationException("CHECK_Selected_unknown_row");
    }

    AutomationElement Document()
    {
        var doc = PacsLocate.Report(child);
        Check(doc.Current.ProcessId == pid);
        return doc;
    }

    // The report under the list shows this accession, stably, with both readings equal.
    protected bool ReadStable(string acc)
    {
        var doc = Document();
        var timer = Stopwatch.StartNew();
        string previous = "";
        var map = Snapshot();
        bool sawSelected = false, sawText = false, sawAcc = false, sawEqual = false;
        while (timer.ElapsedMilliseconds < readMs) {
            Check(Selected(map) == acc);
            var text = ((TextPattern)doc.GetCurrentPattern(TextPattern.Pattern)).DocumentRange.GetText(-1).Trim();
            string value = ((ValuePattern)doc.GetCurrentPattern(ValuePattern.Pattern)).Current.Value.Trim();
            bool hasAcc = text.Length > acc.Length && Regex.IsMatch(text,
                @"(?<![0-9A-Za-z])" + Regex.Escape(acc) + @"(?![0-9A-Za-z])");
            bool equal = Regex.Replace(text, @"\s", "") == Regex.Replace(value, @"\s", "");
            sawSelected = true; sawText |= text.Length > 0; sawAcc |= hasAcc; sawEqual |= equal;
            bool ok = hasAcc && equal;
            if (ok && previous == text) {
                Check(Selected(Snapshot()) == acc);
                return true;
            }
            previous = ok ? text : "";
            Thread.Sleep(220);
        }
        Console.WriteLine("READ timeout selected={0} has_text={1} has_accession={2} readings_equal={3}",
                          sawSelected, sawText, sawAcc, sawEqual);
        return false;
    }

    protected void Select(string acc)
    {
        var map = Snapshot();
        if (Selected(map) == acc) return;
        var item = map[acc];
        Check(item.Current.IsEnabled && !item.Current.IsOffscreen);
        ((SelectionItemPattern)item.GetCurrentPattern(SelectionItemPattern.Pattern)).Select();
        Thread.Sleep(220);
        Check(Selected(Snapshot()) == acc);
    }

    // Select `acc` and verify its report. After a new query G3PACS may keep the row
    // selected without loading its report, so if needed click another row and back.
    protected bool ShowReport(string acc)
    {
        Select(acc);
        if (ReadStable(acc)) return true;
        // Writing the patient box leaves keyboard focus there; G3PACS seems to load
        // the report of the focused row, so make it active and focus the row (no mouse).
        Console.WriteLine("ACTIVE reload pacs_foreground={0}", Activate());
        Focus(acc);
        if (ReadStable(acc)) {
            Console.WriteLine("SHOW reload=focus");
            return true;
        }
        string other = null;
        foreach (var pair in Snapshot())
            if (pair.Key != acc && pair.Value.Current.IsEnabled && !pair.Value.Current.IsOffscreen) {
                other = pair.Key;
                break;
            }
        if (other == null) return false;
        // Let G3PACS finish loading the other report first: it drops a click that
        // arrives while a report is still loading.
        Select(other);
        Focus(other);
        ReadStable(other);
        Select(acc);
        Focus(acc);
        bool ok = ReadStable(acc);
        if (ok) Console.WriteLine("SHOW reload=reclick");
        return ok;
    }

    // Bring the G3PACS top-level window (the query area's root) to the foreground, as a
    // user's click would. G3PACS may not load reports while it is inactive.
    protected bool Activate()
    {
        var root = GetAncestor(mdiClient, 2);
        Check(root != IntPtr.Zero);
        if (GetForegroundWindow() == root) return true;
        // Windows refuses a background process; share the foreground thread's input
        // state for this call only (no simulated mouse or keys).
        int ignored;
        uint mine = GetCurrentThreadId(), front = GetWindowThreadProcessId(GetForegroundWindow(), out ignored);
        bool attached = front != 0 && front != mine && AttachThreadInput(mine, front, true);
        try {
            SetForegroundWindow(root);
            BringWindowToTop(root);
        } finally {
            if (attached) AttachThreadInput(mine, front, false);
        }
        Thread.Sleep(300);
        return GetForegroundWindow() == root;
    }

    // Keyboard focus to this row through UI Automation, then check it is still the selection.
    protected void Focus(string acc)
    {
        var map = Snapshot();
        var item = map[acc];
        Check(item.Current.IsEnabled && !item.Current.IsOffscreen);
        item.SetFocus();
        Thread.Sleep(220);
        Check(Selected(Snapshot()) == acc);
    }

    // The patient-ID edit box, checked to belong to G3PACS, holding `id`.
    protected IntPtr PatientBox(AutomationElement edit, string id)
    {
        Check(Id(edit) == id);
        var handle = new IntPtr(edit.Current.NativeWindowHandle);
        int owner;
        Check(handle != IntPtr.Zero && GetWindowThreadProcessId(handle, out owner) != 0 && owner == pid);
        return handle;
    }

    // One Enter to that edit box only: no global key injection.
    protected static void PressEnter(IntPtr handle)
    {
        Check(PostMessageW(handle, 0x100, new IntPtr(13), new IntPtr(0x001c0001)));
        Check(PostMessageW(handle, 0x101, new IntPtr(13), new IntPtr(unchecked((int)0xc01c0001))));
    }
}
