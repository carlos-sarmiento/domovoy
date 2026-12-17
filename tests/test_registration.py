"""Tests for registration log kwarg mismatch and Interval validation."""

import datetime

from domovoy.applications.types import Interval


class TestIntervalValidation:
    """Interval validation should reject negative components."""

    def test_interval_rejects_negative_days(self):
        """Negative days should be invalid."""
        interval = Interval(days=-1)
        assert not interval.is_valid(), "Negative days should be invalid"

    def test_interval_rejects_negative_hours(self):
        """Negative hours should be invalid."""
        interval = Interval(hours=-1)
        assert not interval.is_valid(), "Negative hours should be invalid"

    def test_interval_rejects_negative_minutes(self):
        """Negative minutes should be invalid."""
        interval = Interval(minutes=-1)
        assert not interval.is_valid(), "Negative minutes should be invalid"

    def test_interval_rejects_negative_seconds(self):
        """Negative seconds should be invalid."""
        interval = Interval(seconds=-1)
        assert not interval.is_valid(), "Negative seconds should be invalid"

    def test_interval_rejects_negative_milliseconds(self):
        """Negative milliseconds should be invalid."""
        interval = Interval(milliseconds=-1.0)
        assert not interval.is_valid(), "Negative milliseconds should be invalid"

    def test_interval_accepts_positive_values(self):
        """Positive values should be valid."""
        interval = Interval(days=1)
        assert interval.is_valid(), "Positive values should be valid"

    def test_interval_rejects_zero(self):
        """All zero should be invalid."""
        interval = Interval()
        assert not interval.is_valid(), "All-zero interval should be invalid"

    def test_interval_to_timedelta_with_positive_values(self):
        """Positive Interval converts correctly to timedelta."""
        interval = Interval(days=1, hours=2, minutes=3, seconds=4, milliseconds=500)
        td = interval.to_timedelta()
        expected = datetime.timedelta(
            days=1,
            hours=2,
            minutes=3,
            seconds=4,
            milliseconds=500,
        )
        assert td == expected

    def test_interval_total_seconds_with_positive_values(self):
        """Positive Interval total_seconds calculates correctly."""
        interval = Interval(days=1, hours=2, minutes=3, seconds=4, milliseconds=500)
        # 1 day = 86400 seconds
        # 2 hours = 7200 seconds
        # 3 minutes = 180 seconds
        # 4 seconds = 4 seconds
        # 500 milliseconds = 0.5 seconds
        # Total = 93784.5 seconds
        assert interval.total_seconds() == 93784.5
