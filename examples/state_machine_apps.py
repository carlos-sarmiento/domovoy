# Domovoy example: state machine
# What it does: mirrors a garage-door state machine into a ServEnt sensor and
# drives transitions from a cover entity's state.
# Entities you need:
# - cover.your_garage_door: reports opening/open/closing/closed
# - Home Assistant with the ServEnts integration installed for state mirroring
# Config values to change: cover entity ID and auto-close interval below.
# Run with: domovoy run-app examples/state_machine_apps.py
# Or copy into your configured app_path and run: domovoy validate

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum, auto

from domovoy.applications import AppBase, AppConfigBase
from domovoy.applications.registration import register_app
from domovoy.applications.types import Interval
from domovoy.plugins.callbacks.state_machine import StateMachine
from domovoy.plugins.hass.domains import CoverEntity
from domovoy.plugins.hass.types import HassValue


class GarageDoorState(Enum):
    CLOSED = auto()
    OPENING = auto()
    OPEN = auto()
    CLOSING = auto()


@dataclass(kw_only=True)
class GarageDoorStateMachineConfig(AppConfigBase):
    door: CoverEntity
    auto_close_after: Interval = field(default_factory=lambda: Interval(minutes=15))


class GarageDoorStateMachine(AppBase[GarageDoorStateMachineConfig]):
    machine: StateMachine[GarageDoorState]

    async def initialize(self) -> None:
        self.machine = await self.callbacks.state_machine(
            GarageDoorState,
            initial=GarageDoorState.CLOSED,
            transitions={
                GarageDoorState.CLOSED: [GarageDoorState.OPENING, GarageDoorState.OPEN],
                GarageDoorState.OPENING: [GarageDoorState.OPEN, GarageDoorState.CLOSED],
                GarageDoorState.OPEN: [GarageDoorState.CLOSING, GarageDoorState.CLOSED],
                GarageDoorState.CLOSING: [GarageDoorState.CLOSED, GarageDoorState.OPEN],
            },
            mirror_to_servent="door_state",
        )
        self.machine.on_enter(GarageDoorState.OPEN, self._on_open)
        self.machine.after(
            GarageDoorState.OPEN,
            self.config.auto_close_after,
            goto=GarageDoorState.CLOSING,
        )
        self.callbacks.listen_state(self.config.door, self._on_door_state)

    async def _on_door_state(self, new: HassValue) -> None:
        match new:
            case "opening":
                await self.machine.transition_to(GarageDoorState.OPENING)
            case "open":
                await self.machine.transition_to(GarageDoorState.OPEN)
            case "closing":
                await self.machine.transition_to(GarageDoorState.CLOSING)
            case "closed":
                await self.machine.transition_to(GarageDoorState.CLOSED)

    async def _on_open(self) -> None:
        self.log.warning(
            "Garage is open; state machine will auto-transition after {interval}.",
            interval=self.config.auto_close_after,
        )


register_app(
    app_class=GarageDoorStateMachine,
    app_name="garage_door_state_machine",
    config=GarageDoorStateMachineConfig(
        door=CoverEntity("cover.your_garage_door"),
    ),
)
