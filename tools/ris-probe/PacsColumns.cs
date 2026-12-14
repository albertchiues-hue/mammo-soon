// Isolated, read-only G3PACS accessibility check. Output is numeric counts only.
using System;
using System.Diagnostics;
using System.Globalization;
using System.Text.RegularExpressions;
using System.Windows.Automation;

class PacsColumns
{
    // Restrict the probe to the verified layout. Never fall back to guessed indices.
    static readonly string[] Fields = { "儀器", "檢查日期", "檢查描述", "檢查名稱" };

    static int[] Columns(TablePattern table)
    {
        var headers = table.Current.GetColumnHeaders();
        if (headers.Length != 16) return null;
        int[] positions = { -1, -1, -1, -1 };
        for (int i = 0; i < headers.Length; ++i)
        {
            int k = Array.IndexOf(Fields, (headers[i].Current.Name ?? "").Trim());
            if (k < 0) continue;
            if (positions[k] != -1) return null;
            positions[k] = i;
        }
        return Array.IndexOf(positions, -1) < 0 ? positions : null;
    }

    static bool IsDate(string value)
    {
        string date = Regex.Split(value, @"[\sT]")[0];
        DateTime parsed;
        return DateTime.TryParseExact(date, new[] { "yyyyMMdd", "yyyy/M/d", "yyyy-M-d", "yyyy.M.d" },
            CultureInfo.InvariantCulture, DateTimeStyles.None, out parsed);
    }

    [System.Runtime.InteropServices.DllImport("user32.dll")]
    static extern IntPtr GetAncestor(IntPtr hwnd, uint flags);

    static int Report(AutomationElement list, IntPtr hwnd)
    {
        var selection = (SelectionPattern)list.GetCurrentPattern(SelectionPattern.Pattern);
        var before = selection.Current.GetSelection();
        if (before.Length != 1) return 7;
        var rectangle = list.Current.BoundingRectangle;
        if (rectangle.IsEmpty || list.Current.IsOffscreen) return 8;
        var root = AutomationElement.FromHandle(GetAncestor(hwnd, 2)); // GA_ROOT
        var docs = root.FindAll(TreeScope.Descendants, new AndCondition(
            new PropertyCondition(AutomationElement.ProcessIdProperty, list.Current.ProcessId),
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Document),
            new PropertyCondition(AutomationElement.ClassNameProperty, "RICHEDIT50W")));
        // A second, narrower RichEdit exists in the preview pane. Never guess.
        AutomationElement target = null;
        foreach (AutomationElement doc in docs)
        {
            var b = doc.Current.BoundingRectangle;
            if (doc.Current.IsOffscreen || b.IsEmpty || b.Top < rectangle.Bottom ||
                b.Top > rectangle.Bottom + 150 || Math.Abs(b.X - rectangle.X) > 8 ||
                Math.Abs(b.Width - rectangle.Width) > 8) continue;
            if (target != null) return 8;
            target = doc;
        }
        if (target == null) return 8;
        string text = ((TextPattern)target.GetCurrentPattern(TextPattern.Pattern))
            .DocumentRange.GetText(-1).Trim();
        string value = ((ValuePattern)target.GetCurrentPattern(ValuePattern.Pattern)).Current.Value.Trim();
        var after = selection.Current.GetSelection();
        if (after.Length != 1 || !Automation.Compare(before[0], after[0])) return 5;
        if (Regex.Replace(text, @"\s", "") != Regex.Replace(value, @"\s", "")) return 9;
        if (text.Length == 0) return 10;
        bool multi = text.Contains("\n") || text.Contains("\r");
        bool marker = Regex.IsMatch(text.Normalize(System.Text.NormalizationForm.FormKC),
            @"(?<![a-z])bi[\s‐‑–—-]*rads?(?![a-z])", RegexOptions.IgnoreCase | RegexOptions.CultureInvariant);
        Console.WriteLine("{0} {1}", multi ? 1 : 0, marker ? 1 : 0);
        return 0;
    }

    static int Main(string[] args)
    {
        try
        {
            long id;
            bool report = args.Length == 2 && args[1] == "report";
            if ((!report && args.Length != 1) || !long.TryParse(args[0], out id)) return 2;
            var list = AutomationElement.FromHandle(new IntPtr(id));
            using (var process = Process.GetProcessById(list.Current.ProcessId))
            {
                if (list.Current.ClassName != "SysListView32" ||
                    !String.Equals(process.ProcessName, "G3PACS", StringComparison.OrdinalIgnoreCase))
                    return 2;
            }
            object raw;
            if (!list.TryGetCurrentPattern(TablePattern.Pattern, out raw)) return 3;
            var table = (TablePattern)raw;
            var grid = (GridPattern)table;
            int rows = grid.Current.RowCount;
            if (grid.Current.ColumnCount != 16) return 3;
            int[] positions = Columns(table);
            if (positions == null) return 3;
            if (rows < 1) return 4;

            if (report) return Report(list, new IntPtr(id));
            int limit = Math.Min(rows, 100);
            var counts = new int[Fields.Length];
            int dates = 0, codes = 0;
            for (int r = 0; r < limit; ++r)
            {
                for (int k = 0; k < positions.Length; ++k)
                {
                    var cell = grid.GetItem(r, positions[k]);
                    if (cell == null) continue;
                    string value = (cell.Current.Name ?? "").Trim();
                    if (value.Length == 0) continue;
                    ++counts[k];
                    if (k == 0 && Regex.IsMatch(value, @"^[A-Za-z]{2,5}$")) ++codes;
                    if (k == 1 && IsDate(value)) ++dates;
                }
            }
            int[] after = Columns(table);
            if (grid.Current.RowCount != rows || after == null) return 5;
            for (int k = 0; k < positions.Length; ++k)
                if (positions[k] != after[k]) return 5;

            Console.WriteLine("{0} {1} {2} {3} {4} {5} {6}", rows, counts[0],
                counts[1], counts[2], counts[3], codes, dates);
            return 0;
        }
        catch (Exception) { return 6; }
    }
}

