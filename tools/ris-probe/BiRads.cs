// BI-RADS category and Impression section of a mammography report, read inside
// PacsBatch.exe. Only the category and the Impression/IMP/Conclusion section go
// out (for the assistant to review); the rest of the report never leaves.
//
// Rules (agreed with the reading radiologist):
// - "BI-RADS", "BIRADS", "bi rads" ... are the same token, any case.
// - A category counts only when the nearest non-blank line above it, or the same
//   line before the token, says Impression, IMP or Conclusion.
// - A date right before the token means the grade belongs to an earlier exam: skip.
// - Several different categories, or one outside Grades, give "" (manual review).
// - Safety net: every other undated BI-RADS token in the same Impression/IMP/
//   Conclusion section (up to the next section heading) must agree with it and
//   be readable, and no token may name two categories ("2/4", "2, 4"). Otherwise
//   "" (e.g. "Right: BI-RADS 2" then "Left: BI-RADS 4").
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
    static readonly Regex NextSection = new Regex(
        @"\A\s*(?:findings?|comparison|recommendations?|suggestions?|history|clinical|technique|indications?|notes?|addendum|reference)\b[^:：]{0,30}[:：]", Opt);
    static readonly Regex SecondGrade = new Regex(@"\A\s*(?:/|,|，|、|&|-|~|and|or|to)\s*(?:category|cat\.?)?\s*[0-6]", Opt);
    public static readonly string[] Grades = { "0", "1", "2", "3", "4", "4A", "4B", "4C", "5", "6" };

    public static string Of(string text)
    {
        var lines = (text ?? "").Replace("\r\n", "\n").Replace('\r', '\n').Split('\n');
        var accepted = new HashSet<string>();   // tokens right under a heading (the rule)
        var nearby = new HashSet<string>();     // other tokens in the same section (must agree)
        bool section = false;
        for (int i = 0; i < lines.Length; ++i) {
            var line = lines[i];
            if (Heading.IsMatch(line)) section = true;
            else if (NextSection.IsMatch(line)) section = false;
            foreach (Match m in Token.Matches(line)) {
                var before = line.Substring(0, m.Index);
                if (DateBefore.IsMatch(before)) continue;
                string above = "";
                for (int j = i - 1; j >= 0; --j)
                    if (lines[j].Trim().Length > 0) { above = lines[j]; break; }
                bool direct = Heading.IsMatch(above) || Heading.IsMatch(before);
                if (!direct && !section) continue;
                var rest = line.Substring(m.Index + m.Length);
                var g = Grade.Match(rest);
                if (!g.Success) return "";
                var value = g.Groups[1].Value + g.Groups[2].Value.ToUpperInvariant();
                if (Array.IndexOf(Grades, value) < 0) return "";
                if (SecondGrade.IsMatch(rest.Substring(g.Length))) return "";
                (direct ? accepted : nearby).Add(value);
            }
        }
        if (accepted.Count != 1) return "";
        string result = "";
        foreach (var v in accepted) result = v;
        foreach (var v in nearby) if (v != result) return "";
        return result;
    }

    public const int ImpressionLimit = 4000;

    // The Impression/IMP/Conclusion section(s): from each heading line up to the
    // next section heading or the end. "" when the report has no such heading.
    public static string Impression(string text)
    {
        var lines = (text ?? "").Replace("\r\n", "\n").Replace('\r', '\n').Split('\n');
        var kept = new List<string>();
        bool section = false;
        foreach (var line in lines) {
            if (Heading.IsMatch(line)) section = true;
            else if (NextSection.IsMatch(line)) section = false;
            if (section) kept.Add(line.TrimEnd());
        }
        var result = String.Join("\n", kept).Trim();
        return result.Length > ImpressionLimit ? result.Substring(0, ImpressionLimit) : result;
    }

    static readonly string[,] Sections = {
        { "FINDINGS:\nScattered densities.\nIMPRESSION:\nBI-RADS 2\nRecommendation: annual", "IMPRESSION:\nBI-RADS 2" },
        { "IMP：\nBI-Rads 1\n", "IMP：\nBI-Rads 1" },
        { "Findings only.", "" },
    };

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
        // Whole-section safety net.
        { "IMPRESSION:\nRight: BI-RADS 2\nLeft: BI-RADS 4", "" },
        { "IMPRESSION:\nBI-RADS 2/4", "" },
        { "IMPRESSION:\nBI-RADS 2, 4", "" },
        { "IMPRESSION:\nBI-RADS category 2 and 4", "" },
        { "IMPRESSION:\nBI-RADS 2\n1. Benign.\n2. Left BI-RADS 4", "" },
        { "IMPRESSION:\nBI-RADS 2\nBI-RADS: pending biopsy", "" },
        { "IMPRESSION:\nBI-RADS 2\nBoth breasts BI-RADS 2", "2" },
        { "IMPRESSION:\nBI-RADS 2\n(prior 2023/01/01 BI-RADS 3)", "2" },
        { "IMPRESSION:\nBI-RADS 2\nRecommendation: annual screening", "2" },
        { "IMPRESSION:\nBI-RADS 2\n\nFINDINGS:\nprevious BI-RADS 3 lesion", "2" },
        { "Findings:\nprior BI-RADS 3 lesion, now resolved.\nIMPRESSION:\nBI-RADS 1", "1" },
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
        for (int i = 0; i < Sections.GetLength(0); ++i) {
            var got = Impression(Sections[i, 0]);
            if (got != Sections[i, 1]) {
                ++failed;
                Console.WriteLine("FAIL section {0}", i);
            }
        }
        Console.WriteLine("SELFTEST {0} cases, {1} failed", Cases.GetLength(0) + Sections.GetLength(0), failed);
        return failed == 0 ? 0 : 1;
    }
}
