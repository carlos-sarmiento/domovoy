import datetime
import re
from dataclasses import dataclass


@dataclass
class Interval:
    days: int = 0
    hours: int = 0
    minutes: int = 0
    seconds: int = 0
    milliseconds: float = 0

    def is_valid(self) -> bool:
        """Check if an interval has a positive, non-zero duration.

        Returns
        -------
            bool: True if at least one field is positive and no fields are negative.

        """
        has_positive = self.days > 0 or self.hours > 0 or self.minutes > 0 or self.seconds > 0 or self.milliseconds > 0
        has_negative = self.days < 0 or self.hours < 0 or self.minutes < 0 or self.seconds < 0 or self.milliseconds < 0
        return has_positive and not has_negative

    def to_timedelta(self) -> datetime.timedelta:
        """Convert the interval to a datetime.timedelta.

        Returns
        -------
            datetime.timedelta: The equivalent datetime.timedelta for the interval.

        """
        return datetime.timedelta(
            days=self.days,
            hours=self.hours,
            minutes=self.minutes,
            seconds=self.seconds,
            milliseconds=self.milliseconds,
        )

    def total_seconds(self) -> float:
        """Get the total duration of the interval in fractional seconds.

        Returns
        -------
            float: The total duration of the interval.

        """
        return ((self.days * 24 + self.hours) * 60 + self.minutes) * 60 + self.seconds + (self.milliseconds / 1000)

    @classmethod
    def parse(cls, text: str) -> Interval:
        """Parse an interval from a string representation.

        Supports formats like "90s", "5m", "1h30m", "2d" and combinations like
        "1h30m15s". The order of units does not matter.

        Args:
            text: A string representing a duration (e.g. "1h30m", "90s", "2d").

        Returns:
            Interval: The parsed interval.

        Raises:
            ValueError: If the string format is invalid or cannot be parsed.

        Examples:
            >>> Interval.parse("90s")
            Interval(seconds=90)
            >>> Interval.parse("1h30m")
            Interval(hours=1, minutes=30)
            >>> Interval.parse("2d")
            Interval(days=2)

        """
        if not text or not isinstance(text, str):
            msg = f"Invalid interval string: {text!r}"
            raise ValueError(msg)

        text = text.strip()
        # Match number followed by optional units (ms, s, m, h, d).
        # Use a lookahead to avoid matching "m" in "ms", "s" in "ms".
        pattern = r"(\d+(?:\.\d+)?)\s*(ms|[a-z])"
        matches = re.findall(pattern, text, re.IGNORECASE)

        if not matches:
            msg = f"Invalid interval string: {text!r}"
            raise ValueError(msg)

        kwargs = {}
        unit_map = {
            "d": "days",
            "h": "hours",
            "m": "minutes",
            "s": "seconds",
            "ms": "milliseconds",
        }

        for value_str, unit in matches:
            unit_lower = unit.lower()
            if unit_lower not in unit_map:
                msg = f"Unknown time unit: {unit!r} in {text!r}"
                raise ValueError(msg)

            key = unit_map[unit_lower]

            # Handle fractional seconds: split into int seconds and milliseconds.
            if "." in value_str and key != "milliseconds":
                value = float(value_str)
                int_part = int(value)
                frac_part = (value - int_part) * 1000

                if int_part > 0:
                    if key in kwargs:
                        msg = f"Duplicate unit {unit!r} in {text!r}"
                        raise ValueError(msg)
                    kwargs[key] = int_part

                if frac_part > 0:
                    if "milliseconds" in kwargs:
                        msg = "Duplicate milliseconds specification"
                        raise ValueError(msg)
                    kwargs["milliseconds"] = frac_part
            else:
                value = int(value_str) if "." not in value_str else float(value_str)

                if key in kwargs:
                    msg = f"Duplicate unit {unit!r} in {text!r}"
                    raise ValueError(msg)
                kwargs[key] = value

        return cls(**kwargs)

    @classmethod
    def from_timedelta(cls, td: datetime.timedelta) -> Interval:
        """Create an Interval from a datetime.timedelta.

        Args:
            td: A datetime.timedelta object.

        Returns:
            Interval: An equivalent interval.

        """
        total_seconds = td.total_seconds()
        days = td.days
        remaining_seconds = total_seconds - (days * 86400)

        hours = int(remaining_seconds // 3600)
        remaining_seconds -= hours * 3600

        minutes = int(remaining_seconds // 60)
        remaining_seconds -= minutes * 60

        seconds = int(remaining_seconds)
        milliseconds = (remaining_seconds - seconds) * 1000

        return cls(
            days=days,
            hours=hours,
            minutes=minutes,
            seconds=seconds,
            milliseconds=milliseconds,
        )

    def __add__(self, other: Interval) -> Interval:
        """Add two intervals together.

        Args:
            other: Another Interval to add.

        Returns:
            Interval: A new interval representing the sum.

        Raises:
            TypeError: If other is not an Interval.

        """
        if not isinstance(other, Interval):
            return NotImplemented

        return Interval(
            days=self.days + other.days,
            hours=self.hours + other.hours,
            minutes=self.minutes + other.minutes,
            seconds=self.seconds + other.seconds,
            milliseconds=self.milliseconds + other.milliseconds,
        )

    def __mul__(self, scalar: float) -> Interval:
        """Multiply an interval by a scalar.

        Args:
            scalar: A number to multiply the interval by.

        Returns:
            Interval: A new interval scaled by the scalar.

        Raises:
            TypeError: If scalar is not a number.

        """
        if not isinstance(scalar, (int, float)):
            return NotImplemented

        return Interval(
            days=int(self.days * scalar),
            hours=int(self.hours * scalar),
            minutes=int(self.minutes * scalar),
            seconds=int(self.seconds * scalar),
            milliseconds=self.milliseconds * scalar,
        )

    def __rmul__(self, scalar: float) -> Interval:
        """Support scalar * interval syntax.

        Args:
            scalar: A number to multiply the interval by.

        Returns:
            Interval: A new interval scaled by the scalar.

        """
        return self.__mul__(scalar)


@dataclass(kw_only=True)
class Retry:
    """A reusable, transport-agnostic retry policy with optional backoff.

    Deliberately not HTTP-specific: it is used by the outbound HTTP plugin
    and is intended to be reused by other authoring APIs that want
    bounded retries with backoff (e.g. service-call retries).

    Attributes
    ----------
        attempts: Total number of attempts (not additional retries). ``attempts=3``
            means one initial try followed by up to two retries. Clamped to >= 1.
        backoff: Base delay to wait between attempts. ``None`` (default) means no
            wait between attempts.
        backoff_multiplier: Multiplier applied to the backoff after each failed
            attempt for exponential backoff. ``1.0`` (default) yields a constant
            delay; ``2.0`` doubles the delay each time.
        max_backoff: Optional ceiling for the computed backoff delay. ``None``
            (default) means no ceiling.

    """

    attempts: int = 1
    backoff: Interval | None = None
    backoff_multiplier: float = 1.0
    max_backoff: Interval | None = None

    def get_attempts(self) -> int:
        """Return the total number of attempts, clamped to at least 1."""
        return max(1, self.attempts)

    def backoff_seconds_for_attempt(self, attempt_index: int) -> float:
        """Compute the backoff delay in seconds before a given (0-based) attempt.

        Args:
            attempt_index: Zero-based index of the *upcoming* attempt. Index 0 is
                the first attempt and always returns 0 (no wait before the first
                try). Index 1 waits ``backoff``, index 2 waits
                ``backoff * backoff_multiplier``, and so on.

        Returns:
            float: The number of seconds to wait, always non-negative.

        """
        if self.backoff is None or attempt_index <= 0:
            return 0.0

        base = self.backoff.total_seconds()
        delay = base * (self.backoff_multiplier ** (attempt_index - 1))

        if self.max_backoff is not None:
            delay = min(delay, self.max_backoff.total_seconds())

        return max(0.0, delay)


def to_interval(value: Interval | datetime.timedelta | str) -> Interval:
    """Coerce a value to an Interval.

    Accepts Interval (pass-through), datetime.timedelta, or parseable interval
    strings like "5m", "1h30m", "90s", "2d".

    Args:
        value: An Interval, timedelta, or string to coerce.

    Returns:
        Interval: The coerced interval.

    Raises:
        ValueError: If the value cannot be coerced to an Interval.
        TypeError: If the value type is not supported.

    Examples:
        >>> to_interval(Interval(minutes=5))
        Interval(minutes=5)
        >>> to_interval(datetime.timedelta(minutes=5))
        Interval(minutes=5)
        >>> to_interval("5m")
        Interval(minutes=5)

    """
    if isinstance(value, Interval):
        return value
    if isinstance(value, datetime.timedelta):
        return Interval.from_timedelta(value)
    if isinstance(value, str):
        return Interval.parse(value)
    msg = f"Cannot coerce {type(value).__name__} to Interval; expected Interval, timedelta, or str"
    raise TypeError(msg)
