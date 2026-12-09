import pytest

from autominds.db import DB
from autominds.events import EventBus


@pytest.fixture
def db(tmp_path):
    d = DB(tmp_path / "test.db")
    d.migrate()
    yield d
    d.close()


@pytest.fixture
def bus(db, tmp_path):
    return EventBus(db, tmp_path / "runs")
