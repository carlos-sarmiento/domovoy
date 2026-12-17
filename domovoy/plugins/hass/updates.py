"""Supervisor / add-on and update awareness helpers.

Two lightweight helpers exposed on HassPlugin:

- ``hass.updates``   — read pending HA / add-on updates from the state cache.
- ``hass.supervisor`` — restart add-ons through the Supervisor API (HAOS /
  Supervised only); degrades gracefully on Core installs.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from domovoy.core.errors import DomovoyHassNotEnabledError
from domovoy.core.logging import get_logger

if TYPE_CHECKING:
    from domovoy.plugins.hass.core import HassCore

_log = get_logger(__name__)


# ---------------------------------------------------------------------------
# UpdateInfo dataclass
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UpdateInfo:
    """Typed representation of a single ``update.*`` entity.

    All fields map directly to attributes of a Home Assistant update entity.

    Attributes:
        entity_id:           The full HA entity id, e.g. ``update.home_assistant_core``.
        title:               Human-readable name of the software (e.g. ``"Home Assistant Core"``).
        installed_version:   Currently running version string; may be ``None`` if unknown.
        latest_version:      Available update version string; may be ``None`` if unknown.

    """

    entity_id: str
    title: str
    installed_version: str | None
    latest_version: str | None


# ---------------------------------------------------------------------------
# UpdatesHelper
# ---------------------------------------------------------------------------


class UpdatesHelper:
    """Reads ``update.*`` entities from the HassCore state cache.

    Never hits the network — all data comes from the locally cached state.
    """

    def __init__(self, hass_core: HassCore | None) -> None:
        self.__hass_core = hass_core

    def _require_hass(self) -> HassCore:
        if self.__hass_core is None:
            raise DomovoyHassNotEnabledError
        return self.__hass_core

    def all(self) -> list[UpdateInfo]:
        """Return typed info for every ``update.*`` entity in the cache.

        Raises:
            DomovoyHassNotEnabledError: When HA is not configured.

        """
        hass_core = self._require_hass()
        results: list[UpdateInfo] = []
        for entity_state in hass_core.get_all_entities():
            eid = str(entity_state.entity_id)
            if not eid.startswith("update."):
                continue
            attrs: dict[str, Any] = dict(entity_state.attributes)
            installed = attrs.get("installed_version")
            latest = attrs.get("latest_version")
            title = str(attrs.get("title") or eid)
            results.append(
                UpdateInfo(
                    entity_id=eid,
                    title=title,
                    installed_version=str(installed) if installed is not None else None,
                    latest_version=str(latest) if latest is not None else None,
                ),
            )
        return results

    def pending(self) -> list[UpdateInfo]:
        """Return update entities that have an available update.

        An entity is considered to have a pending update when:

        - The HA entity state is ``"on"`` (the canonical HA update entity
          semantics for "update available"), **or**
        - ``installed_version`` and ``latest_version`` are both non-``None``
          and differ.

        Raises:
            DomovoyHassNotEnabledError: When HA is not configured.

        """
        hass_core = self._require_hass()
        results: list[UpdateInfo] = []
        for entity_state in hass_core.get_all_entities():
            eid = str(entity_state.entity_id)
            if not eid.startswith("update."):
                continue
            attrs: dict[str, Any] = dict(entity_state.attributes)
            installed = attrs.get("installed_version")
            latest = attrs.get("latest_version")
            title = str(attrs.get("title") or eid)
            installed_str = str(installed) if installed is not None else None
            latest_str = str(latest) if latest is not None else None

            state_str = str(entity_state.state).lower()

            # Primary signal: entity state is "on" (update entity semantics)
            # Secondary: versions present and differ
            has_update = state_str == "on" or (
                installed_str is not None and latest_str is not None and installed_str != latest_str
            )
            if has_update:
                results.append(
                    UpdateInfo(
                        entity_id=eid,
                        title=title,
                        installed_version=installed_str,
                        latest_version=latest_str,
                    ),
                )
        return results


# ---------------------------------------------------------------------------
# SupervisorNotAvailableError
# ---------------------------------------------------------------------------


class HassSupervisorNotAvailableError(Exception):
    """Raised when a Supervisor API call is attempted on a non-supervised install.

    Home Assistant Supervisor APIs (``hassio.*`` services) are only available on
    HAOS and Supervised installations.  Core / Container installs do not include
    the Supervisor; calling Supervisor helpers on such installs raises this error
    so callers can gracefully handle the absence.
    """

    def __init__(self, operation: str = "supervisor operation") -> None:
        super().__init__(
            f"HA Supervisor is not available ({operation}). "
            "Supervisor APIs are only available on HAOS and Supervised installs.",
        )
        self.operation = operation


# ---------------------------------------------------------------------------
# SupervisorHelper
# ---------------------------------------------------------------------------

_SUPERVISOR_SERVICE_DOMAIN = "hassio"
_RESTART_SERVICE = "addon_restart"
_SUPERVISOR_ENTITY_PREFIX = "update.home_assistant_supervisor"


class SupervisorHelper:
    """Helpers for the Home Assistant Supervisor (HAOS / Supervised installs).

    All methods check whether the Supervisor is present by probing for any
    ``update.home_assistant_supervisor*`` entity or attempting the service call
    and catching structured errors.  On Core / Container installs the helpers
    raise :exc:`HassSupervisorNotAvailableError` rather than producing an
    opaque error.
    """

    def __init__(self, hass_core: HassCore | None) -> None:
        self.__hass_core = hass_core

    def _require_hass(self) -> HassCore:
        if self.__hass_core is None:
            raise DomovoyHassNotEnabledError
        return self.__hass_core

    def is_available(self) -> bool:
        """Return ``True`` if the Supervisor appears to be present.

        Checks for any ``update.home_assistant_supervisor*`` entity in the cache.
        A ``False`` result is a best-effort signal — the Supervisor may still be
        present if the update entity has not yet loaded.  Use this to branch
        before calling :meth:`restart_addon` rather than catching the error.

        Raises:
            DomovoyHassNotEnabledError: When HA is not configured.

        """
        hass_core = self._require_hass()
        return any(str(es.entity_id).startswith(_SUPERVISOR_ENTITY_PREFIX) for es in hass_core.get_all_entities())

    async def restart_addon(self, addon_slug: str) -> None:
        """Restart a Supervisor add-on by its slug (e.g. ``"core_zigbee2mqtt"``).

        Calls ``hassio.addon_restart`` on the HA WebSocket API.  Requires an
        HAOS or Supervised installation.

        Args:
            addon_slug: The add-on slug as shown in the Supervisor UI, e.g.
                ``"core_zigbee2mqtt"`` or ``"a0d7b954_homeassistant"`` for
                community add-ons.

        Raises:
            DomovoyHassNotEnabledError: When HA is not configured.
            HassSupervisorNotAvailableError: When the Supervisor is not present
                (Core / Container installs).  The check is best-effort based on
                the state cache; you may also receive this error when the
                ``hassio`` service domain is absent in the HA response.

        """
        from domovoy.plugins.hass.exceptions import HassApiCommandError  # noqa: PLC0415

        hass_core = self._require_hass()

        # Best-effort pre-check: warn but do not refuse if cache is empty or
        # the supervisor entity hasn't populated yet.
        if not self.is_available():
            _log.warning(
                "restart_addon called but no Supervisor update entity found in cache. "
                "The Supervisor may be unavailable on this install type. "
                "Attempting service call anyway.",
            )

        try:
            await hass_core.call_service(
                domain=_SUPERVISOR_SERVICE_DOMAIN,
                service=_RESTART_SERVICE,
                service_data={"addon": addon_slug},
            )
        except HassApiCommandError as exc:
            # HA returns error code 12 ("Action not found") or similar when
            # the hassio integration is absent.  Map these to the descriptive
            # supervisor error so callers get a clear signal.
            msg = str(exc.message).lower()
            if any(kw in msg for kw in ("unknown", "not found", "not supported", "service not found")):
                operation = f"restart_addon({addon_slug!r})"
                raise HassSupervisorNotAvailableError(operation) from exc
            raise
