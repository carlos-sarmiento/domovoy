#!/bin/bash
set -e

# One-command Domovoy development setup
# Usage: scripts/dev.sh [--config CONFIG_PATH] [--skip-sync]
#
# Sets up a complete development environment:
# 1. Installs/updates dependencies via uv sync
# 2. Creates a sandbox config (if not provided) with sensible dev defaults
# 3. Creates a simple hello-world app
# 4. Prepares to run the engine locally
#
# For use in devcontainer or local development.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"

CONFIG_PATH=""
SKIP_SYNC=false

while [[ $# -gt 0 ]]; do
    case $1 in
        --config)
            CONFIG_PATH="$2"
            shift 2
            ;;
        --skip-sync)
            SKIP_SYNC=true
            shift
            ;;
        *)
            echo "Unknown option: $1"
            exit 1
            ;;
    esac
done

# Step 1: Sync dependencies unless explicitly skipped
if [ "$SKIP_SYNC" = false ]; then
    echo "Installing dependencies..."
    cd "$PROJECT_ROOT"
    uv sync
fi

# Step 2: Create config if not provided
if [ -z "$CONFIG_PATH" ]; then
    CONFIG_PATH="$PROJECT_ROOT/config.sandbox.yml"
    if [ ! -f "$CONFIG_PATH" ]; then
        echo "Creating sandbox config at $CONFIG_PATH..."
        mkdir -p "$(dirname "$CONFIG_PATH")"
        cat > "$CONFIG_PATH" << 'EOF'
# Sandbox development configuration
# This is a minimal config for local testing without Home Assistant

app_suffix: _apps
app_path: ./apps
timezone: UTC

# Web API on localhost only
webapi:
  port: 8081
  address: 127.0.0.1
  auth_token: dev-token-12345
  graphql:
    enabled: true
    auth_required: false
  webhooks:
    enabled: true
    auth_required: false

# Logging
logs:
  _base:
    level: DEBUG
EOF
        echo "Sandbox config created at $CONFIG_PATH"
    fi
fi

# Step 3: Create apps directory and a simple hello-world app if missing
APPS_DIR="$PROJECT_ROOT/apps"
mkdir -p "$APPS_DIR"

HELLO_APP="$APPS_DIR/hello_apps.py"
if [ ! -f "$HELLO_APP" ]; then
    echo "Creating hello-world app at $HELLO_APP..."
    cat > "$HELLO_APP" << 'EOF'
"""Simple hello-world app for development testing."""

from dataclasses import dataclass
from domovoy.applications import AppBase, AppConfigBase, register_app
from domovoy.plugins.callbacks import CallbackPlugin


@dataclass(kw_only=True)
class HelloAppConfig(AppConfigBase):
    """Configuration for the hello-world app."""
    pass


class HelloApp(AppBase[HelloAppConfig]):
    """A simple hello-world app that logs on startup and every 10 seconds."""

    async def initialize(self) -> None:
        """Initialize the app and set up a recurring callback."""
        self.log.info("Hello from Domovoy!")

        # Log every 10 seconds for demo purposes
        await self.callbacks.run_every(
            interval=10,
            callback=self.log_tick,
        )

    async def finalize(self) -> None:
        """Clean up on app termination."""
        self.log.info("Goodbye!")

    async def log_tick(self) -> None:
        """Log a tick message."""
        self.log.debug("Tick! (app is running)")


register_app(
    app_class=HelloApp,
    app_name="hello_world",
    config=HelloAppConfig(),
)
EOF
    echo "Hello-world app created at $HELLO_APP"
fi

# Final summary
echo ""
echo "Development environment ready!"
echo ""
echo "To start the Domovoy engine:"
echo "  cd $PROJECT_ROOT"
echo "  python domovoy/cli.py --config $CONFIG_PATH"
echo ""
echo "Or with uv:"
echo "  uv run domovoy run --config $CONFIG_PATH"
echo ""
echo "Config:      $CONFIG_PATH"
echo "Apps dir:    $APPS_DIR"
echo "Web API:     http://127.0.0.1:8081"
echo ""
