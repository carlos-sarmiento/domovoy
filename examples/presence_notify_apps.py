# Domovoy example: presence notification
# What it does: watches for a person entering a zone and sends an actionable
# Home Assistant mobile notification.
# Entities you need:
# - person.your_person: person or device tracker to watch
# - zone.your_zone: zone whose friendly entity name matches the state value
# - notify.mobile_app_your_phone: mobile app notify service
# Config values to change: entity IDs, notify service, and timeout below.
# Run with: domovoy run-app examples/presence_notify_apps.py
# Or copy into your configured app_path and run: domovoy validate

from __future__ import annotations

from dataclasses import dataclass, field

from domovoy.applications import AppBase, AppConfigBase
from domovoy.applications.registration import register_app
from domovoy.applications.types import Interval
from domovoy.plugins.hass.domains import PersonEntity, ZoneEntity


@dataclass(kw_only=True)
class PresenceNotifyConfig(AppConfigBase):
    person: PersonEntity
    zone: ZoneEntity
    notify_service: str = "notify.mobile_app_your_phone"
    ask_timeout: Interval = field(default_factory=lambda: Interval(minutes=5))


class PresenceNotify(AppBase[PresenceNotifyConfig]):
    async def initialize(self) -> None:
        await self.hass.presence.listen_zone(
            self.config.person,
            self.config.zone,
            on_enter=self._on_enter_zone,
        )

    async def _on_enter_zone(self) -> None:
        notifier = self.hass.notify(self.config.notify_service)
        response = await notifier.ask(
            f"{self.config.person} entered {self.config.zone}.",
            actions=["Acknowledge", "Remind me later"],
            title="Presence Update",
            timeout=self.config.ask_timeout,
        )
        if response == "Remind me later":
            self.callbacks.run_in(Interval(minutes=10), self._on_enter_zone)


register_app(
    app_class=PresenceNotify,
    app_name="presence_notify",
    config=PresenceNotifyConfig(
        person=PersonEntity("person.your_person"),
        zone=ZoneEntity("zone.your_zone"),
    ),
)
