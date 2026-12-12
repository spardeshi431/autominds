def product(client, price=100, stock=10, name="p"):
    r = client.post("/products", json={"name": name, "price_cents": price, "stock": stock})
    assert r.status_code == 201
    return r.json()


def place(client, *lines, **extra):
    items = [{"product_id": p["id"], "quantity": q} for p, q in lines]
    return client.post("/orders", json={"items": items, **extra})


def stock(client, p):
    return client.get(f"/products/{p['id']}").json()["stock"]


# ---- 1. stock ----

def test_stock_default_zero_and_visible(client):
    r = client.post("/products", json={"name": "a", "price_cents": 5})
    assert r.status_code == 201 and r.json()["stock"] == 0
    p = product(client, stock=7)
    assert p["stock"] == 7 and stock(client, p) == 7
    assert client.post("/products", json={"name": "a", "price_cents": 5, "stock": -1}).status_code == 422


def test_order_decrements_stock(client):
    a, b = product(client, stock=5), product(client, stock=4)
    assert place(client, (a, 2), (b, 4)).status_code == 201
    assert (stock(client, a), stock(client, b)) == (3, 0)


def test_insufficient_stock_is_409_and_atomic(client):
    a, b = product(client, stock=3), product(client, stock=1)
    r = place(client, (a, 2), (b, 2))
    assert r.status_code == 409 and "detail" in r.json()
    assert (stock(client, a), stock(client, b)) == (3, 1)
    assert client.get("/orders").json()["total"] == 0
    # same product on two lines is summed
    assert place(client, (a, 2), (a, 2)).status_code == 409
    assert stock(client, a) == 3
    assert place(client, (a, 3)).status_code == 201 and stock(client, a) == 0


# ---- 2. lifecycle ----

def test_happy_path_pay_ship(client):
    p = product(client)
    o = place(client, (p, 1)).json()
    assert o["status"] == "pending"
    r = client.post(f"/orders/{o['id']}/pay")
    assert r.status_code == 200 and r.json()["status"] == "paid" and r.json()["id"] == o["id"]
    r = client.post(f"/orders/{o['id']}/ship")
    assert r.status_code == 200 and r.json()["status"] == "shipped"
    assert client.get(f"/orders/{o['id']}").json()["status"] == "shipped"


def test_invalid_transitions_409(client):
    p = product(client)
    oid = place(client, (p, 1)).json()["id"]
    assert client.post(f"/orders/{oid}/ship").status_code == 409
    client.post(f"/orders/{oid}/pay")
    r = client.post(f"/orders/{oid}/pay")
    assert r.status_code == 409 and "detail" in r.json()
    client.post(f"/orders/{oid}/ship")
    assert client.post(f"/orders/{oid}/cancel").status_code == 409
    assert client.post(f"/orders/{oid}/pay").status_code == 409
    assert client.get(f"/orders/{oid}").json()["status"] == "shipped"


def test_cancel_restores_stock(client):
    p = product(client, stock=5)
    pending = place(client, (p, 2)).json()["id"]
    paid = place(client, (p, 3)).json()["id"]
    client.post(f"/orders/{paid}/pay")
    assert stock(client, p) == 0
    assert client.post(f"/orders/{pending}/cancel").json()["status"] == "cancelled"
    assert stock(client, p) == 2
    assert client.post(f"/orders/{paid}/cancel").json()["status"] == "cancelled"
    assert stock(client, p) == 5
    assert client.post(f"/orders/{paid}/cancel").status_code == 409
    assert stock(client, p) == 5
    assert client.post(f"/orders/{pending}/pay").status_code == 409


def test_unknown_order_404(client):
    oid = place(client, (product(client), 1)).json()["id"]
    assert client.post(f"/orders/{oid}/pay").status_code == 200
    for action in ("pay", "ship", "cancel"):
        assert client.post(f"/orders/9999/{action}").status_code == 404


# ---- 3. listing ----

def test_list_shape_and_order(client):
    p = product(client, stock=50)
    assert client.get("/orders").json() == {"items": [], "total": 0}
    ids = [place(client, (p, 1)).json()["id"] for _ in range(3)]
    body = client.get("/orders").json()
    assert body["total"] == 3 and [o["id"] for o in body["items"]] == ids


def test_list_pagination_and_defaults(client):
    p = product(client, stock=100)
    ids = [place(client, (p, 1)).json()["id"] for _ in range(23)]
    body = client.get("/orders").json()
    assert body["total"] == 23 and [o["id"] for o in body["items"]] == ids[:20]
    body = client.get("/orders", params={"limit": 5, "offset": 20}).json()
    assert body["total"] == 23 and [o["id"] for o in body["items"]] == ids[20:]
    assert client.get("/orders", params={"offset": 99}).json()["items"] == []


def test_list_status_filter_and_validation(client):
    p = product(client, stock=50)
    ids = [place(client, (p, 1)).json()["id"] for _ in range(4)]
    client.post(f"/orders/{ids[0]}/pay")
    client.post(f"/orders/{ids[2]}/pay")
    client.post(f"/orders/{ids[3]}/cancel")
    body = client.get("/orders", params={"status": "paid"}).json()
    assert body["total"] == 2 and [o["id"] for o in body["items"]] == [ids[0], ids[2]]
    body = client.get("/orders", params={"status": "pending", "limit": 1}).json()
    assert body["total"] == 1 and [o["id"] for o in body["items"]] == [ids[1]]
    assert client.get("/orders", params={"status": "cancelled"}).json()["total"] == 1
    for bad in ({"status": "bogus"}, {"limit": 0}, {"limit": 101}, {"offset": -1}):
        assert client.get("/orders", params=bad).status_code == 422


# ---- 4. totals ----

def test_total_cents(client):
    a, b = product(client, price=250), product(client, price=99)
    o = place(client, (a, 2), (b, 3)).json()
    assert o["total_cents"] == 2 * 250 + 3 * 99
    assert client.get(f"/orders/{o['id']}").json()["total_cents"] == 797
    assert client.get("/orders").json()["items"][0]["total_cents"] == 797


# ---- change request: discount codes ----

def test_save10_discount(client):
    p = product(client, price=333)
    r = place(client, (p, 1), discount_code="SAVE10")
    assert r.status_code == 201
    o = r.json()
    assert o["discount_cents"] == 33 and o["total_cents"] == 300
    got = client.get(f"/orders/{o['id']}").json()
    assert got["discount_cents"] == 33 and got["total_cents"] == 300


def test_no_code_means_zero_discount(client):
    p = product(client, price=200)
    o = place(client, (p, 2)).json()
    assert o["discount_cents"] == 0 and o["total_cents"] == 400
    o = place(client, (p, 1), discount_code=None).json()
    assert o["discount_cents"] == 0 and o["total_cents"] == 200


def test_unknown_code_422_changes_nothing(client):
    p = product(client, stock=5)
    for code in ("FREE", "save10", ""):
        r = place(client, (p, 1), discount_code=code)
        assert r.status_code == 422 and "detail" in r.json()
    assert stock(client, p) == 5
    assert client.get("/orders").json()["total"] == 0


def test_discount_with_stock_and_cancel(client):
    p = product(client, price=1005, stock=4)
    o = place(client, (p, 3), discount_code="SAVE10").json()
    assert o["discount_cents"] == 301 and o["total_cents"] == 3015 - 301
    assert stock(client, p) == 1
    assert place(client, (p, 2), discount_code="SAVE10").status_code == 409
    assert client.post(f"/orders/{o['id']}/cancel").status_code == 200
    assert stock(client, p) == 4
    listed = client.get("/orders").json()["items"][0]
    assert listed["discount_cents"] == 301 and listed["status"] == "cancelled"
