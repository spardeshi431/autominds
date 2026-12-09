import pytest
from fastapi.testclient import TestClient

from app import main


@pytest.fixture()
def client():
    main._todos.clear()
    main._next_id = 1
    return TestClient(main.app)
