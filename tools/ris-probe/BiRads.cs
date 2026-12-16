// PACS review excerpt: Impression for a known grade, otherwise the last 15 lines.
//
// Rules (agreed with the reading radiologist):
// - "BI-RADS", "BIRADS", "bi rads" ... are the same token, any case.
// - Explicit ACR BI-RADS Category labels may stand alone outside history/comparison.
// - Otherwise a category counts only when the nearest non-blank line above it, or the same
//   line before the token, says Impression, IMP or Conclusion.
// - A date right before the token means the grade belongs to an earlier exam: skip.
// - Several different categories, or one outside Grades, give "" (manual review).
// - Safety net: every other undated BI-RADS token in the same Impression/IMP/
//   Conclusion section (up to the next section heading) must agree with it and
//   be readable, and no token may name two categories ("2/4", "2, 4"). Otherwise
//   "" (e.g. "Right: BI-RADS 2" then "Left: BI-RADS 4").
// - A standalone ACR label (outside any Impression section) has no section to
//   check, so every other undated, non-history token in the report must agree
//   with it and be readable (e.g. "ACR BI-RADS Category 2" then "Left: BI-RADS 4").
using System;
using System.Collections.Generic;
using System.Text.RegularExpressions;

static class BiRads
{
    const RegexOptions Opt = RegexOptions.IgnoreCase | RegexOptions.CultureInvariant;
    static readonly Regex Token = new Regex(@"(?<![a-z])(?:(?<acr>acr)[\s:：\-]+)?bi[\s\-‐‑–—]*rads?(?![a-z])", Opt);
    static readonly Regex CategoryLabel = new Regex(@"\A[\s:：=\-]*category\b", Opt);
    static readonly Regex Historical = new Regex(@"\A\s*(?:history|clinical history|comparison|prior|previous)\b", Opt);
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
        string unused;
        return Parse(text, out unused);
    }

    static string Parse(string text, out string acrLine)
    {
        acrLine = "";
        var lines = (text ?? "").Replace("\r\n", "\n").Replace('\r', '\n').Split('\n');
        var accepted = new HashSet<string>();   // tokens right under a heading (the rule)
        var nearby = new HashSet<string>();     // other tokens in the same section (must agree)
        var loose = new HashSet<string>();      // tokens outside any section ("" = unreadable)
        bool section = false, history = false, standalone = false;
        for (int i = 0; i < lines.Length; ++i) {
            var line = lines[i];
            if (Heading.IsMatch(line)) { section = true; history = false; }
            else if (Historical.IsMatch(line)) { section = false; history = true; }
            else if (NextSection.IsMatch(line)) { section = false; history = false; }
            foreach (Match m in Token.Matches(line)) {
                var before = line.Substring(0, m.Index);
                if (DateBefore.IsMatch(before)) continue;
                string above = "";
                for (int j = i - 1; j >= 0; --j)
                    if (lines[j].Trim().Length > 0) { above = lines[j]; break; }
                bool direct = Heading.IsMatch(above) || Heading.IsMatch(before);
                var rest = line.Substring(m.Index + m.Length);
                bool acr = m.Groups["acr"].Success && CategoryLabel.IsMatch(rest);
                if (acr && history) continue;
                if (acr && (section || Regex.IsMatch(before, @"^\s*(?:(?:assessment|final assessment|result)\s*[:：])?\s*$", Opt))) {
                    direct = true;
                    if (!section) standalone = true;
                }
                if (!direct && !section) {
                    if (!history) loose.Add(Read(rest));
                    continue;
                }
                var value = Read(rest);
                if (value.Length == 0) return "";
                if (direct && acr) acrLine = line.Trim();
                (direct ? accepted : nearby).Add(value);
            }
        }
        if (accepted.Count != 1) return "";
        string result = "";
        foreach (var v in accepted) result = v;
        foreach (var v in nearby) if (v != result) return "";
        if (standalone) foreach (var v in loose) if (v != result) return "";
        return result;
    }

    // The single category right after a token, or "" if missing, unknown or doubled ("2/4").
    static string Read(string rest)
    {
        var g = Grade.Match(rest);
        if (!g.Success) return "";
        var value = g.Groups[1].Value + g.Groups[2].Value.ToUpperInvariant();
        if (Array.IndexOf(Grades, value) < 0) return "";
        if (SecondGrade.IsMatch(rest.Substring(g.Length))) return "";
        return value;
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

    public static string ReviewText(string text, string grade)
    {
        if (!String.IsNullOrEmpty(grade)) {
            string excerpt = Impression(text);
            // Only include the actual accepted label, not a matching historical line.
            string acrLine;
            if (Parse(text, out acrLine) == grade && acrLine.Length > 0 && !excerpt.Contains(acrLine))
                excerpt = (acrLine + "\n" + excerpt).Trim();
            return excerpt.Length > ImpressionLimit ? excerpt.Substring(0, ImpressionLimit) : excerpt;
        }
        var lines = (text ?? "").TrimEnd().Replace("\r\n", "\n").Replace('\r', '\n').Split('\n');
        int count = Math.Min(15, lines.Length);
        return String.Join("\n", lines, lines.Length - count, count);
    }

    static readonly string[,] Sections = {
        { "FINDINGS:\nScattered densities.\nIMPRESSION:\nBI-RADS 2\nRecommendation: annual", "IMPRESSION:\nBI-RADS 2" },
        { "IMP：\nBI-Rads 1\n", "IMP：\nBI-Rads 1" },
        { "Findings only.", "" },
    };

    // Synthetic cases only. Run with: PacsBatch.exe --selftest
    static readonly string[,] Cases = {
        { "ACR BI-RADS category 2", "2" },
        { "Assessment: ACR BI-RADS category 4A", "4A" },
        { "Impression: BI-RADS 2\nACR BI-RADS category 4B", "" },
        { "acr bi-rads CATEGORY: 4c", "4C" },
        { "Findings: dense\nACR BI-RADS category：0", "0" },
        { "Impression:\nBenign.\nACR BI-RADS category 2", "2" },
        { "Comparison:\nACR BI-RADS category 3", "" },
        { "History: ACR BI-RADS category 4\nImpression: BI-RADS 1", "1" },
        { "Impression:\n2024-05-04 ACR BI-RADS category 3", "" },
        { "ACR BI-RADS category 2\nACR BI-RADS category 4", "" },
        { "ACR BI-RADS category 1/4", "" },
        { "ACR BI-RADS category 7", "" },
        // A standalone ACR label must agree with every other token in the report.
        { "ACR BI-RADS Category 2\nLeft: BI-RADS 4", "" },
        { "Right: ACR BI-RADS Category 4\nACR BI-RADS Category 2", "" },
        { "ACR BI-RADS Category 2\nBI-RADS 4", "" },
        { "ACR BI-RADS Category 2\nBI-RADS: pending", "" },
        { "ACR BI-RADS Category 2\nBoth breasts BI-RADS 2", "2" },
        { "ACR BI-RADS Category 2\nComparison: BI-RADS 3", "2" },
        { "ACR BI-RADS Category 2\n2023/05/01 BI-RADS 3", "2" },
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
        var tail = "2\n3\n4\n5\n6\n7\n8\n9\n10\n11\n12\n13\n14\n15\n16";
        var report = "IMPRESSION: unclear\r\n1\r" + tail + "\n\n";
        if (ReviewText(report, Of(report)) != tail) ++failed;
        if (ReviewText("Short\r\nreport", "") != "Short\nreport") ++failed;
        if (ReviewText("", "") != "") ++failed;
        if (ReviewText(Sections[0, 0], "2") != Sections[0, 1]) ++failed;
        if (ReviewText("Findings: text\nACR BI-RADS category 2", "2") != "ACR BI-RADS category 2") ++failed;
        Console.WriteLine("SELFTEST {0} cases, {1} failed", Cases.GetLength(0) + Sections.GetLength(0) + 5, failed);
        return failed == 0 ? 0 : 1;
    }
}
