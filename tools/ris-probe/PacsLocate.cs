// Locate G3PACS controls by identity and UI tree structure only.
// Never by screen position, column/slot index or slot AutomationIds: screens and
// query-field order differ between PCs. Every failure throws; nothing is guessed.
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;
using System.Windows.Automation;

static class PacsLocate
{
    delegate bool EnumProc(IntPtr hwnd, IntPtr lParam);
    [DllImport("user32.dll")] static extern bool EnumChildWindows(IntPtr parent, EnumProc proc, IntPtr lParam);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetClassNameW(IntPtr hwnd, StringBuilder name, int max);
    [DllImport("user32.dll")] static extern IntPtr SendMessageTimeoutW(IntPtr hwnd, uint msg,
        IntPtr wp, IntPtr lp, uint flags, uint timeout, out IntPtr result);

    const uint WM_MDIGETACTIVE = 0x0229;
    public const string PatientKey = "病例號";
    static readonly TreeWalker Raw = TreeWalker.RawViewWalker;

    static Exception Fail(string what)
    {
        return new InvalidOperationException("LOCATE_" + what);
    }

    // The query screen the user is looking at: the active MDI child of G3PACS.
    public static AutomationElement ActiveChild(IntPtr top)
    {
        var clients = new List<IntPtr>();
        EnumChildWindows(top, delegate(IntPtr h, IntPtr unused) {
            var name = new StringBuilder(64);
            if (GetClassNameW(h, name, name.Capacity) > 0 && name.ToString() == "MDIClient") clients.Add(h);
            return true;
        }, IntPtr.Zero);
        if (clients.Count != 1) throw Fail("MDICLIENT");
        IntPtr active;
        if (SendMessageTimeoutW(clients[0], WM_MDIGETACTIVE, IntPtr.Zero, IntPtr.Zero, 2, 500, out active) == IntPtr.Zero ||
            active == IntPtr.Zero) throw Fail("ACTIVE_CHILD");
        return AutomationElement.FromHandle(active);
    }

    static string[] HeaderNames(AutomationElement list)
    {
        object raw;
        if (!list.TryGetCurrentPattern(TablePattern.Pattern, out raw)) return null;
        var headers = ((TablePattern)raw).Current.GetColumnHeaders();
        var names = new string[headers.Length];
        for (int i = 0; i < headers.Length; ++i) names[i] = (headers[i].Current.Name ?? "").Trim();
        return names;
    }

    // The one visible worklist in the active child whose headers include every name.
    public static AutomationElement List(AutomationElement child, params string[] names)
    {
        AutomationElement found = null;
        foreach (AutomationElement e in child.FindAll(TreeScope.Descendants,
                 new PropertyCondition(AutomationElement.ClassNameProperty, "SysListView32"))) {
            if (e.Current.IsOffscreen) continue;
            var headers = HeaderNames(e);
            if (headers == null) continue;
            bool all = true;
            foreach (var n in names) if (Array.IndexOf(headers, n) < 0) all = false;
            if (!all) continue;
            if (found != null) throw Fail("LIST_AMBIGUOUS");
            found = e;
        }
        if (found == null) throw Fail("LIST");
        return found;
    }

    // Column positions by header name. Each name must appear exactly once.
    public static int[] Columns(AutomationElement list, params string[] names)
    {
        var headers = HeaderNames(list);
        if (headers == null) throw Fail("COLUMNS");
        var positions = new int[names.Length];
        for (int k = 0; k < names.Length; ++k) {
            int first = Array.IndexOf(headers, names[k]);
            if (first < 0 || Array.LastIndexOf(headers, names[k]) != first) throw Fail("COLUMNS");
            positions[k] = first;
        }
        return positions;
    }

    public static bool SameColumns(int[] a, int[] b)
    {
        if (a.Length != b.Length) return false;
        for (int i = 0; i < a.Length; ++i) if (a[i] != b[i]) return false;
        return true;
    }

    static AutomationElement EditOf(AutomationElement combo)
    {
        return combo.FindFirst(TreeScope.Children,
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Edit));
    }

    // Each query group is a field-key combo (no edit box) followed by its value combo
    // (with an edit box) in the same container as the worklist. Pick a group whose key
    // is 病例號; if several are, the first is used and the row check guards the result.
    public static AutomationElement PatientField(AutomationElement list)
    {
        var container = Raw.GetParent(list);
        if (container == null) throw Fail("QUERY_CONTAINER");
        int pid = list.Current.ProcessId;
        for (var key = Raw.GetFirstChild(container); key != null; key = Raw.GetNextSibling(key)) {
            if (key.Current.ControlType != ControlType.ComboBox || key.Current.IsOffscreen || EditOf(key) != null) continue;
            object sp;
            if (!key.TryGetCurrentPattern(SelectionPattern.Pattern, out sp)) continue;
            var chosen = ((SelectionPattern)sp).Current.GetSelection();
            if (chosen.Length != 1 || (chosen[0].Current.Name ?? "").Trim().TrimStart('*').Trim() != PatientKey) continue;
            var value = Raw.GetNextSibling(key);
            if (value == null || value.Current.ControlType != ControlType.ComboBox) throw Fail("PATIENT_VALUE");
            var edit = EditOf(value);
            if (edit == null || !edit.Current.IsEnabled || edit.Current.IsOffscreen || edit.Current.ProcessId != pid)
                throw Fail("PATIENT_VALUE");
            return edit;
        }
        throw Fail("PATIENT_KEY");
    }

    // The one visible report text area in the active child.
    public static AutomationElement Report(AutomationElement child)
    {
        AutomationElement found = null;
        foreach (AutomationElement e in child.FindAll(TreeScope.Descendants, new AndCondition(
                 new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Document),
                 new PropertyCondition(AutomationElement.ClassNameProperty, "RICHEDIT50W")))) {
            if (e.Current.IsOffscreen) continue;
            if (found != null) throw Fail("REPORT_AMBIGUOUS");
            found = e;
        }
        if (found == null) throw Fail("REPORT");
        return found;
    }
}
