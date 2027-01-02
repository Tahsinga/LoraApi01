using System.Data.SqlClient;
using System.Globalization;
using System.Net.Http.Json;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace POSViewer;

/// <summary>
/// Sends this branch's receipts, payments, shifts, stock and products to Lora for the Main PC.
/// It only reads the POS database, without locks. It works out a fingerprint per block, and Lora
/// answers with the blocks it does not have yet, so nothing has to be remembered on this PC.
/// </summary>
public sealed class BranchMirrorUploader(string connectionString)
{
    private static readonly TimeSpan FullCheckEvery = TimeSpan.FromMinutes(30);
    private const int MaxUploadBytes = 1_200_000;
    private const int MaxUploadBlocks = 40;
    private DateTimeOffset _lastFull = DateTimeOffset.MinValue;

    /// <summary>Sends what changed. Returns a line for the log, or nothing when Lora was up to date.</summary>
    public async Task<string?> RunAsync(HttpClient client, string apiBaseUrl, string branch)
    {
        using var connection = new SqlConnection(connectionString);
        await connection.OpenAsync();
        await PosSql.PrepareAsync(connection, readOnly: true);

        var full = DateTimeOffset.UtcNow - _lastFull >= FullCheckEvery;
        var sent = 0;
        // Lora asks for a limited number of blocks at a time; the first upload takes several rounds.
        for (var round = 0; round < 100; round++)
        {
            var columns = new Dictionary<string, List<MirrorColumn>>();
            var tables = new Dictionary<string, Dictionary<int, string>>();
            foreach (var table in MirrorTable.All)
            {
                columns[table.Name] = await MirrorReader.ColumnsAsync(connection, table.Name);
                tables[table.Name] = await FingerprintsAsync(connection, table, columns[table.Name], branch, full);
            }
            var reply = await PostAsync(client, $"{apiBaseUrl}/api/mirror/branch/", new { branch, tables, full });
            await SendAsync(client, apiBaseUrl, branch, connection, columns, reply.Needed);
            sent += reply.Needed.Count;
            if (reply.Needed.Count == 0)
            {
                break;
            }
        }
        if (full)
        {
            _lastFull = DateTimeOffset.UtcNow;
        }
        return sent > 0 ? $"Sent {sent} changed block(s) of receipts, payments, shifts and stock for the Main PC." : null;
    }

    private static string Where(MirrorTable table) =>
        table.BranchColumn is null ? "1 = 1" : $"[{table.BranchColumn}] = @branch";

    private static async Task<Dictionary<int, string>> FingerprintsAsync(
        SqlConnection connection, MirrorTable table, List<MirrorColumn> columns, string branch, bool full)
    {
        var found = new Dictionary<int, string>();
        if (columns.Count == 0)
        {
            return found; // an older POS database without this table
        }
        var where = Where(table);
        long from = 0;
        if (!full && !table.Spread && table.Hot != int.MaxValue)
        {
            using var newest = new SqlCommand($"SELECT MAX([{table.Key}]) FROM [dbo].[{table.Name}] WHERE {where};", connection) { CommandTimeout = 60 };
            newest.Parameters.AddWithValue("@branch", branch);
            if (await newest.ExecuteScalarAsync() is { } value and not DBNull)
            {
                from = Math.Max(0, Convert.ToInt64(value, CultureInfo.InvariantCulture) / table.BlockSize - table.Hot + 1) * table.BlockSize;
            }
        }
        await MirrorReader.ReadAsync(
            connection, table, columns, table.BlockOf($"[{table.Key}]"), $"{where} AND [{table.Key}] >= @from",
            parameters =>
            {
                parameters.AddWithValue("@branch", branch);
                parameters.AddWithValue("@from", from);
            },
            (number, block) =>
            {
                found[number] = MirrorBlock.Fingerprint(block.ToBytes());
                return Task.CompletedTask;
            });
        return found;
    }

    private static async Task SendAsync(
        HttpClient client, string apiBaseUrl, string branch, SqlConnection connection,
        Dictionary<string, List<MirrorColumn>> columns, List<BlockName> needed)
    {
        var waiting = new List<object>();
        var size = 0;
        async Task FlushAsync()
        {
            if (waiting.Count > 0)
            {
                await PostAsync(client, $"{apiBaseUrl}/api/mirror/branch/chunks/", new { branch, chunks = waiting });
                waiting.Clear();
                size = 0;
            }
        }

        foreach (var item in needed)
        {
            var table = MirrorTable.Find(item.Table);
            var range = table.Spread
                ? $"{table.BlockOf($"[{table.Key}]")} = @block"
                : $"[{table.Key}] >= CAST(@block AS bigint) * {table.BlockSize} AND [{table.Key}] < (CAST(@block AS bigint) + 1) * {table.BlockSize}";
            await MirrorReader.ReadAsync(
                connection, table, columns[table.Name], table.BlockOf($"[{table.Key}]"), $"{Where(table)} AND {range}",
                parameters =>
                {
                    parameters.AddWithValue("@branch", branch);
                    parameters.AddWithValue("@block", item.Bucket);
                },
                async (number, block) =>
                {
                    var bytes = block.ToBytes();
                    var data = Convert.ToBase64String(MirrorBlock.Pack(bytes));
                    if (size + data.Length > MaxUploadBytes || waiting.Count >= MaxUploadBlocks)
                    {
                        await FlushAsync();
                    }
                    waiting.Add(new { table = table.Name, bucket = number, hash = MirrorBlock.Fingerprint(bytes), data });
                    size += data.Length;
                });
        }
        await FlushAsync();
    }

    private static async Task<Reply> PostAsync(HttpClient client, string url, object body)
    {
        using var content = MirrorHttp.Body(body);
        using var response = await client.PostAsync(url, content);
        Reply? reply = null;
        try
        {
            reply = await response.Content.ReadFromJsonAsync<Reply>();
        }
        catch (Exception ex) when (ex is JsonException or NotSupportedException)
        {
            // Not a Lora reply; reported below by its status code.
        }
        if (!response.IsSuccessStatusCode || reply is null)
        {
            throw new InvalidOperationException(reply?.Message ?? $"Lora answered {(int)response.StatusCode}.");
        }
        return reply;
    }

    private sealed class Reply
    {
        [JsonPropertyName("message")] public string? Message { get; set; }
        [JsonPropertyName("needed")] public List<BlockName> Needed { get; set; } = [];
    }

    private sealed class BlockName
    {
        [JsonPropertyName("table")] public string Table { get; set; } = "";
        [JsonPropertyName("bucket")] public int Bucket { get; set; }
    }
}
