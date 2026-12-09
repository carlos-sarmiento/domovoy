# Domovoy Documentation

Welcome to the Domovoy documentation! Domovoy is a Python-based automation
framework for Home Assistant, built from the ground up with modern async/await
patterns.

:::{note} Domovoy is designed for users who prefer writing home automations in
pure Python rather than YAML, Node Red, or n8n, providing a more flexible and
developer-friendly approach. :::

## Key Features

- **ServEnts Integration**: Create Home Assistant devices and entities directly
  from Python code
- **Type Safety**: Full typing support including
  [auto-generated type stubs](guides/type-stubs.md) for Home Assistant entities
  and services
- **Hot Reload**: Automatic file watching and module reloading during
  development
- **High Performance**: Leverages Python's async/await for efficient,
  non-blocking operations
- **Webhooks**: Receive HTTP requests from external services with type-safe body
  parsing
- **Optional Home Assistant**: Run with or without Home Assistant for maximum
  flexibility
- **GraphQL Web API**: Built-in API for monitoring apps, querying logs, and
  system control
- **Plugin Architecture**: Access functionality through well-designed plugins

## Contents

:::{toctree}
:maxdepth: 2
:caption: Getting Started

getting-started/index
getting-started/first-app
getting-started/init
getting-started/configuration
:::

:::{toctree}
:maxdepth: 2
:caption: Guides

guides/index
guides/callbacks
guides/declarative-decorators
guides/inter-app-communication
guides/background-tasks
guides/hass
guides/servents
guides/webhooks
guides/http
guides/notify
guides/mqtt
guides/llm
guides/storage
guides/history-persistence
guides/web-api
guides/notifications
guides/health-device
guides/watchdog
guides/loop-monitor
guides/state-management
guides/state-machine
guides/entity-groups
guides/calendar-scheduling
guides/validate
guides/doctor
guides/dry-run
guides/testing
guides/ops-cli
guides/app-sync
guides/library
guides/backup-restore
guides/shell
guides/type-stubs
guides/hot-reload
guides/mixins
guides/web-dashboard
guides/requirements
:::

:::{toctree}
:maxdepth: 2
:caption: Recipes

recipes/owntracks
recipes/linking-two-domovoys
recipes/weather-openmeteo
:::

:::{toctree}
:maxdepth: 2
:caption: Examples

examples/index
examples/simple-toggle
examples/state-listeners
examples/scheduling
examples/entity-creation
examples/climate-control
examples/webhooks
examples/weather-openmeteo
examples/advanced
:::

:::{toctree}
:maxdepth: 2
:caption: API Reference

api/index
api/plugins
api/applications
api/types
:::

## Indices and tables

- {ref}`genindex`
- {ref}`modindex`
- {ref}`search`
