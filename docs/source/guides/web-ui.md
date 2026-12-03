# Docker web UI

Domovoy can serve a web dashboard at `/dashboard/` on its existing web server
(port 8081 in the container). The dashboard is opt-in. Add this to Domovoy's
`config.yml` and set `DOMOVOY_WEB_UI_TOKEN` in the deployment environment.

```yaml
web_ui:
  settings_file: storage/web-ui.json
```

For Docker, store the settings file inside your existing `/config` volume.
Publish container port 8081 on a suitable host interface and sign in as
`domovoy`, using the environment token as the password. Use HTTPS through a
reverse proxy when the connection crosses an untrusted network. The token
allows access to all apps that opt in and is separate from the Home Assistant
access token.

## App example

This example presents a thermostat picker and a refresh interval, tracks one
room sensor, and enables a short live log for the app.

```python
from dataclasses import dataclass

from domovoy.applications import AppBase, AppConfigBase
from domovoy.applications.dashboard import AppDashboard, DashboardField
from domovoy.applications.registration import register_app


@dataclass(kw_only=True, frozen=True)
class RoomConfig(AppConfigBase):
    thermostat: str = "climate.living_room"
    refresh_minutes: int = 5


class RoomComfortApp(AppBase[RoomConfig]):
    dashboard = AppDashboard(
        title="Room comfort",
        fields=(
            DashboardField(
                name="thermostat",
                label="Thermostat",
                kind="entity",
                domains=("climate",),
            ),
            DashboardField(
                name="refresh_minutes",
                label="Refresh interval (minutes)",
                kind="integer",
                minimum=1,
                maximum=60,
            ),
        ),
        entities=("sensor.living_room_temperature",),
        show_logs=True,
    )

    async def initialize(self) -> None:
        self.log.info(
            "Room comfort uses a {minutes}-minute refresh interval",
            minutes=self.config.refresh_minutes,
        )


register_app(app_class=RoomComfortApp, app_name="room_comfort", config=RoomConfig())
```

Only explicitly declared dataclass fields are exposed. The supported kinds
are `text`, `integer`, `boolean`, `entity`, and `entities` (a list of entity
IDs). Entity fields use string IDs and declare their allowed domains.
Set `editable=False` to display a field without accepting edits. Avoid
declaring secrets as dashboard fields or writing secrets to app logs.

The UI saves overrides and reloads the affected app. It rejects invalid
settings and restores the previous configuration if the app fails to start.
The entity panel displays Home Assistant's cached state and update timestamp
for declared and selected entities. The log buffer holds recent messages for
the running app instance.
