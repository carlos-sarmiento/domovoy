"""Actionable, line-precise configuration error diagnostics.

This module wraps the pyserde deserialization layer and PyYAML parser to
produce user-friendly error messages that include:

- File path and YAML line/column for syntax errors (from PyYAML's marks)
- Field path (e.g. ``webapi.mcp.log_buffer_size``) for type/value errors
- Expected type vs received value type
- Unknown keys at every nesting level, with "did you mean?" suggestions
- Missing required fields with the exact field name

Usage::

    from domovoy.core.config_errors import render_config_error, ConfigDiagnosticError

    try:
        load_main_config_from_yaml(text, source)
    except ConfigDiagnosticError as exc:
        print(exc.render())
        sys.exit(2)

The same renderer is available to ``doctor``/``validate`` check #1.
"""

from __future__ import annotations

import dataclasses
import difflib
import re

# ---------------------------------------------------------------------------
# Exception type
# ---------------------------------------------------------------------------


class ConfigDiagnosticError(Exception):
    """A configuration error with structured, user-friendly diagnostic lines.

    :param lines: Human-readable diagnostic lines (without trailing newlines).
    :param source: The config file path or ``"<string>"`` for inline configs.
    """

    def __init__(self, lines: list[str], source: str = "<config>") -> None:
        self.lines = lines
        self.source = source
        super().__init__("\n".join(lines))

    def render(self) -> str:
        """Return the full multi-line diagnostic string."""
        return "\n".join(self.lines)


# ---------------------------------------------------------------------------
# Internal helpers — dataclass field inspection
# ---------------------------------------------------------------------------

# Map from dataclass class name to dotted config path prefix.
# Built lazily from the MainConfig hierarchy.
_CLASS_TO_PATH: dict[str, str] | None = None


def _build_class_to_path(cls: type, prefix: str = "", result: dict[str, str] | None = None) -> dict[str, str]:
    """Recursively walk a dataclass hierarchy and map each class name to its config path."""
    if result is None:
        result = {}
    result[cls.__name__] = prefix
    if not dataclasses.is_dataclass(cls):
        return result
    for f in dataclasses.fields(cls):  # type: ignore[arg-type]
        ftype = f.type
        if isinstance(ftype, str):
            continue
        if getattr(ftype, "__origin__", None) is not None:
            # Generic type (Optional, list, dict, etc.) — skip deep walk
            continue
        if dataclasses.is_dataclass(ftype) and isinstance(ftype, type):
            subprefix = f"{prefix}.{f.name}" if prefix else f.name
            _build_class_to_path(ftype, subprefix, result)
    return result


def _get_class_to_path() -> dict[str, str]:
    global _CLASS_TO_PATH
    if _CLASS_TO_PATH is None:
        from domovoy.core.configuration import MainConfig  # noqa: PLC0415

        _CLASS_TO_PATH = _build_class_to_path(MainConfig)
    return _CLASS_TO_PATH


def _known_fields_for(cls: type) -> list[str]:
    """Return the list of dataclass field names for *cls*."""
    if not dataclasses.is_dataclass(cls):
        return []
    return [f.name for f in dataclasses.fields(cls)]  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# YAML node walker — unknown key detection
# ---------------------------------------------------------------------------


def _collect_unknown_keys(
    yaml_node: object,
    cls: type,
    path_prefix: str = "",
) -> list[tuple[str, int, int, str, list[str]]]:
    """Walk a PyYAML MappingNode tree and collect unknown keys.

    Returns a list of ``(dotted_path, line, column, unknown_key, suggestions)``.
    """
    import yaml  # noqa: PLC0415

    results: list[tuple[str, int, int, str, list[str]]] = []
    if not isinstance(yaml_node, yaml.nodes.MappingNode):
        return results
    if not dataclasses.is_dataclass(cls):
        return results

    known = _known_fields_for(cls)
    # Build a map from field name to its dataclass type (for nested walk)
    nested_cls_by_name: dict[str, type] = {}
    for f in dataclasses.fields(cls):  # type: ignore[arg-type]
        ftype = f.type
        if isinstance(ftype, str):
            continue
        if getattr(ftype, "__origin__", None) is not None:
            continue
        if dataclasses.is_dataclass(ftype) and isinstance(ftype, type):
            nested_cls_by_name[f.name] = ftype

    for key_node, value_node in yaml_node.value:
        if not isinstance(key_node, yaml.nodes.ScalarNode):
            continue
        key_str = key_node.value
        line = key_node.start_mark.line + 1  # YAML marks are 0-indexed
        col = key_node.start_mark.column + 1
        dotted = f"{path_prefix}.{key_str}" if path_prefix else key_str

        if key_str not in known:
            suggestions = difflib.get_close_matches(key_str, known, n=3, cutoff=0.6)
            results.append((dotted, line, col, key_str, suggestions))
        elif key_str in nested_cls_by_name:
            # Recurse into the nested mapping
            sub_prefix = f"{path_prefix}.{key_str}" if path_prefix else key_str
            results.extend(_collect_unknown_keys(value_node, nested_cls_by_name[key_str], sub_prefix))

    return results


# ---------------------------------------------------------------------------
# Serde error message parsers
# ---------------------------------------------------------------------------

_SERDE_TYPE_HINT_RE = re.compile(
    r"Method .+?\.(?P<cls>\w+)\.__init__\(\) parameter "
    r"(?P<field>\w+)=(?P<value>.+?) violates type hint "
    r"(?P<hint>.+?), as (?P<got_type>\w+) .+ not instance of (?P<expected_type>\w+)\.",
    re.DOTALL,
)

_SERDE_MISSING_RE = re.compile(
    r"missing required field '(?P<field>[^']+)' while deserializing (?P<cls>\w+)",
)

_SERDE_LITERAL_RE = re.compile(
    r"Can not deserialize '(?P<value>[^']+)' as (?P<hint>Literal\[.*?\])\.",
    re.DOTALL,
)


def _parse_serde_error(msg: str) -> list[str]:
    """Translate a pyserde SerdeError message into human-readable diagnostic lines.

    :param msg: The ``str(error)`` from pyserde.
    """
    class_to_path = _get_class_to_path()

    # --- type hint violation ---
    m = _SERDE_TYPE_HINT_RE.search(msg)
    if m:
        cls_name = m.group("cls")
        field = m.group("field")
        value = m.group("value").strip("'\"")
        got_type = m.group("got_type")
        expected = m.group("expected_type")
        prefix = class_to_path.get(cls_name, cls_name)
        dotted = f"{prefix}.{field}" if prefix else field
        return [
            f"  field '{dotted}': expected {expected}, got {got_type} {value!r}",
        ]

    # --- missing required field ---
    m = _SERDE_MISSING_RE.search(msg)
    if m:
        field = m.group("field")
        cls_name = m.group("cls")
        prefix = class_to_path.get(cls_name, cls_name)
        dotted = f"{prefix}.{field}" if prefix else field
        return [f"  field '{dotted}': required field is missing"]

    # --- Literal constraint violation ---
    m = _SERDE_LITERAL_RE.search(msg)
    if m:
        value = m.group("value")
        hint = m.group("hint")
        # No field/class context available from this pattern; give a generic message
        return [f"  invalid value {value!r}: must be one of {hint}"]

    # --- Fallback: return the raw message but still omit the traceback ---
    return [f"  {msg}"]


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------


def render_config_yaml_error(exc: Exception, source: str, yaml_text: str) -> ConfigDiagnosticError:
    """Turn a PyYAML ``YAMLError`` into a :class:`ConfigDiagnosticError`.

    Extracts line/column and prints a caret snippet from *yaml_text*.
    """
    lines: list[str] = [f"Configuration error in {source!r}:", "  Invalid YAML syntax:"]

    if hasattr(exc, "problem_mark") and exc.problem_mark is not None:  # type: ignore[union-attr]
        mark = exc.problem_mark  # type: ignore[union-attr]
        line_num = mark.line + 1  # 1-based
        col_num = mark.column + 1  # 1-based
        problem = getattr(exc, "problem", None) or str(exc)
        lines.append(f"  line {line_num}, column {col_num}: {problem}")
        # Print the offending line with a caret
        yaml_lines = yaml_text.splitlines()
        if 0 <= mark.line < len(yaml_lines):
            offending = yaml_lines[mark.line]
            caret = " " * mark.column + "^"
            lines.append(f"    {offending}")
            lines.append(f"    {caret}")
    else:
        lines.append(f"  {exc}")

    return ConfigDiagnosticError(lines, source)


def render_config_serde_error(
    exc: Exception,
    source: str,
    yaml_text: str,
    *,
    cls: type | None = None,
) -> ConfigDiagnosticError:
    """Turn a pyserde ``SerdeError`` (or any deserialization error) into a :class:`ConfigDiagnosticError`.

    Also runs unknown-key detection over the raw YAML AST and emits "did you
    mean?" suggestions.

    :param exc: The original exception.
    :param source: Config file path for display.
    :param yaml_text: Raw YAML text (for AST-based unknown-key scan).
    :param cls: Top-level dataclass to deserialize into (defaults to MainConfig).
    """
    import yaml  # noqa: PLC0415

    if cls is None:
        from domovoy.core.configuration import MainConfig  # noqa: PLC0415

        cls = MainConfig

    lines: list[str] = [f"Configuration error in {source!r}:"]

    # --- Unknown key detection via YAML AST ---
    try:
        node = yaml.compose(yaml_text)
    except yaml.YAMLError:
        node = None

    unknown_key_issues: list[str] = []
    if node is not None:
        for dotted, line, col, _key, suggestions in _collect_unknown_keys(node, cls):
            hint = f" — did you mean {suggestions[0]!r}?" if suggestions else ""
            unknown_key_issues.append(f"  line {line}, column {col}: unknown key '{dotted}'{hint}")

    # --- Type/missing-field diagnostics from serde ---
    serde_issues = _parse_serde_error(str(exc))

    if unknown_key_issues:
        lines.extend(unknown_key_issues)
    if serde_issues:
        lines.extend(serde_issues)

    if not unknown_key_issues and not serde_issues:
        # Nothing structured — include raw message but omit traceback
        lines.append(f"  {exc}")

    return ConfigDiagnosticError(lines, source)


def render_config_validation_error(
    exc: Exception,
    source: str,
) -> ConfigDiagnosticError:
    """Turn a post-deserialization ``ValueError`` (from ``validate()`` methods) into a :class:`ConfigDiagnosticError`.

    This covers errors raised by config class ``validate()`` methods after deserialization succeeds.
    """
    lines = [
        f"Configuration error in {source!r}:",
        f"  {exc}",
    ]
    return ConfigDiagnosticError(lines, source)


def check_unknown_keys(
    yaml_text: str,
    source: str,
    cls: type | None = None,
) -> ConfigDiagnosticError | None:
    """Scan *yaml_text* for keys that are not valid fields of *cls*.

    Returns a :class:`ConfigDiagnosticError` if any unknown keys are found,
    ``None`` otherwise.  This must be called *before* pyserde deserialization
    because pyserde silently ignores unknown keys.

    :param yaml_text: Raw YAML text to scan.
    :param source: Config file path for display in error messages.
    :param cls: Top-level dataclass class (defaults to ``MainConfig``).
    """
    import yaml  # noqa: PLC0415

    if cls is None:
        from domovoy.core.configuration import MainConfig  # noqa: PLC0415

        cls = MainConfig

    try:
        node = yaml.compose(yaml_text)
    except yaml.YAMLError:
        # YAML syntax errors are caught separately by render_config_yaml_error
        return None

    if node is None:
        return None

    issues = _collect_unknown_keys(node, cls)
    if not issues:
        return None

    lines: list[str] = [f"Configuration error in {source!r}:"]
    for dotted, line, col, _key, suggestions in issues:
        hint = f" — did you mean {suggestions[0]!r}?" if suggestions else ""
        lines.append(f"  line {line}, column {col}: unknown key '{dotted}'{hint}")

    return ConfigDiagnosticError(lines, source)
