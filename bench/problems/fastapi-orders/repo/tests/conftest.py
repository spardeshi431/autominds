import os
import tempfile

_DIR = tempfile.mkdtemp(prefix="orders-tests-")
os.environ["DATABASE_URL"] = f"sqlite:///{_DIR}/test.db"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.db import Base, engine  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture()
def client():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    return TestClient(app)
