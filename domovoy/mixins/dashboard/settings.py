"""Discover declared settings and apply durable, validated overrides."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, fields, is_dataclass, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Literal, cast

from .declarations import DashboardConfig, parse_cron, validate_weekly_setpoints

if TYPE_CHECKING:
    from collections.abc import Iterator

    from domovoy.applications import AppConfigBase

    from .declarations import WeeklySetpoint

type SettingValue = str | int | bool | list[str] | list[WeeklySetpoint]
type SettingKind = Literal["text", "integer", "boolean", "entity", "entities", "cron", "weekly_setpoints"]

_ENTITY_ID = re.compile(r"[a-z][a-z0-9_]*\.[a-z0-9_]+")
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class SettingGroup:
    key: str
    label: str


@dataclass(frozen=True)
class Setting:
    name: str
    label: str
    kind: SettingKind
    value: SettingValue
    domains: tuple[str, ...]
    minimum: int | None
    maximum: int | None
    editable: bool
    path: tuple[str | int, ...]
    group: SettingGroup | None
    setpoint_entities: tuple[str, ...] | None = None


def discover_settings(
    config: object,
    path: tuple[str | int, ...] = (),
    prefix: str = "",
    group: SettingGroup | None = None,
) -> Iterator[Setting]:
    if not is_dataclass(config) or isinstance(config, type):
        return
    for field in fields(config):
        value = getattr(config, field.name)
        field_path = (*path, field.name)
        name = ".".join(str(part) for part in field_path)
        options = field.metadata.get("dashboard")
        label = (options.label if isinstance(options, DashboardConfig) else None) or field.name.replace(
            "_",
            " ",
        ).capitalize()
        if is_dataclass(value):
            if group is None:
                yield from discover_settings(value, field_path, group=SettingGroup(name, label))
            else:
                yield from discover_settings(value, field_path, f"{prefix}{label} · ", group)
        elif isinstance(value, (list, tuple)) and value and all(is_dataclass(item) for item in value):
            for index, item in enumerate(value):
                item_label = f"{label} {index + 1}"
                if group is None:
                    yield from discover_settings(
                        item,
                        (*field_path, index),
                        group=SettingGroup(f"{name}.{index}", item_label),
                    )
                else:
                    yield from discover_settings(item, (*field_path, index), f"{prefix}{item_label} · ", group)
        elif isinstance(options, DashboardConfig):
            kind: SettingKind
            setpoint_entities = None
            if options.setpoint_entities_from:
                collection, attribute = options.setpoint_entities_from
                setpoint_entities = tuple(
                    dict.fromkeys(
                        entity
                        for item in getattr(config, collection)
                        if isinstance(entity := getattr(item, attribute), str)
                    ),
                )
            if options.weekly_setpoints and isinstance(value, list):
                kind = "weekly_setpoints"
            elif isinstance(value, bool):
                kind = "boolean"
            elif isinstance(value, int):
                kind = "integer"
            elif options.cron and isinstance(value, str):
                kind = "cron"
            elif isinstance(value, str):
                kind = "entity" if options.domains else "text"
            elif isinstance(value, (list, tuple)) and options.domains and all(isinstance(item, str) for item in value):
                kind = "entities"
                value = list(value)
            else:
                continue
            yield Setting(
                name,
                f"{prefix}{label}",
                kind,
                value,
                options.domains,
                options.minimum,
                options.maximum,
                options.editable,
                field_path,
                group,
                setpoint_entities,
            )


def validate_value(field: Setting, value: object, entities: set[str] | None = None) -> SettingValue:
    match field.kind:
        case "weekly_setpoints":
            return validate_weekly_setpoints(
                value,
                set(field.setpoint_entities) if field.setpoint_entities is not None else None,
            )
        case "cron" if isinstance(value, str):
            parse_cron(value)
            return value
        case "text":
            if isinstance(value, str):
                return value
        case "integer":
            if (
                isinstance(value, int)
                and not isinstance(value, bool)
                and (field.minimum is None or value >= field.minimum)
                and (field.maximum is None or value <= field.maximum)
            ):
                return value
        case "boolean":
            if isinstance(value, bool):
                return value
        case "entity" | "entities":
            values = value if field.kind == "entities" else [value]
            if (
                isinstance(values, list)
                and all(
                    isinstance(item, str)
                    and _ENTITY_ID.fullmatch(item)
                    and item.split(".")[0] in field.domains
                    and (entities is None or item in entities)
                    for item in values
                )
                and len(set(values)) == len(values)
            ):
                return cast("str", values[0]) if field.kind == "entity" else cast("list[str]", values)
    msg = f"Invalid value for {field.label}"
    raise ValueError(msg)


def replace_at(config: object, path: tuple[str | int, ...], value: SettingValue) -> object:
    if not path:
        return tuple(value) if isinstance(config, tuple) and isinstance(value, list) else value
    key, *rest = path
    if isinstance(key, int) and isinstance(config, (tuple, list)):
        items = list(config)
        items[key] = replace_at(items[key], tuple(rest), value)
        return tuple(items) if isinstance(config, tuple) else items
    if isinstance(key, str) and is_dataclass(config) and not isinstance(config, type):
        return replace(config, **{key: replace_at(getattr(config, key), tuple(rest), value)})
    msg = "Invalid dashboard setting path"
    raise ValueError(msg)


class DashboardSettings:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.overrides: dict[str, dict[str, SettingValue]] = {}
        self.staged: dict[str, dict[str, SettingValue]] = {}
        try:
            stored = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(stored, dict) or not all(isinstance(entry, dict) for entry in stored.values()):
                msg = "Expected an object of per-app settings"
                raise ValueError(msg)  # noqa: TRY301
            self.overrides = stored
        except FileNotFoundError:
            pass
        except OSError, ValueError:
            _LOG.warning("Could not read dashboard overrides from %s; using app defaults", path, exc_info=True)

    def compatible_overrides(self, app_name: str, config: AppConfigBase) -> dict[str, SettingValue]:
        saved = self.overrides.get(app_name, {})
        result = {}
        for setting in discover_settings(config):
            if setting.editable and setting.name in saved:
                try:
                    result[setting.name] = validate_value(setting, saved[setting.name])
                except ValueError:
                    _LOG.warning("Ignoring incompatible dashboard override %s.%s", app_name, setting.name)
        return result

    def apply(self, app_name: str, config: AppConfigBase, *, strict: bool = False) -> AppConfigBase:
        staged = app_name in self.staged
        saved = self.staged.get(app_name, self.overrides.get(app_name, {}))
        if not saved:
            return config
        result = config
        for field in discover_settings(config):
            if not field.editable or field.name not in saved:
                continue
            try:
                value = validate_value(field, saved[field.name])
                result = cast("AppConfigBase", replace_at(result, field.path, value))
            except TypeError, ValueError:
                if strict or staged:
                    raise
                _LOG.warning("Ignoring incompatible dashboard override %s.%s", app_name, field.name, exc_info=True)
        return result

    def save(self, app_name: str, changes: dict[str, SettingValue]) -> None:
        updated = {**self.overrides, app_name: changes}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, delete=False) as temporary:
            temp_path = Path(temporary.name)
        try:
            temp_path.write_text(json.dumps(updated, indent=2), encoding="utf-8")
            temp_path.replace(self.path)
        finally:
            temp_path.unlink(missing_ok=True)
        self.overrides = updated
