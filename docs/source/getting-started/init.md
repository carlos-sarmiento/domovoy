# `domovoy init` — Project Setup Wizard

`domovoy init` is the fastest way to start a new Domovoy project. It creates a
working project in seconds: config file, apps directory, hello-world app,
`.gitignore`, and optionally an encrypted secrets vault.

## Quick Start

```bash
# Interactive wizard — prompts for each option, shows defaults in brackets
domovoy init my-project

# Non-interactive — accept all defaults (for scripts, CI, Docker images)
domovoy init my-project --defaults

# Scaffold into the current directory
domovoy init --defaults
```

After init completes, change into the directory and run:

```bash
cd my-project
domovoy run
```

## What Gets Created

Running `domovoy init --defaults my-project` produces:

```text
my-project/
├── config.yml          # Domovoy configuration
├── .gitignore          # Excludes vault password, secrets, storage, bytecode
└── apps/
    └── hello_apps.py   # Hello-world app (edit to start building automations)
```

With vault setup enabled, two additional files are created:

```text
my-project/
├── secrets.yml         # Plain-text secrets template (encrypt before committing)
└── .vault_pass         # Random password, chmod 600 (keep out of version control)
```

## Interactive Mode

When run without `--defaults`, `domovoy init` prompts for each option:

```text
domovoy init — project setup wizard
====================================

Timezone (IANA name, e.g. America/New_York) [America/Chicago]:
Apps directory (relative to project root) [apps]:
App file suffix (files must end with <suffix>.py) [_apps]:
Auto-install pip dependencies on startup? [Y/n]:
Configure Home Assistant connection? [y/N]:
Set up a web API auth token? [y/N]:
Set up an encrypted secrets vault? [y/N]:
```

Press **Enter** to accept the default shown in brackets. All prompts have
sensible defaults, so pressing Enter for every question produces the same result
as `--defaults`.

### Timezone

Enter any valid [IANA timezone name](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones)
(e.g. `America/New_York`, `Europe/Berlin`, `Asia/Tokyo`, `UTC`). The wizard
detects your system timezone and uses it as the default. An invalid name triggers
a re-prompt.

### Home Assistant Connection

If you choose **yes**, you will be asked for:

- **WebSocket URL** (e.g. `ws://homeassistant.local:8123` or
  `wss://homeassistant.local:8123` for TLS)
- **Long-lived access token** from your HA profile page

Domovoy runs perfectly without HA — leave both empty to use Domovoy as a
standalone automation platform or for webhook-only use cases.

### Web API Token

The web API (GraphQL + webhooks) requires bearer authentication. If you opt in,
a random token is generated as the default; you can replace it with your own
value.

### Vault Setup

Selecting **yes** creates `secrets.yml` (plain-text template) and `.vault_pass`
(a random password, `chmod 600`). The `config.yml` is wired to both files.

After init, add your secrets to `secrets.yml` and encrypt:

```bash
domovoy secrets encrypt
```

See the [configuration guide](configuration.md#optional-settings) for vault details.

## Options Reference

| Option       | Description                                               |
| ------------ | --------------------------------------------------------- |
| `dir`        | Directory to scaffold (default: current directory `.`)    |
| `--defaults` | Skip all prompts; use built-in defaults (non-interactive) |
| `--force`    | Allow scaffolding into a non-empty directory              |

## Non-Empty Directories

By default, `domovoy init` refuses to run in a non-empty directory to avoid
accidentally overwriting existing files:

```text
Error: Directory /path/to/my-project is not empty (3 item(s) found).
Use --force to initialise anyway.
```

Pass `--force` to proceed:

```bash
domovoy init my-project --defaults --force
```

Note: `--force` will overwrite `config.yml`, the hello-world app, and
`secrets.yml` if vault setup is enabled. It will **not** overwrite an existing
`.gitignore`.

## Validating the Generated Project

After init, `domovoy validate` can confirm the project is wired correctly before
the first run:

```bash
cd my-project
domovoy validate
# OK: validated 1 file(s), 1 app(s) registered cleanly.
```

## Next Steps

- [Configuration Reference](configuration.md) — understand all config options
- [Creating Your First App](first-app.md) — extend the hello-world app
- [Secrets Vault](configuration.md#optional-settings) — store sensitive values securely
- [Validate](../guides/validate.md) — offline pre-flight checks
