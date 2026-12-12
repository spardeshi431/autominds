import importlib
import os
import sys

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path):
    """A fresh app on a fresh sqlite file for every test."""
    os.environ["DATABASE_URL"] = f"sqlite:///{tmp_path}/hidden.db"
    for name in [m for m in sys.modules if m == "app" or m.startswith("app.")]:
        del sys.modules[name]
    importlib.invalidate_caches()
    main = importlib.import_module("app.main")
    with TestClient(main.app) as c:
        yield c
