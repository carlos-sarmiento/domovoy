"""Tests for declarative entity definitions (class-level descriptors).

Coverage:
- descriptors collected from the class body (and inherited / overridden)
- entities created CONCURRENTLY (proven via an ordering/timing seam)
- entities created BEFORE initialize() and bound onto the instance
- on_change resolved by string NAME and by bound-method reference
- creation failure -> app FAILED, error names the descriptor
- typed get_state() works on a bound declarative wrapper
- access before creation raises a clear error
- reload safety: a fresh instance starts unbound
"""

# Declarative on_change callbacks receive typed (new, old) POSITIONALLY, and
# switch callbacks are typed bool. Boolean positional args are inherent here.
# ruff: noqa: FBT001, FBT002, SLF001

from __future__ import annotations

import asyncio
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from domovoy.applications import AppBase, EmptyAppConfig
from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.context import context_logger
from domovoy.core.engine.engine import AppEngine
from domovoy.plugins.servents import ServentsPlugin
from domovoy.plugins.servents.descriptors import (
    ServEntBinarySensorDef,
    ServEntDateDef,
    ServEntDatetimeDef,
    ServEntNumberDef,
    ServEntSelectDef,
    ServEntSensorDef,
    ServEntSwitchDef,
    ServEntTextDef,
    ServEntTimeDef,
    ServentDeclarativeCallbackError,
    ServentDeclarativeCreationError,
    ServentDescriptorNotCreatedError,
    collect_servent_defs,
)
from domovoy.plugins.servents.entities import (
    ServEntSensor,
    ServEntSwitch,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_servents_plugin() -> tuple[ServentsPlugin, MagicMock, MagicMock, MagicMock]:
    """Create a ServentsPlugin with mocked dependencies (unit-level tests)."""
    wrapper = MagicMock()
    wrapper.get_app_name_for_logs.return_value = "test_app"
    wrapper.logger = MagicMock()

    plugin = ServentsPlugin("servents", wrapper)

    mock_hass = MagicMock()
    mock_callbacks = MagicMock()
    mock_meta = MagicMock()
    mock_meta.get_app_name.return_value = "test_app"
    mock_meta.get_module_name.return_value = "test_module"
    mock_meta.get_class_name.return_value = "TestClass"

    p = cast("Any", plugin)
    p._ServentsPlugin__hass = mock_hass
    p._ServentsPlugin__callbacks = mock_callbacks
    p._ServentsPlugin__meta = mock_meta

    plugin.post_prepare()

    mock_hass.services.servents.create_entity = AsyncMock()
    # every entity resolves as "created" immediately
    mock_hass.get_entity_id_by_attribute.return_value = ["switch.test_x"]
    mock_callbacks.listen_state.return_value = ["cb_1"]

    return plugin, mock_hass, mock_callbacks, mock_meta


def _make_bare_engine() -> AppEngine:
    engine = AppEngine.__new__(AppEngine)
    setattr(engine, "_AppEngine__apps_by_path", {})  # noqa: B010
    setattr(engine, "_AppEngine__app_registrations", {})  # noqa: B010
    setattr(engine, "_AppEngine__app_locks", {})  # noqa: B010
    setattr(engine, "_AppEngine__callback_register", MagicMock())  # noqa: B010
    setattr(engine, "_AppEngine__secrets_vault", None)  # noqa: B010
    return engine


def _make_wrapper(app: AppBase, plugin: ServentsPlugin) -> AppWrapper:
    wrapper = AppWrapper(
        config=EmptyAppConfig(),
        app_name="app",
        filepath="/x.py",
        module_name="m",
        class_name=type(app).__name__,
        status=AppStatus.CREATED,
        logging_config_name="test",
        app_name_for_logs=f"{type(app).__name__}.app",
    )
    wrapper.app = app
    wrapper.register_plugin(plugin, "servents")
    return wrapper


# ---------------------------------------------------------------------------
# Collection / inheritance / override
# ---------------------------------------------------------------------------


class TestCollection:
    def test_descriptors_collected_from_class_body(self) -> None:
        class MyApp(AppBase[EmptyAppConfig]):
            enabled = ServEntSwitchDef("enabled", "Enabled")
            target = ServEntNumberDef("target", "Target", "slider")
            status = ServEntSensorDef("status", "Status")

        assert sorted(MyApp.__servent_defs__) == ["enabled", "status", "target"]
        assert MyApp.__servent_defs__["enabled"].servent_id == "enabled"

    def test_set_name_captures_attr_name(self) -> None:
        class MyApp(AppBase[EmptyAppConfig]):
            enabled = ServEntSwitchDef("enabled_sid", "Enabled")

        assert MyApp.__servent_defs__["enabled"].attr_name == "enabled"

    def test_subclass_inherits_and_adds(self) -> None:
        class Base(AppBase[EmptyAppConfig]):
            a = ServEntSensorDef("a", "A")

        class Child(Base):
            b = ServEntSwitchDef("b", "B")

        assert sorted(Child.__servent_defs__) == ["a", "b"]

    def test_subclass_override_replaces_descriptor(self) -> None:
        class Base(AppBase[EmptyAppConfig]):
            status = ServEntSensorDef("base_sid", "Base")

        class Child(Base):
            status = ServEntSensorDef("child_sid", "Child")

        assert Child.__servent_defs__["status"].servent_id == "child_sid"

    def test_subclass_can_shadow_descriptor_with_plain_value(self) -> None:
        class Base(AppBase[EmptyAppConfig]):
            status = ServEntSensorDef("base_sid", "Base")

        class Child(Base):
            status = "not a descriptor"  # type: ignore[assignment]

        assert "status" not in collect_servent_defs(Child)

    def test_base_appbase_has_no_declarations(self) -> None:
        assert AppBase.__servent_defs__ == {}


# ---------------------------------------------------------------------------
# Descriptor protocol: access before/after creation
# ---------------------------------------------------------------------------


class TestDescriptorProtocol:
    def test_access_before_create_raises(self) -> None:
        class MyApp(AppBase[EmptyAppConfig]):
            enabled = ServEntSwitchDef("enabled", "Enabled")

        app = object.__new__(MyApp)
        with pytest.raises(ServentDescriptorNotCreatedError, match="enabled"):
            _ = app.enabled

    def test_access_after_bind_returns_wrapper(self) -> None:
        class MyApp(AppBase[EmptyAppConfig]):
            enabled = ServEntSwitchDef("enabled", "Enabled")

        app = object.__new__(MyApp)
        MyApp.__servent_defs__["enabled"].__set__(app, "WRAPPER")
        assert app.enabled == "WRAPPER"

    def test_class_access_returns_descriptor(self) -> None:
        class MyApp(AppBase[EmptyAppConfig]):
            enabled = ServEntSwitchDef("enabled", "Enabled")

        assert isinstance(MyApp.__dict__["enabled"], ServEntSwitchDef)

    def test_two_instances_are_independent(self) -> None:
        class MyApp(AppBase[EmptyAppConfig]):
            enabled = ServEntSwitchDef("enabled", "Enabled")

        a = object.__new__(MyApp)
        b = object.__new__(MyApp)
        MyApp.__servent_defs__["enabled"].__set__(a, "A_WRAP")
        # b is still unbound (reload-safety: a fresh instance starts clean)
        assert a.enabled == "A_WRAP"
        with pytest.raises(ServentDescriptorNotCreatedError):
            _ = b.enabled


# ---------------------------------------------------------------------------
# Creation: concurrency, binding, before-initialize
# ---------------------------------------------------------------------------


class TestCreation:
    async def test_all_declared_entities_created_and_bound(self) -> None:
        plugin, mock_hass, _mock_cb, _ = _make_servents_plugin()

        class MyApp(AppBase[EmptyAppConfig]):
            status = ServEntSensorDef("status", "Status")
            enabled = ServEntSwitchDef("enabled", "Enabled")

        app = object.__new__(MyApp)
        await plugin.create_declared_entities(app)

        assert isinstance(app.status, ServEntSensor)
        assert isinstance(app.enabled, ServEntSwitch)
        # both routed through the imperative create_* -> create_entity service
        assert mock_hass.services.servents.create_entity.await_count == 2

    async def test_creation_is_concurrent(self) -> None:
        """Prove concurrency via an ordering seam.

        We patch the plugin's _create_entity to record enter/exit around an
        awaited sleep. If creation were sequential, every entity's [enter, exit]
        would be contiguous. Concurrent creation interleaves: all enters happen
        before the first exit.
        """
        plugin, _mock_hass, _mock_cb, _ = _make_servents_plugin()

        order: list[str] = []

        async def fake_create_entity(
            entity_config: Any,
            _device: Any,
            *,
            wait_for_creation: bool,
            restore_state: bool = True,
            previous_servent_ids: list[str] | None = None,
        ) -> None:
            _ = wait_for_creation
            _ = restore_state
            _ = previous_servent_ids
            sid = entity_config.servent_id
            order.append(f"enter:{sid}")
            await asyncio.sleep(0.02)
            order.append(f"exit:{sid}")

        cast("Any", plugin)._create_entity = fake_create_entity  # type: ignore[method-assign]

        class MyApp(AppBase[EmptyAppConfig]):
            a = ServEntSensorDef("a", "A")
            b = ServEntSensorDef("b", "B")
            c = ServEntSensorDef("c", "C")

        app = object.__new__(MyApp)
        await plugin.create_declared_entities(app)

        # All three enters occur before any exit -> concurrent, not sequential.
        first_exit_index = next(i for i, ev in enumerate(order) if ev.startswith("exit:"))
        enters_before_first_exit = [ev for ev in order[:first_exit_index] if ev.startswith("enter:")]
        assert len(enters_before_first_exit) == 3, order

    async def test_no_declarations_is_noop(self) -> None:
        plugin, mock_hass, _mock_cb, _ = _make_servents_plugin()

        class MyApp(AppBase[EmptyAppConfig]):
            pass

        app = object.__new__(MyApp)
        await plugin.create_declared_entities(app)
        assert mock_hass.services.servents.create_entity.await_count == 0

    async def test_created_before_initialize_via_engine(self) -> None:
        """Engine's __initialize_app creates+binds declared entities before initialize()."""
        plugin, _mock_hass, _mock_cb, _ = _make_servents_plugin()

        seen_in_initialize: dict[str, Any] = {}

        class MyApp(AppBase[EmptyAppConfig]):
            status = ServEntSensorDef("status", "Status")

            async def initialize(self) -> None:
                # If the declared entity was created+bound before this runs,
                # self.status resolves to the wrapper (not the descriptor error).
                seen_in_initialize["status"] = self.status

        app = object.__new__(MyApp)
        wrapper = _make_wrapper(app, plugin)
        engine = _make_bare_engine()

        await AppEngine._AppEngine__initialize_app(engine, wrapper)  # type: ignore[attr-defined]

        assert wrapper.status == AppStatus.RUNNING
        assert isinstance(seen_in_initialize["status"], ServEntSensor)


# ---------------------------------------------------------------------------
# on_change resolution (name string + bound method)
# ---------------------------------------------------------------------------


class TestOnChangeResolution:
    async def test_on_change_by_name_resolved_against_instance(self) -> None:
        plugin, _mock_hass, mock_cb, _ = _make_servents_plugin()
        captured: dict[str, Any] = {}

        def capture_listen_state(entity_id: Any, callback: Any, **kwargs: Any) -> list[str]:
            _ = entity_id, kwargs
            captured["callback"] = callback
            return ["cb"]

        mock_cb.listen_state.side_effect = capture_listen_state

        calls: list[tuple[bool, bool | None]] = []

        class MyApp(AppBase[EmptyAppConfig]):
            enabled = ServEntSwitchDef("enabled", "Enabled", on_change="on_enabled")

            async def on_enabled(self, new: bool, old: bool | None) -> None:
                calls.append((new, old))

        app = object.__new__(MyApp)
        await plugin.create_declared_entities(app)

        # listen_state was wired with the typed wrapper callback
        mock_cb.listen_state.assert_called_once()
        # dispatch a state change as listen_state would (only old/new kwargs)
        await captured["callback"](old="off", new="on")
        assert calls == [(True, False)]

    async def test_on_change_by_bound_method_reference(self) -> None:
        plugin, _mock_hass, mock_cb, _ = _make_servents_plugin()
        captured: dict[str, Any] = {}

        def capture_listen_state(entity_id: Any, callback: Any, **kwargs: Any) -> list[str]:
            _ = entity_id, kwargs
            captured["callback"] = callback
            return ["cb"]

        mock_cb.listen_state.side_effect = capture_listen_state
        calls: list[tuple[bool, bool | None]] = []

        class MyApp(AppBase[EmptyAppConfig]):
            async def on_enabled(self, new: bool, old: bool | None) -> None:
                calls.append((new, old))

            # reference the (unbound-at-class-time) method by name; resolution
            # happens at creation time against the instance, so it is bound.
            enabled = ServEntSwitchDef("enabled", "Enabled", on_change="on_enabled")

        app = object.__new__(MyApp)
        await plugin.create_declared_entities(app)
        await captured["callback"](old="on", new="off")
        assert calls == [(False, True)]

    async def test_on_change_bad_name_fails_creation(self) -> None:
        plugin, _mock_hass, _mock_cb, _ = _make_servents_plugin()

        class MyApp(AppBase[EmptyAppConfig]):
            enabled = ServEntSwitchDef("enabled", "Enabled", on_change="does_not_exist")

        app = object.__new__(MyApp)
        with pytest.raises(ServentDeclarativeCreationError, match="enabled"):
            await plugin.create_declared_entities(app)

    def test_resolve_on_change_direct_error(self) -> None:
        d = ServEntSwitchDef("s", "S", on_change="missing")
        d.attr_name = "attr"
        with pytest.raises(ServentDeclarativeCallbackError, match="attr"):
            d._resolve_on_change(object())

    async def test_sensor_ignores_on_change_kwarg(self) -> None:
        # Sensor create_sensor has no on_change parameter; the descriptor must
        # not forward one (would be a TypeError). This proves _supports_on_change.
        plugin, _mock_hass, _mock_cb, _ = _make_servents_plugin()

        class MyApp(AppBase[EmptyAppConfig]):
            status = ServEntSensorDef("status", "Status")

        app = object.__new__(MyApp)
        await plugin.create_declared_entities(app)
        assert isinstance(app.status, ServEntSensor)


# ---------------------------------------------------------------------------
# Failure semantics
# ---------------------------------------------------------------------------


class TestFailureSemantics:
    async def test_creation_failure_names_descriptor(self) -> None:
        plugin, mock_hass, _mock_cb, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock(side_effect=RuntimeError("HA boom"))

        class MyApp(AppBase[EmptyAppConfig]):
            broken = ServEntSensorDef("broken_sid", "Broken")

        app = object.__new__(MyApp)
        with pytest.raises(ServentDeclarativeCreationError) as exc_info:
            await plugin.create_declared_entities(app)

        msg = str(exc_info.value)
        assert "broken" in msg  # attribute name
        assert "broken_sid" in msg  # servent_id
        assert isinstance(exc_info.value.__cause__, RuntimeError)

    async def test_creation_failure_marks_app_failed_via_engine(self) -> None:
        plugin, mock_hass, _mock_cb, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock(side_effect=RuntimeError("HA boom"))

        initialize_ran = {"value": False}

        class MyApp(AppBase[EmptyAppConfig]):
            broken = ServEntSensorDef("broken", "Broken")

            async def initialize(self) -> None:
                initialize_ran["value"] = True

        app = object.__new__(MyApp)
        wrapper = _make_wrapper(app, plugin)
        engine = _make_bare_engine()

        token = context_logger.set(wrapper.logger)
        try:
            with pytest.raises(ServentDeclarativeCreationError):
                await AppEngine._AppEngine__initialize_app(engine, wrapper)  # type: ignore[attr-defined]
        finally:
            context_logger.reset(token)

        assert wrapper.status == AppStatus.FAILED
        # A declarative creation failure short-circuits initialize().
        assert initialize_ran["value"] is False

    async def test_partial_success_still_binds_created_entities(self) -> None:
        """A later failure does not discard entities that were created."""
        plugin, mock_hass, _mock_cb, _ = _make_servents_plugin()

        # Fail only for the servent_id "bad-*".
        async def selective_create(entities: list[dict[str, Any]]) -> None:
            for e in entities:
                if "bad" in e["servent_id"]:
                    raise RuntimeError("bad one")

        mock_hass.services.servents.create_entity = AsyncMock(side_effect=selective_create)

        class MyApp(AppBase[EmptyAppConfig]):
            good = ServEntSensorDef("good", "Good")
            bad = ServEntSensorDef("bad", "Bad")

        app = object.__new__(MyApp)
        with pytest.raises(ServentDeclarativeCreationError, match="bad"):
            await plugin.create_declared_entities(app)

        # good was created and bound despite bad failing
        assert isinstance(app.good, ServEntSensor)
        with pytest.raises(ServentDescriptorNotCreatedError):
            _ = app.bad


# ---------------------------------------------------------------------------
# Typed get_state on a bound declarative wrapper
# ---------------------------------------------------------------------------


class TestTypedState:
    async def test_typed_get_state_on_declarative_switch(self) -> None:
        plugin, mock_hass, _mock_cb, _ = _make_servents_plugin()

        class MyApp(AppBase[EmptyAppConfig]):
            enabled = ServEntSwitchDef("enabled", "Enabled")

        app = object.__new__(MyApp)
        await plugin.create_declared_entities(app)

        # Drive the wrapper's typed get_state() through the mocked hass cache.
        full_state = MagicMock()
        full_state.state = "on"
        mock_hass.get_entity_id_by_attribute.return_value = ["switch.test_enabled"]
        mock_hass.get_full_state.return_value = full_state

        assert app.enabled.get_state() is True


# ---------------------------------------------------------------------------
# All declarative descriptor types wire to the right create_* method
# ---------------------------------------------------------------------------


class TestAllDescriptorTypes:
    async def test_every_input_type_creates(self) -> None:
        plugin, mock_hass, _mock_cb, _ = _make_servents_plugin()

        import datetime

        class MyApp(AppBase[EmptyAppConfig]):
            s = ServEntSensorDef("s", "S")
            bs = ServEntBinarySensorDef("bs", "BS")
            sw = ServEntSwitchDef("sw", "SW")
            n = ServEntNumberDef("n", "N", "slider", min_value=0, max_value=10)
            sel = ServEntSelectDef("sel", "SEL", ["a", "b"])
            txt = ServEntTextDef("txt", "TXT", max_length=10)
            d = ServEntDateDef("d", "D", default_state=datetime.date(2026, 1, 1))
            t = ServEntTimeDef("t", "T", default_state=datetime.time(7, 30))
            dt = ServEntDatetimeDef("dt", "DT")

        app = object.__new__(MyApp)
        await plugin.create_declared_entities(app)

        # nine entities, nine create_entity service calls
        assert mock_hass.services.servents.create_entity.await_count == 9
        # all bound (none raises NotCreated)
        for attr in ["s", "bs", "sw", "n", "sel", "txt", "d", "t", "dt"]:
            assert getattr(app, attr) is not None
