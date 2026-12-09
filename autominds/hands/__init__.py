"""Hands: borrowed coding agents that implement one planned task."""
from __future__ import annotations

from typing import Literal

from autominds.config import AppConfig
from autominds.events import EventBus
from autominds.hands.base import Hands, HandsResult
from autominds.hands.brief import TaskBrief, build_brief
from autominds.hands.miniswe import MiniSweHands
from autominds.hands.opencode import OpenCodeHands

__all__ = [
    "Hands",
    "HandsResult",
    "MiniSweHands",
    "OpenCodeHands",
    "TaskBrief",
    "build_brief",
    "make_hands",
]


def make_hands(name: Literal["opencode", "miniswe"], bus: EventBus, cfg: AppConfig) -> Hands:
    if name == "opencode":
        return OpenCodeHands(bus, cfg.factory.runs_dir, cfg.models, cfg.factory.data_dir)
    if name == "miniswe":
        return MiniSweHands(bus, cfg.factory.runs_dir, cfg.models)
    raise ValueError(f"unknown hands: {name}")
