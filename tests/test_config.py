from pathlib import Path

import pytest

from autominds.config import ModelNotAllowed, load_config

REPO_CONFIG = Path(__file__).resolve().parent.parent / "config"


def test_load_config_reads_all_three_files():
    cfg = load_config(REPO_CONFIG)
    assert cfg.factory.port == 8100
    assert cfg.factory.limits.max_fix_attempts == 3
    assert cfg.factory.clock.freeze_at == "15:30"
    assert cfg.status.interval_s == 60  # the Factory Floor heartbeat
    assert cfg.models.models["qwen3-coder"].key == "qwen3-coder"
    assert cfg.models.providers["openrouter"].name == "openrouter"


def test_resolve_refuses_closed_model_in_competition_mode():
    cfg = load_config(REPO_CONFIG)
    assert cfg.models.competition_mode is True
    with pytest.raises(ModelNotAllowed):
        cfg.models.resolve("qwen3.5-flash")


def test_resolve_allows_closed_model_when_competition_off():
    cfg = load_config(REPO_CONFIG)
    models = cfg.models.model_copy(update={"competition_mode": False})
    model, provider = models.resolve("qwen3.5-flash")
    assert model.model_id == "qwen/qwen3.5-flash-02-23"
    assert provider.base_url == "https://openrouter.ai/api/v1"


def test_ladder_skips_disallowed_models():
    cfg = load_config(REPO_CONFIG)
    models = cfg.models.model_copy(
        update={"roles": {"qa": ["qwen3.5-flash", "gpt-oss-120b", "glm-4.7"]}}
    )
    assert models.ladder("qa") == ["gpt-oss-120b", "glm-4.7"]


def test_unknown_model_raises():
    from autominds.config import UnknownModel

    cfg = load_config(REPO_CONFIG)
    with pytest.raises(UnknownModel):
        cfg.models.resolve("nope")


def test_api_key_read_from_env_at_call_time(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    cfg = load_config(REPO_CONFIG)
    provider = cfg.models.providers["openrouter"]
    assert provider.api_key() is None
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    assert provider.api_key() == "sk-test"


def test_role_ladder_keys_must_name_known_models(tmp_path):
    """T1: a typo in a role ladder fails at load, instead of silently emptying the ladder."""
    import shutil
    conf = tmp_path / "conf"
    shutil.copytree(REPO_CONFIG, conf)
    text = (conf / "models.yaml").read_text()
    (conf / "models.yaml").write_text(text.replace("developer: [qwen3-coder,",
                                                   "developer: [qwen3-codr,", 1))
    with pytest.raises(ValueError, match="qwen3-codr"):
        load_config(conf)
