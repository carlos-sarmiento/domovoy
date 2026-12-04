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
access token. When the web UI is enabled, the same login also protects the
GraphQL endpoint on this listener.

For a trusted network, set `web_ui.require_auth: false` to skip the password
and use an IP address or localhost to open the UI. Anyone who can reach the
listener can then edit exposed app settings. Keep the port on the intended
network. The browser write checks still apply.


## App example

![Configuration with read-only artifacts and collapsible groups](images/web-ui-configuration.png)

![Raw JSON settings editor](images/web-ui-raw-configuration.png)

![App logs in a separate tab](images/web-ui-logs.png)

This example presents a thermostat picker and a refresh interval, tracks one
room sensor, and enables a short live log for the app.

```python
from dataclasses import dataclass, field

from domovoy.applications import AppBase, AppConfigBase
from domovoy.applications.dashboard import AppDashboard, DashboardArtifact, DashboardConfig
from domovoy.applications.registration import register_app


@dataclass(kw_only=True, frozen=True)
class RoomConfig(AppConfigBase):
    thermostat: str = field(
        default="climate.living_room",
        metadata={"dashboard": DashboardConfig(domains=("climate",))},
    )
    refresh_minutes: int = field(
        default=5,
        metadata={"dashboard": DashboardConfig(minimum=1, maximum=60)},
    )


class RoomComfortApp(AppBase[RoomConfig]):
    dashboard = AppDashboard(title="Room comfort", show_logs=True)

    def get_dashboard_artifacts(self) -> tuple[DashboardArtifact, ...]:
        return (DashboardArtifact(entity_id="sensor.living_room_temperature"),)

    async def initialize(self) -> None:
        self.log.info(
            "Room comfort uses a {minutes}-minute refresh interval",
            minutes=self.config.refresh_minutes,
        )


register_app(app_class=RoomComfortApp, app_name="room_comfort", config=RoomConfig())
```

Only dataclass fields marked with `DashboardConfig` are exposed. Domovoy
infers inputs for strings, integers, booleans, and entity IDs or lists with
declared domains. Top-level configuration objects form sections and repeated objects get
numbered sections. Standalone fields appear under **General**. An object's
`DashboardConfig` label can name its section.
Set `editable=False` to display a field without accepting edits. Artifacts
returned by `get_dashboard_artifacts()` always appear read-only. Avoid
declaring secrets as dashboard fields or writing secrets to app logs.

The UI saves overrides and reloads the affected app. It rejects invalid
settings and restores the previous configuration if the app fails to start.
The **Entities** tab lists configured bindings and read-only artifacts.
**Updates** shows the latest cached Home Assistant states and timestamps,
and **Logs** shows recent messages for the running app instance. Edit
settings on the **Configuration** tab. Read-only app artifacts appear at the
top. Click the selected tab or a section heading to collapse it. The
**Raw configuration (JSON)** section accepts the same editable settings,
with the same validation. Keep the existing keys and structure when editing.

## Frontend assets

The dashboard serves its static assets locally. To rebuild the Tailwind
styles and the shadcn/ui schedule editor, run `npm ci && npm run build`
in `frontend/` and include the generated assets in the change.
