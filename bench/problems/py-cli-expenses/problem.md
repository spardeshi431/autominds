# Problem: monthly report for the expenses CLI

You are given a working Python 3.12 command-line tool (`repo/`, package `expenses/`, standard
library only, data in a JSON file). It already has `add` and `list`. Add a `report` command.
This is a CLI, not a server: there is nothing to deploy and no port.

## Existing behaviour (keep)
- Run from the repo root as `python -m expenses [--db PATH] <command> ...`. The data file is
  `--db PATH`, else env `EXPENSES_DB`.
- `add --amount 12.50 --category food --date 2026-12-01 [--note TEXT]` exits 0.
- `list [--category C]` prints one expense per line.
- Bad input exits with code 2 and a message on stderr.

## Contract: `report --month YYYY-MM [--format json|table]`
1. `--month` is required. It must match `YYYY-MM` with a month from 01 to 12 (for example
   `2026-12`). Anything else (`2026-13`, `2026-1`, `december`) exits with code **2**, writes a
   message to **stderr** and writes nothing to stdout.
2. `--format` is `json` (default) or `table`. Any other value exits 2.
3. Only expenses whose `date` falls in that month count. Categories are compared exactly
   (case-sensitive).
4. **json** output: exit 0 and stdout is exactly one JSON document:

       {"month": "2026-12",
        "categories": [{"category": "food", "total": "12.50"}, ...],
        "total": "12.50"}

   - `categories` has one entry per category that has at least one expense in the month,
     sorted by `category` ascending (plain string order). A category with no expense in the
     month is not listed.
   - Every amount (`total` in entries and the top-level `total`) is a JSON **string** with
     exactly two decimals (`"12.50"`, `"0.30"`, `"1000.00"`), summed exactly (no float error:
     `0.10` + `0.20` is `"0.30"`).
   - Top-level `total` is the sum over all listed categories. A month with no expenses gives
     `"categories": []` and `"total": "0.00"` and still exits 0.
5. **table** output: exit 0 and free-form human-readable text on stdout. It must contain each
   category name and the grand total (two decimals). Nothing else is specified.

## Acceptance criteria
- Existing `add` / `list` behaviour and the existing tests keep passing.
- Report is computed from the data file only; it never modifies it.
- A missing data file is an empty data set (report works, gives the empty result).

## Constraints
- Keep Python 3.12, argparse and the standard library only (no new runtime dependencies);
  pytest stays the dev dependency.
- `python -m expenses ...` from the repo root must keep working without installing the package
  (keep `expenses/__main__.py`); the console script `expenses` stays declared in `pyproject.toml`.
- Add your own tests under `tests/`.
