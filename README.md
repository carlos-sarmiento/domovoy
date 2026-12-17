# Domovoy

[![Documentation Status](https://readthedocs.org/projects/domovoy/badge/?version=latest)](https://domovoy.readthedocs.io/en/latest/?badge=latest)

Domovoy is a powerful application framework designed to drive automations for
Home Assistant using Python. If you prefer writing your automations in pure
Python rather than YAML, Node Red, or n8n, Domovoy provides a more flexible and
developer-friendly approach to home automation.

Inspired by AppDaemon, Domovoy is a completely new codebase built from the
ground up with Python's async/await throughout, resulting in significantly
improved resource efficiency and performance.

> **Beta Status**: This project is currently in beta. While I've been
> successfully running my home with Domovoy since 2023, you may still encounter
> bugs or rough edges. Feedback and contributions are welcome!

## Key Features

- **ServEnts Integration**: When paired with ServEnts (a Home Assistant custom
  component), Domovoy can create devices and entities directly from Python code,
  eliminating the need for manually configuring helpers in HA.

- **Type Safety**: Full support for Python typing, including typechecking for
  entities and services on the Home Assistant instance it connects to, catching
  errors before they happen.

- **Python-First Approach**: Write all your automations in Python with full IDE
  support, and the ability to leverage Python's rich ecosystem of libraries.

- **High Performance**: Leverages Python's async/await for efficient,
  non-blocking operations that make the most of your system resources.

- **Hot Reload**: Automatic file watching and module reloading during
  development - make changes to your apps and see them take effect immediately
  without restarting.

- **Webhooks**: Receive HTTP requests from external services with type-safe body
  parsing, supporting both fire-and-forget and request-response patterns.

- **Optional Home Assistant**: Run with or without Home Assistant — use Domovoy
  for webhook-only apps, standalone automation logic, or full HA integration.

- **Secrets Vault**: Store API keys, tokens, and passwords in an encrypted YAML
  vault with automatic hot-reload — secrets update without restarting apps.

- **GraphQL Web API**: Built-in GraphQL API for monitoring running apps,
  querying logs, and system control.

## Quickest Start

The fastest way to get started is with the
[Domovoy Starter Template](https://github.com/carlos-sarmiento/domovoy-starter).
This prebuilt template has most of the pieces already in place—just update the
config file with your Home Assistant details and run the included docker
command.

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
app_path: /config/apps
timezone: America/Chicago
install_pip_dependencies: true

# Home Assistant (optional — remove to run without HA)
hass_access_token: YOUR_LONG_LIVED_ACCESS_TOKEN
hass_url: ws://homeassistant.local:8123

# Secrets vault (optional — see Secrets Vault section below)
# secrets:
#   file: ./secrets.yml
#   vault_password_file: ./.vault_pass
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

## Secrets Vault

Domovoy includes an encrypted secrets vault for storing sensitive values like
API keys, tokens, and passwords outside of your app code.

### 1. Create a secrets file

Create `secrets.yml` with your sensitive values:

```yaml
api_key: sk-my-secret-key
refresh_token: rt-my-refresh-token
database:
  password: super-secret-pw
```

### 2. Create a password file and encrypt

```bash
# Generate a random password
python3 -c "import secrets; print(secrets.token_urlsafe(32))" > .vault_pass

# Encrypt the secrets file
domovoy secrets encrypt -f secrets.yml --password-file .vault_pass
```

### 3. Add to config.yml

```yaml
secrets:
  file: ./secrets.yml
  vault_password_file: ./.vault_pass
```

### 4. Use secrets in your apps

Reference secrets in app configs with `SecretRef`:

```python
from dataclasses import dataclass
from domovoy.applications import AppBase, AppConfigBase, SecretRef
from domovoy.applications.registration import register_app

@dataclass(kw_only=True)
class MyAppConfig(AppConfigBase):
    api_key: SecretRef

class MyApp(AppBase[MyAppConfig]):
    async def initialize(self):
        # .value resolves the secret from the vault
        token = self.config.api_key.value
        self.log.info("Secret loaded (length=%d)", len(token))

register_app(
    app_class=MyApp,
    app_name="my_app",
    config=MyAppConfig(api_key=SecretRef("api_key")),
)
```

### CLI commands

| Command                   | Description                                         |
| ------------------------- | --------------------------------------------------- |
| `secrets generate-key`    | Generate a new Fernet encryption key                |
| `secrets encrypt -f FILE` | Encrypt a plaintext secrets file                    |
| `secrets decrypt -f FILE` | Decrypt an encrypted secrets file back to plaintext |
| `secrets edit -f FILE`    | Decrypt, open in `$EDITOR`, and re-encrypt on save  |

All commands accept `--password-file` or use the `DOMOVOY_VAULT_KEY` /
`DOMOVOY_VAULT_PASSWORD_FILE` environment variables.

When a `config.yml` with a `secrets` section exists in the current directory,
`--file` and `--password-file` are auto-discovered — so you can simply run:

```bash
domovoy secrets encrypt
domovoy secrets decrypt
```

The vault supports hot-reload — when the secrets file changes on disk, apps
automatically pick up updated values on the next access without restarting.

## Documentation

Full documentation is available at
**[domovoy.readthedocs.io](https://domovoy.readthedocs.io/)**

- [Getting Started Guide](https://domovoy.readthedocs.io/en/latest/getting-started/) -
  Installation and first steps
- [Configuration Reference](https://domovoy.readthedocs.io/en/latest/getting-started/configuration/) -
  Detailed configuration options
- [Writing Your First App](https://domovoy.readthedocs.io/en/latest/getting-started/first-app/) -
  Step-by-step tutorial
- [Guides](https://domovoy.readthedocs.io/en/latest/guides/) - In-depth guides
  on callbacks, state management, ServEnts, and more
- [Webhooks Guide](https://domovoy.readthedocs.io/en/latest/guides/webhooks/) -
  Receiving HTTP webhooks from external services
- [Web API Guide](https://domovoy.readthedocs.io/en/latest/guides/web-api/) -
  GraphQL API for monitoring and control
- [Examples](https://domovoy.readthedocs.io/en/latest/examples/) - Real-world
  automation examples
- [API Reference](https://domovoy.readthedocs.io/en/latest/api/) - Complete API
  documentation

## License

This project is licensed under the
[GNU Affero General Public License v3.0 (AGPL-3.0)](https://www.gnu.org/licenses/agpl-3.0.html).
