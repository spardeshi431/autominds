def test_product_crud(client):
    r = client.post("/products", json={"name": "pen", "price_cents": 150})
    assert r.status_code == 201
    p = r.json()
    assert p["name"] == "pen" and p["price_cents"] == 150
    assert client.get(f"/products/{p['id']}").json() == p
    r = client.put(f"/products/{p['id']}", json={"name": "pen2", "price_cents": 200})
    assert r.json()["name"] == "pen2"
    assert [x["id"] for x in client.get("/products").json()] == [p["id"]]
    assert client.delete(f"/products/{p['id']}").status_code == 204
    assert client.get(f"/products/{p['id']}").status_code == 404


def test_invalid_product(client):
    assert client.post("/products", json={"name": "x", "price_cents": -1}).status_code == 422
