import asyncio
import datetime
from zoneinfo import ZoneInfo

from dateutil.parser import parse

from domovoy.applications.types import Interval
from domovoy.core.app_infra import AppWrapper
from domovoy.core.configuration import get_main_config
from domovoy.plugins.plugins import AppPlugin


def _get_config_zoneinfo() -> ZoneInfo:
    """Return the configured timezone as a stdlib ``zoneinfo.ZoneInfo``.

    ``get_main_config().get_timezone()`` still returns a ``pytz`` zone, whose
    ``.replace(tzinfo=...)`` semantics are broken (yields Local Mean Time
    offsets). ``ZoneInfo`` attaches correctly on ``replace`` and handles DST, so
    the scheduling/time helpers standardize on it.
    """
    return ZoneInfo(get_main_config().timezone)


def _as_zoneinfo(tz: datetime.tzinfo) -> datetime.tzinfo:
    """Coerce a config-provided tzinfo to ``ZoneInfo`` when it is a pytz zone.

    pytz zones expose a ``.zone`` attribute holding the IANA name; anything else
    (already a ``ZoneInfo``, a fixed offset, etc.) is returned unchanged.
    """
    zone_name = getattr(tz, "zone", None)
    if isinstance(zone_name, str):
        return ZoneInfo(zone_name)
    return tz


class TimePlugin(AppPlugin):
    def __init__(self, name: str, wrapper: AppWrapper) -> None:
        super().__init__(name, wrapper)

    async def sleep_for(self, interval: Interval) -> None:
        await asyncio.sleep(interval.total_seconds())

    def parse_date(self, string: str) -> datetime.datetime:
        return parse(string)

    def timedelta_from_now(
        self,
        date: datetime.datetime | str,
        target_tz: datetime.tzinfo | None = None,
    ) -> datetime.timedelta:
        tz = _as_zoneinfo(target_tz) if target_tz is not None else _get_config_zoneinfo()

        date = date if isinstance(date, datetime.datetime) else parse(date)

        has_tz_info = date.tzinfo is not None and date.tzinfo.utcoffset(date) is not None

        if not has_tz_info:
            date = date.replace(tzinfo=tz)

        now = datetime.datetime.now(tz)

        return now - date

    def datetime_to_local_timezone(self, dt: datetime.datetime) -> datetime.datetime:
        return dt.astimezone(_get_config_zoneinfo())

    def parse_timestamp_to_local_timezone(self, timestamp: float) -> datetime.datetime:
        naive_dt = datetime.datetime.fromtimestamp(timestamp, tz=datetime.UTC)
        return self.datetime_to_local_timezone(naive_dt)

    def now(self, *, tz: datetime.tzinfo | None = None) -> datetime.datetime:
        if tz is None:
            tz = _get_config_zoneinfo()
        return datetime.datetime.now(tz=tz)

    def today(self, *, tz: datetime.tzinfo | None = None) -> datetime.date:
        return self.now(tz=tz).date()

    def make_datetime_aware(self, *, dt: datetime.datetime, tz: datetime.tzinfo | None = None) -> datetime.datetime:
        tz = _as_zoneinfo(tz) if tz is not None else _get_config_zoneinfo()

        return dt.replace(tzinfo=tz)

    def is_datetime_aware(self, dt: datetime.datetime) -> bool:
        return dt.tzinfo is not None and dt.tzinfo.utcoffset(dt) is not None

    def is_now_between_dawn_and_dusk(self) -> bool:
        return self.is_between_dawn_and_dusk(
            datetime.datetime.now(tz=_get_config_zoneinfo()),
        )

    def is_between_dawn_and_dusk(self, dt: datetime.datetime) -> bool:
        astral_location = get_main_config().get_astral_location()

        if astral_location is None:
            raise ValueError("No Location is set in config")

        date = dt.date()

        sun_locations = astral_location.sun(date, local=True)
        dawn = sun_locations["dawn"]
        dusk = sun_locations["dusk"]

        return dawn <= dt <= dusk
