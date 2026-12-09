def test_create_todo(client):
    r = client.post("/todos", json={"title": "write"})
    assert r.status_code == 201
    assert r.json() == {"id": 1, "title": "write", "done": False}


def test_create_requires_title(client):
    assert client.post("/todos", json={}).status_code == 422


def test_list_todos(client):
    client.post("/todos", json={"title": "a"})
    client.post("/todos", json={"title": "b"})
    assert [t["title"] for t in client.get("/todos").json()] == ["a", "b"]


def test_get_todo(client):
    client.post("/todos", json={"title": "a"})
    assert client.get("/todos/1").json()["title"] == "a"


def test_get_missing_is_404(client):
    assert client.get("/todos/99").status_code == 404


def test_update_todo(client):
    client.post("/todos", json={"title": "a"})
    r = client.patch("/todos/1", json={"done": True})
    assert r.status_code == 200
    assert r.json()["done"] is True


def test_delete_todo(client):
    client.post("/todos", json={"title": "a"})
    assert client.delete("/todos/1").status_code == 204
    assert client.get("/todos/1").status_code == 404


def test_delete_missing_is_404(client):
    assert client.delete("/todos/99").status_code == 404
