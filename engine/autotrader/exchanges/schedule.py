"""When an exchange can be traded, and which bar a rebalance belongs to."""
from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo

from ..core.broker import Broker


class Schedule(ABC):
    @abstractmethod
    def check(self, now: datetime, broker: Broker) -> tuple[bool, date | None]:
        """(is the market open, the bar date to rebalance for now or None).

        Bars dated before the returned date are complete; the rebalance for
        that date happens at most once.
        """

    @abstractmethod
    def day_start(self, now: datetime) -> datetime:
        """Start of the current trading day, for the daily loss limit."""


class SessionSchedule(Schedule):
    """Markets with opening hours (stocks): trade once per session, a little
    after the open."""

    def __init__(self, tz: str = "America/New_York", run_after: str = "09:45"):
        self.tz = ZoneInfo(tz)
        self.run_after = run_after

    def check(self, now, broker):
        if not broker.is_market_open():
            return False, None
        local = now.astimezone(self.tz)
        return True, local.date() if local.strftime("%H:%M") >= self.run_after else None

    def day_start(self, now):
        local = now.astimezone(self.tz)
        return datetime.combine(local.date(), time(0), tzinfo=self.tz).astimezone(timezone.utc)


class AlwaysOpenSchedule(Schedule):
    """Markets that never close (crypto): daily bars end at midnight UTC, and
    the rebalance runs shortly after."""

    def __init__(self, run_after_utc: str = "00:05"):
        self.run_after = run_after_utc

    def check(self, now, broker):
        utc = now.astimezone(timezone.utc)
        return True, utc.date() if utc.strftime("%H:%M") >= self.run_after else None

    def day_start(self, now):
        utc = now.astimezone(timezone.utc)
        return datetime.combine(utc.date(), time(0), tzinfo=timezone.utc)

    def hour_bar(self, now, delay_minutes: int = 2) -> datetime | None:
        """The hour that has just begun, once the bar of the hour before it has
        had time to be published; None in the first minutes of the hour."""
        utc = now.astimezone(timezone.utc)
        return utc.replace(minute=0, second=0, microsecond=0) if utc.minute >= delay_minutes else None
