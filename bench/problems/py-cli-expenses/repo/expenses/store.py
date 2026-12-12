"""JSON-file storage. Amounts are kept as strings with two decimals."""

import json
import os
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

CENT = Decimal("0.01")


def db_path(arg: str | None) -> Path:
    return Path(arg or os.environ.get("EXPENSES_DB") or "expenses.json")


def parse_amount(text: str) -> Decimal:
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise ValueError(f"invalid amount: {text!r}") from None
    if not value.is_finite() or value <= 0:
        raise ValueError(f"amount must be positive: {text!r}")
    return value.quantize(CENT)


def parse_date(text: str) -> str:
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        raise ValueError(f"invalid date: {text!r} (want YYYY-MM-DD)") from None


def load(path: Path) -> dict:
    if not path.exists():
        return {"expenses": []}
    return json.loads(path.read_text())


def save(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2))


def add_expense(data: dict, amount: Decimal, category: str, day: str, note: str = "") -> dict:
    item = {"amount": str(amount), "category": category, "date": day, "note": note}
    data["expenses"].append(item)
    return item


def list_expenses(data: dict, category: str | None = None) -> list[dict]:
    items = [e for e in data["expenses"] if category is None or e["category"] == category]
    return sorted(items, key=lambda e: e["date"])
