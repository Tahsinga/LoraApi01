using System.Data;
using System.Data.SqlClient;
using System.Globalization;
using System.Net;
using System.Net.Http.Json;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;

namespace POSViewer;

public sealed class BranchSyncDashboardForm : Form
{
    // Quantum company id (coid) of this branch database. Read from the branch's own
    // Quantum database at every sync; 412 is only used if it cannot be read.
    private const int DefaultBranchCompanyId = 412;
    private static int BranchCompanyId { get; set; } = DefaultBranchCompanyId;
    private const int BranchSqlCommandTimeoutSeconds = 120;
    private readonly ConnectionForm _connectionForm;
    private readonly ConnectionSettings _settings;
    private readonly ListBox _syncQueueListBox = new();
    private readonly Label _statusLabel = new();
    private readonly DataGridView _jobs = Look.Table("Job", "State", "Last done");
    private const int WebsiteJob = 0;
    private const int CommandsJob = 1;
    private const int MainJob = 2;
    private readonly Button _syncNowButton = new();
    private readonly PosViewerUpdater _updater = new();
    private readonly FiscalAppUpdater _fiscalUpdater;
    private readonly Button _backButton = new();
    private readonly System.Windows.Forms.Timer _autoPollTimer = new();
    private readonly SemaphoreSlim _syncGate = new(1, 1);
    private readonly Dictionary<int, (decimal Balance, decimal Sold, decimal Received, string Date, string Name, decimal Cost, decimal MovementBalance)> _publishedStockStates = new();
    private DateTimeOffset? _sharedProductCatalogSince;
    private DateTimeOffset? _caseLinksSince;
    private DateTimeOffset? _caseSettingsReportedAt;
    private bool _caseColumnsMissingLogged;
    private DateTimeOffset? _posUsersReportedAt;
    private DateTimeOffset? _fiscalReceiptsSentAt;
    private readonly System.Windows.Forms.Timer _mirrorTimer = new() { Interval = 60000 };
    private BranchMirrorUploader? _mirror;
    private bool _mirrorBusy;
    private string _mirrorProblem = string.Empty;
    private const int SalesDaysStartupDays = 31;
    private const int SalesDaysHourlyDays = 7;
    // What Lora already has per day, so only days that changed are sent.
    private readonly Dictionary<DateTime, string> _publishedSalesDays = new();
    private string? _publishedSalesDaysBranch;
    private DateTime? _salesDaysHistoryCheckedAt;
    // Sale days that had a return since they were last sent; they are sent again even if now empty.
    private readonly HashSet<DateTime> _salesDaysToRecheck = new();
    private string? _publishedStockSnapshotBranch;
    // Heavy scans of Movement run only when something changed (or every few minutes),
    // not every 30-second poll, so they never slow Quantum's sales and printing.
    private static readonly TimeSpan ChangedScanEvery = TimeSpan.FromMinutes(2);
    private static readonly TimeSpan FullScanEvery = TimeSpan.FromMinutes(5);
    private DateTime? _stockSnapshotAt;
    private long _stockSnapshotMark = -1;
    private DateTime? _salesTodayAt;
    private long _salesTodayMark = -1;

    public BranchSyncDashboardForm(ConnectionSettings settings, ConnectionForm connectionForm)
    {
        _settings = settings;
        _fiscalUpdater = new FiscalAppUpdater(settings.FiscalDataFolder ?? string.Empty);
        _connectionForm = connectionForm;

        Text = $"Branch Sync Dashboard - POSViewer {PosViewerUpdater.CurrentVersion}";
        StartPosition = FormStartPosition.CenterScreen;
        Size = new Size(1000, 640);
        MinimumSize = new Size(820, 480);

        _syncNowButton.Text = "Sync now";
        _syncNowButton.Click += async (_, _) => await SyncNowAsync();
        _backButton.Text = "Change settings";
        _backButton.Click += (_, _) =>
        {
            _connectionForm.ShowConnectionScreen();
            Hide();
        };
        foreach (var job in new[] { "Website", "Stock and commands from the website", "Receipts, payments and shifts for Main" })
        {
            _jobs.Rows.Add(job, "Starting...", "-");
        }
        _jobs.Columns[1].FillWeight = 130;
        _jobs.Columns[2].FillWeight = 60;
        Look.Arrange(this,
            [
                Look.Shown("Branch", _settings.BranchName, 170), Look.Shown("SQL Server", _settings.Server, 190),
                Look.Shown("Database", _settings.Database, 120), Look.Shown("API URL", _settings.ApiBaseUrl, 270),
                Look.Shown("Receipt printer", _settings.PrinterName, 190),
            ],
            [_syncNowButton, _backButton], _statusLabel, _jobs, _syncQueueListBox);
        _statusLabel.ForeColor = Look.Good;

        FormClosing += (_, _) => { _autoPollTimer.Stop(); _mirrorTimer.Stop(); };

        LoadSyncQueue();

        _autoPollTimer.Interval = 30000;
        _autoPollTimer.Tick += async (_, _) => await SyncNowAsync();
        _autoPollTimer.Start();
        _ = SyncNowAsync();

        _mirrorTimer.Tick += async (_, _) => await SendMirrorAsync();
        _mirrorTimer.Start();
    }

    private async Task RefreshBranchCompanyIdAsync(string branchName)
    {
        try
        {
            using var connection = new SqlConnection(_settings.BuildConnectionString());
            await connection.OpenAsync();
            await PosSql.PrepareAsync(connection, readOnly: true);
            // The branch row's company first, then the Quantum company record.
            const string companySql = @"
                SELECT TOP (1) companyId FROM (
                    SELECT 0 AS priority, CAST(Coid AS int) AS companyId
                    FROM [dbo].[Branches]
                    WHERE UPPER(LTRIM(RTRIM(CAST(Branch AS nvarchar(100))))) = UPPER(LTRIM(RTRIM(@branch)))
                      AND Coid IS NOT NULL AND Coid > 0
                    UNION ALL
                    SELECT 1, CAST(CompanyID AS int)
                    FROM [dbo].[Company]
                    WHERE CompanyID IS NOT NULL AND CompanyID > 0
                ) AS companies
                ORDER BY priority;";
            using var command = new SqlCommand(companySql, connection) { CommandTimeout = BranchSqlCommandTimeoutSeconds };
            command.Parameters.AddWithValue("@branch", branchName ?? string.Empty);
            var value = await command.ExecuteScalarAsync();
            if (value is null or DBNull)
            {
                return;
            }

            var companyId = Convert.ToInt32(value, CultureInfo.InvariantCulture);
            if (companyId > 0 && companyId != BranchCompanyId)
            {
                BranchCompanyId = companyId;
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [SYNC] Using Quantum company ID {companyId} for {branchName}.");
            }
        }
        catch (Exception ex)
        {
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] WARNING: Could not read the Quantum company ID, using {BranchCompanyId}: {ex.Message}");
        }
    }

    private void ShowJob(int job, string state, Color color, bool done = false)
    {
        var row = _jobs.Rows[job];
        row.Cells[1].Value = state;
        row.Cells[1].Style.ForeColor = color;
        if (done)
        {
            row.Cells[2].Value = DateTime.Now.ToString("dd MMM HH:mm:ss");
        }
    }

    private void LoadSyncQueue()
    {
        _syncQueueListBox.Items.Clear();
        _syncQueueListBox.Items.Add("[SYNC] No pending branch transactions.");
        _statusLabel.Text = "Branch dashboard ready.";
    }

    private async Task SyncNowAsync()
    {
        if (!await _syncGate.WaitAsync(0))
        {
            return;
        }

        var apiBaseUrl = _settings.GetApiBaseUrl();
        try
        {
            using var client = new HttpClient(new HttpClientHandler
            {
                AutomaticDecompression = DecompressionMethods.GZip | DecompressionMethods.Deflate | DecompressionMethods.Brotli,
            }) { Timeout = TimeSpan.FromMinutes(3) };
            var branchName = await GetBranchNameAsync();
            if (!string.IsNullOrWhiteSpace(_settings.BranchKey))
            {
                client.DefaultRequestHeaders.Add("X-Lora-Branch-Key", _settings.BranchKey.Trim());
            }
            await RefreshBranchCompanyIdAsync(branchName);

            try
            {
                if (string.IsNullOrWhiteSpace(_settings.BranchName))
                {
                    throw new InvalidOperationException("Save a branch name before starting branch sync.");
                }
                var heartbeat = new
                {
                    branch = branchName,
                    device_role = _settings.DeviceRole
                };
                var heartbeatJson = JsonSerializer.Serialize(heartbeat);
                using var heartbeatContent = new StringContent(heartbeatJson, Encoding.UTF8, "application/json");
                var heartbeatResponse = await client.PostAsync($"{apiBaseUrl}/api/branches/", heartbeatContent);
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [CONNECTION] Web API reachable for branch {branchName}: {heartbeatResponse.StatusCode}.");
                ShowJob(WebsiteJob, heartbeatResponse.IsSuccessStatusCode ? "Connected" : $"Website problem: {(int)heartbeatResponse.StatusCode}",
                    heartbeatResponse.IsSuccessStatusCode ? Look.Good : Look.Problem, done: heartbeatResponse.IsSuccessStatusCode);
            }
            catch (HttpRequestException ex)
            {
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] ✗ [CONNECTION] Web API heartbeat failed: {ex.Message}");
                ShowJob(WebsiteJob, "Not connected", Look.Problem);
            }

            if (!_sharedProductCatalogSince.HasValue || DateTimeOffset.UtcNow - _sharedProductCatalogSince.Value >= TimeSpan.FromMinutes(1))
            {
                await ApplySharedProductCatalogAsync(client, branchName);
            }

            if (!_caseLinksSince.HasValue || DateTimeOffset.UtcNow - _caseLinksSince.Value >= TimeSpan.FromMinutes(1))
            {
                await SyncProductCaseLinksAsync(client, branchName);
            }

            await SyncPosUsersAsync(client, branchName);
            await PrintSalesReportJobsAsync(client, branchName);
            await PublishSalesDaysAsync(client, branchName);
            // Not while it updates Lora Fiscalisation: that needs POSViewer to stay open.
            if (!_fiscalUpdater.Busy && await _updater.CheckAsync(client, apiBaseUrl, branchName, message => AddSyncLog($"[{DateTime.Now:HH:mm:ss}] {message}")))
            {
                // The installer waits for POSViewer to close, installs, then starts it again.
                BeginInvoke(() => TrayApplicationContext.Current?.ExitForUpdate());
                return;
            }
            await _fiscalUpdater.CheckAsync(client, apiBaseUrl, branchName, message => AddSyncLog($"[{DateTime.Now:HH:mm:ss}] {message}"));
            
            // Poll for pending deletions specific to this branch
            var branchFilter = $"?branch={Uri.EscapeDataString(branchName)}&live=1";
            var response = await client.GetAsync($"{apiBaseUrl}/api/branch-sync/{branchFilter}");

            if (!response.IsSuccessStatusCode)
            {
                _statusLabel.ForeColor = Color.DarkRed;
                _statusLabel.Text = $"Sync failed: {response.StatusCode} at {apiBaseUrl}";
                ShowJob(CommandsJob, "Trying again in 30 seconds", Look.Problem);
                return;
            }

            var mediaType = response.Content.Headers.ContentType?.MediaType;
            if (!string.Equals(mediaType, "application/json", StringComparison.OrdinalIgnoreCase))
            {
                _statusLabel.ForeColor = Color.DarkRed;
                _statusLabel.Text = $"Sync failed: API returned {mediaType ?? "unknown content"} at {apiBaseUrl}";
                ShowJob(CommandsJob, "Trying again in 30 seconds", Look.Problem);
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] ✗ API URL is not returning JSON. Check that one Django server is running on port 8000.");
                return;
            }

            var result = await response.Content.ReadFromJsonAsync<BranchSyncTriggerResponse>();
            if (result is null)
            {
                _statusLabel.ForeColor = Color.DarkRed;
                _statusLabel.Text = "Sync failed: no data returned from gateway.";
                ShowJob(CommandsJob, "Trying again in 30 seconds", Look.Problem);
                return;
            }

            var pendingDeletions = result.pending_deletions ?? new List<DeletionTrigger>();
            var pendingReports = result.pending_reports ?? new List<SalesReportRequest>();
            var pendingTransfers = result.pending_transfers ?? new List<StockTransfer>();
            var pendingPriceUpdates = result.pending_price_updates ?? new List<BranchPriceUpdate>();
            var pendingProductCreations = result.pending_product_creations ?? new List<BranchProductCreation>();
            var pendingProductDeletions = result.pending_product_deletions ?? new List<BranchProductDeletion>();
            var pendingInvoiceReprints = result.pending_invoice_reprints ?? new List<InvoiceReprintRequest>();
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [CONNECTION] Transfer poll succeeded for {branchName}: {pendingTransfers.Count} command(s).");
            
            if (pendingDeletions.Count > 0 || pendingReports.Count > 0 || pendingTransfers.Count > 0 || pendingPriceUpdates.Count > 0 || pendingProductCreations.Count > 0 || pendingProductDeletions.Count > 0 || pendingInvoiceReprints.Count > 0)
            {
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] RECEIVED {pendingDeletions.Count} cancellation command(s) from API for branch {branchName}.");
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] RECEIVED {pendingTransfers.Count} stock transfer(s) for branch {branchName}.");
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] === PROCESSING {pendingDeletions.Count} DELETION TRIGGER(S) ===");
                
                foreach (var deletion in pendingDeletions)
                {
                    AddSyncLog($"[{DateTime.Now:HH:mm:ss}] RECEIVED COMMAND: Source={deletion.source}, Invoice={deletion.invoice}, Branch={deletion.branch}, Product={deletion.product_id}, Entry={deletion.entry_no}, ID={deletion.id}");
                    AddSyncLog($"[{DateTime.Now:HH:mm:ss}] → Processing cancellation from {deletion.source}: Invoice={deletion.invoice}");
                    
                    var deletedCount = await DeleteAndConfirmAsync(deletion, client);
                    
                    if (deletedCount > 0)
                    {
                        AddSyncLog($"[{DateTime.Now:HH:mm:ss}] ✓ DELETED: {deletedCount} row(s) | Confirmed to API");
                    }
                    else
                    {
                        AddSyncLog($"[{DateTime.Now:HH:mm:ss}] ⚠ NO ROWS: Invoice {deletion.invoice} - may already be deleted");
                    }
                }

                foreach (var report in pendingReports)
                {
                    if (!string.Equals(report.branch?.Trim(), branchName.Trim(), StringComparison.OrdinalIgnoreCase))
                    {
                        AddSyncLog($"[{DateTime.Now:HH:mm:ss}] ✗ SAFETY CHECK: Ignored report for branch {report.branch}; this app is {branchName}.");
                        continue;
                    }

                    await ProcessSalesReportAsync(report, client, branchName);
                }

                foreach (var reprint in pendingInvoiceReprints)
                {
                    if (!string.Equals(reprint.branch?.Trim(), branchName.Trim(), StringComparison.OrdinalIgnoreCase))
                    {
                        continue;
                    }

                    await ProcessInvoiceReprintAsync(reprint, client, branchName);
                }

                foreach (var priceUpdate in pendingPriceUpdates)
                {
                    if (!string.Equals(priceUpdate.branch?.Trim(), branchName.Trim(), StringComparison.OrdinalIgnoreCase))
                    {
                        continue;
                    }

                    await ApplyBranchPriceUpdateAsync(priceUpdate, client, branchName);
                }

                foreach (var productCreation in pendingProductCreations)
                {
                    if (!string.Equals(productCreation.branch?.Trim(), branchName.Trim(), StringComparison.OrdinalIgnoreCase))
                    {
                        continue;
                    }

                    await ApplyBranchProductCreationAsync(productCreation, client, branchName);
                }

                foreach (var productDeletion in pendingProductDeletions)
                {
                    if (!string.Equals(productDeletion.branch?.Trim(), branchName.Trim(), StringComparison.OrdinalIgnoreCase))
                    {
                        AddSyncLog($"[{DateTime.Now:HH:mm:ss}] ✗ SAFETY CHECK: Ignored product deletion for branch {productDeletion.branch}; this app is {branchName}.");
                        continue;
                    }

                    await ApplyBranchProductDeletionAsync(productDeletion, client, branchName);
                }

                var transferQueue = new Queue<StockTransfer>(pendingTransfers);
                var transferQueueFailed = false;
                while (true)
                {
                    StockTransfer? transfer;
                    if (!transferQueue.TryDequeue(out transfer))
                    {
                        // Claim the next few at once: a movement adjustment is thousands of products.
                        foreach (var next in await GetNextPendingStockTransfersAsync(client, branchName))
                        {
                            transferQueue.Enqueue(next);
                        }
                        if (!transferQueue.TryDequeue(out transfer))
                        {
                            break;
                        }
                    }

                    if (!string.Equals(transfer.branch?.Trim(), branchName.Trim(), StringComparison.OrdinalIgnoreCase))
                    {
                        AddSyncLog($"[{DateTime.Now:HH:mm:ss}] ✗ SAFETY CHECK: Ignored stock transfer for branch {transfer.branch}; this app is {branchName}.");
                        transferQueueFailed = true;
                        break;
                    }

                    if (!await ApplyStockTransferAsync(transfer, client, branchName))
                    {
                        transferQueueFailed = true;
                        // Movement adjustments are independent of each other: one that fails is
                        // retried later by the website, so carry on with the rest instead of
                        // stalling the whole queue.
                        if (!string.IsNullOrWhiteSpace(transfer.target_quantity))
                        {
                            continue;
                        }
                        break;
                    }
                }

                _statusLabel.ForeColor = transferQueueFailed ? Color.DarkOrange : Color.DarkGreen;
                _statusLabel.Text = transferQueueFailed
                    ? $"Transfer queued for retry | Branch: {branchName}"
                    : $"✓ Sync complete | Branch: {branchName}";
                ShowJob(CommandsJob, transferQueueFailed ? "Transfer waiting to try again" : "Up to date", transferQueueFailed ? Look.Waiting : Look.Good, done: !transferQueueFailed);
                AddSyncLog(transferQueueFailed
                    ? $"[{DateTime.Now:HH:mm:ss}] [TRANSFER] Queue paused; retrying from the oldest pending transfer on the next poll."
                    : $"[{DateTime.Now:HH:mm:ss}] === SYNC COMPLETE ===");
            }
            else
            {
                _statusLabel.ForeColor = Color.DarkGreen;
                _statusLabel.Text = $"No pending transactions | Branch: {branchName}";
                ShowJob(CommandsJob, "Up to date", Look.Good, done: true);
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [POLL] No pending transactions for {branchName}. Transfers={pendingTransfers.Count}, reports={pendingReports.Count}, cancellations={pendingDeletions.Count}.");
            }

            // Right after a command changed stock, send the new balances straight away.
            var changedStock = pendingDeletions.Count + pendingTransfers.Count + pendingPriceUpdates.Count
                + pendingProductCreations.Count + pendingProductDeletions.Count > 0;
            await PublishBranchStockSnapshotAsync(client, branchName, changedStock);
            await SendFiscalReceiptsAsync(client, branchName);
        }
        catch (Exception ex)
        {
            _statusLabel.ForeColor = Color.DarkRed;
            _statusLabel.Text = $"Sync error at {apiBaseUrl}: {ex.Message}";
            ShowJob(CommandsJob, "Trying again in 30 seconds", Look.Problem);
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] ✗ ERROR at {apiBaseUrl}: {ex.Message}");
        }
        finally
        {
            _syncGate.Release();
        }
    }

    // Receipts, payments, shifts and stock for the Main PC. On its own timer, so a large first
    // upload never holds up stock transfers or cancellations.
    private async Task SendMirrorAsync()
    {
        var branchName = _settings.BranchName?.Trim() ?? string.Empty;
        if (_mirrorBusy || branchName.Length == 0 || string.IsNullOrWhiteSpace(_settings.BranchKey))
        {
            if (!_mirrorBusy)
            {
                ShowJob(MainJob, branchName.Length == 0 ? "No branch name" : "No branch key yet (website Settings)", Look.Waiting);
            }
            return;
        }
        _mirrorBusy = true;
        if (_mirror is null)
        {
            ShowJob(MainJob, "Sending the first copy...", Look.Waiting);
        }
        try
        {
            using var client = new HttpClient { Timeout = TimeSpan.FromMinutes(3) };
            client.DefaultRequestHeaders.Add("X-Lora-Branch-Key", _settings.BranchKey.Trim());
            _mirror ??= new BranchMirrorUploader(_settings.BuildConnectionString());
            var mirror = _mirror;
            var message = await Task.Run(() => mirror.RunAsync(client, _settings.GetApiBaseUrl(), branchName));
            if (message is not null)
            {
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [MAIN] {message}");
            }
            _mirrorProblem = string.Empty;
            ShowJob(MainJob, "Up to date", Look.Good, done: true);
        }
        catch (Exception ex)
        {
            ShowJob(MainJob, "Trying again in a minute", Look.Problem);
            // Say each problem once, not every minute.
            if (ex.Message != _mirrorProblem)
            {
                _mirrorProblem = ex.Message;
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] WARNING: [MAIN] Receipts not sent to the Main PC, trying again: {ex.Message}");
            }
        }
        finally
        {
            _mirrorBusy = false;
        }
    }

    // Receipts from the fiscalisation app on this PC, for Lora's Tax reports page.
    private async Task SendFiscalReceiptsAsync(HttpClient client, string branchName)
    {
        if (string.IsNullOrWhiteSpace(_settings.BranchKey)
            || (_fiscalReceiptsSentAt.HasValue && DateTimeOffset.UtcNow - _fiscalReceiptsSentAt.Value < TimeSpan.FromMinutes(10)))
        {
            return;
        }

        _fiscalReceiptsSentAt = DateTimeOffset.UtcNow;
        try
        {
            var statePath = Path.Combine(Path.GetDirectoryName(ConnectionSettings.StoragePath)!, $"fiscal-upload-{ConnectionSettings.ProfileName}.json");
            var message = await new FiscalReceiptUploader(statePath, _settings.FiscalDataFolder).UploadAsync(client, _settings.GetApiBaseUrl(), branchName);
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [TAX] {message}");
        }
        catch (Exception ex)
        {
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] WARNING: [TAX] Fiscal receipts not sent, retrying in 10 minutes: {ex.Message}");
        }
    }

    private Task<string> GetBranchNameAsync()
    {
        var configuredBranch = _settings.BranchName?.Trim();
        if (string.IsNullOrWhiteSpace(configuredBranch))
        {
            throw new InvalidOperationException("Assign this installation to a branch in Connection Settings before starting branch sync.");
        }

        return Task.FromResult(configuredBranch);
    }

    private async Task PublishBranchStockSnapshotAsync(HttpClient client, string branchName, bool force = false)
    {
        try
        {
            if (!string.Equals(_publishedStockSnapshotBranch, branchName, StringComparison.OrdinalIgnoreCase))
            {
                _publishedStockStates.Clear();
                _publishedStockSnapshotBranch = branchName;
                _stockSnapshotAt = null;
            }

            using var connection = new SqlConnection(_settings.BuildConnectionString());
            await connection.OpenAsync();
            await PosSql.PrepareAsync(connection, readOnly: true);
            var movementMark = await PosSql.ReadMovementMarkAsync(connection);
            if (!force && !ScanIsDue(_stockSnapshotAt, _stockSnapshotMark, movementMark))
            {
                return;
            }

            _stockSnapshotAt = DateTime.Now;
            _stockSnapshotMark = movementMark;
            const string query = @"
                SELECT p.ProductID, p.ProductDesc, p.ProductCode, p.BarCode, p.SellingPrice,
                    COALESCE(p.TaxRate, 0) AS TaxRate,
                    COALESCE(p.Cost, 0) AS Cost,
                    COALESCE(branch_stock.AvailableQuantity, 0) AS AvailableQuantity,
                    COALESCE(movement_stock.MovementBalance, 0) AS MovementBalance,
                    COALESCE(daily_movements.SoldQuantity, 0) AS SoldQuantity,
                    COALESCE(daily_movements.ReceivedQuantity, 0) AS ReceivedQuantity
                FROM [dbo].[Products] AS p
                OUTER APPLY (
                    SELECT SUM(stock.StockBal) AS AvailableQuantity
                    FROM [dbo].[ProductStockBalances] AS stock
                    WHERE stock.ProductID = p.ProductID
                        AND stock.coid = @companyId
                        AND stock.branch = @branch
                ) AS branch_stock
                -- The balance Quantum's Product Movement screen shows (dbo.StockBalByEntryNo):
                -- every stock-in minus every stock-out at this branch, TranCode 4 excluded.
                -- Sent beside the stock balance so the website shows both.
                LEFT JOIN (
                    SELECT movement.ProductID,
                        SUM(CASE WHEN movement.IsStockIn = 1 THEN COALESCE(movement.Quantity, 0) ELSE -COALESCE(movement.Quantity, 0) END) AS MovementBalance
                    FROM [dbo].[Movement] AS movement
                    WHERE movement.coid = @companyId
                        AND movement.branch = @branch
                        AND movement.TranCode <> 4
                    GROUP BY movement.ProductID
                ) AS movement_stock ON movement_stock.ProductID = p.ProductID
                LEFT JOIN (
                    SELECT movement.ProductID,
                        SUM(CASE WHEN movement.TranCode = 3 AND (movement.DateCancelled IS NULL OR movement.DateCancelled = 0) THEN ABS(COALESCE(movement.Quantity, 0)) ELSE 0 END) AS SoldQuantity,
                        SUM(CASE WHEN movement.TranCode = 1 THEN ABS(COALESCE(movement.Quantity, 0)) ELSE 0 END) AS ReceivedQuantity
                    FROM [dbo].[Movement] AS movement
                    WHERE movement.coid = @companyId
                        AND movement.branch = @branch
                        AND movement.TranDate = @movementDate
                        AND movement.TranCode IN (1, 3)
                    GROUP BY movement.ProductID
                ) AS daily_movements ON daily_movements.ProductID = p.ProductID
                WHERE p.ProductID IS NOT NULL
                    AND p.IsActive = 1
                    AND p.ProductDesc IS NOT NULL
                    AND LTRIM(RTRIM(p.ProductDesc)) <> '';";
            using var command = new SqlCommand(query, connection);
            command.Parameters.AddWithValue("@companyId", BranchCompanyId);
            command.Parameters.AddWithValue("@branch", branchName);
            var movementDate = DateTime.Now.Date;
            var movementDateNumber = int.Parse(movementDate.ToString("yyyyMMdd", CultureInfo.InvariantCulture), CultureInfo.InvariantCulture);
            var movementDateText = movementDate.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture);
            command.Parameters.AddWithValue("@movementDate", movementDateNumber);

            var products = new List<object>();
            var changedStates = new Dictionary<int, (decimal Balance, decimal Sold, decimal Received, string Date, string Name, decimal Cost, decimal MovementBalance)>();
            using (var reader = await command.ExecuteReaderAsync())
            {
                while (await reader.ReadAsync())
                {
                    var productId = Convert.ToInt32(reader["ProductID"], CultureInfo.InvariantCulture);
                    var availableQuantity = Convert.ToDecimal(reader["AvailableQuantity"], CultureInfo.InvariantCulture);
                    var movementBalance = Math.Round(Convert.ToDecimal(reader["MovementBalance"], CultureInfo.InvariantCulture), 0, MidpointRounding.AwayFromZero);
                    var soldQuantity = Convert.ToDecimal(reader["SoldQuantity"], CultureInfo.InvariantCulture);
                    var receivedQuantity = Convert.ToDecimal(reader["ReceivedQuantity"], CultureInfo.InvariantCulture);
                    // The name is part of the state so a rename applied from the website is reported back
                    // on the next sync even when the stock has not changed; the website uses that report
                    // to show the rename as updated at this branch.
                    var productName = reader["ProductDesc"]?.ToString()?.Trim() ?? string.Empty;
                    // Cost is in the state too, so a cost saved on the website is reported back once applied.
                    var costPrice = Math.Round(Convert.ToDecimal(reader["Cost"], CultureInfo.InvariantCulture), 2, MidpointRounding.AwayFromZero);
                    var currentState = (availableQuantity, soldQuantity, receivedQuantity, movementDateText, productName, costPrice, movementBalance);
                    if (_publishedStockStates.TryGetValue(productId, out var previousState)
                        && previousState == currentState)
                    {
                        continue;
                    }

                    products.Add(new
                    {
                        product_id = productId,
                        product_name = productName,
                        product_code = reader["ProductCode"]?.ToString()?.Trim() ?? string.Empty,
                        barcode = reader["BarCode"]?.ToString()?.Trim() ?? string.Empty,
                        selling_price = Convert.ToDecimal(reader["SellingPrice"], CultureInfo.InvariantCulture),
                        available_quantity = availableQuantity,
                        sold_quantity = soldQuantity,
                        received_quantity = receivedQuantity,
                        tax_rate = Convert.ToDecimal(reader["TaxRate"], CultureInfo.InvariantCulture),
                        cost_price = costPrice,
                        movement_balance = movementBalance,
                    });
                    changedStates[productId] = currentState;
                }
            }

            if (products.Count == 0)
            {
                return;
            }

            foreach (var batch in products.Chunk(200))
            {
                var payload = JsonSerializer.Serialize(new { branch = branchName, movement_date = movementDateText, products = batch });
                using var content = new StringContent(payload, Encoding.UTF8, "application/json");
                using var response = await client.PostAsync($"{_settings.GetApiBaseUrl()}/api/stock/snapshot/", content);
                var responseBody = await response.Content.ReadAsStringAsync();
                if (!response.IsSuccessStatusCode)
                {
                    AddSyncLog($"[{DateTime.Now:HH:mm:ss}] WARNING: POS stock snapshot failed: {(int)response.StatusCode} {responseBody}");
                    return;
                }
            }

            foreach (var item in changedStates)
            {
                _publishedStockStates[item.Key] = item.Value;
            }
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [STOCK] Published {products.Count} changed POS stock balance(s) for {branchName}.");
        }
        catch (Exception ex)
        {
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] WARNING: POS stock snapshot failed: {ex.Message}");
        }
    }

    private async Task<bool> ApplySharedProductCatalogAsync(HttpClient client, string branchName)
    {
        try
        {
            var syncStartedAt = DateTimeOffset.UtcNow;
            // The branch name lets the API skip branches set not to share products.
            var catalogUrl = $"{_settings.GetApiBaseUrl()}/api/products/shared/?branch={Uri.EscapeDataString(branchName)}";
            if (_sharedProductCatalogSince.HasValue)
            {
                catalogUrl += $"&since={Uri.EscapeDataString(_sharedProductCatalogSince.Value.ToString("O", CultureInfo.InvariantCulture))}";
            }

            using var response = await client.GetAsync(catalogUrl);
            if (!response.IsSuccessStatusCode)
            {
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] WARNING: Shared product catalog request failed: {response.StatusCode}");
                return false;
            }

            var payload = await response.Content.ReadFromJsonAsync<SharedProductCatalogResponse>();
            var products = payload?.products ?? new List<SharedProduct>();
            if (products.Count == 0)
            {
                _sharedProductCatalogSince = syncStartedAt;
                return true;
            }

            using var connection = new SqlConnection(_settings.BuildConnectionString());
            await connection.OpenAsync();
            await PosSql.PrepareAsync(connection);
            var productIds = new HashSet<int>();
            var requestedProductIds = products
                .Where(product => product.product_id > 0 && !string.IsNullOrWhiteSpace(product.product_name))
                .Select(product => product.product_id)
                .Distinct()
                .ToArray();
            foreach (var productIdBatch in requestedProductIds.Chunk(500))
            {
                var parameterNames = Enumerable.Range(0, productIdBatch.Length)
                    .Select(index => $"@productId{index}")
                    .ToArray();
                using var idsCommand = new SqlCommand(
                    $"SELECT ProductID FROM [dbo].[Products] WHERE ProductID IN ({string.Join(",", parameterNames)});",
                    connection)
                {
                    CommandTimeout = BranchSqlCommandTimeoutSeconds
                };
                for (var index = 0; index < productIdBatch.Length; index++)
                {
                    idsCommand.Parameters.AddWithValue(parameterNames[index], productIdBatch[index]);
                }

                using var reader = await idsCommand.ExecuteReaderAsync();
                while (await reader.ReadAsync())
                {
                    productIds.Add(Convert.ToInt32(reader[0], CultureInfo.InvariantCulture));
                }
            }

            var added = 0;
            var updated = 0;
            foreach (var product in products)
            {
                if (product.product_id <= 0 || string.IsNullOrWhiteSpace(product.product_name))
                {
                    continue;
                }

                if (!productIds.Add(product.product_id))
                {
                    const string updateProductSql = @"
                        UPDATE [dbo].[Products]
                        SET ProductDesc = @productName, BarCode = @barcode, SellingPrice = @sellingPrice, TaxRate = @taxRate,
                            Cost = COALESCE(@costPrice, Cost)
                        WHERE ProductID = @productId;";
                    using (var productCommand = new SqlCommand(updateProductSql, connection))
                    {
                        productCommand.Parameters.AddWithValue("@productId", product.product_id);
                        productCommand.Parameters.AddWithValue("@productName", product.product_name.Trim());
                        productCommand.Parameters.AddWithValue("@barcode", product.barcode ?? string.Empty);
                        productCommand.Parameters.AddWithValue("@sellingPrice", product.selling_price);
                        productCommand.Parameters.AddWithValue("@taxRate", product.tax_rate);
                        // Only sent while a cost saved on the website is waiting; otherwise keep this branch's cost.
                        productCommand.Parameters.Add("@costPrice", SqlDbType.Decimal).Value = product.cost_price.HasValue ? product.cost_price.Value : DBNull.Value;
                        productCommand.Parameters["@costPrice"].Precision = 18;
                        productCommand.Parameters["@costPrice"].Scale = 2;
                        updated += await productCommand.ExecuteNonQueryAsync();
                    }

                    const string ensureZeroBalanceSql = @"
                        IF NOT EXISTS (
                            SELECT 1 FROM [dbo].[ProductStockBalances]
                            WHERE ProductID = @productId AND branch = @branch
                        )
                        INSERT INTO [dbo].[ProductStockBalances]
                            (ProductID, StockBal, MvtEntryNo, coid, branch, batchnumber, expirydate)
                        VALUES (
                            @productId, 0,
                            ISNULL((SELECT MAX(MvtEntryNo) FROM [dbo].[ProductStockBalances] WHERE ProductID = @productId), 0) + 1,
                            @coid, @branch, NULL, NULL
                        );";
                    using (var balanceCommand = new SqlCommand(ensureZeroBalanceSql, connection))
                    {
                        balanceCommand.Parameters.AddWithValue("@productId", product.product_id);
                        balanceCommand.Parameters.AddWithValue("@branch", branchName);
                        balanceCommand.Parameters.AddWithValue("@coid", BranchCompanyId);
                        await balanceCommand.ExecuteNonQueryAsync();
                    }

                    continue;
                }

                using var transaction = connection.BeginTransaction();
                try
                {
                    await InsertPosProductAsync(
                        connection,
                        transaction,
                        product.product_id,
                        product.product_name.Trim(),
                        checked(product.product_id + 1).ToString(CultureInfo.InvariantCulture),
                        product.barcode ?? string.Empty,
                        product.selling_price,
                        product.tax_rate,
                        product.cost_price ?? 0m);

                    const string insertBalanceSql = @"
                        IF NOT EXISTS (
                            SELECT 1 FROM [dbo].[ProductStockBalances]
                            WHERE ProductID = @productId AND branch = @branch
                        )
                        INSERT INTO [dbo].[ProductStockBalances]
                            (ProductID, StockBal, MvtEntryNo, coid, branch, batchnumber, expirydate)
                        VALUES (
                            @productId, 0,
                            ISNULL((SELECT MAX(MvtEntryNo) FROM [dbo].[ProductStockBalances] WHERE ProductID = @productId), 0) + 1,
                            @coid, @branch, NULL, NULL
                        );";
                    using (var balanceCommand = new SqlCommand(insertBalanceSql, connection, transaction))
                    {
                        balanceCommand.Parameters.AddWithValue("@productId", product.product_id);
                        balanceCommand.Parameters.AddWithValue("@branch", branchName);
                        balanceCommand.Parameters.AddWithValue("@coid", BranchCompanyId);
                        await balanceCommand.ExecuteNonQueryAsync();
                    }

                    transaction.Commit();
                    added++;
                }
                catch
                {
                    try { transaction.Rollback(); } catch { }
                    throw;
                }
            }

            if (added > 0 || updated > 0)
            {
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] ✓ Synced {updated} shared product price/metadata row(s) and added {added} product(s) to {branchName} with zero opening stock.");
            }

            _sharedProductCatalogSince = syncStartedAt;
            return true;
        }
        catch (Exception ex)
        {
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] WARNING: Shared product sync failed: {ex.Message}");
            return false;
        }
    }

    private sealed class SharedProductCatalogResponse
    {
        public List<SharedProduct>? products { get; set; }
    }

    private sealed class SharedProduct
    {
        public int product_id { get; set; }
        public string? product_name { get; set; }
        public string? product_code { get; set; }
        public string? barcode { get; set; }
        public decimal selling_price { get; set; }
        public decimal tax_rate { get; set; }
        public decimal? cost_price { get; set; }
    }

    // Parent (case) / child product links set on the Lora "Parent and child products" page.
    // Written into the same Quantum Products columns its Case Settings screen uses:
    // IsCase 0 = child, 1 = case (parent), 2 = both; CaseQty = units in one case (on the parent);
    // CaseParentProductID = the parent, on the child.
    private async Task SyncProductCaseLinksAsync(HttpClient client, string branchName)
    {
        try
        {
            using var connection = new SqlConnection(_settings.BuildConnectionString());
            await connection.OpenAsync();
            await PosSql.PrepareAsync(connection);
            using (var columnsCommand = new SqlCommand(@"
                SELECT CASE WHEN COL_LENGTH('dbo.Products', 'IsCase') IS NOT NULL
                    AND COL_LENGTH('dbo.Products', 'CaseQty') IS NOT NULL
                    AND COL_LENGTH('dbo.Products', 'CaseParentProductID') IS NOT NULL THEN 1 ELSE 0 END;", connection))
            {
                if (Convert.ToInt32(await columnsCommand.ExecuteScalarAsync(), CultureInfo.InvariantCulture) != 1)
                {
                    if (!MarkCaseColumnsMissingLogged())
                    {
                        _syncQueueListBox.Items.Insert(0, $"[{DateTime.Now:HH:mm:ss}] WARNING: [CASE] This Quantum database has no IsCase/CaseQty/CaseParentProductID columns; parent/child links are skipped.");
                    }
                    _caseLinksSince = DateTimeOffset.UtcNow;
                    return;
                }
            }

            var syncStartedAt = DateTimeOffset.UtcNow;
            var linksUrl = $"{_settings.GetApiBaseUrl()}/api/products/case-links/branch/";
            if (_caseLinksSince.HasValue)
            {
                linksUrl += $"?since={Uri.EscapeDataString(_caseLinksSince.Value.ToString("O", CultureInfo.InvariantCulture))}";
            }

            using var response = await client.GetAsync(linksUrl);
            if (!response.IsSuccessStatusCode)
            {
                _syncQueueListBox.Items.Insert(0, $"[{DateTime.Now:HH:mm:ss}] WARNING: [CASE] Parent/child link request failed: {response.StatusCode}");
                return;
            }

            var payload = await response.Content.ReadFromJsonAsync<ProductCaseLinksResponse>();
            var links = payload?.links ?? new List<ProductCaseLink>();
            var applied = 0;
            var removed = 0;
            foreach (var link in links)
            {
                if (link.child_product_id <= 0)
                {
                    continue;
                }

                using var transaction = connection.BeginTransaction();
                if (link.removed || link.parent_product_id <= 0)
                {
                    using var clearCommand = new SqlCommand(@"
                        UPDATE [dbo].[Products]
                        SET CaseParentProductID = 0,
                            IsCase = CASE WHEN ISNULL(IsCase, 0) = 2 THEN 1 ELSE ISNULL(IsCase, 0) END
                        WHERE ProductID = @childId AND ISNULL(CaseParentProductID, 0) <> 0;", connection, transaction)
                    {
                        CommandTimeout = BranchSqlCommandTimeoutSeconds
                    };
                    clearCommand.Parameters.AddWithValue("@childId", link.child_product_id);
                    removed += await clearCommand.ExecuteNonQueryAsync();
                    transaction.Commit();
                    continue;
                }

                using (var childCommand = new SqlCommand(@"
                    UPDATE [dbo].[Products]
                    SET CaseParentProductID = @parentId,
                        IsCase = CASE WHEN ISNULL(IsCase, 0) IN (1, 2) THEN 2 ELSE 0 END
                    WHERE ProductID = @childId;", connection, transaction)
                {
                    CommandTimeout = BranchSqlCommandTimeoutSeconds
                })
                {
                    childCommand.Parameters.AddWithValue("@childId", link.child_product_id);
                    childCommand.Parameters.AddWithValue("@parentId", link.parent_product_id);
                    await childCommand.ExecuteNonQueryAsync();
                }

                using (var parentCommand = new SqlCommand(@"
                    UPDATE [dbo].[Products]
                    SET CaseQty = @caseQty,
                        IsCase = CASE WHEN ISNULL(IsCase, 0) = 2 OR ISNULL(CaseParentProductID, 0) > 0 THEN 2 ELSE 1 END
                    WHERE ProductID = @parentId;", connection, transaction)
                {
                    CommandTimeout = BranchSqlCommandTimeoutSeconds
                })
                {
                    parentCommand.Parameters.AddWithValue("@parentId", link.parent_product_id);
                    parentCommand.Parameters.AddWithValue("@caseQty", link.case_qty);
                    await parentCommand.ExecuteNonQueryAsync();
                }

                transaction.Commit();
                applied++;
            }

            if (applied > 0 || removed > 0)
            {
                _syncQueueListBox.Items.Insert(0, $"[{DateTime.Now:HH:mm:ss}] ✓ [CASE] Applied {applied} parent/child link(s) and cleared {removed} for {branchName}.");
            }

            _caseLinksSince = syncStartedAt;
            if (applied > 0 || removed > 0 || !_caseSettingsReportedAt.HasValue
                || DateTimeOffset.UtcNow - _caseSettingsReportedAt.Value >= TimeSpan.FromMinutes(5))
            {
                await ReportProductCaseSettingsAsync(client, connection, branchName);
            }
        }
        catch (Exception ex)
        {
            _syncQueueListBox.Items.Insert(0, $"[{DateTime.Now:HH:mm:ss}] WARNING: [CASE] Parent/child link sync failed: {ex.Message}");
        }
    }

    private bool MarkCaseColumnsMissingLogged()
    {
        var alreadyLogged = _caseColumnsMissingLogged;
        _caseColumnsMissingLogged = true;
        return alreadyLogged;
    }

    private async Task ReportProductCaseSettingsAsync(HttpClient client, SqlConnection connection, string branchName)
    {
        var products = new List<object>();
        using (var command = new SqlCommand(@"
            SELECT ProductID, ProductDesc, ISNULL(IsCase, 0) AS IsCase, ISNULL(CaseQty, 0) AS CaseQty,
                   ISNULL(CaseParentProductID, 0) AS CaseParentProductID
            FROM [dbo].[Products]
            WHERE ISNULL(IsCase, 0) <> 0 OR ISNULL(CaseParentProductID, 0) <> 0;", connection)
        {
            CommandTimeout = BranchSqlCommandTimeoutSeconds
        })
        using (var reader = await command.ExecuteReaderAsync())
        {
            while (await reader.ReadAsync())
            {
                products.Add(new
                {
                    product_id = Convert.ToInt32(reader["ProductID"], CultureInfo.InvariantCulture),
                    product_name = reader["ProductDesc"] is DBNull ? string.Empty : Convert.ToString(reader["ProductDesc"], CultureInfo.InvariantCulture)?.Trim(),
                    is_case = Convert.ToInt32(Convert.ToDecimal(reader["IsCase"], CultureInfo.InvariantCulture)),
                    case_qty = Convert.ToInt32(Math.Round(Convert.ToDecimal(reader["CaseQty"], CultureInfo.InvariantCulture))),
                    parent_product_id = Convert.ToInt32(Convert.ToDecimal(reader["CaseParentProductID"], CultureInfo.InvariantCulture)),
                });
            }
        }

        var json = JsonSerializer.Serialize(new { branch = branchName, products });
        using var content = new StringContent(json, Encoding.UTF8, "application/json");
        using var response = await client.PostAsync($"{_settings.GetApiBaseUrl()}/api/products/case-links/report/", content);
        if (!response.IsSuccessStatusCode)
        {
            _syncQueueListBox.Items.Insert(0, $"[{DateTime.Now:HH:mm:ss}] WARNING: [CASE] Reporting parent/child settings failed: {(int)response.StatusCode}");
            return;
        }

        _caseSettingsReportedAt = DateTimeOffset.UtcNow;
    }

    private sealed class ProductCaseLinksResponse
    {
        public List<ProductCaseLink>? links { get; set; }
    }

    private sealed class ProductCaseLink
    {
        public int child_product_id { get; set; }
        public int parent_product_id { get; set; }
        public int case_qty { get; set; }
        public bool removed { get; set; }
    }

    // POS users and shifts managed from the Lora "POS users and shifts" page. Uses the same
    // stored procedures and password encryption as Quantum's own Users and shift screens.
    private async Task SyncPosUsersAsync(HttpClient client, string branchName)
    {
        try
        {
            var apiBaseUrl = _settings.GetApiBaseUrl();
            if (string.IsNullOrWhiteSpace(_settings.BranchKey))
            {
                if (!_posUsersReportedAt.HasValue || DateTimeOffset.UtcNow - _posUsersReportedAt.Value >= TimeSpan.FromMinutes(10))
                {
                    _syncQueueListBox.Items.Insert(0, $"[{DateTime.Now:HH:mm:ss}] WARNING: [USERS] No branch key. Create one on the Lora Settings page and enter it in Connection Settings to manage POS users from Lora.");
                    _posUsersReportedAt = DateTimeOffset.UtcNow;
                }
                return;
            }

            using var response = await client.GetAsync($"{apiBaseUrl}/api/pos-users/branch/?branch={Uri.EscapeDataString(branchName)}");
            if (response.StatusCode == HttpStatusCode.Forbidden)
            {
                _syncQueueListBox.Items.Insert(0, $"[{DateTime.Now:HH:mm:ss}] WARNING: [USERS] Lora refused the branch key for {branchName}. Check the Branch key in Connection Settings.");
                return;
            }
            if (!response.IsSuccessStatusCode)
            {
                _syncQueueListBox.Items.Insert(0, $"[{DateTime.Now:HH:mm:ss}] WARNING: [USERS] POS user command request failed: {response.StatusCode}");
                return;
            }

            var payload = await response.Content.ReadFromJsonAsync<PosUserCommandsResponse>();
            var commands = payload?.commands ?? new List<PosUserCommand>();
            using var connection = new SqlConnection(_settings.BuildConnectionString());
            await connection.OpenAsync();
            await PosSql.PrepareAsync(connection);
            if (commands.Count > 0)
            {
                var coid = await GetQuantumCompanyIdAsync(connection);
                foreach (var command in commands)
                {
                    string? error = null;
                    try
                    {
                        error = await ApplyPosUserCommandAsync(connection, command, branchName, coid);
                    }
                    catch (Exception ex)
                    {
                        error = ex.Message;
                    }

                    _syncQueueListBox.Items.Insert(0, error is null
                        ? $"[{DateTime.Now:HH:mm:ss}] ✓ [USERS] {command.action} for {command.username} applied."
                        : $"[{DateTime.Now:HH:mm:ss}] ✗ [USERS] {command.action} for {command.username} failed: {error}");
                    var result = JsonSerializer.Serialize(new { branch = branchName, id = command.id, success = error is null, error = error ?? string.Empty });
                    using var resultContent = new StringContent(result, Encoding.UTF8, "application/json");
                    using var _ = await client.PostAsync($"{apiBaseUrl}/api/pos-users/branch/complete/", resultContent);
                }
            }

            if (commands.Count > 0 || !_posUsersReportedAt.HasValue
                || DateTimeOffset.UtcNow - _posUsersReportedAt.Value >= TimeSpan.FromMinutes(2))
            {
                await ReportPosUsersAsync(client, connection, branchName);
            }
        }
        catch (Exception ex)
        {
            _syncQueueListBox.Items.Insert(0, $"[{DateTime.Now:HH:mm:ss}] WARNING: [USERS] POS user sync failed: {ex.Message}");
        }
    }

    private static async Task<int> GetQuantumCompanyIdAsync(SqlConnection connection)
    {
        using var command = new SqlCommand(
            "SELECT TOP 1 coid FROM [dbo].[Users] WHERE coid IS NOT NULL GROUP BY coid ORDER BY COUNT(*) DESC;",
            connection);
        var value = await command.ExecuteScalarAsync();
        return value is null || value is DBNull ? BranchCompanyId : Convert.ToInt32(value, CultureInfo.InvariantCulture);
    }

    // Same as Quantum PublicFunctions.Encrypt: AES key and IV from PBKDF2 of "gRACE{coid}gLORY".
    private static string EncryptQuantumPassword(string clearText, int coid)
    {
        var salt = new byte[] { 73, 118, 97, 110, 32, 77, 101, 100, 118, 101, 100, 101, 118 };
        using var derive = new Rfc2898DeriveBytes("gRACE" + coid.ToString(CultureInfo.InvariantCulture) + "gLORY", salt, 1000, HashAlgorithmName.SHA1);
        using var aes = Aes.Create();
        aes.Key = derive.GetBytes(32);
        aes.IV = derive.GetBytes(16);
        var bytes = Encoding.Unicode.GetBytes(clearText);
        using var memory = new MemoryStream();
        using (var crypto = new CryptoStream(memory, aes.CreateEncryptor(), CryptoStreamMode.Write))
        {
            crypto.Write(bytes, 0, bytes.Length);
        }
        return Convert.ToBase64String(memory.ToArray());
    }

    private static SqlCommand StoredProcedure(SqlConnection connection, string name)
    {
        return new SqlCommand(name, connection)
        {
            CommandType = CommandType.StoredProcedure,
            CommandTimeout = BranchSqlCommandTimeoutSeconds
        };
    }

    // Returns null on success, otherwise the reason it could not be applied.
    /// <summary>
    /// Gives a user the Quantum screens (AC_AllowedPages) of their role: an admin has no rows
    /// (Quantum shows them everything), a supervisor gets SUPERVISOR WITH SALES, and anyone
    /// else SALES ONLY. "Log Out" is left out, as Quantum does for its own users.
    /// </summary>
    private static async Task SetRoleScreensAsync(SqlConnection connection, string username, int coid, bool isAdmin, bool isSupervisor)
    {
        using var transaction = connection.BeginTransaction();
        using (var clear = new SqlCommand("DELETE FROM [dbo].[AC_AllowedPages] WHERE username = @username;", connection, transaction))
        {
            clear.Parameters.AddWithValue("@username", username);
            await clear.ExecuteNonQueryAsync();
        }

        if (!isAdmin)
        {
            using var add = new SqlCommand(@"
                DECLARE @roleCoid int = CASE WHEN EXISTS (SELECT 1 FROM [dbo].[AC_Roles] WHERE coid = @coid AND RoleName = @role)
                    THEN @coid ELSE (SELECT TOP 1 coid FROM [dbo].[AC_Roles] WHERE RoleName = @role ORDER BY coid) END;
                INSERT INTO [dbo].[AC_AllowedPages] (coid, username, AllowedPage)
                SELECT DISTINCT @coid, @username, r.AllowedPages
                FROM [dbo].[AC_Roles] AS r
                WHERE r.coid = @roleCoid AND r.RoleName = @role
                  AND r.AllowedPages IS NOT NULL AND r.AllowedPages <> 'Log Out';", connection, transaction);
            add.Parameters.AddWithValue("@coid", coid);
            add.Parameters.AddWithValue("@username", username);
            add.Parameters.AddWithValue("@role", isSupervisor ? "SUPERVISOR WITH SALES" : "SALES ONLY");
            await add.ExecuteNonQueryAsync();
        }

        transaction.Commit();
    }

    private static async Task<string?> ApplyPosUserCommandAsync(SqlConnection connection, PosUserCommand command, string branchName, int coid)
    {
        var username = command.username?.Trim() ?? string.Empty;
        if (username.Length == 0)
        {
            return "No username.";
        }

        var doneBy = $"Lora:{command.requested_by}";
        if (doneBy.Length > 50)
        {
            doneBy = doneBy[..50];
        }
        var today = Convert.ToInt32(DateTime.Today.ToString("yyyyMMdd", CultureInfo.InvariantCulture), CultureInfo.InvariantCulture);

        bool userExists;
        using (var existsCommand = new SqlCommand("SELECT COUNT(*) FROM [dbo].[Users] WHERE Username = @username;", connection))
        {
            existsCommand.Parameters.AddWithValue("@username", username);
            userExists = Convert.ToInt32(await existsCommand.ExecuteScalarAsync(), CultureInfo.InvariantCulture) > 0;
        }

        switch (command.action)
        {
            case "save_user":
                if (!userExists)
                {
                    if (string.IsNullOrEmpty(command.password))
                    {
                        return "The user does not exist here yet, so a password is needed.";
                    }

                    using (var save = StoredProcedure(connection, "SaveCredentials"))
                    {
                        save.Parameters.AddWithValue("username", username);
                        save.Parameters.AddWithValue("pwd", EncryptQuantumPassword(command.password, coid));
                        save.Parameters.AddWithValue("isadmin", command.is_admin);
                        save.Parameters.AddWithValue("coid", coid);
                        save.Parameters.AddWithValue("issup", command.is_supervisor);
                        save.Parameters.AddWithValue("branch", branchName);
                        save.Parameters.AddWithValue("isallbranches", false);
                        save.Parameters.AddWithValue("realname", command.real_name ?? string.Empty);
                        save.Parameters.AddWithValue("datecreated", today);
                        save.Parameters.AddWithValue("createdby", doneBy);
                        await save.ExecuteNonQueryAsync();
                    }
                    await SetRoleScreensAsync(connection, username, coid, command.is_admin, command.is_supervisor);
                    return null;
                }

                bool wasAdmin, wasSupervisor;
                int screenCount;
                using (var current = new SqlCommand(@"
                    SELECT TOP 1 ISNULL(CAST(IsAdmin AS int), 0), ISNULL(CAST(IsSup AS int), 0),
                        (SELECT COUNT(*) FROM [dbo].[AC_AllowedPages] WHERE username = @username)
                    FROM [dbo].[Users] WHERE Username = @username;", connection))
                {
                    current.Parameters.AddWithValue("@username", username);
                    using var reader = await current.ExecuteReaderAsync();
                    await reader.ReadAsync();
                    wasAdmin = Convert.ToInt32(reader[0], CultureInfo.InvariantCulture) != 0;
                    wasSupervisor = Convert.ToInt32(reader[1], CultureInfo.InvariantCulture) != 0;
                    screenCount = Convert.ToInt32(reader[2], CultureInfo.InvariantCulture);
                }

                using (var update = new SqlCommand(@"
                    UPDATE [dbo].[Users]
                    SET IsActive = 1, DeactivatedDate = 0, DeactivatedBy = @doneBy,
                        IsAdmin = @isAdmin, IsSup = @isSup,
                        RealName = CASE WHEN @realName = '' THEN RealName ELSE @realName END
                    WHERE Username = @username;", connection))
                {
                    update.Parameters.AddWithValue("@doneBy", doneBy);
                    update.Parameters.AddWithValue("@isAdmin", command.is_admin);
                    update.Parameters.AddWithValue("@isSup", command.is_supervisor);
                    update.Parameters.AddWithValue("@realName", command.real_name ?? string.Empty);
                    update.Parameters.AddWithValue("@username", username);
                    await update.ExecuteNonQueryAsync();
                }

                // A changed role gets that role's screens; a cashier left with no screens gets SALES ONLY.
                // Screens chosen in Quantum for a user whose role did not change are kept.
                if (wasAdmin != command.is_admin || wasSupervisor != command.is_supervisor
                    || (!command.is_admin && screenCount == 0))
                {
                    await SetRoleScreensAsync(connection, username, coid, command.is_admin, command.is_supervisor);
                }

                if (!string.IsNullOrEmpty(command.password))
                {
                    await UpdateQuantumPasswordAsync(connection, username, command.password, coid);
                }
                return null;

            case "set_password":
                if (!userExists)
                {
                    return "The user does not exist at this branch.";
                }
                if (string.IsNullOrEmpty(command.password))
                {
                    return "No password was sent.";
                }
                await UpdateQuantumPasswordAsync(connection, username, command.password, coid);
                return null;

            case "deactivate_user":
                if (!userExists)
                {
                    return null;
                }
                using (var deactivate = StoredProcedure(connection, "UserDeactivate"))
                {
                    deactivate.Parameters.AddWithValue("username", username);
                    deactivate.Parameters.AddWithValue("datedeactivated", today);
                    deactivate.Parameters.AddWithValue("deactivatedby", doneBy);
                    deactivate.Parameters.AddWithValue("coid", coid);
                    await deactivate.ExecuteNonQueryAsync();
                }
                return null;

            case "delete_user":
                if (!userExists)
                {
                    return null;
                }
                using (var adminCheck = new SqlCommand(@"
                    SELECT
                        (SELECT COUNT(*) FROM [dbo].[Users] WHERE Username = @username AND ISNULL(IsAdmin, 0) <> 0),
                        (SELECT COUNT(*) FROM [dbo].[Users] WHERE Username <> @username AND ISNULL(IsAdmin, 0) <> 0 AND ISNULL(IsActive, 0) <> 0);", connection))
                {
                    adminCheck.Parameters.AddWithValue("@username", username);
                    using var reader = await adminCheck.ExecuteReaderAsync();
                    await reader.ReadAsync();
                    var isAdmin = Convert.ToInt32(reader[0], CultureInfo.InvariantCulture) > 0;
                    var otherActiveAdmins = Convert.ToInt32(reader[1], CultureInfo.InvariantCulture);
                    if (isAdmin && otherActiveAdmins == 0)
                    {
                        return "Not deleted: this is the branch's only active admin user.";
                    }
                }
                using (var delete = new SqlCommand("DELETE FROM [dbo].[Users] WHERE Username = @username;", connection))
                {
                    delete.Parameters.AddWithValue("@username", username);
                    await delete.ExecuteNonQueryAsync();
                }
                return null;

            case "close_shift":
            {
                // Quantum's CloseShift procedure matches on branch (which it is never given here)
                // and ignores the date, so close exactly this shift row instead.
                var shiftToday = Convert.ToInt32(DateTime.Today.ToString("yyyyMMdd", CultureInfo.InvariantCulture), CultureInfo.InvariantCulture);
                var dayOver = command.shift_date < shiftToday;
                using var close = new SqlCommand(@"
                    UPDATE [dbo].[ShiftDetail]
                    SET IsClosed = 1, EndTime = @endtime, shiftenddate = @enddate
                    WHERE ShiftUser = @shiftuser AND ShiftName = @shiftname AND ShiftDate = @shiftdate AND ISNULL(IsClosed, 0) = 0;", connection) { CommandTimeout = BranchSqlCommandTimeoutSeconds };
                close.Parameters.AddWithValue("@shiftuser", username);
                close.Parameters.AddWithValue("@shiftname", command.shift_name ?? string.Empty);
                close.Parameters.AddWithValue("@shiftdate", command.shift_date);
                close.Parameters.AddWithValue("@endtime", dayOver ? 2359 : Convert.ToInt32(DateTime.Now.ToString("HHmm", CultureInfo.InvariantCulture), CultureInfo.InvariantCulture));
                close.Parameters.AddWithValue("@enddate", dayOver ? command.shift_date : shiftToday);
                var closed = await close.ExecuteNonQueryAsync();
                if (closed == 0)
                {
                    var stillOpen = new SqlCommand("SELECT COUNT(*) FROM [dbo].[ShiftDetail] WHERE ShiftUser = @shiftuser AND ShiftName = @shiftname AND ShiftDate = @shiftdate;", connection);
                    stillOpen.Parameters.AddWithValue("@shiftuser", username);
                    stillOpen.Parameters.AddWithValue("@shiftname", command.shift_name ?? string.Empty);
                    stillOpen.Parameters.AddWithValue("@shiftdate", command.shift_date);
                    using (stillOpen)
                    {
                        if (Convert.ToInt32(await stillOpen.ExecuteScalarAsync(), CultureInfo.InvariantCulture) == 0)
                        {
                            return $"No {command.shift_name} shift of {command.shift_date} for {username} at this branch.";
                        }
                    }
                }
                return null;
            }

            case "open_shift":
                using (var open = StoredProcedure(connection, "OpenShift"))
                {
                    open.Parameters.AddWithValue("coid", coid);
                    open.Parameters.AddWithValue("shiftdate", command.shift_date);
                    open.Parameters.AddWithValue("shiftuser", username);
                    open.Parameters.AddWithValue("shiftname", command.shift_name ?? string.Empty);
                    await open.ExecuteNonQueryAsync();
                }
                return null;

            default:
                return $"Unknown action {command.action}.";
        }
    }

    private static async Task UpdateQuantumPasswordAsync(SqlConnection connection, string username, string password, int coid)
    {
        using var update = StoredProcedure(connection, "UpdateCredentials");
        update.Parameters.AddWithValue("username", username);
        update.Parameters.AddWithValue("pwd", EncryptQuantumPassword(password, coid));
        update.Parameters.AddWithValue("coid", coid);
        await update.ExecuteNonQueryAsync();
    }

    private async Task ReportPosUsersAsync(HttpClient client, SqlConnection connection, string branchName)
    {
        var users = new List<object>();
        using (var command = new SqlCommand("SELECT * FROM [dbo].[Users];", connection) { CommandTimeout = BranchSqlCommandTimeoutSeconds })
        using (var reader = await command.ExecuteReaderAsync())
        {
            var columns = Enumerable.Range(0, reader.FieldCount).Select(reader.GetName).ToHashSet(StringComparer.OrdinalIgnoreCase);
            while (await reader.ReadAsync())
            {
                var username = ReadText(reader, columns, "Username");
                if (string.IsNullOrWhiteSpace(username))
                {
                    continue;
                }
                users.Add(new
                {
                    username = username.Trim(),
                    real_name = ReadText(reader, columns, "RealName"),
                    is_active = !columns.Contains("IsActive") || ReadFlag(reader, columns, "IsActive"),
                    is_admin = ReadFlag(reader, columns, "IsAdmin"),
                    is_supervisor = ReadFlag(reader, columns, "IsSup"),
                    user_branch = ReadText(reader, columns, "Branch"),
                    is_all_branches = ReadFlag(reader, columns, "IsAllBranches"),
                });
            }
        }

        var shifts = new List<object>();
        var since = Convert.ToInt32(DateTime.Today.AddDays(-6).ToString("yyyyMMdd", CultureInfo.InvariantCulture), CultureInfo.InvariantCulture);
        using (var command = new SqlCommand(@"
            IF OBJECT_ID('dbo.ShiftDetail') IS NOT NULL
                SELECT TOP 2000 ShiftDate, ShiftUser, ShiftName, StartTime, EndTime, IsClosed
                FROM [dbo].[ShiftDetail]
                WHERE ShiftDate >= @since
                ORDER BY ShiftDate DESC, StartTime DESC;", connection) { CommandTimeout = BranchSqlCommandTimeoutSeconds })
        {
            command.Parameters.AddWithValue("@since", since);
            using var reader = await command.ExecuteReaderAsync();
            if (reader.FieldCount > 0)
            {
                var columns = Enumerable.Range(0, reader.FieldCount).Select(reader.GetName).ToHashSet(StringComparer.OrdinalIgnoreCase);
                while (await reader.ReadAsync())
                {
                    shifts.Add(new
                    {
                        username = ReadText(reader, columns, "ShiftUser"),
                        shift_name = ReadText(reader, columns, "ShiftName"),
                        shift_date = ReadNumber(reader, columns, "ShiftDate"),
                        start_time = ReadNumber(reader, columns, "StartTime"),
                        end_time = ReadNumber(reader, columns, "EndTime"),
                        is_closed = ReadFlag(reader, columns, "IsClosed"),
                    });
                }
            }
        }

        var json = JsonSerializer.Serialize(new { branch = branchName, users, shifts });
        using var content = new StringContent(json, Encoding.UTF8, "application/json");
        using var response = await client.PostAsync($"{_settings.GetApiBaseUrl()}/api/pos-users/branch/report/", content);
        if (!response.IsSuccessStatusCode)
        {
            _syncQueueListBox.Items.Insert(0, $"[{DateTime.Now:HH:mm:ss}] WARNING: [USERS] Reporting POS users failed: {(int)response.StatusCode}");
            return;
        }
        _posUsersReportedAt = DateTimeOffset.UtcNow;
    }

    private static string ReadText(SqlDataReader reader, HashSet<string> columns, string column)
    {
        if (!columns.Contains(column) || reader[column] is DBNull)
        {
            return string.Empty;
        }
        return Convert.ToString(reader[column], CultureInfo.InvariantCulture)?.Trim() ?? string.Empty;
    }

    private static bool ReadFlag(SqlDataReader reader, HashSet<string> columns, string column)
    {
        if (!columns.Contains(column) || reader[column] is DBNull)
        {
            return false;
        }
        var value = reader[column];
        return value switch
        {
            bool flag => flag,
            string text => text.Trim() is "1" or "true" or "True" or "TRUE",
            _ => Convert.ToDecimal(value, CultureInfo.InvariantCulture) != 0,
        };
    }

    private static int ReadNumber(SqlDataReader reader, HashSet<string> columns, string column)
    {
        if (!columns.Contains(column) || reader[column] is DBNull)
        {
            return 0;
        }
        return decimal.TryParse(Convert.ToString(reader[column], CultureInfo.InvariantCulture), NumberStyles.Number, CultureInfo.InvariantCulture, out var number)
            ? (int)number
            : 0;
    }

    private sealed class PosUserCommandsResponse
    {
        public List<PosUserCommand>? commands { get; set; }
    }

    private sealed class PosUserCommand
    {
        public string? id { get; set; }
        public string? action { get; set; }
        public string? username { get; set; }
        public string? real_name { get; set; }
        public bool is_admin { get; set; }
        public bool is_supervisor { get; set; }
        public string? password { get; set; }
        public string? shift_name { get; set; }
        public int shift_date { get; set; }
        public string? requested_by { get; set; }
    }

    private static async Task<int> InsertPosProductAsync(
        SqlConnection connection,
        SqlTransaction transaction,
        int productId,
        string productName,
        string productCode,
        string barcode,
        decimal sellingPrice,
        decimal taxRate,
        decimal costPrice = 0m)
    {
        // Older Quantum databases lack some newer columns (e.g. iseditable), so only
        // insert the columns this branch's Products table actually has.
        var productColumnValues = new (string Column, string Value)[]
        {
            ("ProductID", "@productId"), ("CatID", "1"), ("ProductDesc", "@productName"), ("Cost", "@costPrice"),
            ("SellingPrice", "@sellingPrice"), ("SellingPriceWholesale", "0"), ("WholesaleQTY", "0"),
            ("UnitsPerPack", "0"), ("ReorderLevel", "0"), ("DoneBy", "@doneBy"),
            ("DoneWhen", "CONVERT(varchar(50), GETDATE(), 112)"), ("ProductCode", "@productCode"),
            ("BarCode", "@barcode"), ("Uploaded", "1"), ("TaxRate", "@taxRate"), ("Imported", "0"),
            ("UOM", "'EA'"), ("BinLocation", "'0'"), ("IsActive", "1"), ("ProductDesc2", "''"),
            ("coid", "@coid"), ("SpecialPrice", "NULL"), ("ProductExpires", "0"),
            ("DifferentPricesPerBranch", "0"), ("IsIngridientOnly", "0"), ("PharmacyIsPrescription", "0"),
            ("IsUnlimitedStockItem", "0"), ("IsVoucher", "0"), ("isfavourite", "0"), ("isweighed", "0"),
            ("approval_audit", "0"), ("iseditable", "0"), ("RecordSerialNumber", "0"),
        };
        var existingColumns = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        using (var columnsCommand = new SqlCommand(
            "SELECT name FROM sys.columns WHERE object_id = OBJECT_ID(N'[dbo].[Products]');",
            connection,
            transaction)
        {
            CommandTimeout = BranchSqlCommandTimeoutSeconds
        })
        using (var columnsReader = await columnsCommand.ExecuteReaderAsync())
        {
            while (await columnsReader.ReadAsync())
            {
                existingColumns.Add(columnsReader.GetString(0));
            }
        }

        var insertColumns = productColumnValues.Where(pair => existingColumns.Contains(pair.Column)).ToArray();
        var insertProductSql = $@"
            INSERT INTO [dbo].[Products]({string.Join(", ", insertColumns.Select(pair => $"[{pair.Column}]"))})
            OUTPUT INSERTED.ProductID
            VALUES ({string.Join(", ", insertColumns.Select(pair => pair.Value))});";

        using (var identityOnCommand = new SqlCommand("SET IDENTITY_INSERT [dbo].[Products] ON;", connection, transaction)
        {
            CommandTimeout = BranchSqlCommandTimeoutSeconds
        })
        {
            await identityOnCommand.ExecuteNonQueryAsync();
        }

        try
        {
            var uniqueProductCode = await ResolveUniqueProductCodeAsync(connection, transaction, productCode, BranchCompanyId);
            using var productCommand = new SqlCommand(insertProductSql, connection, transaction)
            {
                CommandTimeout = BranchSqlCommandTimeoutSeconds
            };
            productCommand.Parameters.AddWithValue("@productId", productId);
            productCommand.Parameters.AddWithValue("@productName", productName);
            productCommand.Parameters.AddWithValue("@productCode", uniqueProductCode);
            productCommand.Parameters.AddWithValue("@barcode", barcode);
            productCommand.Parameters.AddWithValue("@sellingPrice", sellingPrice);
            productCommand.Parameters.AddWithValue("@costPrice", costPrice);
            productCommand.Parameters.AddWithValue("@taxRate", taxRate);
            productCommand.Parameters.AddWithValue("@doneBy", Environment.UserName);
            productCommand.Parameters.AddWithValue("@coid", BranchCompanyId);
            return Convert.ToInt32(await productCommand.ExecuteScalarAsync(), CultureInfo.InvariantCulture);
        }
        finally
        {
            using var identityOffCommand = new SqlCommand("SET IDENTITY_INSERT [dbo].[Products] OFF;", connection, transaction)
            {
                CommandTimeout = BranchSqlCommandTimeoutSeconds
            };
            await identityOffCommand.ExecuteNonQueryAsync();
        }
    }

    private static async Task<string> ResolveUniqueProductCodeAsync(
        SqlConnection connection,
        SqlTransaction transaction,
        string preferredCode,
        int companyId)
    {
        // Checked across every company: some Quantum databases key Products on the code
        // alone, and older rows can sit under another coid (e.g. 412).
        const string productCodeExistsSql = @"
            SELECT TOP 1 1
            FROM [dbo].[Products] WITH (UPDLOCK, HOLDLOCK)
            WHERE ProductCode = @productCode;";

        for (var suffix = 0; ; suffix++)
        {
            var candidate = suffix == 0 ? preferredCode : $"{preferredCode}-{suffix}";
            using var command = new SqlCommand(productCodeExistsSql, connection, transaction)
            {
                CommandTimeout = BranchSqlCommandTimeoutSeconds
            };
            command.Parameters.AddWithValue("@productCode", candidate);
            command.Parameters.AddWithValue("@coid", companyId);
            if (await command.ExecuteScalarAsync() is null)
            {
                return candidate;
            }
        }
    }

    private async Task<int> DeleteAndConfirmAsync(DeletionTrigger deletion, HttpClient client)
    {
        int deletedCount = 0;
        
        try
        {
            using var connection = new SqlConnection(_settings.BuildConnectionString());
            await connection.OpenAsync();
            await PosSql.PrepareAsync(connection);

            // Execute deletion using trigger data
            string invoiceNum = deletion.invoice ?? "";
            int productId = deletion.product_id ?? 0;
            string branchName = deletion.branch ?? await GetBranchNameAsync();
            string entryNo = deletion.entry_no ?? "";
            var wholeInvoice = string.Equals(deletion.action, "cancel_invoice", StringComparison.OrdinalIgnoreCase);
            var stockLines = new List<(int ProductId, string ProductName, decimal Quantity, decimal UnitPrice, decimal LineTotal)>();

            // Log what we're about to delete
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] DEBUG: DeleteAndConfirmAsync called");
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] DEBUG: Invoice={invoiceNum} | Product={productId} | Branch={branchName} | Entry={entryNo}");

            if (wholeInvoice)
            {
                const string stockLinesSql = @"
                    SELECT
                        m.ProductID,
                        COALESCE(NULLIF(LTRIM(RTRIM(p.ProductDesc)), ''), CONCAT('Product ', m.ProductID)) AS ProductName,
                        ABS(COALESCE(m.Quantity, 0)) AS Quantity,
                        COALESCE(m.SellingPrice, 0) AS UnitPrice,
                        ABS(
                            (COALESCE(m.Quantity, 0) * COALESCE(m.SellingPrice, 0))
                            - COALESCE(m.DiscountAmt, 0)
                            - COALESCE(m.InvDiscount, 0)
                            + COALESCE(m.TaxAmt, 0)
                        ) AS LineTotal
                    FROM [dbo].[Movement] AS m
                    LEFT JOIN [dbo].[Products] AS p ON p.ProductID = m.ProductID
                    WHERE (m.InvoiceNum = @invoiceNum OR CAST(m.InvoiceNum AS nvarchar(50)) = @invoiceNum)
                      AND UPPER(CAST(m.Branch AS nvarchar(100))) = UPPER(@branchName);";

                using var stockLinesCommand = new SqlCommand(stockLinesSql, connection);
                stockLinesCommand.Parameters.AddWithValue("@invoiceNum", invoiceNum);
                stockLinesCommand.Parameters.AddWithValue("@branchName", branchName);
                using (var stockReader = await stockLinesCommand.ExecuteReaderAsync())
                {
                    while (await stockReader.ReadAsync())
                    {
                        if (!stockReader.IsDBNull(0) && !stockReader.IsDBNull(1))
                        {
                            stockLines.Add((
                                Convert.ToInt32(stockReader[0]),
                                stockReader[1]?.ToString()?.Trim() ?? string.Empty,
                                Convert.ToDecimal(stockReader[2]),
                                Convert.ToDecimal(stockReader[3]),
                                Convert.ToDecimal(stockReader[4])));
                        }
                    }
                }
            }

            await MarkSaleDayForRecheckAsync(connection, invoiceNum, branchName);
            if (wholeInvoice)
            {
                return await CancelWholeInvoiceAndConfirmAsync(
                    connection,
                    client,
                    deletion,
                    invoiceNum,
                    branchName,
                    stockLines);
            }

            // Build WHERE clause from trigger data
            var deleteSql = @"
                DELETE FROM [dbo].[Movement]
                WHERE (InvoiceNum = @invoiceNum OR CAST(InvoiceNum AS nvarchar(50)) = @invoiceNum)
                  AND (Branch = @branchName OR UPPER(CAST(Branch AS nvarchar(100))) = UPPER(@branchName))";

            if (productId > 0)
            {
                deleteSql += " AND ProductID = @productId";
            }

            if (!string.IsNullOrWhiteSpace(entryNo))
            {
                deleteSql += " AND (EntryNo = @entryNo OR CAST(EntryNo AS nvarchar(50)) = @entryNo)";
            }

            deleteSql += ";";

            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] DEBUG: SQL Query:\n{deleteSql}");

            ReceiptPrinter.ReturnSnapshot? returnSnapshot = null;
            if (productId > 0)
            {
                try
                {
                    returnSnapshot = await ReceiptPrinter.CaptureReturnSnapshotAsync(
                        connection, null, invoiceNum, branchName, deletion.coid ?? 0, productId, entryNo);
                }
                catch (Exception ex)
                {
                    AddSyncLog($"[{DateTime.Now:HH:mm:ss}] WARNING: Could not read return line for the credit note: {ex.Message}");
                }
            }

            using (var command = new SqlCommand(deleteSql, connection))
            {
                command.Parameters.AddWithValue("@invoiceNum", invoiceNum);
                command.Parameters.AddWithValue("@branchName", branchName);
                if (productId > 0)
                {
                    command.Parameters.AddWithValue("@productId", productId);
                }
                if (!string.IsNullOrWhiteSpace(entryNo))
                {
                    command.Parameters.AddWithValue("@entryNo", entryNo);
                }

                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] DEBUG: Executing DELETE...");
                deletedCount = await command.ExecuteNonQueryAsync();
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] DEBUG: @@ROWCOUNT = {deletedCount}");
            }

            if (deletedCount > 0 && deletion.quantity is > 0 && productId > 0)
            {
                var stockSql = @"
                    UPDATE [dbo].[ProductStockBalances]
                    SET StockBal = StockBal + @quantity
                    WHERE branch = @branchName
                      AND ProductID = @productId";

                if (deletion.coid is > 0)
                {
                    stockSql += " AND coid = @coid";
                }

                using var stockCommand = new SqlCommand(stockSql, connection);
                stockCommand.Parameters.AddWithValue("@quantity", deletion.quantity.Value);
                stockCommand.Parameters.AddWithValue("@branchName", branchName);
                stockCommand.Parameters.AddWithValue("@productId", productId);
                if (deletion.coid is > 0)
                {
                    stockCommand.Parameters.AddWithValue("@coid", deletion.coid.Value);
                }

                var restoredRows = await stockCommand.ExecuteNonQueryAsync();
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] STOCK RESTORED: {deletion.quantity.Value} unit(s) across {restoredRows} balance row(s)");
            }

            if (deletedCount > 0 && wholeInvoice)
            {
                foreach (var stockLine in stockLines)
                {
                    const string stockSql = @"
                        UPDATE [dbo].[ProductStockBalances]
                        SET StockBal = StockBal + @quantity
                        WHERE branch = @branchName
                          AND ProductID = @productId;";

                    using var stockCommand = new SqlCommand(stockSql, connection);
                    stockCommand.Parameters.AddWithValue("@quantity", stockLine.Quantity);
                    stockCommand.Parameters.AddWithValue("@branchName", branchName);
                    stockCommand.Parameters.AddWithValue("@productId", stockLine.ProductId);
                    await stockCommand.ExecuteNonQueryAsync();
                }

                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] STOCK RESTORED: {stockLines.Count} invoice line(s)");
            }

            // First, check if data exists before deletion (for debugging)
            var checkSql = @"
                SELECT COUNT(*) AS MatchCount FROM [dbo].[Movement]
                WHERE (InvoiceNum = @invoiceNum OR CAST(InvoiceNum AS nvarchar(50)) = @invoiceNum)
                  AND (Branch = @branchName OR UPPER(CAST(Branch AS nvarchar(100))) = UPPER(@branchName))";

            if (productId > 0)
            {
                checkSql += " AND ProductID = @productId";
            }

            if (!string.IsNullOrWhiteSpace(entryNo))
            {
                checkSql += " AND (EntryNo = @entryNo OR CAST(EntryNo AS nvarchar(50)) = @entryNo)";
            }

            checkSql += ";";

            using (var checkCmd = new SqlCommand(checkSql, connection))
            {
                checkCmd.Parameters.AddWithValue("@invoiceNum", invoiceNum);
                checkCmd.Parameters.AddWithValue("@branchName", branchName);
                if (productId > 0)
                {
                    checkCmd.Parameters.AddWithValue("@productId", productId);
                }
                if (!string.IsNullOrWhiteSpace(entryNo))
                {
                    checkCmd.Parameters.AddWithValue("@entryNo", entryNo);
                }

                var checkResult = await checkCmd.ExecuteScalarAsync();
                int remainingCount = checkResult != null ? Convert.ToInt32(checkResult) : -1;
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] DEBUG: Remaining records after delete: {remainingCount}");
            }

            // CONFIRMATION: Send back to API that deletion succeeded
            var confirmPayload = new
            {
                deletion_id = deletion.id,
                deleted_rows = deletedCount,
                branch = await GetBranchNameAsync(),
                deleted_by = Environment.UserName,
                receipt_products = stockLines.Select(line => new
                {
                    product_id = line.ProductId,
                    product_name = line.ProductName,
                    quantity = line.Quantity,
                    unit_price = line.UnitPrice,
                    total = line.LineTotal,
                }).ToList(),
                receipt_total = stockLines.Sum(line => line.LineTotal),
                success = deletedCount > 0
            };
            var confirmJson = JsonSerializer.Serialize(confirmPayload);
            using var confirmContent = new StringContent(confirmJson, Encoding.UTF8, "application/json");
            var confirmResponse = await client.PostAsync(
                $"{_settings.GetApiBaseUrl()}/api/confirm-deletion/",
                confirmContent
            );

            if (confirmResponse.IsSuccessStatusCode && deletedCount > 0)
            {
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] → API confirmed: deletion_id={deletion.id}");

                bool printed;
                string printError;
                if (returnSnapshot is not null)
                {
                    (printed, printError) = await ReceiptPrinter.TryPrintReturnCreditNoteAsync(
                        _settings.PrinterName,
                        connection,
                        returnSnapshot,
                        branchName,
                        $"{invoiceNum}-RETURN",
                        string.IsNullOrWhiteSpace(deletion.message) ? "Return / Credit" : deletion.message);
                }
                else
                printed = ReceiptPrinter.TryPrint(
                    _settings.PrinterName,
                    "CANCELLATION CONFIRMATION",
                    new List<(string Label, string Value)>
                    {
                        ("Status", "CANCELLED"),
                        ("Invoice", invoiceNum),
                        ("Branch", branchName),
                        ("Product", productId > 0 ? productId.ToString() : "All products"),
                        ("Entry No", entryNo),
                        ("Products", stockLines.Count == 0
                            ? (productId > 0 ? $"Product {productId}" : "No product lines found")
                            : string.Join(Environment.NewLine, stockLines.Select(line =>
                                $"{line.ProductName} x{line.Quantity:0.##} @ {line.UnitPrice:0.00} = {line.LineTotal:0.00}"))),
                        ("Total returned", stockLines.Sum(line => line.LineTotal).ToString("0.00", CultureInfo.InvariantCulture)),
                        ("Rows deleted", deletedCount.ToString()),
                        ("Date", DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss")),
                        ("Machine", Environment.MachineName)
                    },
                    out printError);

                if (!printed)
                {
                    AddSyncLog($"[{DateTime.Now:HH:mm:ss}] WARNING: Cancellation completed, but receipt was not printed: {printError}");
                }
            }
            else
            {
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] ⚠ Cancellation not printed because no invoice rows were deleted (API: {confirmResponse.StatusCode}).");
            }
        }
        catch (Exception ex)
        {
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] ✗ Deletion error for invoice {deletion.invoice}: {ex.Message}");
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] Exception details: {ex.StackTrace}");
        }

        return deletedCount;
    }

    private async Task<int> CancelWholeInvoiceAndConfirmAsync(
        SqlConnection connection,
        HttpClient client,
        DeletionTrigger deletion,
        string invoiceNum,
        string branchName,
        List<(int ProductId, string ProductName, decimal Quantity, decimal UnitPrice, decimal LineTotal)> stockLines)
    {
        if (!int.TryParse(invoiceNum, NumberStyles.Integer, CultureInfo.InvariantCulture, out var invoiceNumber))
        {
            throw new InvalidOperationException($"Invoice number '{invoiceNum}' is not a valid Quantum invoice number.");
        }

        var companyId = deletion.coid ?? BranchCompanyId;
        var cancelledDetails = await LoadCancelledInvoiceDetailsAsync(connection, invoiceNumber, companyId, branchName);
        if (cancelledDetails.Rows.Count == 0)
        {
            if (stockLines.Count == 0)
            {
                throw new InvalidOperationException($"Invoice {invoiceNum} has no matching Movement rows and is not already cancelled.");
            }

            using var cancelCommand = new SqlCommand("dbo.CancelSale", connection)
            {
                CommandType = CommandType.StoredProcedure
            };
            cancelCommand.Parameters.AddWithValue("@invoicenum", invoiceNumber);
            cancelCommand.Parameters.AddWithValue("@Cancelledby", Environment.UserName);
            cancelCommand.Parameters.AddWithValue("@datecancelled", int.Parse(DateTime.Today.ToString("yyyyMMdd", CultureInfo.InvariantCulture), CultureInfo.InvariantCulture));
            cancelCommand.Parameters.AddWithValue("@coid", companyId);
            cancelCommand.Parameters.AddWithValue("@branch", branchName);
            cancelCommand.Parameters.AddWithValue("@machinename", Environment.MachineName);
            cancelCommand.Parameters.AddWithValue("@iswarehouse", 0);
            cancelCommand.Parameters.AddWithValue("@approval", 0);
            cancelCommand.Parameters.AddWithValue("@comment", deletion.message ?? "Cancelled from web");
            await cancelCommand.ExecuteNonQueryAsync();

            try
            {
                cancelledDetails = await LoadCancelledInvoiceDetailsAsync(connection, invoiceNumber, companyId, branchName);
            }
            catch (Exception ex)
            {
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] WARNING: Quantum cancelled invoice {invoiceNum}, but credit-note details could not be loaded: {ex.Message}");
            }
        }
        else
        {
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] Invoice {invoiceNum} is already cancelled in Quantum; skipping duplicate cancellation.");
        }

        bool printed;
        string printError;
        if (cancelledDetails.Rows.Count > 0)
        {
            (printed, printError) = await ReceiptPrinter.TryPrintQuantumCreditNoteAsync(
                _settings.PrinterName,
                connection,
                invoiceNumber,
                companyId,
                branchName,
                cancelledDetails);
        }
        else
        {
            var creditNote = BuildCancellationReceiptDetails(cancelledDetails, stockLines, invoiceNum, branchName);
            printed = ReceiptPrinter.TryPrint(_settings.PrinterName, "CREDIT NOTE", creditNote, out printError);
        }
        if (!printed)
        {
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] WARNING: Cancellation completed, but credit note was not printed: {printError}");
        }

        var completedCount = Math.Max(1, Math.Max(stockLines.Count, cancelledDetails.Rows.Count));
        var confirmPayload = new
        {
            deletion_id = deletion.id,
            deleted_rows = completedCount,
            branch = branchName,
            deleted_by = Environment.UserName,
            receipt_products = stockLines.Select(line => new
            {
                product_id = line.ProductId,
                product_name = line.ProductName,
                quantity = line.Quantity,
                unit_price = line.UnitPrice,
                total = line.LineTotal,
            }).ToList(),
            receipt_total = stockLines.Sum(line => line.LineTotal),
            success = true
        };

        try
        {
            using var confirmContent = new StringContent(JsonSerializer.Serialize(confirmPayload), Encoding.UTF8, "application/json");
            using var confirmResponse = await client.PostAsync(
                $"{_settings.GetApiBaseUrl()}/api/confirm-deletion/",
                confirmContent);

            if (confirmResponse.IsSuccessStatusCode)
            {
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] → Quantum cancellation confirmed to API: deletion_id={deletion.id}");
            }
            else
            {
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] WARNING: Invoice {invoiceNum} was cancelled locally, but API confirmation returned {confirmResponse.StatusCode}.");
            }
        }
        catch (Exception ex)
        {
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] WARNING: Invoice {invoiceNum} was cancelled locally, but API confirmation failed: {ex.Message}");
        }

        return completedCount;
    }

    private static async Task<DataTable> LoadCancelledInvoiceDetailsAsync(
        SqlConnection connection,
        int invoiceNumber,
        int companyId,
        string branchName)
    {
        using var command = new SqlCommand("SalesCancelledForPeriodByInvoiceDetails", connection)
        {
            CommandType = CommandType.StoredProcedure
        };
        command.Parameters.AddWithValue("@invoicenum", invoiceNumber);
        command.Parameters.AddWithValue("@coid", companyId);
        command.Parameters.AddWithValue("@branch", branchName);

        await using var reader = await command.ExecuteReaderAsync();
        var details = new DataTable();
        details.Load(reader);
        return details;
    }

    private static List<(string Label, string Value)> BuildCancellationReceiptDetails(
        DataTable cancelledDetails,
        List<(int ProductId, string ProductName, decimal Quantity, decimal UnitPrice, decimal LineTotal)> stockLines,
        string invoiceNum,
        string branchName)
    {
        var details = cancelledDetails.Rows.Count > 0 ? cancelledDetails.Rows[0] : null;
        var itemLines = cancelledDetails.Rows.Count > 0
            ? cancelledDetails.Rows.Cast<DataRow>().Select(row =>
            {
                var code = GetReceiptText(row, "HSCode");
                var description = GetReceiptText(row, "Description");
                var productName = string.Join(" - ", new[] { code, description }.Where(value => !string.IsNullOrWhiteSpace(value)));
                var quantity = GetReceiptDecimal(row, "Quantity");
                var unitPrice = GetReceiptDecimal(row, "Unit_Selling_Price");
                var tax = GetReceiptDecimal(row, "Tax");
                var discount = GetReceiptDecimal(row, "DiscountAmt");
                var total = quantity * unitPrice + tax;
                var productComment = GetReceiptText(row, "Comments");
                var line = $"{productName}\n{quantity:0.##} x {unitPrice:0.00} | Tax {tax:0.00} | Total {total:0.00}";
                if (discount > 0m)
                {
                    line += $"\nDiscount per unit: {discount:0.00}";
                }

                if (!string.IsNullOrWhiteSpace(productComment))
                {
                    line += $"\n{productComment}";
                }

                return line;
            }).ToList()
            : stockLines.Select(line => $"{line.ProductName}\n{line.Quantity:0.##} x {line.UnitPrice:0.00} | Total {line.LineTotal:0.00}").ToList();

        var subtotal = cancelledDetails.Rows.Count > 0
            ? cancelledDetails.Rows.Cast<DataRow>().Sum(row => GetReceiptDecimal(row, "Sub_Total"))
            : stockLines.Sum(line => line.Quantity * line.UnitPrice);
        var taxTotal = cancelledDetails.Rows.Cast<DataRow>().Sum(row => GetReceiptDecimal(row, "Tax"));
        var invoiceDiscount = details is null ? 0m : GetReceiptDecimal(details, "invdiscount");
        var saleDate = details is null ? string.Empty : GetReceiptText(details, "Sale_Date");
        if (DateTime.TryParseExact(saleDate, "yyyyMMdd", CultureInfo.InvariantCulture, DateTimeStyles.None, out var parsedSaleDate)
            || DateTime.TryParse(saleDate, CultureInfo.InvariantCulture, DateTimeStyles.None, out parsedSaleDate))
        {
            saleDate = parsedSaleDate.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture);
        }

        return new List<(string Label, string Value)>
        {
            ("Credit Note Number", details is null ? "Not provided by Quantum" : GetReceiptText(details, "CreditNoteNum")),
            ("Comments", details is null ? "Cancelled from web" : GetReceiptText(details, "CreditNoteComment")),
            ("Invoice Number", invoiceNum),
            ("Invoice Date", saleDate),
            ("Invoice Time", details is null ? string.Empty : GetReceiptText(details, "trantime")),
            ("Customer", details is null ? string.Empty : GetReceiptText(details, "ref")),
            ("Currency", details is null ? string.Empty : GetReceiptText(details, "Currency")),
            ("Products", string.Join(Environment.NewLine, itemLines)),
            ("Subtotal", subtotal.ToString("0.00", CultureInfo.InvariantCulture)),
            ("Tax", taxTotal.ToString("0.00", CultureInfo.InvariantCulture)),
            ("Invoice Discount", invoiceDiscount.ToString("0.00", CultureInfo.InvariantCulture)),
            ("Total", (subtotal + taxTotal).ToString("0.00", CultureInfo.InvariantCulture)),
            ("Cancelled By", Environment.UserName),
            ("Branch", branchName),
            ("Date", DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss", CultureInfo.InvariantCulture))
        };
    }

    private static string GetReceiptText(DataRow row, string columnName)
    {
        return row.Table.Columns.Contains(columnName) && !row.IsNull(columnName)
            ? Convert.ToString(row[columnName], CultureInfo.InvariantCulture) ?? string.Empty
            : string.Empty;
    }

    private static decimal GetReceiptDecimal(DataRow row, string columnName)
    {
        if (!row.Table.Columns.Contains(columnName) || row.IsNull(columnName))
        {
            return 0m;
        }

        return decimal.TryParse(
            Convert.ToString(row[columnName], CultureInfo.InvariantCulture),
            NumberStyles.Number,
            CultureInfo.InvariantCulture,
            out var value)
            ? value
            : 0m;
    }

    private const int StockTransferClaimBatchSize = 25;

    private async Task<List<StockTransfer>> GetNextPendingStockTransfersAsync(HttpClient client, string branchName)
    {
        var branchFilter = Uri.EscapeDataString(branchName);
        using var response = await client.GetAsync($"{_settings.GetApiBaseUrl()}/api/stock/transfers/pending/?branch={branchFilter}&limit={StockTransferClaimBatchSize}&live=1");
        response.EnsureSuccessStatusCode();
        var result = await response.Content.ReadFromJsonAsync<PendingStockTransfersResponse>();
        return result?.pending_transfers?.Where(item => item is not null).ToList() ?? new List<StockTransfer>();
    }

    // The on-screen log keeps the newest lines only; an unbounded list slowed every
    // insert down during large movement adjustments.
    private const int MaxSyncLogLines = 1000;

    private void AddSyncLog(string message)
    {
        _syncQueueListBox.BeginUpdate();
        try
        {
            _syncQueueListBox.Items.Insert(0, message);
            while (_syncQueueListBox.Items.Count > MaxSyncLogLines)
            {
                _syncQueueListBox.Items.RemoveAt(_syncQueueListBox.Items.Count - 1);
            }
        }
        finally
        {
            _syncQueueListBox.EndUpdate();
        }
    }

    private async Task<bool> ApplyStockTransferAsync(StockTransfer transfer, HttpClient client, string branchName)
    {
        var success = false;
        var error = string.Empty;
        decimal? reportedBranchQuantity = null;
        decimal? reportedMovementBalance = null;
        try
        {
            var configuredBranch = _settings.BranchName?.Trim();
            if (string.IsNullOrWhiteSpace(configuredBranch)
                || !string.Equals(branchName.Trim(), configuredBranch, StringComparison.OrdinalIgnoreCase)
                || !string.Equals(transfer.branch?.Trim(), configuredBranch, StringComparison.OrdinalIgnoreCase))
            {
                throw new InvalidOperationException($"Transfer recipient {transfer.branch ?? "(missing)"} does not match this installation's configured branch.");
            }

            branchName = configuredBranch;
            var isStockTake = decimal.TryParse(transfer.target_quantity, NumberStyles.Number, CultureInfo.InvariantCulture, out var targetQuantity);
            if (!decimal.TryParse(transfer.quantity, NumberStyles.Number, CultureInfo.InvariantCulture, out var quantity) || quantity < 0 || (!isStockTake && quantity == 0) || (isStockTake && targetQuantity < 0))
            {
                throw new InvalidOperationException($"Invalid transfer quantity: {transfer.quantity}");
            }

            AddSyncLog(isStockTake
                ? $"[{DateTime.Now:HH:mm:ss}] [STOCK TAKE] Replacing branch stock for product {transfer.product_id} with exact quantity {targetQuantity}."
                : $"[{DateTime.Now:HH:mm:ss}] [TRANSFER] Adding quantity {quantity} for product {transfer.product_id}.");

            var finalBalance = await RecordStockMovementAsync(transfer, branchName, isStockTake, quantity, targetQuantity);

            success = true;
            if (isStockTake)
            {
                // Report both balances as Quantum now has them, for the website's adjustment report.
                try
                {
                    (reportedBranchQuantity, reportedMovementBalance) = await GetBranchBalancesAsync(transfer.product_id, branchName);
                }
                catch (Exception balanceError)
                {
                    AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [STOCK TAKE] Could not read balances for the report: {balanceError.Message}");
                }
            }
            AddSyncLog(isStockTake
                ? $"[{DateTime.Now:HH:mm:ss}] ✓ STOCK TAKE APPLIED: {transfer.product_name} (Product {transfer.product_id}), exact quantity {finalBalance} recorded in product movement."
                : $"[{DateTime.Now:HH:mm:ss}] ✓ STOCK RECEIVED: {transfer.product_name} (Product {transfer.product_id}), quantity {quantity}; movement balance {finalBalance}.");
        }
        catch (Exception ex)
        {
            error = ex.Message;
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] ✗ STOCK TRANSFER FAILED: {error}");
        }

        var completion = new
        {
            transfer_id = transfer.id,
            branch = branchName,
            success,
            error,
            branch_quantity = reportedBranchQuantity,
            movement_balance = reportedMovementBalance,
        };
        using var content = new StringContent(JsonSerializer.Serialize(completion), Encoding.UTF8, "application/json");
        var completionResponse = await client.PostAsync($"{_settings.GetApiBaseUrl()}/api/stock/transfers/complete/", content);
        AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [TRANSFER] API acknowledgement for {transfer.id}: {(completionResponse.IsSuccessStatusCode ? "accepted" : completionResponse.StatusCode)}");
        return success && completionResponse.IsSuccessStatusCode;
    }

    private async Task<(decimal BranchQuantity, decimal MovementBalance)> GetBranchBalancesAsync(int productId, string branchName)
    {
        using var connection = new SqlConnection(_settings.BuildConnectionString());
        await connection.OpenAsync();
        await PosSql.PrepareAsync(connection);
        const string query = @"
            SELECT
                COALESCE((SELECT SUM(stock.StockBal) FROM [dbo].[ProductStockBalances] AS stock
                    WHERE stock.ProductID = @productId AND stock.coid = @coid AND stock.branch = @branch), 0) AS BranchQuantity,
                COALESCE((SELECT SUM(CASE WHEN movement.IsStockIn = 1 THEN COALESCE(movement.Quantity, 0) ELSE -COALESCE(movement.Quantity, 0) END)
                    FROM [dbo].[Movement] AS movement
                    WHERE movement.ProductID = @productId AND movement.coid = @coid AND movement.branch = @branch
                        AND movement.TranCode <> 4), 0) AS MovementBalance;";
        using var command = new SqlCommand(query, connection) { CommandTimeout = BranchSqlCommandTimeoutSeconds };
        command.Parameters.AddWithValue("@productId", productId);
        command.Parameters.AddWithValue("@coid", BranchCompanyId);
        command.Parameters.AddWithValue("@branch", branchName);
        using var reader = await command.ExecuteReaderAsync();
        await reader.ReadAsync();
        return (
            Math.Round(Convert.ToDecimal(reader["BranchQuantity"], CultureInfo.InvariantCulture), 0, MidpointRounding.AwayFromZero),
            Math.Round(Convert.ToDecimal(reader["MovementBalance"], CultureInfo.InvariantCulture), 0, MidpointRounding.AwayFromZero));
    }

    private static async Task<HashSet<string>> GetStoredProcedureParameterNamesAsync(
        SqlConnection connection,
        SqlTransaction transaction,
        string procedureName)
    {
        var parameters = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        const string sql = @"
            SELECT p.name
            FROM sys.parameters p
            INNER JOIN sys.objects o ON p.object_id = o.object_id
            WHERE o.type = 'P'
              AND o.name = @procedureName;";

        using var command = new SqlCommand(sql, connection, transaction)
        {
            CommandTimeout = BranchSqlCommandTimeoutSeconds
        };
        command.Parameters.AddWithValue("@procedureName", procedureName);

        await using var reader = await command.ExecuteReaderAsync();
        while (await reader.ReadAsync())
        {
            var paramName = reader.GetString(0);
            if (!string.IsNullOrWhiteSpace(paramName))
            {
                parameters.Add(paramName);
            }
        }

        return parameters;
    }

    private static void AddStoredProcedureParameterIfSupported(
        SqlCommand command,
        HashSet<string> supportedParameters,
        string parameterName,
        object value)
    {
        if (supportedParameters.Contains(parameterName))
        {
            command.Parameters.AddWithValue(parameterName, value);
        }
    }

    private async Task<decimal> RecordStockMovementAsync(
        StockTransfer transfer,
        string branchName,
        bool isStockTake,
        decimal quantity,
        decimal targetQuantity)
    {
        if (string.IsNullOrWhiteSpace(transfer.id))
        {
            throw new InvalidOperationException("The stock command has no ID and cannot be safely processed more than once.");
        }

        using var connection = new SqlConnection(_settings.BuildConnectionString());
        if (isStockTake)
        {
            var authenticationMode = _settings.IntegratedSecurity ? "Windows" : "SQL Server";
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [STOCK TAKE] Opening POS database with {authenticationMode} authentication for command {transfer.id}.");
        }
        await connection.OpenAsync();
        await PosSql.PrepareAsync(connection);
        if (isStockTake)
        {
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [STOCK TAKE] POS database connection opened for command {transfer.id}.");
        }
        using (var lockTimeoutCommand = new SqlCommand("SET TRANSACTION ISOLATION LEVEL READ COMMITTED; SET LOCK_TIMEOUT 15000; SET DEADLOCK_PRIORITY LOW;", connection)
        {
            CommandTimeout = 5
        })
        {
            await lockTimeoutCommand.ExecuteNonQueryAsync();
        }
        using var transaction = connection.BeginTransaction();
        try
        {
            var commandMarker = $"PV:{transfer.id}";
            const string existingMovementSql = @"
                SELECT TOP (1) EntryNo
                FROM [dbo].[Movement] WITH (UPDLOCK, HOLDLOCK)
                WHERE OtherDetail = @commandMarker
                  AND ProductID = @productId
                  AND coid = @coid
                  AND UPPER(LTRIM(RTRIM(CAST(Branch AS nvarchar(100))))) = UPPER(LTRIM(RTRIM(@branch)))
                ORDER BY EntryNo DESC;";
            using (var existingMovementCommand = new SqlCommand(existingMovementSql, connection, transaction))
            {
                existingMovementCommand.CommandTimeout = BranchSqlCommandTimeoutSeconds;
                existingMovementCommand.Parameters.AddWithValue("@commandMarker", commandMarker);
                existingMovementCommand.Parameters.AddWithValue("@productId", transfer.product_id);
                existingMovementCommand.Parameters.AddWithValue("@coid", BranchCompanyId);
                existingMovementCommand.Parameters.AddWithValue("@branch", branchName);
                if (isStockTake)
                {
                    AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [STOCK TAKE] Checking for an existing movement for command {transfer.id}.");
                }
                var existingMovement = await existingMovementCommand.ExecuteScalarAsync();
                if (existingMovement is not null and not DBNull)
                {
                    var existingBalance = isStockTake
                        ? targetQuantity
                        : await GetProductStockBalanceAsync(connection, transaction, transfer.product_id, branchName);
                    await transaction.CommitAsync();
                    AddSyncLog($"[{DateTime.Now:HH:mm:ss}] Existing movement found for command {transfer.id}; skipped duplicate stock update.");
                    return existingBalance;
                }
            }

            const string productSql = @"
                SELECT TOP (1) COALESCE(Cost, 0) AS Cost
                FROM [dbo].[Products]
                WHERE ProductID = @productId AND coid = @coid;";
            decimal productCost;
            using (var productCommand = new SqlCommand(productSql, connection, transaction))
            {
                productCommand.CommandTimeout = BranchSqlCommandTimeoutSeconds;
                productCommand.Parameters.AddWithValue("@productId", transfer.product_id);
                productCommand.Parameters.AddWithValue("@coid", BranchCompanyId);
                if (isStockTake)
                {
                    AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [STOCK TAKE] Looking up POS product {transfer.product_id}.");
                }
                var cost = await productCommand.ExecuteScalarAsync();
                if (cost is null or DBNull)
                {
                    throw new InvalidOperationException($"Product {transfer.product_id} was not found for company {BranchCompanyId}.");
                }

                productCost = Convert.ToDecimal(cost, CultureInfo.InvariantCulture);
            }

            if (isStockTake && transfer.live_balance)
            {
                // Adjust all: use the stock as it is right now, not the number saved on the
                // website when the button was pressed, so sales made while this command waited
                // are kept. Read (and lock) the stock table before it is rebuilt below.
                var liveBalance = await GetLockedStockTableBalanceAsync(connection, transaction, transfer.product_id, branchName);
                var undone = 0m;
                if (!string.IsNullOrWhiteSpace(transfer.repair_of))
                {
                    undone = decimal.TryParse(transfer.repair_amount, NumberStyles.Number, CultureInfo.InvariantCulture, out var approved)
                        ? approved
                        : await GetSalesUndoneByAdjustmentAsync(connection, transaction, transfer, branchName);
                }
                var liveTarget = Math.Max(0m, liveBalance - undone);
                AddSyncLog(undone != 0m
                    ? $"[{DateTime.Now:HH:mm:ss}] [STOCK TAKE] Fix for {transfer.product_name}: stock {liveBalance}, earlier adjustment undid {undone}; setting {liveTarget}."
                    : $"[{DateTime.Now:HH:mm:ss}] [STOCK TAKE] Live stock for {transfer.product_name}: {liveBalance}; setting {liveTarget} (website had {targetQuantity}).");
                targetQuantity = liveTarget;
            }

            if (isStockTake)
            {
                // Bring the stored balance in line with the movement history first, so the
                // stock-take difference is posted against the same figure Quantum recalculates
                // from. Otherwise a drifted ProductStockBalances row makes the final balance
                // miss the counted quantity and the stock take is rolled back.
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [STOCK TAKE] Re-syncing POS balance from movement history for product {transfer.product_id}.");
                await RefreshStockBalanceFromMovementsAsync(connection, transaction, transfer.product_id, branchName);
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [STOCK TAKE] Reading current POS balance for product {transfer.product_id}.");
            }
            var currentBalance = await GetProductStockBalanceAsync(connection, transaction, transfer.product_id, branchName);
            var expectedBalance = isStockTake ? targetQuantity : currentBalance + quantity;
            if (isStockTake)
            {
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [STOCK TAKE] POS balance {currentBalance}; target {targetQuantity} for command {transfer.id}.");
            }
            if (isStockTake)
            {
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [STOCK TAKE] Requesting movement number for command {transfer.id}.");
            }
            var invoiceNumber = await GetStockMovementInvoiceNumberAsync(connection, transaction, transfer.id, branchName, isStockTake);
            var today = int.Parse(DateTime.Today.ToString("yyyyMMdd", CultureInfo.InvariantCulture), CultureInfo.InvariantCulture);
            var time = int.Parse(DateTime.Now.ToString("HHmm", CultureInfo.InvariantCulture), CultureInfo.InvariantCulture);
            var reference = isStockTake
                ? targetQuantity > currentBalance ? "STOCK INCREASED" : targetQuantity < currentBalance ? "STOCK REDUCED" : "STOCK MAINTAINED"
                : "NEW STOCK IN";

            if (!isStockTake)
            {
                using var movementCommand = new SqlCommand("InsertNewStock", connection, transaction)
                {
                    CommandType = CommandType.StoredProcedure,
                    CommandTimeout = BranchSqlCommandTimeoutSeconds
                };
                movementCommand.Parameters.AddWithValue("@trandate", today);
                movementCommand.Parameters.AddWithValue("@invoicenum", invoiceNumber);
                movementCommand.Parameters.AddWithValue("@productid", transfer.product_id);
                movementCommand.Parameters.AddWithValue("@isstockin", 1);
                movementCommand.Parameters.AddWithValue("@ref", reference);
                movementCommand.Parameters.AddWithValue("@quantity", quantity);
                movementCommand.Parameters.AddWithValue("@cost", productCost);
                movementCommand.Parameters.AddWithValue("@doneby", Environment.UserName);
                movementCommand.Parameters.AddWithValue("@donewhen", today);
                movementCommand.Parameters.AddWithValue("@trancode", 1);
                movementCommand.Parameters.AddWithValue("@coid", BranchCompanyId);
                movementCommand.Parameters.AddWithValue("@branch", branchName);
                movementCommand.Parameters.AddWithValue("@suppliername", string.Empty);
                await movementCommand.ExecuteNonQueryAsync();
            }
            else if (targetQuantity < currentBalance)
            {
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [STOCK TAKE] Executing stock-reduction movement procedure for command {transfer.id}.");
                var reductionProcedureParameters = await GetStoredProcedureParameterNamesAsync(connection, transaction, "InsertNewSaleStockTake");
                using var movementCommand = new SqlCommand("InsertNewSaleStockTake", connection, transaction)
                {
                    CommandType = CommandType.StoredProcedure,
                    CommandTimeout = BranchSqlCommandTimeoutSeconds
                };
                movementCommand.Parameters.AddWithValue("@trandate", today);
                movementCommand.Parameters.AddWithValue("@invoicenum", invoiceNumber);
                movementCommand.Parameters.AddWithValue("@productid", transfer.product_id);
                movementCommand.Parameters.AddWithValue("@isstockin", 0);
                movementCommand.Parameters.AddWithValue("@ref", reference);
                movementCommand.Parameters.AddWithValue("@quantity", currentBalance - targetQuantity);
                movementCommand.Parameters.AddWithValue("@unitcost", productCost);
                movementCommand.Parameters.AddWithValue("@salesprice", 0m);
                movementCommand.Parameters.AddWithValue("@paymentmethod", 0);
                movementCommand.Parameters.AddWithValue("@doneby", Environment.UserName);
                movementCommand.Parameters.AddWithValue("@donewhen", today);
                movementCommand.Parameters.AddWithValue("@trancode", 2);
                AddStoredProcedureParameterIfSupported(movementCommand, reductionProcedureParameters, "@TranTime", time);
                movementCommand.Parameters.AddWithValue("@coid", BranchCompanyId);
                movementCommand.Parameters.AddWithValue("@branch", branchName);
                movementCommand.Parameters.AddWithValue("@details", commandMarker);
                movementCommand.Parameters.AddWithValue("@stockbal", currentBalance);
                AddStoredProcedureParameterIfSupported(movementCommand, reductionProcedureParameters, "@machinename", Environment.MachineName);
                await movementCommand.ExecuteNonQueryAsync();
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [STOCK TAKE] Quantum stock movement procedure completed for command {transfer.id}.");
            }
            else
            {
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [STOCK TAKE] Executing stock-increase movement procedure for command {transfer.id}.");
                var increaseProcedureParameters = await GetStoredProcedureParameterNamesAsync(connection, transaction, "InsertNewStockStockTake");
                using var movementCommand = new SqlCommand("InsertNewStockStockTake", connection, transaction)
                {
                    CommandType = CommandType.StoredProcedure,
                    CommandTimeout = BranchSqlCommandTimeoutSeconds
                };
                movementCommand.Parameters.AddWithValue("@trandate", today);
                movementCommand.Parameters.AddWithValue("@invoicenum", invoiceNumber);
                movementCommand.Parameters.AddWithValue("@productid", transfer.product_id);
                movementCommand.Parameters.AddWithValue("@isstockin", 1);
                movementCommand.Parameters.AddWithValue("@ref", reference);
                movementCommand.Parameters.AddWithValue("@quantity", targetQuantity - currentBalance);
                movementCommand.Parameters.AddWithValue("@cost", productCost);
                movementCommand.Parameters.AddWithValue("@doneby", Environment.UserName);
                movementCommand.Parameters.AddWithValue("@donewhen", today);
                movementCommand.Parameters.AddWithValue("@trancode", 2);
                movementCommand.Parameters.AddWithValue("@coid", BranchCompanyId);
                movementCommand.Parameters.AddWithValue("@branch", branchName);
                movementCommand.Parameters.AddWithValue("@details", commandMarker);
                movementCommand.Parameters.AddWithValue("@stockbal", currentBalance);
                AddStoredProcedureParameterIfSupported(movementCommand, increaseProcedureParameters, "@machinename", Environment.MachineName);
                AddStoredProcedureParameterIfSupported(movementCommand, increaseProcedureParameters, "@trantime", DateTime.Now.ToString("HH:mm", CultureInfo.InvariantCulture));
                await movementCommand.ExecuteNonQueryAsync();
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [STOCK TAKE] Quantum stock movement procedure completed for command {transfer.id}.");
            }

            if (isStockTake)
            {
                await RefreshStockBalanceFromMovementsAsync(connection, transaction, transfer.product_id, branchName);
            }

            var actualBalance = await GetProductStockBalanceAsync(connection, transaction, transfer.product_id, branchName);
            var balanceDelta = Math.Abs(actualBalance - expectedBalance);
            if (balanceDelta > 0.0001m)
            {
                throw new InvalidOperationException($"Movement procedure produced stock balance {actualBalance}, but expected {expectedBalance}; the command was rolled back.");
            }

            if (!isStockTake)
            {
                const string updateMovementSql = @"
                    ;WITH NewMovement AS (
                        SELECT TOP (1) *
                        FROM [dbo].[Movement]
                        WHERE InvoiceNum = @invoiceNum
                          AND ProductID = @productId
                          AND coid = @coid
                          AND UPPER(LTRIM(RTRIM(CAST(Branch AS nvarchar(100))))) = UPPER(LTRIM(RTRIM(@branch)))
                        ORDER BY EntryNo DESC
                    )
                    UPDATE NewMovement
                    SET OtherDetail = @commandMarker;";
                using var updateMovementCommand = new SqlCommand(updateMovementSql, connection, transaction);
                updateMovementCommand.CommandTimeout = BranchSqlCommandTimeoutSeconds;
                updateMovementCommand.Parameters.AddWithValue("@invoiceNum", invoiceNumber);
                updateMovementCommand.Parameters.AddWithValue("@productId", transfer.product_id);
                updateMovementCommand.Parameters.AddWithValue("@coid", BranchCompanyId);
                updateMovementCommand.Parameters.AddWithValue("@branch", branchName);
                updateMovementCommand.Parameters.AddWithValue("@commandMarker", commandMarker);
                if (await updateMovementCommand.ExecuteNonQueryAsync() == 0)
                {
                    throw new InvalidOperationException($"The movement row for command {transfer.id} could not be found after insertion.");
                }
            }

            await transaction.CommitAsync();
            return actualBalance;
        }
        catch
        {
            try
            {
                await transaction.RollbackAsync();
            }
            catch
            {
            }

            throw;
        }
    }

    private static async Task RefreshStockBalanceFromMovementsAsync(
        SqlConnection connection,
        SqlTransaction transaction,
        int productId,
        string branchName)
    {
        using var refreshBalanceCommand = new SqlCommand("SetQuickStockBalForOne", connection, transaction)
        {
            CommandType = CommandType.StoredProcedure,
            CommandTimeout = BranchSqlCommandTimeoutSeconds
        };
        refreshBalanceCommand.Parameters.AddWithValue("@coid", BranchCompanyId);
        refreshBalanceCommand.Parameters.AddWithValue("@branch", branchName);
        refreshBalanceCommand.Parameters.AddWithValue("@iswarehouse", 0);
        refreshBalanceCommand.Parameters.AddWithValue("@productid", productId);
        await refreshBalanceCommand.ExecuteNonQueryAsync();
    }

    private static async Task<decimal> GetLockedStockTableBalanceAsync(
        SqlConnection connection,
        SqlTransaction transaction,
        int productId,
        string branchName)
    {
        const string query = @"
            SELECT COALESCE(SUM(StockBal), 0)
            FROM [dbo].[ProductStockBalances] WITH (UPDLOCK, HOLDLOCK)
            WHERE ProductID = @productId
                AND coid = @coid
                AND branch = @branch;";
        using var command = new SqlCommand(query, connection, transaction) { CommandTimeout = BranchSqlCommandTimeoutSeconds };
        command.Parameters.AddWithValue("@productId", productId);
        command.Parameters.AddWithValue("@coid", BranchCompanyId);
        command.Parameters.AddWithValue("@branch", branchName);
        var value = await command.ExecuteScalarAsync();
        return value is null or DBNull ? 0m : Convert.ToDecimal(value, CultureInfo.InvariantCulture);
    }

    // What an adjustment queued before 1.49 wrongly put back, less what earlier fixes already took off.
    // Best: the number it set minus what the branch really had just before its line in Quantum
    // (the movement balance before that line plus the branch-minus-movement difference the website
    // saw when it was queued). Without that difference: the sales between the button press and the line.
    private async Task<decimal> GetSalesUndoneByAdjustmentAsync(
        SqlConnection connection,
        SqlTransaction transaction,
        StockTransfer transfer,
        string branchName)
    {
        var earlier = (transfer.repair_earlier ?? new List<string>()).Where(id => !string.IsNullOrWhiteSpace(id)).ToList();
        var earlierMarkers = earlier.Count == 0
            ? "NULL"
            : string.Join(", ", earlier.Select((_, index) => $"@earlier{index}"));
        var balanceQuery = $@"
            DECLARE @adjustmentEntry int = (
                SELECT TOP (1) EntryNo FROM [dbo].[Movement]
                WHERE OtherDetail = @marker AND ProductID = @productId AND coid = @coid
                  AND UPPER(LTRIM(RTRIM(CAST(Branch AS nvarchar(100))))) = UPPER(LTRIM(RTRIM(@branch)))
                ORDER BY EntryNo);
            SELECT
                @adjustmentEntry AS AdjustmentEntry,
                (SELECT COALESCE(SUM(CASE WHEN IsStockIn = 1 THEN COALESCE(Quantity, 0) ELSE -COALESCE(Quantity, 0) END), 0)
                    FROM [dbo].[Movement]
                    WHERE ProductID = @productId AND coid = @coid AND branch = @branch
                      AND TranCode <> 4 AND EntryNo < @adjustmentEntry) AS MovementBefore,
                (SELECT COALESCE(SUM(CASE WHEN IsStockIn = 1 THEN -COALESCE(Quantity, 0) ELSE COALESCE(Quantity, 0) END), 0)
                    FROM [dbo].[Movement]
                    WHERE ProductID = @productId AND coid = @coid AND branch = @branch
                      AND OtherDetail IN ({earlierMarkers})) AS AlreadyTakenOff;";
        decimal? movementBefore = null;
        var alreadyTakenOff = 0m;
        using (var balanceCommand = new SqlCommand(balanceQuery, connection, transaction) { CommandTimeout = BranchSqlCommandTimeoutSeconds })
        {
            balanceCommand.Parameters.AddWithValue("@marker", $"PV:{transfer.repair_of}");
            balanceCommand.Parameters.AddWithValue("@productId", transfer.product_id);
            balanceCommand.Parameters.AddWithValue("@coid", BranchCompanyId);
            balanceCommand.Parameters.AddWithValue("@branch", branchName);
            for (var index = 0; index < earlier.Count; index++)
            {
                balanceCommand.Parameters.AddWithValue($"@earlier{index}", $"PV:{earlier[index]}");
            }
            using var reader = await balanceCommand.ExecuteReaderAsync();
            if (await reader.ReadAsync())
            {
                if (reader["AdjustmentEntry"] is null or DBNull)
                {
                    AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [STOCK TAKE] Fix for {transfer.product_name}: earlier adjustment not found in Quantum; nothing taken off.");
                    return 0m;
                }
                movementBefore = Convert.ToDecimal(reader["MovementBefore"], CultureInfo.InvariantCulture);
                alreadyTakenOff = Convert.ToDecimal(reader["AlreadyTakenOff"], CultureInfo.InvariantCulture);
            }
        }

        if (movementBefore.HasValue
            && decimal.TryParse(transfer.repair_target, NumberStyles.Number, CultureInfo.InvariantCulture, out var adjustedTo)
            && decimal.TryParse(transfer.repair_drift, NumberStyles.Number, CultureInfo.InvariantCulture, out var drift))
        {
            var addedBack = adjustedTo - (movementBefore.Value + drift);
            var remaining = Math.Round(addedBack - alreadyTakenOff, 0, MidpointRounding.AwayFromZero);
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [STOCK TAKE] Fix for {transfer.product_name}: adjustment set {adjustedTo}, branch had {movementBefore.Value + drift}; added back {addedBack}, already taken off {alreadyTakenOff}.");
            return remaining;
        }

        var bySales = await GetSalesSinceAdjustmentPressAsync(connection, transaction, transfer, branchName);
        return Math.Round(bySales - alreadyTakenOff, 0, MidpointRounding.AwayFromZero);
    }

    private async Task<decimal> GetSalesSinceAdjustmentPressAsync(
        SqlConnection connection,
        SqlTransaction transaction,
        StockTransfer transfer,
        string branchName)
    {
        if (!DateTimeOffset.TryParse(transfer.repair_since, CultureInfo.InvariantCulture, DateTimeStyles.AssumeUniversal, out var since))
        {
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [STOCK TAKE] Fix for {transfer.product_name}: no adjustment time; nothing taken off.");
            return 0m;
        }
        var sinceLocal = since.ToLocalTime();
        var sinceStamp = long.Parse(sinceLocal.ToString("yyyyMMddHHmm", CultureInfo.InvariantCulture), CultureInfo.InvariantCulture);
        const string query = @"
            DECLARE @adjustmentEntry int = (
                SELECT TOP (1) EntryNo FROM [dbo].[Movement]
                WHERE OtherDetail = @marker AND ProductID = @productId AND coid = @coid
                  AND UPPER(LTRIM(RTRIM(CAST(Branch AS nvarchar(100))))) = UPPER(LTRIM(RTRIM(@branch)))
                ORDER BY EntryNo);
            IF @adjustmentEntry IS NULL
                SELECT CAST(NULL AS decimal(18, 5));
            ELSE
                SELECT COALESCE(SUM(CASE WHEN IsStockIn = 1 THEN -COALESCE(Quantity, 0) ELSE COALESCE(Quantity, 0) END), 0)
                FROM [dbo].[Movement]
                WHERE ProductID = @productId AND coid = @coid AND branch = @branch
                  AND TranCode <> 4
                  AND EntryNo < @adjustmentEntry
                  AND ISNULL(OtherDetail, '') NOT LIKE 'PV:STOCKTAKE%'
                  AND CAST(TranDate AS bigint) * 10000
                      + COALESCE(TRY_CAST(LEFT(REPLACE(ISNULL(TranTime, ''), ':', '') + '0000', 4) AS int), 0) >= @since;";
        using var command = new SqlCommand(query, connection, transaction) { CommandTimeout = BranchSqlCommandTimeoutSeconds };
        command.Parameters.AddWithValue("@marker", $"PV:{transfer.repair_of}");
        command.Parameters.AddWithValue("@productId", transfer.product_id);
        command.Parameters.AddWithValue("@coid", BranchCompanyId);
        command.Parameters.AddWithValue("@branch", branchName);
        command.Parameters.AddWithValue("@since", sinceStamp);
        var value = await command.ExecuteScalarAsync();
        if (value is null or DBNull)
        {
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [STOCK TAKE] Fix for {transfer.product_name}: earlier adjustment not found in Quantum; nothing taken off.");
            return 0m;
        }
        return Math.Round(Convert.ToDecimal(value, CultureInfo.InvariantCulture), 0, MidpointRounding.AwayFromZero);
    }

    private static async Task<decimal> GetProductStockBalanceAsync(
        SqlConnection connection,
        SqlTransaction transaction,
        int productId,
        string branchName)
    {
        const string query = @"
            SELECT COALESCE(SUM(StockBal), 0)
            FROM [dbo].[ProductStockBalances]
            WHERE ProductID = @productId
                AND coid = @coid
                AND branch = @branch;";
        using (var balanceCommand = new SqlCommand(query, connection, transaction)
        {
            CommandTimeout = BranchSqlCommandTimeoutSeconds
        })
        {
            balanceCommand.Parameters.AddWithValue("@productId", productId);
            balanceCommand.Parameters.AddWithValue("@coid", BranchCompanyId);
            balanceCommand.Parameters.AddWithValue("@branch", branchName);
            var balance = await balanceCommand.ExecuteScalarAsync();
            return balance is null or DBNull
                ? 0m
                : Convert.ToDecimal(balance, CultureInfo.InvariantCulture);
        }
    }

    private static async Task<int> GetStockMovementInvoiceNumberAsync(
        SqlConnection connection,
        SqlTransaction transaction,
        string transferId,
        string branchName,
        bool isStockTake)
    {
        var procedureName = isStockTake ? "GetNextStockTakeNumber" : "GetNewInvoiceNumber";
        using var command = new SqlCommand(procedureName, connection, transaction)
        {
            CommandType = CommandType.StoredProcedure,
            CommandTimeout = BranchSqlCommandTimeoutSeconds
        };

        if (isStockTake)
        {
            command.Parameters.AddWithValue("@coid", BranchCompanyId);
            command.Parameters.AddWithValue("@branch", branchName);
            command.Parameters.AddWithValue("@details", $"PV:{transferId}");
            command.Parameters.AddWithValue("@new_id", 0);
        }
        else
        {
            command.Parameters.AddWithValue("@desc", $"PV:{transferId}");
            command.Parameters.AddWithValue("@newinvoicenum", 0);
        }

        var invoiceNumber = await command.ExecuteScalarAsync();
        if (invoiceNumber is null or DBNull)
        {
            throw new InvalidOperationException($"Quantum did not allocate an invoice number for stock command {transferId}.");
        }

        return Convert.ToInt32(invoiceNumber, CultureInfo.InvariantCulture);
    }

    private async Task ApplyBranchPriceUpdateAsync(BranchPriceUpdate priceUpdate, HttpClient client, string branchName)
    {
        var success = false;
        var error = string.Empty;
        try
        {
            if (!decimal.TryParse(priceUpdate.selling_price, NumberStyles.Number, CultureInfo.InvariantCulture, out var sellingPrice) || sellingPrice < 0)
            {
                throw new InvalidOperationException($"Invalid selling price: {priceUpdate.selling_price}");
            }

            using var connection = new SqlConnection(_settings.BuildConnectionString());
            await connection.OpenAsync();
            await PosSql.PrepareAsync(connection);
            const string updateSql = @"
                UPDATE [dbo].[Products]
                SET SellingPrice = @sellingPrice
                WHERE ProductID = @productId;";
            using var command = new SqlCommand(updateSql, connection);
            command.Parameters.AddWithValue("@sellingPrice", sellingPrice);
            command.Parameters.AddWithValue("@productId", priceUpdate.product_id);
            var affected = await command.ExecuteNonQueryAsync();
            if (affected == 0)
            {
                throw new InvalidOperationException($"Product {priceUpdate.product_id} was not found in dbo.Products.");
            }

            success = true;
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] PRICE UPDATED: {priceUpdate.product_name} to {sellingPrice.ToString("0.00", CultureInfo.InvariantCulture)}");
        }
        catch (Exception ex)
        {
            error = ex.Message;
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] PRICE UPDATE FAILED: {error}");
        }

        var completion = new
        {
            branch = branchName,
            product_id = priceUpdate.product_id,
            success,
            error,
        };
        using var content = new StringContent(JsonSerializer.Serialize(completion), Encoding.UTF8, "application/json");
        var completionResponse = await client.PostAsync($"{_settings.GetApiBaseUrl()}/api/stock/prices/complete/", content);
        AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [PRICE] API acknowledgement for product {priceUpdate.product_id}: {(completionResponse.IsSuccessStatusCode ? "accepted" : completionResponse.StatusCode)}");
    }

    private async Task ApplyBranchProductCreationAsync(BranchProductCreation productCreation, HttpClient client, string branchName)
    {
        var success = false;
        var error = string.Empty;
        var actualProductId = productCreation.product_id;
        try
        {
            if (string.IsNullOrWhiteSpace(productCreation.product_name))
            {
                throw new InvalidOperationException("A product name is required.");
            }

            if (!decimal.TryParse(productCreation.selling_price, NumberStyles.Number, CultureInfo.InvariantCulture, out var sellingPrice) || sellingPrice < 0)
            {
                throw new InvalidOperationException($"Invalid selling price: {productCreation.selling_price}");
            }

            if (!decimal.TryParse(productCreation.tax_rate, NumberStyles.Number, CultureInfo.InvariantCulture, out var taxRate) || taxRate < 0 || taxRate > 100)
            {
                throw new InvalidOperationException($"Invalid tax rate: {productCreation.tax_rate}");
            }

            if (!decimal.TryParse(productCreation.initial_quantity, NumberStyles.Number, CultureInfo.InvariantCulture, out var initialQuantity) || initialQuantity < 0)
            {
                throw new InvalidOperationException($"Invalid opening quantity: {productCreation.initial_quantity}");
            }

            // Cost entered on the website (older servers send none: keep Quantum's default).
            decimal? costPrice = null;
            if (!string.IsNullOrWhiteSpace(productCreation.cost_price))
            {
                if (!decimal.TryParse(productCreation.cost_price, NumberStyles.Number, CultureInfo.InvariantCulture, out var parsedCost) || parsedCost < 0)
                {
                    throw new InvalidOperationException($"Invalid cost price: {productCreation.cost_price}");
                }
                costPrice = Math.Round(parsedCost, 2, MidpointRounding.AwayFromZero);
            }

            // A duplicate key means another sync (or another till on this database) added the
            // product between our check and our insert. Try again: the check then finds it and
            // reactivates it instead of inserting it a second time.
            for (var attempt = 1; ; attempt++)
            {
            actualProductId = productCreation.product_id;
            try
            {
            using var connection = new SqlConnection(_settings.BuildConnectionString());
            await connection.OpenAsync();
            await PosSql.PrepareAsync(connection);
            using var transaction = connection.BeginTransaction(System.Data.IsolationLevel.Serializable);
            try
            {
            // A request for an ID that already exists in Quantum is a restore of a product deleted
            // from the web (deletion only sets IsActive = 0); keep its ID so it is reactivated below.
            // Only genuinely new low IDs are moved into the web-created range.
            bool requestedProductExists;
            using (var requestedProductCommand = new SqlCommand(
                "SELECT COUNT(1) FROM [dbo].[Products] WITH (UPDLOCK, HOLDLOCK) WHERE ProductID = @productId;",
                connection,
                transaction)
            {
                CommandTimeout = BranchSqlCommandTimeoutSeconds
            })
            {
                requestedProductCommand.Parameters.AddWithValue("@productId", actualProductId);
                requestedProductExists = Convert.ToInt32(await requestedProductCommand.ExecuteScalarAsync(), CultureInfo.InvariantCulture) > 0;
            }

            if (actualProductId < 12100000 && !requestedProductExists)
            {
                const string nextProductIdSql = @"
                    SELECT CASE
                        WHEN ISNULL(MAX(ProductID), 0) < 12100000 THEN 12100000
                        ELSE MAX(ProductID) + 1
                    END
                    FROM [dbo].[Products] WITH (UPDLOCK, HOLDLOCK);";
                using var nextProductIdCommand = new SqlCommand(nextProductIdSql, connection, transaction)
                {
                    CommandTimeout = BranchSqlCommandTimeoutSeconds
                };
                actualProductId = Convert.ToInt32(await nextProductIdCommand.ExecuteScalarAsync(), CultureInfo.InvariantCulture);
            }

            const string existingProductSql = "SELECT ProductDesc, BarCode FROM [dbo].[Products] WITH (UPDLOCK, HOLDLOCK) WHERE ProductID = @productId;";
            string? existingProductName = null;
            string? existingBarcode = null;
            using (var existingProductCommand = new SqlCommand(existingProductSql, connection, transaction)
            {
                CommandTimeout = BranchSqlCommandTimeoutSeconds
            })
            {
                existingProductCommand.Parameters.AddWithValue("@productId", actualProductId);
                using var existingProductReader = await existingProductCommand.ExecuteReaderAsync();
                if (await existingProductReader.ReadAsync())
                {
                    existingProductName = Convert.ToString(existingProductReader["ProductDesc"], CultureInfo.InvariantCulture)?.Trim();
                    existingBarcode = Convert.ToString(existingProductReader["BarCode"], CultureInfo.InvariantCulture)?.Trim();
                }
            }

            var requestedProductName = productCreation.product_name.Trim();
            var requestedBarcode = productCreation.barcode?.Trim() ?? string.Empty;
            if (existingProductName is not null)
            {
                if (!string.Equals(existingProductName, requestedProductName, StringComparison.OrdinalIgnoreCase)
                    || (!string.IsNullOrEmpty(requestedBarcode) && !string.Equals(existingBarcode, requestedBarcode, StringComparison.Ordinal)))
                {
                    throw new InvalidOperationException($"Product ID {actualProductId} already belongs to '{existingProductName}' in dbo.Products; it does not match '{requestedProductName}'.");
                }

                const string reactivateProductSql = @"
                    UPDATE [dbo].[Products]
                    SET ProductDesc = @productName,
                        BarCode = @barcode,
                        SellingPrice = @sellingPrice,
                        TaxRate = @taxRate,
                        Cost = COALESCE(@costPrice, Cost),
                        IsActive = 1
                    WHERE ProductID = @productId;";
                using var reactivateCommand = new SqlCommand(reactivateProductSql, connection, transaction)
                {
                    CommandTimeout = BranchSqlCommandTimeoutSeconds
                };
                reactivateCommand.Parameters.AddWithValue("@productId", actualProductId);
                reactivateCommand.Parameters.AddWithValue("@productName", requestedProductName);
                reactivateCommand.Parameters.AddWithValue("@barcode", requestedBarcode);
                reactivateCommand.Parameters.AddWithValue("@sellingPrice", sellingPrice);
                reactivateCommand.Parameters.AddWithValue("@taxRate", taxRate);
                reactivateCommand.Parameters.Add("@costPrice", SqlDbType.Decimal).Value = costPrice.HasValue ? costPrice.Value : DBNull.Value;
                await reactivateCommand.ExecuteNonQueryAsync();
            }
            else
            {
                actualProductId = await InsertPosProductAsync(
                    connection,
                    transaction,
                    actualProductId,
                    requestedProductName,
                    (actualProductId + 1).ToString(CultureInfo.InvariantCulture),
                    requestedBarcode,
                    sellingPrice,
                    taxRate,
                    costPrice ?? 0m);
            }

            const string insertBalanceSql = @"
                IF NOT EXISTS (
                    SELECT 1 FROM [dbo].[ProductStockBalances]
                    WHERE ProductID = @productId AND branch = @branch
                )
                INSERT INTO [dbo].[ProductStockBalances]
                    (ProductID, StockBal, MvtEntryNo, coid, branch, batchnumber, expirydate)
                VALUES (
                    @productId,
                    @initialQuantity,
                    ISNULL((SELECT MAX(MvtEntryNo) FROM [dbo].[ProductStockBalances] WHERE ProductID = @productId), 0) + 1,
                    @coid,
                    @branch,
                    NULL,
                    NULL);";
            using var balanceCommand = new SqlCommand(insertBalanceSql, connection, transaction)
            {
                CommandTimeout = BranchSqlCommandTimeoutSeconds
            };
            balanceCommand.Parameters.AddWithValue("@productId", actualProductId);
            balanceCommand.Parameters.AddWithValue("@initialQuantity", initialQuantity);
            balanceCommand.Parameters.AddWithValue("@coid", BranchCompanyId);
            balanceCommand.Parameters.AddWithValue("@branch", branchName);
            await balanceCommand.ExecuteNonQueryAsync();
            transaction.Commit();
            }
            catch
            {
                try { transaction.Rollback(); } catch { }
                throw;
            }
            break;
            }
            catch (SqlException ex) when ((ex.Number == 2627 || ex.Number == 2601) && attempt < 3)
            {
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [PRODUCT] {productCreation.product_name} (Product {productCreation.product_id}) was added at the same time by another sync; checking again.");
            }
            }
            success = true;
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] ✓ PRODUCT CREATED: {productCreation.product_name} (Product {actualProductId})");
        }
        catch (Exception ex)
        {
            error = ex.Message;
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] PRODUCT CREATION FAILED for {productCreation.product_name} (Product {productCreation.product_id}): {error}");
        }

        var completion = new
        {
            branch = branchName,
            product_id = productCreation.product_id,
            actual_product_id = actualProductId,
            success,
            error,
        };
        using var content = new StringContent(JsonSerializer.Serialize(completion), Encoding.UTF8, "application/json");
        var completionResponse = await client.PostAsync($"{_settings.GetApiBaseUrl()}/api/products/create/complete/", content);
        AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [PRODUCT] API acknowledgement: {(completionResponse.IsSuccessStatusCode ? "accepted" : completionResponse.StatusCode)}");
    }

    private async Task ApplyBranchProductDeletionAsync(BranchProductDeletion productDeletion, HttpClient client, string branchName)
    {
        var success = false;
        var error = string.Empty;

        try
        {
            using var connection = new SqlConnection(_settings.BuildConnectionString());
            await connection.OpenAsync();
            await PosSql.PrepareAsync(connection);
            const string deactivateSql = "UPDATE [dbo].[Products] SET IsActive = 0 WHERE ProductID = @productId;";
            using var command = new SqlCommand(deactivateSql, connection);
            command.Parameters.AddWithValue("@productId", productDeletion.product_id);
            var affectedRows = await command.ExecuteNonQueryAsync();
            if (affectedRows == 0)
            {
                throw new InvalidOperationException($"Product {productDeletion.product_id} was not found in dbo.Products.");
            }

            success = true;
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] ✓ PRODUCT DEACTIVATED: {productDeletion.product_name} (Product {productDeletion.product_id}) at {branchName}; sales history retained.");
        }
        catch (Exception ex)
        {
            error = ex.Message;
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] ✗ PRODUCT DELETION FAILED: {productDeletion.product_name} | {error}");
        }

        var completion = new
        {
            request_id = productDeletion.request_id,
            branch = branchName,
            success,
            error,
        };
        using var content = new StringContent(JsonSerializer.Serialize(completion), Encoding.UTF8, "application/json");
        var response = await client.PostAsync($"{_settings.GetApiBaseUrl()}/api/products/delete/complete/", content);
        AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [PRODUCT] Deletion acknowledgement: {(response.IsSuccessStatusCode ? "accepted" : response.StatusCode)}");
    }

    private async Task<int> DeleteLocalInvoiceAsync(string invoiceNum, string branchName, int productId = 0)
    {
        if (string.IsNullOrWhiteSpace(invoiceNum))
        {
            return 0;
        }

        try
        {
            using var connection = new SqlConnection(_settings.BuildConnectionString());
            await connection.OpenAsync();
            await PosSql.PrepareAsync(connection);

            int totalDeletedRows = 0;

            // Strategy 1: Try exact match with string comparison (for nvarchar/string InvoiceNum)
            var deleteSql1 = @"
                DELETE FROM [dbo].[Movement]
                WHERE InvoiceNum = @invoiceNum
                  AND Branch = @branchName";
            
            if (productId > 0)
            {
                deleteSql1 += " AND ProductID = @productId";
            }
            deleteSql1 += ";";

            using (var command = new SqlCommand(deleteSql1, connection))
            {
                command.Parameters.AddWithValue("@invoiceNum", invoiceNum);
                command.Parameters.AddWithValue("@branchName", branchName);
                if (productId > 0)
                {
                    command.Parameters.AddWithValue("@productId", productId);
                }
                
                var result = await command.ExecuteNonQueryAsync();
                totalDeletedRows += result;
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] DEBUG: Strategy 1 (string match) deleted {result} row(s)");
            }

            // Strategy 2: If nothing deleted and InvoiceNum is numeric, try as INT
            if (totalDeletedRows == 0 && int.TryParse(invoiceNum, out var invoiceInt))
            {
                var deleteSql2 = @"
                    DELETE FROM [dbo].[Movement]
                    WHERE CAST(InvoiceNum AS nvarchar(50)) = @invoiceNum
                      AND CAST(Branch AS nvarchar(100)) = @branchName";
                
                if (productId > 0)
                {
                    deleteSql2 += " AND ProductID = @productId";
                }
                deleteSql2 += ";";

                using (var command = new SqlCommand(deleteSql2, connection))
                {
                    command.Parameters.AddWithValue("@invoiceNum", invoiceNum);
                    command.Parameters.AddWithValue("@branchName", branchName);
                    if (productId > 0)
                    {
                        command.Parameters.AddWithValue("@productId", productId);
                    }
                    
                    var result = await command.ExecuteNonQueryAsync();
                    totalDeletedRows += result;
                    AddSyncLog($"[{DateTime.Now:HH:mm:ss}] DEBUG: Strategy 2 (CAST match) deleted {result} row(s)");
                }
            }

            // Strategy 3: If still nothing, try case-insensitive branch match
            if (totalDeletedRows == 0)
            {
                var deleteSql3 = @"
                    DELETE FROM [dbo].[Movement]
                    WHERE (InvoiceNum = @invoiceNum OR CAST(InvoiceNum AS nvarchar(50)) = @invoiceNum)
                      AND UPPER(CAST(Branch AS nvarchar(100))) = UPPER(@branchName)";
                
                if (productId > 0)
                {
                    deleteSql3 += " AND ProductID = @productId";
                }
                deleteSql3 += ";";

                using (var command = new SqlCommand(deleteSql3, connection))
                {
                    command.Parameters.AddWithValue("@invoiceNum", invoiceNum);
                    command.Parameters.AddWithValue("@branchName", branchName);
                    if (productId > 0)
                    {
                        command.Parameters.AddWithValue("@productId", productId);
                    }
                    
                    var result = await command.ExecuteNonQueryAsync();
                    totalDeletedRows += result;
                    AddSyncLog($"[{DateTime.Now:HH:mm:ss}] DEBUG: Strategy 3 (case-insensitive) deleted {result} row(s)");
                }
            }

            if (totalDeletedRows == 0)
            {
                // Log available data for debugging
                var checkSql = @"
                    SELECT TOP 5 InvoiceNum, Branch, ProductID, EntryNo 
                    FROM [dbo].[Movement] 
                    WHERE UPPER(CAST(Branch AS nvarchar(100))) = UPPER(@branchName)
                    ORDER BY InvoiceNum DESC;";
                
                using (var checkCmd = new SqlCommand(checkSql, connection))
                {
                    checkCmd.Parameters.AddWithValue("@branchName", branchName);
                    using (var reader = await checkCmd.ExecuteReaderAsync())
                    {
                        if (reader.HasRows)
                        {
                            var samples = "Last invoices in DB: ";
                            while (await reader.ReadAsync())
                            {
                                samples += $"[{reader[0]}],";
                            }
                            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] DEBUG: {samples}");
                        }
                    }
                }
            }

            return totalDeletedRows;
        }
        catch (Exception ex)
        {
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] ✗ ERROR: Failed to delete invoice {invoiceNum}: {ex.Message}");
            return 0;
        }
    }

    private async Task ProcessInvoiceReprintAsync(InvoiceReprintRequest reprint, HttpClient client, string branchName)
    {
        var success = false;
        var error = string.Empty;
        try
        {
            using var connection = new SqlConnection(_settings.BuildConnectionString());
            await connection.OpenAsync();
            await PosSql.PrepareAsync(connection);
            (success, error) = await ReceiptPrinter.TryPrintInvoiceReprintAsync(
                _settings.PrinterName,
                _settings.BuildConnectionString(),
                reprint.invoice ?? string.Empty,
                branchName);
        }
        catch (Exception ex)
        {
            error = ex.Message;
        }

        var completion = new
        {
            request_id = reprint.request_id,
            branch = branchName,
            success,
            error,
        };
        using var content = new StringContent(JsonSerializer.Serialize(completion), Encoding.UTF8, "application/json");
        await client.PostAsync($"{_settings.GetApiBaseUrl()}/api/invoice-reprint/complete/", content);
        AddSyncLog(success
            ? $"[{DateTime.Now:HH:mm:ss}] ✓ INVOICE REPRINTED: {reprint.invoice}"
            : $"[{DateTime.Now:HH:mm:ss}] ✗ INVOICE REPRINT FAILED: {reprint.invoice} | {error}");
    }

    /// <summary>
    /// One day's sales per invoice, cashier and payment method. The printed end-of-day report and the
    /// cashier totals on the website both come from here, so they agree.
    /// </summary>
    private DataTable LoadCashierSales(string branchName, DateTime saleDate)
    {
        using var connection = new SqlConnection(_settings.BuildConnectionString());
        connection.Open();
        PosSql.Prepare(connection, readOnly: true);
        const string query = @"
                            WITH SaleLines AS (
                                SELECT
                                    m.TranDate,
                                    m.DateCancelled,
                                    CAST(m.InvoiceNum AS nvarchar(100)) AS InvoiceNumber,
                                    COALESCE(NULLIF(LTRIM(RTRIM(m.DoneBy)), ''), 'Unknown') AS Cashier,
                                    COALESCE(pm.PaymentMethodDesc, CONCAT('Method ', COALESCE(CAST(m.ReceiptDisplayPaymentMethod AS nvarchar(20)), '0'))) AS PaymentMethod,
                                    COALESCE(NULLIF(pm.Currency, ''), 'UNKNOWN') AS Currency,
                                    CAST((
                                        (
                                            (COALESCE(m.Quantity, 0) * COALESCE(m.SellingPrice, 0))
                                            - COALESCE(m.DiscountAmt, 0)
                                            - CASE WHEN ROW_NUMBER() OVER (PARTITION BY m.InvoiceNum ORDER BY m.ProductID, m.EntryNo) = 1
                                                   -- Quantum keeps the invoice discount in the paid currency.
                                                   THEN COALESCE(m.InvDiscount, 0)
                                                        / CASE WHEN COALESCE(m.ReceiptDisplayRate, 0) = 0 THEN 1 ELSE m.ReceiptDisplayRate END
                                                   ELSE 0 END
                                            + COALESCE(m.TaxAmt, 0)
                                        )
                                    ) AS decimal(28, 6)) AS SaleTotal
                                    ,CAST(COALESCE(m.TaxAmt, 0) AS decimal(28, 6)) AS TaxTotal
                                    ,CAST(CASE WHEN COALESCE(m.ReceiptDisplayRate, 0) = 0 THEN 1 ELSE m.ReceiptDisplayRate END AS decimal(28, 6)) AS Rate
                                FROM [dbo].[Movement] AS m
                                OUTER APPLY (
                                    SELECT TOP 1 PaymentMethodDesc, Currency
                                    FROM [dbo].[PaymentMethods]
                                    WHERE PaymentMethodID = m.ReceiptDisplayPaymentMethod
                                      AND (coid = m.coid OR coid IS NULL)
                                    ORDER BY CASE WHEN coid = m.coid THEN 0 ELSE 1 END
                                ) AS pm
                                WHERE m.TranDate = @reportDate
                                  -- 3 = sale, 4 = cancelled sale; stock takes and transfers are not receipts.
                                  AND m.TranCode IN (3, 4)
                                  AND UPPER(CAST(m.Branch AS nvarchar(100))) = UPPER(@branch)
                                  AND ISNULL(m.IsStockIn, 0) = 0
                            ),
                            Sales AS (
                                -- Sales made on the report day.
                                SELECT InvoiceNumber, Cashier, PaymentMethod, Currency, Rate,
                                    SaleTotal, TaxTotal, 0 AS IsReturn
                                FROM SaleLines
                                WHERE TranDate = @reportDate
                                UNION ALL
                                -- Credit notes (Quantum CancelSale) for sales made on the report day
                                -- are subtracted from the cashier and payment method of the original
                                -- sale, whenever the return was done: a return done the next day
                                -- still comes off this day's report (and not off the next day's).
                                SELECT InvoiceNumber, Cashier, PaymentMethod, Currency, Rate,
                                    -SaleTotal, -TaxTotal, 1 AS IsReturn
                                FROM SaleLines
                                WHERE ISNULL(DateCancelled, 0) <> 0
                            )
                                SELECT
                                InvoiceNumber,
                                Cashier,
                                PaymentMethod,
                                Currency,
                                Rate,
                                IsReturn,
                                COUNT(*) AS LineCount,
                                -- USD amounts; the report multiplies them by Rate to get what was
                                -- paid, so they are not rounded here.
                                CAST(SUM(SaleTotal) AS decimal(28, 6)) AS Total,
                                CAST(SUM(TaxTotal) AS decimal(28, 6)) AS TaxTotal
                                FROM Sales
                                    GROUP BY InvoiceNumber, Cashier, PaymentMethod, Currency, Rate, IsReturn
                                    ORDER BY Cashier, InvoiceNumber, PaymentMethod, Currency, Rate, IsReturn;";

        using var command = new SqlCommand(query, connection) { CommandTimeout = BranchSqlCommandTimeoutSeconds };
        command.Parameters.Add("@reportDate", SqlDbType.Int).Value = int.Parse(saleDate.ToString("yyyyMMdd", CultureInfo.InvariantCulture), CultureInfo.InvariantCulture);
        command.Parameters.AddWithValue("@branch", branchName);
        using var adapter = new SqlDataAdapter(command);
        var table = new DataTable();
        adapter.Fill(table);
        return table;
    }

    /// <summary>Every product line of the day's receipts, for Lora's Products sold page.</summary>
    private List<object> LoadSaleLines(string branchName, DateTime saleDate)
    {
        using var connection = new SqlConnection(_settings.BuildConnectionString());
        connection.Open();
        PosSql.Prepare(connection, readOnly: true);
        const string query = @"
            SELECT
                CAST(m.InvoiceNum AS nvarchar(100)) AS InvoiceNumber,
                COALESCE(NULLIF(LTRIM(RTRIM(m.DoneBy)), ''), 'Unknown') AS Cashier,
                COALESCE(LTRIM(RTRIM(m.TranTime)), '') AS SaleTime,
                m.ProductID,
                COALESCE(NULLIF(LTRIM(RTRIM(p.ProductDesc)), ''), NULLIF(LTRIM(RTRIM(m.TranDescription)), ''), '') AS ProductName,
                CAST(COALESCE(m.Quantity, 0) AS decimal(28, 3)) AS Quantity,
                CAST((
                    (COALESCE(m.Quantity, 0) * COALESCE(m.SellingPrice, 0))
                    - COALESCE(m.DiscountAmt, 0)
                    - CASE WHEN ROW_NUMBER() OVER (PARTITION BY m.InvoiceNum ORDER BY m.ProductID, m.EntryNo) = 1
                           THEN COALESCE(m.InvDiscount, 0)
                                / CASE WHEN COALESCE(m.ReceiptDisplayRate, 0) = 0 THEN 1 ELSE m.ReceiptDisplayRate END
                           ELSE 0 END
                    + COALESCE(m.TaxAmt, 0)
                ) AS decimal(28, 6)) AS LineTotal,
                CASE WHEN ISNULL(m.DateCancelled, 0) <> 0 THEN 1 ELSE 0 END AS Returned
            FROM [dbo].[Movement] AS m
            LEFT JOIN [dbo].[Products] AS p ON p.ProductID = m.ProductID
            WHERE m.TranDate = @reportDate
              AND m.TranCode IN (3, 4)
              AND UPPER(CAST(m.Branch AS nvarchar(100))) = UPPER(@branch)
              AND ISNULL(m.IsStockIn, 0) = 0
            ORDER BY m.InvoiceNum, m.EntryNo;";
        using var command = new SqlCommand(query, connection) { CommandTimeout = BranchSqlCommandTimeoutSeconds };
        command.Parameters.Add("@reportDate", SqlDbType.Int).Value = int.Parse(saleDate.ToString("yyyyMMdd", CultureInfo.InvariantCulture), CultureInfo.InvariantCulture);
        command.Parameters.AddWithValue("@branch", branchName);
        var lines = new List<object>();
        using var reader = command.ExecuteReader();
        while (reader.Read())
        {
            lines.Add(new
            {
                invoice = reader.GetString(0),
                cashier = reader.GetString(1),
                time = reader.GetString(2),
                product_id = reader.IsDBNull(3) ? 0 : reader.GetInt32(3),
                product_name = reader.GetString(4),
                quantity = reader.GetDecimal(5),
                total_usd = reader.GetDecimal(6),
                returned = reader.GetInt32(7) == 1,
            });
        }
        return lines;
    }

    /// <summary>
    /// Sends each day's end-of-day report figures to Lora when they changed, so the Sales reports page
    /// can show and print them for any day. Earlier days are checked at start-up and then hourly: a
    /// credit note comes off the day of the original sale, and this PC may have been off.
    /// </summary>
    private async Task PublishSalesDaysAsync(HttpClient client, string branchName)
    {
        if (string.IsNullOrWhiteSpace(_settings.BranchKey))
        {
            return;
        }

        try
        {
            var today = DateTime.Today;
            if (!string.Equals(_publishedSalesDaysBranch, branchName, StringComparison.OrdinalIgnoreCase))
            {
                _publishedSalesDays.Clear();
                _publishedSalesDaysBranch = branchName;
                _salesDaysHistoryCheckedAt = null;
            }

            var daysBack = 0;
            if (_salesDaysHistoryCheckedAt is null)
            {
                daysBack = SalesDaysStartupDays;
            }
            else if (_salesDaysHistoryCheckedAt.Value.Date != today || DateTime.Now - _salesDaysHistoryCheckedAt.Value >= TimeSpan.FromHours(1))
            {
                daysBack = SalesDaysHourlyDays;
            }

            if (daysBack == 0 && _salesDaysToRecheck.Count == 0)
            {
                var movementMark = await ReadMovementMarkAsync();
                if (!ScanIsDue(_salesTodayAt, _salesTodayMark, movementMark))
                {
                    return;
                }

                _salesTodayMark = movementMark;
            }

            _salesTodayAt = DateTime.Now;
            var saleDates = Enumerable.Range(0, daysBack + 1).Select(back => today.AddDays(-back)).ToList();
            if (daysBack > 0)
            {
                // Sales cancelled in the last week (at the till or from Lora), whatever day they were made on.
                foreach (var cancelledDay in await Task.Run(() => LoadRecentlyCancelledSaleDays(branchName, today.AddDays(-SalesDaysHourlyDays))))
                {
                    _salesDaysToRecheck.Add(cancelledDay);
                }
            }

            var recheck = _salesDaysToRecheck.ToList();
            saleDates.AddRange(recheck.Where(date => !saleDates.Contains(date)));
            var sentDays = 0;
            foreach (var saleDate in saleDates)
            {
                var summary = await Task.Run(() => ReceiptPrinter.BuildSalesDaySummary(LoadCashierSales(branchName, saleDate)));
                var lines = await Task.Run(() => LoadSaleLines(branchName, saleDate));
                var previouslySent = _publishedSalesDays.GetValueOrDefault(saleDate);
                var hadReturn = recheck.Contains(saleDate);
                if (summary.cashiers.Count == 0 && previouslySent is null && !hadReturn)
                {
                    // Nothing sold: never clear what Lora has because this database is empty.
                    continue;
                }

                var payload = JsonSerializer.Serialize(new
                {
                    branch = branchName,
                    sale_date = saleDate.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture),
                    summary.receipts,
                    summary.cashiers,
                    summary.cancelled,
                    lines,
                });
                if (payload == previouslySent)
                {
                    _salesDaysToRecheck.Remove(saleDate);
                    continue;
                }

                using var content = new StringContent(payload, Encoding.UTF8, "application/json");
                using var response = await client.PostAsync($"{_settings.GetApiBaseUrl()}/api/sales/day/", content);
                if (!response.IsSuccessStatusCode)
                {
                    AddSyncLog($"[{DateTime.Now:HH:mm:ss}] WARNING: [SALES] Sales report figures were not sent: {(int)response.StatusCode} {await response.Content.ReadAsStringAsync()}");
                    return;
                }

                _publishedSalesDays[saleDate] = payload;
                _salesDaysToRecheck.Remove(saleDate);
                sentDays++;
            }

            if (daysBack > 0)
            {
                _salesDaysHistoryCheckedAt = DateTime.Now;
                foreach (var oldDate in _publishedSalesDays.Keys.Where(date => date < today.AddDays(-SalesDaysStartupDays)).ToList())
                {
                    _publishedSalesDays.Remove(oldDate);
                }
            }

            if (sentDays > 0)
            {
                AddSyncLog($"[{DateTime.Now:HH:mm:ss}] [SALES] Sent sales report figures for {sentDays} day(s) for {branchName}.");
            }
        }
        catch (Exception ex)
        {
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] WARNING: [SALES] Sales report figures were not sent: {ex.Message}");
        }
    }

    /// <summary>
    /// Whether a heavy Movement scan should run now: when something new was entered at least
    /// two minutes after the last scan, and anyway every five minutes.
    /// </summary>
    private static bool ScanIsDue(DateTime? lastScanAt, long lastMark, long currentMark)
    {
        if (lastScanAt is null)
        {
            return true;
        }

        var sinceLast = DateTime.Now - lastScanAt.Value;
        return sinceLast >= FullScanEvery || (currentMark != lastMark && sinceLast >= ChangedScanEvery);
    }

    private async Task<long> ReadMovementMarkAsync()
    {
        using var connection = new SqlConnection(_settings.BuildConnectionString());
        await connection.OpenAsync();
        await PosSql.PrepareAsync(connection, readOnly: true);
        return await PosSql.ReadMovementMarkAsync(connection);
    }

    /// <summary>The days whose sales were cancelled (credit notes) on or after a date.</summary>
    private List<DateTime> LoadRecentlyCancelledSaleDays(string branchName, DateTime since)
    {
        using var connection = new SqlConnection(_settings.BuildConnectionString());
        connection.Open();
        PosSql.Prepare(connection, readOnly: true);
        const string query = @"
            SELECT DISTINCT m.TranDate
            FROM [dbo].[Movement] AS m
            WHERE ISNULL(m.DateCancelled, 0) >= @since
              AND m.TranCode IN (3, 4)
              AND UPPER(CAST(m.Branch AS nvarchar(100))) = UPPER(@branch);";
        using var command = new SqlCommand(query, connection) { CommandTimeout = BranchSqlCommandTimeoutSeconds };
        command.Parameters.Add("@since", SqlDbType.Int).Value = int.Parse(since.ToString("yyyyMMdd", CultureInfo.InvariantCulture), CultureInfo.InvariantCulture);
        command.Parameters.AddWithValue("@branch", branchName);
        var days = new List<DateTime>();
        using var reader = command.ExecuteReader();
        while (reader.Read())
        {
            if (!reader.IsDBNull(0)
                && DateTime.TryParseExact(Convert.ToString(reader[0], CultureInfo.InvariantCulture), "yyyyMMdd", CultureInfo.InvariantCulture, DateTimeStyles.None, out var day))
            {
                days.Add(day);
            }
        }

        return days;
    }

    /// <summary>
    /// Remembers the day an invoice was sold on, before a return changes it, so that day's sales
    /// report is sent to Lora again with the return taken off.
    /// </summary>
    private async Task MarkSaleDayForRecheckAsync(SqlConnection connection, string invoiceNum, string branchName)
    {
        try
        {
            using var command = new SqlCommand(@"
                SELECT TOP 1 TranDate FROM [dbo].[Movement]
                WHERE (InvoiceNum = @invoiceNum OR CAST(InvoiceNum AS nvarchar(50)) = @invoiceNum)
                  AND UPPER(CAST(Branch AS nvarchar(100))) = UPPER(@branchName)
                  AND TranDate IS NOT NULL;", connection);
            command.Parameters.AddWithValue("@invoiceNum", invoiceNum);
            command.Parameters.AddWithValue("@branchName", branchName);
            var value = await command.ExecuteScalarAsync();
            if (value is not null && value is not DBNull
                && DateTime.TryParseExact(Convert.ToString(value, CultureInfo.InvariantCulture), "yyyyMMdd", CultureInfo.InvariantCulture, DateTimeStyles.None, out var day))
            {
                _salesDaysToRecheck.Add(day);
            }
        }
        catch (Exception ex)
        {
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] WARNING: [SALES] Could not find the sale day of invoice {invoiceNum}: {ex.Message}");
        }
    }

    /// <summary>Prints sales reports that someone on the Lora website sent to this branch's printer.</summary>
    private async Task PrintSalesReportJobsAsync(HttpClient client, string branchName)
    {
        if (string.IsNullOrWhiteSpace(_settings.BranchKey))
        {
            return;
        }

        try
        {
            var apiBaseUrl = _settings.GetApiBaseUrl();
            using var response = await client.GetAsync($"{apiBaseUrl}/api/sales/reports/print/branch/?branch={Uri.EscapeDataString(branchName)}");
            if (!response.IsSuccessStatusCode)
            {
                return;
            }

            var payload = await response.Content.ReadFromJsonAsync<SalesReportPrintJobsResponse>();
            foreach (var job in payload?.jobs ?? new List<SalesReportPrintJob>())
            {
                var lines = (job.lines ?? new List<SalesReportPrintLine>())
                    .Select(line => new ReceiptPrinter.ReportLine(
                        line.text ?? string.Empty,
                        line.style switch
                        {
                            "title" => ReceiptPrinter.ReportLineStyle.Title,
                            "bold" => ReceiptPrinter.ReportLineStyle.Bold,
                            "rule" => ReceiptPrinter.ReportLineStyle.Rule,
                            _ => ReceiptPrinter.ReportLineStyle.Body,
                        },
                        Math.Clamp(line.indent, 0, 40)))
                    .ToList();
                var success = ReceiptPrinter.TryPrintReportLines(_settings.PrinterName, lines, out var error);
                AddSyncLog(success
                    ? $"[{DateTime.Now:HH:mm:ss}] ✓ SALES REPORT PRINTED from Lora: {job.title} (asked by {job.requested_by})"
                    : $"[{DateTime.Now:HH:mm:ss}] ✗ SALES REPORT FROM LORA NOT PRINTED: {error}");
                var completion = JsonSerializer.Serialize(new { branch = branchName, id = job.id, success, error });
                using var content = new StringContent(completion, Encoding.UTF8, "application/json");
                using var _ = await client.PostAsync($"{apiBaseUrl}/api/sales/reports/print/branch/complete/", content);
            }
        }
        catch (Exception ex)
        {
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] WARNING: [SALES] Sales report print check failed: {ex.Message}");
        }
    }

    private sealed class SalesReportPrintJobsResponse
    {
        public List<SalesReportPrintJob>? jobs { get; set; }
    }

    private sealed class SalesReportPrintJob
    {
        public string id { get; set; } = string.Empty;
        public string? title { get; set; }
        public string? requested_by { get; set; }
        public List<SalesReportPrintLine>? lines { get; set; }
    }

    private sealed class SalesReportPrintLine
    {
        public string? text { get; set; }
        public string? style { get; set; }
        public int indent { get; set; }
    }

    private async Task ProcessSalesReportAsync(SalesReportRequest report, HttpClient client, string branchName)
    {
        var success = false;
        var rowCount = 0;
        var error = string.Empty;

        try
        {
            if (!DateTime.TryParseExact(report.report_date, "yyyy-MM-dd", CultureInfo.InvariantCulture, DateTimeStyles.None, out var reportDate))
            {
                throw new InvalidOperationException($"Invalid report date: {report.report_date}");
            }

            var table = await Task.Run(() => LoadCashierSales(branchName, reportDate));
            rowCount = table.Rows.Count;

            success = ReceiptPrinter.TryPrintMovementReport(
                _settings.PrinterName,
                "END-OF-DAY SALES REPORT",
                table,
                branchName,
                reportDate,
                out error);

            AddSyncLog(success
                ? $"[{DateTime.Now:HH:mm:ss}] ✓ SALES REPORT PRINTED: {rowCount} row(s) for {branchName} on {reportDate:yyyy-MM-dd}"
                : $"[{DateTime.Now:HH:mm:ss}] ✗ SALES REPORT NOT PRINTED: {error}");
        }
        catch (Exception ex)
        {
            error = ex.Message;
            AddSyncLog($"[{DateTime.Now:HH:mm:ss}] ✗ SALES REPORT FAILED: {error}");
        }

        var completion = new
        {
            report_id = report.id,
            success,
            row_count = rowCount,
            error,
            branch = branchName,
            printed_by = Environment.MachineName
        };
        using var content = new StringContent(JsonSerializer.Serialize(completion), Encoding.UTF8, "application/json");
        await client.PostAsync($"{_settings.GetApiBaseUrl()}/api/sales-report/complete/", content);
    }

    private sealed class BranchSyncTriggerResponse
    {
        public string? status { get; set; }
        public string? service { get; set; }
        public string? branch_filter { get; set; }
        public List<DeletionTrigger>? pending_deletions { get; set; }
        public List<SalesReportRequest>? pending_reports { get; set; }
        public List<StockTransfer>? pending_transfers { get; set; }
        public List<BranchPriceUpdate>? pending_price_updates { get; set; }
        public List<BranchProductCreation>? pending_product_creations { get; set; }
        public List<BranchProductDeletion>? pending_product_deletions { get; set; }
        public List<InvoiceReprintRequest>? pending_invoice_reprints { get; set; }
        public int count { get; set; }
        public string? message { get; set; }
    }

    private sealed class PendingStockTransfersResponse
    {
        public List<StockTransfer>? pending_transfers { get; set; }
    }

    private sealed class DeletionTrigger
    {
        public string? id { get; set; }
        public string? branch { get; set; }
        public string? invoice { get; set; }
        public int? product_id { get; set; }
        public string? entry_no { get; set; }
        public decimal? quantity { get; set; }
        public int? coid { get; set; }
        public string? action { get; set; }
        public string? status { get; set; }
        public string? source { get; set; }
        public string? message { get; set; }
    }

    private sealed class SalesReportRequest
    {
        public string? id { get; set; }
        public string? branch { get; set; }
        public string? report_date { get; set; }
        public string? status { get; set; }
    }

    private sealed class StockTransfer
    {
        public string? id { get; set; }
        public string? branch { get; set; }
        public int product_id { get; set; }
        public string? product_name { get; set; }
        public string? quantity { get; set; }
        public string? target_quantity { get; set; }
        public string? status { get; set; }
        // Adjust-all command: apply the live Quantum balance instead of target_quantity.
        public bool live_balance { get; set; }
        // Fix command: take off what the earlier adjustment repair_of undid since repair_since.
        public string? repair_of { get; set; }
        public string? repair_since { get; set; }
        // The number the earlier adjustment set, the branch-minus-movement difference when it was
        // queued, and earlier fixes for it (already taken off).
        public string? repair_target { get; set; }
        public string? repair_drift { get; set; }
        public List<string>? repair_earlier { get; set; }
        // The correction worked out on the website and approved there: units to take off.
        public string? repair_amount { get; set; }
    }

    private sealed class BranchPriceUpdate
    {
        public string? branch { get; set; }
        public int product_id { get; set; }
        public string? product_name { get; set; }
        public string? selling_price { get; set; }
    }

    private sealed class InvoiceReprintRequest
    {
        public string? request_id { get; set; }
        public string? branch { get; set; }
        public string? invoice { get; set; }
    }

    private sealed class BranchProductCreation
    {
        public string? branch { get; set; }
        public int product_id { get; set; }
        public string? product_name { get; set; }
        public string? product_code { get; set; }
        public string? barcode { get; set; }
        public string? initial_quantity { get; set; }
        public string? selling_price { get; set; }
        public string? tax_rate { get; set; }
        public string? cost_price { get; set; }
    }

    private sealed class BranchProductDeletion
    {
        public int request_id { get; set; }
        public string? branch { get; set; }
        public int product_id { get; set; }
        public string? product_name { get; set; }
    }
}
