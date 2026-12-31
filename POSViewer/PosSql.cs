using System.Data.SqlClient;
using System.Globalization;

namespace POSViewer;

/// <summary>
/// Session settings for every POSViewer connection to the Quantum database, so the sync never
/// makes the till (sales, printing) wait:
/// - reports and snapshots read without shared locks, so Quantum can always write while they run;
/// - POSViewer gives up after 5 seconds instead of queueing behind Quantum while holding locks;
/// - if SQL Server finds a deadlock, POSViewer is the one stopped, never Quantum.
/// Changes POSViewer makes still use normal (read committed) locking.
/// </summary>
internal static class PosSql
{
    private const string ReadOnlySession =
        "SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED; SET LOCK_TIMEOUT 5000; SET DEADLOCK_PRIORITY LOW;";
    private const string WriteSession =
        "SET TRANSACTION ISOLATION LEVEL READ COMMITTED; SET LOCK_TIMEOUT 5000; SET DEADLOCK_PRIORITY LOW;";

    public static void Prepare(SqlConnection connection, bool readOnly = false)
    {
        using var command = new SqlCommand(readOnly ? ReadOnlySession : WriteSession, connection) { CommandTimeout = 5 };
        command.ExecuteNonQuery();
    }

    public static async Task PrepareAsync(SqlConnection connection, bool readOnly = false)
    {
        using var command = new SqlCommand(readOnly ? ReadOnlySession : WriteSession, connection) { CommandTimeout = 5 };
        await command.ExecuteNonQueryAsync();
    }

    /// <summary>
    /// The newest Movement entry number: a cheap way to see whether anything was sold or moved
    /// since the last check (it reads one row of the primary key).
    /// </summary>
    public static async Task<long> ReadMovementMarkAsync(SqlConnection connection)
    {
        using var command = new SqlCommand("SELECT ISNULL(MAX(EntryNo), 0) FROM [dbo].[Movement] WITH (NOLOCK);", connection) { CommandTimeout = 10 };
        return Convert.ToInt64(await command.ExecuteScalarAsync(), CultureInfo.InvariantCulture);
    }
}
