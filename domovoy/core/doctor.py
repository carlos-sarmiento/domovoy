"""Environment and connectivity diagnostics.

``domovoy doctor`` is the online superset of ``domovoy validate``: it runs every
offline check that ``validate`` does, plus live network checks that require an
event loop (HA WebSocket reachability + auth, port bindability).

Checks (run independently — one failure never stops the rest):

1. **config** — config parses cleanly (via the config diagnostics renderer, same as
   ``domovoy run``).
2. **timezone** — ``config.timezone`` is a valid pytz timezone.
3. **app_path** — ``config.app_path`` exists and contains at least one
   ``*{app_suffix}.py`` file; warn if nearly-matching files exist
   (e.g. ``_app.py`` without the plural).
4. **ha_reachability** — open the WebSocket URL and attempt auth.  Reports two
   sub-findings: ``ha_unreachable`` (host not reachable / connection refused /
   DNS failure / timeout) vs ``ha_auth`` (connected but token rejected).  When
   HA is not configured, emits a SKIP-severity note.
5. **servents** — once authenticated to HA, query whether the ServEnts
   custom-component integration/service is present (WARN-only when absent).
6. **vault** — attempt to decrypt the secrets file with the resolved key.
7. **port** — try to bind the configured webapi address:port (and immediately
   release it).
8. **mcp_token** — if MCP is enabled and auth is required, verify that
   ``auth_token`` is set.
9. **app_files** — import every ``*{app_suffix}.py`` file in collect-only mode
   and report compile/import errors + ``register_app`` call counts (reuses the
   same machinery as ``validate``).

Exit code: ``0`` when all checks are PASS/WARN/SKIP, ``1`` when any check is
FAIL.  Checks always run independently (isolation: an exception in one check is
caught and reported as FAIL rather than propagated).

The JSON shape mirrors :class:`domovoy.core.validate.ValidationResult`: a dict
with ``ok``, ``checks`` (list of ``{code, status, message, hint}`` dicts), and
``files_checked`` / ``app_names`` for the app-file check.

Stable check codes:
``config``, ``timezone``, ``app_path``, ``ha_reachability``, ``ha_auth``,
``servents``, ``vault``, ``port``, ``mcp_token``, ``app_files``.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any


class CheckStatus(StrEnum):
    """Status of a single doctor check."""

    PASS = "pass"  # noqa: S105
    WARN = "warn"
    FAIL = "fail"
    SKIP = "skip"


@dataclass
class CheckResult:
    """Result of a single doctor check.

    :param code: Stable machine-readable code (e.g. ``ha_reachability``).
    :param status: ``pass``, ``warn``, ``fail``, or ``skip``.
    :param message: Human-readable summary.
    :param hint: Optional actionable suggestion printed under the status line.
    """

    code: str
    status: CheckStatus
    message: str
    hint: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["status"] = self.status.value
        return d


@dataclass
class DoctorResult:
    """Aggregate result of a ``doctor`` run."""

    checks: list[CheckResult] = field(default_factory=list)
    #: App names successfully collected (informational; shown in text output).
    app_names: list[str] = field(default_factory=list)
    files_checked: int = 0

    @property
    def ok(self) -> bool:
        """True when no check has FAIL status."""
        return all(c.status is not CheckStatus.FAIL for c in self.checks)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checks": [c.to_dict() for c in self.checks],
            "files_checked": self.files_checked,
            "app_names": self.app_names,
        }


# ---------------------------------------------------------------------------
# Parsed config holder (inline — doctor needs fields validate doesn't expose)
# ---------------------------------------------------------------------------


@dataclass
class _DocConfig:
    """Parsed config fields needed by doctor.  Set to None on parse failure."""

    app_path: str | None = None
    app_suffix: str = "_apps"
    timezone: str | None = None
    hass_url: str | None = None
    hass_access_token: str | None = None
    secrets_file: str | None = None
    secrets_vault_password_file: str | None = None
    webapi_address: str = "127.0.0.1"
    webapi_port: int = 8081
    webapi_server_enabled: bool = True
    mcp_enabled: bool = False
    mcp_auth_required: bool = True
    mcp_auth_token: Any = None
    ok: bool = False


# ---------------------------------------------------------------------------
# Individual checks
# ---------------------------------------------------------------------------


def _check_config(config_text: str, source: str) -> tuple[CheckResult, _DocConfig | None]:
    """Parse the config through the config diagnostics renderer.

    Returns (CheckResult, parsed_doc_config | None).  doc_config is None on parse failure.
    Note: cross-field validation (token requirements, etc.) is intentionally NOT
    called here; those constraints are reported by dedicated per-check functions.
    """
    import yaml  # noqa: PLC0415
    from serde.yaml import from_yaml  # noqa: PLC0415

    from domovoy.core.config_errors import (  # noqa: PLC0415
        check_unknown_keys,
        render_config_serde_error,
        render_config_yaml_error,
    )
    from domovoy.core.configuration import MainConfig  # noqa: PLC0415

    # --- YAML syntax ---
    try:
        yaml.safe_load(config_text)
    except yaml.YAMLError as exc:
        diag = render_config_yaml_error(exc, source, config_text)
        return (
            CheckResult(
                code="config",
                status=CheckStatus.FAIL,
                message=f"Config YAML syntax error in {source!r}",
                hint=diag.render(),
            ),
            None,
        )

    # --- Unknown keys ---
    unknown = check_unknown_keys(config_text, source, MainConfig)
    if unknown is not None:
        return (
            CheckResult(
                code="config",
                status=CheckStatus.FAIL,
                message=f"Config has unknown key(s) in {source!r}",
                hint=unknown.render(),
            ),
            None,
        )

    # --- Deserialization ---
    try:
        main_config = from_yaml(MainConfig, config_text)
    except Exception as exc:
        diag = render_config_serde_error(exc, source, config_text)
        return (
            CheckResult(
                code="config",
                status=CheckStatus.FAIL,
                message=f"Config deserialization error in {source!r}",
                hint=diag.render(),
            ),
            None,
        )

    if isinstance(main_config, list) and len(main_config) == 1:
        main_config = main_config[0]
    if not isinstance(main_config, MainConfig):
        return (
            CheckResult(
                code="config",
                status=CheckStatus.FAIL,
                message=(
                    f"Config file {source!r} did not produce a valid MainConfig document "
                    f"(got {type(main_config).__name__!r})"
                ),
            ),
            None,
        )

    doc = _DocConfig(
        app_path=main_config.app_path,
        app_suffix=main_config.app_suffix,
        timezone=main_config.timezone,
        hass_url=main_config.hass_url,
        hass_access_token=main_config.hass_access_token,
        secrets_file=main_config.secrets.file if main_config.secrets else None,
        secrets_vault_password_file=main_config.secrets.vault_password_file if main_config.secrets else None,
        webapi_address=main_config.webapi.address,
        webapi_port=main_config.webapi.port,
        webapi_server_enabled=main_config.webapi.server_enabled,
        mcp_enabled=main_config.webapi.mcp.enabled,
        mcp_auth_required=main_config.webapi.mcp.auth_required,
        mcp_auth_token=main_config.webapi.mcp.auth_token,
        ok=True,
    )

    return (
        CheckResult(
            code="config",
            status=CheckStatus.PASS,
            message=f"Config {source!r} parsed successfully",
        ),
        doc,
    )


def _check_timezone(timezone: str | None) -> CheckResult:
    """Verify the timezone string is a valid pytz timezone."""
    if timezone is None:
        return CheckResult(
            code="timezone",
            status=CheckStatus.SKIP,
            message="Timezone check skipped (config not available)",
        )

    try:
        import pytz  # noqa: PLC0415

        pytz.timezone(timezone)
        return CheckResult(
            code="timezone",
            status=CheckStatus.PASS,
            message=f"Timezone {timezone!r} is valid",
        )
    except Exception as exc:
        return CheckResult(
            code="timezone",
            status=CheckStatus.FAIL,
            message=f"Invalid timezone {timezone!r}: {exc}",
            hint=(
                "Use a IANA timezone name such as 'America/New_York' or 'Europe/London'. "
                "Run `python -c 'import pytz; print(pytz.all_timezones[:5])'` to list valid names."
            ),
        )


def _check_app_path(app_path: str | None, app_suffix: str, config_dir: Path | None) -> CheckResult:
    """Verify app_path exists and contains matching files; warn on near-misses."""
    if app_path is None:
        return CheckResult(
            code="app_path",
            status=CheckStatus.SKIP,
            message="App path check skipped (config not available)",
        )

    # Resolve relative to config dir when not absolute (mirrors engine behavior)
    p = Path(app_path)
    if not p.is_absolute() and config_dir is not None:
        p = (config_dir / p).resolve()

    if not p.exists():
        return CheckResult(
            code="app_path",
            status=CheckStatus.FAIL,
            message=f"app_path {str(p)!r} does not exist",
            hint=f"Create the directory or update app_path in config.yml. Expected: {p}",
        )

    if not p.is_dir():
        return CheckResult(
            code="app_path",
            status=CheckStatus.FAIL,
            message=f"app_path {str(p)!r} exists but is not a directory",
            hint="app_path must point to a directory containing your app files.",
        )

    suffix_pattern = f"*{app_suffix}.py"
    matching = list(p.rglob(suffix_pattern))

    if not matching:
        # Look for near-misses: files ending in _app.py (singular), or .py files
        # at the top level that look like they might be app files.
        py_files = list(p.rglob("*.py"))
        near_misses = [
            f
            for f in py_files
            if (f.name.endswith("_app.py") or f.name.endswith("_apps.py")) and not f.name.endswith(f"{app_suffix}.py")
        ]

        hint = (
            f"No files matching *{app_suffix}.py found in {p}. "
            f"App files must end in '{app_suffix}.py' (configured as app_suffix in config.yml)."
        )
        if near_misses:
            near_miss_names = ", ".join(str(f.relative_to(p)) for f in near_misses[:3])
            hint += f" Near-matches found: {near_miss_names} — did you mean to rename them?"
        return CheckResult(
            code="app_path",
            status=CheckStatus.WARN,
            message=f"app_path {str(p)!r} exists but has no *{app_suffix}.py files",
            hint=hint,
        )

    return CheckResult(
        code="app_path",
        status=CheckStatus.PASS,
        message=f"app_path {str(p)!r} found with {len(matching)} app file(s)",
    )


async def _check_ha_connectivity(  # noqa: PLR0911
    hass_url: str | None,
    hass_access_token: str | None,
    *,
    connect_timeout: float = 5.0,
) -> tuple[CheckResult, CheckResult | None, CheckResult | None]:
    """Check HA WebSocket reachability and authentication.

    Returns three check results:
    - ha_reachability: whether the host was reachable at all
    - ha_auth: whether the token was accepted (None when unreachable / HA not configured)
    - servents: whether ServEnts integration is present (None when unreachable)
    """
    if not hass_url or not hass_access_token:
        skip_msg = "Home Assistant not configured (no hass_url or hass_access_token)"
        skip_hint = "Add hass_url and hass_access_token to config.yml to enable HA checks."
        return (
            CheckResult(code="ha_reachability", status=CheckStatus.SKIP, message=skip_msg, hint=skip_hint),
            None,
            None,
        )

    uri = f"{hass_url.rstrip('/')}/api/websocket"

    import json  # noqa: PLC0415

    try:
        from websockets.asyncio.client import connect  # noqa: PLC0415
        from websockets.exceptions import WebSocketException  # noqa: PLC0415
    except ImportError:
        return (
            CheckResult(
                code="ha_reachability",
                status=CheckStatus.FAIL,
                message="websockets package not available (required for HA connectivity check)",
            ),
            None,
            None,
        )

    # --- Step 1: Connect to the WebSocket ---
    ha_version: str | None = None
    try:
        async with asyncio.timeout(connect_timeout):
            ws = await connect(uri, max_size=4 * 1024 * 1024)
    except TimeoutError:
        return (
            CheckResult(
                code="ha_reachability",
                status=CheckStatus.FAIL,
                message=f"HA WebSocket timed out connecting to {uri!r} after {connect_timeout:.0f}s",
                hint=(
                    f"Ensure Home Assistant is running and reachable at {hass_url}. Check your hass_url in config.yml."
                ),
            ),
            None,
            None,
        )
    except (OSError, WebSocketException, ConnectionRefusedError) as exc:
        return (
            CheckResult(
                code="ha_reachability",
                status=CheckStatus.FAIL,
                message=f"Cannot reach HA WebSocket at {uri!r}: {type(exc).__name__}: {exc}",
                hint=(
                    f"Ensure Home Assistant is running and reachable at {hass_url}. Check your hass_url in config.yml."
                ),
            ),
            None,
            None,
        )
    except Exception as exc:
        return (
            CheckResult(
                code="ha_reachability",
                status=CheckStatus.FAIL,
                message=f"Unexpected error connecting to HA at {uri!r}: {type(exc).__name__}: {exc}",
            ),
            None,
            None,
        )

    # --- Step 2: Perform auth handshake ---
    reachability_result: CheckResult
    auth_result: CheckResult
    try:
        async with asyncio.timeout(connect_timeout):
            # Receive auth_required
            raw = await ws.recv()
            msg = json.loads(raw) if isinstance(raw, (str, bytes)) else raw

            if msg.get("type") != "auth_required":
                await ws.close()
                return (
                    CheckResult(
                        code="ha_reachability",
                        status=CheckStatus.WARN,
                        message=f"HA responded but sent unexpected first message type: {msg.get('type')!r}",
                    ),
                    CheckResult(
                        code="ha_auth",
                        status=CheckStatus.SKIP,
                        message="Auth check skipped (unexpected HA handshake)",
                    ),
                    None,
                )

            ha_version = msg.get("ha_version")

            # Send auth
            await ws.send(json.dumps({"type": "auth", "access_token": hass_access_token}))

            # Receive response
            raw = await ws.recv()
            auth_msg = json.loads(raw) if isinstance(raw, (str, bytes)) else raw

        version_str = f" (HA {ha_version})" if ha_version else ""
        reachability_result = CheckResult(
            code="ha_reachability",
            status=CheckStatus.PASS,
            message=f"HA WebSocket reachable at {uri!r}{version_str}",
        )

        if auth_msg.get("type") == "auth_ok":
            auth_result = CheckResult(
                code="ha_auth",
                status=CheckStatus.PASS,
                message="Home Assistant token accepted",
            )
        elif auth_msg.get("type") == "auth_invalid":
            auth_result = CheckResult(
                code="ha_auth",
                status=CheckStatus.FAIL,
                message="Home Assistant rejected the access token",
                hint=(
                    "Check that hass_access_token in config.yml is a valid long-lived access token. "
                    "Generate one in HA under Profile → Long-Lived Access Tokens."
                ),
            )
        else:
            auth_result = CheckResult(
                code="ha_auth",
                status=CheckStatus.WARN,
                message=f"Unexpected auth response type from HA: {auth_msg.get('type')!r}",
            )

    except TimeoutError:
        with contextlib.suppress(Exception):
            await ws.close()
        return (
            CheckResult(
                code="ha_reachability",
                status=CheckStatus.PASS,
                message=f"HA WebSocket reachable at {uri!r} (but handshake timed out)",
            ),
            CheckResult(
                code="ha_auth",
                status=CheckStatus.FAIL,
                message=f"HA auth handshake timed out after {connect_timeout:.0f}s",
                hint="HA is reachable but the auth handshake did not complete. Try again.",
            ),
            None,
        )
    except Exception as exc:
        with contextlib.suppress(Exception):
            await ws.close()
        return (
            CheckResult(
                code="ha_reachability",
                status=CheckStatus.PASS,
                message=f"HA WebSocket connected but error during handshake: {exc}",
            ),
            CheckResult(
                code="ha_auth",
                status=CheckStatus.FAIL,
                message=f"Error during HA auth handshake: {type(exc).__name__}: {exc}",
            ),
            None,
        )

    # --- Step 3: Check ServEnts presence (only when auth OK) ---
    servents_result: CheckResult | None = None
    if auth_result.status is CheckStatus.PASS:
        servents_result = await _check_servents_on_ws(ws, connect_timeout=connect_timeout)

    with contextlib.suppress(Exception):
        await ws.close()

    return reachability_result, auth_result, servents_result


async def _check_servents_on_ws(ws: object, *, connect_timeout: float = 5.0) -> CheckResult:
    """Query HA services to see if the ServEnts component is registered."""
    import json  # noqa: PLC0415

    try:
        # Send get_services command
        cmd = json.dumps({"id": 10, "type": "get_services"})
        await ws.send(cmd)  # type: ignore[attr-defined]

        async with asyncio.timeout(connect_timeout):
            raw = await ws.recv()  # type: ignore[attr-defined]
            msg = json.loads(raw) if isinstance(raw, (str, bytes)) else raw

        if msg.get("type") == "result" and msg.get("success"):
            services: dict = msg.get("result") or {}
            if "servents" in services:
                return CheckResult(
                    code="servents",
                    status=CheckStatus.PASS,
                    message="ServEnts integration is present in Home Assistant",
                )
            return CheckResult(
                code="servents",
                status=CheckStatus.WARN,
                message="ServEnts integration not found in Home Assistant",
                hint=(
                    "Install the ServEnts custom component in HA for entity creation support. "
                    "Without it, servents.create_*() calls will fail at runtime."
                ),
            )
        return CheckResult(
            code="servents",
            status=CheckStatus.WARN,
            message="Could not verify ServEnts presence (unexpected HA services response)",
        )
    except Exception as exc:
        return CheckResult(
            code="servents",
            status=CheckStatus.WARN,
            message=f"ServEnts check failed: {type(exc).__name__}: {exc}",
        )


def _check_vault(
    secrets_file: str | None,
    secrets_vault_password_file: str | None,
    config_dir: Path | None,
) -> CheckResult:
    """Attempt to load (and decrypt) the secrets vault."""
    if secrets_file is None:
        return CheckResult(
            code="vault",
            status=CheckStatus.SKIP,
            message="Vault check skipped (no secrets configured)",
        )

    import os  # noqa: PLC0415

    from domovoy.core.services.secrets.vault import SecretsVault  # noqa: PLC0415

    # Resolve relative path vs config dir (mirrors engine behavior)
    sf = Path(secrets_file)
    if not sf.is_absolute() and config_dir is not None:
        sf = (config_dir / sf).resolve()

    if not sf.exists():
        return CheckResult(
            code="vault",
            status=CheckStatus.FAIL,
            message=f"Secrets file {str(sf)!r} does not exist",
            hint="Create the secrets file or correct the path in config.yml under secrets.file.",
        )

    # Resolve password file
    pf: str | None = None
    if secrets_vault_password_file:
        pf_path = Path(secrets_vault_password_file)
        if not pf_path.is_absolute() and config_dir is not None:
            pf_path = (config_dir / pf_path).resolve()
        pf = str(pf_path)

    # Priority 1: DOMOVOY_VAULT_KEY env var
    fernet_key: str | None = os.environ.get("DOMOVOY_VAULT_KEY")

    # Priority 2: DOMOVOY_VAULT_PASSWORD_FILE env var (overrides config pf)
    env_pf = os.environ.get("DOMOVOY_VAULT_PASSWORD_FILE")
    if env_pf:
        pf = env_pf

    vault = SecretsVault(str(sf), fernet_key=fernet_key, password_file=pf)
    vault.load()

    if vault.is_available:
        return CheckResult(
            code="vault",
            status=CheckStatus.PASS,
            message=f"Secrets vault {str(sf)!r} loaded and decrypted successfully",
        )
    return CheckResult(
        code="vault",
        status=CheckStatus.FAIL,
        message=f"Secrets vault {str(sf)!r} failed to load or decrypt",
        hint=(
            "Check that DOMOVOY_VAULT_KEY or DOMOVOY_VAULT_PASSWORD_FILE env var is set, "
            "or that vault_password_file in config.yml points to the correct password file."
        ),
    )


def _check_port(*, address: str, port: int, server_enabled: bool) -> CheckResult:
    """Try to bind the configured webapi address:port."""
    if not server_enabled:
        return CheckResult(
            code="port",
            status=CheckStatus.SKIP,
            message="Port check skipped (web API server is disabled in config)",
        )

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((address, port))
        return CheckResult(
            code="port",
            status=CheckStatus.PASS,
            message=f"Web API port {address}:{port} is available",
        )
    except OSError as exc:
        return CheckResult(
            code="port",
            status=CheckStatus.FAIL,
            message=f"Cannot bind web API port {address}:{port}: {exc}",
            hint=(
                f"Another process is likely listening on port {port}. Run: lsof -i :{port} or ss -tlnp | grep {port}"
            ),
        )


def _check_mcp_token(*, mcp_enabled: bool, mcp_auth_required: bool, mcp_auth_token: object) -> CheckResult:
    """Verify MCP token is set when MCP is enabled + auth required."""
    if not mcp_enabled:
        return CheckResult(
            code="mcp_token",
            status=CheckStatus.SKIP,
            message="MCP token check skipped (MCP is not enabled)",
        )
    if not mcp_auth_required:
        return CheckResult(
            code="mcp_token",
            status=CheckStatus.SKIP,
            message="MCP token check skipped (MCP auth is not required)",
        )

    from domovoy.core.configuration import _has_token  # noqa: PLC0415

    if _has_token(mcp_auth_token):
        return CheckResult(
            code="mcp_token",
            status=CheckStatus.PASS,
            message="MCP auth_token is configured",
        )
    return CheckResult(
        code="mcp_token",
        status=CheckStatus.FAIL,
        message="MCP is enabled and auth_required but webapi.mcp.auth_token is not set",
        hint="Add webapi.mcp.auth_token to config.yml or use a SecretRef pointing to your vault.",
    )


def _check_app_files(
    app_path: str | None,
    app_suffix: str,
    config_dir: Path | None,
) -> tuple[CheckResult, list[str], int]:
    """Import app files in collect-only mode; report errors + registration counts.

    Returns (CheckResult, app_names, files_checked).
    """
    if app_path is None:
        return (
            CheckResult(
                code="app_files",
                status=CheckStatus.SKIP,
                message="App file check skipped (config not available)",
            ),
            [],
            0,
        )

    p = Path(app_path)
    if not p.is_absolute() and config_dir is not None:
        p = (config_dir / p).resolve()

    if not p.exists():
        return (
            CheckResult(
                code="app_files",
                status=CheckStatus.SKIP,
                message=f"App file check skipped (app_path {str(p)!r} does not exist)",
            ),
            [],
            0,
        )

    from domovoy.core.collect import collect_registrations, iter_app_files  # noqa: PLC0415

    paths = [str(p)]
    collected = collect_registrations(paths, app_suffix=app_suffix)
    files_checked = len(iter_app_files(paths, app_suffix))

    errors: list[str] = [
        f"  {file_path}: {type(exc).__name__}: {exc}" for file_path, exc in collected.import_errors.items()
    ]

    suffix_warns: list[str] = [
        f"  {app.app_name!r} in {app.app_file_path!r} does not end in {app_suffix}.py"
        for app in collected.suffix_mismatches
    ]

    # Collect app names (de-duplicated for summary)
    seen: dict[str, str] = {}
    dup_errors: list[str] = []
    for app in collected.apps:
        if app.app_name in seen:
            dup_errors.append(
                f"  Duplicate app name {app.app_name!r}: {seen[app.app_name]!r} and {app.app_file_path!r}",
            )
        else:
            seen[app.app_name] = app.app_file_path

    app_names = sorted(seen.keys())
    all_errors = errors + dup_errors

    if all_errors:
        hint_lines = ["Issues found:", *all_errors]
        if suffix_warns:
            hint_lines += ["Suffix warnings:", *suffix_warns]
        return (
            CheckResult(
                code="app_files",
                status=CheckStatus.FAIL,
                message=(
                    f"App file check: {files_checked} file(s), {len(app_names)} app(s) OK, {len(all_errors)} error(s)"
                ),
                hint="\n".join(hint_lines),
            ),
            app_names,
            files_checked,
        )

    if suffix_warns:
        return (
            CheckResult(
                code="app_files",
                status=CheckStatus.WARN,
                message=(
                    f"App file check: {files_checked} file(s), "
                    f"{len(app_names)} app(s) registered — suffix warnings present"
                ),
                hint="Suffix warnings:\n" + "\n".join(suffix_warns),
            ),
            app_names,
            files_checked,
        )

    return (
        CheckResult(
            code="app_files",
            status=CheckStatus.PASS,
            message=(
                f"App file check: {files_checked} file(s) imported, "
                f"{len(app_names)} app(s) registered: {', '.join(app_names) or '(none)'}"
            ),
        ),
        app_names,
        files_checked,
    )


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

_REMAINING_CHECK_CODES = (
    "timezone",
    "app_path",
    "ha_reachability",
    "ha_auth",
    "servents",
    "vault",
    "port",
    "mcp_token",
    "app_files",
)


async def doctor(
    config_path: str | None,
    *,
    ha_connect_timeout: float = 5.0,
) -> DoctorResult:
    """Run all doctor checks and return a :class:`DoctorResult`.

    :param config_path: Path to ``config.yml``. ``None`` skips config-dependent checks.
    :param ha_connect_timeout: Timeout in seconds for HA WebSocket operations.
    """
    result = DoctorResult()

    config_dir: Path | None = None
    doc: _DocConfig | None = None

    # --- 1. Config parse ---
    if config_path is not None:
        cfg_path = Path(config_path)
        config_dir = cfg_path.parent.resolve()
        try:
            config_text = cfg_path.read_text()  # noqa: ASYNC240
        except OSError as exc:
            result.checks.append(
                CheckResult(
                    code="config",
                    status=CheckStatus.FAIL,
                    message=f"Cannot read configuration file {config_path!r}: {exc}",
                    hint="Check the path and file permissions.",
                ),
            )
            # All remaining checks need the config; add SKIPs and return early
            for code in _REMAINING_CHECK_CODES:
                result.checks.append(
                    CheckResult(
                        code=code,
                        status=CheckStatus.SKIP,
                        message=f"Skipped ({code}) — config unavailable",
                    ),
                )
            return result

        config_check, doc = _check_config(config_text, str(cfg_path))
        result.checks.append(config_check)
    else:
        result.checks.append(
            CheckResult(
                code="config",
                status=CheckStatus.SKIP,
                message="Config check skipped (no config path provided)",
            ),
        )

    # --- 2. Timezone ---
    try:
        tz_result = _check_timezone(doc.timezone if doc else None)
    except Exception as exc:
        tz_result = CheckResult(code="timezone", status=CheckStatus.FAIL, message=f"Timezone check error: {exc}")
    result.checks.append(tz_result)

    # --- 3. App path ---
    try:
        ap_result = _check_app_path(
            doc.app_path if doc else None,
            doc.app_suffix if doc else "_apps",
            config_dir,
        )
    except Exception as exc:
        ap_result = CheckResult(code="app_path", status=CheckStatus.FAIL, message=f"App path check error: {exc}")
    result.checks.append(ap_result)

    # --- 4 & 5. HA reachability + auth + ServEnts ---
    try:
        ha_reach, ha_auth, servents = await _check_ha_connectivity(
            doc.hass_url if doc else None,
            doc.hass_access_token if doc else None,
            connect_timeout=ha_connect_timeout,
        )
    except Exception as exc:
        ha_reach = CheckResult(code="ha_reachability", status=CheckStatus.FAIL, message=f"HA check error: {exc}")
        ha_auth = None
        servents = None

    result.checks.append(ha_reach)
    if ha_auth is not None:
        result.checks.append(ha_auth)
    else:
        result.checks.append(
            CheckResult(
                code="ha_auth",
                status=CheckStatus.SKIP,
                message="HA auth check skipped (could not connect or HA not configured)",
            ),
        )
    if servents is not None:
        result.checks.append(servents)
    else:
        result.checks.append(
            CheckResult(
                code="servents",
                status=CheckStatus.SKIP,
                message="ServEnts check skipped (HA not connected or auth failed)",
            ),
        )

    # --- 6. Vault ---
    try:
        vault_result = _check_vault(
            doc.secrets_file if doc else None,
            doc.secrets_vault_password_file if doc else None,
            config_dir,
        )
    except Exception as exc:
        vault_result = CheckResult(code="vault", status=CheckStatus.FAIL, message=f"Vault check error: {exc}")
    result.checks.append(vault_result)

    # --- 7. Port ---
    try:
        port_result = _check_port(
            address=doc.webapi_address if doc else "127.0.0.1",
            port=doc.webapi_port if doc else 8081,
            server_enabled=doc.webapi_server_enabled if doc else False,
        )
    except Exception as exc:
        port_result = CheckResult(code="port", status=CheckStatus.FAIL, message=f"Port check error: {exc}")
    result.checks.append(port_result)

    # --- 8. MCP token ---
    try:
        mcp_result = _check_mcp_token(
            mcp_enabled=doc.mcp_enabled if doc else False,
            mcp_auth_required=doc.mcp_auth_required if doc else True,
            mcp_auth_token=doc.mcp_auth_token if doc else None,
        )
    except Exception as exc:
        mcp_result = CheckResult(code="mcp_token", status=CheckStatus.FAIL, message=f"MCP token check error: {exc}")
    result.checks.append(mcp_result)

    # --- 9. App files ---
    try:
        app_files_result, app_names, files_checked = _check_app_files(
            doc.app_path if doc else None,
            doc.app_suffix if doc else "_apps",
            config_dir,
        )
    except Exception as exc:
        app_files_result = CheckResult(
            code="app_files",
            status=CheckStatus.FAIL,
            message=f"App files check error: {exc}",
        )
        app_names = []
        files_checked = 0

    result.checks.append(app_files_result)
    result.app_names = app_names
    result.files_checked = files_checked

    return result
