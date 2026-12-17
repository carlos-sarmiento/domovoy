"""App-action registry primitives shared by the meta plugin and the MCP server.

Apps opt in to exposing named actions over MCP via
``self.meta.expose_mcp_action(...)``. This module holds:

- ``AppActionRegistration``: the per-action record stored on the ``AppWrapper``.
- ``AppActionError``: raised when invoking an unknown action or when the given
  args fail validation against the action's parameter model.
- ``dataclass_to_json_schema``: a small, dependency-free converter from a
  ``@dataclass`` parameter model to a JSON Schema object, used both to advertise
  an action's parameters (``list_app_actions``) and to validate incoming args
  (``invoke_app_action``).

The security model is opt-in: nothing is exposed unless an app explicitly
registers it. MCP never gets blanket service-call access — see the MCP actions
notes in ``domovoy/core/services/webapi/mcp/tools.py`` and CLAUDE.md.
"""

from __future__ import annotations

import dataclasses
import datetime
import enum
import types
import typing
from typing import Any, Union, get_args, get_origin


class AppActionError(Exception):
    """Raised when an action is unknown or its args fail validation.

    Carries a stable, machine-friendly ``code`` so the MCP layer can surface a
    structured error to the agent without leaking internals.
    """

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# --------------------------------------------------------------------------
# Dataclass -> JSON Schema
# --------------------------------------------------------------------------

_PRIMITIVE_SCHEMAS: dict[type, dict[str, Any]] = {
    str: {"type": "string"},
    bool: {"type": "boolean"},
    int: {"type": "integer"},
    float: {"type": "number"},
    datetime.datetime: {"type": "string", "format": "date-time"},
    datetime.date: {"type": "string", "format": "date"},
    datetime.time: {"type": "string", "format": "time"},
}


def dataclass_to_json_schema(params_type: type) -> dict[str, Any]:
    """Convert a ``@dataclass`` parameter model to a JSON Schema object.

    Supports primitives (str/int/float/bool/datetime/date/time), ``Enum``
    subclasses (as a string ``enum``), ``list[T]``/``dict[str, T]``,
    ``Optional[T]``/``T | None`` (marks the field non-required), and nested
    dataclasses. Fields without a default (and not optional) are ``required``.

    Raises ``TypeError`` if ``params_type`` is not a dataclass.
    """
    if not dataclasses.is_dataclass(params_type):
        msg = f"params must be a dataclass type, got {params_type!r}"
        raise TypeError(msg)

    properties: dict[str, Any] = {}
    required: list[str] = []

    hints = typing.get_type_hints(params_type)
    for f in dataclasses.fields(params_type):
        annotation = hints.get(f.name, f.type)
        prop_schema, is_optional = _annotation_to_schema(annotation)
        properties[f.name] = prop_schema

        has_default = f.default is not dataclasses.MISSING or f.default_factory is not dataclasses.MISSING
        if not has_default and not is_optional:
            required.append(f.name)

    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return schema


def _annotation_to_schema(annotation: Any) -> tuple[dict[str, Any], bool]:  # noqa: ANN401, PLR0911
    """Return ``(schema, is_optional)`` for a single field annotation."""
    origin = get_origin(annotation)

    # Optional or a union that includes None marks the field non-required.
    if origin is Union or origin is types.UnionType:
        args = [a for a in get_args(annotation) if a is not type(None)]
        is_optional = len(args) != len(get_args(annotation))
        if len(args) == 1:
            inner, _ = _annotation_to_schema(args[0])
            return inner, is_optional
        # Multiple non-None members: fall back to a permissive schema.
        return {}, is_optional

    if origin in (list, typing.List):  # noqa: UP006
        (item_type,) = get_args(annotation) or (Any,)
        item_schema, _ = _annotation_to_schema(item_type)
        return {"type": "array", "items": item_schema}, False

    if origin in (dict, typing.Dict):  # noqa: UP006
        args = get_args(annotation)
        value_schema: dict[str, Any] = {}
        if len(args) == 2:
            value_schema, _ = _annotation_to_schema(args[1])
        return {"type": "object", "additionalProperties": value_schema or True}, False

    if isinstance(annotation, type):
        if annotation in _PRIMITIVE_SCHEMAS:
            return dict(_PRIMITIVE_SCHEMAS[annotation]), False
        if issubclass(annotation, enum.Enum):
            return {"type": "string", "enum": [e.value for e in annotation]}, False
        if dataclasses.is_dataclass(annotation):
            return dataclass_to_json_schema(annotation), False

    # Unknown / Any: permissive.
    return {}, False


def build_params_from_dataclass(params_type: type, args: dict[str, Any]) -> Any:  # noqa: ANN401
    """Instantiate ``params_type`` from a raw ``args`` dict with light coercion.

    Rejects unknown keys and missing required fields, and coerces ISO-8601
    strings to ``datetime``/``date``/``time`` and enum values to enum members
    for declared fields. Raises ``AppActionError`` (code ``invalid_params``) on
    any validation failure so the MCP layer returns a structured error rather
    than a 500.
    """
    if not dataclasses.is_dataclass(params_type):
        msg = f"params_type must be a dataclass, got {params_type!r}"
        raise AppActionError(msg, code="invalid_params")

    field_map = {f.name: f for f in dataclasses.fields(params_type)}
    unknown = set(args) - set(field_map)
    if unknown:
        msg = f"unknown parameter(s): {', '.join(sorted(unknown))}"
        raise AppActionError(msg, code="invalid_params")

    hints = typing.get_type_hints(params_type)
    kwargs: dict[str, Any] = {}
    for name, value in args.items():
        annotation = hints.get(name, field_map[name].type)
        try:
            kwargs[name] = _coerce_value(annotation, value)
        except (ValueError, TypeError) as exc:
            msg = f"parameter {name!r} is invalid: {exc}"
            raise AppActionError(msg, code="invalid_params") from exc

    # Missing required fields: let the dataclass constructor decide, but wrap the
    # error so it is structured.
    try:
        return params_type(**kwargs)
    except TypeError as exc:
        msg = f"could not build params: {exc}"
        raise AppActionError(msg, code="invalid_params") from exc


def _coerce_value(annotation: Any, value: Any) -> Any:  # noqa: ANN401, PLR0911
    origin = get_origin(annotation)

    if (origin is Union or origin is types.UnionType) and value is not None:
        args = [a for a in get_args(annotation) if a is not type(None)]
        if len(args) == 1:
            return _coerce_value(args[0], value)
        return value

    if value is None:
        return None

    if isinstance(annotation, type):
        if annotation is datetime.datetime and isinstance(value, str):
            return datetime.datetime.fromisoformat(value)
        if annotation is datetime.date and isinstance(value, str):
            return datetime.date.fromisoformat(value)
        if annotation is datetime.time and isinstance(value, str):
            return datetime.time.fromisoformat(value)
        if issubclass(annotation, enum.Enum):
            return annotation(value)

    return value
