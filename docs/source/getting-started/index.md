# Getting Started

This guide will help you get Domovoy up and running with Home Assistant.

## Prerequisites

- **Python 3.14.2+**: Domovoy requires Python 3.14.2 or later
- **Home Assistant (Optional)**: A running Home Assistant instance with
  WebSocket API access. Domovoy can also run without Home Assistant for
  webhook-only or standalone use cases.
- **Long-Lived Access Token (Optional)**: Generate one from your Home Assistant
  profile page (only needed if using HA integration)
- **ServEnts (Optional)**: The
  [ServEnts](https://github.com/carlos-sarmiento/servents) custom component for
  creating entities from Python

## Installation

The installation sections below show supported setup paths.

## Quickest Start

The fastest way to start a new Domovoy project is `domovoy init`:

```bash
domovoy init my-project --defaults
cd my-project
domovoy run
```

The wizard creates a `config.yml`, an apps directory, and a hello-world app in
one step. Run it without `--defaults` for an interactive prompt that covers HA
connection, vault setup, and more. See the [init guide](init.md) for full
details.

Alternatively, use the
[Domovoy Starter Template](https://github.com/carlos-sarmiento/domovoy-starter)
for a Docker-based setup.

## Development with VS Code Devcontainer

If you don't have Python 3.14.2 installed locally (or prefer a containerized
dev environment), you can use the included VS Code devcontainer:

**Requirements:**

- VS Code with the "Dev Containers" extension
- Docker

**Steps:**

1. **Open the project:**

   ```bash
   git clone https://github.com/carlos-sarmiento/domovoy.git
   cd domovoy
   code .
   ```

2. **Reopen in container:** VS Code will prompt "Reopen in Container" — click it,
   or press `Ctrl+Shift+P` and search for "Dev Containers: Reopen in Container"

3. **Wait for setup:** The container will build and run `uv sync` automatically
   (this takes 1-2 minutes on first launch)

4. **Set up your dev environment:**

   ```bash
   scripts/dev.sh
   ```

   This creates a sandbox config and hello-world app.

5. **Start Domovoy:**

   ```bash
   domovoy run --config config.sandbox.yml
   ```

   The Web API will be available at `http://127.0.0.1:8081`

**Bonus:** Ruff and Pylance are pre-configured in the container, so linting and
type checking work automatically.

## Quick Start with Docker

The recommended way to run Domovoy is using Docker.

### 1. Create your configuration directory

```bash
mkdir -p ~/domovoy/apps
```

### 2. Create a configuration file

Create `~/domovoy/config.yml`:

```yaml
app_suffix: _apps
hass_access_token: YOUR_LONG_LIVED_ACCESS_TOKEN
hass_url: ws://homeassistant.local:8123
app_path: /config/apps
timezone: America/Chicago
install_pip_dependencies: true
```

Replace:

- `YOUR_LONG_LIVED_ACCESS_TOKEN` with a
  [Home Assistant long-lived access token](https://developers.home-assistant.io/docs/auth_api/#long-lived-access-token)
- `hass_url` with your Home Assistant WebSocket URL
- `timezone` with your timezone

### 3. Install ServEnts Integration (Optional)

If you want to create Home Assistant entities directly from your Python code,
install the
[ServEnts custom component](https://github.com/carlos-sarmiento/servents) in
Home Assistant. This allows Domovoy to dynamically create sensors, switches,
buttons, and other entities.

### 4. Run with Docker

```bash
docker run -d \
  --name domovoy \
  --restart unless-stopped \
  -v ~/domovoy:/config \
  ghcr.io/carlos-sarmiento/domovoy:latest
```

### 5. Create your first app

Create `~/domovoy/apps/my_first_apps.py`:

```python
from domovoy.applications import AppBase, EmptyAppConfig
from domovoy.applications.registration import register_app


class MyFirstApp(AppBase[EmptyAppConfig]):
    async def initialize(self):
        self.log.info("Hello from Domovoy!")

        # Listen to state changes
        self.callbacks.listen_state(
            "light.living_room",
            self.on_light_change,
        )

    async def on_light_change(self, entity_id, old, new):
        self.log.info(f"Light changed from {old} to {new}")


register_app(
    app_class=MyFirstApp,
    app_name="my_first_app",
    config=EmptyAppConfig(),
)
```

### Running Without Docker

The sections below describe local runtime setup.

#### Using uv (Recommended)

[uv](https://github.com/astral-sh/uv) is a fast Python package manager that
handles dependencies efficiently.

```bash
# Clone the repository
git clone https://github.com/your-repo/domovoy.git
cd domovoy

# Install dependencies
uv sync

# Run Domovoy
uv run domovoy run --config config.yml
```

## Next Steps

- [Init Wizard](init.md) - Set up a new project with `domovoy init`
- [Creating Your First App](first-app.md) - Learn the app structure in detail
- [Configuration Reference](configuration.md) - Understand all configuration
  options
- [Callbacks Guide](../guides/callbacks.md) - Schedule tasks and listen to
  events
- [Home Assistant Integration](../guides/hass.md) - Interact with Home Assistant
  entities and services
