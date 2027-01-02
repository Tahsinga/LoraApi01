namespace POSViewer;

/// <summary>The same look as Lora Main: titles above the boxes, buttons beside the status, a white table, then the log.</summary>
internal static class Look
{
    public static readonly Color Good = Color.DarkGreen;
    public static readonly Color Waiting = Color.DarkOrange;
    public static readonly Color Problem = Color.DarkRed;

    public static Control Field(string title, Control input, int width)
    {
        input.Width = width;
        var panel = new FlowLayoutPanel { FlowDirection = FlowDirection.TopDown, AutoSize = true, WrapContents = false, Margin = new Padding(4) };
        panel.Controls.Add(new Label { Text = title, AutoSize = true });
        panel.Controls.Add(input);
        return panel;
    }

    public static Control Shown(string title, string? value, int width) =>
        Field(title, new TextBox { Text = string.IsNullOrWhiteSpace(value) ? "-" : value, ReadOnly = true, BackColor = Color.White, TabStop = false }, width);

    public static DataGridView Table(params string[] titles)
    {
        var table = new DataGridView
        {
            Dock = DockStyle.Fill, ReadOnly = true, AllowUserToAddRows = false, AllowUserToResizeRows = false, RowHeadersVisible = false,
            AutoSizeColumnsMode = DataGridViewAutoSizeColumnsMode.Fill, BackgroundColor = Color.White, SelectionMode = DataGridViewSelectionMode.FullRowSelect,
            TabStop = false, AutoSizeRowsMode = DataGridViewAutoSizeRowsMode.AllCells,
            ColumnHeadersHeightSizeMode = DataGridViewColumnHeadersHeightSizeMode.AutoSize,
        };
        foreach (var title in titles)
        {
            table.Columns[table.Columns.Add(title, title)].SortMode = DataGridViewColumnSortMode.NotSortable;
        }
        table.SelectionChanged += (_, _) => table.ClearSelection(); // only for reading
        return table;
    }

    /// <summary>Puts the parts in the window from top to bottom. The log takes the space that is left.</summary>
    public static void Arrange(Form form, Control[] fields, Control[] buttons, Label status, DataGridView? table = null, ListBox? log = null)
    {
        form.Font = new Font("Segoe UI", 9F);
        var layout = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 1 };
        var top = new FlowLayoutPanel { Dock = DockStyle.Fill, AutoSize = true, Padding = new Padding(8, 8, 8, 0) };
        top.Controls.AddRange(fields);
        var row = new FlowLayoutPanel { Dock = DockStyle.Fill, AutoSize = true, Padding = new Padding(8, 0, 8, 4) };
        foreach (var button in buttons)
        {
            button.AutoSize = true;
        }
        status.AutoSize = true;
        status.Font = new Font("Segoe UI", 10F, FontStyle.Bold);
        status.Margin = new Padding(4, 8, 4, 8);
        row.Controls.AddRange(buttons);
        row.Controls.Add(status);
        // Long messages go onto the next line instead of off the window.
        void Wrap() => status.MaximumSize = new Size(Math.Max(200, form.ClientSize.Width - 40), 0);
        form.Resize += (_, _) => Wrap();
        Wrap();

        layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));
        layout.Controls.Add(top);
        layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));
        layout.Controls.Add(row);
        if (table is not null)
        {
            // Just high enough for every line, also with large Windows text.
            var height = new RowStyle(SizeType.Absolute, 130);
            layout.RowStyles.Add(height);
            layout.Controls.Add(table);
            void Fit() => height.Height = table.ColumnHeadersHeight + table.Rows.GetRowsHeight(DataGridViewElementStates.Visible) + 10;
            table.RowHeightChanged += (_, _) => Fit();
            table.ColumnHeadersHeightChanged += (_, _) => Fit();
            form.Shown += (_, _) => Fit();
        }
        if (log is not null)
        {
            log.Dock = DockStyle.Fill;
            log.Font = new Font("Consolas", 9F);
            log.HorizontalScrollbar = true;
            layout.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
            layout.Controls.Add(log);
        }
        if (log is null)
        {
            // A settings window cannot be resized, so it grows when large Windows text needs more room.
            layout.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
            layout.Controls.Add(new Panel { Size = Size.Empty, Margin = Padding.Empty });
            form.Shown += (_, _) =>
            {
                var needed = top.Height + row.Height + status.Font.Height * 5;
                if (needed > form.ClientSize.Height)
                {
                    form.ClientSize = new Size(form.ClientSize.Width, needed);
                }
            };
        }
        form.Controls.Add(layout);
    }
}
