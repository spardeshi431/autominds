"""Services a repo's tests need, started by the factory for one run: a throwaway Postgres in Docker.

The database lives in a container named after the run, published on a free localhost port. The
connection settings go to every repo command (install, setup, tests, the deployed app) and to the
hands, never into the repo.
"""
from __future__ import annotations

import re
import shutil
import time
from pathlib import Path

from autominds.workspace.shell import Shell

PG_USER = "autominds"
PG_PASSWORD = "autominds"  # a local, throwaway database on 127.0.0.1 only
PG_DB = "app"
READY_TIMEOUT_S = 90
READY_POLL_S = 1.0
PULL_TIMEOUT_S = 600


class ServiceError(Exception):
    pass


def postgres_container(run_id: str, suffix: str = "") -> str:
    name = re.sub(r"[^a-zA-Z0-9_.-]", "-", f"autominds-pg-{run_id}{suffix}")
    return name[:120]


def postgres_env(port: int) -> dict[str, str]:
    url = f"postgresql://{PG_USER}:{PG_PASSWORD}@127.0.0.1:{port}/{PG_DB}"
    # test suites commonly reset their database and refuse one whose name does not end in _test
    return {"DATABASE_URL": url, "POSTGRES_URL": url, "TEST_DATABASE_URL": f"{url}_test",
            "PGHOST": "127.0.0.1", "PGPORT": str(port), "PGUSER": PG_USER,
            "PGPASSWORD": PG_PASSWORD, "PGDATABASE": PG_DB}


def _docker(shell: Shell, run_id: str, agent: str, cmd: str, timeout_s: int = 120):
    # the factory's own command, not the repo's: trusted, and always allowed to finish
    return shell.run(run_id, agent, cmd, Path.cwd(), timeout_s=timeout_s, trusted=True,
                     cancellable=False)


def start_postgres(shell: Shell, run_id: str, agent: str, image: str,
                   suffix: str = "") -> dict[str, str]:
    """A fresh Postgres for the run (any older container of the same name is removed first);
    returns the connection env. Raises ServiceError when Docker is missing or it never got ready."""
    if shutil.which("docker") is None:
        raise ServiceError("docker is not installed")
    name = postgres_container(run_id, suffix)
    _docker(shell, run_id, agent, f"docker rm -f {name}")
    res = _docker(shell, run_id, agent,
                  f"docker run -d --name {name} -e POSTGRES_USER={PG_USER} "
                  f"-e POSTGRES_PASSWORD={PG_PASSWORD} -e POSTGRES_DB={PG_DB} "
                  f"-p 127.0.0.1::5432 {image}", timeout_s=PULL_TIMEOUT_S)
    if res.exit_code != 0:
        raise ServiceError(f"docker run failed (exit {res.exit_code}): {res.output[-500:]}")
    res = _docker(shell, run_id, agent, f"docker port {name} 5432/tcp")
    m = re.search(r":(\d+)\s*$", res.output.strip().splitlines()[0] if res.output.strip() else "")
    if res.exit_code != 0 or not m:
        stop_postgres(shell, run_id, agent, suffix)
        raise ServiceError(f"no published port for {name}: {res.output[-300:]}")
    port = int(m.group(1))
    # over TCP inside the container: the image's first-boot server listens on the socket only
    probe = (f"docker exec {name} psql -h 127.0.0.1 -U {PG_USER} -d {PG_DB} -tAc 'select 1'")
    deadline = time.monotonic() + READY_TIMEOUT_S
    while time.monotonic() < deadline:
        if _docker(shell, run_id, agent, probe, timeout_s=30).exit_code == 0:
            # TEST_DATABASE_URL's database exists for a suite that does not create it (best effort)
            _docker(shell, run_id, agent, f"docker exec {name} psql -h 127.0.0.1 -U {PG_USER} "
                    f"-d {PG_DB} -tAc 'CREATE DATABASE {PG_DB}_test'", timeout_s=30)
            return postgres_env(port)
        time.sleep(READY_POLL_S)
    logs = _docker(shell, run_id, agent, f"docker logs --tail 30 {name}").output
    stop_postgres(shell, run_id, agent, suffix)
    raise ServiceError(f"postgres did not become ready in {READY_TIMEOUT_S}s: {logs[-500:]}")


def stop_postgres(shell: Shell, run_id: str, agent: str, suffix: str = "") -> None:
    if shutil.which("docker") is None:
        return
    _docker(shell, run_id, agent, f"docker rm -f {postgres_container(run_id, suffix)}")
