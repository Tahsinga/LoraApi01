using Microsoft.Win32;
using POSViewer;

namespace LoraMain;

internal static class Program
{
    private const string StartedWithWindows = "--started-with-windows";

    /// <summary>Opens Lora Main by itself each time this Windows user signs in.</summary>
    public static void StartWithWindows()
    {
        using var run = Registry.CurrentUser.CreateSubKey(@"Software\Microsoft\Windows\CurrentVersion\Run");
        run.SetValue("Lora Main", $"\"{Environment.ProcessPath}\" {StartedWithWindows}");
    }

    [STAThread]
    private static void Main(string[] args)
    {
        using var single = new Mutex(initiallyOwned: true, @"Local\LoraReturnsConnect.LoraMain.SingleInstance", out var first);
        if (!first)
        {
            return;
        }
        // Its own settings file, so a POSViewer on the same PC keeps its connection.
        ConnectionSettings.ConfigureProfile(["--profile=lora-main"]);
        ApplicationConfiguration.Initialize();
        Application.Run(new MainForm(startedWithWindows: args.Contains(StartedWithWindows)));
    }
}
