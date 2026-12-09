import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture()
def client():
    c = TestClient(app)
    for t in c.get("/todos").json():
        c.delete(f"/todos/{t['id']}")
    return c
