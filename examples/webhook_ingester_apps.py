# Domovoy example: webhook ingester
# What it does: accepts a plain-text authenticated webhook and mirrors the last
# payload into a ServEnt sensor.
# Entities you need: Home Assistant with the ServEnts integration installed.
# Config values to change: webhook path and SecretRef key below.
# Run with: domovoy run-app examples/webhook_ingester_apps.py
# Or copy into your configured app_path and run: domovoy validate

from __future__ import annotations

from domovoy.applications import AppBase, EmptyAppConfig, SecretRef
from domovoy.applications.registration import register_app
from domovoy.plugins.callbacks.webhook_auth import BearerToken
from domovoy.plugins.callbacks.webhook_data import PlainTextBody, WebhookResponseValue
from domovoy.plugins.servents.entities import ServEntSensor


class WebhookIngester(AppBase[EmptyAppConfig]):
    last_alert: ServEntSensor

    async def initialize(self) -> None:
        self.last_alert = await self.servents.create_sensor(
            "last_alert",
            "Last Webhook Alert",
            default_state="none",
        )
        self.callbacks.listen_webhook(
            "alerts",
            self._on_alert,
            body_type=PlainTextBody,
            auth=BearerToken(SecretRef("example_alert_webhook_token")),
            max_body_bytes=4096,
        )

    async def _on_alert(self, body: PlainTextBody) -> WebhookResponseValue:
        message = body.text.strip() or "empty alert"
        await self.last_alert.set_to(message)
        return {"status": "accepted", "message": message}


register_app(
    app_class=WebhookIngester,
    app_name="webhook_ingester",
    config=EmptyAppConfig(),
)
