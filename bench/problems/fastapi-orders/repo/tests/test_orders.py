def mk_product(client, price=100):
    return client.post("/products", json={"name": "p", "price_cents": price}).json()


def test_create_and_get_order(client):
    p = mk_product(client, 250)
    r = client.post("/orders", json={"items": [{"product_id": p["id"], "quantity": 2}]})
    assert r.status_code == 201
    o = r.json()
    assert o["status"] == "pending"
    assert o["items"] == [{"product_id": p["id"], "quantity": 2, "unit_price_cents": 250}]
    assert client.get(f"/orders/{o['id']}").json() == o
    assert len(client.get("/orders").json()) == 1


def test_order_validation(client):
    p = mk_product(client)
    assert client.post("/orders", json={"items": []}).status_code == 422
    assert client.post("/orders", json={"items": [{"product_id": p["id"], "quantity": 0}]}).status_code == 422
    assert client.post("/orders", json={"items": [{"product_id": 999, "quantity": 1}]}).status_code == 404
    assert client.get("/orders/999").status_code == 404
