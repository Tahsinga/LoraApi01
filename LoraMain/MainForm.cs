using System.Data.SqlClient;
using System.Net;
using POSViewer;

namespace LoraMain;

/// <summary>The one window of Lora Main: the connection, every branch's copy, and what happened.</summary>
public sealed class MainForm : Form
{
    private const string WebsiteAddress = "https://lora.167-86-111-15.sslip.io";
    private static readonly TimeSpan CheckEvery = TimeSpan.FromMinutes(5);
    private readonly TextBox _server = new() { Width = 210 };
    private readonly TextBox _database = new() { Width = 150 };
    private readonly TextBox _user = new() { Width = 110, PlaceholderText = "(Windows login)" };
    private readonly TextBox _password = new() { Width = 110, UseSystemPasswordChar = true };
    private readonly TextBox _website = new() { Width = 270 };
    private readonly TextBox _key = new() { Width = 210, UseSystemPasswordChar = true };
    private readonly Button _start = new() { Text = "Save and start", AutoSize = true };
    private readonly Button _check = new() { Text = "Check everything now", AutoSize = true, Enabled = false };
    private readonly Label _status = new() { AutoSize = true, Font = new Font("Segoe UI", 10F, FontStyle.Bold), Margin = new Padding(4, 8, 4, 8) };
    private readonly DataGridView _branches = new()
    {
        Dock = DockStyle.Fill, ReadOnly = true, AllowUserToAddRows = false, AllowUserToResizeRows = false, RowHeadersVisible = false,
        AutoSizeColumnsMode = DataGridViewAutoSizeColumnsMode.Fill, BackgroundColor = Color.White, SelectionMode = DataGridViewSelectionMode.FullRowSelect,
    };
    private readonly ListBox _log = new() { Dock = DockStyle.Fill, Font = new Font("Consolas", 9F), HorizontalScrollbar = true };
    private readonly NotifyIcon _tray = new() { Text = "Lora Main", Icon = SystemIcons.Application, Visible = true };
    private readonly System.Windows.Forms.Timer _timer = new() { Interval = 30_000 };
    private MainMirror? _mirror;
    private HttpClient? _client;
    private DateTime _checkedAt = DateTime.MinValue;
    private bool _busy;
    // Settings were saved before, so keep trying: after the PC turns on, SQL Server or the internet can be late.
    private bool _keepTrying;
    private bool _exit;

    public MainForm(bool startedWithWindows)
    {
        Text = $"Lora Main {Application.ProductVersion.Split('+')[0]}";
        Size = new Size(1080, 680);
        MinimumSize = new Size(820, 480);
        StartPosition = FormStartPosition.CenterScreen;
        Font = new Font("Segoe UI", 9F);

        var settings = ConnectionSettings.Load();
        _server.Text = settings.Server.Length > 0 ? settings.Server : @".\SQLEXPRESS";
        _database.Text = settings.Database.Length > 0 ? settings.Database : "CloudPOS_Main";
        _user.Text = settings.IntegratedSecurity ? "" : settings.Username;
        _password.Text = settings.Password;
        _website.Text = settings.Server.Length > 0 ? settings.ApiBaseUrl : WebsiteAddress;
        _key.Text = settings.BranchKey;

        var fields = new FlowLayoutPanel { Dock = DockStyle.Fill, AutoSize = true, Padding = new Padding(8, 8, 8, 0) };
        fields.Controls.AddRange([
            Field("SQL Server", _server), Field("Database", _database), Field("SQL user", _user), Field("SQL password", _password),
            Field("Website", _website), Field("MAIN key (from website Settings)", _key)]);
        var buttons = new FlowLayoutPanel { Dock = DockStyle.Fill, AutoSize = true, Padding = new Padding(8, 0, 8, 0) };
        buttons.Controls.AddRange([_start, _check, _status]);

        foreach (var title in new[] { "Branch", "State", "Last heard", "Products", "Stock lines", "Receipts", "Payments", "Shifts", "Movements" })
        {
            _branches.Columns.Add(title, title);
        }
        var layout = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 1, RowCount = 4 };
        layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));
        layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));
        layout.RowStyles.Add(new RowStyle(SizeType.Percent, 62));
        layout.RowStyles.Add(new RowStyle(SizeType.Percent, 38));
        layout.Controls.Add(fields);
        layout.Controls.Add(buttons);
        layout.Controls.Add(_branches);
        layout.Controls.Add(_log);
        Controls.Add(layout);

        var menu = new ContextMenuStrip();
        menu.Items.Add("Open", null, (_, _) => Open());
        menu.Items.Add("Exit", null, (_, _) => { _exit = true; Close(); });
        _tray.ContextMenuStrip = menu;
        _tray.DoubleClick += (_, _) => Open();
        FormClosing += (_, e) =>
        {
            if (!_exit && e.CloseReason == CloseReason.UserClosing)
            {
                e.Cancel = true; // keeps working beside the clock
                Hide();
            }
        };
        FormClosed += (_, _) => _tray.Dispose();

        _start.Click += async (_, _) => await StartAsync(byUser: true);
        _check.Click += async (_, _) => { _checkedAt = DateTime.MinValue; await WorkAsync(); };
        _timer.Tick += async (_, _) => await (_mirror is null && _keepTrying ? StartAsync(byUser: false) : WorkAsync());
        _keepTrying = settings.Server.Length > 0 && settings.BranchKey.Length > 0;
        if (startedWithWindows && _keepTrying)
        {
            WindowState = FormWindowState.Minimized;
            ShowInTaskbar = false;
        }
        Shown += async (_, _) =>
        {
            if (_keepTrying)
            {
                if (startedWithWindows)
                {
                    Hide(); // works beside the clock
                }
                await StartAsync(byUser: false);
            }
            else
            {
                Say("Fill in the connection and the MAIN key, then press Save and start.", false);
            }
        };
    }

    private static Control Field(string title, Control input)
    {
        var panel = new FlowLayoutPanel { FlowDirection = FlowDirection.TopDown, AutoSize = true, WrapContents = false, Margin = new Padding(4) };
        panel.Controls.Add(new Label { Text = title, AutoSize = true });
        panel.Controls.Add(input);
        return panel;
    }

    private void Open()
    {
        ShowInTaskbar = true;
        Show();
        WindowState = FormWindowState.Normal;
        Activate();
    }

    private void Log(string message)
    {
        if (InvokeRequired)
        {
            BeginInvoke(() => Log(message));
            return;
        }
        _log.Items.Insert(0, $"[{DateTime.Now:dd MMM HH:mm:ss}] {message}");
        while (_log.Items.Count > 1000)
        {
            _log.Items.RemoveAt(_log.Items.Count - 1);
        }
    }

    private void Say(string message, bool problem)
    {
        _status.Text = message;
        _status.ForeColor = problem ? Color.DarkRed : Color.DarkGreen;
    }

    private async Task StartAsync(bool byUser)
    {
        if (_busy)
        {
            return;
        }
        _busy = true;
        _start.Enabled = false;
        _timer.Stop();
        _mirror = null;
        try
        {
            if (_key.Text.Trim().Length == 0)
            {
                throw new InvalidOperationException("Enter the MAIN key. Make it on the website: Settings, MAIN row.");
            }
            var settings = new ConnectionSettings
            {
                Server = _server.Text.Trim(), Database = _database.Text.Trim(), Username = _user.Text.Trim(), Password = _password.Text,
                IntegratedSecurity = _user.Text.Trim().Length == 0, RememberLogin = true, DeviceRole = "Main PC",
                ApiBaseUrl = _website.Text.Trim(), BranchKey = _key.Text.Trim(),
            };
            var connection = new SqlConnectionStringBuilder(settings.BuildConnectionString());
            Say("Connecting...", false);
            if (!await MainDatabase.IsReadyAsync(connection))
            {
                if (!byUser)
                {
                    throw new InvalidOperationException($"The database {settings.Database} is missing. Press Save and start to make it again.");
                }
                if (MessageBox.Show(this, $"Make a new database called {settings.Database} with the till layout?\n\nYour old databases are not touched.", "Lora Main", MessageBoxButtons.YesNo) != DialogResult.Yes)
                {
                    Say("Nothing was made.", true);
                    return;
                }
                Say("Making the database. This takes a minute or two...", false);
                await Task.Run(() => MainDatabase.CreateAsync(connection, Path.Combine(AppContext.BaseDirectory, "pos-layout.sql"), Log));
            }
            if (byUser)
            {
                ConnectionSettings.Save(settings);
                Program.StartWithWindows();
                Log("Settings saved. Lora Main now opens by itself when this PC turns on.");
            }
            _keepTrying = true;
            _client?.Dispose();
            _client = new HttpClient(new HttpClientHandler { AutomaticDecompression = DecompressionMethods.All }) { Timeout = TimeSpan.FromMinutes(3) };
            _client.DefaultRequestHeaders.Add("X-Lora-Branch-Key", settings.BranchKey);
            _mirror = new MainMirror(connection, _client, settings.GetApiBaseUrl(), Log);
            _checkedAt = DateTime.MinValue;
        }
        catch (Exception ex)
        {
            Say(byUser ? ex.Message : $"Trying again in 30 seconds: {ex.Message}", true);
            Log($"ERROR: {ex.Message}");
            _keepTrying = !byUser;
        }
        finally
        {
            _busy = false;
            _timer.Enabled = _mirror is not null || _keepTrying;
            _start.Enabled = true;
            _check.Enabled = _mirror is not null;
        }
        await WorkAsync();
    }

    private async Task WorkAsync()
    {
        if (_busy || _mirror is not { } mirror)
        {
            return;
        }
        _busy = true;
        _check.Enabled = false;
        try
        {
            Say("Working...", false);
            var received = await Task.Run(mirror.SyncAsync);
            if (received > 0)
            {
                Log($"Received {received} changed block(s) from the branches.");
            }
            if (DateTime.Now - _checkedAt >= CheckEvery)
            {
                Say("Checking that Main is the same as the branches...", false);
                await Task.Run(mirror.VerifyAsync);
                _checkedAt = DateTime.Now;
            }
            Say($"Up to date at {DateTime.Now:HH:mm:ss}. Last full check {_checkedAt:HH:mm}.", false);
        }
        catch (Exception ex)
        {
            Say($"Trying again in 30 seconds: {ex.Message}", true);
            Log($"ERROR: {ex.Message}");
        }
        try
        {
            ShowBranches(await Task.Run(mirror.SummaryAsync));
        }
        catch (SqlException ex)
        {
            Log($"ERROR: {ex.Message}");
        }
        _busy = false;
        _check.Enabled = true;
    }

    private void ShowBranches(List<BranchLine> lines)
    {
        _branches.Rows.Clear();
        foreach (var line in lines)
        {
            var seen = DateTimeOffset.TryParse(line.LastSeen, out var time) ? time.LocalDateTime : (DateTime?)null;
            var late = seen is null || DateTime.Now - seen > TimeSpan.FromMinutes(10);
            var row = _branches.Rows[_branches.Rows.Add(
                line.Branch, !line.Complete ? "First copy still coming in" : late ? "Not connected now" : "Up to date", seen?.ToString("dd MMM HH:mm") ?? "-",
                line.Products.ToString("N0"), line.StockLines.ToString("N0"), line.Receipts.ToString("N0"), line.Payments.ToString("N0"), line.Shifts.ToString("N0"), line.Movements.ToString("N0"))];
            row.Cells[1].Style.ForeColor = !line.Complete || late ? Color.DarkOrange : Color.DarkGreen;
        }
    }
}
