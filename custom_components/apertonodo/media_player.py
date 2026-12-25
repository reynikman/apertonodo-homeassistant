"""Optional wrapper MediaPlayerEntity exposing native queue controls over target players."""

from __future__ import annotations

from typing import Any

from homeassistant.components.media_player import (
    ATTR_MEDIA_ALBUM_NAME,
    ATTR_MEDIA_ARTIST,
    ATTR_MEDIA_CONTENT_ID,
    ATTR_MEDIA_CONTENT_TYPE,
    ATTR_MEDIA_DURATION,
    ATTR_MEDIA_POSITION,
    ATTR_MEDIA_POSITION_UPDATED_AT,
    ATTR_MEDIA_SEEK_POSITION,
    ATTR_MEDIA_TITLE,
    ATTR_MEDIA_VOLUME_LEVEL,
    ATTR_MEDIA_VOLUME_MUTED,
    SERVICE_PLAY_MEDIA,
    BrowseMedia,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    RepeatMode,
)
from homeassistant.components.media_player import DOMAIN as MEDIA_PLAYER_DOMAIN
from homeassistant.components.media_source import async_browse_media as ms_browse_media
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_SUPPORTED_FEATURES,
    EVENT_STATE_CHANGED,
    SERVICE_MEDIA_PAUSE,
    SERVICE_MEDIA_PLAY,
    SERVICE_MEDIA_PLAY_PAUSE,
    SERVICE_MEDIA_STOP,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    SERVICE_VOLUME_MUTE,
    SERVICE_VOLUME_SET,
)
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import slugify

from .acl import ensure_entry_access
from .const import CONF_WRAPPED_PLAYERS, DOMAIN, REPEAT_ALL, REPEAT_OFF, REPEAT_ONE, SIGNAL_QUEUE_UPDATED
from .seek import get_pulsar_status, supports_seek
from .services import async_play_media_source_identifier

_DELEGATED_FEATURES = (
    MediaPlayerEntityFeature.PAUSE
    | MediaPlayerEntityFeature.PLAY
    | MediaPlayerEntityFeature.STOP
    | MediaPlayerEntityFeature.VOLUME_SET
    | MediaPlayerEntityFeature.VOLUME_MUTE
    | MediaPlayerEntityFeature.VOLUME_STEP
    | MediaPlayerEntityFeature.SEEK
    | MediaPlayerEntityFeature.TURN_ON
    | MediaPlayerEntityFeature.TURN_OFF
)

_WRAPPER_OWN_FEATURES = (
    MediaPlayerEntityFeature.PLAY_MEDIA
    | MediaPlayerEntityFeature.BROWSE_MEDIA
    | MediaPlayerEntityFeature.NEXT_TRACK
    | MediaPlayerEntityFeature.PREVIOUS_TRACK
    | MediaPlayerEntityFeature.SHUFFLE_SET
    | MediaPlayerEntityFeature.REPEAT_SET
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create optional wrapper media_player entities for explicitly selected targets."""
    raw_targets = entry.options.get(CONF_WRAPPED_PLAYERS) or []
    ent_reg = er.async_get(hass)
    entities: list[ApertonodoWrapperMediaPlayer] = []
    seen: set[str] = set()

    for target in raw_targets:
        tid = str(target).strip()
        if not tid or tid in seen or not tid.startswith(f"{MEDIA_PLAYER_DOMAIN}."):
            continue
        reg_entry = ent_reg.async_get(tid)
        # Never wrap another Apertonodo wrapper entity (prevents cycles/self-references).
        if reg_entry is not None and reg_entry.platform == DOMAIN:
            continue
        seen.add(tid)
        entities.append(ApertonodoWrapperMediaPlayer(hass, entry, tid))

    if entities:
        async_add_entities(entities)


class ApertonodoWrapperMediaPlayer(MediaPlayerEntity):
    """Queue-aware wrapper over a concrete HA media_player entity."""

    _attr_should_poll = False

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        target_entity_id: str,
    ) -> None:
        self.hass = hass
        self._entry = entry
        self._target_entity_id = target_entity_id
        short_slug = slugify(target_entity_id.removeprefix(f"{MEDIA_PLAYER_DOMAIN}."))
        self._attr_unique_id = f"{entry.entry_id}_wrap_{short_slug}"
        target_state = hass.states.get(target_entity_id)
        friendly = target_state.name if target_state is not None else short_slug
        self._attr_name = f"Apertonodo {friendly}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=f"Apertonodo ({entry.entry_id[:6]})",
            manufacturer="Apertonodo",
            model="Apertonodo Server",
        )

    @property
    def target_entity_id(self) -> str:
        """Underlying target media_player entity_id."""
        return self._target_entity_id

    def _target_state(self) -> State | None:
        return self.hass.states.get(self._target_entity_id)

    def _active_queue(self) -> Any:
        runtime = getattr(self._entry, "runtime_data", None)
        if runtime is None:
            return None
        queue = runtime.queue_manager.get_queue(self._target_entity_id)
        if queue is not None and queue.active and queue.entry_id == self._entry.entry_id:
            return queue
        return None

    def _foreign_queue_active(self) -> bool:
        """Return True if another Apertonodo account currently owns playback on this device."""
        runtime = getattr(self._entry, "runtime_data", None)
        if runtime is None:
            return False
        queue = runtime.queue_manager.get_queue(self._target_entity_id)
        return bool(queue is not None and queue.active and queue.entry_id != self._entry.entry_id)

    async def async_added_to_hass(self) -> None:
        """Mirror state changes from target player and QueueManager."""

        @callback
        def _on_target_state(event: Event) -> None:
            if event.data.get("entity_id") == self._target_entity_id:
                self.async_write_ha_state()

        @callback
        def _on_queue_update(target_id: str) -> None:
            if target_id == self._target_entity_id:
                self.async_write_ha_state()

        self.async_on_remove(self.hass.bus.async_listen(EVENT_STATE_CHANGED, _on_target_state))
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_QUEUE_UPDATED, _on_queue_update))

    @property
    def available(self) -> bool:
        """Mirror availability of the target player."""
        st = self._target_state()
        return st is not None and st.state not in ("unavailable", "unknown")

    @property
    def state(self) -> MediaPlayerState | None:
        """Mirror target player state."""
        st = self._target_state()
        if st is None:
            return None
        try:
            return MediaPlayerState(st.state)
        except ValueError:
            return MediaPlayerState.IDLE

    @property
    def supported_features(self) -> MediaPlayerEntityFeature:
        """Expose only features actually supported by target + Apertonodo queue features."""
        st = self._target_state()
        target_feats = (
            MediaPlayerEntityFeature(int(st.attributes.get(ATTR_SUPPORTED_FEATURES) or 0))
            if st is not None
            else MediaPlayerEntityFeature(0)
        )
        feats = (target_feats & _DELEGATED_FEATURES) | _WRAPPER_OWN_FEATURES
        if self.hass is not None and supports_seek(self.hass, self._target_entity_id):
            feats |= MediaPlayerEntityFeature.SEEK
        return feats

    @property
    def volume_level(self) -> float | None:
        st = self._target_state()
        return st.attributes.get(ATTR_MEDIA_VOLUME_LEVEL) if st else None

    @property
    def is_volume_muted(self) -> bool | None:
        st = self._target_state()
        return st.attributes.get(ATTR_MEDIA_VOLUME_MUTED) if st else None

    @property
    def media_title(self) -> str | None:
        q = self._active_queue()
        if q is not None and q.current_item is not None:
            return q.current_item.title
        if self._foreign_queue_active():
            return None
        st = self._target_state()
        return st.attributes.get(ATTR_MEDIA_TITLE) if st else None

    @property
    def media_artist(self) -> str | None:
        q = self._active_queue()
        if q is not None and q.current_item is not None:
            return q.current_item.artist
        if self._foreign_queue_active():
            return None
        st = self._target_state()
        return st.attributes.get(ATTR_MEDIA_ARTIST) if st else None

    @property
    def media_album_name(self) -> str | None:
        q = self._active_queue()
        if q is not None and q.current_item is not None:
            return q.current_item.album
        if self._foreign_queue_active():
            return None
        st = self._target_state()
        return st.attributes.get(ATTR_MEDIA_ALBUM_NAME) if st else None

    @property
    def media_duration(self) -> int | None:
        q = self._active_queue()
        if q is not None and q.current_item is not None and q.current_item.duration_ms:
            return int(q.current_item.duration_ms / 1000)
        if self._foreign_queue_active():
            return None
        st = self._target_state()
        return st.attributes.get(ATTR_MEDIA_DURATION) if st else None

    @property
    def media_position(self) -> int | None:
        if self._foreign_queue_active():
            return None
        st = self._target_state()
        pos = st.attributes.get(ATTR_MEDIA_POSITION) if st else None
        if pos is not None:
            return pos
        if self._active_queue() is not None and self.hass is not None:
            p_st = get_pulsar_status(self.hass, self._target_entity_id)
            if p_st is not None and p_st.get("s") in ("play", "pause"):
                p_pos = p_st.get("pos")
                if isinstance(p_pos, (int, float)) and p_pos >= 0:
                    return int(p_pos // 1000)
        return None

    @property
    def repeat(self) -> RepeatMode:
        q = self._active_queue()
        if q is not None:
            if q.repeat_mode == REPEAT_ONE:
                return RepeatMode.ONE
            if q.repeat_mode == REPEAT_ALL:
                return RepeatMode.ALL
        return RepeatMode.OFF

    @property
    def media_position_updated_at(self) -> Any:
        if self._foreign_queue_active():
            return None
        st = self._target_state()
        return st.attributes.get(ATTR_MEDIA_POSITION_UPDATED_AT) if st else None

    @property
    def media_image_url(self) -> str | None:
        q = self._active_queue()
        if q is not None:
            return q.current_artwork_url
        return None

    @property
    def shuffle(self) -> bool | None:
        q = self._active_queue()
        return q.shuffle if q is not None else False

    async def _delegate(self, service: str, extra: dict[str, Any] | None = None) -> None:
        data = {ATTR_ENTITY_ID: self._target_entity_id}
        if extra:
            data.update(extra)
        await self.hass.services.async_call(
            MEDIA_PLAYER_DOMAIN,
            service,
            data,
            blocking=True,
            context=self._context,
        )

    async def _can_control_target(self, *, expected_gen: int | None = None) -> bool:
        ensure_entry_access(self._entry, self._context)
        return await self._entry.runtime_data.queue_manager.async_can_issue_wrapper_command(
            self._target_entity_id,
            context=self._context,
            only_entry_id=self._entry.entry_id,
            expected_gen=expected_gen,
        )

    async def async_turn_on(self) -> None:
        await self._delegate(SERVICE_TURN_ON)

    async def async_turn_off(self) -> None:
        ensure_entry_access(self._entry, self._context)
        qm = self._entry.runtime_data.queue_manager
        allowed, gen_after, snapshot = await qm.async_release_for_wrapper_command(
            self._target_entity_id,
            context=self._context,
            only_entry_id=self._entry.entry_id,
        )
        try:
            if not allowed:
                return
            # Re-verify ownership & generation (even for overlapping ACL / shared accounts) before physical turn_off.
            if not await self._can_control_target(expected_gen=gen_after):
                return
            await self._delegate(SERVICE_TURN_OFF)
        finally:
            await qm.async_persist_snapshot(snapshot)

    async def async_media_play(self) -> None:
        if not await self._can_control_target():
            return
        await self._delegate(SERVICE_MEDIA_PLAY)

    async def async_media_pause(self) -> None:
        if not await self._can_control_target():
            return
        await self._delegate(SERVICE_MEDIA_PAUSE)

    async def async_media_play_pause(self) -> None:
        if not await self._can_control_target():
            return
        await self._delegate(SERVICE_MEDIA_PLAY_PAUSE)

    async def async_media_stop(self) -> None:
        ensure_entry_access(self._entry, self._context)
        qm = self._entry.runtime_data.queue_manager
        allowed, gen_after, snapshot = await qm.async_release_for_wrapper_command(
            self._target_entity_id,
            context=self._context,
            only_entry_id=self._entry.entry_id,
        )
        try:
            if not allowed:
                return
            # Re-verify ownership & generation (even for overlapping ACL / shared accounts) before physical media_stop.
            if not await self._can_control_target(expected_gen=gen_after):
                return
            await self._delegate(SERVICE_MEDIA_STOP)
        finally:
            await qm.async_persist_snapshot(snapshot)

    async def async_set_volume_level(self, volume: float) -> None:
        await self._delegate(SERVICE_VOLUME_SET, {ATTR_MEDIA_VOLUME_LEVEL: volume})

    async def async_mute_volume(self, mute: bool) -> None:
        await self._delegate(SERVICE_VOLUME_MUTE, {ATTR_MEDIA_VOLUME_MUTED: mute})

    async def async_media_seek(self, position: float) -> None:
        if self._active_queue() is not None:
            ensure_entry_access(self._entry, self._context)
            res = await self._entry.runtime_data.queue_manager.async_seek(
                self._target_entity_id,
                position_seconds=position,
                context=self._context,
                only_entry_id=self._entry.entry_id,
            )
            if res.status != "confirmed":
                raise HomeAssistantError(f"Seek failed ({res.status}): {res.reason or 'unconfirmed'}")
            return
        if not await self._can_control_target():
            return
        await self._delegate("media_seek", {ATTR_MEDIA_SEEK_POSITION: position})

    async def async_set_repeat(self, repeat: RepeatMode) -> None:
        ensure_entry_access(self._entry, self._context)
        mode_map = {
            RepeatMode.OFF: REPEAT_OFF,
            RepeatMode.ONE: REPEAT_ONE,
            RepeatMode.ALL: REPEAT_ALL,
        }
        await self._entry.runtime_data.queue_manager.async_set_repeat(
            self._target_entity_id,
            mode_map.get(repeat, REPEAT_OFF),
            context=self._context,
            only_entry_id=self._entry.entry_id,
        )

    async def async_media_next_track(self) -> None:
        ensure_entry_access(self._entry, self._context)
        await self._entry.runtime_data.queue_manager.async_next(
            self._target_entity_id,
            context=self._context,
            only_entry_id=self._entry.entry_id,
        )

    async def async_media_previous_track(self) -> None:
        ensure_entry_access(self._entry, self._context)
        await self._entry.runtime_data.queue_manager.async_previous(
            self._target_entity_id,
            context=self._context,
            only_entry_id=self._entry.entry_id,
        )

    async def async_set_shuffle(self, shuffle: bool) -> None:
        ensure_entry_access(self._entry, self._context)
        await self._entry.runtime_data.queue_manager.async_set_shuffle(
            self._target_entity_id,
            shuffle,
            context=self._context,
            only_entry_id=self._entry.entry_id,
        )

    async def async_browse_media(
        self,
        media_content_type: str | None = None,
        media_content_id: str | None = None,
    ) -> BrowseMedia:
        ensure_entry_access(self._entry, self._context)
        target_id = media_content_id or f"media-source://{DOMAIN}/{self._entry.entry_id}"
        return await ms_browse_media(self.hass, target_id)

    async def async_play_media(
        self,
        media_type: str,
        media_id: str,
        **kwargs: Any,
    ) -> None:
        if not await self._can_control_target():
            return
        prefix = f"media-source://{DOMAIN}/"
        if media_id.startswith(prefix):
            await async_play_media_source_identifier(
                self.hass,
                media_id.removeprefix(prefix),
                self._target_entity_id,
                context=self._context,
            )
            return
        await self._delegate(
            SERVICE_PLAY_MEDIA,
            {ATTR_MEDIA_CONTENT_ID: media_id, ATTR_MEDIA_CONTENT_TYPE: media_type},
        )
