using System.Diagnostics;
using System.Net;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.Json;
using Microsoft.Win32;

namespace POSViewer;

/// <summary>
/// Updates Lora Fiscalisation (LoraPOS, lora.exe) on this PC when the Lora Settings page asks for it.
/// The app talks to ZIMRA and closing its window only hides it, so it is stopped here, and only at a
/// moment when it is not sending or saving anything. It is always opened again afterwards.
/// </summary>
public sealed class FiscalAppUpdater
{
    private const string ExeName = "lora.exe";
    private const string RunKey = @"Software\Microsoft\Windows\CurrentVersion\Run";
    private const string RunValue = "LoraPOSGateway";
    private static readonly TimeSpan CheckEvery = TimeSpan.FromMinutes(1);
    // The app keeps a ZIMRA connection open for 15 seconds after its last request, so no
    // connection for this long means that request was answered and saved.
    private static readonly TimeSpan QuietFor = TimeSpan.FromSeconds(8);
    private static readonly TimeSpan GiveUpAfter = TimeSpan.FromMinutes(30);
    // Left behind by a crash or power cut; nothing is working on it any more.
    private static readonly TimeSpan AbandonedAfter = TimeSpan.FromMinutes(10);

    private readonly string _uninstallKey;
    private readonly string _dataFolder;
    private readonly int _singleCopyPort;
    private readonly Dictionary<string, DateTime> _processingSeen = new(StringComparer.OrdinalIgnoreCase);
    private DateTime _lastCheck = DateTime.MinValue;
    private string? _unreportedFailure;
    private bool _refusalLogged;

    public FiscalAppUpdater(
        string dataFolder = "",
        string uninstallKey = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\{6AA904F8-A297-49B0-B793-6FCB6E4437F1}_is1",
        int singleCopyPort = 47391)
    {
        _dataFolder = string.IsNullOrWhiteSpace(dataFolder) ? FiscalReceiptUploader.FindDataFolder() : dataFolder.Trim();
        _uninstallKey = uninstallKey;
        _singleCopyPort = singleCopyPort;
    }

    /// <summary>True while an update is downloading, waiting or installing; POSViewer must stay open.</summary>
    public bool Busy { get; private set; }

    /// <summary>Called on every sync. Reports the installed version; an update runs on in the background.</summary>
    public async Task CheckAsync(HttpClient client, string apiBaseUrl, string branchName, Action<string> log)
    {
        if (Busy || DateTime.Now - _lastCheck < CheckEvery)
        {
            return;
        }
        _lastCheck = DateTime.Now;
        var query = $"app=fiscal&branch={Uri.EscapeDataString(branchName)}";
        try
        {
            var installed = FindInstalled();
            using var response = await client.GetAsync($"{apiBaseUrl}/api/posviewer/branch/update/?{query}&version={Uri.EscapeDataString(installed?.Version ?? string.Empty)}");
            if (!response.IsSuccessStatusCode)
            {
                if (!_refusalLogged)
                {
                    _refusalLogged = true;
                    log($"WARNING: [UPDATE] Lora refused the update check for Lora Fiscalisation ({(int)response.StatusCode}). Check the Branch key.");
                }
                return;
            }
            _refusalLogged = false;
            using var document = JsonDocument.Parse(await response.Content.ReadAsStringAsync());
            var root = document.RootElement;
            if (installed is null
                || !root.TryGetProperty("install", out var install) || install.ValueKind != JsonValueKind.True
                || !root.TryGetProperty("latest", out var latest) || latest.ValueKind != JsonValueKind.Object)
            {
                _unreportedFailure = null;
                return;
            }
            if (_unreportedFailure is not null)
            {
                // Lora has not heard that this failed: tell it, rather than stopping the app again.
                if (await PosViewerUpdater.ReportAsync(client, apiBaseUrl, query, "failed", _unreportedFailure, 0))
                {
                    _unreportedFailure = null;
                }
                return;
            }
            var version = latest.GetProperty("version").GetString() ?? string.Empty;
            if (PosViewerUpdater.CompareVersions(version, installed.Version) <= 0)
            {
                return;
            }
            var sha256 = (latest.GetProperty("sha256").GetString() ?? string.Empty).ToLowerInvariant();
            var size = latest.GetProperty("size").GetInt64();
            client.DefaultRequestHeaders.TryGetValues("X-Lora-Branch-Key", out var keys);
            Busy = true;
            _ = UpdateAsync(installed, version, sha256, size, keys?.FirstOrDefault(), apiBaseUrl, query, log);
        }
        catch (Exception ex)
        {
            log($"WARNING: [UPDATE] Lora Fiscalisation: {ex.Message}");
        }
    }

    private async Task UpdateAsync(InstalledApp installed, string version, string sha256, long size, string? key, string apiBaseUrl, string query, Action<string> log)
    {
        using var client = new HttpClient { Timeout = TimeSpan.FromMinutes(1) };
        if (!string.IsNullOrEmpty(key))
        {
            client.DefaultRequestHeaders.Add("X-Lora-Branch-Key", key);
        }
        try
        {
            var folder = PosViewerUpdater.UpdateFolder();
            // Two POSViewer profiles on one PC must not install it at the same time.
            using var onlyOne = TryLock(Path.Combine(folder, "fiscal-update.lock"));
            if (onlyOne is null)
            {
                return;
            }
            log($"[UPDATE] Lora asked for Lora Fiscalisation {version}. Downloading...");
            var installer = await PosViewerUpdater.DownloadAsync(client, apiBaseUrl, query, $"LoraPOS-Setup-{version}-x64.exe", sha256, size, log);

            await TryReportAsync(client, apiBaseUrl, query, "installing", "Waiting for a moment when no receipt is being sent to ZIMRA.");
            log("[UPDATE] Waiting until Lora Fiscalisation is not sending or saving a receipt...");
            var wasRunning = await StopWhenQuietAsync(installed.Exe);
            log($"[UPDATE] Installing Lora Fiscalisation {version}...");
            await InstallAsync(installer, installed.Exe, version, wasRunning, folder,
                () => TryReportAsync(client, apiBaseUrl, query, "installing", $"Installing {version}. Lora Fiscalisation opens again by itself."));

            var now = FindInstalled()?.Version;
            if (PosViewerUpdater.CompareVersions(now, version) < 0)
            {
                throw new InvalidOperationException($"The installer did not finish; still on {now ?? installed.Version}. Log on the PC: {LogFile(folder, version)}");
            }
            if (wasRunning && !await WaitUntilRunningAsync(installed.Exe))
            {
                throw new InvalidOperationException($"{version} is installed, but Lora Fiscalisation did not open again. Open it on the branch PC.");
            }
            log($"[UPDATE] Lora Fiscalisation is now {now}.");
            _lastCheck = DateTime.MinValue; // the next sync reports the new version, which Lora shows as done
        }
        catch (Exception ex)
        {
            log($"WARNING: [UPDATE] Lora Fiscalisation: {ex.Message}");
            _unreportedFailure = await TryReportAsync(client, apiBaseUrl, query, "failed", ex.Message) ? null : ex.Message;
        }
        finally
        {
            Busy = false;
        }
    }

    private static FileStream? TryLock(string path)
    {
        try
        {
            return new FileStream(path, FileMode.OpenOrCreate, FileAccess.ReadWrite, FileShare.None);
        }
        catch (IOException)
        {
            return null;
        }
    }

    private static async Task<bool> TryReportAsync(HttpClient client, string apiBaseUrl, string query, string status, string message)
    {
        try
        {
            return await PosViewerUpdater.ReportAsync(client, apiBaseUrl, query, status, message, 0);
        }
        catch (Exception ex) when (ex is HttpRequestException or TaskCanceledException)
        {
            return false; // internet down: carry on
        }
    }

    private InstalledApp? FindInstalled()
    {
        using var key = Registry.CurrentUser.OpenSubKey(_uninstallKey);
        var folder = key?.GetValue("InstallLocation") as string;
        var version = key?.GetValue("DisplayVersion") as string;
        if (string.IsNullOrWhiteSpace(folder) || string.IsNullOrWhiteSpace(version))
        {
            return null;
        }
        var exe = Path.GetFullPath(Path.Combine(folder, ExeName));
        return File.Exists(exe) ? new InstalledApp(exe, version.Trim()) : null;
    }

    // ---- stopping the app safely ----

    /// <summary>Returns whether the app was running.</summary>
    private async Task<bool> StopWhenQuietAsync(string exe)
    {
        _processingSeen.Clear();
        var giveUp = DateTime.UtcNow + GiveUpAfter;
        DateTime? quietSince = null;
        while (true)
        {
            var running = false;
            var busy = await Task.Run(() =>
            {
                var processes = FindRunning(exe);
                try
                {
                    running = processes.Count > 0;
                    return running ? BusyReason(processes) : null;
                }
                finally
                {
                    processes.ForEach(process => process.Dispose());
                }
            });
            if (!running)
            {
                return false;
            }
            if (busy is not null)
            {
                quietSince = null;
            }
            else if (DateTime.UtcNow - (quietSince ??= DateTime.UtcNow) >= QuietFor)
            {
                if (await Task.Run(() => TryStop(exe)))
                {
                    return true;
                }
                quietSince = null;
            }
            if (DateTime.UtcNow > giveUp)
            {
                throw new InvalidOperationException($"Lora Fiscalisation was busy for {GiveUpAfter.TotalMinutes:0} minutes ({busy ?? "working"}), so it was left alone. Press Update again later.");
            }
            await Task.Delay(1000);
        }
    }

    /// <summary>
    /// Freezes the app, looks once more, and closes it only if it is still idle. Being frozen, it
    /// cannot start on a receipt between the look and the close.
    /// </summary>
    private bool TryStop(string exe)
    {
        var processes = FindRunning(exe);
        var frozen = new List<Process>();
        try
        {
            foreach (var process in processes)
            {
                if (NtSuspendProcess(process.Handle) != 0)
                {
                    throw new InvalidOperationException("Windows did not allow POSViewer to close Lora Fiscalisation.");
                }
                frozen.Add(process);
            }
            if (BusyReason(processes) is not null)
            {
                return false;
            }
            foreach (var process in processes)
            {
                process.Kill();
                frozen.Remove(process);
            }
            foreach (var process in processes)
            {
                if (!process.WaitForExit(15000))
                {
                    throw new InvalidOperationException("Lora Fiscalisation did not close.");
                }
            }
            return true;
        }
        finally
        {
            foreach (var process in frozen)
            {
                _ = NtResumeProcess(process.Handle);
            }
            processes.ForEach(process => process.Dispose());
        }
    }

    private static List<Process> FindRunning(string exe)
    {
        var found = new List<Process>();
        foreach (var process in Process.GetProcessesByName(Path.GetFileNameWithoutExtension(exe)))
        {
            string? path = null;
            try
            {
                path = process.MainModule?.FileName;
            }
            catch (InvalidOperationException)
            {
                // It closed just now.
            }
            catch (System.ComponentModel.Win32Exception) when (!HasExited(process))
            {
                process.Dispose();
                throw new InvalidOperationException("Lora Fiscalisation runs as administrator or another Windows user, so POSViewer cannot update it. Open it normally and press Update again.");
            }
            catch (System.ComponentModel.Win32Exception)
            {
                // It closed just now.
            }
            if (string.Equals(path, exe, StringComparison.OrdinalIgnoreCase))
            {
                found.Add(process);
            }
            else
            {
                process.Dispose();
            }
        }
        return found;
    }

    private static bool HasExited(Process process)
    {
        try
        {
            return process.HasExited;
        }
        catch (System.ComponentModel.Win32Exception)
        {
            return false;
        }
    }

    private string? BusyReason(List<Process> processes)
    {
        // The app renames a receipt to *.processing until ZIMRA has answered and it is saved and printed.
        var current = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var input = InputFolder();
        if (Directory.Exists(input))
        {
            current.UnionWith(Directory.EnumerateFiles(input, "*.processing"));
        }
        foreach (var gone in _processingSeen.Keys.Where(path => !current.Contains(path)).ToList())
        {
            _processingSeen.Remove(gone);
        }
        foreach (var path in current)
        {
            _processingSeen.TryAdd(path, DateTime.UtcNow);
        }
        if (_processingSeen.Values.Any(since => DateTime.UtcNow - since < AbandonedAfter))
        {
            return "a receipt is being fiscalised";
        }
        if (HasConnection(processes.Select(process => process.Id).ToHashSet()))
        {
            return "talking to ZIMRA";
        }
        if (Directory.Exists(_dataFolder)
            && new DirectoryInfo(_dataFolder).EnumerateFiles().Any(file => DateTime.UtcNow - file.LastWriteTimeUtc is var age && age < TimeSpan.FromSeconds(3) && age > TimeSpan.FromSeconds(-3)))
        {
            return "saving";
        }
        return null;
    }

    private string InputFolder()
    {
        var settingsPath = Path.Combine(_dataFolder, "shared_preferences.json");
        if (File.Exists(settingsPath))
        {
            using var settings = JsonDocument.Parse(FiscalReceiptUploader.ReadWithoutBlocking(settingsPath, ".lora-update-read"));
            if (settings.RootElement.TryGetProperty("flutter.gateway_unsigned_path", out var path)
                && path.GetString() is { Length: > 0 } chosen)
            {
                return chosen;
            }
        }
        return @"C:\Fiscal\Input";
    }

    /// <summary>Whether any of these processes has an open connection to another computer.</summary>
    private static bool HasConnection(HashSet<int> processIds) =>
        HasConnection(processIds, AddressFamily.InterNetwork, rowSize: 24, stateAt: 0, remoteAt: 12, addressSize: 4, pidAt: 20)
        || HasConnection(processIds, AddressFamily.InterNetworkV6, rowSize: 56, stateAt: 48, remoteAt: 24, addressSize: 16, pidAt: 52);

    private static bool HasConnection(HashSet<int> processIds, AddressFamily family, int rowSize, int stateAt, int remoteAt, int addressSize, int pidAt)
    {
        const int ownerPidAll = 5;
        const uint bufferTooSmall = 122;
        var size = 64 * 1024;
        for (var attempt = 0; attempt < 10; attempt++)
        {
            var buffer = Marshal.AllocHGlobal(size);
            try
            {
                var result = GetExtendedTcpTable(buffer, ref size, false, (int)family, ownerPidAll, 0);
                if (result == bufferTooSmall)
                {
                    size += 8 * 1024; // it may grow again before the next call
                    continue;
                }
                if (result != 0)
                {
                    throw new InvalidOperationException($"Could not read this PC's connections (Windows error {result}).");
                }
                var count = Marshal.ReadInt32(buffer);
                for (var index = 0; index < count; index++)
                {
                    var row = buffer + 4 + index * rowSize;
                    // 3 SYN sent, 4 SYN received, 5 established, 8 answered and closed by the other side
                    if (!processIds.Contains(Marshal.ReadInt32(row + pidAt)) || Marshal.ReadInt32(row + stateAt) is not (3 or 4 or 5 or 8))
                    {
                        continue;
                    }
                    var address = new byte[addressSize];
                    Marshal.Copy(row + remoteAt, address, 0, addressSize);
                    if (!IPAddress.IsLoopback(new IPAddress(address)))
                    {
                        return true;
                    }
                }
                return false;
            }
            finally
            {
                Marshal.FreeHGlobal(buffer);
            }
        }
        throw new InvalidOperationException("Could not read this PC's connections.");
    }

    // ---- installing ----

    private static string LogFile(string folder, string version) => Path.Combine(folder, $"install-fiscal-{version}.log");

    private async Task InstallAsync(string installer, string exe, string version, bool reopen, string folder, Func<Task> started)
    {
        var resultFile = Path.Combine(folder, "fiscal-install-result.txt");
        File.Delete(resultFile);
        using (var run = Registry.CurrentUser.OpenSubKey(RunKey))
        {
            // The installer would switch "Start with Windows" back on if it was turned off in the app.
            var tasks = run?.GetValue(RunValue) is null ? " /MERGETASKS=\"!startup\"" : string.Empty;
            // A script of its own, so the app is opened again even if POSViewer is closed meanwhile.
            var lines = new List<string>
            {
                "@echo off",
                "chcp 65001 > nul",
                $"\"{Batch(installer)}\" /VERYSILENT /SUPPRESSMSGBOXES /NORESTART{tasks} /LOG=\"{Batch(LogFile(folder, version))}\"",
                $"> \"{Batch(resultFile)}\" echo %ERRORLEVEL%",
            };
            if (reopen)
            {
                lines.Add("ping 127.0.0.1 -n 6 > nul"); // KeepClosed below lets go first
                lines.Add($"start \"\" /D \"{Batch(Path.GetDirectoryName(exe)!)}\" \"{Batch(exe)}\"");
            }
            lines.Add(string.Empty);
            File.WriteAllText(Path.Combine(folder, "run-fiscal-update.cmd"), string.Join("\r\n", lines), new UTF8Encoding(false));
        }

        using var keepClosed = new KeepClosed(_singleCopyPort);
        using var script = Process.Start(new ProcessStartInfo("cmd.exe", $"/c \"{Path.Combine(folder, "run-fiscal-update.cmd")}\"")
        {
            CreateNoWindow = true,
            UseShellExecute = false,
            WorkingDirectory = folder,
        });
        await started();
        var giveUp = DateTime.UtcNow + TimeSpan.FromMinutes(10);
        while (!File.Exists(resultFile) && script is { HasExited: false })
        {
            if (DateTime.UtcNow > giveUp)
            {
                throw new InvalidOperationException($"The installer is taking more than 10 minutes. Check the branch PC. Log: {LogFile(folder, version)}");
            }
            await Task.Delay(500);
        }
    }

    private static string Batch(string path) => path.Replace("%", "%%");

    private static async Task<bool> WaitUntilRunningAsync(string exe)
    {
        for (var second = 0; second < 40; second++)
        {
            await Task.Delay(1000);
            var processes = await Task.Run(() => FindRunning(exe));
            processes.ForEach(process => process.Dispose());
            // Seen after the script's 5-second wait, so give it time to fail at starting too.
            if (processes.Count > 0 && second >= 12)
            {
                return true;
            }
        }
        return false;
    }

    /// <summary>
    /// The app allows one copy: a new one asks this port whether another is running and quits if so.
    /// Answering for it keeps the app closed if somebody clicks its icon during the install.
    /// </summary>
    private sealed class KeepClosed : IDisposable
    {
        private readonly TcpListener _listener;

        public KeepClosed(int port)
        {
            _listener = new TcpListener(IPAddress.Loopback, port);
            try
            {
                _listener.Start();
                _ = AnswerAsync();
            }
            catch (SocketException)
            {
                // Something else uses the port; the install goes on without this protection.
            }
        }

        private async Task AnswerAsync()
        {
            try
            {
                while (true)
                {
                    using var caller = await _listener.AcceptTcpClientAsync();
                    await caller.GetStream().WriteAsync(Encoding.ASCII.GetBytes("LORAPOS-GATEWAY"));
                }
            }
            catch (Exception ex) when (ex is SocketException or IOException or ObjectDisposedException or InvalidOperationException)
            {
                // Stopped.
            }
        }

        public void Dispose() => _listener.Stop();
    }

    private sealed record InstalledApp(string Exe, string Version);

    [DllImport("ntdll.dll")]
    private static extern int NtSuspendProcess(IntPtr process);

    [DllImport("ntdll.dll")]
    private static extern int NtResumeProcess(IntPtr process);

    [DllImport("iphlpapi.dll")]
    private static extern uint GetExtendedTcpTable(IntPtr table, ref int size, bool order, int family, int tableClass, uint reserved);
}
