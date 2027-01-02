using System.Diagnostics;
using System.Globalization;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;

namespace POSViewer;

/// <summary>
/// Updates POSViewer when the Lora Settings page asks for it: downloads the installer to
/// C:\Lora Update, checks its SHA-256, reports progress to Lora, then closes and installs it
/// silently. The installer replaces the program files only; settings in %LocalAppData% stay.
/// </summary>
internal sealed class PosViewerUpdater
{
    private const string UpdateFolderName = "Lora Update";
    private static readonly TimeSpan CheckEvery = TimeSpan.FromMinutes(1);
    private DateTime _lastCheck = DateTime.MinValue;
    private bool _updating;
    private bool _pendingChecked;
    private bool _refusalLogged;

    public static string CurrentVersion
    {
        get
        {
            var version = Assembly.GetEntryAssembly()?.GetName().Version ?? new Version(0, 0);
            return version.Build > 0 ? $"{version.Major}.{version.Minor}.{version.Build}" : $"{version.Major}.{version.Minor}";
        }
    }

    internal static string UpdateFolder()
    {
        foreach (var candidate in new[]
                 {
                     Path.Combine(Path.GetPathRoot(Environment.SystemDirectory) ?? @"C:\", UpdateFolderName),
                     Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), UpdateFolderName),
                 })
        {
            try
            {
                Directory.CreateDirectory(candidate);
                var probe = Path.Combine(candidate, ".write-test");
                File.WriteAllText(probe, "ok");
                File.Delete(probe);
                return candidate;
            }
            catch (Exception)
            {
                // C:\ not writable for this user: use the user's own folder instead.
            }
        }
        throw new InvalidOperationException("No folder to download the update to.");
    }

    private static int[] VersionParts(string? value)
    {
        var parts = (value ?? string.Empty).Trim().Split('.');
        var numbers = new List<int>();
        foreach (var part in parts)
        {
            if (!int.TryParse(part, NumberStyles.None, CultureInfo.InvariantCulture, out var number))
            {
                return Array.Empty<int>();
            }
            numbers.Add(number);
        }
        return numbers.ToArray();
    }

    public static int CompareVersions(string? left, string? right)
    {
        var a = VersionParts(left);
        var b = VersionParts(right);
        for (var i = 0; i < Math.Max(a.Length, b.Length); i++)
        {
            var x = i < a.Length ? a[i] : 0;
            var y = i < b.Length ? b[i] : 0;
            if (x != y)
            {
                return x.CompareTo(y);
            }
        }
        return 0;
    }

    /// <summary>Called on every sync. Returns true when POSViewer must close so the installer can run.</summary>
    public async Task<bool> CheckAsync(HttpClient client, string apiBaseUrl, string branchName, Action<string> log)
    {
        if (_updating || DateTime.Now - _lastCheck < CheckEvery)
        {
            return false;
        }
        _lastCheck = DateTime.Now;
        var branchQuery = $"branch={Uri.EscapeDataString(branchName)}";
        try
        {
            if (!_pendingChecked)
            {
                _pendingChecked = true;
                await ReportUnfinishedInstallAsync(client, apiBaseUrl, branchQuery, log);
            }

            using var response = await client.GetAsync($"{apiBaseUrl}/api/posviewer/branch/update/?{branchQuery}&version={Uri.EscapeDataString(CurrentVersion)}");
            if (!response.IsSuccessStatusCode)
            {
                if (!_refusalLogged)
                {
                    _refusalLogged = true;
                    log($"WARNING: [UPDATE] Lora refused the update check ({(int)response.StatusCode}), so this PC cannot be updated from the website. Check the Branch key.");
                }
                return false;
            }
            _refusalLogged = false;
            using var document = JsonDocument.Parse(await response.Content.ReadAsStringAsync());
            var root = document.RootElement;
            if (!root.TryGetProperty("install", out var install) || !install.GetBoolean()
                || !root.TryGetProperty("latest", out var latest) || latest.ValueKind != JsonValueKind.Object)
            {
                return false;
            }
            var version = latest.GetProperty("version").GetString() ?? string.Empty;
            var sha256 = (latest.GetProperty("sha256").GetString() ?? string.Empty).ToLowerInvariant();
            var size = latest.GetProperty("size").GetInt64();
            if (CompareVersions(version, CurrentVersion) <= 0)
            {
                return false;
            }

            _updating = true;
            log($"[UPDATE] Lora asked for POSViewer {version}. Downloading...");
            var installer = await DownloadAsync(client, apiBaseUrl, branchQuery, $"LoraPOSReturns-Setup-{version}.exe", sha256, size, log);
            await ReportAsync(client, apiBaseUrl, branchQuery, "installing", $"Installing {version}. POSViewer restarts by itself.", 100);
            StartInstaller(installer, version);
            log($"[UPDATE] Installing POSViewer {version}. POSViewer closes now and starts again by itself.");
            return true;
        }
        catch (Exception ex)
        {
            _updating = false;
            log($"WARNING: [UPDATE] {ex.Message}");
            try
            {
                await ReportAsync(client, apiBaseUrl, branchQuery, "failed", ex.Message, 0);
            }
            catch (Exception)
            {
                // Lora unreachable: it is reported on the next try.
            }
            return false;
        }
    }

    internal static async Task<string> DownloadAsync(HttpClient client, string apiBaseUrl, string branchQuery, string fileName, string sha256, long size, Action<string> log)
    {
        var folder = UpdateFolder();
        var target = Path.Combine(folder, fileName);
        var partial = target + ".download";
        await ReportAsync(client, apiBaseUrl, branchQuery, "downloading", $"Downloading to {folder}", 0);

        // Slow branch internet: allow far longer than the normal 3-minute sync calls.
        using var downloader = new HttpClient { Timeout = TimeSpan.FromHours(2) };
        if (client.DefaultRequestHeaders.TryGetValues("X-Lora-Branch-Key", out var keys))
        {
            downloader.DefaultRequestHeaders.Add("X-Lora-Branch-Key", keys);
        }
        using (var response = await downloader.GetAsync($"{apiBaseUrl}/api/posviewer/branch/download/?{branchQuery}", HttpCompletionOption.ResponseHeadersRead))
        {
            if (!response.IsSuccessStatusCode)
            {
                throw new InvalidOperationException($"The download failed: {(int)response.StatusCode}.");
            }
            var total = response.Content.Headers.ContentLength ?? size;
            await using var source = await response.Content.ReadAsStreamAsync();
            await using var file = new FileStream(partial, FileMode.Create, FileAccess.Write, FileShare.None);
            var buffer = new byte[81920];
            long received = 0;
            var lastReported = 0;
            var lastReportAt = DateTime.Now;
            int read;
            while ((read = await source.ReadAsync(buffer)) > 0)
            {
                await file.WriteAsync(buffer.AsMemory(0, read));
                received += read;
                var percent = total > 0 ? (int)(received * 100 / total) : 0;
                if (percent >= lastReported + 5 && DateTime.Now - lastReportAt >= TimeSpan.FromSeconds(2))
                {
                    lastReported = percent;
                    lastReportAt = DateTime.Now;
                    await ReportAsync(client, apiBaseUrl, branchQuery, "downloading",
                        $"{received / 1048576.0:0.0} of {total / 1048576.0:0.0} MB", percent);
                }
            }
        }

        string actual;
        await using (var check = File.OpenRead(partial))
        {
            actual = Convert.ToHexString(await SHA256.HashDataAsync(check)).ToLowerInvariant();
        }
        if (!string.Equals(actual, sha256, StringComparison.Ordinal))
        {
            File.Delete(partial);
            throw new InvalidOperationException("The downloaded installer is damaged (checksum differs). Press Update again.");
        }
        File.Move(partial, target, overwrite: true);
        log($"[UPDATE] Downloaded and checked {target}.");
        return target;
    }

    private static void StartInstaller(string installer, string version)
    {
        var folder = Path.GetDirectoryName(installer)!;
        var logFile = Path.Combine(folder, $"install-{version}.log");
        var exe = Environment.ProcessPath ?? Application.ExecutablePath;
        var profile = ConnectionSettings.ProfileName == "default" ? string.Empty : $" --profile={ConnectionSettings.ProfileName}";
        File.WriteAllText(Path.Combine(folder, "pending.json"), JsonSerializer.Serialize(new { version, log = logFile, started = DateTime.Now }));

        // Wait until POSViewer has closed, install silently, then start POSViewer again
        // (the new one, or the old one if the install failed, which then reports it).
        var script = Path.Combine(folder, "run-update.cmd");
        File.WriteAllText(script, string.Join("\r\n",
            "@echo off",
            "ping 127.0.0.1 -n 5 > nul",
            $"\"{installer}\" /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS /LOG=\"{logFile}\"",
            "ping 127.0.0.1 -n 3 > nul",
            $"start \"\" \"{exe}\"{profile}",
            ""), Encoding.ASCII);
        Process.Start(new ProcessStartInfo("cmd.exe", $"/c \"{script}\"")
        {
            CreateNoWindow = true,
            UseShellExecute = false,
            WindowStyle = ProcessWindowStyle.Hidden,
            WorkingDirectory = folder,
        });
    }

    /// <summary>After a restart: if an install was started but this is still the old version, say so on Lora.</summary>
    private static async Task ReportUnfinishedInstallAsync(HttpClient client, string apiBaseUrl, string branchQuery, Action<string> log)
    {
        string pending;
        try
        {
            pending = Path.Combine(UpdateFolder(), "pending.json");
        }
        catch (Exception)
        {
            return;
        }
        if (!File.Exists(pending))
        {
            return;
        }
        using var document = JsonDocument.Parse(await File.ReadAllTextAsync(pending));
        var version = document.RootElement.GetProperty("version").GetString();
        var logFile = document.RootElement.GetProperty("log").GetString();
        File.Delete(pending);
        if (CompareVersions(CurrentVersion, version) >= 0)
        {
            log($"[UPDATE] Updated to POSViewer {CurrentVersion}.");
            return;
        }
        log($"WARNING: [UPDATE] The install of {version} did not finish. Log: {logFile}");
        await ReportAsync(client, apiBaseUrl, branchQuery, "failed", $"The installer did not finish; still on {CurrentVersion}. Log on the PC: {logFile}", 0);
    }

    /// <summary>Returns whether Lora accepted the report.</summary>
    internal static async Task<bool> ReportAsync(HttpClient client, string apiBaseUrl, string branchQuery, string status, string message, int progress)
    {
        var body = JsonSerializer.Serialize(new { status, message, progress });
        using var content = new StringContent(body, Encoding.UTF8, "application/json");
        using var response = await client.PostAsync($"{apiBaseUrl}/api/posviewer/branch/update/?{branchQuery}", content);
        return response.IsSuccessStatusCode;
    }
}
