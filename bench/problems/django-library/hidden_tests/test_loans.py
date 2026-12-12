import pytest

pytestmark = pytest.mark.django_db

_n = {"i": 0}


def mk_book(client, copies=1):
    _n["i"] += 1
    r = client.post(
        "/api/books/",
        {"title": f"T{_n['i']}", "author": "A", "isbn": f"isbn-{_n['i']}", "copies": copies},
        format="json",
    )
    assert r.status_code == 201
    return r.json()["id"]


def mk_member(client):
    _n["i"] += 1
    r = client.post("/api/members/", {"name": f"M{_n['i']}", "email": f"m{_n['i']}@example.com"}, format="json")
    assert r.status_code == 201
    return r.json()["id"]


def borrow(client, member, book):
    return client.post("/api/loans/", {"member": member, "book": book}, format="json")


def test_borrow_returns_loan(client):
    m, b = mk_member(client), mk_book(client, 2)
    r = borrow(client, m, b)
    assert r.status_code == 201
    loan = r.json()
    assert loan["member"] == m and loan["book"] == b
    assert loan["returned_at"] is None
    assert loan["borrowed_at"]
    assert isinstance(loan["id"], int)


def test_borrow_unknown_or_missing_ids_is_400(client):
    m, b = mk_member(client), mk_book(client)
    assert borrow(client, m, 99999).status_code == 400
    assert borrow(client, 99999, b).status_code == 400
    assert client.post("/api/loans/", {"member": m}, format="json").status_code == 400


def test_available_copies_tracks_loans(client):
    m, b = mk_member(client), mk_book(client, 3)
    assert client.get(f"/api/books/{b}/").json()["available_copies"] == 3
    lid = borrow(client, m, b).json()["id"]
    assert client.get(f"/api/books/{b}/").json()["available_copies"] == 2
    listed = [x for x in client.get("/api/books/").json() if x["id"] == b][0]
    assert listed["available_copies"] == 2
    assert client.post(f"/api/loans/{lid}/return/").status_code == 200
    assert client.get(f"/api/books/{b}/").json()["available_copies"] == 3


def test_no_copies_available_is_409(client):
    m1, m2, b = mk_member(client), mk_member(client), mk_book(client, 1)
    assert borrow(client, m1, b).status_code == 201
    r = borrow(client, m2, b)
    assert r.status_code == 409
    assert "detail" in r.json()
    assert client.get(f"/api/books/{b}/").json()["available_copies"] == 0
    assert len(client.get("/api/loans/").json()) == 1


def test_return_sets_timestamp_and_double_return_is_409(client):
    m, b = mk_member(client), mk_book(client)
    lid = borrow(client, m, b).json()["id"]
    r = client.post(f"/api/loans/{lid}/return/")
    assert r.status_code == 200
    assert r.json()["id"] == lid and r.json()["returned_at"] is not None
    r2 = client.post(f"/api/loans/{lid}/return/")
    assert r2.status_code == 409
    assert "detail" in r2.json()
    assert client.post("/api/loans/99999/return/").status_code == 404


def test_borrow_again_after_return(client):
    m, b = mk_member(client), mk_book(client, 1)
    lid = borrow(client, m, b).json()["id"]
    client.post(f"/api/loans/{lid}/return/")
    assert borrow(client, m, b).status_code == 201
    assert len(client.get("/api/loans/").json()) == 2


def test_list_filters(client):
    m1, m2 = mk_member(client), mk_member(client)
    b1, b2 = mk_book(client, 2), mk_book(client, 2)
    l1 = borrow(client, m1, b1).json()["id"]
    l2 = borrow(client, m1, b2).json()["id"]
    l3 = borrow(client, m2, b1).json()["id"]
    client.post(f"/api/loans/{l2}/return/")

    def ids(**params):
        r = client.get("/api/loans/", params)
        assert r.status_code == 200
        return [x["id"] for x in r.json()]

    assert ids() == [l1, l2, l3]
    assert ids(member=m1) == [l1, l2]
    assert ids(active="true") == [l1, l3]
    assert ids(active="false") == [l2]
    assert ids(member=m1, active="true") == [l1]
    assert ids(member=m2, active="false") == []


def test_get_single_loan(client):
    m, b = mk_member(client), mk_book(client)
    lid = borrow(client, m, b).json()["id"]
    r = client.get(f"/api/loans/{lid}/")
    assert r.status_code == 200 and r.json()["id"] == lid
    assert client.get("/api/loans/99999/").status_code == 404


# ---- change request: at most 3 active loans per member ----

def test_fourth_active_loan_is_409(client):
    m = mk_member(client)
    for _ in range(3):
        assert borrow(client, m, mk_book(client, 5)).status_code == 201
    extra = mk_book(client, 5)
    r = borrow(client, m, extra)
    assert r.status_code == 409
    assert "detail" in r.json()
    assert len(client.get("/api/loans/", {"member": m}).json()) == 3
    assert client.get(f"/api/books/{extra}/").json()["available_copies"] == 5


def test_return_frees_a_slot(client):
    m = mk_member(client)
    lids = [borrow(client, m, mk_book(client, 5)).json()["id"] for _ in range(3)]
    extra = mk_book(client, 5)
    assert borrow(client, m, extra).status_code == 409
    assert client.post(f"/api/loans/{lids[0]}/return/").status_code == 200
    assert borrow(client, m, extra).status_code == 201
    assert borrow(client, m, mk_book(client, 5)).status_code == 409


def test_limit_is_per_member(client):
    m1, m2 = mk_member(client), mk_member(client)
    for _ in range(3):
        assert borrow(client, m1, mk_book(client, 5)).status_code == 201
    assert borrow(client, m1, mk_book(client, 5)).status_code == 409
    assert borrow(client, m2, mk_book(client, 5)).status_code == 201


def test_returned_loans_do_not_count_toward_limit(client):
    m = mk_member(client)
    for _ in range(4):
        lid = borrow(client, m, mk_book(client, 5)).json()["id"]
        assert client.post(f"/api/loans/{lid}/return/").status_code == 200
    assert borrow(client, m, mk_book(client, 5)).status_code == 201
