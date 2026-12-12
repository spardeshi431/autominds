import pytest

pytestmark = pytest.mark.django_db


def test_book_crud(client):
    r = client.post("/api/books/", {"title": "Dune", "author": "Herbert", "isbn": "111", "copies": 2}, format="json")
    assert r.status_code == 201
    bid = r.json()["id"]
    assert client.get(f"/api/books/{bid}/").json()["title"] == "Dune"
    assert client.patch(f"/api/books/{bid}/", {"copies": 5}, format="json").json()["copies"] == 5
    assert client.delete(f"/api/books/{bid}/").status_code == 204
    assert client.get(f"/api/books/{bid}/").status_code == 404


def test_duplicate_isbn_rejected(client):
    body = {"title": "A", "author": "B", "isbn": "222", "copies": 1}
    assert client.post("/api/books/", body, format="json").status_code == 201
    assert client.post("/api/books/", body, format="json").status_code == 400


def test_member_create_and_list(client):
    r = client.post("/api/members/", {"name": "Ann", "email": "ann@example.com"}, format="json")
    assert r.status_code == 201
    assert [m["name"] for m in client.get("/api/members/").json()] == ["Ann"]
