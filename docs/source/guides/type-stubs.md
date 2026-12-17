# Type Stubs Configuration

Domovoy supports auto-generated type stubs that provide IDE autocomplete and
type checking for your Home Assistant entities and services. This guide explains
how to set up and refresh the type system.

## Overview

When configured, Domovoy generates Python stub files (`.pyi`) that contain type
definitions for:

- **Entity stubs**: All entities from your Home Assistant instance (e.g.,
  `entities.light.living_room`)
- **Service stubs**: All services with their parameters (e.g.,
  `self.hass.services.light.turn_on()`)

These stubs enable:

- IDE autocomplete for entity names and service calls
- Type checking to catch errors before runtime
- Documentation hints for service parameters

## Quick Start: `domovoy stubs`

The fastest way to generate stubs is the built-in `stubs` command. It connects
to your running Home Assistant instance and writes both `.pyi` files in one
shot:

```bash
# Generate stubs using config.yml in the current directory
domovoy stubs

# Specify a config file explicitly
domovoy stubs -c /path/to/config.yml

# Write stubs to a custom directory (default: ./typings/domovoy_typing)
domovoy stubs --out ./typings/domovoy_typing

# Increase the WebSocket timeout for slow HA instances (default: 10s)
domovoy stubs --timeout 20
```

Example output:

```text
Generated stubs from Home Assistant:
  Entities : 342 entities across 18 domains
  Services : 178 services across 24 domains

  entities.pyi -> ./typings/domovoy_typing/entities.pyi
  services.pyi -> ./typings/domovoy_typing/services.pyi

Add this to your pyproject.toml to enable IDE type checking:

  [tool.pyright]
  stubPath = "./typings"
```

Run `domovoy stubs` again whenever you add new entities or integrations to
Home Assistant.

**Requirements:**

- `hass_url` and `hass_access_token` must be set in `config.yml`
- Home Assistant must be running and reachable
- The command does not require Domovoy itself to be running

## Keeping Stubs Fresh Automatically

For automatic updates while Domovoy is running, register the built-in stub
updater apps. These connect to Home Assistant and regenerate the stub files
whenever the entity list or services change.

Create `infra_apps.py` in your apps folder:

```python
from domovoy.applications.registration import register_app
from domovoy.plugins.hass.typing.apps import (
    HassSyntheticEntitiesStubUpdater,
    HassSyntheticEntitiesStubUpdaterConfig,
    HassSyntheticServiceStubUpdater,
    HassSyntheticServiceStubUpdaterConfig,
)

# Register the service stub updater
register_app(
    app_class=HassSyntheticServiceStubUpdater,
    app_name="synthetic_services_stub",
    config=HassSyntheticServiceStubUpdaterConfig(
        stub_path="./typings/domovoy_typing/services.pyi",
    ),
)

# Register the entity stub updater
register_app(
    app_class=HassSyntheticEntitiesStubUpdater,
    app_name="synthetic_entities_stub",
    config=HassSyntheticEntitiesStubUpdaterConfig(
        stub_path="./typings/domovoy_typing/entities.pyi",
    ),
)
```

## Using the Generated Types

Once configured, import the generated types in your apps:

### Entity Types

```python
from domovoy_typing.entities import entities

class MyApp(AppBase[MyAppConfig]):
    async def initialize(self) -> None:
        # Full autocomplete for entity names
        light = entities.light.living_room
        sensor = entities.sensor.outdoor_temperature
        switch = entities.switch.pool_pump

        # Use in state operations
        state = self.hass.get_state(light)

        # Use in callbacks
        self.callbacks.listen_state(sensor, self.on_temp_change)
```

### Service Types

```python
class MyApp(AppBase[MyAppConfig]):
    async def initialize(self) -> None:
        # Full autocomplete for services and parameters
        await self.hass.services.light.turn_on(
            entity_id=entities.light.living_room,
            brightness=255,
            color_temp=300,
        )

        await self.hass.services.climate.set_temperature(
            entity_id=entities.climate.main_thermostat,
            temperature=72,
        )
```

## Stub Updater Configuration

The subsections below expand on this topic.

### HassSyntheticServiceStubUpdater

Generates stubs for Home Assistant services.

```python
@dataclass
class HassSyntheticServiceStubUpdaterConfig(AppConfigBase):
    stub_path: str                    # Path to write the .pyi file
    dump_hass_services_json: bool = False  # Also dump raw JSON (for debugging)
```

The service stub updater regenerates when:

- Domovoy starts
- Home Assistant restarts (detected via `homeassistant_started` event)

### HassSyntheticEntitiesStubUpdater

Generates stubs for Home Assistant entities.

```python
@dataclass
class HassSyntheticEntitiesStubUpdaterConfig(AppConfigBase):
    stub_path: str                           # Path to write the .pyi file
    update_frequency: Interval = Interval(seconds=5)  # How often to check for new entities
```

The entity stub updater:

- Runs periodically (default: every 5 seconds)
- Only regenerates the file when entities change
- Includes sensor device classes and select options for better typing

## Troubleshooting

The troubleshooting entries below cover common failure modes.

### `domovoy stubs` Cannot Connect

If the command reports a connection error:

1. Check `hass_url` and `hass_access_token` in `config.yml` are correct
2. Run `domovoy doctor` to diagnose connectivity in detail
3. Increase the timeout with `--timeout 20` if HA responds slowly

If the token is rejected, generate a new long-lived access token in HA under
**Profile → Long-Lived Access Tokens**.

### Stubs Not Generated by Updater Apps

If using the automatic updater apps (long-running mode):

1. Verify the stub updater apps are registered and running (check logs)
2. Ensure Domovoy is connected to Home Assistant
3. Check that the output directory exists and is writable

### IDE Not Finding Types

1. Verify `pyproject.toml` has the correct `stubPath` pointing to the parent
   of the `domovoy_typing` directory (e.g. `stubPath = "./typings"`)
2. Restart your IDE/language server after generating stubs
3. Check that the `.pyi` files exist in `./typings/domovoy_typing/`

### Type Errors After HA Changes

When you add new entities or services to Home Assistant:

- **One-shot**: run `domovoy stubs` again to refresh the files immediately
- **Automatic**: the registered updater apps detect changes and regenerate
  (entity updater checks every 5 seconds; service updater triggers on HA restart)
- Restart your IDE/language server to pick up the new types

## Next Steps

- [Home Assistant Integration](hass.md) - Using typed services and entities
- [Configuration Reference](../getting-started/configuration.md) - Full
  configuration options
- [Doctor](doctor.md) - Diagnose HA connectivity issues
