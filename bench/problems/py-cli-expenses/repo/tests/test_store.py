from decimal import Decimal

import pytest

from expenses import store


def test_parse_amount_quantizes():
    assert str(store.parse_amount("12.5")) == "12.50"


@pytest.mark.parametrize("bad", ["abc", "0", "-3", "nan"])
def test_parse_amount_rejects(bad):
    with pytest.raises(ValueError):
        store.parse_amount(bad)


def test_add_and_list_sorted_by_date():
    data = {"expenses": []}
    store.add_expense(data, Decimal("5.00"), "food", "2026-12-02")
    store.add_expense(data, Decimal("3.00"), "fun", "2026-12-01")
    assert [e["date"] for e in store.list_expenses(data)] == ["2026-12-01", "2026-12-02"]
    assert len(store.list_expenses(data, "food")) == 1
