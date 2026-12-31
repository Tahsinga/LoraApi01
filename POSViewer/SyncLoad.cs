namespace POSViewer;

// Keeps the 30-second sync light, so Quantum on the same database can print and sell meanwhile.

/// <summary>
/// Each product's movement balance, kept up to date from new movement lines only. Adding up the
/// whole Movement table on every sync kept SQL Server busy enough for Quantum's printing to time out.
/// </summary>
internal sealed class MovementBalanceCache
{
    public static readonly TimeSpan FullEvery = TimeSpan.FromMinutes(15);
    public static readonly TimeSpan FullAtMostEvery = TimeSpan.FromMinutes(2);

    private readonly Dictionary<int, decimal> _balances = new();
    private DateTime? _fullLoadedAt;
    private bool _recountWanted;

    public long LastEntryNo { get; private set; }

    /// <summary>
    /// True when every line must be read again: at start, every 15 minutes, or soon after the stock
    /// changed without a new line (a sale cancelled or deleted in Quantum changes old lines).
    /// </summary>
    public bool NeedsFullLoad(DateTime now) =>
        _fullLoadedAt is null
        || now - _fullLoadedAt.Value >= FullEvery
        || (_recountWanted && now - _fullLoadedAt.Value >= FullAtMostEvery);

    public void Reset()
    {
        _balances.Clear();
        _fullLoadedAt = null;
        _recountWanted = false;
        LastEntryNo = 0;
    }

    public void ApplyFull(IEnumerable<(int ProductId, decimal Quantity, long LastEntryNo)> rows, DateTime now)
    {
        Reset();
        ApplyNew(rows);
        _fullLoadedAt = now;
    }

    public void ApplyNew(IEnumerable<(int ProductId, decimal Quantity, long LastEntryNo)> rows)
    {
        foreach (var row in rows)
        {
            _balances[row.ProductId] = _balances.GetValueOrDefault(row.ProductId) + row.Quantity;
            LastEntryNo = Math.Max(LastEntryNo, row.LastEntryNo);
        }
    }

    public decimal Get(int productId) => _balances.GetValueOrDefault(productId);

    /// <summary>Asks for a full read when the stock and the movement lines did not change by the same amount.</summary>
    public void Compare(decimal stockBefore, decimal stockNow, decimal movementBefore, decimal movementNow)
    {
        // Movement balances are rounded to whole units, so only a whole unit counts as a difference.
        if (Math.Abs((stockNow - stockBefore) - (movementNow - movementBefore)) >= 1m)
        {
            _recountWanted = true;
        }
    }
}

/// <summary>
/// Which days' sales to read on this sync: today only when its sales changed, and earlier days a few
/// at a time instead of a whole month in one go.
/// </summary>
internal sealed class SalesDayPlan
{
    public const int EarlierDaysPerSync = 2;
    public static readonly TimeSpan TodayAtLeastEvery = TimeSpan.FromMinutes(5);

    private readonly List<DateTime> _earlier = new();
    private (DateTime Day, string State, DateTime At)? _todaySent;

    /// <summary>What today's sales looked like on the last stock read; null when it is not known.</summary>
    public string? TodayState { get; set; }

    public void Reset()
    {
        _earlier.Clear();
        _todaySent = null;
        TodayState = null;
    }

    public void QueueEarlier(IEnumerable<DateTime> days)
    {
        foreach (var day in days)
        {
            if (!_earlier.Contains(day))
            {
                _earlier.Add(day);
            }
        }
    }

    public List<DateTime> Next(DateTime now)
    {
        var days = new List<DateTime>();
        if (TodayState is null
            || _todaySent is not { } sent
            || sent.Day != now.Date
            || sent.State != TodayState
            || now - sent.At >= TodayAtLeastEvery)
        {
            days.Add(now.Date);
        }
        days.AddRange(_earlier.Where(day => day != now.Date).Take(EarlierDaysPerSync));
        return days;
    }

    /// <summary>Marks a day as read and sent. A day that failed stays in the plan and is tried again.</summary>
    public void Done(DateTime day, DateTime now)
    {
        _earlier.Remove(day);
        if (day == now.Date && TodayState is not null)
        {
            _todaySent = (day, TodayState, now);
        }
    }
}
