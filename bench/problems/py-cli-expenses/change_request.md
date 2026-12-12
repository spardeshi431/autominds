# Change request (from the organizers)

Product update: per-category **budgets**.

1. New command `budget set <category> <amount>`: stores a budget for that category in the
   **same data file** as the expenses (`--db` / `EXPENSES_DB`). `<amount>` is validated like
   `add --amount` (positive decimal; invalid exits 2 with a message on stderr). Setting a
   category again overwrites its budget. Exit 0 on success. A budget applies to every month.
   Existing expenses and the `add` / `list` commands must keep working on data files that
   have no budgets yet.
2. `report --format json` entries gain two fields. Each entry becomes

       {"category": "food", "total": "12.50", "budget": "100.00", "over_budget": false}

   - `budget`: the category's budget as a two-decimal string, or `null` if none is set.
   - `over_budget`: `true` only when a budget is set and the category's month `total` is
     strictly greater than it; otherwise `false` (also when `budget` is `null`).
   - Categories that have a budget but no expense in the month are still not listed.
   - The top-level `month`, `categories` ordering and `total` are unchanged.
