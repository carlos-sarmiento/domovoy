"""Domovoy config print — effective configuration.

This module handles the 'config' subcommand, which prints the effective
(fully-resolved) configuration with defaults materialized and secrets redacted.
"""

from __future__ import annotations

import json
import sys
from dataclasses import fields, is_dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from domovoy.core.config_errors import (
    ConfigDiagnosticError,
    render_config_serde_error,
    render_config_yaml_error,
)
from domovoy.core.logging import get_logger
from domovoy.core.services.secrets.secret_ref import SecretRef

if TYPE_CHECKING:
    from domovoy.core.configuration import MainConfig

logger = get_logger(__name__)

# Fields that should be redacted (matched case-insensitively)
REDACTED_FIELD_NAMES = {
    "hass_access_token",
    "auth_token",
    "password",
    "api_key",
    "token",
    "bot_token",
    "user_key",
    "api_token",
    "vault_password_file",  # not a secret itself but treated conservatively
    "hmac_secret",  # webhook HMAC secrets
}


def _should_redact_field(field_name: str) -> bool:
    """Check if a field name should be redacted.

    Args:
        field_name: The field name to check (case-insensitive)

    Returns:
        True if the field should be redacted.

    """
    return field_name.lower() in REDACTED_FIELD_NAMES


def _redact_value(key: str, value: object) -> object:
    """Redact a value if it contains sensitive data.

    Args:
        key: The field name/key
        value: The value to potentially redact

    Returns:
        The redacted value or the original value.

    """
    # SecretRef instances are rendered as SecretRef("key") which is safe
    if isinstance(value, SecretRef):
        return value
    # Empty secrets are allowed (e.g., None or empty string)
    if value is None or value == "":
        return value
    # Redact if field name is in the redaction list
    if _should_redact_field(key):
        return "***redacted***"
    return value


def _walk_redact_dict(d: dict[str, Any]) -> dict[str, Any]:
    """Walk a dictionary and redact sensitive values.

    Args:
        d: Dictionary to redact (modified in-place and also returned)

    Returns:
        The redacted dictionary.

    """
    for key, value in d.items():
        if isinstance(value, dict):
            _walk_redact_dict(value)
        elif isinstance(value, list):
            for i, item in enumerate(value):
                if isinstance(item, dict):
                    _walk_redact_dict(item)
                else:
                    value[i] = _redact_value(key, item)
        else:
            d[key] = _redact_value(key, value)
    return d


def _config_to_dict_with_defaults(config: MainConfig) -> dict[str, Any]:
    """Convert a MainConfig instance to a dict, handling defaults properly.

    Args:
        config: The MainConfig instance

    Returns:
        A dictionary representation with all defaults materialized.

    """
    result = _dataclass_to_dict(config)
    if not isinstance(result, dict):
        msg = "Expected dict from dataclass conversion"
        raise TypeError(msg)
    return result


def _dataclass_to_dict(obj: object) -> object:
    """Recursively convert a dataclass to a dict, handling frozen dataclasses.

    Args:
        obj: The object to convert

    Returns:
        A dictionary (for dataclasses) or the original value.

    """
    if is_dataclass(obj) and not isinstance(obj, type):
        result = {}
        for f in fields(obj):
            value = getattr(obj, f.name)
            result[f.name] = _dataclass_to_dict(value)
        return result
    if isinstance(obj, dict):
        return {k: _dataclass_to_dict(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_dataclass_to_dict(item) for item in obj]
    return obj


def run_config_print(
    config_file: str,
    *,
    as_json: bool = False,
) -> int:
    """Load and print the effective configuration.

    Args:
        config_file: Path to the configuration file
        as_json: If True, output as JSON instead of YAML

    Returns:
        Exit code (0 for success, 2 for config error).

    """
    from domovoy.core.configuration import MainConfig  # noqa: PLC0415

    config_path = Path(config_file).resolve()

    # Load the configuration file
    try:
        config_text = config_path.read_text()
    except FileNotFoundError:
        logger.error("Configuration file not found: {path}", path=config_path)
        return 2
    except PermissionError:
        logger.error(
            "Cannot read configuration file (permission denied): {path}",
            path=config_path,
        )
        return 2
    except OSError as exc:
        logger.error("Error reading configuration file: {error}", error=exc)
        return 2

    # Parse YAML
    try:
        import yaml  # noqa: PLC0415

        yaml.safe_load(config_text)
    except Exception as exc:  # Catch all YAML parsing errors
        try:
            raise render_config_yaml_error(exc, str(config_path), config_text) from exc
        except ConfigDiagnosticError as err:
            sys.stderr.write("\n".join(err.lines) + "\n")
            return 2

    # Deserialize to MainConfig
    from serde.compat import SerdeError  # noqa: PLC0415
    from serde.yaml import from_yaml  # noqa: PLC0415

    try:
        config = from_yaml(MainConfig, config_text)
    except (SerdeError, Exception) as exc:
        try:
            raise render_config_serde_error(exc, str(config_path), config_text) from exc
        except ConfigDiagnosticError as err:
            sys.stderr.write("\n".join(err.lines) + "\n")
            return 2

    # Convert to dict and redact
    config_dict = _config_to_dict_with_defaults(config)
    redacted_dict = _walk_redact_dict(config_dict)
    redacted_dict = _serialize_for_json(redacted_dict)

    # Output
    if as_json:
        output = json.dumps(redacted_dict, indent=2)
    else:
        # For YAML, use PyYAML with the redacted dict
        import yaml  # noqa: PLC0415

        output = yaml.dump(redacted_dict, default_flow_style=False, sort_keys=False)

    sys.stdout.write(output)
    return 0


def _serialize_for_json(obj: object) -> object:
    """Convert objects to JSON-serializable forms.

    Args:
        obj: The object to serialize

    Returns:
        A JSON-serializable version of the object.

    """
    if isinstance(obj, SecretRef):
        return repr(obj)
    if isinstance(obj, dict):
        return {k: _serialize_for_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_serialize_for_json(item) for item in obj]
    return obj
