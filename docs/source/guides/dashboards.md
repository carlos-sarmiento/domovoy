# App dashboards in Home Assistant

A Domovoy app can supply the initial configuration for a Home Assistant
dashboard. Domovoy creates it after the app initializes, so cards can reference
entities created during initialization. The dashboard appears in Home Assistant
and uses ordinary Lovelace card configuration.

## Example dashboard

This app adds a **Room comfort** dashboard with a thermostat card and a
24-hour temperature history card. Substitute your own Home Assistant entity IDs.

![Room comfort with a thermostat and temperature history](images/lovelace-room-comfort.png)

```python
from domovoy.applications import AppBase, EmptyAppConfig
from domovoy.applications.registration import register_app
from domovoy.plugins.hass.dashboards import LovelaceDashboard


class RoomComfortApp(AppBase[EmptyAppConfig]):
    def get_lovelace_dashboards(self) -> tuple[LovelaceDashboard, ...]:
        return (
            LovelaceDashboard(
                url_path="room-comfort",
                title="Room comfort",
                icon="mdi:thermometer",
                config={
                    "views": [
                        {
                            "title": "Living room",
                            "path": "living-room",
                            "cards": [
                                {"type": "thermostat", "entity": "climate.living_room"},
                                {
                                    "type": "history-graph",
                                    "title": "Room temperature",
                                    "hours_to_show": 24,
                                    "entities": ["sensor.living_room_temperature"],
                                },
                            ],
                        },
                    ],
                },
            ),
        )


register_app(app_class=RoomComfortApp, app_name="room_comfort", config=EmptyAppConfig())
```

Open **Room comfort** from the Home Assistant sidebar, or visit
`/room-comfort/living-room`. Choose a unique dashboard URL path that contains
a hyphen. The Home Assistant account behind Domovoy's access token needs
permission to create and save dashboards.

You can edit the dashboard in Home Assistant after it is created. Domovoy
reuses its URL path and preserves the saved layout when the app reloads.
Dashboard setup errors are logged while the app continues to run.

For a card that changes with app-generated data, pass a `LovelaceCardUpdate`
to `await self.hass.dashboards.update_card(update)`. Domovoy matches the
card by type and title and updates only the properties declared by the app.
A card the user has removed or renamed is left alone.
