"""Portal-connected model set: a git-ignored YAML overlay plus a 0600 key store under data/."""

from __future__ import annotations

import os
import re
from pathlib import Path

import yaml
from pydantic import ValidationError

from autominds.config import ModelsConfig

KEY_PREFIX = "AUTOMINDS_KEY_"


def provider_env_name(name: str) -> str:
    return KEY_PREFIX + re.sub(r"[^A-Za-z0-9]", "_", name).upper()


def _secrets_path(data_dir: Path) -> Path:
    return Path(data_dir) / "secrets.env"


def _read_secrets(data_dir: Path) -> dict[str, str]:
    path = _secrets_path(data_dir)
    out: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            name, sep, value = line.partition("=")
            if sep and name.strip():
                out[name.strip()] = value.strip()
    return out


def load_secrets(data_dir: Path) -> None:
    for name, value in _read_secrets(data_dir).items():
        if name.startswith(KEY_PREFIX):
            os.environ[name] = value


def _write_secrets(data_dir: Path, secrets: dict[str, str]) -> None:
    path = _secrets_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("".join(f"{k}={v}\n" for k, v in secrets.items()))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def save_secret(data_dir: Path, env_name: str, value: str) -> None:
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("API key contains control characters")
    secrets = _read_secrets(data_dir)
    secrets[env_name] = value
    _write_secrets(data_dir, secrets)
    os.environ[env_name] = value


def delete_secret(data_dir: Path, env_name: str) -> None:
    secrets = _read_secrets(data_dir)
    if env_name in secrets:
        del secrets[env_name]
        _write_secrets(data_dir, secrets)
    os.environ.pop(env_name, None)


def snapshot_secrets(data_dir: Path) -> dict[str, str]:
    return _read_secrets(data_dir)


def restore_secrets(data_dir: Path, snapshot: dict[str, str]) -> None:
    """Put the key store (file and environment) back to an earlier snapshot."""
    for name in _read_secrets(data_dir):
        if name not in snapshot:
            os.environ.pop(name, None)
    _write_secrets(data_dir, snapshot)
    for name, value in snapshot.items():
        if name.startswith(KEY_PREFIX):
            os.environ[name] = value


def key_hint(env_name: str) -> str | None:
    value = os.environ.get(env_name)
    if not value:
        return None
    return "…" + value[-4:] if len(value) >= 8 else "…set"


def overlay_path(data_dir: Path) -> Path:
    return Path(data_dir) / "models.local.yaml"


def load_overlay(data_dir: Path, base: ModelsConfig) -> ModelsConfig | None:
    path = overlay_path(data_dir)
    if not path.is_file():
        return None
    try:
        raw = yaml.safe_load(path.read_text()) or {}
        if not isinstance(raw, dict):
            raise ValueError("overlay must be a YAML mapping")
        cfg = ModelsConfig(**{**raw, "competition_mode": base.competition_mode})
    except (yaml.YAMLError, ValidationError) as exc:
        raise ValueError(str(exc)) from exc
    orphans = sorted(f"{m.key}: {m.provider}" for m in cfg.models.values()
                     if m.provider not in cfg.providers)
    if orphans:
        raise ValueError("models name unknown providers: " + ", ".join(orphans))
    return cfg


def stage_overlay(data_dir: Path, models: ModelsConfig) -> Path:
    """Write the overlay to a temp file; `commit_overlay` makes it live."""
    data = models.model_dump(mode="json", include={"providers", "models", "roles", "selection"})
    path = overlay_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(yaml.safe_dump(data, sort_keys=False))
    return tmp


def commit_overlay(data_dir: Path, staged: Path) -> None:
    os.replace(staged, overlay_path(data_dir))


def write_overlay(data_dir: Path, models: ModelsConfig) -> None:
    commit_overlay(data_dir, stage_overlay(data_dir, models))


def delete_overlay(data_dir: Path) -> None:
    overlay_path(data_dir).unlink(missing_ok=True)
