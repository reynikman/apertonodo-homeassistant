"""Deterministic per-device queue manager with lock-free resolve cancellation and strict ACL."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
from uuid import uuid4

from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.components.media_player import (
    ATTR_MEDIA_CONTENT_ID,
    ATTR_MEDIA_CONTENT_TYPE,
    ATTR_MEDIA_DURATION,
    ATTR_MEDIA_EXTRA,
    ATTR_MEDIA_POSITION,
    ATTR_MEDIA_POSITION_UPDATED_AT,
    ATTR_MEDIA_SEEK_POSITION,
    SERVICE_PLAY_MEDIA,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.components.media_player import DOMAIN as MEDIA_PLAYER_DOMAIN
from homeassistant.const import ATTR_ENTITY_ID, ATTR_SUPPORTED_FEATURES, EVENT_STATE_CHANGED
from homeassistant.core import Context, Event, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError, ServiceNotFound, Unauthorized
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .acl import ensure_entry_access, is_user_allowed
from .api import (
    ApertonodoAuthError,
    ApertonodoError,
)
from .const import (
    AUTO_ADVANCE_VERIFIED_PLATFORMS,
    AUTO_CONTINUE_ARTIST,
    AUTO_CONTINUE_MIX,
    AUTO_CONTINUE_OFF,
    CONF_QUALITY_PREFER,
    MAX_CONSECUTIVE_SKIP,
    MIN_HISTORY_LISTEN_MS,
    MIN_PODCAST_DONE_DURATION_MS,
    PROGRESS_SAVE_INTERVAL_S,
    PROXY_STREAM_PATH_PREFIX,
    QUALITY_AUTO,
    SEEK_WAIT_TIMEOUT_S,
    SIGNAL_QUEUE_UPDATED,
)
from .proxy import build_artwork_url_from_path, build_signed_proxy_url

if TYPE_CHECKING:
    from . import ApertonodoRuntimeData

_LOGGER = logging.getLogger(__name__)

# Natural end tolerance: playback must be within 5s or >= 95% of known track/chapter duration.
_END_TOLERANCE_MS = 5_000
_ESPHOME_UNKNOWN_DURATION_MIN_MS = 25_000
_MIX_REPLENISH_THRESHOLD = 2
_MIX_REPLENISH_TARGET = 15
_MIX_CANDIDATE_CAP = 20
_TRANSFER_MIN_SEEK_MS = 3_000
_TRANSFER_WOL_DELAY_S = 1.5
_TRANSFER_WAKE_POLL_INTERVAL_S = 0.5
_TRANSFER_WAKE_MAX_POLLS = 32
_MAC_RE = re.compile(r"^([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$")


def _title_key(title: str | None, artist: str | None) -> str:
    """Normalized deduplication key for a track title and artist."""
    return f"{(title or '').strip().casefold()}|{(artist or '').strip().casefold()}"


def _infer_mime(audio_info: dict[str, Any] | None, fallback: str = "audio/mpeg") -> str:
    if not isinstance(audio_info, dict):
        return fallback
    fmt = str(audio_info.get("format") or audio_info.get("codec") or "").lower()
    mapping = {
        "mp3": "audio/mpeg",
        "flac": "audio/flac",
        "opus": "audio/ogg",
        "ogg": "audio/ogg",
        "m4a": "audio/mp4",
        "aac": "audio/aac",
        "wav": "audio/wav",
    }
    return mapping.get(fmt, fallback)


def _is_valid_external_audio_url(raw: str | None) -> bool:
    if not raw or not isinstance(raw, str):
        return False
    parsed = urlsplit(raw.strip())
    return parsed.scheme in ("http", "https") and bool(parsed.hostname)


@dataclass
class QueueItem:
    """A single playable item in an Apertonodo queue."""

    kind: str  # "track" | "podcast" | "book_part"
    title: str
    artist: str = ""
    album: str = ""
    duration_ms: int = 0
    artwork_path: str | None = None
    external_artwork_url: str | None = None
    # Track fields
    track_id: str | None = None
    # Podcast fields
    feed_url: str | None = None
    episode_guid: str | None = None
    audio_url: str | None = None
    audio_type: str | None = None
    # Audiobook fields
    book_id: str | None = None
    book_part: int | None = None
    book_total_parts: int | None = None
    # Resume & prefetch
    resume_position_ms: int = 0
    prepared_token: str | None = None
    prepared_state: str | None = None
    prepared_mime: str = "audio/mpeg"

    @property
    def progress_key(self) -> str | None:
        """Internal serialization key for progress updates (never logged)."""
        if self.kind == "podcast" and self.feed_url and self.episode_guid:
            return f"podcast:{self.feed_url}:{self.episode_guid}"
        if self.kind == "book_part" and self.book_id:
            return f"book:{self.book_id}"
        return None


@dataclass
class PlayerQueue:
    """Per-physical-device playback state with monotonic generation guard."""

    owner_key: str
    target_entity_id: str
    entry_id: str = ""
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    generation: int = 0
    active: bool = False
    items: list[QueueItem] = field(default_factory=list)
    index: int = 0
    shuffle: bool = False
    current_grant_id: str | None = None
    current_external_url: str | None = None
    current_artwork_url: str | None = None
    current_listen_id: str | None = None
    started_at_utc: datetime | None = None
    play_started_mono: float | None = None
    accumulated_play_ms: int = 0
    history_recorded: bool = False
    seen_playing: bool = False
    playing_event: asyncio.Event = field(default_factory=asyncio.Event)
    item_started_mono: float = 0.0
    context: Context | None = None
    resolve_task: asyncio.Task[Any] | None = None
    prefetch_task: asyncio.Task[None] | None = None
    seek_task: asyncio.Task[None] | None = None
    progress_task: asyncio.Task[None] | None = None
    mix_task: asyncio.Task[None] | None = None
    auto_continue_mode: str = AUTO_CONTINUE_OFF
    seed_artist: str | None = None
    seen_track_ids: set[str] = field(default_factory=set)
    seen_title_keys: set[str] = field(default_factory=set)
    progress_locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    last_progress_ts: dict[str, datetime] = field(default_factory=dict)
    finalized_keys: set[str] = field(default_factory=set)
    consecutive_stream_failures: int = 0

    @property
    def current_item(self) -> QueueItem | None:
        """Return currently selected queue item, if valid."""
        if 0 <= self.index < len(self.items):
            return self.items[self.index]
        return None

    def cancel_background_tasks(self, *, include_resolve: bool = True) -> None:
        """Cancel all background prefetch/seek/progress/mix (and optionally resolve) tasks."""
        attrs = (
            ("resolve_task", "prefetch_task", "seek_task", "progress_task", "mix_task")
            if include_resolve
            else ("prefetch_task", "seek_task", "progress_task", "mix_task")
        )
        for attr in attrs:
            task: asyncio.Task[Any] | None = getattr(self, attr)
            if task is not None and not task.done():
                task.cancel()
            setattr(self, attr, None)

    def current_listened_ms(self) -> int:
        """Return actual elapsed playback time (pause-aware, monotonic, independent of seek)."""
        total = self.accumulated_play_ms
        if self.play_started_mono is not None:
            total += max(0, int((time.monotonic() - self.play_started_mono) * 1000))
        return total

    def pause_stopwatch(self) -> None:
        """Accumulate elapsed playing time and stop stopwatch."""
        if self.play_started_mono is not None:
            self.accumulated_play_ms += max(0, int((time.monotonic() - self.play_started_mono) * 1000))
            self.play_started_mono = None


class QueueManager:
    """Domain-wide queue orchestrator enforcing single ownership per physical device and strict ACL."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._queues: dict[str, PlayerQueue] = {}  # owner_key -> PlayerQueue
        self._listeners: dict[str, Callable[[], None]] = {}  # owner_key -> unsub
        self._request_gens: dict[str, int] = {}  # owner_key -> monotonic pre-HTTP play request gen

    def begin_play_request(self, target_entity_id: str) -> int:
        """Allocate a monotonic play request generation for target BEFORE any network I/O."""
        owner_key = self._owner_key_for_entity(target_entity_id)
        gen = self._request_gens.get(owner_key, 0) + 1
        self._request_gens[owner_key] = gen
        return gen

    def invalidate_play_requests(self, target_entity_id: str) -> None:
        """Invalidate any in-flight pre-HTTP play request for target (e.g. on Stop/Clear)."""
        owner_key = self._owner_key_for_entity(target_entity_id)
        self._request_gens[owner_key] = self._request_gens.get(owner_key, 0) + 1

    def is_play_request_current(self, target_entity_id: str, req_gen: int) -> bool:
        """Return True iff req_gen is still the latest play request for target."""
        owner_key = self._owner_key_for_entity(target_entity_id)
        return self._request_gens.get(owner_key) == req_gen

    def _owner_key_for_entity(self, target_entity_id: str) -> str:
        """Bind ownership to physical device_id when available (covers sibling entities on one device)."""
        ent_reg = er.async_get(self._hass)
        reg_entry = ent_reg.async_get(target_entity_id)
        if reg_entry is not None and reg_entry.device_id:
            return f"device:{reg_entry.device_id}"
        return f"entity:{target_entity_id}"

    def _sibling_entities_for_owner(self, owner_key: str, target_entity_id: str) -> set[str]:
        """Return all media_player entities sharing the same physical device_id."""
        result = {target_entity_id}
        if not owner_key.startswith("device:"):
            return result
        device_id = owner_key.removeprefix("device:")
        ent_reg = er.async_get(self._hass)
        for entry in er.async_entries_for_device(ent_reg, device_id):
            if entry.domain == MEDIA_PLAYER_DOMAIN:
                result.add(entry.entity_id)
        return result

    def get_queue(self, target_entity_id: str) -> PlayerQueue | None:
        """Return queue for target entity's physical device if created."""
        key = self._owner_key_for_entity(target_entity_id)
        return self._queues.get(key)

    def active_queue_count(self, entry_id: str | None = None) -> int:
        """Count active queues globally or for a specific config entry."""
        return sum(1 for q in self._queues.values() if q.active and (entry_id is None or q.entry_id == entry_id))

    def _get_or_create_queue(self, target_entity_id: str) -> PlayerQueue:
        key = self._owner_key_for_entity(target_entity_id)
        queue = self._queues.get(key)
        if queue is None:
            queue = PlayerQueue(owner_key=key, target_entity_id=target_entity_id)
            self._queues[key] = queue
        return queue

    def _ensure_listener(self, owner_key: str) -> None:
        if owner_key in self._listeners:
            return

        @callback
        def _on_state_changed(event: Event) -> None:
            eid = event.data.get("entity_id")
            if not eid:
                return
            queue = self._queues.get(owner_key)
            if queue is None or not queue.active:
                return
            siblings = self._sibling_entities_for_owner(owner_key, queue.target_entity_id)
            if eid not in siblings:
                return
            old_state: State | None = event.data.get("old_state")
            new_state: State | None = event.data.get("new_state")
            self._hass.async_create_background_task(
                self._handle_player_state_change(owner_key, eid, old_state, new_state),
                name=f"apertonodo_state_{owner_key}",
            )

        self._listeners[owner_key] = self._hass.bus.async_listen(EVENT_STATE_CHANGED, _on_state_changed)

    def _remove_listener(self, owner_key: str) -> None:
        unsub = self._listeners.pop(owner_key, None)
        if unsub is not None:
            unsub()

    def _get_runtime(self, entry_id: str) -> tuple[Any, ApertonodoRuntimeData] | None:
        entry = self._hass.config_entries.async_get_entry(entry_id)
        if entry is None:
            return None
        runtime = getattr(entry, "runtime_data", None)
        if runtime is None or runtime.unloading:
            return None
        return entry, runtime

    def _assert_queue_access_locked(
        self,
        queue: PlayerQueue,
        context: Context | None,
        *,
        only_entry_id: str | None = None,
    ) -> bool:
        """Enforce strict ACL on the actual owner of an active queue INSIDE queue.lock.

        Returns False if only_entry_id was provided and active queue belongs to another entry
        (after still verifying the caller is not allowed to mutate another account's queue).
        """
        if not queue.active or not queue.entry_id:
            return False
        owner_entry = self._hass.config_entries.async_get_entry(queue.entry_id)
        if owner_entry is None:
            return False
        ensure_entry_access(owner_entry, context)
        return not (only_entry_id is not None and queue.entry_id != only_entry_id)

    async def _async_ensure_target_control_permission(
        self,
        target_entity_id: str,
        context: Context | None,
    ) -> None:
        """Verify HA entity control permission on target player BEFORE mutating queue state."""
        if context is None or context.user_id is None:
            return
        user = await self._hass.auth.async_get_user(context.user_id)
        if user is None or not user.permissions.check_entity(target_entity_id, POLICY_CONTROL):
            raise Unauthorized(
                context=context,
                entity_id=target_entity_id,
                permission=POLICY_CONTROL,
            )

    def _is_esphome_player(self, target_entity_id: str) -> bool:
        """Return True if target_entity_id is provided by the ESPHome integration."""
        ent_reg = er.async_get(self._hass)
        reg_entry = ent_reg.async_get(target_entity_id)
        return bool(reg_entry is not None and reg_entry.platform == "esphome")

    def _auto_advance_allowed(self, target_entity_id: str) -> bool:
        """Allow automatic track advance ONLY on verified platforms (no arbitrary bypass)."""
        ent_reg = er.async_get(self._hass)
        reg_entry = ent_reg.async_get(target_entity_id)
        return bool(reg_entry is not None and reg_entry.platform in AUTO_ADVANCE_VERIFIED_PLATFORMS)

    def _matches_owned_content(self, queue: PlayerQueue, content_id: Any) -> bool:
        if not content_id or not isinstance(content_id, str):
            return False
        if queue.current_grant_id and queue.current_grant_id in content_id:
            return True
        return bool(queue.current_external_url and content_id == queue.current_external_url)

    def _is_owned_state_content(self, queue: PlayerQueue, content_id: Any) -> bool:
        """Confirm player state belongs to our active queue (ESPHome does not expose media_content_id)."""
        if self._matches_owned_content(queue, content_id):
            return True
        return content_id is None and self._is_esphome_player(queue.target_entity_id)

    def _estimate_position_ms(self, queue: PlayerQueue, state: State | None) -> int:
        if state is not None:
            pos = state.attributes.get(ATTR_MEDIA_POSITION)
            if isinstance(pos, (int, float)) and pos >= 0:
                ms = int(pos * 1000)
                if state.state == MediaPlayerState.PLAYING:
                    updated = state.attributes.get(ATTR_MEDIA_POSITION_UPDATED_AT)
                    if isinstance(updated, datetime):
                        delta = (datetime.now(UTC) - updated.astimezone(UTC)).total_seconds()
                        if 0 < delta < 3600:
                            ms += int(delta * 1000)
                return ms
        item = queue.current_item
        base = item.resume_position_ms if item else 0
        return base + queue.current_listened_ms()

    def _reached_natural_end(
        self,
        queue: PlayerQueue,
        item: QueueItem | None,
        state: State | None,
    ) -> bool:
        """Distinguish true end-of-media from premature manual Stop.

        Never assume natural completion when duration is unknown (save position, do not finish/advance).
        """
        if item is None:
            return False
        eff_duration_ms = item.duration_ms
        if eff_duration_ms <= 0 and state is not None:
            raw_dur = state.attributes.get(ATTR_MEDIA_DURATION)
            if isinstance(raw_dur, (int, float)) and raw_dur > 0:
                eff_duration_ms = int(raw_dur * 1000)
        if eff_duration_ms <= 0:
            # ESPHome players may omit media_duration; allow natural advance on tracks after >= 25s.
            return bool(
                item.kind == "track"
                and self._is_esphome_player(queue.target_entity_id)
                and queue.current_listened_ms() >= _ESPHOME_UNKNOWN_DURATION_MIN_MS
            )

        tol_ms = min(_END_TOLERANCE_MS, int(eff_duration_ms * 0.1))
        pos_ms = self._estimate_position_ms(queue, state)
        if pos_ms > 0 and (pos_ms >= eff_duration_ms - tol_ms or pos_ms >= int(eff_duration_ms * 0.95)):
            return True
        # DLNA DMR and ESPHome often report media_position as None or 0 on IDLE; fall back to wall-clock elapsed time.
        if state is None or state.attributes.get(ATTR_MEDIA_POSITION) in (None, 0):
            elapsed = item.resume_position_ms + queue.current_listened_ms()
            if elapsed > 0 and elapsed >= eff_duration_ms - tol_ms:
                return True
        return False

    async def async_release_for_wrapper_command(
        self,
        target_entity_id: str,
        *,
        context: Context | None = None,
        only_entry_id: str | None = None,
    ) -> tuple[bool, int | None, tuple[Any, ...] | None]:
        """Atomically verify ACL/ownership and release own queue without network await.

        Returns (allowed_to_delegate, generation_after_release, finalization_snapshot).
        """
        queue = self.get_queue(target_entity_id)
        if queue is None:
            return True, None, None
        async with queue.lock:
            if not queue.active:
                return True, queue.generation, None
            if not self._assert_queue_access_locked(queue, context, only_entry_id=only_entry_id):
                return False, queue.generation, None
            prev_final = self._snapshot_finalize_locked(queue, natural_end=False)
            self._release_locked(queue)
            return True, queue.generation, prev_final

    async def async_persist_snapshot(self, snapshot: tuple[Any, ...] | None) -> None:
        """Persist a previously captured finalization snapshot outside queue.lock."""
        if snapshot is not None:
            await self._persist_finalization(*snapshot)

    async def async_can_issue_wrapper_command(
        self,
        target_entity_id: str,
        *,
        context: Context | None = None,
        only_entry_id: str | None = None,
        expected_gen: int | None = None,
    ) -> bool:
        """Verify under queue.lock both ACL and unchanged ownership/generation before physical delegation.

        Raises Unauthorized if caller lacks ACL for the active queue owner.
        Returns False if another account (even with overlapping ACL) took ownership or generation changed.
        """
        queue = self.get_queue(target_entity_id)
        if queue is None:
            return expected_gen is None
        async with queue.lock:
            if queue.active:
                same_owner = self._assert_queue_access_locked(queue, context, only_entry_id=only_entry_id)
                if not same_owner:
                    return False
            return not (expected_gen is not None and queue.generation != expected_gen)

    async def async_play_items(
        self,
        entry_id: str,
        target_entity_id: str,
        items: list[QueueItem],
        *,
        start_index: int = 0,
        shuffle: bool = False,
        preserve_order: bool = False,
        context: Context | None = None,
        auto_continue_mode: str = AUTO_CONTINUE_OFF,
        seed_artist: str | None = None,
        seen_track_ids: set[str] | None = None,
        seen_title_keys: set[str] | None = None,
        expected_request_gen: int | None = None,
    ) -> QueueItem:
        """Replace device queue with items and start playback with lock-free network resolve."""
        if not items:
            raise HomeAssistantError("Nothing to play")
        if self._hass.states.get(target_entity_id) is None:
            raise HomeAssistantError(f"Target media player '{target_entity_id}' does not exist")
        await self._async_ensure_target_control_permission(target_entity_id, context)

        queue = self._get_or_create_queue(target_entity_id)
        # Install state listener BEFORE issuing play_media to catch all transitions.
        self._ensure_listener(queue.owner_key)

        async with queue.lock:
            if expected_request_gen is not None:
                if self._request_gens.get(queue.owner_key) != expected_request_gen:
                    raise HomeAssistantError("Playback cancelled")
            else:
                self._request_gens[queue.owner_key] = self._request_gens.get(queue.owner_key, 0) + 1
            # If another account currently owns this physical device, verify caller can replace it.
            if (
                queue.active
                and queue.entry_id
                and queue.entry_id != entry_id
                and not self._assert_queue_access_locked(queue, context)
            ):
                raise Unauthorized(
                    context=context,
                    entity_id=target_entity_id,
                    permission="apertonodo_account_access",
                )
            prev_final = self._snapshot_finalize_locked(queue, natural_end=False)
            queue.cancel_background_tasks(include_resolve=True)
            queue.generation += 1
            expected_gen = queue.generation

            ordered = list(items)
            if shuffle and not preserve_order and len(ordered) > 1:
                random.shuffle(ordered)
                start_index = 0

            queue.target_entity_id = target_entity_id
            queue.entry_id = entry_id
            queue.items = ordered
            queue.index = max(0, min(start_index, len(ordered) - 1))
            queue.shuffle = shuffle
            queue.auto_continue_mode = auto_continue_mode
            queue.seed_artist = seed_artist or (ordered[0].artist if ordered else None)
            queue.seen_track_ids = (
                set(seen_track_ids) if seen_track_ids is not None else {it.track_id for it in ordered if it.track_id}
            )
            queue.seen_title_keys = (
                set(seen_title_keys)
                if seen_title_keys is not None
                else {_title_key(it.title, it.artist) for it in ordered}
            )
            queue.active = True
            queue.context = context
            queue.finalized_keys.clear()
            queue.seen_playing = False
            queue.consecutive_stream_failures = 0
            queue.current_grant_id = None
            queue.current_external_url = None

        if prev_final is not None:
            await self._persist_finalization(*prev_final)

        return await self._run_start_from_index(queue, expected_gen)

    async def async_next(
        self,
        target_entity_id: str,
        *,
        context: Context | None = None,
        only_entry_id: str | None = None,
    ) -> QueueItem | None:
        """Advance to the next item after verifying ACL under queue.lock."""
        await self._async_ensure_target_control_permission(target_entity_id, context)
        queue = self.get_queue(target_entity_id)
        if queue is None:
            return None
        prev_final = None
        async with queue.lock:
            if not self._assert_queue_access_locked(queue, context, only_entry_id=only_entry_id):
                return None
            prev_final = self._snapshot_finalize_locked(queue, natural_end=False)
            queue.cancel_background_tasks(include_resolve=True)
            if queue.index + 1 >= len(queue.items):
                self._release_locked(queue)
                expected_gen = -1
            else:
                queue.consecutive_stream_failures = 0
                queue.index += 1
                queue.generation += 1
                expected_gen = queue.generation
                if context is not None:
                    queue.context = context

        if prev_final is not None:
            await self._persist_finalization(*prev_final)
        if expected_gen < 0:
            return None
        return await self._run_start_from_index(queue, expected_gen)

    async def async_previous(
        self,
        target_entity_id: str,
        *,
        context: Context | None = None,
        only_entry_id: str | None = None,
    ) -> QueueItem | None:
        """Go to previous item (or restart current if > 5s in) after verifying ACL under lock."""
        await self._async_ensure_target_control_permission(target_entity_id, context)
        queue = self.get_queue(target_entity_id)
        if queue is None:
            return None
        prev_final = None
        async with queue.lock:
            if not self._assert_queue_access_locked(queue, context, only_entry_id=only_entry_id):
                return None
            prev_final = self._snapshot_finalize_locked(queue, natural_end=False)
            queue.cancel_background_tasks(include_resolve=True)
            queue.consecutive_stream_failures = 0
            if queue.index > 0 and queue.current_listened_ms() <= 5000:
                queue.index -= 1
            queue.generation += 1
            expected_gen = queue.generation
            if context is not None:
                queue.context = context

        if prev_final is not None:
            await self._persist_finalization(*prev_final)
        return await self._run_start_from_index(queue, expected_gen)

    async def async_set_shuffle(
        self,
        target_entity_id: str,
        shuffle: bool,
        *,
        context: Context | None = None,
        only_entry_id: str | None = None,
    ) -> None:
        """Toggle shuffle on remaining items after verifying ACL under lock."""
        await self._async_ensure_target_control_permission(target_entity_id, context)
        queue = self.get_queue(target_entity_id)
        if queue is None:
            return
        async with queue.lock:
            if not self._assert_queue_access_locked(queue, context, only_entry_id=only_entry_id):
                return
            queue.shuffle = shuffle
            if shuffle and queue.index + 1 < len(queue.items):
                tail = queue.items[queue.index + 1 :]
                random.shuffle(tail)
                queue.items = queue.items[: queue.index + 1] + tail
            async_dispatcher_send(self._hass, SIGNAL_QUEUE_UPDATED, queue.target_entity_id)

    async def async_transfer_queue(
        self,
        target_entity_id: str,
        *,
        source_entity_id: str | None = None,
        wake_remote: str | None = None,
        wake_mac: str | None = None,
        context: Context | None = None,
    ) -> QueueItem:
        """Transfer active Apertonodo queue and position from source player to target player."""
        await self._async_ensure_target_control_permission(target_entity_id, context)
        if wake_remote:
            await self._async_ensure_target_control_permission(wake_remote, context)

        clean_mac: str | None = None
        if wake_mac is not None and str(wake_mac).strip():
            clean_mac = str(wake_mac).strip()
            if not _MAC_RE.match(clean_mac):
                raise HomeAssistantError("Invalid wake_mac address format")

        target_key = self._owner_key_for_entity(target_entity_id)
        src_q: PlayerQueue | None = None
        if source_entity_id:
            cand = self.get_queue(source_entity_id)
            if cand is None or not cand.active or not cand.items:
                raise HomeAssistantError(f"No active Apertonodo playback on '{source_entity_id}'")
            if cand.owner_key == target_key:
                raise HomeAssistantError("Source and target players belong to the same device")
            src_q = cand
        else:
            user_id = context.user_id if context is not None else None
            for q in self._queues.values():
                if not q.active or not q.items or q.owner_key == target_key or not q.entry_id:
                    continue
                owner_entry = self._hass.config_entries.async_get_entry(q.entry_id)
                if owner_entry is not None and is_user_allowed(owner_entry, user_id):
                    src_q = q
                    break
        if src_q is None:
            raise HomeAssistantError("No active Apertonodo playback found on another player")

        async with src_q.lock:
            if not src_q.active or not src_q.items or not src_q.entry_id:
                raise HomeAssistantError("No active Apertonodo playback found")
            self._assert_queue_access_locked(src_q, context)
            entry_id = src_q.entry_id
            items = [replace(it) for it in src_q.items]
            idx = src_q.index
            shuffle = src_q.shuffle
            ac_mode = src_q.auto_continue_mode
            seed_art = src_q.seed_artist
            seen_ids = set(src_q.seen_track_ids)
            seen_keys = set(src_q.seen_title_keys)
            old_target = src_q.target_entity_id
            src_gen = src_q.generation
            src_state = self._hass.states.get(old_target)
            est_ms = self._estimate_position_ms(src_q, src_state)
            cur_item = src_q.current_item
            wall_ms = (cur_item.resume_position_ms if cur_item else 0) + src_q.current_listened_ms()
            pos_ms = est_ms if est_ms > 0 else wall_ms

        await self._async_ensure_target_control_permission(old_target, context)

        # Wake target device via Wake-on-LAN and/or remote entity if currently off/unavailable.
        if clean_mac or wake_remote:
            st = self._hass.states.get(target_entity_id)
            if st is None or st.state in (MediaPlayerState.OFF, "unavailable", "unknown"):
                if clean_mac:
                    try:
                        await self._hass.services.async_call(
                            "wake_on_lan",
                            "send_magic_packet",
                            {"mac": clean_mac},
                            blocking=False,
                            context=context,
                        )
                    except (HomeAssistantError, ServiceNotFound) as err:
                        _LOGGER.debug("Wake-on-LAN call skipped for %s: %s", target_entity_id, type(err).__name__)
                    await asyncio.sleep(_TRANSFER_WOL_DELAY_S)
                if wake_remote:
                    try:
                        await self._hass.services.async_call(
                            "remote",
                            "turn_on",
                            {ATTR_ENTITY_ID: wake_remote},
                            blocking=True,
                            context=context,
                        )
                    except (HomeAssistantError, ServiceNotFound) as err:
                        _LOGGER.debug("Remote wake call skipped for %s: %s", wake_remote, type(err).__name__)
                for _ in range(_TRANSFER_WAKE_MAX_POLLS):
                    st2 = self._hass.states.get(target_entity_id)
                    if st2 is not None and st2.state not in (MediaPlayerState.OFF, "unavailable", "unknown"):
                        break
                    await asyncio.sleep(_TRANSFER_WAKE_POLL_INTERVAL_S)

        st_target = self._hass.states.get(target_entity_id)
        if st_target is None or st_target.state in ("unavailable", "unknown"):
            raise HomeAssistantError(f"Target media player '{target_entity_id}' is unavailable")

        if 0 <= idx < len(items) and pos_ms > _TRANSFER_MIN_SEEK_MS:
            items[idx].resume_position_ms = pos_ms

        # Start playback on target player FIRST; only stop source player after transfer succeeds.
        item = await self.async_play_items(
            entry_id=entry_id,
            target_entity_id=target_entity_id,
            items=items,
            start_index=idx,
            shuffle=shuffle,
            preserve_order=True,
            context=context,
            auto_continue_mode=ac_mode,
            seed_artist=seed_art,
            seen_track_ids=seen_ids,
            seen_title_keys=seen_keys,
        )

        should_stop_old = False
        async with src_q.lock:
            should_stop_old = src_q.active and src_q.generation == src_gen and src_q.entry_id == entry_id

        if should_stop_old:
            await self.async_clear(old_target, context=context, only_entry_id=entry_id)
            try:
                await self._hass.services.async_call(
                    MEDIA_PLAYER_DOMAIN,
                    "media_stop",
                    {ATTR_ENTITY_ID: old_target},
                    blocking=False,
                    context=context,
                )
            except (HomeAssistantError, ServiceNotFound) as err:
                _LOGGER.debug("Failed to stop source player %s after transfer: %s", old_target, type(err).__name__)

        return item

    async def async_clear(
        self,
        target_entity_id: str,
        *,
        context: Context | None = None,
        only_entry_id: str | None = None,
        bypass_acl: bool = False,
    ) -> None:
        """Immediately release ownership and cancel any in-flight resolve/seek/prefetch/search."""
        await self._async_ensure_target_control_permission(target_entity_id, context)
        self.invalidate_play_requests(target_entity_id)
        queue = self.get_queue(target_entity_id)
        if queue is None:
            return
        prev_final = None
        async with queue.lock:
            if not queue.active:
                return
            if not bypass_acl and not self._assert_queue_access_locked(queue, context, only_entry_id=only_entry_id):
                return
            prev_final = self._snapshot_finalize_locked(queue, natural_end=False)
            self._release_locked(queue)

        if prev_final is not None:
            await self._persist_finalization(*prev_final)

    async def async_set_current_favorite(
        self,
        target_entity_id: str,
        *,
        liked: bool,
        context: Context | None = None,
        only_entry_id: str | None = None,
    ) -> QueueItem:
        """Add or remove the currently playing music track in Favorites."""
        await self._async_ensure_target_control_permission(target_entity_id, context)
        queue = self.get_queue(target_entity_id)
        if queue is None:
            raise HomeAssistantError("No active Apertonodo track is currently playing")

        async with queue.lock:
            if not queue.active or queue.current_item is None:
                raise HomeAssistantError("No active Apertonodo track is currently playing")
            if not self._assert_queue_access_locked(queue, context, only_entry_id=only_entry_id):
                raise Unauthorized(
                    context=context,
                    entity_id=target_entity_id,
                    permission="apertonodo_account_access",
                )
            if queue.resolve_task is not None and not queue.resolve_task.done() and not queue.seen_playing:
                raise HomeAssistantError("Track is still loading, try again in a moment")
            item = queue.current_item
            if item.kind != "track":
                raise HomeAssistantError("Only music tracks can be added to Favorites")
            if not item.track_id:
                raise HomeAssistantError("Current track cannot be saved to Favorites")
            entry_id = queue.entry_id
            track_id = item.track_id
            artwork_path = item.artwork_path

        resolved = self._get_runtime(entry_id)
        if resolved is None:
            raise HomeAssistantError("Apertonodo integration is not loaded")
        _, runtime = resolved

        try:
            if liked:
                await runtime.client.add_favorite(track_id, artwork_url=artwork_path)
            else:
                await runtime.client.remove_favorite(track_id)
        except ApertonodoAuthError as err:
            runtime.schedule_auth_check()
            raise HomeAssistantError("Apertonodo authentication expired") from err
        except (ApertonodoError, ValueError) as err:
            raise HomeAssistantError(f"Failed to update Favorites: {err}") from err

        return item

    async def async_release_entry(self, entry_id: str) -> None:
        """Cancel and release queues owned by entry_id without removing listener of a newer queue."""
        keys = [k for k, q in self._queues.items() if q.entry_id == entry_id]
        for key in keys:
            queue = self._queues.get(key)
            if queue is None:
                continue
            resolve_task: asyncio.Task[Any] | None = None
            async with queue.lock:
                if queue.entry_id == entry_id:
                    resolve_task = queue.resolve_task
                    self._release_locked(queue)
            if resolve_task is not None and not resolve_task.done():
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await resolve_task
            # Re-check under lock: another account may have taken ownership of this device!
            async with queue.lock:
                if not queue.active:
                    self._remove_listener(key)

    async def async_shutdown(self) -> None:
        """Release all queues and listeners on domain unload."""
        for key in list(self._queues):
            queue = self._queues[key]
            async with queue.lock:
                self._release_locked(queue)
            self._remove_listener(key)
        self._queues.clear()

    def _release_locked(self, queue: PlayerQueue) -> None:
        queue.cancel_background_tasks(include_resolve=True)
        queue.generation += 1
        queue.active = False
        queue.items = []
        queue.index = 0
        queue.current_grant_id = None
        queue.current_external_url = None
        queue.current_artwork_url = None
        queue.current_listen_id = None
        queue.started_at_utc = None
        queue.play_started_mono = None
        queue.accumulated_play_ms = 0
        queue.seen_playing = False
        queue.consecutive_stream_failures = 0
        queue.playing_event.clear()
        queue.auto_continue_mode = AUTO_CONTINUE_OFF
        queue.seed_artist = None
        queue.seen_track_ids.clear()
        queue.seen_title_keys.clear()
        async_dispatcher_send(self._hass, SIGNAL_QUEUE_UPDATED, queue.target_entity_id)

    async def _run_start_from_index(
        self,
        queue: PlayerQueue,
        expected_gen: int,
    ) -> QueueItem:
        """Execute network resolve & play_media WITHOUT holding queue.lock so cancel is instant."""
        current_task = asyncio.current_task()
        async with queue.lock:
            if queue.generation != expected_gen or not queue.active:
                raise HomeAssistantError("Playback cancelled")
            queue.resolve_task = current_task

        try:
            skips = 0
            last_error: Exception | None = None

            while skips < MAX_CONSECUTIVE_SKIP:
                async with queue.lock:
                    if queue.generation != expected_gen or not queue.active:
                        raise HomeAssistantError("Playback cancelled")
                    if queue.index >= len(queue.items):
                        break
                    item = queue.items[queue.index]
                    entry_id = queue.entry_id
                    target_entity_id = queue.target_entity_id
                    context = queue.context

                resolved_entry = self._get_runtime(entry_id)
                if resolved_entry is None:
                    async with queue.lock:
                        if queue.generation == expected_gen:
                            self._release_locked(queue)
                    raise HomeAssistantError("Apertonodo integration is not loaded")
                entry, runtime = resolved_entry

                prefer_raw = entry.options.get(CONF_QUALITY_PREFER, QUALITY_AUTO)
                prefer = prefer_raw if prefer_raw in ("lossless", "opus") else None

                # Network I/O happens OUTSIDE queue.lock!
                try:
                    media_url, mime_type, grant_id, ext_url = await self._resolve_item(
                        entry, runtime, item, prefer=prefer
                    )
                except asyncio.CancelledError:
                    raise HomeAssistantError("Playback cancelled") from None
                except ApertonodoAuthError as err:
                    runtime.schedule_auth_check()
                    async with queue.lock:
                        if queue.generation == expected_gen:
                            self._release_locked(queue)
                    raise HomeAssistantError("Apertonodo authentication expired") from err
                except (ApertonodoError, ValueError, RuntimeError) as err:
                    _LOGGER.warning(
                        "Skipping unavailable Apertonodo item (%s): %s",
                        item.kind,
                        type(err).__name__,
                    )
                    last_error = err
                    skips += 1
                    async with queue.lock:
                        if queue.generation != expected_gen or not queue.active:
                            raise HomeAssistantError("Playback cancelled") from None
                        queue.index += 1
                    continue

                # Re-acquire lock and verify generation + runtime status BEFORE touching player!
                async with queue.lock:
                    if queue.generation != expected_gen or not queue.active or runtime.unloading:
                        if grant_id:
                            runtime.proxy_store.revoke_grant(grant_id)
                        raise HomeAssistantError("Playback cancelled")

                    artwork_url = item.external_artwork_url
                    if not artwork_url and item.artwork_path:
                        artwork_url = build_artwork_url_from_path(
                            self._hass, entry, runtime.proxy_store, item.artwork_path
                        )

                    queue.current_grant_id = grant_id
                    queue.current_external_url = ext_url
                    queue.current_artwork_url = artwork_url
                    queue.current_listen_id = str(uuid4())
                    queue.started_at_utc = datetime.now(UTC)
                    queue.play_started_mono = None
                    queue.accumulated_play_ms = 0
                    queue.history_recorded = False
                    queue.seen_playing = False
                    queue.playing_event = asyncio.Event()
                    queue.item_started_mono = time.monotonic()

                    content_type = "music" if item.kind == "track" else "audio"
                    metadata: dict[str, Any] = {
                        "metadataType": 3,
                        "title": item.title,
                        "artist": item.artist,
                        "albumName": item.album,
                    }
                    if artwork_url:
                        metadata["images"] = [{"url": artwork_url}]

                    extra_data: dict[str, Any] = (
                        {"metadata": metadata, "thumb": artwork_url} if artwork_url else {"metadata": metadata}
                    )
                    # Bypass HA ESPHome ffmpeg_proxy live transcoding so ESPHome media players
                    # stream directly without start-of-track audio artifacts.
                    if self._is_esphome_player(target_entity_id):
                        extra_data["bypass_proxy"] = True

                    service_data: dict[str, Any] = {
                        ATTR_ENTITY_ID: target_entity_id,
                        ATTR_MEDIA_CONTENT_ID: media_url,
                        ATTR_MEDIA_CONTENT_TYPE: content_type,
                        ATTR_MEDIA_EXTRA: extra_data,
                    }

                # Call play_media outside lock; re-verify generation immediately after.
                try:
                    await self._hass.services.async_call(
                        MEDIA_PLAYER_DOMAIN,
                        SERVICE_PLAY_MEDIA,
                        service_data,
                        blocking=True,
                        context=context,
                    )
                except asyncio.CancelledError:
                    if grant_id:
                        runtime.proxy_store.revoke_grant(grant_id)
                    raise HomeAssistantError("Playback cancelled") from None

                async with queue.lock:
                    if queue.generation != expected_gen or not queue.active:
                        if grant_id:
                            runtime.proxy_store.revoke_grant(grant_id)
                        raise HomeAssistantError("Playback interrupted")

                    if self._is_esphome_player(target_entity_id):
                        cur_state = self._hass.states.get(target_entity_id)
                        if cur_state is not None and cur_state.state == MediaPlayerState.PLAYING:
                            queue.seen_playing = True
                            queue.playing_event.set()
                            if queue.play_started_mono is None:
                                queue.play_started_mono = time.monotonic()

                    if item.resume_position_ms > 0:
                        queue.seek_task = self._hass.async_create_background_task(
                            self._async_seek_when_playing(queue, expected_gen, item.resume_position_ms / 1000.0),
                            name=f"apertonodo_seek_{queue.owner_key}",
                        )

                    if (
                        queue.auto_continue_mode in (AUTO_CONTINUE_MIX, AUTO_CONTINUE_ARTIST)
                        and queue.seed_artist
                        and (len(queue.items) - queue.index) <= _MIX_REPLENISH_THRESHOLD
                        and (queue.mix_task is None or queue.mix_task.done())
                    ):
                        queue.mix_task = self._hass.async_create_background_task(
                            self._async_replenish_mix(queue, expected_gen),
                            name=f"apertonodo_mix_{queue.owner_key}",
                        )

                    if queue.index + 1 < len(queue.items):
                        next_item = queue.items[queue.index + 1]
                        if next_item.kind == "track" and next_item.track_id and not next_item.prepared_token:
                            queue.prefetch_task = self._hass.async_create_background_task(
                                self._async_prefetch_next(queue, expected_gen, next_item, prefer),
                                name=f"apertonodo_prefetch_{queue.owner_key}",
                            )

                    if item.kind in ("podcast", "book_part"):
                        queue.progress_task = self._hass.async_create_background_task(
                            self._async_periodic_progress(queue, expected_gen, item),
                            name=f"apertonodo_progress_{queue.owner_key}",
                        )

                    async_dispatcher_send(self._hass, SIGNAL_QUEUE_UPDATED, queue.target_entity_id)
                    return item

            async with queue.lock:
                if queue.generation == expected_gen:
                    self._release_locked(queue)
            raise HomeAssistantError(f"Unable to start playback after {skips} skipped item(s): {last_error}")
        finally:
            async with queue.lock:
                if queue.resolve_task is current_task:
                    queue.resolve_task = None

    async def _resolve_item(
        self,
        entry: Any,
        runtime: ApertonodoRuntimeData,
        item: QueueItem,
        *,
        prefer: str | None,
    ) -> tuple[str, str, str | None, str | None]:
        """Resolve item into (playable_url, mime_type, grant_id_or_None, external_url_or_None)."""
        if runtime.unloading:
            raise RuntimeError("Entry is unloading")

        if item.kind == "podcast":
            if not _is_valid_external_audio_url(item.audio_url):
                raise ValueError("Invalid podcast audio URL")
            assert item.audio_url is not None
            return (
                item.audio_url.strip(),
                item.audio_type or "audio/mpeg",
                None,
                item.audio_url.strip(),
            )

        if item.kind == "book_part":
            if not item.book_id or not item.book_part:
                raise ValueError("Missing book_id or book_part")
            data = await runtime.client.book_play(item.book_id, item.book_part)
            if runtime.unloading:
                raise RuntimeError("Entry is unloading")
            token = str(data["token"])
            mime = "audio/mpeg"
            grant, ttl = runtime.proxy_store.issue_stream_grant(
                entry.entry_id,
                runtime.runtime_id,
                token,
                duration_ms=item.duration_ms,
                mime_hint=mime,
            )
            url = build_signed_proxy_url(self._hass, entry, f"{PROXY_STREAM_PATH_PREFIX}{grant.grant_id}", ttl)
            return url, mime, grant.grant_id, None

        if not item.track_id:
            raise ValueError("Missing track_id")

        if item.prepared_token and item.prepared_state == "resolved":
            token = item.prepared_token
            mime = item.prepared_mime
            item.prepared_token = None
            item.prepared_state = None
        else:
            data = await runtime.client.playback(item.track_id, prepare=False, prefer=prefer)
            if runtime.unloading:
                raise RuntimeError("Entry is unloading")
            token = str(data["token"])
            mime = _infer_mime(data.get("audio"))
            track_info = data.get("track")
            if isinstance(track_info, dict):
                if not item.duration_ms and track_info.get("duration_ms"):
                    item.duration_ms = int(track_info["duration_ms"])
                if not item.artwork_path and track_info.get("artwork_url"):
                    item.artwork_path = str(track_info["artwork_url"])

        grant, ttl = runtime.proxy_store.issue_stream_grant(
            entry.entry_id,
            runtime.runtime_id,
            token,
            duration_ms=item.duration_ms,
            mime_hint=mime,
        )
        url = build_signed_proxy_url(self._hass, entry, f"{PROXY_STREAM_PATH_PREFIX}{grant.grant_id}", ttl)
        return url, mime, grant.grant_id, None

    async def _async_replenish_mix(self, queue: PlayerQueue, expected_gen: int) -> None:
        """Background auto-continuation: append artist top tracks and similar artists' tracks."""
        async with queue.lock:
            if queue.generation != expected_gen or not queue.active:
                return
            entry_id = queue.entry_id
            mode = queue.auto_continue_mode
            seed = queue.seed_artist
            seen_ids = set(queue.seen_track_ids)
            seen_keys = set(queue.seen_title_keys)
        if not seed or mode not in (AUTO_CONTINUE_MIX, AUTO_CONTINUE_ARTIST):
            return

        resolved = self._get_runtime(entry_id)
        if resolved is None:
            return
        entry, runtime = resolved
        if runtime.unloading:
            return

        artist_tracks: list[tuple[dict[str, Any], str]] = []
        similar_tracks: list[tuple[dict[str, Any], str]] = []
        try:
            art_data = await runtime.client.artist(name=seed)
            if isinstance(art_data, dict):
                artist_tracks.extend((t, seed) for t in (art_data.get("top_tracks") or []) if isinstance(t, dict))
                if mode == AUTO_CONTINUE_MIX:
                    sims = [
                        str(s.get("name") or "").strip()
                        for s in (art_data.get("similar") or [])
                        if isinstance(s, dict) and str(s.get("name") or "").strip()
                    ]
                    random.shuffle(sims)
                    for sim_name in sims[:3]:
                        try:
                            s_songs = await runtime.client.artist_songs(name=sim_name, limit=8)
                        except ApertonodoError as err:
                            _LOGGER.debug("Auto-mix skipped similar artist '%s': %s", sim_name, type(err).__name__)
                            continue
                        similar_tracks.extend((s, sim_name) for s in s_songs if isinstance(s, dict))
            has_unseen_artist = any(
                str(t.get("id") or "").strip() not in seen_ids
                and _title_key(str(t.get("title") or ""), str(t.get("artist") or t.get("artist_name") or seed))
                not in seen_keys
                for t, _ in artist_tracks
            )
            if not has_unseen_artist:
                fallback_songs = await runtime.client.artist_songs(name=seed, limit=20)
                artist_tracks.extend((t, seed) for t in fallback_songs if isinstance(t, dict))
        except asyncio.CancelledError:
            raise
        except ApertonodoError as err:
            _LOGGER.warning("Auto-mix replenish failed for '%s': %s", seed, err)
            return

        def _shuffle_studio_first(pool: list[tuple[dict[str, Any], str]]) -> list[tuple[dict[str, Any], str]]:
            studio, live = [], []
            for entry_pair in pool:
                tr = entry_pair[0]
                meta = f"{tr.get('title') or ''} {tr.get('album') or tr.get('album_title') or ''}".lower()
                if any(tok in meta for tok in ("live", "concert", "unplugged", "концерт", "вживую")):
                    live.append(entry_pair)
                else:
                    studio.append(entry_pair)
            random.shuffle(studio)
            random.shuffle(live)
            return studio + live

        artist_tracks = _shuffle_studio_first(artist_tracks)
        similar_tracks = _shuffle_studio_first(similar_tracks)

        merged: list[tuple[dict[str, Any], str]] = []
        if mode == AUTO_CONTINUE_MIX and similar_tracks:
            ai = 0
            si = 0
            while len(merged) < _MIX_CANDIDATE_CAP and (ai < len(artist_tracks) or si < len(similar_tracks)):
                for _ in range(2):
                    if ai < len(artist_tracks) and len(merged) < _MIX_CANDIDATE_CAP:
                        merged.append(artist_tracks[ai])
                        ai += 1
                for _ in range(2):
                    if si < len(similar_tracks) and len(merged) < _MIX_CANDIDATE_CAP:
                        merged.append(similar_tracks[si])
                        si += 1
        else:
            merged = artist_tracks[:_MIX_CANDIDATE_CAP]

        candidates: list[QueueItem] = []
        for track, fallback_artist in merged:
            tid = str(track.get("id") or "").strip()
            title = str(track.get("title") or "").strip()
            artist = str(track.get("artist") or track.get("artist_name") or fallback_artist).strip()
            tkey = _title_key(title, artist)
            if not tid or not title or tid in seen_ids or tkey in seen_keys:
                continue
            seen_ids.add(tid)
            seen_keys.add(tkey)
            candidates.append(
                QueueItem(
                    kind="track",
                    title=title,
                    artist=artist,
                    album=str(track.get("album") or track.get("album_title") or ""),
                    duration_ms=int(track.get("duration_ms") or 0),
                    artwork_path=str(track.get("artwork_url") or "") or None,
                    track_id=tid,
                )
            )
            if len(candidates) >= _MIX_REPLENISH_TARGET:
                break

        if not candidates:
            return

        added = 0
        async with queue.lock:
            if queue.generation != expected_gen or not queue.active or queue.entry_id != entry_id or runtime.unloading:
                return
            for item in candidates:
                tkey = _title_key(item.title, item.artist)
                if (item.track_id and item.track_id in queue.seen_track_ids) or tkey in queue.seen_title_keys:
                    continue
                if item.track_id:
                    queue.seen_track_ids.add(item.track_id)
                queue.seen_title_keys.add(tkey)
                queue.items.append(item)
                added += 1
            if not added:
                return
            if queue.index + 1 < len(queue.items):
                nxt = queue.items[queue.index + 1]
                if (
                    nxt.kind == "track"
                    and nxt.track_id
                    and not nxt.prepared_token
                    and (queue.prefetch_task is None or queue.prefetch_task.done())
                ):
                    prefer_raw = entry.options.get(CONF_QUALITY_PREFER, QUALITY_AUTO)
                    prefer = prefer_raw if prefer_raw in ("lossless", "opus") else None
                    queue.prefetch_task = self._hass.async_create_background_task(
                        self._async_prefetch_next(queue, expected_gen, nxt, prefer),
                        name=f"apertonodo_prefetch_{queue.owner_key}",
                    )
            async_dispatcher_send(self._hass, SIGNAL_QUEUE_UPDATED, queue.target_entity_id)
        _LOGGER.debug("Apertonodo auto-%s queued %d continuation track(s)", mode, added)

    async def _async_prefetch_next(
        self,
        queue: PlayerQueue,
        expected_gen: int,
        next_item: QueueItem,
        prefer: str | None,
    ) -> None:
        try:
            resolved = self._get_runtime(queue.entry_id)
            if resolved is None or not next_item.track_id:
                return
            _, runtime = resolved
            data = await runtime.client.playback(next_item.track_id, prepare=True, prefer=prefer)
            async with queue.lock:
                if queue.generation != expected_gen or not queue.active or runtime.unloading:
                    return
                if data.get("state") == "resolved" and data.get("token"):
                    next_item.prepared_token = str(data["token"])
                    next_item.prepared_state = "resolved"
                    next_item.prepared_mime = _infer_mime(data.get("audio"))
        except asyncio.CancelledError:
            raise
        except ApertonodoError:
            _LOGGER.debug("Prefetch skipped for next track")

    async def _async_seek_when_playing(
        self,
        queue: PlayerQueue,
        expected_gen: int,
        position_s: float,
    ) -> None:
        try:
            await asyncio.wait_for(queue.playing_event.wait(), timeout=SEEK_WAIT_TIMEOUT_S)
            async with queue.lock:
                if queue.generation != expected_gen or not queue.active:
                    return
                target_id = queue.target_entity_id
                context = queue.context
                state = self._hass.states.get(target_id)
                if state is None or state.state != MediaPlayerState.PLAYING:
                    return
                # Verify media_content_id still matches OUR owned item before seeking!
                if not self._is_owned_state_content(queue, state.attributes.get(ATTR_MEDIA_CONTENT_ID)):
                    return
                features = int(state.attributes.get(ATTR_SUPPORTED_FEATURES) or 0)
                if not (features & MediaPlayerEntityFeature.SEEK):
                    return
            await self._hass.services.async_call(
                MEDIA_PLAYER_DOMAIN,
                "media_seek",
                {
                    ATTR_ENTITY_ID: target_id,
                    ATTR_MEDIA_SEEK_POSITION: position_s,
                },
                blocking=True,
                context=context,
            )
        except TimeoutError, asyncio.CancelledError:
            return
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Best-effort seek failed")

    async def _async_periodic_progress(
        self,
        queue: PlayerQueue,
        expected_gen: int,
        item: QueueItem,
    ) -> None:
        try:
            while True:
                await asyncio.sleep(PROGRESS_SAVE_INTERVAL_S)
                async with queue.lock:
                    if queue.generation != expected_gen or not queue.active:
                        return
                    state = self._hass.states.get(queue.target_entity_id)
                    if state is None or state.state != MediaPlayerState.PLAYING:
                        continue
                    if not self._matches_owned_content(queue, state.attributes.get(ATTR_MEDIA_CONTENT_ID)):
                        continue
                    pos_ms = self._estimate_position_ms(queue, state)
                    entry_id = queue.entry_id
                    listened_ms = queue.current_listened_ms()
                    seen = queue.seen_playing
                await self._save_progress_serialized(
                    queue,
                    entry_id,
                    item,
                    pos_ms,
                    listened_ms=listened_ms,
                    seen_playing=seen,
                    completed=False,
                    expected_gen=expected_gen,
                )
        except asyncio.CancelledError:
            return

    async def _save_progress_serialized(
        self,
        queue: PlayerQueue,
        entry_id: str,
        item: QueueItem,
        position_ms: int,
        *,
        listened_ms: int,
        seen_playing: bool,
        completed: bool,
        expected_gen: int | None = None,
    ) -> None:
        key = item.progress_key
        if key is None:
            return
        lock = queue.progress_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if expected_gen is not None and (queue.generation != expected_gen or not queue.active):
                return
            if not completed and key in queue.finalized_keys:
                return
            resolved = self._get_runtime(entry_id)
            if resolved is None:
                return
            _, runtime = resolved

            now = datetime.now(UTC)
            prev_ts = queue.last_progress_ts.get(key)
            if prev_ts is not None and now <= prev_ts:
                now = prev_ts
            queue.last_progress_ts[key] = now

            try:
                if item.kind == "podcast" and item.feed_url and item.episode_guid:
                    done = bool(
                        completed
                        and seen_playing
                        and item.duration_ms >= MIN_PODCAST_DONE_DURATION_MS
                        and listened_ms >= min(MIN_PODCAST_DONE_DURATION_MS, item.duration_ms // 2)
                    )
                    await runtime.client.update_podcast_progress(
                        item.feed_url,
                        item.episode_guid,
                        position_ms,
                        done,
                        updated_at=now,
                    )
                    if done:
                        queue.finalized_keys.add(key)
                elif item.kind == "book_part" and item.book_id and item.book_part:
                    is_last_chapter = item.book_total_parts is not None and item.book_part >= item.book_total_parts
                    finished = bool(completed and is_last_chapter and seen_playing)
                    await runtime.client.update_book_position(
                        item.book_id,
                        item.book_part,
                        position_ms,
                        finished,
                        updated_at=now,
                    )
                    if finished:
                        queue.finalized_keys.add(key)
            except ApertonodoError as err:
                # Never log progress_key (contains podcast RSS feed URL / GUID).
                _LOGGER.debug(
                    "Failed to persist %s progress: %s",
                    item.kind,
                    type(err).__name__,
                )

    def _snapshot_finalize_locked(
        self,
        queue: PlayerQueue,
        *,
        natural_end: bool,
    ) -> tuple[Any, ...] | None:
        """Capture state under queue.lock so network POST runs outside the lock."""
        item = queue.current_item
        if not queue.active or item is None:
            return None
        queue.pause_stopwatch()
        listened_ms = queue.current_listened_ms()
        state = self._hass.states.get(queue.target_entity_id)
        entry_id = queue.entry_id

        if item.kind == "track" and item.track_id and not queue.history_recorded:
            if listened_ms >= MIN_HISTORY_LISTEN_MS:
                queue.history_recorded = True
                return (
                    "history",
                    queue,
                    entry_id,
                    item,
                    listened_ms,
                    queue.current_listen_id,
                    queue.started_at_utc,
                )
            return None

        if item.kind in ("podcast", "book_part") and (queue.seen_playing or listened_ms > 0):
            pos_ms = self._estimate_position_ms(queue, state)
            return (
                "progress",
                queue,
                entry_id,
                item,
                pos_ms,
                listened_ms,
                queue.seen_playing,
                natural_end,
            )
        return None

    async def _persist_finalization(self, kind: str, *args: Any) -> None:
        if kind == "history":
            _queue, entry_id, item, listened_ms, listen_id, started_at = args
            resolved = self._get_runtime(entry_id)
            if resolved is None:
                return
            _, runtime = resolved
            try:
                await runtime.client.record_history(
                    item.track_id,
                    listened_ms,
                    artwork_url=item.artwork_path,
                    listen_id=listen_id,
                    started_at=started_at,
                )
            except ApertonodoError as err:
                _LOGGER.debug("History record failed: %s", type(err).__name__)
        elif kind == "progress":
            queue, entry_id, item, pos_ms, listened_ms, seen_playing, natural_end = args
            await self._save_progress_serialized(
                queue,
                entry_id,
                item,
                pos_ms,
                listened_ms=listened_ms,
                seen_playing=seen_playing,
                completed=natural_end,
            )

    async def _handle_player_state_change(
        self,
        owner_key: str,
        changed_entity_id: str,
        old_state: State | None,
        new_state: State | None,
    ) -> None:
        queue = self._queues.get(owner_key)
        if queue is None or new_state is None:
            return

        prev_final = None
        advance_gen: int | None = None
        pause_progress: tuple[Any, ...] | None = None

        async with queue.lock:
            if not queue.active:
                return

            new_val = new_state.state
            old_val = old_state.state if old_state is not None else None
            content_id = new_state.attributes.get(ATTR_MEDIA_CONTENT_ID)

            # Sibling entity on the same physical TV switched to external content or turned off -> release!
            if changed_entity_id != queue.target_entity_id:
                if new_val in (MediaPlayerState.OFF, "unavailable", "unknown") or (
                    new_val == MediaPlayerState.PLAYING and not self._matches_owned_content(queue, content_id)
                ):
                    prev_final = self._snapshot_finalize_locked(queue, natural_end=False)
                    self._release_locked(queue)
            elif new_val in (MediaPlayerState.OFF, "unavailable", "unknown"):
                # 1. Power off / unavailable -> immediately release ownership.
                prev_final = self._snapshot_finalize_locked(queue, natural_end=False)
                self._release_locked(queue)
            elif content_id and not self._matches_owned_content(queue, content_id):
                # 2. External content started (YouTube/Jellyfin) -> release!
                prev_final = self._snapshot_finalize_locked(queue, natural_end=False)
                self._release_locked(queue)
            elif new_val == MediaPlayerState.PLAYING:
                # 3. Confirm ownership (ESPHome players do not expose media_content_id in state).
                if self._is_owned_state_content(queue, content_id):
                    queue.seen_playing = True
                    queue.playing_event.set()
                    if queue.play_started_mono is None:
                        queue.play_started_mono = time.monotonic()
                    async_dispatcher_send(self._hass, SIGNAL_QUEUE_UPDATED, queue.target_entity_id)
            elif new_val == MediaPlayerState.PAUSED:
                # 4. Paused -> stop stopwatch and persist podcast/book progress.
                queue.pause_stopwatch()
                item = queue.current_item
                if item is not None and item.kind in ("podcast", "book_part") and queue.seen_playing:
                    pos_ms = self._estimate_position_ms(queue, new_state)
                    pause_progress = (
                        queue,
                        queue.entry_id,
                        item,
                        pos_ms,
                        queue.current_listened_ms(),
                        queue.seen_playing,
                        queue.generation,
                    )
                async_dispatcher_send(self._hass, SIGNAL_QUEUE_UPDATED, queue.target_entity_id)
            elif new_val == MediaPlayerState.IDLE and old_val in (
                MediaPlayerState.PLAYING,
                MediaPlayerState.BUFFERING,
            ):
                # 5. PLAYING/BUFFERING -> IDLE: distinguish natural end, broken stream, and manual Stop.
                id_matches = self._is_owned_state_content(queue, content_id)
                item = queue.current_item
                can_auto = self._auto_advance_allowed(queue.target_entity_id)
                is_natural = bool(
                    old_val == MediaPlayerState.PLAYING
                    and queue.seen_playing
                    and id_matches
                    and self._reached_natural_end(queue, item, new_state)
                )

                stream_failure: str | None = None
                if not is_natural and can_auto and id_matches:
                    resolved_rt = self._get_runtime(queue.entry_id)
                    if resolved_rt is not None:
                        _, rt = resolved_rt
                        stream_failure = rt.proxy_store.get_stream_failure(queue.current_grant_id)
                        if stream_failure is None:
                            eof_mono = rt.proxy_store.get_stream_eof_mono(queue.current_grant_id)
                            if eof_mono is not None and (time.monotonic() - eof_mono) <= 3.0:
                                stream_failure = "premature_eof_decoder_error"
                    if stream_failure is None and old_val == MediaPlayerState.BUFFERING and not queue.seen_playing:
                        stream_failure = "buffering_aborted"

                should_skip_broken = bool(
                    stream_failure is not None
                    and can_auto
                    and queue.index + 1 < len(queue.items)
                    and queue.consecutive_stream_failures < MAX_CONSECUTIVE_SKIP
                )

                if should_skip_broken:
                    queue.consecutive_stream_failures += 1
                    _LOGGER.warning(
                        "Auto-skipping broken Apertonodo stream (%s, attempt %d/%d) on %s: %s — %s",
                        stream_failure,
                        queue.consecutive_stream_failures,
                        MAX_CONSECUTIVE_SKIP,
                        queue.target_entity_id,
                        item.artist if item else "",
                        item.title if item else "",
                    )
                    if queue.current_grant_id:
                        resolved_rt = self._get_runtime(queue.entry_id)
                        if resolved_rt is not None:
                            resolved_rt[1].proxy_store.revoke_grant(queue.current_grant_id)
                    queue.cancel_background_tasks(include_resolve=True)
                    queue.index += 1
                    queue.generation += 1
                    advance_gen = queue.generation
                else:
                    prev_final = self._snapshot_finalize_locked(queue, natural_end=is_natural)
                    queue.cancel_background_tasks(include_resolve=True)

                    if not is_natural or not can_auto:
                        _LOGGER.info(
                            "Queue end (no auto-advance) target=%s natural=%s auto=%s "
                            "seen=%s id_match=%s fail=%s index=%d size=%d",
                            queue.target_entity_id,
                            is_natural,
                            can_auto,
                            queue.seen_playing,
                            id_matches,
                            stream_failure,
                            queue.index,
                            len(queue.items),
                        )
                        self._release_locked(queue)
                    elif queue.index + 1 < len(queue.items):
                        queue.consecutive_stream_failures = 0
                        queue.index += 1
                        queue.generation += 1
                        advance_gen = queue.generation
                    else:
                        _LOGGER.info(
                            "Queue finished (end of list) target=%s index=%d size=%d",
                            queue.target_entity_id,
                            queue.index,
                            len(queue.items),
                        )
                        self._release_locked(queue)

        if prev_final is not None:
            await self._persist_finalization(*prev_final)

        if pause_progress is not None:
            q_ref, eid, item, pos_ms, l_ms, seen, gen = pause_progress
            await self._save_progress_serialized(
                q_ref,
                eid,
                item,
                pos_ms,
                listened_ms=l_ms,
                seen_playing=seen,
                completed=False,
                expected_gen=gen,
            )

        if advance_gen is not None:
            try:
                await self._run_start_from_index(queue, advance_gen)
            except HomeAssistantError as err:
                _LOGGER.warning("Auto-advance failed for %s: %s", queue.target_entity_id, err)
