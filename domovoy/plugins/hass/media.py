"""Media player and TTS announce helpers.

Thin sugar over Home Assistant's ``tts.speak``, ``media_player.media_play``,
``media_player.media_pause``, and ``media_player.volume_set`` service calls.
The high-level :meth:`MediaHelper.announce` method orchestrates the full
announce pattern: optional volume change, TTS speech, and optional
snapshot/restore around the announcement.

Usage::

    # Basic TTS announcement
    await self.hass.media.announce(
        entities.media_player.kitchen,
        "Dinner is ready",
    )

    # Announcement with volume control and resume
    await self.hass.media.announce(
        entities.media_player.living_room,
        "Alarm: front door opened",
        tts_engine="tts.google_en_com",
        volume=0.7,
        resume=True,   # snapshot before → restore after
    )

    # Play media
    await self.hass.media.play(
        entities.media_player.kitchen,
        media_id="https://example.com/track.mp3",
        media_type="music",
    )

    # Pause
    await self.hass.media.pause(entities.media_player.kitchen)

    # Set volume (0.0 - 1.0)
    await self.hass.media.set_volume(entities.media_player.kitchen, 0.4)

Integration notes
-----------------
Native HA ``announce`` support (the ``media_player.play_media`` ``announce``
flag) varies by integration.  This helper uses ``tts.speak`` which is the
current HA recommendation for TTS-based announcements — it works with any
media_player entity regardless of whether the integration supports the native
announce flag.

When ``resume=True`` a scene snapshot is taken before the announcement
(capturing volume + media state) and restored afterwards.  This relies on
``scene.create`` / ``scene.turn_on``, so the caveats of that
feature apply: ephemeral scenes do not survive HA restarts, and the restore
fidelity depends on the media player integration.

HA does not expose a native "wait for TTS to finish" API, so ``announce`` does
not attempt to synchronise on TTS completion before restoring state.  If your
integration plays TTS asynchronously you may need to add a ``run_in`` delay
before relying on the restored state.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from domovoy.plugins.hass import HassPlugin
    from domovoy.plugins.hass.types import EntityID

# Default TTS engine used when the caller does not specify one.
DEFAULT_TTS_ENGINE = "tts.cloud_say"


class MediaHelper:
    """High-level media player and TTS helpers for a single app.

    Obtain an instance via ``self.hass.media``; it is created once per
    :class:`~domovoy.plugins.hass.HassPlugin` instance and is always available
    (the underlying plugin raises :exc:`~domovoy.core.errors.DomovoyHassNotEnabledError`
    on every call when HA is not configured).

    Args:
        hass: The :class:`~domovoy.plugins.hass.HassPlugin` of the owning app.

    """

    def __init__(self, hass: HassPlugin) -> None:
        self._hass = hass

    # ------------------------------------------------------------------
    # TTS / announce
    # ------------------------------------------------------------------

    async def announce(
        self,
        targets: EntityID | list[EntityID],
        message: str,
        *,
        tts_engine: str = DEFAULT_TTS_ENGINE,
        volume: float | None = None,
        resume: bool = False,
        language: str | None = None,
        options: dict[str, Any] | None = None,
    ) -> None:
        """Announce *message* on one or more media players via TTS.

        The announcement flow is:

        1. Optionally snapshot the current state (``resume=True``).
        2. Optionally set the volume to *volume*.
        3. Call ``tts.speak`` with ``media_player_entity_id`` = *targets*.
        4. Optionally restore the snapshot (``resume=True``).

        Args:
            targets: One or more :class:`~domovoy.plugins.hass.types.EntityID`
                objects for ``media_player.*`` entities.
            message: The text to speak.
            tts_engine: Full HA service name for the TTS engine, e.g.
                ``"tts.cloud_say"`` (default) or ``"tts.google_en_com"``.
                Must be in ``"domain.service"`` form.
            volume: Volume level (0.0-1.0) to set before the announcement.
                When ``None`` (default) the current volume is left unchanged.
            resume: When ``True``, a scene snapshot is taken before any
                changes and restored after the TTS call.  This attempts to
                restore media state and volume.  See module docstring for
                caveats.
            language: Optional BCP-47 language code forwarded as the TTS
                ``language`` option (e.g. ``"en-US"``).
            options: Optional extra TTS options dict forwarded as-is to
                ``tts.speak`` (merged with ``language`` if both are set).

        Raises:
            DomovoyHassNotEnabledError: When HA is not configured.
            HassApiCommandError: When any underlying service call fails.

        """
        self._hass._require_hass()  # noqa: SLF001  # raises if HA is not enabled

        # Normalise targets to a list so tts.speak receives media_player_entity_id
        # as a list (HA accepts both a string and a list).
        target_list: list[EntityID] = targets if isinstance(targets, list) else [targets]

        # --- 1. Optional snapshot BEFORE any changes ---
        snapshot = None
        if resume:
            snapshot = await self._hass.snapshot(target_list)

        try:
            # --- 2. Optional volume change ---
            if volume is not None:
                await self.set_volume(target_list, volume)

            # --- 3. TTS announcement ---
            await self._speak(target_list, message, tts_engine=tts_engine, language=language, options=options)

        finally:
            # --- 4. Optional restore (always in finally so it runs even on error) ---
            if snapshot is not None:
                await snapshot.restore()

    async def _speak(
        self,
        targets: list[EntityID],
        message: str,
        *,
        tts_engine: str,
        language: str | None,
        options: dict[str, Any] | None,
    ) -> None:
        """Send ``tts.speak`` for *targets* with the given *message*.

        ``tts.speak`` is the current HA API for TTS on media players:

        .. code-block:: yaml

            action: tts.speak
            data:
              entity_id: tts.cloud_say          # the TTS engine
              media_player_entity_id: media_player.kitchen
              message: "Dinner is ready"
              language: en-US                   # optional
              options: {}                       # optional extra options

        The ``entity_id`` field identifies the **TTS engine** entity; the
        ``media_player_entity_id`` field names the **speaker(s)**.
        """
        # Build the tts.speak service data payload
        service_data: dict[str, Any] = {
            "media_player_entity_id": targets if len(targets) > 1 else targets[0],
            "message": message,
        }

        # Merge language and options; language goes inside options dict per HA API
        merged_options: dict[str, Any] = dict(options) if options else {}
        if language is not None:
            merged_options["language"] = language
        if merged_options:
            service_data["options"] = merged_options

        # tts.speak uses the TTS engine entity_id as the service target.
        # The service name is always "tts.speak" regardless of which engine is used;
        # the engine itself is identified by the entity_id argument.
        await self._hass.call_service(
            "tts.speak",
            entity_id=tts_engine,  # type: ignore[arg-type]
            **service_data,  # type: ignore[arg-type]
        )

    # ------------------------------------------------------------------
    # Basic media player controls
    # ------------------------------------------------------------------

    async def play(
        self,
        targets: EntityID | list[EntityID],
        *,
        media_id: str | None = None,
        media_type: str | None = None,
        enqueue: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        """Play media on one or more media players.

        When *media_id* is provided, calls ``media_player.play_media``; when
        omitted, calls ``media_player.media_play`` (resume playback).

        Args:
            targets: Target media player entity or entities.
            media_id: URL or content identifier to play.  When omitted,
                ``media_player.media_play`` (resume) is called instead.
            media_type: Content type string recognised by HA/the integration
                (e.g. ``"music"``, ``"video"``, ``"playlist"``).  Required by
                some integrations when *media_id* is provided.
            enqueue: Queue behaviour — ``"add"``, ``"next"``, ``"play"``, or
                ``"replace"`` (integration-dependent).
            extra: Additional service-data kwargs forwarded to
                ``media_player.play_media`` as-is.

        Raises:
            DomovoyHassNotEnabledError: When HA is not configured.
            HassApiCommandError: When the service call fails.
            ValueError: When *media_id* is provided without *media_type*.

        """
        self._hass._require_hass()  # noqa: SLF001
        target_list: list[EntityID] = targets if isinstance(targets, list) else [targets]

        if media_id is not None:
            if media_type is None:
                msg = "media_type is required when media_id is provided"
                raise ValueError(msg)

            service_data: dict[str, Any] = {
                "media_content_id": media_id,
                "media_content_type": media_type,
            }
            if enqueue is not None:
                service_data["enqueue"] = enqueue
            if extra:
                service_data.update(extra)

            await self._hass.call_service(
                "media_player.play_media",
                entity_id=target_list,  # type: ignore[arg-type]
                **service_data,  # type: ignore[arg-type]
            )
        else:
            # Resume playback
            await self._hass.call_service(
                "media_player.media_play",
                entity_id=target_list,  # type: ignore[arg-type]
            )

    async def pause(self, targets: EntityID | list[EntityID]) -> None:
        """Pause playback on one or more media players.

        Args:
            targets: Target media player entity or entities.

        Raises:
            DomovoyHassNotEnabledError: When HA is not configured.
            HassApiCommandError: When the service call fails.

        """
        self._hass._require_hass()  # noqa: SLF001
        target_list: list[EntityID] = targets if isinstance(targets, list) else [targets]
        await self._hass.call_service(
            "media_player.media_pause",
            entity_id=target_list,  # type: ignore[arg-type]
        )

    async def set_volume(self, targets: EntityID | list[EntityID], volume: float) -> None:
        """Set the volume level on one or more media players.

        Args:
            targets: Target media player entity or entities.
            volume: Volume level in the range 0.0 (muted) to 1.0 (maximum).
                Values outside this range are accepted by HA but may be
                clamped by the underlying integration.

        Raises:
            DomovoyHassNotEnabledError: When HA is not configured.
            HassApiCommandError: When the service call fails.

        """
        self._hass._require_hass()  # noqa: SLF001
        target_list: list[EntityID] = targets if isinstance(targets, list) else [targets]
        await self._hass.call_service(
            "media_player.volume_set",
            entity_id=target_list,  # type: ignore[arg-type]
            volume_level=volume,  # type: ignore[arg-type]
        )
