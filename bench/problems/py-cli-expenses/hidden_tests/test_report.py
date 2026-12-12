import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run(db, *args):
    env = {**os.environ, "EXPENSES_DB": str(db)}
    return subprocess.run(
        [sys.executable, "-m", "expenses", *args],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
    )


def add(db, amount, category, date, note=None):
    args = ["add", "--amount", amount, "--category", category, "--date", date]
    if note:
        args += ["--note", note]
    r = run(db, *args)
    assert r.returncode == 0, r.stderr


def report(db, month, *extra):
    r = run(db, "report", "--month", month, *extra)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def seed(db):
    add(db, "12.50", "food", "2026-12-01")
    add(db, "7.25", "food", "2026-12-31", "late")
    add(db, "30", "travel", "2026-12-15")
    add(db, "0.10", "books", "2026-12-02")
    add(db, "0.20", "books", "2026-12-03")
    add(db, "99.99", "food", "2026-11-30")   # other month
    add(db, "5.00", "food", "2027-01-01")    # other month


def test_report_json_totals_sorted(tmp_path):
    db = tmp_path / "db.json"
    seed(db)
    out = report(db, "2026-12")
    assert out["month"] == "2026-12"
    rows = [(c["category"], c["total"]) for c in out["categories"]]
    assert rows == [("books", "0.30"), ("food", "19.75"), ("travel", "30.00")]
    assert out["total"] == "50.05"


def test_report_json_is_default_format(tmp_path):
    db = tmp_path / "db.json"
    seed(db)
    assert report(db, "2026-12") == report(db, "2026-12", "--format", "json")


def test_report_other_month(tmp_path):
    db = tmp_path / "db.json"
    seed(db)
    out = report(db, "2026-11")
    assert [(c["category"], c["total"]) for c in out["categories"]] == [("food", "99.99")]
    assert out["total"] == "99.99"


def test_report_empty_month_and_missing_file(tmp_path):
    db = tmp_path / "none.json"
    out = report(db, "2026-12")
    assert out["month"] == "2026-12"
    assert out["categories"] == []
    assert out["total"] == "0.00"
    seed(db)
    out = report(db, "2025-01")
    assert out["categories"] == [] and out["total"] == "0.00"


def test_report_does_not_modify_data(tmp_path):
    db = tmp_path / "db.json"
    seed(db)
    before = db.read_bytes()
    report(db, "2026-12")
    assert db.read_bytes() == before


def test_report_amounts_are_two_decimal_strings(tmp_path):
    db = tmp_path / "db.json"
    add(db, "1000", "rent", "2026-12-01")
    out = report(db, "2026-12")
    assert out["categories"][0]["total"] == "1000.00"
    assert out["total"] == "1000.00"


def test_report_table_contains_categories_and_total(tmp_path):
    db = tmp_path / "db.json"
    seed(db)
    r = run(db, "report", "--month", "2026-12", "--format", "table")
    assert r.returncode == 0, r.stderr
    for needle in ("books", "food", "travel", "19.75", "50.05"):
        assert needle in r.stdout


def test_report_invalid_month_exits_2(tmp_path):
    db = tmp_path / "db.json"
    seed(db)
    assert run(db, "report", "--month", "2026-12").returncode == 0
    for bad in ("2026-13", "2026-1", "december", "2026-00"):
        r = run(db, "report", "--month", bad)
        assert r.returncode == 2, bad
        assert r.stderr.strip() != ""
        assert r.stdout.strip() == ""


def test_report_bad_format_and_missing_month_exit_2(tmp_path):
    db = tmp_path / "db.json"
    assert run(db, "report", "--month", "2026-12", "--format", "table").returncode == 0
    assert run(db, "report", "--month", "2026-12", "--format", "xml").returncode == 2
    assert run(db, "report").returncode == 2


# ---- change request: budgets ----

def budget(db, category, amount):
    return run(db, "budget", "set", category, amount)


def by_cat(out):
    return {c["category"]: c for c in out["categories"]}


def test_budget_fields_in_report(tmp_path):
    db = tmp_path / "db.json"
    seed(db)
    assert budget(db, "food", "100").returncode == 0
    assert budget(db, "travel", "29.99").returncode == 0
    assert budget(db, "unused", "5.00").returncode == 0
    out = report(db, "2026-12")
    cats = by_cat(out)
    assert list(cats) == ["books", "food", "travel"]  # budget-only category not listed
    assert cats["food"]["budget"] == "100.00" and cats["food"]["over_budget"] is False
    assert cats["travel"]["budget"] == "29.99" and cats["travel"]["over_budget"] is True
    assert cats["books"]["budget"] is None and cats["books"]["over_budget"] is False
    assert cats["food"]["total"] == "19.75"
    assert out["total"] == "50.05"


def test_budget_equal_is_not_over_and_overwrite(tmp_path):
    db = tmp_path / "db.json"
    seed(db)
    assert budget(db, "travel", "10").returncode == 0
    assert by_cat(report(db, "2026-12"))["travel"]["over_budget"] is True
    assert budget(db, "travel", "30.00").returncode == 0
    t = by_cat(report(db, "2026-12"))["travel"]
    assert t["budget"] == "30.00" and t["over_budget"] is False


def test_budget_applies_to_every_month_and_keeps_expenses(tmp_path):
    db = tmp_path / "db.json"
    seed(db)
    assert budget(db, "food", "50").returncode == 0
    add(db, "1.00", "food", "2026-12-05")  # add still works after budgets exist
    nov = by_cat(report(db, "2026-11"))["food"]
    assert nov["total"] == "99.99" and nov["budget"] == "50.00" and nov["over_budget"] is True
    assert by_cat(report(db, "2026-12"))["food"]["total"] == "20.75"
    assert "food" in run(db, "list").stdout


def test_budget_invalid_amount_exits_2(tmp_path):
    db = tmp_path / "db.json"
    assert budget(db, "food", "10.5").returncode == 0
    for bad in ("abc", "0", "-5"):
        r = budget(db, "food", bad)
        assert r.returncode == 2, bad
        assert r.stderr.strip() != ""
