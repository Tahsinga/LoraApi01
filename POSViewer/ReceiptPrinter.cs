using System.Drawing.Printing;
using System.Data;
using System.Data.SqlClient;
using System.Globalization;
using System.Text;

namespace POSViewer;

public static class ReceiptPrinter
{
    public static async Task<(bool Success, string Error)> TryPrintInvoiceReprintAsync(
        string printerName,
        string connectionString,
        string invoiceNumber,
        string branch)
    {
        if (string.IsNullOrWhiteSpace(printerName))
        {
            return (false, "No receipt printer is selected.");
        }

        if (!int.TryParse(invoiceNumber, NumberStyles.Integer, CultureInfo.InvariantCulture, out var parsedInvoiceNumber))
        {
            return (false, "Invoice number must be numeric.");
        }

        try
        {
            using var connection = new SqlConnection(connectionString);
            await connection.OpenAsync();

            using var companyCommand = new SqlCommand(@"
                SELECT TOP (1) coid
                FROM [dbo].[Movement]
                WHERE InvoiceNum = @invoiceNumber
                  AND UPPER(LTRIM(RTRIM(CAST(Branch AS nvarchar(100))))) = UPPER(LTRIM(RTRIM(@branch)));", connection);
            companyCommand.Parameters.AddWithValue("@invoiceNumber", parsedInvoiceNumber);
            companyCommand.Parameters.AddWithValue("@branch", branch);
            var companyIdValue = await companyCommand.ExecuteScalarAsync();
            if (companyIdValue is null || companyIdValue is DBNull)
            {
                return (false, $"Invoice {invoiceNumber} was not found for branch {branch}.");
            }

            var companyId = Convert.ToInt32(companyIdValue, CultureInfo.InvariantCulture);
            var invoiceDetails = await LoadProcedureAsync(connection, "SalesForPeriodByInvoiceDetails",
                ("@invoicenum", parsedInvoiceNumber), ("@coid", companyId), ("@branch", branch));
            if (invoiceDetails.Rows.Count == 0)
            {
                return (false, $"No invoice details were found for invoice {invoiceNumber}.");
            }

            var invoice = invoiceDetails.Rows[0];
            var customerDetails = await LoadProcedureAsync(connection, "FetchCustomerDetails",
                ("@customername", GetText(invoice, "ref")), ("@branch", branch), ("@coid", companyId));
            var branchDetails = await LoadProcedureAsync(connection, "GetBranchDetails",
                ("@coid", companyId), ("@branch", branch));
            var paymentDetails = await LoadProcedureAsync(connection, "GetInvoicePayDetailsFiscal",
                ("@invoicenum", parsedInvoiceNumber), ("@branch", branch), ("@coid", companyId));

            var receipt = BuildInvoiceReprintText(invoiceNumber, invoiceDetails, customerDetails, branchDetails, paymentDetails);
            return TryPrintInvoiceText(printerName, receipt, out var printError)
                ? (true, string.Empty)
                : (false, printError);
        }
        catch (Exception ex)
        {
            return (false, ex.Message);
        }
    }

    /// <summary>
    /// Prints a whole-invoice credit note in Quantum's CREDIT NOTE layout, using the rows
    /// Quantum's SalesCancelledForPeriodByInvoiceDetails returns after CancelSale.
    /// </summary>
    public static async Task<(bool Success, string Error)> TryPrintQuantumCreditNoteAsync(
        string printerName,
        SqlConnection connection,
        int invoiceNumber,
        int companyId,
        string branch,
        DataTable cancelledDetails)
    {
        if (string.IsNullOrWhiteSpace(printerName))
        {
            return (false, "No receipt printer is selected.");
        }

        if (cancelledDetails.Rows.Count == 0)
        {
            return (false, $"No cancelled invoice details were found for invoice {invoiceNumber}.");
        }

        try
        {
            var header = cancelledDetails.Rows[0];
            var customerDetails = await LoadProcedureAsync(connection, "FetchCustomerDetails",
                ("@customername", GetText(header, "ref")), ("@branch", branch), ("@coid", companyId));
            var branchDetails = await LoadProcedureAsync(connection, "GetBranchDetails",
                ("@coid", companyId), ("@branch", branch));
            var paymentDetails = await LoadProcedureAsync(connection, "GetInvoicePayDetailsFiscal",
                ("@invoicenum", invoiceNumber), ("@branch", branch), ("@coid", companyId));

            var text = BuildQuantumReceiptText(
                "CREDIT NOTE",
                invoiceNumber.ToString(CultureInfo.InvariantCulture),
                header,
                cancelledDetails.Rows.Cast<DataRow>(),
                customerDetails,
                branchDetails,
                paymentDetails,
                receipt =>
                {
                    receipt.AppendLine($"Credit Note Number:{GetText(header, "CreditNoteNum")}");
                    receipt.AppendLine($"Comments: {GetText(header, "CreditNoteComment")}");
                },
                GetDecimal(header, "invdiscount"));
            return TryPrintInvoiceText(printerName, text, out var printError)
                ? (true, string.Empty)
                : (false, printError);
        }
        catch (Exception ex)
        {
            return (false, ex.Message);
        }
    }

    /// <summary>
    /// The invoice line(s) being returned, read before the Movement row is deleted.
    /// </summary>
    public sealed class ReturnSnapshot
    {
        public required DataRow Header { get; init; }
        public required DataTable Lines { get; init; }
        public int InvoiceNumber { get; init; }
        public int CompanyId { get; init; }
    }

    /// <summary>
    /// Reads the returned product line(s) and the original invoice header so a Quantum-style
    /// credit note can still be printed after the Movement row is deleted. Returns null if nothing matched.
    /// </summary>
    public static async Task<ReturnSnapshot?> CaptureReturnSnapshotAsync(
        SqlConnection connection,
        SqlTransaction? transaction,
        string invoiceNumber,
        string branch,
        int companyId,
        int productId,
        string? entryNo)
    {
        if (!int.TryParse(invoiceNumber, NumberStyles.Integer, CultureInfo.InvariantCulture, out var parsedInvoiceNumber))
        {
            return null;
        }

        var hasEntryNo = int.TryParse(entryNo, NumberStyles.Integer, CultureInfo.InvariantCulture, out var parsedEntryNo) && parsedEntryNo > 0;
        var linesSql = @"
            SELECT
                m.coid AS coid,
                COALESCE(NULLIF(LTRIM(RTRIM(CAST(p.ProductCode AS nvarchar(100)))), ''), CAST(m.ProductID AS nvarchar(50))) AS HSCode,
                COALESCE(NULLIF(LTRIM(RTRIM(p.ProductDesc)), ''), CONCAT('Product ', m.ProductID)) AS Description,
                COALESCE(NULLIF(LTRIM(RTRIM(p.UOM)), ''), 'EA') AS UOM,
                CAST(ABS(COALESCE(m.Quantity, 0)) AS decimal(28, 6)) AS Quantity,
                CAST(COALESCE(m.SellingPrice, 0) AS decimal(28, 6)) AS Unit_Selling_Price,
                CAST(ABS(COALESCE(m.TaxAmt, 0)) AS decimal(28, 6)) AS Tax,
                CAST(COALESCE(m.DiscountAmt, 0) AS decimal(28, 6)) AS DiscountAmt,
                CAST(ABS(COALESCE(m.Quantity, 0)) * COALESCE(m.SellingPrice, 0) - COALESCE(m.DiscountAmt, 0) AS decimal(28, 6)) AS Sub_Total,
                CAST('' AS nvarchar(200)) AS Comments,
                COALESCE(NULLIF(LTRIM(RTRIM(m.DoneBy)), ''), '') AS Done_By,
                CAST(m.TranDate AS nvarchar(20)) AS Sale_Date,
                CAST('' AS nvarchar(20)) AS trantime,
                CAST('Cash' AS nvarchar(200)) AS ref,
                COALESCE(NULLIF(pm.Currency, ''), '') AS Currency,
                COALESCE(m.ReceiptDisplayPaymentMethod, 0) AS PaymentMethod
            FROM [dbo].[Movement] AS m
            LEFT JOIN [dbo].[Products] AS p ON p.ProductID = m.ProductID
            OUTER APPLY (
                SELECT TOP 1 Currency
                FROM [dbo].[PaymentMethods]
                WHERE PaymentMethodID = m.ReceiptDisplayPaymentMethod
                  AND (coid = m.coid OR coid IS NULL)
                ORDER BY CASE WHEN coid = m.coid THEN 0 ELSE 1 END
            ) AS pm
            WHERE m.InvoiceNum = @invoiceNum
              AND m.ProductID = @productId
              AND UPPER(LTRIM(RTRIM(CAST(m.Branch AS nvarchar(100))))) = UPPER(LTRIM(RTRIM(@branch)))";
        if (companyId > 0)
        {
            linesSql += " AND m.coid = @coid";
        }

        if (hasEntryNo)
        {
            linesSql += " AND m.EntryNo = @entryNo";
        }

        using var command = new SqlCommand(linesSql, connection, transaction);
        command.Parameters.AddWithValue("@invoiceNum", parsedInvoiceNumber);
        command.Parameters.AddWithValue("@productId", productId);
        command.Parameters.AddWithValue("@branch", branch);
        if (companyId > 0)
        {
            command.Parameters.AddWithValue("@coid", companyId);
        }

        if (hasEntryNo)
        {
            command.Parameters.AddWithValue("@entryNo", parsedEntryNo);
        }

        var lines = new DataTable();
        using (var reader = await command.ExecuteReaderAsync())
        {
            lines.Load(reader);
        }

        if (lines.Rows.Count == 0)
        {
            return null;
        }

        if (companyId <= 0)
        {
            companyId = (int)GetDecimal(lines.Rows[0], "coid");
        }

        // Prefer Quantum's own invoice header (teller, date, time, customer, currency) when available.
        DataRow header = lines.Rows[0];
        try
        {
            var invoiceDetails = await LoadProcedureAsync(connection, transaction, "SalesForPeriodByInvoiceDetails",
                ("@invoicenum", parsedInvoiceNumber), ("@coid", companyId), ("@branch", branch));
            if (invoiceDetails.Rows.Count > 0)
            {
                header = invoiceDetails.Rows[0];
            }
        }
        catch (SqlException)
        {
            // Fall back to the Movement row for the header.
        }

        return new ReturnSnapshot
        {
            Header = header,
            Lines = lines,
            InvoiceNumber = parsedInvoiceNumber,
            CompanyId = companyId
        };
    }

    /// <summary>
    /// Prints a single-product return in Quantum's CREDIT NOTE layout from a snapshot taken before deletion.
    /// </summary>
    public static async Task<(bool Success, string Error)> TryPrintReturnCreditNoteAsync(
        string printerName,
        SqlConnection connection,
        ReturnSnapshot snapshot,
        string branch,
        string creditReference,
        string comment)
    {
        if (string.IsNullOrWhiteSpace(printerName))
        {
            return (false, "No receipt printer is selected.");
        }

        try
        {
            var customerDetails = new DataTable();
            var branchDetails = new DataTable();
            try
            {
                customerDetails = await LoadProcedureAsync(connection, "FetchCustomerDetails",
                    ("@customername", GetText(snapshot.Header, "ref")), ("@branch", branch), ("@coid", snapshot.CompanyId));
                branchDetails = await LoadProcedureAsync(connection, "GetBranchDetails",
                    ("@coid", snapshot.CompanyId), ("@branch", branch));
            }
            catch (SqlException)
            {
                // Print without the company header / customer block rather than not at all.
            }

            var text = BuildQuantumReceiptText(
                "CREDIT NOTE",
                snapshot.InvoiceNumber.ToString(CultureInfo.InvariantCulture),
                snapshot.Header,
                snapshot.Lines.Rows.Cast<DataRow>(),
                customerDetails,
                branchDetails,
                new DataTable(),
                receipt =>
                {
                    receipt.AppendLine($"Credit Note Number:{creditReference}");
                    receipt.AppendLine($"Comments: {comment}");
                },
                0m);
            return TryPrintInvoiceText(printerName, text, out var printError)
                ? (true, string.Empty)
                : (false, printError);
        }
        catch (Exception ex)
        {
            return (false, ex.Message);
        }
    }

    private static Task<DataTable> LoadProcedureAsync(
        SqlConnection connection,
        string procedureName,
        params (string Name, object Value)[] parameters)
    {
        return LoadProcedureAsync(connection, null, procedureName, parameters);
    }

    private static async Task<DataTable> LoadProcedureAsync(
        SqlConnection connection,
        SqlTransaction? transaction,
        string procedureName,
        params (string Name, object Value)[] parameters)
    {
        using var command = new SqlCommand(procedureName, connection, transaction)
        {
            CommandType = CommandType.StoredProcedure
        };
        foreach (var parameter in parameters)
        {
            command.Parameters.AddWithValue(parameter.Name, parameter.Value ?? DBNull.Value);
        }

        using var reader = await command.ExecuteReaderAsync();
        var table = new DataTable();
        table.Load(reader);
        return table;
    }

    private static string BuildInvoiceReprintText(
        string invoiceNumber,
        DataTable invoiceDetails,
        DataTable customerDetails,
        DataTable branchDetails,
        DataTable paymentDetails)
    {
        var invoice = invoiceDetails.Rows[0];
        return BuildQuantumReceiptText(
            "FISCAL TAX INVOICE",
            invoiceNumber,
            invoice,
            invoiceDetails.Rows.Cast<DataRow>(),
            customerDetails,
            branchDetails,
            paymentDetails,
            receipt =>
            {
                receipt.AppendLine("RE-PRINT");
                receipt.AppendLine(GetDecimal(invoice, "PaymentMethod") == 10m ? "ACCOUNT SALE" : "CASH SALE");
            },
            GetDecimal(invoice, "invdiscount"));
    }

    /// <summary>
    /// Quantum receipt layout (PrintHeader + ItemsToBePrinted + PrintFooter), shared by the
    /// invoice reprint and the credit note.
    /// </summary>
    private static string BuildQuantumReceiptText(
        string documentTitle,
        string invoiceNumber,
        DataRow invoice,
        IEnumerable<DataRow> lineRows,
        DataTable customerDetails,
        DataTable branchDetails,
        DataTable paymentDetails,
        Action<StringBuilder> appendDocumentLines,
        decimal invoiceDiscount)
    {
        var receipt = new StringBuilder();
        var branchInfo = branchDetails.Rows.Count > 0 ? branchDetails.Rows[0] : null;
        var customer = customerDetails.Rows.Count > 0 ? customerDetails.Rows[0] : null;
        var width = 42;

        AppendCentered(receipt, documentTitle, width);
        if (string.Equals(documentTitle, "CREDIT NOTE", StringComparison.Ordinal))
        {
            receipt.AppendLine();
        }

        if (branchInfo is not null)
        {
            AppendCentered(receipt, GetText(branchInfo, "CompanyName"), width);
            AppendCentered(receipt, JoinLabel(GetText(branchInfo, "BPNumber_name"), GetText(branchInfo, "BPNumber")), width);
            AppendCentered(receipt, JoinLabel(GetText(branchInfo, "VATNumber_name"), GetText(branchInfo, "VATNumber")), width);
            AppendCentered(receipt, GetText(branchInfo, "Address"), width);
            AppendCentered(receipt, GetText(branchInfo, "Address2"), width);
            AppendCentered(receipt, GetText(branchInfo, "Email"), width);
            AppendCentered(receipt, GetText(branchInfo, "Tel"), width);
            AppendCentered(receipt, string.Join("  ", new[] { GetText(branchInfo, "Tel2"), GetText(branchInfo, "Tel3") }.Where(value => !string.IsNullOrWhiteSpace(value))), width);
        }

        receipt.AppendLine($"Teller: {GetText(invoice, "Done_By")}");
        receipt.AppendLine();
        appendDocumentLines(receipt);
        receipt.AppendLine();
        receipt.AppendLine($"Invoice Number: {invoiceNumber}");

        var saleDateText = GetText(invoice, "Sale_Date");
        if (DateTime.TryParseExact(saleDateText, "yyyyMMdd", CultureInfo.InvariantCulture, DateTimeStyles.None, out var saleDate)
            || DateTime.TryParse(saleDateText, CultureInfo.CurrentCulture, DateTimeStyles.None, out saleDate))
        {
            receipt.AppendLine($"Invoice Date: {saleDate.ToShortDateString()}");
        }
        receipt.AppendLine($"Invoice Time: {GetText(invoice, "trantime")}");
        receipt.AppendLine();

        if (!string.Equals(GetText(invoice, "ref"), "Cash", StringComparison.OrdinalIgnoreCase) && customer is not null)
        {
            AppendOptional(receipt, "Customer Address", string.Join(", ", new[]
            {
                GetText(customer, "StreetNumber"), GetText(customer, "Address"), GetText(customer, "City"), GetText(customer, "Province")
            }.Where(value => !string.IsNullOrWhiteSpace(value))));
            AppendOptional(receipt, "Customer Phone #", GetText(customer, "Mobile"));
            AppendOptional(receipt, GetText(branchInfo, "BPNumber_name"), GetText(customer, "BPNumber"));
            AppendOptional(receipt, GetText(branchInfo, "VATNumber_name"), GetText(customer, "VATNumber"));
            AppendOptional(receipt, "Customer Email", GetText(customer, "Email"));
            receipt.AppendLine();
        }

        var currency = GetText(invoice, "Currency");
        receipt.AppendLine($"HS Code : Description {currency}");
        receipt.AppendLine(new string('-', width));
        receipt.AppendLine($"{"Qty",6}{"UnitPrice",10}{"VAT",8}{"Amount(Incl)",14}");

        decimal taxTotal = 0m;
        decimal subtotal = 0m;
        foreach (var row in lineRows)
        {
            var unitPrice = GetDecimal(row, "Unit_Selling_Price");
            if (unitPrice == 0m)
            {
                continue;
            }

            var quantity = GetDecimal(row, "Quantity");
            if (string.Equals(GetText(row, "UOM"), "EA", StringComparison.OrdinalIgnoreCase))
            {
                quantity = Math.Round(quantity, 0, MidpointRounding.AwayFromZero);
            }
            else
            {
                quantity = Math.Round(quantity, 2, MidpointRounding.AwayFromZero);
            }

            var tax = GetDecimal(row, "Tax");
            var lineSubtotal = GetDecimal(row, "Sub_Total");
            var lineTotal = unitPrice * quantity + tax;
            var description = string.Join(" - ", new[] { GetText(row, "HSCode"), GetText(row, "Description") }
                .Where(value => !string.IsNullOrWhiteSpace(value)));
            if (description.Length > 50)
            {
                description = description[..50];
            }

            receipt.AppendLine(description);
            receipt.AppendLine($"{quantity.ToString("0.##", CultureInfo.InvariantCulture),6}{unitPrice.ToString("N2", CultureInfo.CurrentCulture),10}{tax.ToString("N2", CultureInfo.CurrentCulture),8}{lineTotal.ToString("N2", CultureInfo.CurrentCulture),14}");
            if (GetDecimal(row, "DiscountAmt") != 0m)
            {
                receipt.AppendLine($"Discount Given per unit: {GetDecimal(row, "DiscountAmt").ToString("N2", CultureInfo.CurrentCulture)}");
            }
            AppendOptional(receipt, string.Empty, GetText(row, "Comments"));
            subtotal += lineSubtotal;
            taxTotal += tax;
        }

        subtotal += taxTotal;
        AppendTotal(receipt, "Inv. Subtotal:", subtotal);
        AppendTotal(receipt, "Total VAT:", taxTotal);
        AppendTotal(receipt, "Inv. Discount:", invoiceDiscount);
        AppendTotal(receipt, "Invoice Total:", subtotal - invoiceDiscount);
        receipt.AppendLine();

        var isAccountSale = GetDecimal(invoice, "PaymentMethod") == 10m;
        receipt.AppendLine($"Payment Method:{(isAccountSale ? "Account" : "COD")}");
        if (!isAccountSale && paymentDetails.Rows.Count > 0)
        {
            foreach (DataRow payment in paymentDetails.Rows)
            {
                receipt.AppendLine($"{GetText(payment, "PaymentMethodDesc")}: {GetDecimal(payment, "AmountPaid").ToString("N2", CultureInfo.CurrentCulture)}");
            }
        }

        if (branchInfo is not null && !string.IsNullOrWhiteSpace(GetText(branchInfo, "Footnote")))
        {
            receipt.AppendLine();
            receipt.AppendLine(GetText(branchInfo, "Footnote"));
        }

        return receipt.ToString();
    }

    private static bool TryPrintInvoiceText(string printerName, string text, out string error)
    {
        error = string.Empty;
        try
        {
            using var document = new PrintDocument();
            document.PrinterSettings.PrinterName = printerName;
            if (!document.PrinterSettings.IsValid)
            {
                error = $"The selected printer is unavailable: {printerName}";
                return false;
            }

            var lines = text.Split(Environment.NewLine, StringSplitOptions.None);
            var lineIndex = 0;
            document.DefaultPageSettings.PaperSize = new PaperSize("Receipt", 315, Math.Clamp(lines.Length * 18 + 80, 600, 10000));
            document.DefaultPageSettings.Margins = new Margins(10, 10, 10, 10);
            document.PrintPage += (_, eventArgs) =>
            {
                using var font = new Font("Times New Roman", 9F, FontStyle.Bold);
                var graphics = eventArgs.Graphics!;
                var y = (float)eventArgs.MarginBounds.Top;
                var lineHeight = font.GetHeight(graphics);
                while (lineIndex < lines.Length && y + lineHeight < eventArgs.MarginBounds.Bottom)
                {
                    graphics.DrawString(lines[lineIndex++], font, Brushes.Black, eventArgs.MarginBounds.Left, y);
                    y += lineHeight;
                }

                eventArgs.HasMorePages = lineIndex < lines.Length;
            };

            document.Print();
            return true;
        }
        catch (Exception ex)
        {
            error = ex.Message;
            return false;
        }
    }

    private static void AppendCentered(StringBuilder receipt, string value, int width)
    {
        if (!string.IsNullOrWhiteSpace(value))
        {
            var trimmed = value.Trim();
            receipt.AppendLine(trimmed.Length >= width ? trimmed : trimmed.PadLeft((width + trimmed.Length) / 2).PadRight(width));
        }
    }

    private static void AppendOptional(StringBuilder receipt, string label, string value)
    {
        if (!string.IsNullOrWhiteSpace(value))
        {
            receipt.AppendLine(string.IsNullOrWhiteSpace(label) ? value : $"{label}: {value}");
        }
    }

    private static void AppendTotal(StringBuilder receipt, string label, decimal amount)
    {
        receipt.AppendLine($"     {label,-20}{amount.ToString("N2", CultureInfo.CurrentCulture),10}");
    }

    private static string JoinLabel(string label, string value)
    {
        return string.Join(" ", new[] { label, value }.Where(part => !string.IsNullOrWhiteSpace(part)));
    }

    private static string GetText(DataRow? row, string columnName)
    {
        return row is not null && row.Table.Columns.Contains(columnName) && !row.IsNull(columnName)
            ? Convert.ToString(row[columnName], CultureInfo.InvariantCulture) ?? string.Empty
            : string.Empty;
    }

    private static decimal GetDecimal(DataRow row, string columnName)
    {
        return row.Table.Columns.Contains(columnName) && !row.IsNull(columnName)
            ? Convert.ToDecimal(row[columnName], CultureInfo.InvariantCulture)
            : 0m;
    }

    public static bool TryPrintMovementReport(
        string printerName,
        string title,
        DataTable table,
        string branch,
        DateTime reportDate,
        out string error)
    {
        error = string.Empty;

        if (string.IsNullOrWhiteSpace(printerName))
        {
            error = "No receipt printer is selected.";
            return false;
        }

        try
        {
            using var document = new PrintDocument();
            document.PrinterSettings.PrinterName = printerName;
            if (!document.PrinterSettings.IsValid)
            {
                error = $"The selected printer is unavailable: {printerName}";
                return false;
            }

            var lines = BuildMovementReportLines(title, table, branch, reportDate);
            document.DefaultPageSettings.PaperSize = new PaperSize(
                "Sales Report", 315, Math.Clamp(MeasureReportLines(lines) + 60, 700, 3200));
            document.DefaultPageSettings.Margins = new Margins(10, 10, 10, 10);
            document.PrintPage += (_, eventArgs) =>
            {
                DrawReportLines(eventArgs.Graphics!, eventArgs.MarginBounds, lines);
                eventArgs.HasMorePages = false;
            };

            document.Print();
            return true;
        }
        catch (Exception ex)
        {
            error = ex.Message;
            return false;
        }
    }

    public enum ReportLineStyle { Title, Bold, Body, Rule }

    public sealed record ReportLine(string Text, ReportLineStyle Style, int Indent = 0);

    private sealed class MethodTotal
    {
        public string Currency = "USD";
        public decimal Paid;
        public decimal Usd;
        public decimal TaxPaid;
        public decimal TaxUsd;
    }

    /// <summary>
    /// Text of the end-of-day report. Quantum keeps every Movement price in USD and the exchange
    /// rate beside it, so what the customer paid is Total * Rate (as in Quantum's own invoice list).
    /// Payment methods show the paid amount; user and report totals are in USD.
    /// </summary>
    public static List<ReportLine> BuildMovementReportLines(
        string title, DataTable table, string branch, DateTime reportDate)
    {
        var methods = new SortedDictionary<string, MethodTotal>(StringComparer.Ordinal);
        var cashiers = new SortedDictionary<string, SortedDictionary<string, MethodTotal>>(StringComparer.Ordinal);
        var returnsUsd = new Dictionary<string, decimal>(StringComparer.Ordinal);
        // Lines sold and lines cancelled per invoice: equal means the whole invoice was cancelled.
        var invoiceLines = new Dictionary<string, (int Sold, int Cancelled)>(StringComparer.Ordinal);
        var invoiceCashiers = new Dictionary<string, HashSet<string>>(StringComparer.Ordinal);
        var cancelled = new SortedDictionary<string, (string Cashier, decimal Paid, string Currency)>(StringComparer.Ordinal);

        foreach (DataRow row in table.Rows)
        {
            var invoice = row["InvoiceNumber"]?.ToString() ?? string.Empty;
            var cashier = row["Cashier"]?.ToString() ?? "Unknown";
            var method = row["PaymentMethod"]?.ToString() ?? "Unknown";
            var currency = DisplayCurrency(row["Currency"]?.ToString());
            var rate = Convert.ToDecimal(row["Rate"], CultureInfo.InvariantCulture);
            var isReturn = Convert.ToInt32(row["IsReturn"], CultureInfo.InvariantCulture) == 1;
            var lineCount = Convert.ToInt32(row["LineCount"], CultureInfo.InvariantCulture);
            var usd = Convert.ToDecimal(row["Total"], CultureInfo.InvariantCulture);
            var tax = Convert.ToDecimal(row["TaxTotal"], CultureInfo.InvariantCulture);

            if (!cashiers.TryGetValue(cashier, out var cashierMethods))
            {
                cashiers[cashier] = cashierMethods = new SortedDictionary<string, MethodTotal>(StringComparer.Ordinal);
            }

            foreach (var group in new[] { methods, cashierMethods })
            {
                if (!group.TryGetValue(method, out var total))
                {
                    group[method] = total = new MethodTotal { Currency = currency };
                }

                total.Usd += usd;
                total.Paid += usd * rate;
                total.TaxUsd += tax;
                total.TaxPaid += tax * rate;
            }

            if (isReturn)
            {
                returnsUsd[cashier] = returnsUsd.GetValueOrDefault(cashier) + usd;
                cancelled[invoice] = (cashier, cancelled.GetValueOrDefault(invoice).Paid - usd * rate, currency);
            }

            if (string.IsNullOrWhiteSpace(invoice))
            {
                continue;
            }

            var counts = invoiceLines.GetValueOrDefault(invoice);
            invoiceLines[invoice] = isReturn
                ? (counts.Sold, counts.Cancelled + lineCount)
                : (counts.Sold + lineCount, counts.Cancelled);
            if (!invoiceCashiers.TryGetValue(invoice, out var names))
            {
                invoiceCashiers[invoice] = names = new HashSet<string>(StringComparer.Ordinal);
            }

            names.Add(cashier);
        }

        bool IsFullyCancelled(string invoice) =>
            invoiceLines.TryGetValue(invoice, out var counts) && counts.Cancelled >= counts.Sold;
        var receipts = invoiceLines.Keys.Where(invoice => !IsFullyCancelled(invoice)).ToList();
        int ReceiptsOf(string cashier) => receipts.Count(invoice => invoiceCashiers[invoice].Contains(cashier));

        var lines = new List<ReportLine>
        {
            new(title, ReportLineStyle.Title),
            new($"Branch: {branch}", ReportLineStyle.Body),
            new($"Date: {reportDate:yyyy-MM-dd}", ReportLineStyle.Body),
            new(string.Empty, ReportLineStyle.Rule),
            new("CASHIER PAYMENT TOTALS", ReportLineStyle.Bold),
        };
        foreach (var (cashier, cashierMethods) in cashiers)
        {
            lines.Add(new(cashier, ReportLineStyle.Bold));
            lines.Add(new($"Receipts: {ReceiptsOf(cashier)}", ReportLineStyle.Body, 10));
            foreach (var (method, total) in cashierMethods)
            {
                lines.Add(new($"{method}: {FormatPaid(total.Paid, total.Usd, total.Currency)}", ReportLineStyle.Body, 10));
            }

            if (returnsUsd.GetValueOrDefault(cashier) != 0m)
            {
                lines.Add(new($"Returns (already taken off): USD {Money(returnsUsd[cashier])}", ReportLineStyle.Body, 10));
            }

            lines.Add(new($"User total: USD {Money(cashierMethods.Values.Sum(total => total.Usd))}", ReportLineStyle.Bold, 10));
        }

        lines.Add(new(string.Empty, ReportLineStyle.Rule));
        lines.Add(new("ALL USERS BY PAYMENT METHOD", ReportLineStyle.Bold));
        foreach (var (method, total) in methods)
        {
            lines.Add(new($"{method}: {FormatPaid(total.Paid, total.Usd, total.Currency)}", ReportLineStyle.Body));
            lines.Add(new($"Tax: {FormatPaid(total.TaxPaid, total.TaxUsd, total.Currency)}", ReportLineStyle.Body, 10));
        }

        lines.Add(new($"All users total: USD {Money(methods.Values.Sum(total => total.Usd))}", ReportLineStyle.Bold));
        lines.Add(new($"Total tax: USD {Money(methods.Values.Sum(total => total.TaxUsd))}", ReportLineStyle.Bold));
        if (returnsUsd.Values.Sum() != 0m)
        {
            lines.Add(new($"Returns (already taken off): USD {Money(returnsUsd.Values.Sum())}", ReportLineStyle.Bold));
        }

        lines.Add(new($"Total receipts: {receipts.Count}", ReportLineStyle.Bold));
        if (cancelled.Count > 0)
        {
            lines.Add(new(string.Empty, ReportLineStyle.Rule));
            lines.Add(new($"CANCELLED INVOICES: {cancelled.Count}", ReportLineStyle.Bold));
            foreach (var (invoice, item) in cancelled)
            {
                var part = IsFullyCancelled(invoice) ? string.Empty : " (part)";
                lines.Add(new($"{invoice}{part}  {item.Cashier}  {Money(item.Paid)} {item.Currency}", ReportLineStyle.Body));
            }
        }

        lines.Add(new(string.Empty, ReportLineStyle.Rule));
        return lines;
    }

    public sealed record CashierPayment(string method, string currency, decimal paid, decimal amount);

    public sealed record CashierSales(
        string cashier, int receipts, decimal amount, decimal returns_amount, List<CashierPayment> payments);

    /// <summary>
    /// The printed report's figures per cashier, for the website. amount is in USD with returns
    /// already taken off; paid is in the payment method's own currency.
    /// </summary>
    public static List<CashierSales> SummariseCashiers(DataTable table)
    {
        var rows = table.Rows.Cast<DataRow>().Select(row => new
        {
            Invoice = row["InvoiceNumber"]?.ToString() ?? string.Empty,
            Cashier = (row["Cashier"]?.ToString() ?? "Unknown").Trim(),
            Method = row["PaymentMethod"]?.ToString() ?? "Unknown",
            Currency = DisplayCurrency(row["Currency"]?.ToString()),
            Rate = Convert.ToDecimal(row["Rate"], CultureInfo.InvariantCulture),
            IsReturn = Convert.ToInt32(row["IsReturn"], CultureInfo.InvariantCulture) == 1,
            LineCount = Convert.ToInt32(row["LineCount"], CultureInfo.InvariantCulture),
            Usd = Convert.ToDecimal(row["Total"], CultureInfo.InvariantCulture),
        }).ToList();

        // As on the printed report, an invoice whose every line was cancelled is not a receipt.
        var receipts = rows
            .Where(row => !string.IsNullOrWhiteSpace(row.Invoice))
            .GroupBy(row => row.Invoice, StringComparer.Ordinal)
            .Where(invoice => invoice.Sum(row => row.IsReturn ? -row.LineCount : row.LineCount) > 0)
            .Select(invoice => invoice.Key)
            .ToHashSet(StringComparer.Ordinal);

        return rows
            .GroupBy(row => row.Cashier, StringComparer.OrdinalIgnoreCase)
            .OrderBy(cashier => cashier.Key, StringComparer.OrdinalIgnoreCase)
            .Select(cashier => new CashierSales(
                cashier.Key,
                cashier.Select(row => row.Invoice).Where(receipts.Contains).Distinct(StringComparer.Ordinal).Count(),
                decimal.Round(cashier.Sum(row => row.Usd), 6),
                decimal.Round(-cashier.Where(row => row.IsReturn).Sum(row => row.Usd), 6),
                cashier
                    .GroupBy(row => (row.Method, row.Currency))
                    .OrderBy(method => method.Key.Method, StringComparer.Ordinal)
                    .ThenBy(method => method.Key.Currency, StringComparer.Ordinal)
                    .Select(method => new CashierPayment(
                        method.Key.Method,
                        method.Key.Currency,
                        decimal.Round(method.Sum(row => row.Usd * row.Rate), 6),
                        decimal.Round(method.Sum(row => row.Usd), 6)))
                    .ToList()))
            .ToList();
    }

    private static string Money(decimal amount) =>
        Math.Round(amount, 2, MidpointRounding.AwayFromZero).ToString("#,##0.00", CultureInfo.InvariantCulture);

    // "990.98", "32.59 (base USD 31.04)" for USD with a surcharge, "1,067.50 ZIG (USD 30.50)".
    private static string FormatPaid(decimal paid, decimal usd, string currency)
    {
        if (currency == "USD")
        {
            return Money(paid) == Money(usd) ? Money(paid) : $"{Money(paid)} (base USD {Money(usd)})";
        }

        return $"{Money(paid)} {currency} (USD {Money(usd)})";
    }

    // Quantum stores the ZIG currency as ZWG.
    private static string DisplayCurrency(string? currency)
    {
        var code = string.IsNullOrWhiteSpace(currency) ? "UNKNOWN" : currency.Trim().ToUpperInvariant();
        return code == "ZWG" ? "ZIG" : code;
    }

    private static int LineHeight(ReportLineStyle style) => style switch
    {
        ReportLineStyle.Title => 24,
        ReportLineStyle.Rule => 10,
        ReportLineStyle.Bold => 18,
        _ => 16,
    };

    public static int MeasureReportLines(IEnumerable<ReportLine> lines) =>
        40 + lines.Sum(line => LineHeight(line.Style));

    public static void DrawReportLines(Graphics graphics, Rectangle bounds, IEnumerable<ReportLine> lines)
    {
        using var titleFont = new Font("Arial", 13F, FontStyle.Bold);
        using var bodyFont = new Font("Arial", 9F, FontStyle.Regular);
        using var boldFont = new Font("Arial", 9F, FontStyle.Bold);
        var y = bounds.Top + 40;
        foreach (var line in lines)
        {
            if (line.Style == ReportLineStyle.Rule)
            {
                graphics.DrawLine(Pens.Black, bounds.Left, y + 4, bounds.Right, y + 4);
            }
            else
            {
                var font = line.Style switch
                {
                    ReportLineStyle.Title => titleFont,
                    ReportLineStyle.Bold => boldFont,
                    _ => bodyFont,
                };
                graphics.DrawString(line.Text, font, Brushes.Black, bounds.Left + line.Indent, y);
            }

            y += LineHeight(line.Style);
        }
    }

    public sealed record SalesDayMethod(string method, string currency, decimal paid, decimal usd, decimal tax_paid, decimal tax_usd);

    public sealed record SalesDayCashier(string cashier, int receipts, decimal returns_usd, List<SalesDayMethod> methods);

    public sealed record SalesDayCancelled(string invoice, bool part, string cashier, decimal paid, string currency);

    public sealed record SalesDaySummary(int receipts, List<SalesDayCashier> cashiers, List<SalesDayCancelled> cancelled);

    /// <summary>
    /// The end-of-day report's figures for the website, worked out exactly as BuildMovementReportLines
    /// does, so Lora can show and print the same report for any saved day.
    /// </summary>
    public static SalesDaySummary BuildSalesDaySummary(DataTable table)
    {
        var cashiers = new SortedDictionary<string, SortedDictionary<string, MethodTotal>>(StringComparer.Ordinal);
        var returnsUsd = new Dictionary<string, decimal>(StringComparer.Ordinal);
        var invoiceLines = new Dictionary<string, (int Sold, int Cancelled)>(StringComparer.Ordinal);
        var invoiceCashiers = new Dictionary<string, HashSet<string>>(StringComparer.Ordinal);
        var cancelled = new SortedDictionary<string, (string Cashier, decimal Paid, string Currency)>(StringComparer.Ordinal);

        foreach (DataRow row in table.Rows)
        {
            var invoice = row["InvoiceNumber"]?.ToString() ?? string.Empty;
            var cashier = row["Cashier"]?.ToString() ?? "Unknown";
            var method = row["PaymentMethod"]?.ToString() ?? "Unknown";
            var currency = DisplayCurrency(row["Currency"]?.ToString());
            var rate = Convert.ToDecimal(row["Rate"], CultureInfo.InvariantCulture);
            var isReturn = Convert.ToInt32(row["IsReturn"], CultureInfo.InvariantCulture) == 1;
            var lineCount = Convert.ToInt32(row["LineCount"], CultureInfo.InvariantCulture);
            var usd = Convert.ToDecimal(row["Total"], CultureInfo.InvariantCulture);
            var tax = Convert.ToDecimal(row["TaxTotal"], CultureInfo.InvariantCulture);

            if (!cashiers.TryGetValue(cashier, out var cashierMethods))
            {
                cashiers[cashier] = cashierMethods = new SortedDictionary<string, MethodTotal>(StringComparer.Ordinal);
            }

            if (!cashierMethods.TryGetValue(method, out var total))
            {
                cashierMethods[method] = total = new MethodTotal { Currency = currency };
            }

            total.Usd += usd;
            total.Paid += usd * rate;
            total.TaxUsd += tax;
            total.TaxPaid += tax * rate;

            if (isReturn)
            {
                returnsUsd[cashier] = returnsUsd.GetValueOrDefault(cashier) + usd;
                cancelled[invoice] = (cashier, cancelled.GetValueOrDefault(invoice).Paid - usd * rate, currency);
            }

            if (string.IsNullOrWhiteSpace(invoice))
            {
                continue;
            }

            var counts = invoiceLines.GetValueOrDefault(invoice);
            invoiceLines[invoice] = isReturn
                ? (counts.Sold, counts.Cancelled + lineCount)
                : (counts.Sold + lineCount, counts.Cancelled);
            if (!invoiceCashiers.TryGetValue(invoice, out var names))
            {
                invoiceCashiers[invoice] = names = new HashSet<string>(StringComparer.Ordinal);
            }

            names.Add(cashier);
        }

        bool IsFullyCancelled(string invoice) =>
            invoiceLines.TryGetValue(invoice, out var counts) && counts.Cancelled >= counts.Sold;
        var receipts = invoiceLines.Keys.Where(invoice => !IsFullyCancelled(invoice)).ToList();
        static decimal R(decimal value) => decimal.Round(value, 6);

        return new SalesDaySummary(
            receipts.Count,
            cashiers.Select(cashier => new SalesDayCashier(
                cashier.Key,
                receipts.Count(invoice => invoiceCashiers[invoice].Contains(cashier.Key)),
                R(returnsUsd.GetValueOrDefault(cashier.Key)),
                cashier.Value.Select(method => new SalesDayMethod(
                    method.Key, method.Value.Currency, R(method.Value.Paid), R(method.Value.Usd),
                    R(method.Value.TaxPaid), R(method.Value.TaxUsd))).ToList())).ToList(),
            cancelled.Select(item => new SalesDayCancelled(
                item.Key, !IsFullyCancelled(item.Key), item.Value.Cashier, R(item.Value.Paid), item.Value.Currency)).ToList());
    }

    /// <summary>Prints report lines that Lora built (a sales report run from the website).</summary>
    public static bool TryPrintReportLines(string printerName, IReadOnlyList<ReportLine> lines, out string error)
    {
        error = string.Empty;
        if (string.IsNullOrWhiteSpace(printerName))
        {
            error = "No receipt printer is selected.";
            return false;
        }

        try
        {
            using var document = new PrintDocument();
            document.PrinterSettings.PrinterName = printerName;
            if (!document.PrinterSettings.IsValid)
            {
                error = $"The selected printer is unavailable: {printerName}";
                return false;
            }

            document.DefaultPageSettings.PaperSize = new PaperSize(
                "Sales Report", 315, Math.Clamp(MeasureReportLines(lines) + 60, 700, 3200));
            document.DefaultPageSettings.Margins = new Margins(10, 10, 10, 10);
            document.PrintPage += (_, eventArgs) =>
            {
                DrawReportLines(eventArgs.Graphics!, eventArgs.MarginBounds, lines);
                eventArgs.HasMorePages = false;
            };

            document.Print();
            return true;
        }
        catch (Exception ex)
        {
            error = ex.Message;
            return false;
        }
    }

    public static bool TryPrint(
        string printerName,
        string title,
        IReadOnlyList<(string Label, string Value)> details,
        out string error)
    {
        error = string.Empty;

        if (string.IsNullOrWhiteSpace(printerName))
        {
            error = "No receipt printer is selected.";
            return false;
        }

        try
        {
            using var document = new PrintDocument();
            document.PrinterSettings.PrinterName = printerName;
            if (!document.PrinterSettings.IsValid)
            {
                error = $"The selected printer is unavailable: {printerName}";
                return false;
            }

            document.DefaultPageSettings.PaperSize = new PaperSize("Receipt", 315, 1200);
            document.DefaultPageSettings.Margins = new Margins(10, 10, 10, 10);
            document.PrintPage += (_, eventArgs) =>
            {
                using var titleFont = new Font("Arial", 11F, FontStyle.Bold);
                using var bodyFont = new Font("Arial", 8.5F, FontStyle.Regular);
                using var boldFont = new Font("Arial", 8.5F, FontStyle.Bold);
                var bounds = eventArgs.MarginBounds;
                var y = bounds.Top;

                eventArgs.Graphics!.DrawString(title, titleFont, Brushes.Black, bounds.Left, y);
                y += 26;
                eventArgs.Graphics.DrawLine(Pens.Black, bounds.Left, y, bounds.Right, y);
                y += 10;

                foreach (var detail in details)
                {
                    var label = $"{detail.Label}:";
                    if (string.Equals(detail.Label, "Products", StringComparison.OrdinalIgnoreCase))
                    {
                        eventArgs.Graphics.DrawString(label, boldFont, Brushes.Black, bounds.Left, y);
                        y += 18;
                        var productLines = (detail.Value ?? string.Empty).Split(Environment.NewLine, StringSplitOptions.None);
                        foreach (var productLine in productLines)
                        {
                            var productBounds = new RectangleF(bounds.Left + 10, y, bounds.Width - 10, 60);
                            var productSize = eventArgs.Graphics.MeasureString(productLine, bodyFont, productBounds.Size);
                            eventArgs.Graphics.DrawString(productLine, bodyFont, Brushes.Black, productBounds);
                            y += Math.Max(16, (int)Math.Ceiling(productSize.Height + 2));
                        }
                        continue;
                    }

                    eventArgs.Graphics.DrawString(label, boldFont, Brushes.Black, bounds.Left, y);
                    var labelWidth = eventArgs.Graphics.MeasureString(label, boldFont).Width + 4;
                    var valueBounds = new RectangleF(bounds.Left + labelWidth, y, bounds.Width - labelWidth, 60);
                    var valueSize = eventArgs.Graphics.MeasureString(detail.Value ?? string.Empty, bodyFont, valueBounds.Size);
                    eventArgs.Graphics.DrawString(detail.Value ?? string.Empty, bodyFont, Brushes.Black, valueBounds);
                    y += Math.Max(18, (int)Math.Ceiling(valueSize.Height + 4));
                }

                y += 8;
                eventArgs.Graphics.DrawLine(Pens.Black, bounds.Left, y, bounds.Right, y);
                y += 10;
                eventArgs.Graphics.DrawString("Thank you", bodyFont, Brushes.Black, bounds.Left, y);
                eventArgs.HasMorePages = false;
            };

            document.Print();
            return true;
        }
        catch (Exception ex)
        {
            error = ex.Message;
            return false;
        }
    }
}
