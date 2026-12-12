"""Typed configuration loaded from config/*.yaml."""

from __future__ import annotations

import os
import threading
from datetime import date as _date
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator


class ModelNotAllowed(Exception):
    """A closed-weight model was requested while competition_mode is on."""


class UnknownModel(KeyError):
    """The requested model key is not defined in models.yaml."""


class ProviderCfg(BaseModel):
    name: str
    base_url: str
    api_key_env: str | None = None
    extra_headers: dict[str, str] = Field(default_factory=dict)
    usage_accounting: bool = False

    def api_key(self) -> str | None:
        if not self.api_key_env:
            return None
        return os.environ.get(self.api_key_env)


class ModelCfg(BaseModel):
    key: str
    provider: str
    model_id: str
    open_weight: bool
    family: str
    price_in_per_m: float = 0.0
    price_out_per_m: float = 0.0
    context: int = 32768
    json_mode: bool = True


_SWAP_LOCK = threading.Lock()


class ModelsConfig(BaseModel):
    competition_mode: bool = True
    providers: dict[str, ProviderCfg]
    models: dict[str, ModelCfg]
    roles: dict[str, list[str]] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _fill_keys(cls, data):
        if isinstance(data, dict):
            data = dict(data)
            for section, field in (("providers", "name"), ("models", "key")):
                items = data.get(section)
                if isinstance(items, dict):
                    data[section] = {
                        k: ({field: k, **v} if isinstance(v, dict) else v)
                        for k, v in items.items()
                    }
        return data

    @model_validator(mode="after")
    def _ladders_name_known_models(self):
        """A typo in a role ladder would silently empty it on the day: fail at load instead."""
        unknown = sorted({f"{role}: {k}" for role, keys in self.roles.items() for k in keys
                          if k not in self.models})
        if unknown:
            raise ValueError("role ladders name unknown models (not in `models`): "
                             + ", ".join(unknown))
        return self

    def _allowed(self, model: ModelCfg) -> bool:
        return model.open_weight or not self.competition_mode

    def resolve(self, model_key: str) -> tuple[ModelCfg, ProviderCfg]:
        model = self.models.get(model_key)
        if model is None:
            raise UnknownModel(model_key)
        if not self._allowed(model):
            raise ModelNotAllowed(
                f"{model_key} is not open-weight and competition_mode is on"
            )
        provider = self.providers.get(model.provider)
        if provider is None:
            raise UnknownModel(f"{model_key}: unknown provider {model.provider}")
        return model, provider

    def ladder(self, role: str) -> list[str]:
        def read() -> list[str]:
            models = self.models  # one snapshot: a live swap may replace the dicts mid-call
            keys = self.roles.get(role, [])
            return [k for k in keys if k in models and self._allowed(models[k])]

        result = read()
        if not result and self.roles.get(role):  # maybe a swap tore the read: look again, settled
            with _SWAP_LOCK:
                result = read()
        return result

    def replace_with(self, other: ModelsConfig) -> None:
        """Swap providers, models and roles in place so every holder of this object sees them.

        competition_mode stays as it is. Readers take no lock; ladder() tolerates a mid-swap view.
        """
        with _SWAP_LOCK:
            self.providers = other.providers
            self.models = other.models
            self.roles = other.roles


class Limits(BaseModel):
    max_fix_attempts: int = 3
    max_review_rounds: int = 2
    question_timeout_s: int = 180
    command_timeout_s: int = 900
    hands_timeout_s: int = 1200
    plan_min_tasks: int = 1
    plan_max_tasks: int = 8
    max_diff_lines: int = 3000
    run_token_budget: int = 5_000_000


class BrowserCheckCfg(BaseModel):
    """After a healthy deploy, the QA model clicks through the acceptance criteria in headless
    Chromium and screenshots each step (autominds/browser.py). Always on: these are its limits."""
    max_rounds: int = Field(default=6, ge=1, le=20)  # each round: one model call, up to 4 actions
    time_budget_s: int = Field(default=420, ge=30)  # the whole walk, model calls included


class ClockCfg(BaseModel):
    checkpoint_at: str | None = "13:30"
    freeze_at: str | None = "15:30"
    tz: str = "Asia/Kolkata"
    wind_down_min: int = 30
    final_min: int = 10
    date: str | None = None  # YYYY-MM-DD: the freeze applies only on this day (in tz)

    @field_validator("checkpoint_at", "freeze_at")
    @classmethod
    def _hhmm(cls, v: str | None) -> str | None:
        if v is None:
            return v
        parts = v.split(":")
        if (len(parts) != 2 or not all(p.isdigit() and len(p) == 2 for p in parts)
                or not (0 <= int(parts[0]) < 24 and 0 <= int(parts[1]) < 60)):
            raise ValueError(f"{v!r} is not a time of day, expected HH:MM")
        return v

    @field_validator("date")
    @classmethod
    def _iso_date(cls, v: str | None) -> str | None:
        if v is not None:
            _date.fromisoformat(v)  # ValueError becomes a validation error
        return v


class FactoryConfig(BaseModel):
    data_dir: Path = Path("data")
    runs_dir: Path = Path("runs")
    port: int = 8100
    hands: Literal["opencode", "miniswe"] = "opencode"
    push: bool = True
    # after the report, keep a run with an active freeze clock waiting for late change requests
    # until the wind-down; runs without an active clock finish at once
    await_change_requests: bool = True
    # review threads: the developer answers every review comment and the next review decides
    # each one; false restores the old review (each review starts fresh, no developer replies)
    review_threads: bool = True
    # the image of the throwaway Postgres a run gets when its repo needs one (detect.needs_postgres)
    postgres_image: str = "postgres:15"
    deny_patterns: list[str]
    intake_adapters: list[dict] = Field(default_factory=list)
    limits: Limits = Field(default_factory=Limits)
    clock: ClockCfg = Field(default_factory=ClockCfg)
    browser_check: BrowserCheckCfg = Field(default_factory=BrowserCheckCfg)


class StatusCfg(BaseModel):
    """Factory Floor reporting (the organizers' big screen): see autominds/status_reporter.py."""
    enabled: bool = False
    url: str = ""  # e.g. http://SERVER:8787/v1/events
    token_env: str = "FACTORY_TOKEN"  # the bearer token is read from this env var, never config
    interval_s: int = 60  # heartbeat; the screen shows STALLED after 3 minutes of silence
    timeout_s: float = 5.0
    links: dict[str, str] = Field(default_factory=dict)  # e.g. {deploy: https://...}; repo is added


class AppConfig(BaseModel):
    models: ModelsConfig
    factory: FactoryConfig
    status: StatusCfg


def _read(path: Path) -> dict:
    return yaml.safe_load(path.read_text()) or {}


def load_config(config_dir: Path = Path("config")) -> AppConfig:
    config_dir = Path(config_dir)
    return AppConfig(
        models=ModelsConfig(**_read(config_dir / "models.yaml")),
        factory=FactoryConfig(**_read(config_dir / "factory.yaml")),
        status=StatusCfg(**_read(config_dir / "status.yaml")),
    )
