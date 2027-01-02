using System.Data;
using System.Data.SqlClient;
using System.Globalization;
using System.Net.Http.Json;
using System.Text.Json;
using System.Text.Json.Serialization;
using POSViewer;
using static LoraMain.MainDatabase;

namespace LoraMain;

public sealed record BranchLine(string Branch, bool Complete, string LastSeen, int Products, int StockLines, int Receipts, int Payments, int Shifts, int Movements);

/// <summary>
/// Keeps the Main database an exact copy of every branch. Information only ever comes in from the
/// branches: this program never sends products, prices or stock anywhere. Every block written here
/// is read back and its fingerprint kept, so a later change on Main is found and put back.
/// </summary>
public sealed class MainMirror(SqlConnectionStringBuilder settings, HttpClient client, string apiBaseUrl, Action<string> log)
{
    // POS numbers start at 1 at every branch. Each branch gets its own ten million on Main.
    public const int NumbersPerBranch = 10_000_000;
    private const int LastSlot = 213;
    private const int BlocksPerDownload = 25;
    private readonly Dictionary<string, List<MirrorColumn>> _columns = new();

    /// <summary>Brings in what changed at the branches. Returns how many blocks were received.</summary>
    public async Task<int> SyncAsync()
    {
        var overview = await GetAsync<Overview>($"{apiBaseUrl}/api/mirror/main/");
        using var connection = await OpenAsync(settings, settings.InitialCatalog);
        await LoadColumnsAsync(connection);
        var branches = await LoadBranchesAsync(connection);
        var productsChanged = false;
        foreach (var remote in overview.Branches)
        {
            var known = branches.FirstOrDefault(branch => Same(branch.Name, remote.Branch));
            if (known is null)
            {
                await RunAsync(connection, "INSERT INTO dbo.LoraMainBranches(Branch, OwnProducts) VALUES (@branch, @own);", null, ("@branch", remote.Branch), ("@own", remote.OwnProducts));
                productsChanged = true;
            }
            else if (known.Own != remote.OwnProducts)
            {
                await RunAsync(connection, "UPDATE dbo.LoraMainBranches SET OwnProducts = @own WHERE Slot = @slot;", null, ("@own", remote.OwnProducts), ("@slot", known.Slot));
                productsChanged = true;
            }
            await RunAsync(connection, "UPDATE dbo.LoraMainBranches SET Complete = @complete, LastSeen = @seen WHERE Branch = @branch;", null,
                ("@complete", remote.Complete), ("@seen", remote.LastSeenAt), ("@branch", remote.Branch));
        }
        branches = await LoadBranchesAsync(connection);
        if (branches.Any(branch => branch.Slot > LastSlot))
        {
            throw new InvalidOperationException($"Lora Main can hold {LastSlot} branches.");
        }

        var received = 0;
        var changed = new List<(Branch Branch, BlockList List)>();
        foreach (var remote in overview.Branches)
        {
            var branch = branches.First(item => Same(item.Name, remote.Branch));
            if (branch.Version == remote.Version)
            {
                continue;
            }
            var list = await GetAsync<BlockList>($"{apiBaseUrl}/api/mirror/main/?branch={Uri.EscapeDataString(remote.Branch)}");
            changed.Add((branch, list));
            // Products first: they decide the product numbers used by the stock and the receipts.
            var count = await ReceiveAsync(connection, branch, list, productsOnly: true);
            received += count;
            productsChanged |= count > 0;
        }
        if (productsChanged)
        {
            var renumbered = await MergeProductsAsync(connection, reportCorrections: false);
            foreach (var branch in branches.Where(branch => renumbered.Contains(branch.Slot) && changed.All(item => item.Branch.Slot != branch.Slot)))
            {
                changed.Add((branch, await GetAsync<BlockList>($"{apiBaseUrl}/api/mirror/main/?branch={Uri.EscapeDataString(branch.Name)}")));
            }
        }
        foreach (var (branch, list) in changed)
        {
            received += await ReceiveAsync(connection, branch, list, productsOnly: false);
            // Only now is this version fully here; after a failure the next run carries on.
            await RunAsync(connection, "UPDATE dbo.LoraMainBranches SET Version = @version, LastReceived = SYSDATETIME() WHERE Slot = @slot;", null,
                ("@version", list.Version), ("@slot", branch.Slot));
        }
        return received;
    }

    /// <summary>Compares everything on Main with what the branches sent and puts changes back. Returns how many were put back.</summary>
    public async Task<int> VerifyAsync()
    {
        using var connection = await OpenAsync(settings, settings.InitialCatalog);
        await LoadColumnsAsync(connection);
        var branches = await LoadBranchesAsync(connection);
        if (branches.Count == 0)
        {
            return 0;
        }
        var blocks = await LoadBlocksAsync(connection);
        var corrected = 0;
        foreach (var table in MirrorTable.All.Where(table => table.Name != "Products"))
        {
            var found = new Dictionary<(int Slot, int Block), string>();
            if (table.Renumber)
            {
                await MirrorReader.ReadAsync(connection, table, _columns[table.Name], MainBlock(table), "1 = 1", _ => { }, (number, block) =>
                {
                    // One number for branch and block: see MainBlock.
                    found[(number / BlocksPerBranch(table), number % BlocksPerBranch(table))] = MirrorBlock.Fingerprint(block.ToBytes());
                    return Task.CompletedTask;
                });
            }
            else
            {
                foreach (var branch in branches)
                {
                    await MirrorReader.ReadAsync(connection, table, _columns[table.Name], table.BlockOf($"[{table.Key}]"), $"[{table.BranchColumn}] = @branch",
                        parameters => parameters.AddWithValue("@branch", branch.Name), (number, block) =>
                        {
                            found[(branch.Slot, number)] = MirrorBlock.Fingerprint(block.ToBytes());
                            return Task.CompletedTask;
                        });
                }
                corrected += await DeleteUnknownBranchesAsync(connection, table);
            }

            // Rows somebody added on Main, outside every block a branch sent.
            foreach (var (slot, block) in found.Keys.Where(key => !blocks.ContainsKey((key.Slot, table.Name, key.Block))).ToList())
            {
                var branch = branches.FirstOrDefault(item => item.Slot == slot) ?? new Branch(slot, "", false, 0);
                await DeleteBlockAsync(connection, null, table, branch, block);
                log($"Corrected: {table.Name} had rows that no branch has. They were removed.");
                corrected++;
            }

            foreach (var branch in branches)
            {
                var wrong = blocks.Where(item => item.Key.Slot == branch.Slot && item.Key.Table == table.Name
                    && found.GetValueOrDefault((branch.Slot, item.Key.Block), "") != item.Value.Main && !(item.Value.Rows == 0 && !found.ContainsKey((branch.Slot, item.Key.Block))))
                    .Select(item => new BlockItem { Table = table.Name, Bucket = item.Key.Block }).ToList();
                if (wrong.Count == 0)
                {
                    continue;
                }
                foreach (var item in wrong)
                {
                    await ForgetBlockAsync(connection, branch.Slot, item);
                }
                await RunAsync(connection, "UPDATE dbo.LoraMainBranches SET Version = -1 WHERE Slot = @slot;", null, ("@slot", branch.Slot));
                await DownloadAsync(connection, branch, wrong);
                log($"Corrected: {table.Name} of {branch.Name} was changed on Main. {wrong.Count} block(s) put back to what the branch has.");
                corrected += wrong.Count;
            }
        }
        var before = _productCorrections;
        await MergeProductsAsync(connection, reportCorrections: true);
        return corrected + _productCorrections - before;
    }

    public async Task<List<BranchLine>> SummaryAsync()
    {
        using var connection = await OpenAsync(settings, settings.InitialCatalog);
        const string sql = @"
            SELECT b.Branch, b.Complete, ISNULL(b.LastSeen, N''),
                (SELECT COUNT(*) FROM dbo.LoraMainProducts AS p WHERE p.Slot = b.Slot),
                ISNULL(SUM(CASE WHEN k.TableName = 'ProductStockBalances' THEN k.RowsCount END), 0),
                ISNULL(SUM(CASE WHEN k.TableName = 'InvoiceNumbersSales' THEN k.RowsCount END), 0),
                ISNULL(SUM(CASE WHEN k.TableName = 'PaymentMethodsActual' THEN k.RowsCount END), 0),
                ISNULL(SUM(CASE WHEN k.TableName = 'ShiftDetail' THEN k.RowsCount END), 0),
                ISNULL(SUM(CASE WHEN k.TableName = 'Movement' THEN k.RowsCount END), 0)
            FROM dbo.LoraMainBranches AS b LEFT JOIN dbo.LoraMainBlocks AS k ON k.Slot = b.Slot
            GROUP BY b.Slot, b.Branch, b.Complete, b.LastSeen ORDER BY b.Branch;";
        using var command = new SqlCommand(sql, connection);
        using var reader = await command.ExecuteReaderAsync();
        var lines = new List<BranchLine>();
        while (await reader.ReadAsync())
        {
            lines.Add(new BranchLine(reader.GetString(0), reader.GetBoolean(1), reader.GetString(2), reader.GetInt32(3), reader.GetInt32(4),
                reader.GetInt32(5), reader.GetInt32(6), reader.GetInt32(7), reader.GetInt32(8)));
        }
        return lines;
    }

    // ------------------------------------------------------------ blocks

    private async Task<int> ReceiveAsync(SqlConnection connection, Branch branch, BlockList list, bool productsOnly)
    {
        bool Wanted(string table) => MirrorTable.All.Any(item => item.Name == table) && table == "Products" == productsOnly;
        var known = (await LoadBlocksAsync(connection)).Where(item => item.Key.Slot == branch.Slot && Wanted(item.Key.Table)).ToDictionary(item => (item.Key.Table, item.Key.Block), item => item.Value.Source);
        var current = list.Chunks.Where(item => Wanted(item.Table)).ToDictionary(item => (item.Table, item.Bucket), item => item.Hash);

        var removed = known.Keys.Where(key => !current.ContainsKey(key)).ToList();
        foreach (var (table, block) in removed)
        {
            if (table == "Products")
            {
                await RunAsync(connection, "DELETE FROM dbo.LoraMainProducts WHERE Slot = @slot AND Block = @block;", null, ("@slot", branch.Slot), ("@block", block));
            }
            else
            {
                await DeleteBlockAsync(connection, null, MirrorTable.Find(table), branch, block);
            }
            await RunAsync(connection, "DELETE FROM dbo.LoraMainBlocks WHERE Slot = @slot AND TableName = @table AND Block = @block;", null,
                ("@slot", branch.Slot), ("@table", table), ("@block", block));
        }

        var order = MirrorTable.All.Select((table, index) => (table.Name, index)).ToDictionary(item => item.Name, item => item.index);
        var needed = current.Where(item => known.GetValueOrDefault(item.Key) != item.Value)
            .Select(item => new BlockItem { Table = item.Key.Table, Bucket = item.Key.Bucket })
            .OrderBy(item => order[item.Table]).ThenBy(item => item.Bucket).ToList();
        if (needed.Count > 40)
        {
            log($"Receiving {needed.Count} block(s) from {branch.Name}...");
        }
        await DownloadAsync(connection, branch, needed);
        return needed.Count + removed.Count;
    }

    private async Task DownloadAsync(SqlConnection connection, Branch branch, List<BlockItem> blocks)
    {
        var numbers = await LoadNumbersAsync(connection);
        foreach (var batch in blocks.Chunk(BlocksPerDownload))
        {
            using var content = MirrorHttp.Body(new { branch = branch.Name, chunks = batch });
            using var response = await client.PostAsync($"{apiBaseUrl}/api/mirror/main/chunks/", content);
            var reply = await ReadAsync<Downloaded>(response);
            foreach (var chunk in reply.Chunks)
            {
                var block = MirrorBlock.Unpack(Convert.FromBase64String(chunk.Data), chunk.Hash);
                if (chunk.Table == "Products")
                {
                    await StoreProductsAsync(connection, branch, chunk, block);
                }
                else
                {
                    await WriteBlockAsync(connection, branch, chunk, block, numbers);
                }
            }
        }
    }

    private async Task WriteBlockAsync(SqlConnection connection, Branch branch, BlockItem chunk, MirrorBlock block, Dictionary<(int, int), int> numbers)
    {
        var table = MirrorTable.Find(chunk.Table);
        var rows = new List<Dictionary<string, string?>>();
        foreach (var source in block.Rows)
        {
            var row = new Dictionary<string, string?>();
            for (var index = 0; index < block.Columns.Length; index++)
            {
                row[block.Columns[index]] = source[index];
            }
            if (table.Renumber)
            {
                var key = long.Parse(row[table.Key.ToLowerInvariant()]!, CultureInfo.InvariantCulture);
                if (key is < 0 or >= NumbersPerBranch)
                {
                    throw new InvalidOperationException($"{table.Name} number {key} of {branch.Name} is too large for Main.");
                }
                row[table.Key.ToLowerInvariant()] = (key + (long)branch.Slot * NumbersPerBranch).ToString(CultureInfo.InvariantCulture);
            }
            if (row.TryGetValue("productid", out var product) && int.TryParse(product, NumberStyles.Integer, CultureInfo.InvariantCulture, out var productId)
                && numbers.TryGetValue((branch.Slot, productId), out var mainId))
            {
                row["productid"] = mainId.ToString(CultureInfo.InvariantCulture);
            }
            rows.Add(row);
        }

        using var transaction = connection.BeginTransaction();
        await DeleteBlockAsync(connection, transaction, table, branch, chunk.Bucket);
        await InsertAsync(connection, transaction, table.Name, rows);
        // Read back what was really saved: this is what a later check compares with.
        var fingerprint = MirrorBlock.Fingerprint([]);
        var saved = 0;
        var (where, parameters) = BlockRange(table, branch, chunk.Bucket);
        await MirrorReader.ReadAsync(connection, table, _columns[table.Name], table.Renumber ? MainBlock(table) : table.BlockOf($"[{table.Key}]"), where,
            collection => parameters.ForEach(item => collection.AddWithValue(item.Name, item.Value)), (_, found) =>
            {
                fingerprint = MirrorBlock.Fingerprint(found.ToBytes());
                saved = found.Rows.Count;
                return Task.CompletedTask;
            }, transaction);
        if (saved != rows.Count)
        {
            throw new InvalidOperationException($"{table.Name} block {chunk.Bucket} of {branch.Name}: {rows.Count} rows came in but {saved} were saved.");
        }
        await SaveBlockAsync(connection, transaction, branch.Slot, chunk, fingerprint, saved);
        transaction.Commit();
    }

    private async Task StoreProductsAsync(SqlConnection connection, Branch branch, BlockItem chunk, MirrorBlock block)
    {
        using var rows = new DataTable();
        rows.Columns.Add("Slot", typeof(int));
        rows.Columns.Add("ProductID", typeof(int));
        rows.Columns.Add("Block", typeof(int));
        rows.Columns.Add("Data", typeof(string));
        var key = Array.IndexOf(block.Columns, "productid");
        foreach (var row in block.Rows)
        {
            var values = block.Columns.Zip(row).ToDictionary(pair => pair.First, pair => pair.Second);
            rows.Rows.Add(branch.Slot, int.Parse(row[key]!, CultureInfo.InvariantCulture), chunk.Bucket, JsonSerializer.Serialize(values));
        }
        using var transaction = connection.BeginTransaction();
        await RunAsync(connection, "DELETE FROM dbo.LoraMainProducts WHERE Slot = @slot AND Block = @block;", transaction, ("@slot", branch.Slot), ("@block", chunk.Bucket));
        await BulkAsync(connection, transaction, "LoraMainProducts", rows);
        await SaveBlockAsync(connection, transaction, branch.Slot, chunk, chunk.Hash, block.Rows.Count);
        transaction.Commit();
    }

    private static int BlocksPerBranch(MirrorTable table) => NumbersPerBranch / table.BlockSize;

    // Branch numbers are whole multiples of the block size apart, so this counts blocks over all branches.
    private static string MainBlock(MirrorTable table) => $"([{table.Key}] / {table.BlockSize})";

    private static (string Where, List<(string Name, object Value)> Parameters) BlockRange(MirrorTable table, Branch branch, int block)
    {
        var from = (long)block * table.BlockSize + (table.Renumber ? (long)branch.Slot * NumbersPerBranch : 0);
        List<(string, object)> parameters = [("@from", from), ("@to", from + table.BlockSize), ("@block", block), ("@branch", branch.Name)];
        return table.Renumber ? ($"[{table.Key}] >= @from AND [{table.Key}] < @to", parameters)
            : table.Spread ? ($"[{table.BranchColumn}] = @branch AND {table.BlockOf($"[{table.Key}]")} = @block", parameters)
            : ($"[{table.BranchColumn}] = @branch AND [{table.Key}] >= @from AND [{table.Key}] < @to", parameters);
    }

    private static async Task DeleteBlockAsync(SqlConnection connection, SqlTransaction? transaction, MirrorTable table, Branch branch, int block)
    {
        var (where, parameters) = BlockRange(table, branch, block);
        await RunAsync(connection, $"DELETE FROM dbo.[{table.Name}] WHERE {where};", transaction, parameters.Select(item => (item.Name, (object?)item.Value)).ToArray());
    }

    private async Task<int> DeleteUnknownBranchesAsync(SqlConnection connection, MirrorTable table)
    {
        using var command = new SqlCommand(
            $"DELETE FROM dbo.[{table.Name}] WHERE [{table.BranchColumn}] IS NULL OR [{table.BranchColumn}] NOT IN (SELECT Branch COLLATE DATABASE_DEFAULT FROM dbo.LoraMainBranches);", connection) { CommandTimeout = 300 };
        var rows = await command.ExecuteNonQueryAsync();
        if (rows > 0)
        {
            log($"Corrected: {rows} row(s) in {table.Name} belonged to no branch. They were removed.");
        }
        return rows > 0 ? 1 : 0;
    }

    private static Task ForgetBlockAsync(SqlConnection connection, int slot, BlockItem block) =>
        RunAsync(connection, "UPDATE dbo.LoraMainBlocks SET SourceHash = '' WHERE Slot = @slot AND TableName = @table AND Block = @block;", null,
            ("@slot", slot), ("@table", block.Table), ("@block", block.Bucket));

    private static Task SaveBlockAsync(SqlConnection connection, SqlTransaction transaction, int slot, BlockItem block, string mainHash, int rows) =>
        RunAsync(connection, @"
            DELETE FROM dbo.LoraMainBlocks WHERE Slot = @slot AND TableName = @table AND Block = @block;
            INSERT INTO dbo.LoraMainBlocks(Slot, TableName, Block, SourceHash, MainHash, RowsCount) VALUES (@slot, @table, @block, @source, @main, @rows);", transaction,
            ("@slot", slot), ("@table", block.Table), ("@block", block.Bucket), ("@source", block.Hash), ("@main", mainHash), ("@rows", rows));

    // ------------------------------------------------------------ products

    private int _productCorrections;

    /// <summary>Works out the one product list and each branch's prices. Returns branches whose product numbers changed.</summary>
    private async Task<HashSet<int>> MergeProductsAsync(SqlConnection connection, bool reportCorrections)
    {
        var branches = await LoadBranchesAsync(connection);
        var own = branches.Where(branch => branch.Own).Select(branch => branch.Slot).ToHashSet();
        var names = branches.ToDictionary(branch => branch.Slot, branch => branch.Name);
        var products = new List<BranchProduct>();
        using (var command = new SqlCommand("SELECT Slot, ProductID, Data FROM dbo.LoraMainProducts;", connection) { CommandTimeout = 300 })
        using (var reader = await command.ExecuteReaderAsync())
        {
            while (await reader.ReadAsync())
            {
                products.Add(new BranchProduct(reader.GetInt32(0), reader.GetInt32(1), JsonSerializer.Deserialize<Dictionary<string, string?>>(reader.GetString(2))!));
            }
        }
        if (products.Count == 0)
        {
            return [];
        }

        var numbers = await LoadNumbersAsync(connection);
        var earlier = numbers.Keys.ToHashSet();
        var renumbered = ProductMerge.AssignNumbers(products, own, numbers);
        foreach (var (key, mainId) in numbers.Where(item => !earlier.Contains(item.Key)))
        {
            await RunAsync(connection, "INSERT INTO dbo.LoraMainProductNumbers(Slot, ProductID, MainProductID) VALUES (@slot, @product, @main);", null,
                ("@slot", key.Slot), ("@product", key.ProductId), ("@main", mainId));
        }
        foreach (var slot in renumbered)
        {
            // Stock and receipts already here used the old number: fetch them again.
            await RunAsync(connection, "UPDATE dbo.LoraMainBlocks SET SourceHash = '' WHERE Slot = @slot AND TableName IN ('Movement', 'ProductStockBalances'); UPDATE dbo.LoraMainBranches SET Version = -1 WHERE Slot = @slot;", null, ("@slot", slot));
        }

        var list = new List<Dictionary<string, string?>>();
        var codes = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        foreach (var merged in ProductMerge.Merge(products, own, numbers))
        {
            var row = new Dictionary<string, string?>(merged.Source.Values)
            {
                ["productid"] = merged.MainId.ToString(CultureInfo.InvariantCulture),
                ["isactive"] = merged.Active ? "1" : "0",
                ["differentpricesperbranch"] = "1",
            };
            if (int.TryParse(row.GetValueOrDefault("caseparentproductid"), out var parent) && numbers.TryGetValue((merged.Source.Slot, parent), out var mainParent))
            {
                row["caseparentproductid"] = mainParent.ToString(CultureInfo.InvariantCulture);
            }
            // The POS allows a product code once per company.
            var code = row.GetValueOrDefault("productcode") ?? "";
            if (!codes.Add($"{code.TrimEnd()}|{row.GetValueOrDefault("coid")}"))
            {
                row["productcode"] = $"M{merged.MainId}";
                codes.Add($"M{merged.MainId}|{row.GetValueOrDefault("coid")}");
            }
            list.Add(row);
        }
        foreach (var unit in list.Select(row => row.GetValueOrDefault("uom")).Where(unit => unit is not null).Distinct())
        {
            await RunAsync(connection, "IF NOT EXISTS (SELECT 1 FROM dbo.UOM WHERE UOM = @unit) INSERT INTO dbo.UOM(UOM) VALUES (@unit);", null, ("@unit", unit));
        }
        var corrections = await ReconcileAsync(connection, "Products", ["productid"], list);

        var prices = products.Select(product => new Dictionary<string, string?>
        {
            ["coid"] = product.Values.GetValueOrDefault("coid") ?? "0",
            ["productid"] = numbers.GetValueOrDefault((product.Slot, product.ProductId), product.ProductId).ToString(CultureInfo.InvariantCulture),
            ["branch"] = names.GetValueOrDefault(product.Slot, ""),
            ["sellingprice"] = product.Values.GetValueOrDefault("sellingprice"),
            ["wholesaleprice"] = product.Values.GetValueOrDefault("sellingpricewholesale"),
            ["wholesaleqty"] = product.Values.GetValueOrDefault("wholesaleqty"),
            ["specialprice"] = product.Values.GetValueOrDefault("specialprice"),
            ["cost"] = product.Values.GetValueOrDefault("cost"),
        }).ToList();
        corrections += await ReconcileAsync(connection, "ProductBranchPrices", ["coid", "productid", "branch"], prices);
        if (reportCorrections && corrections > 0)
        {
            _productCorrections += corrections;
            log($"Corrected: {corrections} product or price line(s) were changed on Main and put back to what the branches have.");
        }
        return renumbered;
    }

    /// <summary>Makes a table equal to the wanted rows, touching only rows that differ.</summary>
    private async Task<int> ReconcileAsync(SqlConnection connection, string table, string[] key, List<Dictionary<string, string?>> wanted)
    {
        var columns = _columns[table];
        string KeyOf(Dictionary<string, string?> row) => string.Join("|", key.Select(name => (row.GetValueOrDefault(name) ?? "").Trim().ToUpperInvariant()));
        string TextOf(Dictionary<string, string?> row) => string.Join("\u001f", columns.Select(column => Fit(column, row.GetValueOrDefault(column.Name.ToLowerInvariant())) ?? "\u0000"));

        var target = new Dictionary<string, Dictionary<string, string?>>();
        foreach (var row in wanted)
        {
            target[KeyOf(row)] = row;
        }
        var wrong = new List<Dictionary<string, string?>>();
        var same = new HashSet<string>();
        using (var command = new SqlCommand($"SELECT {string.Join(", ", columns.Select(column => $"[{column.Name}]"))} FROM dbo.[{table}];", connection) { CommandTimeout = 300 })
        using (var reader = await command.ExecuteReaderAsync())
        {
            while (await reader.ReadAsync())
            {
                var row = new Dictionary<string, string?>();
                for (var index = 0; index < columns.Count; index++)
                {
                    row[columns[index].Name.ToLowerInvariant()] = MirrorReader.ToText(reader.GetValue(index));
                }
                var name = KeyOf(row);
                if (target.TryGetValue(name, out var expected) && TextOf(expected) == TextOf(row))
                {
                    same.Add(name);
                }
                else
                {
                    wrong.Add(row);
                }
            }
        }
        var missing = target.Where(item => !same.Contains(item.Key)).Select(item => item.Value).ToList();
        if (wrong.Count == 0 && missing.Count == 0)
        {
            return 0;
        }
        using var transaction = connection.BeginTransaction();
        foreach (var row in wrong)
        {
            await RunAsync(connection, $"DELETE FROM dbo.[{table}] WHERE {string.Join(" AND ", key.Select((name, index) => $"[{name}] = @k{index}"))};", transaction,
                key.Select((name, index) => ($"@k{index}", (object?)row[name])).ToArray());
        }
        await InsertAsync(connection, transaction, table, missing);
        transaction.Commit();
        return Math.Max(wrong.Count, missing.Count);
    }

    // ------------------------------------------------------------ values

    private async Task InsertAsync(SqlConnection connection, SqlTransaction transaction, string table, List<Dictionary<string, string?>> rows)
    {
        if (rows.Count == 0)
        {
            return;
        }
        var columns = _columns[table];
        using var data = new DataTable();
        foreach (var column in columns)
        {
            data.Columns.Add(column.Name, TypeOf(column));
        }
        foreach (var row in rows)
        {
            data.Rows.Add(columns.Select(column => ToValue(column, Fit(column, row.GetValueOrDefault(column.Name.ToLowerInvariant())))).ToArray());
        }
        await BulkAsync(connection, transaction, table, data);
    }

    private static async Task BulkAsync(SqlConnection connection, SqlTransaction transaction, string table, DataTable data)
    {
        using var bulk = new SqlBulkCopy(connection, SqlBulkCopyOptions.KeepIdentity | SqlBulkCopyOptions.KeepNulls | SqlBulkCopyOptions.CheckConstraints, transaction)
        {
            DestinationTableName = $"[dbo].[{table}]",
            BulkCopyTimeout = 300,
        };
        foreach (DataColumn column in data.Columns)
        {
            bulk.ColumnMappings.Add(column.ColumnName, column.ColumnName);
        }
        await bulk.WriteToServerAsync(data);
    }

    private static Type TypeOf(MirrorColumn column) => column.Type switch
    {
        "bit" => typeof(bool),
        "tinyint" => typeof(byte),
        "smallint" => typeof(short),
        "int" => typeof(int),
        "bigint" => typeof(long),
        "decimal" or "numeric" or "money" or "smallmoney" => typeof(decimal),
        "float" => typeof(double),
        "real" => typeof(float),
        "date" or "datetime" or "datetime2" or "smalldatetime" => typeof(DateTime),
        "datetimeoffset" => typeof(DateTimeOffset),
        "time" => typeof(TimeSpan),
        "uniqueidentifier" => typeof(Guid),
        _ => typeof(string),
    };

    /// <summary>The value as this column can hold it, so a comparison does not see a difference that cannot be saved.</summary>
    private static string? Fit(MirrorColumn column, string? text)
    {
        var type = TypeOf(column);
        if (text is null)
        {
            // A column this branch's older POS does not have, but the layout insists on.
            return column.Nullable ? null : type == typeof(string) ? "" : type == typeof(DateTime) ? "1900-01-01T00:00:00.0000000" : type == typeof(Guid) ? Guid.Empty.ToString() : "0";
        }
        if (type == typeof(decimal))
        {
            return MirrorReader.ToText(Math.Round(decimal.Parse(text, NumberStyles.Float, CultureInfo.InvariantCulture), Math.Min(column.Scale, 28), MidpointRounding.AwayFromZero));
        }
        return type == typeof(string) && column.MaxLength > 0 && text.Length > column.MaxLength ? text[..column.MaxLength] : text;
    }

    private static object ToValue(MirrorColumn column, string? text)
    {
        if (text is null)
        {
            return DBNull.Value;
        }
        var type = TypeOf(column);
        return type == typeof(string) ? text
            : type == typeof(bool) ? text is "1" or "True"
            : type == typeof(DateTime) ? DateTime.Parse(text, CultureInfo.InvariantCulture, DateTimeStyles.RoundtripKind)
            : type == typeof(DateTimeOffset) ? DateTimeOffset.Parse(text, CultureInfo.InvariantCulture)
            : type == typeof(TimeSpan) ? TimeSpan.Parse(text, CultureInfo.InvariantCulture)
            : type == typeof(Guid) ? Guid.Parse(text)
            : Convert.ChangeType(text, type, CultureInfo.InvariantCulture);
    }

    // ------------------------------------------------------------ small things

    private async Task LoadColumnsAsync(SqlConnection connection)
    {
        foreach (var table in MirrorTable.All.Select(table => table.Name).Append("ProductBranchPrices"))
        {
            _columns[table] = await MirrorReader.ColumnsAsync(connection, table);
        }
    }

    private static bool Same(string left, string right) => string.Equals(left.Trim(), right.Trim(), StringComparison.OrdinalIgnoreCase);

    private static async Task<List<Branch>> LoadBranchesAsync(SqlConnection connection)
    {
        using var command = new SqlCommand("SELECT Slot, Branch, OwnProducts, Version FROM dbo.LoraMainBranches ORDER BY Slot;", connection);
        using var reader = await command.ExecuteReaderAsync();
        var branches = new List<Branch>();
        while (await reader.ReadAsync())
        {
            branches.Add(new Branch(reader.GetInt32(0), reader.GetString(1), reader.GetBoolean(2), reader.GetInt64(3)));
        }
        return branches;
    }

    private static async Task<Dictionary<(int Slot, string Table, int Block), (string Source, string Main, int Rows)>> LoadBlocksAsync(SqlConnection connection)
    {
        using var command = new SqlCommand("SELECT Slot, TableName, Block, RTRIM(SourceHash), RTRIM(MainHash), RowsCount FROM dbo.LoraMainBlocks;", connection);
        using var reader = await command.ExecuteReaderAsync();
        var blocks = new Dictionary<(int, string, int), (string, string, int)>();
        while (await reader.ReadAsync())
        {
            blocks[(reader.GetInt32(0), reader.GetString(1), reader.GetInt32(2))] = (reader.GetString(3), reader.GetString(4), reader.GetInt32(5));
        }
        return blocks;
    }

    private static async Task<Dictionary<(int Slot, int ProductId), int>> LoadNumbersAsync(SqlConnection connection)
    {
        using var command = new SqlCommand("SELECT Slot, ProductID, MainProductID FROM dbo.LoraMainProductNumbers;", connection);
        using var reader = await command.ExecuteReaderAsync();
        var numbers = new Dictionary<(int, int), int>();
        while (await reader.ReadAsync())
        {
            numbers[(reader.GetInt32(0), reader.GetInt32(1))] = reader.GetInt32(2);
        }
        return numbers;
    }

    private async Task<T> GetAsync<T>(string url) where T : Reply
    {
        using var response = await client.GetAsync(url);
        return await ReadAsync<T>(response);
    }

    private static async Task<T> ReadAsync<T>(HttpResponseMessage response) where T : Reply
    {
        T? reply = null;
        try
        {
            reply = await response.Content.ReadFromJsonAsync<T>();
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

    private sealed record Branch(int Slot, string Name, bool Own, long Version);

    private class Reply
    {
        [JsonPropertyName("message")] public string? Message { get; set; }
    }

    private sealed class Overview : Reply
    {
        [JsonPropertyName("branches")] public List<RemoteBranch> Branches { get; set; } = [];
    }

    private sealed class RemoteBranch
    {
        [JsonPropertyName("branch")] public string Branch { get; set; } = "";
        [JsonPropertyName("version")] public long Version { get; set; }
        [JsonPropertyName("complete")] public bool Complete { get; set; }
        [JsonPropertyName("own_products")] public bool OwnProducts { get; set; }
        [JsonPropertyName("last_seen_at")] public string? LastSeenAt { get; set; }
    }

    private sealed class BlockList : Reply
    {
        [JsonPropertyName("version")] public long Version { get; set; }
        [JsonPropertyName("chunks")] public List<BlockItem> Chunks { get; set; } = [];
    }

    private sealed class Downloaded : Reply
    {
        [JsonPropertyName("chunks")] public List<BlockItem> Chunks { get; set; } = [];
    }

    private sealed class BlockItem
    {
        [JsonPropertyName("table")] public string Table { get; set; } = "";
        [JsonPropertyName("bucket")] public int Bucket { get; set; }
        [JsonPropertyName("hash")] public string Hash { get; set; } = "";
        [JsonPropertyName("data")] public string Data { get; set; } = "";
    }
}
