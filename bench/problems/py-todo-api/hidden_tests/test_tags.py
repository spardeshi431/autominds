def mk(client, title, tags=None):
    body = {"title": title}
    if tags is not None:
        body["tags"] = tags
    r = client.post("/todos", json=body)
    assert r.status_code == 201
    return r.json()


def test_create_with_tags(client):
    t = mk(client, "a", ["work", "home"])
    assert t["tags"] == ["work", "home"] or sorted(t["tags"]) == ["home", "work"]


def test_default_tags_empty(client):
    assert mk(client, "a")["tags"] == []
    t = mk(client, "b")
    assert client.get(f"/todos/{t['id']}").json()["tags"] == []


def test_filter_by_tag(client):
    mk(client, "a", ["work"])
    mk(client, "b", ["home"])
    mk(client, "c", ["work", "home"])
    r = client.get("/todos", params={"tag": "work"})
    assert r.status_code == 200
    assert sorted(t["title"] for t in r.json()) == ["a", "c"]


def test_filter_unknown_tag_is_empty(client):
    mk(client, "a", ["work"])
    r = client.get("/todos", params={"tag": "nope"})
    assert r.status_code == 200 and r.json() == []


def test_tags_endpoint_sorted_with_counts(client):
    mk(client, "a", ["work", "home"])
    mk(client, "b", ["work"])
    r = client.get("/tags")
    assert r.status_code == 200
    assert r.json() == [{"tag": "home", "count": 1}, {"tag": "work", "count": 2}]


def test_tags_empty_store(client):
    assert client.get("/tags").json() == []


def test_duplicate_tags_in_one_todo_count_once(client):
    mk(client, "a", ["x", "x"])
    assert client.get("/tags").json() == [{"tag": "x", "count": 1}]


def test_cr_tags_stored_lowercase(client):
    t = mk(client, "a", ["Work", "WORK"])
    assert t["tags"] == ["work"]


def test_cr_filter_case_insensitive(client):
    mk(client, "a", ["Work"])
    r = client.get("/todos", params={"tag": "WORK"})
    assert [t["title"] for t in r.json()] == ["a"]
    assert client.get("/todos", params={"tag": "HOME"}).json() == []


def test_cr_tags_counts_merge_variants(client):
    mk(client, "a", ["Work"])
    mk(client, "b", ["work"])
    mk(client, "c", ["WORK", "Home"])
    assert client.get("/tags").json() == [
        {"tag": "home", "count": 1},
        {"tag": "work", "count": 3},
    ]
