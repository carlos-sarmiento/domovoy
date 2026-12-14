# Web Dashboard Mixin

`DashboardMixin` gives an app a web page where you can edit its settings, see the
entities it uses, and read its recent logs, without editing app code or opening
container logs. It is opt-in per app: add the mixin to the app's bases, and the app joins
a dashboard that Domovoy serves at `/dashboard/` on its own port (8082 by
default). Apps that don't use the mixin are unaffected.

![Configuration with read-only artifacts and collapsible groups](images/web-dashboard-configuration.png)

![Raw JSON settings editor](images/web-dashboard-raw-configuration.png)

![App logs in a separate tab](images/web-dashboard-logs.png)

## App example

This example presents a thermostat picker and a refresh interval, tracks one
room sensor, and enables a short live log for the app.

```python
from dataclasses import dataclass, field

from domovoy.applications import AppBase, AppConfigBase
from domovoy.applications.registration import register_app
from domovoy.mixins.dashboard import AppDashboard, DashboardArtifact, DashboardConfig, DashboardMixin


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


class RoomComfortApp(DashboardMixin, AppBase[RoomConfig]):
    dashboard_options = AppDashboard(title="Room comfort", show_logs=True)

    def get_dashboard_artifacts(self) -> tuple[DashboardArtifact, ...]:
        return (DashboardArtifact(entity_id="sensor.living_room_temperature"),)

    async def initialize(self) -> None:
        self.log.info(
            "Room comfort uses a {minutes}-minute refresh interval",
            minutes=self.config.refresh_minutes,
        )


register_app(app_class=RoomComfortApp, app_name="room_comfort", config=RoomConfig())
```

Like other mixins, `DashboardMixin` extends `AppBaseWithoutConfig` and sits
next to `AppBase[...]` in the class bases, alongside any other mixins:
`class MyApp(AlertsMixin, DashboardMixin, AppBase[MyConfig])`. It sets up in
`initialize()`, so if the app overrides `initialize()` and calls
`await super().initialize()`, the mixin runs first either way. Per-instance
state lives in `self.dashboard`, a `DashboardMixinImpl`. The app's own surface
is the `dashboard_options` class attribute and the two hooks below. If the app
overrides `finalize()`, call `await super().finalize()` so the app leaves the
dashboard when it stops.

## Declaring settings

Only dataclass fields marked with `DashboardConfig` are exposed. Domovoy
infers inputs for strings, integers, booleans, and entity IDs or lists with
declared domains. Top-level configuration objects form sections and repeated
objects get numbered sections. Standalone fields appear under **General**. An
object's `DashboardConfig` label can name its section. Set `editable=False` to
display a field without accepting edits. Artifacts returned by
`get_dashboard_artifacts()` always appear read-only. Avoid declaring secrets as
dashboard fields or writing secrets to app logs.

Override `get_dashboard_history(entity_id)` to return a function that turns
recorded history samples into a `DashboardHistoryChart`. Without it, the
dashboard graphs the entity's recorded state.

## Reusable schedule controls

A string field with `DashboardConfig(cron=True)` displays a recurrence picker.
You can use it in any app. Ordinary strings and booleans use the same text
input and switch as the setpoint editor.

```python
@dataclass(frozen=True)
class ReminderConfig(AppConfigBase):
    name: str = field(default="Morning", metadata={"dashboard": DashboardConfig()})
    enabled: bool = field(default=True, metadata={"dashboard": DashboardConfig()})
    when: str = field(default="30 7 * * 1,2,3,4,5", metadata={"dashboard": DashboardConfig(cron=True)})
```

The picker accepts a fixed minute and hour with one of three repeat options.

| Repeat | Expression | Local time |
| --- | --- | --- |
| Every day | `0 7 * * *` | 07:00 |
| Selected weekdays | `30 8 * * 0,6` | 08:30 on Saturday and Sunday |
| Day of month | `0 9 31 * *` | 09:00 on the 31st in months that have one |

Cron weekdays use Sunday 0 through Saturday 6. Ranges, steps and month
filters are unsupported. The app decides when to run its callbacks and
which time zone to use. The dashboard only edits and validates the values.

### Thermostat setpoints

![Schedule name, enable switch, recurrence picker and thermostat target](images/web-dashboard-schedule.png)

Use a `list[WeeklySetpoint]` field with
`DashboardConfig(weekly_setpoints=True, setpoint_entities_from=("valves", "entity"))`
when the config has a `valves` collection whose items expose an `entity` ID.
Each row supports an optional name of up to 100 characters. Switch a row
off and select **Save settings** to keep its targets for later.

```python
from domovoy.mixins.dashboard import WeeklySetpoint, setpoint_rule

row: WeeklySetpoint = {
    "name": "Weekend mornings",
    "enabled": True,
    "cron": "30 8 * * 0,6",
    "targets": {"climate.bedroom": 19.5},
}
if row.get("enabled", True):
    time, month_day, weekdays = setpoint_rule(row)
```

Apps must skip disabled rows. A missing `enabled` flag means enabled.
`setpoint_rule` returns the local HH:MM time, an optional day of month and
a tuple of Python weekdays (Monday 0, Sunday 6). An empty tuple means any
weekday. It also accepts older `weekday` and `time` rows with Monday 0.
A single `temperature` instead of `targets` applies to all configured valves.
Combine identical recurrences in one row.

## Saving settings

The dashboard stores overrides in a JSON file, keyed by app name. Each time a
dashboard app initializes, the mixin applies its saved overrides on top of the
config passed to `register_app()` before the rest of `initialize()` runs, so
`self.config` already includes them there and in every callback. Code in an
app's `__init__` still sees the registered config. The registered config,
without overrides, stays available as `self.dashboard.defaults`. Saved values that fail validation, for example an
entity outside the field's domains, are ignored with a warning.

When you save, the dashboard validates the changes and restarts the app with
them staged. It writes the file only if the new instance reaches the running
state. If startup fails, the dashboard tries the previous settings and checks
that the replacement app is running before reporting recovery. Saves from a page that was loaded before the app reloaded are
rejected; refresh and try again.

## Using the dashboard

The **Entities** tab lists configured bindings and read-only artifacts.
**Updates** shows the latest cached Home Assistant states and timestamps, and
**Logs** shows recent messages for the running app instance (when
`show_logs=True`). Edit settings on the **Configuration** tab. Read-only app
artifacts appear at the top. Click the selected tab or a section heading to
collapse it. The **Raw configuration (JSON)** section accepts the same editable
settings, with the same validation. Keep the existing keys and structure when
editing.

## Migrating from the experimental core dashboard

Import declarations from `domovoy.mixins.dashboard`, put `DashboardMixin`
before `AppBase[Config]`, and rename the class declaration from `dashboard`
to `dashboard_options`. Call `await super().finalize()` if you override
`finalize()`. Keep the dashboard mixin first if other mixins read settings
before calling `super().initialize()`.

Remove the experimental `web_ui` section. Set `DOMOVOY_DASHBOARD_SETTINGS_FILE`
to the existing overrides file and keep its volume mounted. Move the
password and auth settings to the variables below. Publish the dashboard
listener on container port 8082. The separate core GraphQL listener
does not inherit dashboard authentication.

## Server configuration

All dashboard apps share one server, configured with environment variables:

| Variable                          | Default                  | Purpose                                                  |
| --------------------------------- | ------------------------ | -------------------------------------------------------- |
| `DOMOVOY_DASHBOARD_TOKEN`         | (none)                   | Password for the `domovoy` user. Required unless auth is off. |
| `DOMOVOY_DASHBOARD_REQUIRE_AUTH`  | `true`                   | Set to `false` to serve without a password.              |
| `DOMOVOY_DASHBOARD_PORT`          | `8082`                   | Port for the dashboard listener.                         |
| `DOMOVOY_DASHBOARD_ADDRESS`       | `0.0.0.0`                | Interface to bind.                                       |
| `DOMOVOY_DASHBOARD_SETTINGS_FILE` | `storage/dashboard.json` | Where saved overrides are kept, relative to the working directory. |
| `DOMOVOY_DASHBOARD_ASSETS`        | (bundled assets)         | Directory with a customized `index.html`, CSS and JS.    |

If `DOMOVOY_DASHBOARD_TOKEN` is missing while auth is required, dashboard apps
log a warning and run normally without a dashboard, and saved overrides are
not applied.

In Docker the working directory is `/config`, so the default settings file
lands in your existing config volume. Publish container port 8082 on a suitable
host interface and sign in as `domovoy`, using the token as the password. Use
HTTPS through a reverse proxy when the connection crosses an untrusted network.
The token allows access to every dashboard app and is separate from the Home
Assistant access token.

On a trusted network you can set `DOMOVOY_DASHBOARD_REQUIRE_AUTH=false` and
open the UI by IP address or `localhost`. Anyone who can reach the port can
then edit exposed app settings, so keep the port on the intended network. The
browser write checks still apply.

To configure the server from code instead, call
`set_dashboard_server(DashboardServer(DashboardServerConfig(...)))` before any
dashboard app starts.

## Customizing the frontend

The page, styles and scripts live in `domovoy/mixins/dashboard/assets/`. To
change them without touching the package, copy that directory, edit it, and
point `DOMOVOY_DASHBOARD_ASSETS` at the copy. The page talks to the JSON API
under `/dashboard/api/` with relative URLs.

The bundled Tailwind styles and the shadcn/ui schedule editor are built from
`frontend/`. To rebuild them, run `npm ci && npm run build` in `frontend/` and
include the generated assets in the change.
