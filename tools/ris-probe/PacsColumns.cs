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

    // Column positions by header name only; null if any is missing or repeated.
    static int[] Columns(AutomationElement list)
    {
        try { return PacsLocate.Columns(list, Fields); }
        catch (InvalidOperationException) { return null; }
    }

    static bool IsDate(string value)
    {
        string date = Regex.Split(value, @"[\sT]")[0];
        DateTime parsed;
        return DateTime.TryParseExact(date, new[] { "yyyyMMdd", "yyyy/M/d", "yyyy-M-d", "yyyy.M.d" },
            CultureInfo.InvariantCulture, DateTimeStyles.None, out parsed);
    }

    static int Report(AutomationElement list, AutomationElement child, IntPtr mdiClient)
    {
        var selection = (SelectionPattern)list.GetCurrentPattern(SelectionPattern.Pattern);
        var before = selection.Current.GetSelection();
        if (before.Length != 1) return 7;
        if (list.Current.IsOffscreen) return 8;
        // Exactly one visible report area in the active query screen. Never guess.
        AutomationElement target;
        try { target = PacsLocate.Report(child); }
        catch (InvalidOperationException) { return 8; }
        if (target.Current.ProcessId != list.Current.ProcessId) return 8;
        string text = ((TextPattern)target.GetCurrentPattern(TextPattern.Pattern))
            .DocumentRange.GetText(-1).Trim();
        string value = ((ValuePattern)target.GetCurrentPattern(ValuePattern.Pattern)).Current.Value.Trim();
        var after = selection.Current.GetSelection();
        if (after.Length != 1 || !Automation.Compare(before[0], after[0]) ||
            !Automation.Compare(PacsLocate.ActiveChild(mdiClient), child) ||
            !Automation.Compare(PacsLocate.Report(child), target)) return 5;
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
            var mdiClient = new IntPtr(id);
            var area = AutomationElement.FromHandle(mdiClient);
            using (var process = Process.GetProcessById(area.Current.ProcessId))
            {
                if (!String.Equals(process.ProcessName, "G3PACS", StringComparison.OrdinalIgnoreCase))
                    return 2;
            }
            AutomationElement child, list;
            try
            {
                child = PacsLocate.ActiveChild(mdiClient);
                list = PacsLocate.List(child, Fields);
            }
            catch (InvalidOperationException) { return 3; }
            if (list.Current.ProcessId != area.Current.ProcessId) return 2;
            object raw;
            if (!list.TryGetCurrentPattern(TablePattern.Pattern, out raw)) return 3;
            var table = (TablePattern)raw;
            var grid = (GridPattern)table;
            int rows = grid.Current.RowCount;
            int[] positions = Columns(list);
            if (positions == null) return 3;
            if (rows < 1) return 4;

            if (report) return Report(list, child, mdiClient);
            int limit = Math.Min(rows, 100);
            var counts = new int[Fields.Length];
            int dates = 0, codes = 0;
            for (int r = 0; r < limit; ++r)
            {
                for (int k = 0; k < positions.Length; ++k)
                {
                    string value;
                    try { value = PacsLocate.CellText(grid, r, positions[k], Fields[k]); }
                    catch (InvalidOperationException) { return 3; }
                    if (value.Length == 0) continue;
                    ++counts[k];
                    if (k == 0 && Regex.IsMatch(value, @"^[A-Za-z]{2,5}$")) ++codes;
                    if (k == 1 && IsDate(value)) ++dates;
                }
            }
            int[] after = Columns(list);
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

