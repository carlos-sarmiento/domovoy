---
argument-hint: APP_NAME [--template TEMPLATE]
description:
  Guide app creation using the domovoy new-app CLI command. Helps gather requirements,
  choose templates, and configure new apps with proper structure and patterns.
metadata:
  author: Carlos
  version: "2.0.0"
  when:
    "When user wants to create a new domovoy app, scaffold an automation, or needs
    guidance on app structure and patterns"
  examples:
    - "Create a new domovoy app for monitoring backups"
    - "Scaffold an app called weather_tracker"
    - "New app that receives webhooks"
    - "New app with an API key from the vault"
    - "Help me structure my first app"
  keywords:
    - domovoy
    - app
    - scaffold
    - new
    - create
    - webhook
    - secret
    - secretref
name: domovoy-new-app
---

# Skill: Create New Domovoy App

Use this skill to scaffold a new Domovoy app.

## When to Use

Use this skill when the user wants to create a new domovoy application. This
guides them through gathering requirements and using the `domovoy new-app`
CLI command to scaffold proper file structure, config class, app class, and
registration boilerplate.

**This skill delegates to the `domovoy new-app` CLI command** — which is the
canonical source of templates. The skill helps gather requirements and interpret
the output.

## How to Use

The workflow below describes the standard usage pattern.

### Step 1: Gather Requirements

Ask the user (if not already clear from context):

1. **App name** - a unique snake_case identifier (e.g., `backup_monitor`)
2. **Directory** - where to place the app (e.g., `apps/infra/`). If not
   specified, suggest the default `apps/` directory.
3. **Template** - what patterns the app needs. Available options:
   - `basic` - simple app with no configuration (fastest to start)
   - `listener` - state listener with immediate callback
   - `scheduled` - periodic scheduling (run_daily, run_every, etc.)
   - (other templates may be available; run `domovoy new-app --help`)
4. **Config parameters** - if using a config template, what fields should it have?
5. **Additional features** - webhooks, scheduled tasks, secret references, etc.

### Step 2: Invoke the CLI Command

Use the `domovoy new-app` command to scaffold:

```bash
# Basic app in default location
domovoy new-app my_automation --template basic

# App with scheduling in custom directory
domovoy new-app backup_monitor --dir apps/infra/ --template scheduled

# App with webhook
domovoy new-app alert_receiver --template webhook

# App with secrets
domovoy new-app api_client --template secret --secret api_key --secret refresh_token

# App with custom config fields
domovoy new-app climate_control --template config --config-field target_temp:int --config-field mode:str
```

Run `domovoy new-app --help` for full options and current available templates.

### Step 3: Guide the User Through Manual Patterns

For patterns not covered by templates (complex multi-instance logic, advanced
mixins, inter-app communication), provide guidance using CLAUDE.md snippets
and reference the docs:

- **Scheduling patterns**: `docs/source/guides/callbacks.md`
- **Webhooks**: `docs/source/guides/webhooks.md` (auth, body types, rate limiting)
- **Secrets/SecretRef**: `docs/source/guides/hass.md` (secrets vault section in
  CLAUDE.md)
- **ServEnts**: `docs/source/guides/servents.md` (entity creation, controllables)
- **Advanced patterns**: `docs/source/guides/inter-app-communication.md`, `state-machine.md`

## Validation

After scaffolding, run:

```bash
# Validate the new app immediately
domovoy validate -c config.yml

# Check for any structural issues
domovoy doctor -c config.yml
```

Both commands are fast (offline) and safe to run repeatedly.

## Example Workflow

**User:** "I need to create an app that monitors the temperature every 10 minutes
and sends a notification if it exceeds 25°C."

**You:** "Great! Let me scaffold that for you. I'll create a scheduled app with
a configuration for the temperature threshold."

```bash
domovoy new-app temp_monitor --template scheduled --config-field threshold:float
```

Then guide them to add the config field default, the notification logic in the
callback, and any persistence via `self.storage`.

## When to Reach for CLAUDE.md or Docs

The `domovoy new-app` CLI handles structure and boilerplate. For deeper questions
about:

- **Typed entities and services**: Point to the type-stubs guide (stubs
  generation via `domovoy stubs`)
- **Hot-reload best practices**: Link to `docs/source/guides/hot-reload.md`
- **Config and secrets**: Link to the configuration section in CLAUDE.md
- **Testing**: Point to the testing harness docs and the public
  `domovoy.testing` module

The skill's job is to guide the user to the CLI; the docs' job is to explain
the **why** and the patterns.
