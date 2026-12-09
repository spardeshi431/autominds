"""Freeze-aware clock: which phase of the buildathon day is it, and is the checkpoint due."""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from autominds.config import ClockCfg

Phase = Literal["normal", "wind_down", "final", "frozen"]


class FreezeClock:
    def __init__(self, cfg: ClockCfg, now: Callable[[], datetime], anchor: datetime | None = None):
        """With `anchor` (a run's start), each HH:MM is its first occurrence at or after the
        anchor, so rehearsals survive midnight; the `date` gate does not apply."""
        self.cfg = cfg
        self._now = now
        self._tz = ZoneInfo(cfg.tz)
        self._anchor = None
        if anchor is not None:
            self._anchor = (anchor.replace(tzinfo=self._tz) if anchor.tzinfo is None
                            else anchor.astimezone(self._tz))
        self._checkpoint_fired = False

    def now(self) -> datetime:
        """The injected time as an aware datetime in the configured zone (naive means that zone)."""
        value = self._now()
        if value.tzinfo is None:
            return value.replace(tzinfo=self._tz)
        return value.astimezone(self._tz)

    def _today_at(self, hhmm: str) -> datetime:
        hour, minute = (int(p) for p in hhmm.split(":"))
        if self._anchor is None:
            return datetime.combine(self.now().date(), time(hour, minute), tzinfo=self._tz)
        at = datetime.combine(self._anchor.date(), time(hour, minute), tzinfo=self._tz)
        return at if at >= self._anchor else at + timedelta(days=1)

    def _freeze(self) -> datetime | None:
        return self._today_at(self.cfg.freeze_at) if self.cfg.freeze_at else None

    def _active(self) -> bool:
        """The freeze applies only on cfg.date (when set), so rehearsals on other days are normal."""
        return self._anchor is not None or self.cfg.date is None or self.now().date().isoformat() == self.cfg.date

    def phase(self) -> Phase:
        freeze = self._freeze()
        if freeze is None or not self._active():
            return "normal"
        now = self.now()
        if now >= freeze:
            return "frozen"
        if now >= freeze - timedelta(minutes=self.cfg.final_min):
            return "final"
        if now >= freeze - timedelta(minutes=self.cfg.wind_down_min):
            return "wind_down"
        return "normal"

    def checkpoint_due(self) -> bool:
        """True once per clock instance, at or after `checkpoint_at`."""
        if self._checkpoint_fired or not self.cfg.checkpoint_at or not self._active():
            return False
        if self.now() < self._today_at(self.cfg.checkpoint_at):
            return False
        self._checkpoint_fired = True
        return True

    def minutes_left(self) -> float | None:
        freeze = self._freeze()
        if freeze is None or not self._active():
            return None
        return (freeze - self.now()).total_seconds() / 60

    def seconds_to_final(self) -> float | None:
        """Seconds until the final phase starts (negative once it has)."""
        freeze = self._freeze()
        if freeze is None or not self._active():
            return None
        return (freeze - timedelta(minutes=self.cfg.final_min) - self.now()).total_seconds()
