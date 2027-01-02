using System.Data.SqlClient;
using System.Net.Http.Json;
using System.Text.Json;

namespace POSViewer;

public sealed class ConnectionForm : Form
{
    private readonly TextBox _serverTextBox = new();
    private readonly TextBox _databaseTextBox = new();
    private readonly TextBox _usernameTextBox = new();
    private readonly TextBox _passwordTextBox = new();
    private readonly CheckBox _integratedSecurityCheckBox = new();
    private readonly CheckBox _rememberLoginCheckBox = new();
    private readonly TextBox _apiUrlTextBox = new();
    private readonly ComboBox _deviceRoleComboBox = new();
    private readonly TextBox _branchNameTextBox = new();
    private readonly TextBox _branchKeyTextBox = new();
    private readonly ComboBox _printerComboBox = new();
    private readonly Button _testPrinterButton = new();
    private readonly Button _testSqlButton = new();
    private readonly Button _testApiButton = new();
    private readonly Button _saveAndConnectButton = new();
    private readonly Label _statusLabel = new();

    private bool _autoLoginAttempted;
    private CancellationTokenSource? _autoLoginRetryCts;
    internal bool StartHidden;

    public ConnectionForm()
    {
        InitializeComponent();
        LoadSavedValues();
    }

    public void ResetAndShow()
    {
        _autoLoginRetryCts?.Cancel();
        _serverTextBox.Clear();
        _databaseTextBox.Clear();
        _usernameTextBox.Clear();
        _passwordTextBox.Clear();
        _integratedSecurityCheckBox.Checked = true;
        _rememberLoginCheckBox.Checked = true;
        _apiUrlTextBox.Text = ConnectionSettings.DefaultApiBaseUrl;
        _deviceRoleComboBox.SelectedItem = "Branch PC";
        _branchNameTextBox.Clear();
        _branchKeyTextBox.Clear();

        var saved = ConnectionSettings.Load();
        if (saved.RememberLogin)
        {
            _serverTextBox.Text = saved.Server;
            _databaseTextBox.Text = saved.Database;
            _usernameTextBox.Text = saved.Username;
            _integratedSecurityCheckBox.Checked = saved.IntegratedSecurity;
            _rememberLoginCheckBox.Checked = saved.RememberLogin;
            _passwordTextBox.Text = saved.Password;
            _apiUrlTextBox.Text = string.IsNullOrWhiteSpace(saved.ApiBaseUrl) ? ConnectionSettings.DefaultApiBaseUrl : saved.ApiBaseUrl;
            if (!string.IsNullOrWhiteSpace(saved.DeviceRole))
            {
                _deviceRoleComboBox.SelectedItem = saved.DeviceRole;
            }
            _branchNameTextBox.Text = saved.BranchName;
            _branchKeyTextBox.Text = saved.BranchKey;
            SelectSavedPrinter(saved.PrinterName);
        }

        _statusLabel.Text = string.Empty;
        Show();
        Activate();
    }

    public void ShowConnectionScreen()
    {
        LoadSavedValues();
        Show();
        Activate();
    }

    protected override void OnShown(EventArgs e)
    {
        base.OnShown(e);

        if (StartHidden)
        {
            Hide();
        }

        if (_autoLoginAttempted)
        {
            return;
        }

        var saved = ConnectionSettings.Load();
        if (!saved.RememberLogin || string.IsNullOrWhiteSpace(saved.Server) || string.IsNullOrWhiteSpace(saved.Database))
        {
            return;
        }

        _autoLoginAttempted = true;
        _autoLoginRetryCts = new CancellationTokenSource();
        _ = TryConnectUntilConnectedAsync(saved, _autoLoginRetryCts.Token);
    }

    private void InitializeComponent()
    {
        Text = $"Lora POS Returns {PosViewerUpdater.CurrentVersion} - Settings";
        StartPosition = FormStartPosition.CenterScreen;
        FormBorderStyle = FormBorderStyle.FixedSingle;
        MaximizeBox = false;
        MinimizeBox = false;
        Size = new Size(760, 440);

        _serverTextBox.Text = "(localdb)\\MSSQLLocalDB";
        _databaseTextBox.Text = "POS";
        _passwordTextBox.UseSystemPasswordChar = true;
        _integratedSecurityCheckBox.Text = "Use Windows login for SQL";
        _integratedSecurityCheckBox.AutoSize = true;
        _integratedSecurityCheckBox.Checked = true;
        _integratedSecurityCheckBox.CheckedChanged += (_, _) => UpdateAuthenticationFields();
        _rememberLoginCheckBox.Text = "Remember my settings";
        _rememberLoginCheckBox.AutoSize = true;
        _rememberLoginCheckBox.Checked = true;
        _apiUrlTextBox.Text = ConnectionSettings.DefaultApiBaseUrl;
        _deviceRoleComboBox.DropDownStyle = ComboBoxStyle.DropDownList;
        _deviceRoleComboBox.Items.Add("Branch PC");
        _deviceRoleComboBox.Items.Add("Main PC");
        _deviceRoleComboBox.SelectedItem = "Branch PC";
        _branchNameTextBox.PlaceholderText = "Needed for a Branch PC";
        _printerComboBox.DropDownStyle = ComboBoxStyle.DropDownList;
        LoadPrinters();
        _branchKeyTextBox.UseSystemPasswordChar = true;

        _testSqlButton.Text = "Test SQL";
        _testSqlButton.Click += async (_, _) => await TestSqlConnectionAsync();
        _testPrinterButton.Text = "Test printer";
        _testPrinterButton.Click += (_, _) => TestPrinter();
        _testApiButton.Text = "Test API";
        _testApiButton.Click += async (_, _) => await TestApiConnectionAsync();
        _saveAndConnectButton.Text = "Save and connect";
        _saveAndConnectButton.Click += async (_, _) =>
        {
            _autoLoginRetryCts?.Cancel();
            var settings = BuildSettingsFromForm();
            if (settings.DeviceRole == "Branch PC" && string.IsNullOrWhiteSpace(settings.BranchName))
            {
                _statusLabel.ForeColor = Color.DarkRed;
                _statusLabel.Text = "A branch name is required for a Branch PC.";
                return;
            }

            ConnectionSettings.Save(settings);
            await TryConnectAsync(settings, showSuccessMessage: true, showDashboardAfterSuccess: true);
        };

        _statusLabel.ForeColor = Look.Good;

        var ticks = new FlowLayoutPanel { AutoSize = true, WrapContents = false, Margin = new Padding(4, 8, 300, 4) };
        ticks.Controls.Add(_integratedSecurityCheckBox);
        ticks.Controls.Add(_rememberLoginCheckBox);
        Look.Arrange(this,
            [
                Look.Field("SQL Server", _serverTextBox, 210), Look.Field("Database", _databaseTextBox, 150),
                Look.Field("SQL user", _usernameTextBox, 130), Look.Field("SQL password", _passwordTextBox, 130),
                ticks,
                Look.Field("API URL", _apiUrlTextBox, 300), Look.Field("PC role", _deviceRoleComboBox, 130),
                Look.Field("Branch name", _branchNameTextBox, 200),
                Look.Field("Branch key (from website Settings)", _branchKeyTextBox, 300), Look.Field("Receipt printer", _printerComboBox, 340),
            ],
            [_saveAndConnectButton, _testSqlButton, _testApiButton, _testPrinterButton], _statusLabel);

        UpdateAuthenticationFields();
    }

    private void UpdateAuthenticationFields()
    {
        var usingWindowsAuth = _integratedSecurityCheckBox.Checked;
        _usernameTextBox.Enabled = !usingWindowsAuth;
        _passwordTextBox.Enabled = !usingWindowsAuth;
    }

    private void LoadSavedValues()
    {
        var saved = ConnectionSettings.Load();
        if (!saved.RememberLogin)
        {
            return;
        }

        _serverTextBox.Text = saved.Server;
        _databaseTextBox.Text = saved.Database;
        _usernameTextBox.Text = saved.Username;
        _integratedSecurityCheckBox.Checked = saved.IntegratedSecurity;
        _rememberLoginCheckBox.Checked = saved.RememberLogin;
        _passwordTextBox.Text = saved.Password;
        _apiUrlTextBox.Text = string.IsNullOrWhiteSpace(saved.ApiBaseUrl) ? ConnectionSettings.DefaultApiBaseUrl : saved.ApiBaseUrl;
        _branchNameTextBox.Text = saved.BranchName;
        _branchKeyTextBox.Text = saved.BranchKey;
        SelectSavedPrinter(saved.PrinterName);
        UpdateAuthenticationFields();
    }

    private void LoadPrinters()
    {
        _printerComboBox.Items.Clear();
        foreach (string printerName in System.Drawing.Printing.PrinterSettings.InstalledPrinters)
        {
            _printerComboBox.Items.Add(printerName);
        }

        if (_printerComboBox.Items.Count == 0)
        {
            _printerComboBox.Items.Add("No printers found");
            _printerComboBox.SelectedIndex = 0;
        }
    }

    private void SelectSavedPrinter(string printerName)
    {
        if (!string.IsNullOrWhiteSpace(printerName))
        {
            var index = _printerComboBox.Items.IndexOf(printerName);
            if (index >= 0)
            {
                _printerComboBox.SelectedIndex = index;
                return;
            }
        }

        if (_printerComboBox.Items.Count > 0 && _printerComboBox.Items[0]?.ToString() != "No printers found")
        {
            _printerComboBox.SelectedIndex = 0;
        }
    }

    private ConnectionSettings BuildSettingsFromForm()
    {
        return new ConnectionSettings
        {
            Server = _serverTextBox.Text.Trim(),
            Database = _databaseTextBox.Text.Trim(),
            Username = _usernameTextBox.Text.Trim(),
            Password = _passwordTextBox.Text.Trim(),
            IntegratedSecurity = _integratedSecurityCheckBox.Checked,
            RememberLogin = _rememberLoginCheckBox.Checked,
            DeviceRole = _deviceRoleComboBox.SelectedItem?.ToString() ?? "Branch PC",
            BranchName = _branchNameTextBox.Text.Trim(),
            BranchKey = _branchKeyTextBox.Text.Trim(),
            FiscalDataFolder = ConnectionSettings.Load().FiscalDataFolder,
            ApiBaseUrl = string.IsNullOrWhiteSpace(_apiUrlTextBox.Text) ? ConnectionSettings.DefaultApiBaseUrl : _apiUrlTextBox.Text.Trim(),
            PrinterName = _printerComboBox.SelectedItem?.ToString() == "No printers found" ? string.Empty : _printerComboBox.SelectedItem?.ToString() ?? string.Empty
        };
    }

    private static async Task<bool> CheckGatewayAsync(string apiBaseUrl)
    {
        var requestedUrl = ConnectionSettings.NormalizeApiBaseUrl(apiBaseUrl);
        var apiUrls = new[] { requestedUrl, ConnectionSettings.DefaultApiBaseUrl }
            .Distinct(StringComparer.OrdinalIgnoreCase);
        var failures = new List<string>();

        foreach (var candidateUrl in apiUrls)
        {
            try
            {
                using var client = new HttpClient { Timeout = TimeSpan.FromSeconds(5) };
                using var response = await client.GetAsync($"{candidateUrl}/api/health/");
                var responseBody = await response.Content.ReadAsStringAsync();
                if (!response.IsSuccessStatusCode)
                {
                    failures.Add($"{candidateUrl}: HTTP {(int)response.StatusCode}");
                    continue;
                }

                var payload = JsonSerializer.Deserialize<GatewayHealthResponse>(responseBody);
                if (payload is not null && string.Equals(payload.status, "ok", StringComparison.OrdinalIgnoreCase))
                {
                    return true;
                }

                failures.Add($"{candidateUrl}: invalid health response");
            }
            catch (Exception ex)
            {
                failures.Add($"{candidateUrl}: {ex.Message}");
            }
        }

        throw new HttpRequestException(string.Join(" | ", failures));
    }

    private async Task TestSqlConnectionAsync()
    {
        var settings = BuildSettingsFromForm();
        if (string.IsNullOrWhiteSpace(settings.Server) || string.IsNullOrWhiteSpace(settings.Database))
        {
            _statusLabel.ForeColor = Color.DarkRed;
            _statusLabel.Text = "SQL test failed: server and database are required.";
            return;
        }

        if (!settings.IntegratedSecurity && string.IsNullOrWhiteSpace(settings.Username))
        {
            _statusLabel.ForeColor = Color.DarkRed;
            _statusLabel.Text = "SQL test failed: username is required for SQL auth.";
            return;
        }

        try
        {
            using var connection = new SqlConnection(settings.BuildConnectionString());
            await connection.OpenAsync();
            _statusLabel.ForeColor = Color.ForestGreen;
            _statusLabel.Text = "SQL test successful: database connection is working.";
        }
        catch (Exception ex)
        {
            _statusLabel.ForeColor = Color.DarkRed;
            _statusLabel.Text = $"SQL test failed: {ex.Message}";
        }
    }

    private void TestPrinter()
    {
        var printerName = _printerComboBox.SelectedItem?.ToString() ?? string.Empty;
        if (printerName == "No printers found")
        {
            printerName = string.Empty;
        }

        var printed = ReceiptPrinter.TryPrint(
            printerName,
            "PRINTER TEST",
            new List<(string Label, string Value)>
            {
                ("Status", "Printer is working"),
                ("Printer", printerName),
                ("Date", DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss")),
                ("Machine", Environment.MachineName)
            },
            out var printError);

        _statusLabel.ForeColor = printed ? Color.ForestGreen : Color.DarkRed;
        _statusLabel.Text = printed
            ? "Printer test page sent successfully."
            : $"Printer test failed: {printError}";
    }

    private async Task TestApiConnectionAsync()
    {
        var settings = BuildSettingsFromForm();
        var apiUrl = string.IsNullOrWhiteSpace(_apiUrlTextBox.Text) ? ConnectionSettings.DefaultApiBaseUrl : _apiUrlTextBox.Text.Trim();
        try
        {
            var reachable = await CheckGatewayAsync(apiUrl);
            if (reachable)
            {
                _statusLabel.ForeColor = Color.ForestGreen;
                _statusLabel.Text = $"API test successful: {apiUrl} is responding.";
                return;
            }

            _statusLabel.ForeColor = Color.DarkRed;
            _statusLabel.Text = $"API test failed: {apiUrl} is not reachable or not returning a valid response.";
        }
        catch (Exception ex)
        {
            _statusLabel.ForeColor = Color.DarkRed;
            _statusLabel.Text = $"API test failed: {ex.Message}";
        }
    }

    private async Task TryConnectAsync(ConnectionSettings settings, bool showSuccessMessage, bool showDashboardAfterSuccess)
    {
        if (string.IsNullOrWhiteSpace(settings.Server) || string.IsNullOrWhiteSpace(settings.Database))
        {
            _statusLabel.ForeColor = Color.DarkRed;
            _statusLabel.Text = "Server and database are required.";
            return;
        }

        if (!settings.IntegratedSecurity && string.IsNullOrWhiteSpace(settings.Username))
        {
            _statusLabel.ForeColor = Color.DarkRed;
            _statusLabel.Text = "Username is required for SQL authentication.";
            return;
        }

        try
        {
            using var connection = new SqlConnection(settings.BuildConnectionString());
            await connection.OpenAsync();
            await CompleteConnectionAsync(settings, showSuccessMessage, showDashboardAfterSuccess);
        }
        catch (Exception ex)
        {
            _statusLabel.ForeColor = Color.DarkRed;
            _statusLabel.Text = $"Connection failed: {ex.Message}";
        }
    }

    private async Task TryConnectUntilConnectedAsync(ConnectionSettings settings, CancellationToken cancellationToken)
    {
        while (!cancellationToken.IsCancellationRequested)
        {
            try
            {
                using var connection = new SqlConnection(settings.BuildConnectionString());
                await connection.OpenAsync(cancellationToken);
                await CompleteConnectionAsync(settings, showSuccessMessage: false, showDashboardAfterSuccess: true);
                return;
            }
            catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
            {
                return;
            }
            catch (Exception ex)
            {
                _statusLabel.ForeColor = Color.DarkOrange;
                _statusLabel.Text = $"SQL Server is unavailable. Retrying in 10 seconds... {ex.Message}";

                try
                {
                    await Task.Delay(TimeSpan.FromSeconds(10), cancellationToken);
                }
                catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
                {
                    return;
                }
            }
        }
    }

    private async Task CompleteConnectionAsync(ConnectionSettings settings, bool showSuccessMessage, bool showDashboardAfterSuccess)
    {
        var gatewayReachable = await CheckGatewayAsync(settings.ApiBaseUrl);

        if (gatewayReachable)
        {
            _statusLabel.ForeColor = Color.ForestGreen;
            _statusLabel.Text = showSuccessMessage ? "SQL and API connection successful." : string.Empty;
        }
        else
        {
            _statusLabel.ForeColor = Color.DarkOrange;
            _statusLabel.Text = showSuccessMessage
                ? $"SQL connection successful, but Django API is not reachable at {settings.ApiBaseUrl}."
                : string.Empty;
        }

        if (showDashboardAfterSuccess)
        {
            ConnectionSettings.Save(settings);

            Form dashboard = settings.DeviceRole == "Branch PC"
                ? new BranchSyncDashboardForm(settings, this)
                : new MainSyncDashboardForm(settings, this);

            dashboard.Show();
            if (StartHidden)
            {
                dashboard.Hide();
            }
            Hide();
        }
        else if (settings.RememberLogin)
        {
            ConnectionSettings.Save(settings);
        }
    }

    private sealed class GatewayHealthResponse
    {
        public string? status { get; set; }
    }
}
