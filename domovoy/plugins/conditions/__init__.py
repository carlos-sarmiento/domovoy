"""ConditionsPlugin — imperative condition-checking.

Provides ``self.conditions.check(cond)`` on every ``AppBase`` instance so apps
can evaluate a condition guard outside of a listener ``when=`` context.

Example::

    from domovoy.plugins.callbacks.conditions import SunIs, StateIs, AllOf

    class MyApp(AppBase[MyConfig]):
        async def some_method(self) -> None:
            if await self.conditions.check(SunIs("below_horizon")):
                await self.hass.services.light.turn_on(entity_id=self.config.lamp)

            # Compose multiple conditions:
            if await self.conditions.check(
                AllOf(StateIs(self.config.person, "home"), SunIs("above_horizon"))
            ):
                ...

"""

from __future__ import annotations

from typing import TYPE_CHECKING

from domovoy.plugins.callbacks.conditions import AnyCondition, _wrap_callable, evaluate_condition
from domovoy.plugins.plugins import AppPlugin

if TYPE_CHECKING:
    from domovoy.plugins.hass import HassPlugin


class ConditionsPlugin(AppPlugin):
    """Plugin exposing ``check()`` for imperative condition evaluation.

    Automatically wired onto every ``AppBase`` as ``self.conditions``. Inject
    the HassPlugin at startup so state-based conditions can read the cache.
    """

    _hass: HassPlugin | None = None

    def prepare(self) -> None:
        from domovoy.plugins import hass  # noqa: PLC0415

        self._hass = self._wrapper.get_plugin(hass.HassPlugin)

    async def check(self, condition: AnyCondition) -> bool:
        """Evaluate a condition guard, returning ``True`` if it passes.

        Accepts any object that satisfies the ``Condition`` protocol (built-in
        helpers like ``StateIs``, ``TimeBetween``, ``AnyOf``, ``Not``, or a
        plain callable returning ``bool``).

        Args:
            condition: A condition object or zero-argument callable.

        Returns:
            ``True`` if the condition evaluates to a truthy value, ``False``
            otherwise. Exceptions inside the condition are not caught — they
            propagate to the caller.

        """
        cond = _wrap_callable(condition)
        return await evaluate_condition(cond, hass=self._hass)
