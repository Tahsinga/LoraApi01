using System.Data;
using System.Data.SqlClient;
using System.Globalization;
using System.IO.Compression;
using System.Security.Cryptography;
using System.Text.Json;

namespace POSViewer;

/// <summary>
/// One POS table that is copied to the Main PC, cut into blocks by its number column.
/// Shared by POSViewer (branch) and Lora Main, so both cut and read the tables the same way.
/// </summary>
/// <param name="Spread">Blocks by remainder instead of by range, for tables whose numbers are far apart.</param>
/// <param name="Hot">How many of the newest blocks are checked every minute; the rest in the full check.</param>
/// <param name="Renumber">Numbers start at 1 at every branch, so Main adds the branch's own range to them.</param>
public sealed record MirrorTable(string Name, string Key, int BlockSize, string? BranchColumn, bool Spread, int Hot, bool Renumber)
{
    public static readonly MirrorTable[] All =
    [
        new("Products", "ProductID", 16, null, true, 16, false),
        new("Branches", "Coid", 1, "Branch", true, 1, false),
        new("ProductStockBalances", "Entryno", 200, "branch", false, int.MaxValue, true),
        new("ShiftDetail", "entryno", 500, "branch", false, 2, true),
        new("InvoiceNumbersSales", "SalesNo", 500, "branch", false, 6, false),
        new("CreditNoteNumbers", "EntryNo", 500, "branch", false, 2, true),
        new("PaymentMethodsActual", "EntryNo", 500, "branch", false, 6, true),
        new("Movement", "EntryNo", 500, "branch", false, 6, true),
    ];

    public static MirrorTable Find(string name) => All.First(table => table.Name == name);

    public string BlockOf(string keySql) => Spread ? $"(({keySql}) % {BlockSize})" : $"(({keySql}) / {BlockSize})";
}

public sealed record MirrorColumn(string Name, string Type, int MaxLength, int Scale, bool Nullable, bool Identity);

/// <summary>The rows of one block as text, and the fingerprint of that text.</summary>
public sealed class MirrorBlock
{
    public string[] Columns { get; set; } = [];
    public List<string?[]> Rows { get; set; } = [];

    private static readonly JsonSerializerOptions Json = new() { PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower };

    public byte[] ToBytes() => JsonSerializer.SerializeToUtf8Bytes(this, Json);

    public static string Fingerprint(byte[] bytes) => Convert.ToHexString(SHA256.HashData(bytes)).ToLowerInvariant();

    public static byte[] Pack(byte[] bytes)
    {
        using var output = new MemoryStream();
        using (var gzip = new GZipStream(output, CompressionLevel.Optimal))
        {
            gzip.Write(bytes);
        }
        return output.ToArray();
    }

    /// <summary>Opens a received block and refuses it when it is not exactly what the branch sent.</summary>
    public static MirrorBlock Unpack(byte[] packed, string expectedFingerprint)
    {
        using var gzip = new GZipStream(new MemoryStream(packed), CompressionMode.Decompress);
        using var content = new MemoryStream();
        gzip.CopyTo(content);
        var bytes = content.ToArray();
        if (Fingerprint(bytes) != expectedFingerprint)
        {
            throw new InvalidDataException("A received block was damaged on the way.");
        }
        return JsonSerializer.Deserialize<MirrorBlock>(bytes, Json) ?? throw new InvalidDataException("A received block was empty.");
    }
}

public static class MirrorHttp
{
    /// <summary>A JSON body with its length stated; web servers can read a body without one as empty.</summary>
    public static HttpContent Body(object value)
    {
        var content = new ByteArrayContent(JsonSerializer.SerializeToUtf8Bytes(value));
        content.Headers.ContentType = new System.Net.Http.Headers.MediaTypeHeaderValue("application/json");
        return content;
    }
}

public static class MirrorReader
{
    // Pictures (QR codes, product photos) stay at the branch: they are large and can be made again.
    private static readonly HashSet<string> SkippedTypes = new(StringComparer.OrdinalIgnoreCase)
    {
        "image", "binary", "varbinary", "timestamp", "rowversion", "sql_variant", "xml", "geography", "geometry", "hierarchyid",
    };

    /// <summary>The table's columns in a fixed order; empty when this database has no such table.</summary>
    public static async Task<List<MirrorColumn>> ColumnsAsync(SqlConnection connection, string table, SqlTransaction? transaction = null)
    {
        const string sql = @"
            SELECT c.name, TYPE_NAME(c.system_type_id), c.max_length, c.scale, c.is_nullable, c.is_identity
            FROM sys.columns AS c
            WHERE c.object_id = OBJECT_ID(@table) AND c.is_computed = 0;";
        using var command = new SqlCommand(sql, connection, transaction);
        command.Parameters.AddWithValue("@table", $"[dbo].[{table}]");
        var columns = new List<MirrorColumn>();
        using var reader = await command.ExecuteReaderAsync();
        while (await reader.ReadAsync())
        {
            var type = reader.GetString(1);
            if (!SkippedTypes.Contains(type))
            {
                var bytes = Convert.ToInt32(reader[2], CultureInfo.InvariantCulture);
                columns.Add(new MirrorColumn(
                    reader.GetString(0), type, type.StartsWith('n') && bytes > 0 && type != "numeric" ? bytes / 2 : bytes,
                    Convert.ToInt32(reader[3], CultureInfo.InvariantCulture), reader.GetBoolean(4), reader.GetBoolean(5)));
            }
        }
        return columns.OrderBy(column => column.Name.ToLowerInvariant(), StringComparer.Ordinal).ToList();
    }

    /// <summary>Reads rows in number order and hands over each block when it is complete.</summary>
    public static async Task ReadAsync(
        SqlConnection connection, MirrorTable table, IReadOnlyList<MirrorColumn> columns, string blockSql, string where,
        Action<SqlParameterCollection> addParameters, Func<int, MirrorBlock, Task> onBlock, SqlTransaction? transaction = null)
    {
        var names = string.Join(", ", columns.Select(column => $"[{column.Name}]"));
        using var command = new SqlCommand(
            $"SELECT {blockSql} AS lora_block, {names} FROM [dbo].[{table.Name}] WHERE {where} ORDER BY lora_block, [{table.Key}];",
            connection, transaction) { CommandTimeout = 120 };
        addParameters(command.Parameters);
        var header = columns.Select(column => column.Name.ToLowerInvariant()).ToArray();
        var number = 0;
        MirrorBlock? block = null;
        using (var reader = await command.ExecuteReaderAsync(CommandBehavior.SequentialAccess))
        {
            while (await reader.ReadAsync())
            {
                var rowBlock = Convert.ToInt32(reader.GetValue(0), CultureInfo.InvariantCulture);
                if (block is not null && rowBlock != number)
                {
                    await onBlock(number, block);
                    block = null;
                }
                number = rowBlock;
                block ??= new MirrorBlock { Columns = header };
                var row = new string?[columns.Count];
                for (var index = 0; index < row.Length; index++)
                {
                    row[index] = ToText(reader.GetValue(index + 1));
                }
                block.Rows.Add(row);
            }
        }
        if (block is not null)
        {
            await onBlock(number, block);
        }
    }

    /// <summary>One spelling for each value, whatever the PC's language settings are.</summary>
    public static string? ToText(object value) => value switch
    {
        DBNull => null,
        string text => text,
        bool flag => flag ? "1" : "0",
        decimal number => number.ToString("0.############################", CultureInfo.InvariantCulture),
        double number => number.ToString("R", CultureInfo.InvariantCulture),
        float number => number.ToString("R", CultureInfo.InvariantCulture),
        DateTime time => time.ToString("yyyy-MM-ddTHH:mm:ss.fffffff", CultureInfo.InvariantCulture),
        DateTimeOffset time => time.ToString("O", CultureInfo.InvariantCulture),
        _ => Convert.ToString(value, CultureInfo.InvariantCulture),
    };
}
