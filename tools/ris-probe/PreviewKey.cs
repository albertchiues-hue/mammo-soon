using System;
using System.Diagnostics;
using System.IO;
using System.Security.Cryptography;
using System.Text.RegularExpressions;

// Adapter for one verified worklist selection. Only a fixed status code or
// validated numeric counts may leave the provider, never its raw output.
static class PreviewKey
{
    static readonly string Adapter = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "StudySummary.ps1");
    internal static bool Installed()
    {
        return File.Exists(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile),
            @".gemini\antigravity\scratch\infinitt_preview_reader\Watch-InfinittPreview.ps1"));
    }

    static bool Verified(Stream stream)
    {
        using (var sha = SHA256.Create())
            return stream.Length > 50 && BitConverter.ToString(sha.ComputeHash(stream)).Replace("-", "") == StudyService.Hash;
    }

    internal static bool Available()
    {
        try {
            using (var stream = File.OpenRead(Adapter)) return Verified(stream);
        } catch (IOException) { return false; }
          catch (UnauthorizedAccessException) { return false; }
    }

    static string Filter(string line)
    {
        string value = (line ?? "").Trim();
        return Regex.IsMatch(value, @"\A(OK [1-9][0-9]{0,19}( [0-9]{1,7}){4}|MISMATCH|NO_PREVIEW|AUTH|TLS|SERVICE|INVALID)\z")
            ? value : "INVALID";
    }

    internal static string Read(int pid, string patient, string accession, string day, string key)
    {
        try {
            using (var file = File.OpenRead(Adapter)) {
                if (!Verified(file)) return "NO_SERVICE";
                var start = new ProcessStartInfo {
                    FileName = Path.Combine(Environment.SystemDirectory, @"WindowsPowerShell\v1.0\powershell.exe"),
                    Arguments = "-NoProfile -NonInteractive -File \"" + Adapter + "\"",
                    UseShellExecute = false, CreateNoWindow = true, WindowStyle = ProcessWindowStyle.Hidden,
                    RedirectStandardInput = true, RedirectStandardOutput = true, RedirectStandardError = true
                };
                using (var process = Process.Start(start)) {
                    var output = process.StandardOutput.ReadToEndAsync();
                    process.BeginErrorReadLine();
                    process.StandardInput.WriteLine("{0} {1} {2} {3} {4}", pid, patient, accession, day,
                        key.Length == 0 ? "-" : key);
                    process.StandardInput.Close();
                    if (!process.WaitForExit(15000)) {
                        process.Kill();
                        return "OFFLINE";
                    }
                    if (process.ExitCode != 0 || !output.Wait(1000)) return "NO_SERVICE";
                    return Filter(output.Result);
                }
            }
        } catch (IOException) { return "NO_SERVICE"; }
          catch (UnauthorizedAccessException) { return "NO_SERVICE"; }
          catch (InvalidOperationException) { return "NO_SERVICE"; }
          catch (ArgumentException) { return "NO_SERVICE"; }
          catch (System.ComponentModel.Win32Exception) { return "NO_SERVICE"; }
          catch (AggregateException) { return "NO_SERVICE"; }
    }

    internal static int SelfTest()
    {
        int failed = Filter("OK 24 1 2 0 0\r\n") == "OK 24 1 2 0 0" ? 0 : 1;
        if (Filter("OK 24 1 -1 0 0") != "INVALID") ++failed;
        if (Filter("OK 24 1 0 0 0\nOK 25 0 1 0 0") != "INVALID") ++failed;
        if (Filter("MISMATCH") != "MISMATCH") ++failed;
        Console.WriteLine("PREVIEW 4 cases, {0} failed, adapter={1} provider={2}", failed, Available(), Installed());
        return failed == 0 ? 0 : 1;
    }
}
