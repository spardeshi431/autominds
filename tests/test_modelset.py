import os
import stat
import threading

import pytest
from fastapi.testclient import TestClient

from autominds.app import create_app
from autominds.config import ModelsConfig, load_config
from autominds.modelset import (
    delete_overlay, key_hint, load_overlay, load_secrets, overlay_path, provider_env_name,
    save_secret, write_overlay,
)
from tests.conftest import REPO_ROOT


def _mc(prefix: str, competition_mode: bool = True) -> ModelsConfig:
    return ModelsConfig(
        competition_mode=competition_mode,
        providers={"p": {"base_url": "http://x/v1", "api_key_env": "AUTOMINDS_KEY_P"}},
        models={f"{prefix}1": {"provider": "p", "model_id": f"{prefix}-id", "open_weight": True,
                               "family": "f"}},
        roles={"developer": [f"{prefix}1"]},
    )


@pytest.fixture
def tmp_cfg(tmp_path):
    cfg = load_config(REPO_ROOT / "config")
    cfg.factory.data_dir = tmp_path / "data"
    cfg.factory.runs_dir = tmp_path / "runs"
    return cfg


def test_replace_with_swaps_in_place_and_keeps_competition_mode():
    a, b = _mc("a", True), _mc("b", False)
    ident = id(a)
    a.replace_with(b)
    assert id(a) == ident
    assert list(a.models) == ["b1"] and a.roles == {"developer": ["b1"]}
    assert a.competition_mode is True


def test_ladder_skips_unknown_keys():
    mc = _mc("m")
    mc.roles = {"developer": ["ghost", "m1"]}
    assert mc.ladder("developer") == ["m1"]


def test_swap_while_reading_never_keyerror():
    a, b = _mc("a"), _mc("b")
    live = _mc("a")
    errors = []

    def swapper():
        for i in range(200):
            live.replace_with(b if i % 2 == 0 else a)

    t = threading.Thread(target=swapper)
    t.start()
    try:
        for _ in range(2000):
            try:
                for k in live.ladder("developer"):
                    try:
                        live.resolve(k)
                    except KeyError:
                        pass  # a swap between ladder() and resolve() is an UnknownModel, tolerated
            except Exception as e:  # noqa: BLE001
                errors.append(e)
    finally:
        t.join()
    assert errors == []


def test_secrets_roundtrip_mode_0600_and_env(tmp_path, monkeypatch):
    monkeypatch.delenv("AUTOMINDS_KEY_ACME", raising=False)
    monkeypatch.setenv("OTHER_VAR", "keep")
    name = provider_env_name("acme-1")
    assert name == "AUTOMINDS_KEY_ACME_1"
    monkeypatch.delenv(name, raising=False)
    save_secret(tmp_path, name, "sk-secret-1234")
    save_secret(tmp_path, name, "sk-secret-5678")
    f = tmp_path / "secrets.env"
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert os.environ[name] == "sk-secret-5678"
    assert f.read_text().count(name) == 1
    with f.open("a") as fh:
        fh.write("OTHER_VAR=evil\n")
    monkeypatch.delenv(name)
    load_secrets(tmp_path)
    assert os.environ[name] == "sk-secret-5678"
    assert os.environ["OTHER_VAR"] == "keep"
    assert key_hint(name) == "…5678"
    monkeypatch.delenv(name)
    assert key_hint(name) is None


def test_overlay_roundtrip_without_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOMINDS_KEY_P", "sk-topsecret")
    mc = _mc("a")
    assert load_overlay(tmp_path, mc) is None
    write_overlay(tmp_path, mc)
    assert overlay_path(tmp_path) == tmp_path / "models.local.yaml"
    text = overlay_path(tmp_path).read_text()
    assert "sk-topsecret" not in text and "competition_mode" not in text
    got = load_overlay(tmp_path, _mc("zzz", False))
    assert got.models == mc.models and got.roles == mc.roles and got.providers == mc.providers
    assert got.competition_mode is False
    delete_overlay(tmp_path)
    delete_overlay(tmp_path)
    assert load_overlay(tmp_path, mc) is None


def test_invalid_overlay_raises_value_error(tmp_path):
    overlay_path(tmp_path).write_text(
        "providers: {}\nmodels:\n  m:\n    provider: nope\n    model_id: x\n"
        "    open_weight: true\n    family: f\nroles: {}\n")
    with pytest.raises(ValueError):
        load_overlay(tmp_path, _mc("a"))


def test_create_app_prefers_overlay(tmp_cfg, monkeypatch):
    monkeypatch.delenv("AUTOMINDS_KEY_P", raising=False)
    d = tmp_cfg.factory.data_dir
    write_overlay(d, _mc("ov"))
    save_secret(d, "AUTOMINDS_KEY_P", "sk-abcd")
    monkeypatch.delenv("AUTOMINDS_KEY_P")
    app = create_app(tmp_cfg, recover=False)
    with TestClient(app):
        m = app.state.cfg.models
        assert list(m.models) == ["ov1"]
        assert app.state.gateway.cfg is m and app.state.orchestrator.cfg.models is m
        assert os.environ["AUTOMINDS_KEY_P"] == "sk-abcd"
    monkeypatch.delenv("AUTOMINDS_KEY_P", raising=False)


def test_create_app_invalid_overlay_falls_back(tmp_cfg):
    d = tmp_cfg.factory.data_dir
    d.mkdir(parents=True)
    overlay_path(d).write_text("models: [oops")
    before = list(tmp_cfg.models.models)
    app = create_app(tmp_cfg, recover=False)
    assert list(app.state.cfg.models.models) == before
    rows = app.state.db.query("SELECT type FROM events WHERE run_id='system'")
    assert [r["type"] for r in rows] == ["error"]
