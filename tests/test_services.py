import shutil
import subprocess

import pytest

from autominds.workspace import services
from autominds.workspace.services import (ServiceError, postgres_container, postgres_env,
                                          start_postgres, stop_postgres)
from autominds.workspace.shell import Shell


@pytest.fixture
def shell(db, bus):
    return Shell(db, bus, [])


def test_postgres_env_and_container_name():
    env = postgres_env(5999)
    assert env["DATABASE_URL"] == "postgresql://autominds:autominds@127.0.0.1:5999/app"
    assert env["PGPORT"] == "5999" and env["PGDATABASE"] == "app"
    # test suites commonly refuse to reset a database whose name does not end in _test
    assert env["TEST_DATABASE_URL"] == "postgresql://autominds:autominds@127.0.0.1:5999/app_test"
    assert postgres_container("r-1/x y", "-eval") == "autominds-pg-r-1-x-y-eval"


def test_start_without_docker_raises(shell, monkeypatch):
    monkeypatch.setattr(services.shutil, "which", lambda _: None)
    with pytest.raises(ServiceError, match="docker is not installed"):
        start_postgres(shell, "r1", "scout", "postgres:15")


def _docker_with(image: str) -> bool:
    if shutil.which("docker") is None:
        return False
    r = subprocess.run(["docker", "image", "inspect", image], capture_output=True)
    return r.returncode == 0


@pytest.mark.skipif(not _docker_with("postgres:15"), reason="needs docker and the postgres:15 image")
def test_start_query_and_stop_a_real_postgres(shell, tmp_path):
    run_id = "svc-test"
    try:
        env = start_postgres(shell, run_id, "scout", "postgres:15")
        out = subprocess.run(
            ["docker", "exec", postgres_container(run_id), "psql", "-h", "127.0.0.1", "-U",
             env["PGUSER"], "-d", env["PGDATABASE"], "-tAc", "select 41 + 1"],
            capture_output=True, text=True)
        assert out.stdout.strip() == "42"
        test_db = env["TEST_DATABASE_URL"].rsplit("/", 1)[1]
        made = subprocess.run(
            ["docker", "exec", postgres_container(run_id), "psql", "-h", "127.0.0.1", "-U",
             env["PGUSER"], "-d", test_db, "-tAc", "select 1"], capture_output=True, text=True)
        assert made.stdout.strip() == "1"  # the test database is there for the suite
        # the published port answers on the host
        import socket
        with socket.create_connection(("127.0.0.1", int(env["PGPORT"])), timeout=5):
            pass
    finally:
        stop_postgres(shell, run_id, "scout")
    gone = subprocess.run(["docker", "inspect", postgres_container(run_id)], capture_output=True)
    assert gone.returncode != 0
