namespace LoraMain;

/// <summary>One product as one branch has it. Values are keyed by lower-case column name.</summary>
public sealed record BranchProduct(int Slot, int ProductId, Dictionary<string, string?> Values)
{
    public string Name => Values.GetValueOrDefault("productdesc") ?? "";
    public bool Active => Values.GetValueOrDefault("isactive") == "1";
}

public sealed record MergedProduct(int MainId, BranchProduct Source, bool Active);

/// <summary>
/// A till database has one name per product number. Branches that share products use the same
/// numbers, but a branch with its own products can use a number for something else. Such a product
/// gets its own number on Main, and keeps it, so names and stock never mix.
/// </summary>
public static class ProductMerge
{
    public const int FirstOwnNumber = 1_500_000_000;

    public static string Clean(string name) =>
        string.Join(' ', name.Split((char[]?)null, StringSplitOptions.RemoveEmptyEntries)).ToUpperInvariant();

    /// <summary>Adds numbers for clashing products to <paramref name="numbers"/>; returns the branches that got new ones.</summary>
    public static HashSet<int> AssignNumbers(IReadOnlyList<BranchProduct> products, ISet<int> ownSlots, Dictionary<(int Slot, int ProductId), int> numbers)
    {
        var changed = new HashSet<int>();
        var names = products.Where(product => !ownSlots.Contains(product.Slot))
            .GroupBy(product => product.ProductId)
            .ToDictionary(group => group.Key, group => Clean(Pick(group).Name));
        var next = numbers.Count == 0 ? FirstOwnNumber : numbers.Values.Max() + 1;
        foreach (var product in products.Where(product => ownSlots.Contains(product.Slot)).OrderBy(product => product.Slot).ThenBy(product => product.ProductId))
        {
            if (numbers.ContainsKey((product.Slot, product.ProductId)))
            {
                continue;
            }
            var name = Clean(product.Name);
            if (names.TryAdd(product.ProductId, name) || names[product.ProductId] == name)
            {
                continue;
            }
            numbers[(product.Slot, product.ProductId)] = next++;
            changed.Add(product.Slot);
        }
        return changed;
    }

    public static List<MergedProduct> Merge(IEnumerable<BranchProduct> products, ISet<int> ownSlots, Dictionary<(int Slot, int ProductId), int> numbers) =>
        products.GroupBy(product => numbers.GetValueOrDefault((product.Slot, product.ProductId), product.ProductId))
            .Select(group =>
            {
                var sharing = group.Where(product => !ownSlots.Contains(product.Slot)).ToList();
                return new MergedProduct(group.Key, Pick(sharing.Count > 0 ? sharing : group), group.Any(product => product.Active));
            })
            .OrderBy(product => product.MainId).ToList();

    // While a new name is still reaching the branches they disagree: use the name most of them have.
    private static BranchProduct Pick(IEnumerable<BranchProduct> products) =>
        products.GroupBy(product => Clean(product.Name))
            .OrderByDescending(group => group.Count(product => product.Active)).ThenByDescending(group => group.Count()).ThenBy(group => group.Min(product => product.Slot))
            .First()
            .OrderByDescending(product => product.Active).ThenBy(product => product.Slot).First();
}
