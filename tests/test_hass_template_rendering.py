"""Tests for Template rendering and subscriptions.

Covers:
- render_template one-shot subscribe/capture/unsubscribe pattern
- listen_template subscription with callback integration
- Template rendering with optional variables
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest

from domovoy.core.errors import DomovoyHassNotEnabledError
from domovoy.plugins.hass import HassPlugin
from domovoy.plugins.hass.types import HassData


class FakeHassCore:
    """Minimal HassCore stub for template tests."""

    def __init__(self) -> None:
        self.render_calls: list[dict[str, Any]] = []
        self.subscribe_calls: list[dict[str, Any]] = []
        self.captured_callbacks: list[Any] = []

    async def render_template(self, template: str, variables: HassData | None = None) -> HassData:
        self.render_calls.append({"template": template, "variables": variables})
        # Return a simple string result (HA would return various types)
        return {"result": "42"}

    async def subscribe_render_template(
        self,
        callback: Any,
        template: str,
        variables: HassData | None = None,
    ) -> int:
        self.subscribe_calls.append(
            {
                "template": template,
                "variables": variables,
                "subscription_id": 1,
            }
        )
        # Capture the callback for manual testing
        self.captured_callbacks.append(callback)
        return 1

    async def unsubscribe_render_template(self, subscription_id: int) -> bool:
        return True


# ---------------------------------------------------------------------------
# Template rendering helper tests
# ---------------------------------------------------------------------------


async def test_render_template_returns_result(mock_app_wrapper):
    """render_template should return the rendered result from HA."""
    fake_hass = FakeHassCore()
    plugin = HassPlugin("hass", mock_app_wrapper, fake_hass)  # type: ignore[arg-type]

    result = await plugin.render_template("{{ states('sensor.temp') }}")

    assert result == {"result": "42"}
    assert len(fake_hass.render_calls) == 1
    assert fake_hass.render_calls[0]["template"] == "{{ states('sensor.temp') }}"
    assert fake_hass.render_calls[0]["variables"] is None


async def test_render_template_with_variables(mock_app_wrapper):
    """render_template should pass variables to HA."""
    fake_hass = FakeHassCore()
    plugin = HassPlugin("hass", mock_app_wrapper, fake_hass)  # type: ignore[arg-type]

    variables = {"x": 5, "y": 10}
    result = await plugin.render_template("{{ x + y }}", variables=variables)  # type: ignore[arg-type]

    assert len(fake_hass.render_calls) == 1
    assert fake_hass.render_calls[0]["variables"] == variables


async def test_render_template_disabled_raises(mock_app_wrapper):
    """render_template should raise when HA is disabled."""
    plugin = HassPlugin("hass", mock_app_wrapper, None)  # type: ignore[arg-type]

    with pytest.raises(DomovoyHassNotEnabledError):
        await plugin.render_template("{{ states('sensor.temp') }}")


async def test_listen_template_calls_callback(mock_app_wrapper):
    """listen_template should call the callback when template is re-rendered."""
    from unittest.mock import MagicMock

    fake_hass = FakeHassCore()
    plugin = HassPlugin("hass", mock_app_wrapper, fake_hass)  # type: ignore[arg-type]

    # Setup fake callbacks plugin to avoid missing plugin error
    fake_cbs = MagicMock()
    mock_app_wrapper.plugins[type(None)] = fake_cbs

    called_with = []

    async def on_template_result(result: Any) -> None:
        called_with.append(result)

    subscription_id = await plugin.listen_template("{{ states('light.kitchen') }}", on_template_result)

    assert subscription_id == "1"
    assert len(fake_hass.captured_callbacks) == 1

    # Simulate HA sending a template re-render event
    captured_cb = fake_hass.captured_callbacks[0]
    await captured_cb(1, {"result": "on"})

    assert len(called_with) == 1
    assert called_with[0] == "on"


async def test_listen_template_with_variables(mock_app_wrapper):
    """listen_template should pass variables to HA."""
    fake_hass = FakeHassCore()
    plugin = HassPlugin("hass", mock_app_wrapper, fake_hass)  # type: ignore[arg-type]

    async def callback(_: Any) -> None:
        pass

    variables = {"light": "light.kitchen"}
    await plugin.listen_template("{{ is_state(light, 'on') }}", callback, variables=variables)  # type: ignore[arg-type]

    assert len(fake_hass.subscribe_calls) == 1
    assert fake_hass.subscribe_calls[0]["variables"] == variables


async def test_listen_template_disabled_raises(mock_app_wrapper):
    """listen_template should raise when HA is disabled."""
    plugin = HassPlugin("hass", mock_app_wrapper, None)  # type: ignore[arg-type]

    async def callback(_: Any) -> None:
        pass

    with pytest.raises(DomovoyHassNotEnabledError):
        await plugin.listen_template("{{ states('sensor.temp') }}", callback)


async def test_listen_template_with_extra_args(mock_app_wrapper):
    """listen_template should pass extra positional and keyword arguments to callback."""
    from unittest.mock import MagicMock

    fake_hass = FakeHassCore()
    plugin = HassPlugin("hass", mock_app_wrapper, fake_hass)  # type: ignore[arg-type]

    # Setup fake callbacks plugin
    fake_cbs = MagicMock()
    mock_app_wrapper.plugins[type(None)] = fake_cbs

    called_with = []

    async def on_template(result: Any, app_name: str, extra_param: str = "") -> None:
        called_with.append((result, app_name, extra_param))

    # Pass extra args after variables (which is None in this case)
    await plugin.listen_template(
        "{{ is_state('light.kitchen', 'on') }}",
        on_template,
        None,  # variables
        "my_app",  # callback_args
        extra_param="test",  # callback_kwargs
    )

    assert len(fake_hass.captured_callbacks) == 1
    # Simulate HA sending an event
    captured_cb = fake_hass.captured_callbacks[0]
    await captured_cb(1, {"result": "on"})

    assert len(called_with) == 1
    assert called_with[0] == ("on", "my_app", "test")


# ---------------------------------------------------------------------------
# Integration-like tests with mock WS transport
# ---------------------------------------------------------------------------


async def test_render_template_sequence(mock_app_wrapper):
    """Multiple render_template calls should work independently."""
    fake_hass = FakeHassCore()
    plugin = HassPlugin("hass", mock_app_wrapper, fake_hass)  # type: ignore[arg-type]

    result1 = await plugin.render_template("{{ 1 + 1 }}")
    result2 = await plugin.render_template("{{ 2 + 2 }}")

    assert result1 == {"result": "42"}
    assert result2 == {"result": "42"}
    assert len(fake_hass.render_calls) == 2


async def test_listen_template_complex_template(mock_app_wrapper):
    """listen_template should work with complex Jinja expressions."""
    fake_hass = FakeHassCore()
    plugin = HassPlugin("hass", mock_app_wrapper, fake_hass)  # type: ignore[arg-type]

    async def callback(_: Any) -> None:
        pass

    # Complex template expression
    template = "{{ expand('group.all_lights') | selectattr('state','eq','on') | list | count }}"
    subscription_id = await plugin.listen_template(template, callback)

    assert subscription_id == "1"
    assert len(fake_hass.subscribe_calls) == 1
    assert fake_hass.subscribe_calls[0]["template"] == template
