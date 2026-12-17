"""Fast, offline pre-flight validation.

``domovoy validate`` is the network-free subset of ``doctor``: it answers
"will my config and app files load?" in well under a second, without connecting
to Home Assistant or starting the web server. It is meant to run from a git
pre-commit hook or CI.

Checks performed:

1. **Config deserialization** — via the config diagnostics renderer
   (:mod:`domovoy.core.config_errors`), so config problems get the exact same
   line/field-precise messages as ``domovoy run``.
2. **App-file syntax / import** — every ``*{app_suffix}.py`` under ``app_path``
   (or the explicit ``paths``) is imported in *collect-only* mode
   (:mod:`domovoy.core.collect`). Syntax errors and import-time failures
   (including HA-dependent code) are reported as findings, never crash the
   validator.
3. **Collect-only registration** — captures every ``register_app`` call without
   an engine.
4. **Duplicate app names** — across all files.
5. **Config dataclass instantiation** — each registration's ``config`` must be
   an ``AppConfigBase`` instance (catches ``register_app(config=...)`` passing
   the wrong type or a missing required field surfacing as a construction
   failure at import time, reported as an import error).
6. **Suffix-mismatch warnings** — ``register_app`` calls made from files that do
   not end in ``{app_suffix}.py``.

The result is a list of :class:`Finding` objects with a machine-readable
``to_dict`` for ``--json`` output. Validation runs entirely offline: the main
config is *not* installed globally (``set_main_config`` is never called), so
``validate`` is side-effect-free and can run in-process repeatedly.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from domovoy.core.config_errors import ConfigDiagnosticError


class Severity(StrEnum):
    """Finding severity. ``ERROR`` makes ``validate`` exit non-zero; ``WARNING`` does not."""

    ERROR = "error"
    WARNING = "warning"


@dataclass
class Finding:
    """A single validation finding.

    :param severity: ``error`` (fails validation) or ``warning`` (informational).
    :param code: Stable machine-readable code (e.g. ``config``, ``import``,
        ``duplicate_app_name``, ``config_type``, ``suffix_mismatch``).
    :param message: Human-readable description.
    :param path: File the finding relates to, if any.
    :param app_name: App name the finding relates to, if any.
    :param line: 1-based line number, if known.
    """

    severity: Severity
    code: str
    message: str
    path: str | None = None
    app_name: str | None = None
    line: int | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["severity"] = self.severity.value
        return d


@dataclass
class ValidationResult:
    """Aggregate result of a ``validate`` run."""

    findings: list[Finding] = field(default_factory=list)
    #: App names successfully collected (informational; shown in text output).
    app_names: list[str] = field(default_factory=list)
    files_checked: int = 0

    @property
    def has_errors(self) -> bool:
        return any(f.severity is Severity.ERROR for f in self.findings)

    @property
    def errors(self) -> list[Finding]:
        return [f for f in self.findings if f.severity is Severity.ERROR]

    @property
    def warnings(self) -> list[Finding]:
        return [f for f in self.findings if f.severity is Severity.WARNING]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": not self.has_errors,
            "files_checked": self.files_checked,
            "app_names": self.app_names,
            "findings": [f.to_dict() for f in self.findings],
        }


# ---------------------------------------------------------------------------
# Config parsing (offline, no set_main_config)
# ---------------------------------------------------------------------------


@dataclass
class _ParsedConfig:
    """Result of the offline config parse used by validate."""

    app_path: str | None = None
    app_suffix: str = "_apps"
    findings: list[Finding] = field(default_factory=list)
    ok: bool = False


def _parse_config_offline(config_text: str, source: str) -> _ParsedConfig:
    """Parse config through the config diagnostics renderer without installing it globally.

    Returns the ``app_path`` / ``app_suffix`` needed to locate app files, plus
    any config findings. Never calls ``set_main_config`` (validate is
    side-effect-free and re-runnable).
    """
    import yaml  # noqa: PLC0415
    from serde.yaml import from_yaml  # noqa: PLC0415

    from domovoy.core.config_errors import (  # noqa: PLC0415
        check_unknown_keys,
        render_config_serde_error,
        render_config_yaml_error,
    )
    from domovoy.core.configuration import MainConfig, _get_cached_timezone  # noqa: PLC0415

    result = _ParsedConfig()

    # --- YAML syntax ---
    try:
        yaml.safe_load(config_text)
    except yaml.YAMLError as exc:
        diag = render_config_yaml_error(exc, source, config_text)
        result.findings.append(_finding_from_diag(diag, source))
        return result

    # --- Unknown keys ---
    unknown = check_unknown_keys(config_text, source, MainConfig)
    if unknown is not None:
        result.findings.append(_finding_from_diag(unknown, source))
        return result

    # --- Deserialization ---
    try:
        main_config = from_yaml(MainConfig, config_text)
    except Exception as exc:
        diag = render_config_serde_error(exc, source, config_text)
        result.findings.append(_finding_from_diag(diag, source))
        return result

    if isinstance(main_config, list) and len(main_config) == 1:
        main_config = main_config[0]
    if not isinstance(main_config, MainConfig):
        result.findings.append(
            Finding(
                severity=Severity.ERROR,
                code="config",
                message=(
                    f"Configuration file at {source!r} is not valid: expected a single "
                    f"MainConfig document, got {type(main_config).__name__!r}"
                ),
                path=source,
            ),
        )
        return result

    result.app_path = main_config.app_path
    result.app_suffix = main_config.app_suffix

    # --- Timezone (fail-fast parity with the engine) ---
    try:
        _get_cached_timezone(main_config.timezone)
    except Exception as exc:
        result.findings.append(
            Finding(
                severity=Severity.ERROR,
                code="config",
                message=f"Invalid timezone {main_config.timezone!r}: {exc}",
                path=source,
            ),
        )
        return result

    result.ok = True
    return result


def _finding_from_diag(diag: ConfigDiagnosticError, source: str) -> Finding:
    """Turn a :class:`ConfigDiagnosticError` into a single config Finding.

    A ``line N`` prefix in any diagnostic line is parsed out into the structured
    ``line`` field for the JSON shape.
    """
    line = _first_line_number(diag.lines)
    return Finding(
        severity=Severity.ERROR,
        code="config",
        message=diag.render(),
        path=source,
        line=line,
    )


def _first_line_number(lines: list[str]) -> int | None:
    import re  # noqa: PLC0415

    for entry in lines:
        m = re.search(r"line (\d+)", entry)
        if m:
            return int(m.group(1))
    return None


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def validate(
    config_path: str | None,
    extra_paths: list[str] | None = None,
) -> ValidationResult:
    """Run the offline pre-flight and return a :class:`ValidationResult`.

    :param config_path: Path to ``config.yml``. When ``None``, the config check
        is skipped and ``extra_paths`` must supply the app files to validate
        (used for validating a scratch directory without a config).
    :param extra_paths: Optional explicit files/directories to validate. When
        provided, these are validated in addition to the config's ``app_path``.
    """
    from domovoy.core.collect import collect_registrations  # noqa: PLC0415

    result = ValidationResult()
    app_suffix = "_apps"
    paths_to_scan: list[str] = []

    # --- Config parse ---
    if config_path is not None:
        cfg_path = Path(config_path)
        try:
            config_text = cfg_path.read_text()
        except OSError as exc:
            result.findings.append(
                Finding(
                    severity=Severity.ERROR,
                    code="config",
                    message=f"Cannot read configuration file {config_path!r}: {exc}",
                    path=config_path,
                ),
            )
            return result

        parsed = _parse_config_offline(config_text, str(cfg_path))
        result.findings.extend(parsed.findings)
        app_suffix = parsed.app_suffix
        if parsed.app_path:
            # Resolve app_path relative to the config file's directory when it is
            # not absolute, matching how the engine loads it from the same CWD.
            app_path = Path(parsed.app_path)
            if not app_path.is_absolute():
                app_path = (cfg_path.parent / app_path).resolve()
            if app_path.exists():
                paths_to_scan.append(str(app_path))
            else:
                result.findings.append(
                    Finding(
                        severity=Severity.ERROR,
                        code="app_path",
                        message=f"app_path {str(app_path)!r} does not exist",
                        path=str(app_path),
                    ),
                )

    if extra_paths:
        paths_to_scan.extend(extra_paths)

    if not paths_to_scan:
        # Nothing to import — either config was unreadable/invalid (already a
        # finding) or the caller gave neither config nor paths.
        if config_path is None and not extra_paths:
            result.findings.append(
                Finding(
                    severity=Severity.ERROR,
                    code="usage",
                    message="Nothing to validate: provide a config file (-c) or one or more paths",
                ),
            )
        return result

    # --- Collect-only import of app files ---
    collected = collect_registrations(paths_to_scan, app_suffix=app_suffix)

    from domovoy.core.collect import iter_app_files  # noqa: PLC0415

    result.files_checked = len(iter_app_files(paths_to_scan, app_suffix))

    # Import errors (syntax, missing deps, HA-dependent import failures, config
    # construction failures at module level).
    for file_path, exc in collected.import_errors.items():
        result.findings.append(
            Finding(
                severity=Severity.ERROR,
                code="import",
                message=f"{type(exc).__name__}: {exc}",
                path=file_path,
                line=_syntax_error_line(exc),
            ),
        )

    # Suffix mismatches (register_app called from a non-suffixed file).
    for app in collected.suffix_mismatches:
        result.findings.append(
            Finding(
                severity=Severity.WARNING,
                code="suffix_mismatch",
                message=(
                    f"App {app.app_name!r} is registered from {app.app_file_path!r}, "
                    f"which does not end in {app_suffix}.py; the engine would skip it"
                ),
                path=app.app_file_path,
                app_name=app.app_name,
            ),
        )

    # --- Duplicate app names ---
    seen: dict[str, str] = {}
    for app in collected.apps:
        if app.app_name in seen:
            result.findings.append(
                Finding(
                    severity=Severity.ERROR,
                    code="duplicate_app_name",
                    message=(
                        f"Duplicate app name {app.app_name!r}: registered in both "
                        f"{seen[app.app_name]!r} and {app.app_file_path!r}"
                    ),
                    path=app.app_file_path,
                    app_name=app.app_name,
                ),
            )
        else:
            seen[app.app_name] = app.app_file_path

    # --- Config dataclass instantiation / type check ---
    from domovoy.applications import AppConfigBase  # noqa: PLC0415

    for app in collected.apps:
        if app.config is not None and not isinstance(app.config, AppConfigBase):
            result.findings.append(
                Finding(
                    severity=Severity.ERROR,
                    code="config_type",
                    message=(
                        f"App {app.app_name!r}: config must be an AppConfigBase instance, "
                        f"got {type(app.config).__name__!r}"
                    ),
                    path=app.app_file_path,
                    app_name=app.app_name,
                ),
            )

    result.app_names = sorted(seen.keys())
    return result


def _syntax_error_line(exc: BaseException) -> int | None:
    if isinstance(exc, SyntaxError):
        return exc.lineno
    return None
