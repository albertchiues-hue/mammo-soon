// Locate G3PACS controls by identity and UI tree structure only.
// Never by screen position, column/slot index or slot AutomationIds: screens and
// query-field order differ between PCs. Every failure throws; nothing is guessed.
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Windows.Automation;

static class PacsLocate
{
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetClassNameW(IntPtr hwnd, StringBuilder name, int max);
    [DllImport("user32.dll")] static extern IntPtr SendMessageTimeoutW(IntPtr hwnd, uint msg,
        IntPtr wp, IntPtr lp, uint flags, uint timeout, out IntPtr result);
    [DllImport("user32.dll")] static extern IntPtr GetWindow(IntPtr hwnd, uint cmd);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr hwnd);
    [DllImport("user32.dll")] static extern bool IsIconic(IntPtr hwnd);
    [DllImport("user32.dll")] static extern bool IsZoomed(IntPtr hwnd);

    const uint WM_MDIGETACTIVE = 0x0229, GW_HWNDNEXT = 2, GW_CHILD = 5;
    public const string PatientKey = "病例號";
    static readonly TreeWalker Raw = TreeWalker.RawViewWalker;

    static Exception Fail(string what)
    {
        return new InvalidOperationException("LOCATE_" + what);
    }

    // The query screen the user is looking at: the active child of the G3PACS
    // MDI client handed over by the caller.
    public static AutomationElement ActiveChild(IntPtr mdiClient)
    {
        var name = new StringBuilder(64);
        if (GetClassNameW(mdiClient, name, name.Capacity) == 0 || name.ToString() != "MDIClient")
            throw Fail("MDICLIENT");
        IntPtr active;
        if (SendMessageTimeoutW(mdiClient, WM_MDIGETACTIVE, IntPtr.Zero, IntPtr.Zero, 2, 500, out active) == IntPtr.Zero ||
            active == IntPtr.Zero) throw Fail("ACTIVE_CHILD");
        // A maximized active child covers its siblings. Otherwise several query
        // screens may be visible at once, and the active one need not be the one
        // the user is looking at: stop unless every other child is hidden or minimized.
        if (!IsZoomed(active))
            for (var c = GetWindow(mdiClient, GW_CHILD); c != IntPtr.Zero; c = GetWindow(c, GW_HWNDNEXT))
                if (c != active && IsWindowVisible(c) && !IsIconic(c)) throw Fail("SEVERAL_SCREENS");
        return AutomationElement.FromHandle(active);
    }

    // The cell must report the expected column header itself, so header order and
    // cell order can never silently disagree (e.g. after a column was dragged).
    public static string CellText(GridPattern grid, int row, int column, string header)
    {
        var cell = grid.GetItem(row, column);
        object raw;
        if (cell == null || !cell.TryGetCurrentPattern(TableItemPattern.Pattern, out raw)) throw Fail("CELL");
        var owners = ((TableItemPattern)raw).Current.GetColumnHeaderItems();
        if (owners.Length != 1 || (owners[0].Current.Name ?? "").Trim() != header) throw Fail("COLUMN_MISMATCH");
        return (cell.Current.Name ?? "").Trim();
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
    // (with an edit box) in the same container as the worklist. Only accept one unambiguous patient field.
    public static AutomationElement PatientField(AutomationElement list)
    {
        var container = Raw.GetParent(list);
        if (container == null) throw Fail("QUERY_CONTAINER");
        int pid = list.Current.ProcessId;
        AutomationElement found = null;
        for (var key = Raw.GetFirstChild(container); key != null; key = Raw.GetNextSibling(key)) {
            if (key.Current.ControlType != ControlType.ComboBox || key.Current.IsOffscreen || EditOf(key) != null) continue;
            object sp;
            if (!key.TryGetCurrentPattern(SelectionPattern.Pattern, out sp)) continue;
            var chosen = ((SelectionPattern)sp).Current.GetSelection();
            if (chosen.Length != 1 || (chosen[0].Current.Name ?? "").Trim().TrimStart('*').Trim() != PatientKey) continue;
            var value = Raw.GetNextSibling(key);
            if (value == null || value.Current.IsOffscreen || !value.Current.IsEnabled || value.Current.ControlType != ControlType.ComboBox) throw Fail("PATIENT_VALUE");
            var edit = EditOf(value);
            if (edit == null || !edit.Current.IsEnabled || edit.Current.IsOffscreen || edit.Current.ProcessId != pid)
                throw Fail("PATIENT_VALUE");
            if (found != null) throw Fail("PATIENT_AMBIGUOUS");
            found = edit;
        }
        if (found == null) throw Fail("PATIENT_KEY");
        return found;
    }

    public const string ModalityKey = "儀器";

    // Make the search run on 病例號 (+ 儀器 = modality) only: empty every other query
    // value (a leftover 流水單號 would filter the new patient's list to nothing) and,
    // if a 儀器 group is shown and `modality` is given, set it. Values starting with
    // '*' are G3PACS placeholders ("*Any ...") and count as empty.
    // Returns true when the modality was applied.
    public static bool ClearOthers(AutomationElement list, string modality)
    {
        bool applied = false;
        var container = Raw.GetParent(list);
        if (container == null) throw Fail("QUERY_CONTAINER");
        int pid = list.Current.ProcessId;
        for (var key = Raw.GetFirstChild(container); key != null; key = Raw.GetNextSibling(key)) {
            if (key.Current.ControlType != ControlType.ComboBox || key.Current.IsOffscreen || EditOf(key) != null) continue;
            object sp;
            if (!key.TryGetCurrentPattern(SelectionPattern.Pattern, out sp)) continue;
            var chosen = ((SelectionPattern)sp).Current.GetSelection();
            string label = chosen.Length == 1 ? (chosen[0].Current.Name ?? "").Trim().TrimStart('*').Trim() : "";
            if (label == PatientKey) continue;
            string want = (label == ModalityKey && modality != null) ? modality : "";
            var value = Raw.GetNextSibling(key);
            if (value == null || value.Current.ControlType != ControlType.ComboBox) continue;
            var edit = EditOf(value);
            if (edit == null || edit.Current.ProcessId != pid || !edit.Current.IsEnabled) continue;
            object vp;
            if (!edit.TryGetCurrentPattern(ValuePattern.Pattern, out vp)) continue;
            var v = (ValuePattern)vp;
            var text = (v.Current.Value ?? "").Trim();
            if (text.StartsWith("*")) text = "";
            if (text != want) {
                if (v.Current.IsReadOnly) throw Fail("CLEAR_READONLY");
                v.SetValue(want);
                var now = (v.Current.Value ?? "").Trim();
                if (now.StartsWith("*")) now = "";
                if (now != want) throw Fail(want.Length > 0 ? "MODALITY" : "CLEAR");
            }
            if (want.Length > 0) applied = true;
        }
        return applied;
    }

    // Read-only diagnostics: each query group's key label and the shape of its value
    // (digits -> 9, letters -> A, other -> X). Never the value itself.
    public static List<string> DescribeQuery(AutomationElement list)
    {
        var lines = new List<string>();
        var container = Raw.GetParent(list);
        if (container == null) throw Fail("QUERY_CONTAINER");
        for (var key = Raw.GetFirstChild(container); key != null; key = Raw.GetNextSibling(key)) {
            if (key.Current.ControlType != ControlType.ComboBox || EditOf(key) != null) continue;
            string label = "?";
            object sp;
            if (key.TryGetCurrentPattern(SelectionPattern.Pattern, out sp)) {
                var chosen = ((SelectionPattern)sp).Current.GetSelection();
                label = chosen.Length == 1 ? (chosen[0].Current.Name ?? "").Trim() : "n=" + chosen.Length;
            }
            string options = "";
            foreach (AutomationElement item in key.FindAll(TreeScope.Descendants,
                     new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.ListItem)))
                options += (options.Length > 0 ? "|" : "") + (item.Current.Name ?? "").Trim();
            var value = Raw.GetNextSibling(key);
            var edit = value == null ? null : EditOf(value);
            string shape = "(no edit)";
            object vp;
            if (edit != null && edit.TryGetCurrentPattern(ValuePattern.Pattern, out vp)) {
                var v = (((ValuePattern)vp).Current.Value ?? "").Trim();
                shape = v.Length == 0 ? "(empty)" : Regex.Replace(Regex.Replace(Regex.Replace(v, "[0-9]", "9"), "[A-Za-z]", "A"), @"[^\x20-\x7e]", "X");
                if (v.StartsWith("*")) shape = "*placeholder";
            }
            lines.Add(String.Format("FIELD label=[{0}] off={1} value={2} options=[{3}]", label, key.Current.IsOffscreen, shape, options));
        }
        return lines;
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
