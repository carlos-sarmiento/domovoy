"""Validated overrides for settings exposed by an app."""

from __future__ import annotations

import json
import re
from dataclasses import is_dataclass, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from domovoy.applications import AppConfigBase
    from domovoy.applications.dashboard import AppDashboard, DashboardField

type SettingValue = str | int | bool | list[str]

_ENTITY_ID = re.compile(r"[a-z][a-z0-9_]*\.[a-z0-9_]+")


def validate_value(field: DashboardField, value: object, entities: set[str] | None = None) -> SettingValue:
    match field.kind:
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


class DashboardSettings:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.overrides: dict[str, dict[str, SettingValue]] = (
            json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        )

    def apply(self, app_name: str, config: AppConfigBase, dashboard: AppDashboard | None) -> AppConfigBase:
        if dashboard is None or not is_dataclass(config):
            return config
        saved = self.overrides.get(app_name, {})
        values = {
            field.name: validate_value(field, saved[field.name])
            for field in dashboard.fields
            if field.editable and field.name in saved
        }
        return replace(config, **values) if values else config

    def save(self, app_name: str, changes: dict[str, SettingValue]) -> None:
        updated = {**self.overrides, app_name: changes}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=self.path.parent,
            delete=False,
        ) as temporary:
            temp_path = Path(temporary.name)
            try:
                json.dump(updated, temporary, indent=2)
                temporary.flush()
                temp_path.replace(self.path)
            finally:
                temp_path.unlink(missing_ok=True)
        self.overrides = updated
