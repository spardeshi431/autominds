"""The CLI uses the active (portal) model set, except `bench --models PATH`."""
import shutil

import httpx
import yaml
from typer.testing import CliRunner

from autominds import cli
from autominds.app import apply_portal_models, create_app
from autominds.config import load_config
from autominds.modelset import provider_env_name
from tests.conftest import REPO_ROOT

KEY = "sk-CLI-SECRET-9876"
BASE = "https://llm.example.test/v1"


def _cli_env(tmp_path, monkeypatch):
    conf = tmp_path / "conf"
    shutil.copytree(REPO_ROOT / "config", conf)
    f = conf / "factory.yaml"
    f.write_text(f.read_text().replace("data_dir: data", f"data_dir: {tmp_path / 'data'}", 1)
                 .replace("runs_dir: runs", f"runs_dir: {tmp_path / 'runs'}", 1))
    monkeypatch.setenv("AUTOMINDS_CONFIG", str(conf))
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(provider_env_name("acme"), raising=False)
    return tmp_path / "data"


def _write_portal_set(data):
    data.mkdir(parents=True, exist_ok=True)
    (data / "models.local.yaml").write_text(yaml.safe_dump({
        "providers": {"acme": {"base_url": BASE, "api_key_env": provider_env_name("acme")}},
        "models": {"big": {"provider": "acme", "model_id": "qwen3-coder-480b", "family": "qwen",
                           "open_weight": True}},
        "roles": {"developer": ["big"]}}))
    (data / "secrets.env").write_text(f"{provider_env_name('acme')}={KEY}\n")


def test_models_test_uses_the_portal_set(tmp_path, monkeypatch, respx_mock):
    data = _cli_env(tmp_path, monkeypatch)
    _write_portal_set(data)
    route = respx_mock.post(f"{BASE}/chat/completions").mock(return_value=httpx.Response(
        200, json={"choices": [{"message": {"content": "ok"}}],
                   "usage": {"prompt_tokens": 3, "completion_tokens": 1}}))
    res = CliRunner().invoke(cli.app, ["models", "test", "big"])
    monkeypatch.delenv(provider_env_name("acme"), raising=False)
    assert res.exit_code == 0, res.output
    assert route.calls.last.request.headers["authorization"] == f"Bearer {KEY}"
    assert KEY not in res.output


def test_bench_models_path_keeps_that_set(tmp_path, monkeypatch):
    from autominds import bench as bench_mod
    data = _cli_env(tmp_path, monkeypatch)
    _write_portal_set(data)
    prob = tmp_path / "prob" / "p1"
    prob.mkdir(parents=True)
    (prob / "problem.yaml").write_text("name: p1\n")
    alt = tmp_path / "alt.yaml"
    alt.write_text((tmp_path / "conf" / "models.yaml").read_text())
    seen = {}

    def fake_run(state, problem, profile):
        seen["models"] = list(state.cfg.models.models)
        return bench_mod.BenchResult(problem="p1", profile=profile, run_id="r", status="done",
                                     hidden_passed=1, hidden_total=1, tokens=1, cost_usd=0.0,
                                     duration_s=1)

    monkeypatch.setattr(bench_mod, "load_problem", lambda d: type("P", (), {"name": "p1"})())
    monkeypatch.setattr(bench_mod, "run_problem", fake_run)
    res = CliRunner().invoke(cli.app, ["bench", "--problems", "prob/*", "--models", str(alt),
                                       "--port", "18769"])
    assert res.exit_code == 0, res.output
    assert "big" not in seen["models"]
    assert seen["models"] == list(load_config(tmp_path / "conf").models.models)


def test_apply_portal_models_reports_a_bad_overlay(tmp_path, monkeypatch):
    data = _cli_env(tmp_path, monkeypatch)
    data.mkdir(parents=True)
    (data / "models.local.yaml").write_text("models: [not, a, mapping")
    cfg = load_config(tmp_path / "conf")
    app = create_app(cfg, recover=False)
    assert app.state.model_source == "config"
    assert apply_portal_models(cfg) is False
    msgs = [e["summary"] for e in app.state.db.query("SELECT summary FROM events WHERE run_id='system'")]
    assert any("models.local.yaml ignored" in m for m in msgs)
