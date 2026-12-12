"""Test helpers: a run's target is pushed only once a person approved a push of it."""
from autominds.db import now_iso


def approve_push(db, rid: str) -> None:
    """As if a person approved a push of the run in the portal (deliveries row `succeeded`)."""
    db.insert("deliveries", run_id=rid, kind="push", status="succeeded", requested_at=now_iso(),
              requested_by="factory", decided_at=now_iso(), decided_by="tester@example.com",
              detail_json="{}", result_json="{}")


def pushes_approved(env) -> None:
    """Every run `env.orch` creates from now on has an approved push from the start."""
    real = env.orch.create_run

    def create_run(*a, **kw):
        rid = real(*a, **kw)
        approve_push(env.db, rid)
        return rid

    env.orch.create_run = create_run
