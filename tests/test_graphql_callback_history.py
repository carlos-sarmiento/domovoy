"""GraphQL ``invocations`` field on callbacks.

Builds the real schema and executes a query so the resolver + type mapping are
covered.
"""

from __future__ import annotations

from contextlib import ExitStack
from typing import Any
from unittest.mock import MagicMock, patch

import pytz

from domovoy.core.app_infra import AppStatus, AppWrapper, EventCallbackRegistration
from domovoy.core.configuration import CallbackHistoryConfig
from domovoy.core.logging.ring_buffer_handler import LogEntry
from domovoy.core.services.webapi.schema import build_schema


class _FakeConfig:
    timezone = "UTC"

    def __init__(self) -> None:
        self.callback_history = CallbackHistoryConfig()

    def get_timezone(self) -> Any:
        return pytz.timezone(self.timezone)

    def get_astral_location(self) -> None:
        return None


def _no_logs(**_: Any) -> list[LogEntry]:
    return []


async def _wrapper_with_history() -> AppWrapper:
    wrapper = AppWrapper(
        config=MagicMock(),
        app_name="alpha",
        filepath="/apps/alpha.py",
        module_name="alpha_apps",
        class_name="AlphaApp",
        status=AppStatus.RUNNING,
        logging_config_name="test",
        app_name_for_logs="AlphaApp.alpha",
    )
    wrapper.event_callbacks["event-1"] = EventCallbackRegistration(
        id="event-1",
        callback=lambda: None,
        is_registered=True,
        events=["ev"],
    )

    async def cb(_val: int) -> None:
        if _val == 2:
            raise ValueError("boom")

    with ExitStack() as stack:
        stack.enter_context(patch("domovoy.core.app_infra.get_main_config", return_value=_FakeConfig()))
        instrumented = wrapper.instrument_app_callback(cb)
        await instrumented("event-1", 1)
        try:
            await instrumented("event-1", 2)
        except ValueError:
            pass

    return wrapper


async def test_graphql_exposes_invocations() -> None:
    wrapper = await _wrapper_with_history()

    async def get_apps() -> dict[str, AppWrapper]:
        return {"alpha": wrapper}

    schema = build_schema(
        get_all_apps_by_name=get_apps,
        get_log_entries=_no_logs,
        request_shutdown=None,
    )

    query = """
    query {
      application(appName: "alpha") {
        callbacks {
          nodes {
            id
            invocations(limit: 10) {
              outcome
              durationMs
              exceptionRepr
              payload
            }
          }
        }
      }
    }
    """
    result = await schema.execute(query)
    assert result.errors is None, result.errors
    assert result.data is not None
    nodes = result.data["application"]["callbacks"]["nodes"]
    event_node = next(n for n in nodes if n["id"] == "event-1")
    invocations = event_node["invocations"]
    assert len(invocations) == 2
    # Newest first: the error is most recent.
    assert invocations[0]["outcome"] == "error"
    assert invocations[0]["exceptionRepr"] is not None
    assert invocations[1]["outcome"] == "ok"


async def test_graphql_invocations_empty_for_callback_without_history() -> None:
    wrapper = AppWrapper(
        config=MagicMock(),
        app_name="alpha",
        filepath="/apps/alpha.py",
        module_name="alpha_apps",
        class_name="AlphaApp",
        status=AppStatus.RUNNING,
        logging_config_name="test",
        app_name_for_logs="AlphaApp.alpha",
    )
    wrapper.event_callbacks["event-1"] = EventCallbackRegistration(
        id="event-1",
        callback=lambda: None,
        is_registered=True,
        events=["ev"],
    )

    async def get_apps() -> dict[str, AppWrapper]:
        return {"alpha": wrapper}

    schema = build_schema(
        get_all_apps_by_name=get_apps,
        get_log_entries=_no_logs,
        request_shutdown=None,
    )
    result = await schema.execute(
        '{ application(appName: "alpha") { callbacks { nodes { invocations { outcome } } } } }',
    )
    assert result.errors is None, result.errors
    assert result.data is not None
    nodes = result.data["application"]["callbacks"]["nodes"]
    assert nodes[0]["invocations"] == []
