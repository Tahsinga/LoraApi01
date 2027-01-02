using System.Data.SqlClient;
using System.Text;
using System.Text.RegularExpressions;

namespace LoraMain;

/// <summary>
/// Makes the Main database with the same layout as a till database, plus a few "LoraMain" tables
/// that remember what was received. Only a database made here is ever written to.
/// </summary>
public static class MainDatabase
{
    private static readonly string[] RequiredTables =
        ["Products", "ProductBranchPrices", "ProductStockBalances", "Movement", "PaymentMethodsActual", "InvoiceNumbersSales", "CreditNoteNumbers", "ShiftDetail", "Branches"];

    /// <summary>True when the database exists and was made by Lora Main.</summary>
    public static async Task<bool> IsReadyAsync(SqlConnectionStringBuilder settings)
    {
        using var master = await OpenAsync(settings, "master");
        using var exists = new SqlCommand("SELECT DB_ID(@name);", master);
        exists.Parameters.AddWithValue("@name", settings.InitialCatalog);
        if (await exists.ExecuteScalarAsync() is null or DBNull)
        {
            return false;
        }
        using var database = await OpenAsync(settings, settings.InitialCatalog);
        using var marker = new SqlCommand("SELECT OBJECT_ID(N'[dbo].[LoraMainInfo]', N'U');", database);
        if (await marker.ExecuteScalarAsync() is null or DBNull)
        {
            // It could be a real till database: copying into it would destroy its sales.
            throw new InvalidOperationException(
                $"The database {settings.InitialCatalog} already exists and was not made by Lora Main, so it was left alone. Type another database name.");
        }
        return true;
    }

    public static async Task CreateAsync(SqlConnectionStringBuilder settings, string layoutPath, Action<string> log)
    {
        if (!File.Exists(layoutPath))
        {
            throw new FileNotFoundException("The POS layout file is missing. Install Lora Main again.", layoutPath);
        }
        var name = settings.InitialCatalog;
        if (!Regex.IsMatch(name, "^[A-Za-z][A-Za-z0-9_]{0,60}$"))
        {
            throw new InvalidOperationException("Use only letters, numbers and _ in the database name.");
        }
        using var master = await OpenAsync(settings, "master");
        await RunAsync(master, $"CREATE DATABASE [{name}];");
        try
        {
            await RunAsync(master, $"ALTER DATABASE [{name}] SET RECOVERY SIMPLE; ALTER DATABASE [{name}] SET READ_COMMITTED_SNAPSHOT ON;");
            using var database = await OpenAsync(settings, name);
            log($"Creating {name} with the till layout...");
            var waiting = Batches(await File.ReadAllTextAsync(layoutPath, Encoding.UTF8));
            // Procedures and views can use each other, so what fails is tried again after the rest.
            for (var pass = 0; pass < 4 && waiting.Count > 0; pass++)
            {
                var failed = new List<string>();
                foreach (var batch in waiting)
                {
                    try
                    {
                        await RunAsync(database, batch);
                    }
                    catch (SqlException)
                    {
                        failed.Add(batch);
                    }
                }
                if (failed.Count == waiting.Count)
                {
                    break;
                }
                waiting = failed;
            }
            foreach (var table in RequiredTables)
            {
                using var check = new SqlCommand("SELECT OBJECT_ID(@table, N'U');", database);
                check.Parameters.AddWithValue("@table", $"[dbo].[{table}]");
                if (await check.ExecuteScalarAsync() is null or DBNull)
                {
                    throw new InvalidOperationException($"The table {table} could not be made.");
                }
            }
            if (waiting.Count > 0)
            {
                log($"{waiting.Count} part(s) of the till layout were skipped; this SQL Server does not accept them.");
            }
            await RunAsync(database, StateTables);
        }
        catch
        {
            // Half a database would only confuse the next try. It was made a moment ago, so nothing is lost.
            SqlConnection.ClearAllPools();
            await RunAsync(master, $"ALTER DATABASE [{name}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; DROP DATABASE [{name}];");
            throw;
        }
        log($"{name} is ready.");
    }

    private const string StateTables = @"
        CREATE TABLE [dbo].[LoraMainBranches](
            Slot int IDENTITY(1,1) NOT NULL PRIMARY KEY,
            Branch nvarchar(255) NOT NULL UNIQUE,
            OwnProducts bit NOT NULL DEFAULT 0,
            Version bigint NOT NULL DEFAULT -1,
            Complete bit NOT NULL DEFAULT 0,
            LastSeen nvarchar(40) NULL,
            LastReceived datetime2 NULL);
        CREATE TABLE [dbo].[LoraMainBlocks](
            Slot int NOT NULL, TableName varchar(60) NOT NULL, Block int NOT NULL,
            SourceHash char(64) NOT NULL, MainHash char(64) NOT NULL, RowsCount int NOT NULL,
            PRIMARY KEY (Slot, TableName, Block));
        CREATE TABLE [dbo].[LoraMainProducts](
            Slot int NOT NULL, ProductID int NOT NULL, Block int NOT NULL, Data nvarchar(max) NOT NULL,
            PRIMARY KEY (Slot, ProductID));
        CREATE TABLE [dbo].[LoraMainProductNumbers](
            Slot int NOT NULL, ProductID int NOT NULL, MainProductID int NOT NULL UNIQUE,
            PRIMARY KEY (Slot, ProductID));
        CREATE INDEX IX_LoraMain_Payments ON [dbo].[PaymentMethodsActual](branch, InvoiceNumber);
        CREATE INDEX IX_LoraMain_Invoices ON [dbo].[Movement](branch, InvoiceNum);
        CREATE INDEX IX_LoraMain_Days ON [dbo].[Movement](branch, TranDate) INCLUDE (TranCode, ProductID, Quantity);
        CREATE INDEX IX_LoraMain_Stock ON [dbo].[ProductStockBalances](branch, ProductID) INCLUDE (StockBal);
        CREATE TABLE [dbo].[LoraMainInfo](Created datetime2 NOT NULL DEFAULT SYSDATETIME(), Note nvarchar(200) NOT NULL);
        INSERT INTO [dbo].[LoraMainInfo](Note) VALUES (N'Exact copy of the branches, kept by Lora Main. Changes made here are put back.');";

    internal static List<string> Batches(string script) =>
        Regex.Split(script, @"^\s*GO\s*$", RegexOptions.Multiline | RegexOptions.IgnoreCase)
            .Select(batch => batch.Trim('\uFEFF', '\r', '\n', ' ')).Where(batch => batch.Length > 0).ToList();

    internal static async Task<SqlConnection> OpenAsync(SqlConnectionStringBuilder settings, string database)
    {
        var connection = new SqlConnection(new SqlConnectionStringBuilder(settings.ConnectionString) { InitialCatalog = database }.ConnectionString);
        try
        {
            await connection.OpenAsync();
            return connection;
        }
        catch
        {
            connection.Dispose();
            throw;
        }
    }

    internal static async Task RunAsync(SqlConnection connection, string sql, SqlTransaction? transaction = null, params (string Name, object? Value)[] values)
    {
        using var command = new SqlCommand(sql, connection, transaction) { CommandTimeout = 300 };
        foreach (var (name, value) in values)
        {
            command.Parameters.AddWithValue(name, value ?? DBNull.Value);
        }
        await command.ExecuteNonQueryAsync();
    }
}
