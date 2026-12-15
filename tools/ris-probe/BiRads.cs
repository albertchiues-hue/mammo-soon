// BI-RADS category of a mammography report, read inside PacsBatch.exe so that
// report text never leaves the process. Only the category (or nothing) goes out.
//
// Rules (agreed with the reading radiologist):
// - "BI-RADS", "BIRADS", "bi rads" ... are the same token, any case.
// - A category counts only when the nearest non-blank line above it, or the same
//   line before the token, says Impression, IMP or Conclusion.
// - A date right before the token means the grade belongs to an earlier exam: skip.
// - Several different categories, or one outside Grades, give "" (manual review).
using System;
using System.Collections.Generic;
using System.Text.RegularExpressions;

static class BiRads
{
    const RegexOptions Opt = RegexOptions.IgnoreCase | RegexOptions.CultureInvariant;
    static readonly Regex Token = new Regex(@"(?<![a-z])bi[\s\-‐‑–—]*rads?(?![a-z])", Opt);
    static readonly Regex Grade = new Regex(@"\A[\s:：=\-]*(?:category|cat\.?)?[\s:：=\-]*([0-6])([abc])?(?![0-9a-z])", Opt);
    static readonly Regex DateBefore = new Regex(
        @"(?:[0-9]{4}[/\-.][0-9]{1,2}[/\-.][0-9]{1,2}|[0-9]{1,2}[/\-.][0-9]{1,2}[/\-.][0-9]{4}" +
        @"|[0-9]{2,3}[/\-.][0-9]{1,2}[/\-.][0-9]{1,2}|[0-9]{8})[\s:：,，;；()（）\[\]\-]*\z", Opt);
    static readonly Regex Heading = new Regex(@"impression|conclusion|(?<![a-z])imp(?![a-z])", Opt);
    public static readonly string[] Grades = { "0", "1", "2", "3", "4", "4A", "4B", "4C", "5", "6" };

    public static string Of(string text)
    {
        var lines = (text ?? "").Replace("\r\n", "\n").Replace('\r', '\n').Split('\n');
        var found = new HashSet<string>();
        for (int i = 0; i < lines.Length; ++i) {
            var line = lines[i];
            foreach (Match m in Token.Matches(line)) {
                var before = line.Substring(0, m.Index);
                if (DateBefore.IsMatch(before)) continue;
                string above = "";
                for (int j = i - 1; j >= 0; --j)
                    if (lines[j].Trim().Length > 0) { above = lines[j]; break; }
                if (!Heading.IsMatch(above) && !Heading.IsMatch(before)) continue;
                var g = Grade.Match(line.Substring(m.Index + m.Length));
                if (!g.Success) continue;
                var value = g.Groups[1].Value + g.Groups[2].Value.ToUpperInvariant();
                if (Array.IndexOf(Grades, value) < 0) return "";
                found.Add(value);
            }
        }
        if (found.Count != 1) return "";
        foreach (var v in found) return v;
        return "";
    }

    // Synthetic cases only. Run with: PacsBatch.exe --selftest
    static readonly string[,] Cases = {
        { "IMPRESSION:\nBI-RADS 2", "2" },
        { "Impression\nBIRADS category 4a, suspicious", "4A" },
        { "CONCLUSION:\n\nBI-RADS: 0, need additional evaluation", "0" },
        { "Impression: BI-RADS 1", "1" },
        { "Impression:\nbi rads 5", "5" },
        { "Impression:\nBI-RADS Category: 3", "3" },
        { "Impression:\nBI-RADS 2\nConclusion:\nBI-RADS 2", "2" },
        { "IMP：\nBI-Rads 2", "2" },
        { "IMP:\nbi-RADS CATEGORY 4b", "4B" },
        { "Imp: BIRADS 1", "1" },
        { "Comparison: 2023/05/01 BI-RADS 3\nIMPRESSION:\nBI-RADS 2", "2" },
        { "", "" },
        { "BI-RADS 2", "" },
        { "Findings:\nBI-RADS 2", "" },
        { "Impression:\nBenign calcification.\nBI-RADS 2", "" },
        { "Impression:\n2023/05/01 BI-RADS 3", "" },
        { "Impression:\n(2023-05-01, BIRADS 4B)", "" },
        { "Impression:\ncompared with 20230501: BI-RADS 2", "" },
        { "Impression:\n112/05/01 BI-RADS 2", "" },
        { "Impression:\nBI-RADS 2\nConclusion:\nBI-RADS 4", "" },
        { "Impression:\nBI-RADS 3A", "" },
        { "Impression:\nBI-RADS pending", "" },
        { "Important:\nBI-RADS 2", "" },
    };

    public static int SelfTest()
    {
        int failed = 0;
        for (int i = 0; i < Cases.GetLength(0); ++i) {
            var got = Of(Cases[i, 0]);
            if (got != Cases[i, 1]) {
                ++failed;
                Console.WriteLine("FAIL case {0}: expected [{1}] got [{2}]", i, Cases[i, 1], got);
            }
        }
        Console.WriteLine("SELFTEST {0} cases, {1} failed", Cases.GetLength(0), failed);
        return failed == 0 ? 0 : 1;
    }
}
