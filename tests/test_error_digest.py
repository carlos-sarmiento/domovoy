"""Tests for Daily error digest.

Coverage:
- group_errors_by_app produces expected grouping from ring-buffer-style entries
  (per-app counts, first/last occurrence, most-recent sample message, cutoff
  window, below-ERROR filtering, engine attribution for None app_name).
- _build_digest_message formatting.
- The scheduled digest send path fires the notifier with the grouped digest
  (mocked notifier + ring buffer, driving AppEngine.__send_error_digest directly).
- An empty day (no errors in window) sends nothing.
- Disabled by default: ErrorDigestConfig.enabled defaults to False and
  FailureNotificationsConfig.error_digest defaults to None; the send path is a
  no-op when the digest is disabled or absent.
- Config validation: bad time format, bad min_level, and bad lookback_hours all
  raise; valid configs pass (including via FailureNotificationsConfig.validate).
"""

from __future__ import annotations

import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from domovoy.core.configuration import ErrorDigestConfig, FailureNotificationsConfig
from domovoy.core.engine.engine import AppEngine
from domovoy.core.failure_notifications import (
    AppFailureNotifier,
    _build_digest_message,
    group_errors_by_app,
)
from domovoy.core.logging.ring_buffer_handler import LogEntry

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_NOW = datetime.datetime.now(tz=datetime.UTC)


def _entry(
    *,
    app_name: str | None,
    message: str,
    minutes_ago: float = 5,
    level: str = "ERROR",
    level_no: int = 40,
) -> LogEntry:
    return LogEntry(
        timestamp=_NOW - datetime.timedelta(minutes=minutes_ago),
        level=level,
        level_no=level_no,
        logger_name="test",
        app_name=app_name,
        message=message,
    )


def _make_hass(*, connected: bool = True) -> MagicMock:
    hass = MagicMock()
    hass.is_connected.return_value = connected
    hass.call_service = AsyncMock()
    hass.fire_event = AsyncMock()
    return hass


def _make_notifier(*, notify_service: str | None = None) -> AppFailureNotifier:
    return AppFailureNotifier(
        enabled=True,
        persistent_notification=True,
        notify_service=notify_service,
        throttle=datetime.timedelta(seconds=0),
    )


def _make_engine(
    notifier: AppFailureNotifier | MagicMock,
    hass_core: MagicMock | None,
) -> AppEngine:
    engine = AppEngine.__new__(AppEngine)
    setattr(engine, "_AppEngine__failure_notifier", notifier)  # noqa: B010
    setattr(engine, "_AppEngine__hass_core", hass_core)  # noqa: B010
    return engine


def _digest_config(**kwargs: object) -> ErrorDigestConfig:
    defaults: dict[str, object] = {
        "enabled": True,
        "time": "09:00",
        "min_level": "ERROR",
        "lookback_hours": 24,
    }
    defaults.update(kwargs)
    return ErrorDigestConfig(**defaults)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# group_errors_by_app
# ---------------------------------------------------------------------------


class TestGroupErrorsByApp:
    def test_groups_per_app_with_counts(self) -> None:
        entries = [
            _entry(app_name="heating", message="boom 1", minutes_ago=30),
            _entry(app_name="heating", message="boom 2", minutes_ago=20),
            _entry(app_name="heating", message="boom 3", minutes_ago=10),
            _entry(app_name="lights", message="flicker", minutes_ago=15),
        ]

        digest = group_errors_by_app(entries, hours=24)

        assert set(digest.keys()) == {"heating", "lights"}
        assert digest["heating"]["error_count"] == 3
        assert digest["lights"]["error_count"] == 1

    def test_first_and_last_occurrence(self) -> None:
        oldest = _entry(app_name="heating", message="oldest", minutes_ago=60)
        newest = _entry(app_name="heating", message="newest", minutes_ago=1)
        middle = _entry(app_name="heating", message="middle", minutes_ago=30)

        digest = group_errors_by_app([middle, oldest, newest], hours=24)

        rec = digest["heating"]
        assert rec["first_occurrence"] == oldest.timestamp.isoformat()
        assert rec["last_occurrence"] == newest.timestamp.isoformat()

    def test_sample_message_is_most_recent(self) -> None:
        entries = [
            _entry(app_name="heating", message="old error", minutes_ago=60),
            _entry(app_name="heating", message="newest error", minutes_ago=1),
            _entry(app_name="heating", message="middle error", minutes_ago=30),
        ]

        digest = group_errors_by_app(entries, hours=24)

        assert digest["heating"]["sample_message"] == "newest error"

    def test_entries_outside_lookback_window_are_excluded(self) -> None:
        entries = [
            _entry(app_name="heating", message="recent", minutes_ago=30),
            _entry(app_name="heating", message="ancient", minutes_ago=60 * 48),
            _entry(app_name="stale_app", message="ancient only", minutes_ago=60 * 48),
        ]

        digest = group_errors_by_app(entries, hours=24)

        assert set(digest.keys()) == {"heating"}
        assert digest["heating"]["error_count"] == 1

    def test_below_error_level_is_excluded(self) -> None:
        entries = [
            _entry(app_name="heating", message="warn", level="WARNING", level_no=30),
            _entry(app_name="heating", message="info", level="INFO", level_no=20),
            _entry(app_name="heating", message="err", level="ERROR", level_no=40),
            _entry(app_name="heating", message="crit", level="CRITICAL", level_no=50),
        ]

        digest = group_errors_by_app(entries, hours=24)

        assert digest["heating"]["error_count"] == 2

    def test_none_app_name_attributed_to_engine(self) -> None:
        entries = [_entry(app_name=None, message="engine crash")]

        digest = group_errors_by_app(entries, hours=24)

        assert set(digest.keys()) == {"__engine__"}
        assert digest["__engine__"]["error_count"] == 1

    def test_empty_entries_produce_empty_digest(self) -> None:
        assert group_errors_by_app([], hours=24) == {}

    def test_sample_message_truncated_to_200_chars(self) -> None:
        entries = [_entry(app_name="heating", message="x" * 500)]

        digest = group_errors_by_app(entries, hours=24)

        assert digest["heating"]["sample_message"] == "x" * 200


# ---------------------------------------------------------------------------
# _build_digest_message
# ---------------------------------------------------------------------------


class TestBuildDigestMessage:
    def test_formats_title_and_per_app_sections(self) -> None:
        digest = group_errors_by_app(
            [
                _entry(app_name="heating", message="boom", minutes_ago=5),
                _entry(app_name="heating", message="boom again", minutes_ago=1),
                _entry(app_name="lights", message="flicker", minutes_ago=2),
            ],
            hours=24,
        )

        title, message = _build_digest_message(digest)

        assert title == "Domovoy: Daily Error Digest"
        assert "heating: 2 error(s)" in message
        assert "lights: 1 error(s)" in message
        assert "Sample: boom again" in message
        assert "Sample: flicker" in message

    def test_apps_sorted_alphabetically(self) -> None:
        digest = group_errors_by_app(
            [
                _entry(app_name="zebra", message="z"),
                _entry(app_name="alpha", message="a"),
            ],
            hours=24,
        )

        _, message = _build_digest_message(digest)

        assert message.index("alpha") < message.index("zebra")


# ---------------------------------------------------------------------------
# AppFailureNotifier.send_error_digest
# ---------------------------------------------------------------------------


class TestSendErrorDigest:
    async def test_sends_persistent_notification_with_digest_content(self) -> None:
        hass = _make_hass()
        notifier = _make_notifier()
        digest = group_errors_by_app([_entry(app_name="heating", message="boom")], hours=24)

        await notifier.send_error_digest(hass_core=hass, digest=digest)

        hass.call_service.assert_awaited_once()
        kwargs = hass.call_service.await_args.kwargs
        assert kwargs["domain"] == "persistent_notification"
        assert kwargs["service"] == "create"
        assert "Daily Error Digest" in kwargs["service_data"]["title"]
        assert "heating" in kwargs["service_data"]["message"]

    async def test_sends_notify_service_when_configured(self) -> None:
        hass = _make_hass()
        notifier = _make_notifier(notify_service="notify.mobile_app_pixel")
        digest = group_errors_by_app([_entry(app_name="heating", message="boom")], hours=24)

        await notifier.send_error_digest(hass_core=hass, digest=digest)

        domains = [c.kwargs["domain"] for c in hass.call_service.await_args_list]
        assert "persistent_notification" in domains
        assert "notify" in domains

    async def test_empty_digest_sends_nothing(self) -> None:
        hass = _make_hass()
        notifier = _make_notifier(notify_service="notify.mobile_app_pixel")

        await notifier.send_error_digest(hass_core=hass, digest={})

        hass.call_service.assert_not_awaited()

    async def test_ha_not_configured_does_not_raise(self) -> None:
        notifier = _make_notifier()
        digest = group_errors_by_app([_entry(app_name="heating", message="boom")], hours=24)

        await notifier.send_error_digest(hass_core=None, digest=digest)

    async def test_ha_disconnected_skips_delivery(self) -> None:
        hass = _make_hass(connected=False)
        notifier = _make_notifier()
        digest = group_errors_by_app([_entry(app_name="heating", message="boom")], hours=24)

        await notifier.send_error_digest(hass_core=hass, digest=digest)

        hass.call_service.assert_not_awaited()


# ---------------------------------------------------------------------------
# Engine send path (scheduled fire)
# ---------------------------------------------------------------------------


def _config_with_digest(digest: ErrorDigestConfig | None) -> MagicMock:
    config = MagicMock()
    config.notifications.error_digest = digest
    return config


class TestEngineSendErrorDigest:
    async def test_scheduled_fire_sends_digest_via_notifier(self) -> None:
        notifier = MagicMock()
        notifier.send_error_digest = AsyncMock()
        hass = _make_hass()
        engine = _make_engine(notifier, hass)

        ring_buffer = MagicMock()
        ring_buffer.get_entries.return_value = [
            _entry(app_name="heating", message="boom 1", minutes_ago=10),
            _entry(app_name="heating", message="boom 2", minutes_ago=5),
        ]

        with (
            patch(
                "domovoy.core.engine.engine.get_main_config",
                return_value=_config_with_digest(_digest_config()),
            ),
            patch(
                "domovoy.core.logging.get_ring_buffer_handler",
                return_value=ring_buffer,
            ),
        ):
            await engine._AppEngine__send_error_digest()  # type: ignore[attr-defined]  # noqa: SLF001

        notifier.send_error_digest.assert_awaited_once()
        kwargs = notifier.send_error_digest.await_args.kwargs
        assert kwargs["hass_core"] is hass
        digest = kwargs["digest"]
        assert digest["heating"]["error_count"] == 2

    async def test_empty_ring_buffer_passes_empty_digest(self) -> None:
        """An empty day flows through as an empty digest — the notifier sends nothing."""
        hass = _make_hass()
        notifier = _make_notifier()
        engine = _make_engine(notifier, hass)

        ring_buffer = MagicMock()
        ring_buffer.get_entries.return_value = []

        with (
            patch(
                "domovoy.core.engine.engine.get_main_config",
                return_value=_config_with_digest(_digest_config()),
            ),
            patch(
                "domovoy.core.logging.get_ring_buffer_handler",
                return_value=ring_buffer,
            ),
        ):
            await engine._AppEngine__send_error_digest()  # type: ignore[attr-defined]  # noqa: SLF001

        # The real notifier received an empty digest and sent nothing to HA.
        hass.call_service.assert_not_awaited()

    async def test_disabled_digest_is_noop(self) -> None:
        notifier = MagicMock()
        notifier.send_error_digest = AsyncMock()
        engine = _make_engine(notifier, None)

        with patch(
            "domovoy.core.engine.engine.get_main_config",
            return_value=_config_with_digest(_digest_config(enabled=False)),
        ):
            await engine._AppEngine__send_error_digest()  # type: ignore[attr-defined]  # noqa: SLF001

        notifier.send_error_digest.assert_not_awaited()

    async def test_absent_digest_config_is_noop(self) -> None:
        notifier = MagicMock()
        notifier.send_error_digest = AsyncMock()
        engine = _make_engine(notifier, None)

        with patch(
            "domovoy.core.engine.engine.get_main_config",
            return_value=_config_with_digest(None),
        ):
            await engine._AppEngine__send_error_digest()  # type: ignore[attr-defined]  # noqa: SLF001

        notifier.send_error_digest.assert_not_awaited()

    async def test_notifier_exception_is_swallowed(self) -> None:
        notifier = MagicMock()
        notifier.send_error_digest = AsyncMock(side_effect=RuntimeError("HA exploded"))
        engine = _make_engine(notifier, None)

        ring_buffer = MagicMock()
        ring_buffer.get_entries.return_value = [_entry(app_name="heating", message="boom")]

        with (
            patch(
                "domovoy.core.engine.engine.get_main_config",
                return_value=_config_with_digest(_digest_config()),
            ),
            patch(
                "domovoy.core.logging.get_ring_buffer_handler",
                return_value=ring_buffer,
            ),
        ):
            await engine._AppEngine__send_error_digest()  # type: ignore[attr-defined]  # noqa: SLF001

    async def test_schedule_creates_background_task(self) -> None:
        engine = AppEngine.__new__(AppEngine)
        engine._error_digest_task = None

        engine._AppEngine__schedule_error_digest(  # type: ignore[attr-defined]  # noqa: SLF001
            _config_with_digest(_digest_config()),
        )

        task = engine._error_digest_task
        assert task is not None
        assert not task.done()
        task.cancel()


# ---------------------------------------------------------------------------
# Config validation and defaults
# ---------------------------------------------------------------------------


class TestErrorDigestConfig:
    def test_disabled_by_default(self) -> None:
        assert ErrorDigestConfig().enabled is False

    def test_failure_notifications_default_has_no_digest(self) -> None:
        assert FailureNotificationsConfig().error_digest is None

    def test_defaults_pass_validation(self) -> None:
        ErrorDigestConfig().validate()

    def test_valid_config_passes(self) -> None:
        _digest_config(time="23:59", min_level="WARNING", lookback_hours=48).validate()

    @pytest.mark.parametrize("bad_time", ["9am", "25:00", "12:60", "12", "12:00:00", "ab:cd", ""])
    def test_bad_time_format_raises(self, bad_time: str) -> None:
        with pytest.raises(ValueError, match=r"error_digest\.time"):
            _digest_config(time=bad_time).validate()

    def test_bad_min_level_raises(self) -> None:
        with pytest.raises(ValueError, match="min_level"):
            _digest_config(min_level="LOUD").validate()

    def test_bad_lookback_hours_raises(self) -> None:
        with pytest.raises(ValueError, match="lookback_hours"):
            _digest_config(lookback_hours=0).validate()

    def test_parent_validate_calls_digest_validate(self) -> None:
        config = FailureNotificationsConfig(error_digest=_digest_config(time="nope"))
        with pytest.raises(ValueError, match=r"error_digest\.time"):
            config.validate()

    def test_parent_validate_passes_with_valid_digest(self) -> None:
        FailureNotificationsConfig(error_digest=_digest_config()).validate()

    def test_parent_validate_passes_with_no_digest(self) -> None:
        FailureNotificationsConfig().validate()
