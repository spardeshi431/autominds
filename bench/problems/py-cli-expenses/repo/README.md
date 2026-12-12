# expenses

Tiny expense-tracker CLI (Python 3.12, standard library only). Data lives in a JSON file.

## Install
    python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt

## Test
    .venv/bin/python -m pytest -q

## Run
CLI, not a server. Run from the repo root (no install needed):

    python3 -m expenses --db expenses.json add --amount 12.50 --category food --date 2026-12-01 --note lunch
    python3 -m expenses --db expenses.json list [--category food]

The data file is `--db PATH`, else `$EXPENSES_DB`, else `./expenses.json`.
Invalid input exits with code 2 and a message on stderr.
