from __future__ import annotations

import asyncio
import datetime
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from apscheduler.triggers.date import DateTrigger

from domovoy.core.app_infra import SchedulerCallbackRegistration


class FakeClock:
    """A timezone-aware clock controlled by tests."""

    def __init__(self, start: datetime.datetime | None = None, *, timezone: str = "UTC") -> None:
        if start is None:
            start = datetime.datetime(2024, 1, 1, 12, 0, tzinfo=ZoneInfo(timezone))
        if start.tzinfo is None:
            start = start.replace(tzinfo=ZoneInfo(timezone))
        self.now = start

    def advance(self, interval: datetime.timedelta) -> datetime.datetime:
        self.now += interval
        return self.now


@dataclass
class HarnessJob:
    callback_id: str
    fires_at: datetime.datetime
    registration: SchedulerCallbackRegistration
    order: int
    previous_fire_time: datetime.datetime | None = None

    @property
    def is_one_shot(self) -> bool:
        return self.registration.trigger is None or isinstance(self.registration.trigger, DateTrigger)

    def next_fire_after(self, fired_at: datetime.datetime, now: datetime.datetime) -> datetime.datetime | None:
        trigger = self.registration.trigger
        if trigger is None or isinstance(trigger, DateTrigger):
            return None
        return trigger.get_next_fire_time(fired_at, now)


def registration_first_fire(
    registration: SchedulerCallbackRegistration,
    *,
    now: datetime.datetime,
) -> datetime.datetime | None:
    if registration.start is not None:
        return registration.start
    if registration.trigger is None:
        return now
    return registration.trigger.get_next_fire_time(None, now)


def coerce_timedelta(value: datetime.timedelta | float) -> datetime.timedelta:
    if isinstance(value, datetime.timedelta):
        return value
    return datetime.timedelta(seconds=value)


def is_same_registration(a: SchedulerCallbackRegistration, b: SchedulerCallbackRegistration) -> bool:
    return a is b


def describe_task(task: asyncio.Task[object]) -> str:
    name = task.get_name()
    coro = task.get_coro()
    return f"{name}: {coro!r}"
