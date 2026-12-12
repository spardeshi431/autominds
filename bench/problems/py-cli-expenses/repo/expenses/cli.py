import argparse
import sys

from expenses import store


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="expenses")
    p.add_argument("--db", help="path of the JSON data file (default: $EXPENSES_DB or expenses.json)")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add", help="record an expense")
    a.add_argument("--amount", required=True)
    a.add_argument("--category", required=True)
    a.add_argument("--date", required=True)
    a.add_argument("--note", default="")
    ls = sub.add_parser("list", help="list expenses ordered by date")
    ls.add_argument("--category")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    path = store.db_path(args.db)
    try:
        data = store.load(path)
        if args.cmd == "add":
            item = store.add_expense(
                data, store.parse_amount(args.amount), args.category,
                store.parse_date(args.date), args.note,
            )
            store.save(path, data)
            print(f"added {item['amount']} {item['category']} {item['date']}")
        elif args.cmd == "list":
            for e in store.list_expenses(data, args.category):
                print(f"{e['date']}\t{e['category']}\t{e['amount']}\t{e['note']}")
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0
