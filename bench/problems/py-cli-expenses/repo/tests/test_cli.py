import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run(db, *args):
    env = {**os.environ, "EXPENSES_DB": str(db)}
    return subprocess.run(
        [sys.executable, "-m", "expenses", *args],
        cwd=ROOT, env=env, capture_output=True, text=True,
    )


def test_add_then_list(tmp_path):
    db = tmp_path / "db.json"
    r = run(db, "add", "--amount", "12.5", "--category", "food", "--date", "2026-12-01")
    assert r.returncode == 0
    r = run(db, "list")
    assert r.returncode == 0
    assert "food" in r.stdout and "12.50" in r.stdout


def test_list_filters_by_category(tmp_path):
    db = tmp_path / "db.json"
    run(db, "add", "--amount", "1", "--category", "food", "--date", "2026-12-01")
    run(db, "add", "--amount", "2", "--category", "fun", "--date", "2026-12-01")
    out = run(db, "list", "--category", "fun").stdout
    assert "fun" in out and "food" not in out


def test_bad_amount_exits_2(tmp_path):
    r = run(tmp_path / "db.json", "add", "--amount", "x", "--category", "a", "--date", "2026-12-01")
    assert r.returncode == 2 and r.stderr
