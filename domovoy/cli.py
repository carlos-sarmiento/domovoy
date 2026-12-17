from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path


def main(argv: Sequence[str] | None = None) -> int:
    """Call the main CLI entry point.

    Args:
        argv: Command-line arguments (defaults to sys.argv[1:])

    Returns:
        Exit code (0 for success, 1 for error, 2 for config error)

    """
    parser = argparse.ArgumentParser(
        prog="domovoy",
        description="Powerful asyncio automation platform.",
    )
    subparsers = parser.add_subparsers(dest="command")

    # Run subcommand (the primary command)
    run_parser = subparsers.add_parser("run", help="Run Domovoy with the given configuration")
    run_parser.add_argument(
        "--config",
        "-c",
        help="Configuration file for Domovoy",
        default="config.yml",
    )
    run_parser.add_argument(
        "--dont-wait-on-all-tasks",
        dest="wait_on_all_tasks",
        help="When stopping Domovoy, do not wait for all tasks to finish before terminating the main process",
        action="store_false",
    )
    run_parser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=False,
        help=(
            "Run with real reads and subscriptions but suppress all writes "
            "(service calls, fire_event, ServEnt writes, outbound HTTP/notify). "
            "Intended writes are logged at INFO with a DRY-RUN prefix. "
            "Equivalent to setting dry_run: true in config.yml."
        ),
    )

    # Run-app subcommand: single-file app mode
    run_app_parser = subparsers.add_parser(
        "run-app",
        help="Run a single app file without a full configuration (useful for examples or bug reproductions)",
    )
    run_app_parser.add_argument(
        "file",
        help="Path to the app file to run (e.g., ./examples/motion_light.py)",
    )
    run_app_parser.add_argument(
        "--config",
        "-c",
        default=None,
        help="Optional configuration file to load (uses minimal defaults if not provided)",
    )
    run_app_parser.add_argument(
        "--hass-url",
        dest="hass_url",
        default=None,
        help="Home Assistant WebSocket URL (e.g., ws://localhost:8123/api/websocket). Overrides the config value.",
    )
    run_app_parser.add_argument(
        "--hass-token",
        dest="hass_token",
        default=None,
        help="Home Assistant long-lived access token. Overrides the config value.",
    )
    run_app_parser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=False,
        help="Run in dry-run mode (logs writes without executing them)",
    )

    # Validate subcommand: fast offline pre-flight
    validate_parser = subparsers.add_parser(
        "validate",
        help="Validate config and app files offline (no network, no engine)",
    )
    validate_parser.add_argument(
        "--config",
        "-c",
        help="Configuration file for Domovoy (default: config.yml). Use --no-config to skip.",
        default="config.yml",
    )
    validate_parser.add_argument(
        "--no-config",
        dest="no_config",
        action="store_true",
        help="Skip config parsing; validate only the given paths",
    )
    validate_parser.add_argument(
        "paths",
        nargs="*",
        help="Optional app files/directories to validate in addition to config's app_path",
    )
    validate_parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit machine-readable JSON findings",
    )

    # Doctor subcommand: environment and connectivity diagnostics
    doctor_parser = subparsers.add_parser(
        "doctor",
        help="Run environment and connectivity diagnostics",
    )
    doctor_parser.add_argument(
        "--config",
        "-c",
        help="Configuration file for Domovoy (default: config.yml)",
        default="config.yml",
    )
    doctor_parser.add_argument(
        "--no-config",
        dest="no_config",
        action="store_true",
        help="Skip config parsing; run only checks that do not require a config",
    )
    doctor_parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit machine-readable JSON output",
    )
    doctor_parser.add_argument(
        "--timeout",
        dest="ha_timeout",
        type=float,
        default=5.0,
        metavar="SECONDS",
        help="Timeout for HA WebSocket checks (default: 5.0)",
    )

    # Check subcommand: combined offline + online pre-flight
    check_parser = subparsers.add_parser(
        "check",
        help="Run offline validation then live diagnostics — a full pre-start health check",
    )
    check_parser.add_argument(
        "--config",
        "-c",
        help="Configuration file for Domovoy (default: config.yml)",
        default="config.yml",
    )
    check_parser.add_argument(
        "--no-config",
        dest="no_config",
        action="store_true",
        help="Skip config parsing; run only checks that do not require a config",
    )
    check_parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit machine-readable JSON output",
    )
    check_parser.add_argument(
        "--timeout",
        dest="ha_timeout",
        type=float,
        default=5.0,
        metavar="SECONDS",
        help="Timeout for HA WebSocket checks (default: 5.0)",
    )

    # Init subcommand: interactive first-run project scaffolding
    init_parser = subparsers.add_parser(
        "init",
        help="Create a new Domovoy project in the given directory (or current directory)",
    )
    init_parser.add_argument(
        "dir",
        nargs="?",
        default=".",
        help="Directory to scaffold (default: current directory)",
    )
    init_parser.add_argument(
        "--defaults",
        action="store_true",
        help="Non-interactive mode: skip all prompts and use built-in defaults",
    )
    init_parser.add_argument(
        "--force",
        action="store_true",
        help="Allow scaffolding into a non-empty directory",
    )

    # New-app subcommand: create a new app from a template
    new_app_parser = subparsers.add_parser(
        "new-app",
        help="Create a new app file from a template",
    )
    new_app_parser.add_argument(
        "name",
        nargs="?",
        help="Name of the app (e.g. my_app)",
    )
    new_app_parser.add_argument(
        "--config",
        "-c",
        default="config.yml",
        help="Configuration file to resolve app_path and app_suffix (default: config.yml)",
    )
    new_app_source = new_app_parser.add_mutually_exclusive_group()
    new_app_source.add_argument(
        "--template",
        "-t",
        choices=["basic", "listener", "scheduled"],
        default="basic",
        help="App template to use (default: basic)",
    )
    new_app_source.add_argument(
        "--from-example",
        nargs="?",
        const="",
        metavar="NAME",
        help="Copy a bundled example app (for example: motion_light)",
    )
    new_app_parser.add_argument(
        "--no-config",
        dest="no_config",
        action="store_true",
        help="Skip config parsing; use built-in defaults",
    )

    # Stubs subcommand: first-class type-stub bootstrap
    stubs_parser = subparsers.add_parser(
        "stubs",
        help="Generate entity and service type stubs from a live Home Assistant instance",
    )
    stubs_parser.add_argument(
        "--config",
        "-c",
        default="config.yml",
        help="Configuration file for Domovoy (default: config.yml)",
    )
    stubs_parser.add_argument(
        "--out",
        default="./typings/domovoy_typing",
        metavar="DIR",
        help="Output directory for generated .pyi files (default: ./typings/domovoy_typing)",
    )
    stubs_parser.add_argument(
        "--timeout",
        dest="connect_timeout",
        type=float,
        default=10.0,
        metavar="SECONDS",
        help="WebSocket connection timeout in seconds (default: 10.0)",
    )

    # Shell subcommand: attach to the engine's async console
    shell_parser = subparsers.add_parser(
        "shell",
        help="Attach an async Python REPL to a running Domovoy engine (requires shell.enabled)",
    )
    shell_parser.add_argument(
        "--config",
        "-c",
        help="Configuration file to read shell.socket_path from (default: config.yml)",
        default="config.yml",
    )
    shell_parser.add_argument(
        "--socket",
        dest="socket_path",
        default=None,
        help="Explicit UNIX socket path to connect to (overrides config)",
    )

    # -------------------------------------------------------------------------
    # Operations CLI commands
    # Thin HTTP clients that talk to a running Domovoy instance's web API.
    # -------------------------------------------------------------------------

    def _add_ops_connection_args(p: argparse.ArgumentParser) -> None:
        """Add shared --config / --url / --token args to an ops subparser."""
        p.add_argument(
            "--config",
            "-c",
            default="config.yml",
            help="Config file for web API connection settings (default: config.yml)",
        )
        p.add_argument(
            "--url",
            default=None,
            metavar="URL",
            help="Web API base URL, e.g. http://host:8081 (overrides config)",
        )
        p.add_argument(
            "--token",
            default=None,
            metavar="TOKEN",
            help="Bearer auth token (overrides config)",
        )

    # status
    status_parser = subparsers.add_parser(
        "status",
        help="Show engine and app status from a running Domovoy instance",
    )
    _add_ops_connection_args(status_parser)
    status_parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit machine-readable JSON",
    )

    # logs
    logs_parser = subparsers.add_parser(
        "logs",
        help="Query the log ring-buffer from a running Domovoy instance",
    )
    _add_ops_connection_args(logs_parser)
    logs_parser.add_argument(
        "--app",
        "-a",
        default=None,
        metavar="APP",
        help="Filter to a specific app name",
    )
    logs_parser.add_argument(
        "--level",
        "-l",
        default=None,
        metavar="LEVEL",
        help="Minimum log level: TRACE, DEBUG, INFO, WARNING, ERROR, CRITICAL",
    )
    logs_parser.add_argument(
        "-n",
        dest="limit",
        type=int,
        default=200,
        metavar="N",
        help="Maximum number of log entries (default: 200)",
    )
    logs_parser.add_argument(
        "--follow",
        "-f",
        action="store_true",
        help="Follow live log stream (SSE; requires webapi.log_stream.enabled: true)",
    )
    logs_parser.add_argument(
        "--contains",
        default=None,
        metavar="TEXT",
        help="Filter entries containing TEXT (case-insensitive substring match)",
    )
    logs_parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit machine-readable JSON (not available with --follow)",
    )

    # restart
    restart_parser = subparsers.add_parser(
        "restart",
        help="Restart a running app by name",
    )
    _add_ops_connection_args(restart_parser)
    restart_parser.add_argument(
        "app_name",
        help="Name of the app to restart",
    )

    # reload
    reload_parser = subparsers.add_parser(
        "reload",
        help="Hot-reload an app (by name) or a file (by path) — re-imports the module",
    )
    _add_ops_connection_args(reload_parser)
    reload_parser.add_argument(
        "target",
        help="App name or file path to reload",
    )
    reload_parser.add_argument(
        "--file",
        dest="is_file",
        action="store_true",
        help="Treat TARGET as a file path (uses reloadFile mutation instead of reloadApp)",
    )

    # callbacks
    callbacks_parser = subparsers.add_parser(
        "callbacks",
        help="List callbacks for a running app",
    )
    _add_ops_connection_args(callbacks_parser)
    callbacks_parser.add_argument(
        "app_name",
        help="Name of the app",
    )
    callbacks_parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit machine-readable JSON",
    )

    # explain
    explain_parser = subparsers.add_parser(
        "explain",
        help="Show what a running app registered: listeners, schedules (next fire), webhooks, entities",
    )
    _add_ops_connection_args(explain_parser)
    explain_parser.add_argument(
        "app_name",
        help="Name of the app",
    )
    explain_parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit machine-readable JSON",
    )

    # webhook subcommands
    webhook_parser = subparsers.add_parser(
        "webhook",
        help="Test-fire webhooks",
    )
    webhook_sub = webhook_parser.add_subparsers(dest="webhook_command")

    # webhook fire
    fire_parser = webhook_sub.add_parser("fire", help="Test-fire a webhook")
    _add_ops_connection_args(fire_parser)
    fire_parser.add_argument(
        "webhook_spec",
        help="Webhook specification: app_name/webhook_path",
    )
    fire_parser.add_argument(
        "--method",
        default="POST",
        choices=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"],
        help="HTTP method (default: POST)",
    )
    fire_parser.add_argument(
        "--body",
        dest="body_data",
        default=None,
        help="Request body as JSON string (or plain text with --text)",
    )
    fire_parser.add_argument(
        "--body-file",
        default=None,
        help="Read request body from file",
    )
    fire_parser.add_argument(
        "--text",
        action="store_true",
        help="Treat --body as plain text instead of JSON",
    )
    fire_parser.add_argument(
        "--header",
        action="append",
        dest="headers",
        help="Add a header (format: key:value, can be repeated)",
    )
    fire_parser.add_argument(
        "--query",
        action="append",
        dest="query_params",
        help="Add a query parameter (format: key=value, can be repeated)",
    )
    fire_parser.add_argument(
        "--sign-hmac-sha256",
        action="store_true",
        dest="sign_hmac",
        help="Compute and add HMAC-SHA256 signature",
    )
    fire_parser.add_argument(
        "--secret",
        dest="hmac_secret",
        help="Secret for HMAC (plain string or !secret key_name for vault lookup)",
    )
    fire_parser.add_argument(
        "--hmac-header",
        default="X-Hub-Signature-256",
        help="Header name for HMAC signature (default: X-Hub-Signature-256)",
    )
    fire_parser.add_argument(
        "--hmac-prefix",
        default="sha256=",
        help="Prefix for HMAC value (default: sha256=)",
    )

    # Backup subcommand: offline archive of operational state
    backup_parser = subparsers.add_parser(
        "backup",
        help="Bundle config, encrypted secrets, and the storage DB into a tar.gz (offline)",
    )
    backup_parser.add_argument(
        "--config",
        "-c",
        default="config.yml",
        help="Configuration file for Domovoy (default: config.yml)",
    )
    backup_parser.add_argument(
        "--out",
        "-o",
        default=None,
        help="Output archive path (default: domovoy-backup-<timestamp>.tar.gz)",
    )

    # Restore subcommand: unpack a backup archive
    restore_parser = subparsers.add_parser(
        "restore",
        help="Restore a Domovoy backup archive into a directory (offline)",
    )
    restore_parser.add_argument("backup_file", help="Path to the backup tar.gz")
    restore_parser.add_argument(
        "--dir",
        "-d",
        dest="target_dir",
        default=".",
        help="Directory to restore into (default: current directory)",
    )
    restore_parser.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Overwrite existing files in the target directory",
    )
    restore_parser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=False,
        help="Validate the archive and list what would be restored without writing",
    )

    # Config subcommand: print effective configuration with defaults and secrets redacted
    config_parser = subparsers.add_parser(
        "config",
        help="Print effective configuration with defaults and secrets redacted",
    )
    config_parser.add_argument(
        "--config",
        "-c",
        default="config.yml",
        help="Configuration file for Domovoy (default: config.yml)",
    )
    config_parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        default=False,
        help="Output as JSON instead of YAML",
    )

    # Run the engine with the app-sync process beside it
    supervise_parser = subparsers.add_parser(
        "supervise",
        help="Run the engine command and app-sync side by side",
        description=(
            "Runs the engine command given after -- and the app-sync process, which follows a Git branch "
            "of the app checkout. Configured by DOMOVOY_SYNC_* environment variables."
        ),
    )
    supervise_parser.add_argument(
        "engine_cmd",
        nargs=argparse.REMAINDER,
        help="Engine command, after --, e.g. -- domovoy run --config /config/config.yml",
    )

    # Secrets subcommands
    secrets_parser = subparsers.add_parser("secrets", help="Manage encrypted secrets")
    secrets_sub = secrets_parser.add_subparsers(dest="secrets_command")

    for name, help_text in [
        ("encrypt", "Encrypt a secrets file"),
        ("decrypt", "Decrypt a secrets file"),
        ("edit", "Edit an encrypted secrets file"),
    ]:
        sub = secrets_sub.add_parser(name, help=help_text)
        sub.add_argument("--file", "-f", help="Path to secrets file (default: from config.yml)")
        sub.add_argument("--password-file", help="Path to password file (default: from config.yml)")
        sub.add_argument(
            "--config",
            "-c",
            default="config.yml",
            help="Path to Domovoy config file for auto-discovery (default: config.yml)",
        )

    secrets_sub.add_parser("generate-key", help="Generate a new Fernet encryption key")

    # Also support top-level --config for backwards compatibility
    # (acts as an alias for 'run')
    parser.add_argument(
        "--config",
        "-c",
        help="(Deprecated: use 'domovoy run --config' instead) Configuration file",
        default=None,
    )
    parser.add_argument(
        "--dont-wait-on-all-tasks",
        dest="wait_on_all_tasks",
        help=(
            "(Deprecated: use 'domovoy run --dont-wait-on-all-tasks' instead) "
            "When stopping Domovoy, do not wait for all tasks to finish before terminating"
        ),
        action="store_false",
        default=True,
    )

    args = parser.parse_args(argv)

    # Handle backwards compatibility: bare --config without subcommand acts as 'run'
    if args.command is None and args.config is not None:
        args.command = "run"

    if args.command == "secrets":
        return _handle_secrets(args, secrets_parser)
    if args.command == "webhook":
        return _handle_webhook(args, webhook_parser)
    if args.command == "run":
        return _handle_run(args, parser)
    if args.command == "run-app":
        return _handle_run_app(args, parser)

    # Single-arg handlers dispatched by name (keeps the branch count low).
    simple_handlers = {
        "validate": _handle_validate,
        "doctor": _handle_doctor,
        "check": _handle_check,
        "init": _handle_init,
        "new-app": _handle_new_app,
        "stubs": _handle_stubs,
        "shell": _handle_shell,
        "status": _handle_status,
        "logs": _handle_logs,
        "restart": _handle_restart,
        "reload": _handle_reload,
        "callbacks": _handle_callbacks,
        "explain": _handle_explain,
        "backup": _handle_backup,
        "restore": _handle_restore,
        "config": _handle_config,
        "supervise": _handle_supervise,
    }
    handler = simple_handlers.get(args.command) if args.command is not None else None
    if handler is not None:
        return handler(args)

    # No command provided
    parser.print_help()
    return 0


def _handle_supervise(args: argparse.Namespace) -> int:
    """Handle the 'supervise' subcommand."""
    from domovoy.appsync.supervisor import supervise  # noqa: PLC0415

    engine_cmd = list(args.engine_cmd)
    if engine_cmd[:1] == ["--"]:
        engine_cmd = engine_cmd[1:]
    return supervise(engine_cmd)


def _handle_stubs(args: argparse.Namespace) -> int:
    """Handle the 'stubs' subcommand.

    Connects to the configured HA instance, fetches entity states and service
    definitions, and writes synthetic ``.pyi`` stubs to ``--out``.
    """
    from domovoy.cli_stubs import run_stubs  # noqa: PLC0415

    return run_stubs(
        args.config,
        args.out,
        connect_timeout=args.connect_timeout,
    )


def _handle_init(args: argparse.Namespace) -> int:
    """Handle the 'init' subcommand."""
    from domovoy.cli_init import run_init  # noqa: PLC0415

    return run_init(
        Path(args.dir).resolve(),
        defaults=args.defaults,
        force=args.force,
    )


def _handle_new_app(args: argparse.Namespace) -> int:
    """Handle the 'new-app' subcommand."""
    from domovoy.cli_new_app import run_new_app  # noqa: PLC0415

    return run_new_app(
        args.name,
        config_file=args.config,
        template=args.template,
        from_example=args.from_example,
        no_config=args.no_config,
    )


def _handle_shell(args: argparse.Namespace) -> int:
    """Handle the 'shell' subcommand.

    Connects to the running engine's UNIX-socket console. Exit code 0 on a clean
    disconnect, 1 on a connection error, 2 on an invalid config.
    """
    from domovoy.shell_client import run_shell_client  # noqa: PLC0415

    return run_shell_client(args.config, args.socket_path)


def _handle_run(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """Handle the 'run' subcommand."""
    config_path = Path(args.config).resolve()
    try:
        config = config_path.read_text()
    except FileNotFoundError:
        parser.error(f"Configuration file not found: {config_path}")
    except PermissionError:
        parser.error(f"Cannot read configuration file (permission denied): {config_path}")
    except OSError as e:
        parser.error(f"Error reading configuration file {config_path}: {e}")

    from domovoy.core.config_errors import ConfigDiagnosticError  # noqa: PLC0415
    from domovoy.core.configuration import load_main_config_from_yaml  # noqa: PLC0415

    try:
        load_main_config_from_yaml(config, str(config_path))
    except ConfigDiagnosticError as exc:
        # Print the structured diagnostic without a traceback
        print(exc.render(), file=sys.stderr)  # noqa: T201
        return 2

    # CLI --dry-run overrides whatever the config.yml says.
    # Use dataclasses.replace to produce a new frozen instance; the config
    # is already loaded so we need the private override to bypass the guard.
    if getattr(args, "dry_run", False):
        import dataclasses  # noqa: PLC0415

        from domovoy.core.configuration import _override_main_config, get_main_config  # noqa: PLC0415

        _override_main_config(dataclasses.replace(get_main_config(), dry_run=True))  # type: ignore[type-var]  # pyserde

    from domovoy.app import start  # noqa: PLC0415

    # Do NOT force the asyncio logger to DEBUG -- that floods the log
    # with "executing took X seconds" messages regardless of user config.
    # Let the user's logging configuration control asyncio verbosity.

    try:
        asyncio.run(
            start(wait_for_all_tasks_before_exit=args.wait_on_all_tasks),
        )
    except KeyboardInterrupt:
        pass

    return 0


def _suffix_for_single_file(filename: str) -> str:
    """Return an ``app_suffix`` that matches exactly one file name.

    Discovery (dependency tracker + registration validation) matches files with
    ``file.endswith(f"{app_suffix}.py")``, so using the file's stem as the
    suffix restricts discovery to that single file. Mapping ``blink_apps.py``
    to the conventional ``_apps`` suffix would instead pull in every
    ``*_apps.py`` sibling in the directory.
    """
    return filename.removesuffix(".py") if filename.endswith(".py") else filename


def _detect_system_timezone() -> str:
    """Best-effort system timezone detection, falling back to UTC."""
    import pytz  # noqa: PLC0415

    try:
        import tzlocal  # noqa: PLC0415

        system_tz = str(tzlocal.get_localzone())
        pytz.timezone(system_tz)  # validate against pytz's database
    except Exception:
        return "UTC"
    return system_tz


def _build_run_app_yaml(
    *,
    app_suffix: str,
    app_path: str,
    timezone: str,
    hass_url: str | None,
    hass_token: str | None,
) -> str:
    """Synthesize a minimal config.yml document for single-file mode.

    Building YAML (rather than constructing ``MainConfig`` by hand) routes the
    synthesized config through ``load_main_config_from_yaml``, which runs every
    fail-fast validator the normal startup path runs. JSON string escaping is
    valid YAML, so ``json.dumps`` handles quoting.

    Minimal defaults: no HA unless provided on the
    CLI, no pip installs, and the web API off (GraphQL + webhooks disabled).
    """
    import json  # noqa: PLC0415

    lines = [
        f"app_suffix: {json.dumps(app_suffix)}",
        f"app_path: {json.dumps(app_path)}",
        f"timezone: {json.dumps(timezone)}",
        "install_pip_dependencies: false",
        "webapi:",
        "  graphql:",
        "    enabled: false",
        "  webhooks:",
        "    enabled: false",
    ]
    if hass_url:
        lines.append(f"hass_url: {json.dumps(hass_url)}")
    if hass_token:
        lines.append(f"hass_access_token: {json.dumps(hass_token)}")
    return "\n".join(lines) + "\n"


def _handle_run_app(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """Handle the 'run-app' subcommand.

    Runs a single app file with a minimal synthesized config (or an existing
    config with app discovery overridden to just that file).
    """
    import dataclasses  # noqa: PLC0415

    from domovoy.core.config_errors import ConfigDiagnosticError  # noqa: PLC0415
    from domovoy.core.configuration import (  # noqa: PLC0415
        _override_main_config,
        get_main_config,
        load_main_config_from_yaml,
    )
    from domovoy.core.errors import DomovoyError  # noqa: PLC0415

    app_file = Path(args.file).resolve()

    if not app_file.exists():
        parser.error(f"App file not found: {app_file}")
    if not app_file.is_file():
        parser.error(f"Not a file: {app_file}")

    app_dir = str(app_file.parent)
    app_suffix = _suffix_for_single_file(app_file.name)

    if args.config:
        # Load the user's config, then restrict app discovery to the one file.
        config_path = Path(args.config).resolve()
        try:
            config_text = config_path.read_text()
        except FileNotFoundError:
            parser.error(f"Configuration file not found: {config_path}")
        except OSError as e:
            parser.error(f"Error reading configuration file {config_path}: {e}")

        try:
            load_main_config_from_yaml(config_text, str(config_path))
        except ConfigDiagnosticError as exc:
            print(exc.render(), file=sys.stderr)  # noqa: T201
            return 2

        cfg = get_main_config()
        cfg = dataclasses.replace(cfg, app_path=app_dir, app_suffix=app_suffix)  # type: ignore[type-var]  # pyserde
        _override_main_config(cfg)
    else:
        # No config: synthesize a minimal one and run it through the normal
        # loader so every fail-fast validator applies.
        yaml_text = _build_run_app_yaml(
            app_suffix=app_suffix,
            app_path=app_dir,
            timezone=_detect_system_timezone(),
            hass_url=args.hass_url,
            hass_token=args.hass_token,
        )
        try:
            load_main_config_from_yaml(yaml_text, "<run-app synthesized config>")
        except (ConfigDiagnosticError, DomovoyError) as exc:
            rendered = exc.render() if isinstance(exc, ConfigDiagnosticError) else str(exc)
            print(rendered, file=sys.stderr)  # noqa: T201
            return 2

    # CLI overrides applied on top of whichever path set the config. Reuses the
    # same mutation-by-copy mechanism _handle_run uses for --dry-run.
    cfg = get_main_config()
    if args.hass_url:
        cfg = dataclasses.replace(cfg, hass_url=args.hass_url)  # type: ignore[type-var]  # pyserde
    if args.hass_token:
        cfg = dataclasses.replace(cfg, hass_access_token=args.hass_token)  # type: ignore[type-var]  # pyserde
    if getattr(args, "dry_run", False):
        cfg = dataclasses.replace(cfg, dry_run=True)  # type: ignore[type-var]  # pyserde
    _override_main_config(cfg)

    from domovoy.app import start  # noqa: PLC0415

    try:
        asyncio.run(start(wait_for_all_tasks_before_exit=True))
    except KeyboardInterrupt:
        pass

    return 0


def _handle_validate(args: argparse.Namespace) -> int:
    """Handle the 'validate' subcommand.

    Runs the offline pre-flight and prints findings. Exit code:
    0 when there are no error-severity findings, 1 otherwise. Warnings never
    affect the exit code.
    """
    import json  # noqa: PLC0415

    from domovoy.core.validate import Severity, validate  # noqa: PLC0415

    config_path: str | None = None if args.no_config else args.config
    extra_paths: list[str] = list(args.paths or [])

    result = validate(config_path, extra_paths)

    if args.as_json:
        print(json.dumps(result.to_dict(), indent=2))  # noqa: T201
        return 1 if result.has_errors else 0

    # --- Human-readable output ---
    if not result.findings:
        print(  # noqa: T201
            f"OK: validated {result.files_checked} file(s), {len(result.app_names)} app(s) registered cleanly.",
        )
        return 0

    for finding in result.findings:
        label = "ERROR" if finding.severity is Severity.ERROR else "WARN"
        location = finding.path or ""
        if finding.line is not None:
            location = f"{location}:{finding.line}"
        header = f"{label} [{finding.code}]"
        if location:
            header = f"{header} {location}"
        print(header, file=sys.stderr)  # noqa: T201
        for line in finding.message.splitlines():
            print(f"    {line}", file=sys.stderr)  # noqa: T201

    n_err = len(result.errors)
    n_warn = len(result.warnings)
    summary = f"Validated {result.files_checked} file(s): {n_err} error(s), {n_warn} warning(s)."
    print(summary, file=sys.stderr)  # noqa: T201
    return 1 if result.has_errors else 0


def _handle_doctor(args: argparse.Namespace) -> int:
    """Handle the 'doctor' subcommand.

    Runs environment and connectivity diagnostics. Exit code:
    0 when all checks are PASS/WARN/SKIP, 1 when any check is FAIL.
    """
    import json  # noqa: PLC0415

    from domovoy.core.doctor import CheckStatus, doctor  # noqa: PLC0415

    config_path: str | None = None if args.no_config else args.config

    result = asyncio.run(doctor(config_path, ha_connect_timeout=args.ha_timeout))

    if args.as_json:
        print(json.dumps(result.to_dict(), indent=2))  # noqa: T201
        return 0 if result.ok else 1

    # --- Human-readable output ---
    status_icons = {
        CheckStatus.PASS: "PASS",
        CheckStatus.WARN: "WARN",
        CheckStatus.FAIL: "FAIL",
        CheckStatus.SKIP: "SKIP",
    }

    for check in result.checks:
        icon = status_icons[check.status]
        print(f"[{icon}] {check.code}: {check.message}")  # noqa: T201
        if check.hint:
            for line in check.hint.splitlines():
                print(f"       {line}")  # noqa: T201

    n_pass = sum(1 for c in result.checks if c.status is CheckStatus.PASS)
    n_warn = sum(1 for c in result.checks if c.status is CheckStatus.WARN)
    n_fail = sum(1 for c in result.checks if c.status is CheckStatus.FAIL)
    n_skip = sum(1 for c in result.checks if c.status is CheckStatus.SKIP)

    print(  # noqa: T201
        f"\nDoctor summary: {n_pass} passed, {n_warn} warned, {n_fail} failed, {n_skip} skipped.",
    )
    if result.ok:
        print("All checks passed.")  # noqa: T201
    else:
        print("Fix the failing checks above before running Domovoy.", file=sys.stderr)  # noqa: T201
    return 0 if result.ok else 1


def _handle_check(args: argparse.Namespace) -> int:
    """Handle the 'check' subcommand.

    Runs the offline validation (validate) then live diagnostics (doctor) as a
    single combined pre-start health check.  Useful in CI and before restarting
    the Domovoy service:

        domovoy check               # uses config.yml in CWD
        domovoy check -c prod.yml   # explicit config
        domovoy check --json        # machine-readable JSON (validation + doctor merged)

    Exit code:
        0   all offline findings are warnings or clean AND all online checks are PASS/WARN/SKIP.
        1   any offline ERROR finding OR any online FAIL check.
        2   config file could not be read (same as 'run').
    """
    import json  # noqa: PLC0415

    from domovoy.core.doctor import CheckStatus, doctor  # noqa: PLC0415
    from domovoy.core.validate import Severity, validate  # noqa: PLC0415

    config_path: str | None = None if args.no_config else args.config

    # --- Phase 1: offline validation (fast, no network) ---
    # When --no-config is given and no explicit paths are provided, skip
    # validate (nothing to check offline); doctor still runs for online checks.
    skip_validate = args.no_config
    validate_result = None if skip_validate else validate(config_path, [])

    # --- Phase 2: online doctor (network / HA checks) ---
    doctor_result = asyncio.run(doctor(config_path, ha_connect_timeout=args.ha_timeout))

    validate_has_errors = validate_result.has_errors if validate_result is not None else False
    has_errors = validate_has_errors or not doctor_result.ok

    if args.as_json:
        combined = {
            "validate": validate_result.to_dict() if validate_result is not None else {"ok": True, "skipped": True},
            "doctor": doctor_result.to_dict(),
            "ok": not has_errors,
        }
        print(json.dumps(combined, indent=2))  # noqa: T201
        return 1 if has_errors else 0

    # --- Human-readable output ---
    # -- Validate section --
    if validate_result is None:
        print("validate: skipped (--no-config)")  # noqa: T201
    elif not validate_result.findings:
        print(  # noqa: T201
            f"validate: OK ({validate_result.files_checked} file(s), "
            f"{len(validate_result.app_names)} app(s) registered cleanly)",
        )
    else:
        for finding in validate_result.findings:
            label = "ERROR" if finding.severity is Severity.ERROR else "WARN"
            location = finding.path or ""
            if finding.line is not None:
                location = f"{location}:{finding.line}"
            header = f"validate {label} [{finding.code}]"
            if location:
                header = f"{header} {location}"
            out = sys.stderr if finding.severity is Severity.ERROR else sys.stdout
            print(header, file=out)
            for line in finding.message.splitlines():
                print(f"    {line}", file=out)

    # -- Doctor section --
    status_icons = {
        CheckStatus.PASS: "PASS",
        CheckStatus.WARN: "WARN",
        CheckStatus.FAIL: "FAIL",
        CheckStatus.SKIP: "SKIP",
    }
    for check in doctor_result.checks:
        icon = status_icons[check.status]
        out_stream = sys.stderr if check.status is CheckStatus.FAIL else sys.stdout
        print(f"doctor [{icon}] {check.code}: {check.message}", file=out_stream)
        if check.hint:
            for line in check.hint.splitlines():
                print(f"         {line}", file=out_stream)

    # -- Summary line --
    n_validate_err = len(validate_result.errors) if validate_result is not None else 0
    n_validate_warn = len(validate_result.warnings) if validate_result is not None else 0
    n_doc_fail = sum(1 for c in doctor_result.checks if c.status is CheckStatus.FAIL)
    n_doc_warn = sum(1 for c in doctor_result.checks if c.status is CheckStatus.WARN)
    n_doc_pass = sum(1 for c in doctor_result.checks if c.status is CheckStatus.PASS)

    summary = (
        f"check: validate {n_validate_err} error(s) {n_validate_warn} warning(s); "
        f"doctor {n_doc_pass} passed {n_doc_warn} warned {n_doc_fail} failed"
    )

    if has_errors:
        print(f"\n{summary}", file=sys.stderr)  # noqa: T201
        print("Fix the issues above before running Domovoy.", file=sys.stderr)  # noqa: T201
    else:
        print(f"\n{summary}")  # noqa: T201
        print("All checks passed.")  # noqa: T201

    return 1 if has_errors else 0


def _handle_secrets(args: argparse.Namespace, secrets_parser: argparse.ArgumentParser) -> int:
    """Handle the 'secrets' subcommand and its sub-subcommands."""
    if args.secrets_command == "generate-key":
        from domovoy.core.services.secrets.crypto import generate_fernet_key  # noqa: PLC0415

        print(generate_fernet_key())  # noqa: T201
        return 0

    if args.secrets_command in ("encrypt", "decrypt", "edit"):
        from domovoy.cli_secrets import (  # noqa: PLC0415
            _resolve_from_config,
            decrypt_secrets_file,
            edit_secrets_file,
            encrypt_secrets_file,
        )

        # Resolve file and password-file: CLI args > env vars > config.yml
        cfg_file, cfg_password_file = _resolve_from_config(args.config)

        file_path = args.file or cfg_file
        if file_path is None:
            secrets_parser.error(
                "No secrets file specified. Use --file or add a secrets.file entry to config.yml.",
            )

        password_file = args.password_file or cfg_password_file

        if args.secrets_command == "encrypt":
            encrypt_secrets_file(file_path, password_file=password_file)
            print(f"Encrypted: {file_path}")  # noqa: T201
        elif args.secrets_command == "decrypt":
            decrypt_secrets_file(file_path, password_file=password_file)
            print(f"Decrypted: {file_path}")  # noqa: T201
        elif args.secrets_command == "edit":
            edit_secrets_file(file_path, password_file=password_file)
            print(f"Updated: {file_path}")  # noqa: T201

        return 0

    secrets_parser.print_help()
    return 0


def _handle_backup(args: argparse.Namespace) -> int:
    """Handle the 'backup' subcommand."""
    from domovoy.cli_backup import run_backup  # noqa: PLC0415

    return run_backup(args.config, args.out)


def _handle_restore(args: argparse.Namespace) -> int:
    """Handle the 'restore' subcommand."""
    from domovoy.cli_backup import run_restore  # noqa: PLC0415

    return run_restore(
        args.backup_file,
        args.target_dir,
        force=args.force,
        dry_run=args.dry_run,
    )


def _handle_config(args: argparse.Namespace) -> int:
    """Handle the 'config' subcommand.

    Prints the effective configuration with defaults materialized and secrets redacted.
    """
    from domovoy.cli_config import run_config_print  # noqa: PLC0415

    return run_config_print(
        args.config,
        as_json=args.as_json,
    )


def _handle_status(args: argparse.Namespace) -> int:
    """Handle the 'status' subcommand."""
    from domovoy.cli_ops import run_status  # noqa: PLC0415

    return run_status(
        args.config,
        args.url,
        args.token,
        json_out=args.as_json,
    )


def _handle_logs(args: argparse.Namespace) -> int:
    """Handle the 'logs' subcommand."""
    from domovoy.cli_ops import run_logs  # noqa: PLC0415

    return run_logs(
        args.config,
        args.url,
        args.token,
        app=args.app,
        level=args.level,
        limit=args.limit,
        follow=args.follow,
        contains=args.contains,
        json_out=args.as_json,
    )


def _handle_restart(args: argparse.Namespace) -> int:
    """Handle the 'restart' subcommand."""
    from domovoy.cli_ops import run_restart  # noqa: PLC0415

    return run_restart(
        args.config,
        args.url,
        args.token,
        args.app_name,
    )


def _handle_reload(args: argparse.Namespace) -> int:
    """Handle the 'reload' subcommand."""
    from domovoy.cli_ops import run_reload  # noqa: PLC0415

    return run_reload(
        args.config,
        args.url,
        args.token,
        args.target,
        is_file=args.is_file,
    )


def _handle_callbacks(args: argparse.Namespace) -> int:
    """Handle the 'callbacks' subcommand."""
    from domovoy.cli_ops import run_callbacks  # noqa: PLC0415

    return run_callbacks(
        args.config,
        args.url,
        args.token,
        args.app_name,
        json_out=args.as_json,
    )


def _handle_explain(args: argparse.Namespace) -> int:
    """Handle the 'explain' subcommand."""
    from domovoy.cli_ops import run_explain  # noqa: PLC0415

    return run_explain(
        args.config,
        args.url,
        args.token,
        args.app_name,
        json_out=args.as_json,
    )


def _handle_webhook(args: argparse.Namespace, webhook_parser: argparse.ArgumentParser) -> int:
    """Handle the 'webhook' subcommand and its sub-subcommands."""
    if args.webhook_command == "fire":
        from domovoy.cli_ops import run_webhook_fire  # noqa: PLC0415

        # Process body argument (body-file takes precedence over --body, --text is ignored if using body-file)
        body = None
        if args.body_file:
            try:
                body = Path(args.body_file).read_bytes()
            except FileNotFoundError:
                sys.stderr.write(f"Error: body file not found: {args.body_file}\n")
                return 2
            except OSError as exc:
                sys.stderr.write(f"Error: cannot read body file: {exc}\n")
                return 2
        elif args.body_data:
            # Both text and JSON encode to UTF-8; --text is only a semantic flag
            body = args.body_data.encode("utf-8")

        return run_webhook_fire(
            args.config,
            args.url,
            args.token,
            args.webhook_spec,
            method=args.method,
            body=body,
            headers=args.headers,
            query=args.query_params,
            sign_hmac=args.sign_hmac,
            sign_hmac_secret=args.hmac_secret,
            sign_hmac_header=args.hmac_header,
            sign_hmac_prefix=args.hmac_prefix,
        )

    webhook_parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
