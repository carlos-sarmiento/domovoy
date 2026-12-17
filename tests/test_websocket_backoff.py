from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from domovoy.plugins.hass.api import (
    _MAX_AUTH_FAILURES,
    _RECONNECT_BACKOFF_FACTOR,
    _RECONNECT_INITIAL_DELAY,
    _RECONNECT_MAX_DELAY,
    HassWebsocketApi,
)
from domovoy.plugins.hass.exceptions import HassApiAuthenticationError


class TestReconnectBackoff:
    """Tests for exponential-backoff reconnection in the WebSocket client."""

    @pytest.fixture
    def api(self) -> HassWebsocketApi:
        return HassWebsocketApi(
            uri="ws://localhost:8123",
            access_token="test_token",
            connection_state_callback=AsyncMock(),
        )

    async def test_retries_with_exponential_backoff(self, api: HassWebsocketApi) -> None:
        """Successive connection failures back off geometrically, capped at the max."""
        recorded_delays: list[float] = []
        call_count = 0
        max_failures = 4

        async def tracking_sleep_or_stop(delay: float) -> None:
            recorded_delays.append(delay)

        async def fail_then_succeed(*_args: object, **_kwargs: object) -> MagicMock:
            nonlocal call_count
            call_count += 1
            if call_count <= max_failures:
                raise ConnectionError("Test connection failure")
            return MagicMock()

        with (
            patch.object(api, "_HassWebsocketApi__connect_to_ha", side_effect=fail_then_succeed),
            patch.object(api, "_HassWebsocketApi__sleep_or_stop", side_effect=tracking_sleep_or_stop),
            patch.object(api, "_HassWebsocketApi__authenticate", new_callable=AsyncMock),
            patch.object(api, "_HassWebsocketApi__notify_connection_state_update"),
            patch.object(api, "_HassWebsocketApi__prep_for_connection"),
            patch.object(api, "hass_message_receiver", new_callable=AsyncMock),
            patch.object(api, "producer_handler", new_callable=AsyncMock),
        ):
            future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            await api._connect_and_listen(future)

        assert len(recorded_delays) == max_failures
        expected = [
            min(_RECONNECT_INITIAL_DELAY * (_RECONNECT_BACKOFF_FACTOR**i), _RECONNECT_MAX_DELAY)
            for i in range(max_failures)
        ]
        assert recorded_delays == expected

    async def test_backoff_capped_at_max_delay(self, api: HassWebsocketApi) -> None:
        """Delay never exceeds the configured maximum no matter how many failures occur."""
        recorded_delays: list[float] = []
        call_count = 0
        max_failures = 20

        async def tracking_sleep_or_stop(delay: float) -> None:
            recorded_delays.append(delay)

        async def fail_then_succeed(*_args: object, **_kwargs: object) -> MagicMock:
            nonlocal call_count
            call_count += 1
            if call_count <= max_failures:
                raise ConnectionError("Test connection failure")
            return MagicMock()

        with (
            patch.object(api, "_HassWebsocketApi__connect_to_ha", side_effect=fail_then_succeed),
            patch.object(api, "_HassWebsocketApi__sleep_or_stop", side_effect=tracking_sleep_or_stop),
            patch.object(api, "_HassWebsocketApi__authenticate", new_callable=AsyncMock),
            patch.object(api, "_HassWebsocketApi__notify_connection_state_update"),
            patch.object(api, "_HassWebsocketApi__prep_for_connection"),
            patch.object(api, "hass_message_receiver", new_callable=AsyncMock),
            patch.object(api, "producer_handler", new_callable=AsyncMock),
        ):
            future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            await api._connect_and_listen(future)

        assert all(d <= _RECONNECT_MAX_DELAY for d in recorded_delays)
        assert recorded_delays[-1] == _RECONNECT_MAX_DELAY

    async def test_auth_failure_gives_up_after_max_attempts(self, api: HassWebsocketApi) -> None:
        """A persistently bad token stops retrying and fails the start future."""
        recorded_delays: list[float] = []

        async def tracking_sleep_or_stop(delay: float) -> None:
            recorded_delays.append(delay)

        async def always_fail_auth(*_args: object, **_kwargs: object) -> None:
            raise HassApiAuthenticationError

        with (
            patch.object(
                api,
                "_HassWebsocketApi__connect_to_ha",
                new_callable=AsyncMock,
                return_value=MagicMock(),
            ),
            patch.object(api, "_HassWebsocketApi__sleep_or_stop", side_effect=tracking_sleep_or_stop),
            patch.object(api, "_HassWebsocketApi__authenticate", side_effect=always_fail_auth),
            patch.object(api, "_HassWebsocketApi__notify_connection_state_update"),
            patch.object(api, "_HassWebsocketApi__prep_for_connection"),
            patch.object(api, "hass_message_receiver", new_callable=AsyncMock),
            patch.object(api, "producer_handler", new_callable=AsyncMock),
        ):
            future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            await api._connect_and_listen(future)

        # Sleeps only between attempts, so one fewer than the number of attempts.
        assert len(recorded_delays) == _MAX_AUTH_FAILURES - 1
        assert future.done()
        with pytest.raises(HassApiAuthenticationError):
            future.result()

    async def test_immediate_connection_no_delay(self, api: HassWebsocketApi) -> None:
        """A successful first connection attempt produces no backoff delays."""
        recorded_delays: list[float] = []

        async def tracking_sleep_or_stop(delay: float) -> None:
            recorded_delays.append(delay)

        with (
            patch.object(
                api,
                "_HassWebsocketApi__connect_to_ha",
                new_callable=AsyncMock,
                return_value=MagicMock(),
            ),
            patch.object(api, "_HassWebsocketApi__sleep_or_stop", side_effect=tracking_sleep_or_stop),
            patch.object(api, "_HassWebsocketApi__authenticate", new_callable=AsyncMock),
            patch.object(api, "_HassWebsocketApi__notify_connection_state_update"),
            patch.object(api, "_HassWebsocketApi__prep_for_connection"),
            patch.object(api, "hass_message_receiver", new_callable=AsyncMock),
            patch.object(api, "producer_handler", new_callable=AsyncMock),
        ):
            future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            await api._connect_and_listen(future)

        assert len(recorded_delays) == 0
