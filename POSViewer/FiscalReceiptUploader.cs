using System.Globalization;
using System.Net.Http.Json;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;

namespace POSViewer;

/// <summary>
/// Sends the receipts recorded by the LoraPOS fiscalisation app on this PC to Lora, for the
/// Tax reports page. Only reads the app's files, and only sends new or changed receipts.
/// </summary>
public sealed class FiscalReceiptUploader
{
    private const int BatchSize = 500;
    private static readonly JsonSerializerOptions JsonOptions = new() { PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower };
    private readonly string _statePath;
    private readonly string _dataFolder;

    public FiscalReceiptUploader(string statePath, string dataFolder = "")
    {
        _statePath = statePath;
        _dataFolder = string.IsNullOrWhiteSpace(dataFolder) ? FindDataFolder() : dataFolder.Trim();
    }

    /// <summary>Sends what Lora does not have yet and returns a short line for the log.</summary>
    public async Task<string> UploadAsync(HttpClient client, string apiBaseUrl, string branchName)
    {
        var data = await Task.Run(Read);
        if (data is null)
        {
            return $"No registered fiscalisation app found in {_dataFolder}.";
        }

        var url = $"{apiBaseUrl}/api/fiscal/receipts/";
        var owner = $"{apiBaseUrl}|{branchName.ToUpperInvariant()}|{data.Device.Id}";
        var state = LoadState();
        // Lora answers with its token for this device; a different one means it has none of our receipts.
        var token = await PostAsync(client, url, branchName, data.Device, []);
        if (state.Owner != owner || state.Token != token)
        {
            state = new UploadState { Owner = owner, Token = token };
        }

        var changed = data.Receipts.Where(entry => state.Sent.GetValueOrDefault(entry.Key) != entry.Value.Hash).ToList();
        foreach (var batch in changed.Chunk(BatchSize))
        {
            await PostAsync(client, url, branchName, data.Device, batch.Select(entry => entry.Value.Receipt).ToList());
            foreach (var entry in batch)
            {
                state.Sent[entry.Key] = entry.Value.Hash;
            }
            SaveState(state);
        }
        SaveState(state);
        return $"Sent {changed.Count} new or changed fiscal receipt(s) for device {data.Device.Id}; {data.Receipts.Count} on this PC.";
    }

    private static async Task<string> PostAsync(HttpClient client, string url, string branch, FiscalDevice device, List<FiscalReceipt> receipts)
    {
        using var content = new StringContent(JsonSerializer.Serialize(new { branch, device, receipts }, JsonOptions), Encoding.UTF8, "application/json");
        using var response = await client.PostAsync(url, content);
        UploadReply? reply = null;
        try
        {
            reply = await response.Content.ReadFromJsonAsync<UploadReply>(JsonOptions);
        }
        catch (Exception ex) when (ex is JsonException or NotSupportedException)
        {
            // Not a Lora reply; reported below by its status code.
        }
        if (!response.IsSuccessStatusCode || string.IsNullOrEmpty(reply?.SyncToken))
        {
            throw new InvalidOperationException(reply?.Message ?? $"Lora answered {(int)response.StatusCode}.");
        }
        return reply.SyncToken;
    }

    internal static string FindDataFolder()
    {
        var roaming = Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData);
        var current = Path.Combine(roaming, "LoraPOS", "LoraPOS");
        var older = Path.Combine(roaming, "com.example", "lora");
        return !File.Exists(Path.Combine(current, "shared_preferences.json")) && File.Exists(Path.Combine(older, "shared_preferences.json")) ? older : current;
    }

    private FiscalData? Read()
    {
        var settingsPath = Path.Combine(_dataFolder, "shared_preferences.json");
        if (!File.Exists(settingsPath))
        {
            return null;
        }

        using var settings = JsonDocument.Parse(ReadWithoutBlocking(settingsPath));
        var deviceId = Long(Get(settings.RootElement, "flutter.fdms_device_id"));
        if (deviceId <= 0)
        {
            return null;
        }

        var device = new FiscalDevice { Id = deviceId };
        if (Get(settings.RootElement, "flutter.fdms_config_json") is { ValueKind: JsonValueKind.String } configText)
        {
            using var config = JsonDocument.Parse(configText.GetString()!);
            device.TaxpayerName = Text(Get(config.RootElement, "taxPayerName"));
            device.TaxpayerTin = Text(Get(config.RootElement, "taxPayerTIN"));
            device.VatNumber = Text(Get(config.RootElement, "vatNumber"));
            device.SerialNo = Text(Get(config.RootElement, "deviceSerialNo"));
            device.BranchName = Text(Get(config.RootElement, "deviceBranchName"));
        }

        var receiptsPath = Path.Combine(_dataFolder, "transactions.json");
        byte[] json;
        if (File.Exists(receiptsPath))
        {
            json = ReadWithoutBlocking(receiptsPath);
        }
        else
        {
            // Older app versions kept the receipts inside the settings file.
            var old = Text(Get(settings.RootElement, "flutter.fdms_transactions_json"));
            json = Encoding.UTF8.GetBytes(old.Length == 0 ? "[]" : old);
        }
        return new FiscalData(device, ParseReceipts(json, deviceId));
    }

    /// <summary>
    /// The app saves by swapping a new file in, and Windows refuses the swap while anyone has the
    /// old file open, even for shared reading. That would fail a receipt ZIMRA already accepted.
    /// Reading through a temporary second name (a hard link) leaves the real name free.
    /// </summary>
    internal static byte[] ReadWithoutBlocking(string path, string linkSuffix = ".lora-read")
    {
        var link = path + linkSuffix;
        File.Delete(link);
        if (!CreateHardLink(link, path, IntPtr.Zero))
        {
            throw new IOException($"Could not read {Path.GetFileName(path)} safely (Windows error {Marshal.GetLastWin32Error()}).");
        }
        try
        {
            using var stream = new FileStream(link, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete);
            var bytes = new byte[stream.Length];
            stream.ReadExactly(bytes);
            return bytes;
        }
        finally
        {
            File.Delete(link);
        }
    }

    [DllImport("kernel32.dll", EntryPoint = "CreateHardLinkW", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool CreateHardLink(string newName, string existingName, IntPtr security);

    /// <summary>Reads one receipt at a time, as the history can grow to many megabytes.</summary>
    private static Dictionary<string, (FiscalReceipt Receipt, string Hash)> ParseReceipts(byte[] json, long currentDevice)
    {
        var receipts = new Dictionary<string, (FiscalReceipt, string)>();
        var reader = new Utf8JsonReader(json);
        if (!reader.Read() || reader.TokenType != JsonTokenType.StartArray)
        {
            return receipts;
        }
        while (reader.Read() && reader.TokenType != JsonTokenType.EndArray)
        {
            using var item = JsonDocument.ParseValue(ref reader);
            var receipt = ToReceipt(item.RootElement, currentDevice);
            if (receipt is null)
            {
                continue;
            }
            var hash = Convert.ToHexString(SHA256.HashData(JsonSerializer.SerializeToUtf8Bytes(receipt, JsonOptions)), 0, 8);
            receipts.TryAdd($"{receipt.GlobalNo}|{receipt.Date}", (receipt, hash));
        }
        return receipts;
    }

    // Same fields and fallbacks as the app's own Tax Reports page (tax_reports_view.dart).
    private static FiscalReceipt? ToReceipt(JsonElement item, long currentDevice)
    {
        if (item.ValueKind != JsonValueKind.Object)
        {
            return null;
        }
        var device = Get(item, "deviceId");
        if (device is not null && Long(device) != currentDevice)
        {
            return null;
        }
        var receipt = Get(item, "receipt");
        var server = Get(item, "serverResponse");
        var date = Text(Get(item, "receiptDate") ?? Get(receipt, "receiptDate"));
        if (!DateTime.TryParse(date, CultureInfo.InvariantCulture, DateTimeStyles.RoundtripKind, out var when))
        {
            return null;
        }
        var day = Get(item, "fiscalDayNo");
        return new FiscalReceipt
        {
            DeviceUnknown = device is null,
            GlobalNo = Long(Get(item, "receiptGlobalNo") ?? Get(receipt, "receiptGlobalNo")),
            Date = when.ToString("yyyy-MM-ddTHH:mm:ss.ffffff", CultureInfo.InvariantCulture),
            InvoiceNo = Text(Get(item, "invoiceNo") ?? Get(receipt, "invoiceNo")),
            FiscalDayNo = day is null ? null : Long(day),
            ReceiptId = Long(Get(item, "receiptId")),
            Type = Text(Get(receipt, "receiptType")),
            Currency = Text(Get(receipt, "receiptCurrency")),
            Total = Number(Get(item, "receiptTotal") ?? Get(receipt, "receiptTotal")),
            Taxes = Items(Get(receipt, "receiptTaxes")).Select(tax => new FiscalTax(
                Text(Get(tax, "taxCode")), Number(Get(tax, "taxPercent")), Number(Get(tax, "taxAmount")), Number(Get(tax, "salesAmountWithTax")))).ToList(),
            Payments = Items(Get(receipt, "receiptPayments")).Select(payment => new FiscalPayment(
                Text(Get(payment, "moneyTypeCode")), Number(Get(payment, "paymentAmount")))).ToList(),
            Errors = Items(Get(server, "validationErrors")).Select(error => new FiscalError(
                Text(Get(error, "validationErrorCode")), Text(Get(error, "validationErrorColor")), Text(Get(error, "validationErrorDescription")))).ToList(),
            Pending = Get(item, "pending") is { ValueKind: JsonValueKind.True } || Get(server, "pending") is { ValueKind: JsonValueKind.True }
        };
    }

    private static JsonElement? Get(JsonElement? parent, string name) =>
        parent is { ValueKind: JsonValueKind.Object } element && element.TryGetProperty(name, out var value) && value.ValueKind != JsonValueKind.Null ? value : null;

    private static IEnumerable<JsonElement> Items(JsonElement? value) =>
        value is { ValueKind: JsonValueKind.Array } array ? array.EnumerateArray() : [];

    private static string Text(JsonElement? value) => value?.ToString() ?? string.Empty;

    private static long Long(JsonElement? value) =>
        long.TryParse(Text(value), NumberStyles.Integer, CultureInfo.InvariantCulture, out var number) ? number : 0;

    private static decimal Number(JsonElement? value) =>
        decimal.TryParse(Text(value), NumberStyles.Float, CultureInfo.InvariantCulture, out var number) ? number : 0m;

    private UploadState LoadState()
    {
        try
        {
            return JsonSerializer.Deserialize<UploadState>(File.ReadAllText(_statePath)) ?? new UploadState();
        }
        catch (Exception ex) when (ex is IOException or JsonException or UnauthorizedAccessException)
        {
            return new UploadState(); // everything is sent again, which Lora handles
        }
    }

    private void SaveState(UploadState state)
    {
        File.WriteAllText($"{_statePath}.tmp", JsonSerializer.Serialize(state));
        File.Move($"{_statePath}.tmp", _statePath, overwrite: true);
    }

    private sealed class UploadState
    {
        public string Owner { get; set; } = "";
        public string Token { get; set; } = "";
        public Dictionary<string, string> Sent { get; set; } = new();
    }

    private sealed record FiscalData(FiscalDevice Device, Dictionary<string, (FiscalReceipt Receipt, string Hash)> Receipts);
    private sealed record UploadReply(string? Status, string? Message, string? SyncToken);
    private sealed record FiscalTax(string Code, decimal Percent, decimal Tax, decimal Sales);
    private sealed record FiscalPayment(string Method, decimal Amount);
    private sealed record FiscalError(string Code, string Color, string Description);

    private sealed class FiscalDevice
    {
        public long Id { get; set; }
        public string TaxpayerName { get; set; } = "";
        public string TaxpayerTin { get; set; } = "";
        public string VatNumber { get; set; } = "";
        public string SerialNo { get; set; } = "";
        public string BranchName { get; set; } = "";
    }

    private sealed class FiscalReceipt
    {
        public bool DeviceUnknown { get; set; }
        public long GlobalNo { get; set; }
        public string Date { get; set; } = "";
        public string InvoiceNo { get; set; } = "";
        public long? FiscalDayNo { get; set; }
        public long ReceiptId { get; set; }
        public string Type { get; set; } = "";
        public string Currency { get; set; } = "";
        public decimal Total { get; set; }
        public List<FiscalTax> Taxes { get; set; } = [];
        public List<FiscalPayment> Payments { get; set; } = [];
        public List<FiscalError> Errors { get; set; } = [];
        public bool Pending { get; set; }
    }
}
