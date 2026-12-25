"""Deterministic per-device queue manager with lock-free resolve cancellation and strict ACL."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import random
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
from uuid import uuid4

from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.components.media_player import (
    ATTR_MEDIA_CONTENT_ID,
    ATTR_MEDIA_CONTENT_TYPE,
    ATTR_MEDIA_DURATION,
    ATTR_MEDIA_EXTRA,
    ATTR_MEDIA_POSITION,
    ATTR_MEDIA_POSITION_UPDATED_AT,
    SERVICE_PLAY_MEDIA,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.components.media_player import DOMAIN as MEDIA_PLAYER_DOMAIN
from homeassistant.const import ATTR_ENTITY_ID, ATTR_SUPPORTED_FEATURES, EVENT_STATE_CHANGED
from homeassistant.core import CALLBACK_TYPE, Context, Event, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError, ServiceNotFound, Unauthorized
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store

from .acl import ensure_entry_access, is_user_allowed
from .api import (
    ApertonodoAuthError,
    ApertonodoError,
)
from .const import (
    AUTO_ADVANCE_VERIFIED_PLATFORMS,
    AUTO_CONTINUE_ARTIST,
    AUTO_CONTINUE_CASCADE_ARTIST_LIMIT,
    AUTO_CONTINUE_CHOICES,
    AUTO_CONTINUE_MIX,
    AUTO_CONTINUE_OFF,
    CONF_AUTO_CONTINUE,
    CONF_QUALITY_PREFER,
    ENQUEUE_ADD,
    ENQUEUE_NEXT,
    ENQUEUE_REPLACE,
    MAX_CONSECUTIVE_SKIP,
    MIN_HISTORY_LISTEN_MS,
    MIN_PODCAST_DONE_DURATION_MS,
    PLAYBACK_INTERACTIVE_TIMEOUT,
    PLAYBACK_LAST_ITEM_TIMEOUT,
    PROGRESS_SAVE_INTERVAL_S,
    PROXY_STREAM_PATH_PREFIX,
    QUALITY_AUTO,
    REPEAT_ALL,
    REPEAT_OFF,
    REPEAT_ONE,
    RESOLVE_TOTAL_BUDGET_S,
    RESUME_POSITION_MAX_AGE_S,
    SEEK_WAIT_TIMEOUT_S,
    SIGNAL_QUEUE_UPDATED,
)
from .proxy import build_artwork_url_from_path, build_signed_proxy_url
from .seek import (
    SeekResult,
    async_execute_native_seek,
    async_execute_pulsar_seek,
    discover_pulsar_target,
    get_pulsar_status,
    supports_seek,
)

if TYPE_CHECKING:
    from . import ApertonodoRuntimeData

_LOGGER = logging.getLogger(__name__)

# Natural end tolerance: playback must be within 5s (or 10% for short clips < 50s) of known duration.
_END_TOLERANCE_MS = 5_000
_SEEK_PENDING_TIMEOUT_S = 15.0
_ESPHOME_UNKNOWN_DURATION_MIN_MS = 25_000
_MIX_REPLENISH_THRESHOLD = 2
_MIX_REPLENISH_TARGET = 15
_MIX_CANDIDATE_CAP = 20
_ON_DEMAND_REPLENISH_TIMEOUT_S = 8.0
_DLNA_SEEK_DURATION_WAIT_S = 15.0
_DLNA_SEEK_POLL_INTERVAL_S = 1.5
_DLNA_SEEK_SETTLE_S = 0.6
_DLNA_SEEK_VERIFY_DELAY_S = 1.5
_PULSAR_SEEK_READY_WAIT_S = 5.0
_PULSAR_SEEK_POLL_INTERVAL_S = 0.2
_LAST_PLAYBACK_STORE_VERSION = 1
_LAST_PLAYBACK_STORE_KEY = "apertonodo.last_playback"
_LAST_PLAYBACK_SAVE_DEBOUNCE_S = 2.0
_LAST_PLAYBACK_MAX_ITEMS = 10
_LAST_PLAYBACK_MAX_SEEN = 64
_TRANSFER_MIN_SEEK_MS = 3_000
_TRANSFER_NEAR_END_MARGIN_MS = 5_000
_START_STALE_CONTENT_GRACE_S = 12.0
_CLEAR_STOP_ECHO_WINDOW_S = 5.0
_UNATTRIBUTED_IDLE_CONFIRM_DELAY_S = 1.5
_TRANSFER_WOL_DELAY_S = 1.5
_TRANSFER_WAKE_POLL_INTERVAL_S = 0.5
_TRANSFER_WAKE_MAX_POLLS = 32
_MAC_RE = re.compile(r"^([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$")


def area_id_for_entity(hass: HomeAssistant, entity_id: str | None) -> str | None:
    """Return effective Home Assistant area_id for an entity (entity override or parent device)."""
    if not entity_id:
        return None
    ent_reg = er.async_get(hass)
    reg_entry = ent_reg.async_get(entity_id)
    if reg_entry is None:
        return None
    if reg_entry.area_id:
        return reg_entry.area_id
    if reg_entry.device_id:
        dev_reg = dr.async_get(hass)
        dev_entry = dev_reg.async_get(reg_entry.device_id)
        if dev_entry is not None and dev_entry.area_id:
            return dev_entry.area_id
    return None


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

    def to_snapshot_dict(self) -> dict[str, Any]:
        """Serialize item for last-playback persistence (omits ephemeral stream tokens)."""
        return {
            "kind": self.kind,
            "title": self.title,
            "artist": self.artist,
            "album": self.album,
            "duration_ms": self.duration_ms,
            "artwork_path": self.artwork_path,
            "external_artwork_url": self.external_artwork_url,
            "track_id": self.track_id,
            "feed_url": self.feed_url,
            "episode_guid": self.episode_guid,
            "audio_url": self.audio_url,
            "audio_type": self.audio_type,
            "book_id": self.book_id,
            "book_part": self.book_part,
            "book_total_parts": self.book_total_parts,
        }

    @classmethod
    def from_snapshot_dict(cls, data: Any) -> QueueItem | None:
        """Deserialize a QueueItem from persisted snapshot data."""
        if not isinstance(data, dict):
            return None
        kind = str(data.get("kind") or "")
        title = str(data.get("title") or "").strip()
        if kind not in ("track", "podcast", "book_part") or not title:
            return None
        track_id = str(data.get("track_id") or "").strip() or None
        audio_url = str(data.get("audio_url") or "").strip() or None
        book_id = str(data.get("book_id") or "").strip() or None
        if kind == "track" and not track_id:
            return None
        if kind == "podcast" and not audio_url:
            return None
        if kind == "book_part" and not book_id:
            return None
        try:
            duration_ms = max(0, int(data.get("duration_ms") or 0))
        except TypeError, ValueError:
            duration_ms = 0
        book_part = data.get("book_part")
        book_total = data.get("book_total_parts")
        return cls(
            kind=kind,
            title=title,
            artist=str(data.get("artist") or ""),
            album=str(data.get("album") or ""),
            duration_ms=duration_ms,
            artwork_path=str(data["artwork_path"]) if data.get("artwork_path") else None,
            external_artwork_url=str(data["external_artwork_url"]) if data.get("external_artwork_url") else None,
            track_id=track_id,
            feed_url=str(data["feed_url"]) if data.get("feed_url") else None,
            episode_guid=str(data["episode_guid"]) if data.get("episode_guid") else None,
            audio_url=audio_url,
            audio_type=str(data["audio_type"]) if data.get("audio_type") else None,
            book_id=book_id,
            book_part=int(book_part) if isinstance(book_part, int) else None,
            book_total_parts=int(book_total) if isinstance(book_total, int) else None,
        )


@dataclass
class LastPlaybackSnapshot:
    """Persisted per-account last playback state for 'resume music' after stop/restart."""

    entry_id: str
    items: list[QueueItem]
    position_ms: int = 0
    saved_at_epoch: float = 0.0
    auto_continue_mode: str = AUTO_CONTINUE_OFF
    seed_artist: str | None = None
    seed_genre_id: str | None = None
    cascade_artist_limit: int = 0
    seen_track_ids: list[str] = field(default_factory=list)
    seen_title_keys: list[str] = field(default_factory=list)
    repeat_mode: str = REPEAT_OFF
    last_target_entity_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "items": [it.to_snapshot_dict() for it in self.items[:_LAST_PLAYBACK_MAX_ITEMS]],
            "position_ms": max(0, int(self.position_ms)),
            "saved_at_epoch": float(self.saved_at_epoch),
            "auto_continue_mode": self.auto_continue_mode,
            "seed_artist": self.seed_artist,
            "seed_genre_id": self.seed_genre_id,
            "cascade_artist_limit": max(0, int(self.cascade_artist_limit)),
            "seen_track_ids": list(self.seen_track_ids)[-_LAST_PLAYBACK_MAX_SEEN:],
            "seen_title_keys": list(self.seen_title_keys)[-_LAST_PLAYBACK_MAX_SEEN:],
            "repeat_mode": self.repeat_mode,
            "last_target_entity_id": self.last_target_entity_id,
        }

    @classmethod
    def from_dict(cls, data: Any) -> LastPlaybackSnapshot | None:
        if not isinstance(data, dict):
            return None
        entry_id = str(data.get("entry_id") or "").strip()
        raw_items = data.get("items")
        if not entry_id or not isinstance(raw_items, list):
            return None
        items = [
            it for raw in raw_items[:_LAST_PLAYBACK_MAX_ITEMS] if (it := QueueItem.from_snapshot_dict(raw)) is not None
        ]
        if not items:
            return None
        ac = str(data.get("auto_continue_mode") or AUTO_CONTINUE_OFF)
        if ac not in AUTO_CONTINUE_CHOICES:
            ac = AUTO_CONTINUE_OFF
        rep = str(data.get("repeat_mode") or REPEAT_OFF)
        if rep not in (REPEAT_OFF, REPEAT_ONE, REPEAT_ALL):
            rep = REPEAT_OFF
        try:
            pos_ms = max(0, int(data.get("position_ms") or 0))
        except TypeError, ValueError:
            pos_ms = 0
        try:
            saved_at = float(data.get("saved_at_epoch") or 0.0)
        except TypeError, ValueError:
            saved_at = 0.0
        try:
            cascade_lim = max(0, int(data.get("cascade_artist_limit") or 0))
        except TypeError, ValueError:
            cascade_lim = 0
        raw_seen_ids = data.get("seen_track_ids")
        raw_seen_keys = data.get("seen_title_keys")
        seen_ids = (
            [str(x) for x in raw_seen_ids if isinstance(x, str)][-_LAST_PLAYBACK_MAX_SEEN:]
            if isinstance(raw_seen_ids, list)
            else []
        )
        seen_keys = (
            [str(x) for x in raw_seen_keys if isinstance(x, str)][-_LAST_PLAYBACK_MAX_SEEN:]
            if isinstance(raw_seen_keys, list)
            else []
        )
        return cls(
            entry_id=entry_id,
            items=items,
            position_ms=pos_ms,
            saved_at_epoch=saved_at,
            auto_continue_mode=ac,
            seed_artist=str(data["seed_artist"]) if data.get("seed_artist") else None,
            seed_genre_id=str(data["seed_genre_id"]) if data.get("seed_genre_id") else None,
            cascade_artist_limit=cascade_lim,
            seen_track_ids=seen_ids,
            seen_title_keys=seen_keys,
            repeat_mode=rep,
            last_target_entity_id=str(data.get("last_target_entity_id") or ""),
        )


@dataclass(slots=True)
class _ClearStopEcho:
    """Record of an explicit transport stop issued by async_clear(stop_if_active=True)."""

    stopped_mono: float
    content_ids: set[str]
    grant_id: str | None


@dataclass
class PlayerQueue:
    """Per-physical-device playback state with monotonic generation guard."""

    owner_key: str
    target_entity_id: str
    entry_id: str = ""
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    generation: int = 0
    session_id: str = ""
    queue_revision: int = 0
    play_id: int = 0
    pulsar_play_id: int | None = None
    pulsar_boot_id: str = ""
    active: bool = False
    items: list[QueueItem] = field(default_factory=list)
    index: int = 0
    shuffle: bool = False
    repeat_mode: str = REPEAT_OFF
    repeat_error_retries: int = 0
    current_grant_id: str | None = None
    current_external_url: str | None = None
    current_artwork_url: str | None = None
    current_listen_id: str | None = None
    started_at_utc: datetime | None = None
    play_started_mono: float | None = None
    accumulated_play_ms: int = 0
    position_anchor_ms: int = 0
    position_anchor_listened_ms: int = 0
    position_confirmed: bool = False
    seek_confirmed_at_utc: datetime | None = None
    seek_revision: int = 0
    seek_pending: bool = False
    seek_pending_since_mono: float = 0.0
    manual_stop: bool = False
    clear_echo_idle_seen: bool = False
    history_recorded: bool = False
    seen_playing: bool = False
    observed_duration_ms: int = 0
    playing_event: asyncio.Event = field(default_factory=asyncio.Event)
    item_started_mono: float = 0.0
    play_media_in_flight: bool = False
    stale_content_id_before_start: str | None = None
    context: Context | None = None
    resolve_task: asyncio.Task[Any] | None = None
    prefetch_task: asyncio.Task[None] | None = None
    seek_task: asyncio.Task[None] | None = None
    progress_unsub: CALLBACK_TYPE | None = None
    mix_task: asyncio.Task[None] | None = None
    idle_confirm_task: asyncio.Task[None] | None = None
    auto_continue_mode: str = AUTO_CONTINUE_OFF
    seed_artist: str | None = None
    seed_genre_id: str | None = None
    cascade_artist_limit: int = 0
    stop_competing_on_start: bool = False
    exclude_competing_owner_key: str | None = None
    replenish_outcome: str = ""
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
        if self.progress_unsub is not None:
            self.progress_unsub()
            self.progress_unsub = None
        attrs = (
            ("resolve_task", "prefetch_task", "seek_task", "mix_task", "idle_confirm_task")
            if include_resolve
            else ("prefetch_task", "seek_task", "mix_task", "idle_confirm_task")
        )
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        for attr in attrs:
            task: asyncio.Task[Any] | None = getattr(self, attr)
            if task is not None and not task.done() and task is not current:
                task.cancel()
            setattr(self, attr, None)

    def cancel_idle_confirm_task(self) -> None:
        """Cancel any pending deferred unattributed-IDLE confirmation task."""
        task = self.idle_confirm_task
        if task is not None and not task.done():
            try:
                current = asyncio.current_task()
            except RuntimeError:
                current = None
            if task is not current:
                task.cancel()
        self.idle_confirm_task = None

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

    def estimated_anchor_position_ms(self, duration_ms: int = 0) -> int:
        """Return current playback position derived from anchor + listened delta since anchor (1x speed)."""
        delta_ms = max(0, self.current_listened_ms() - self.position_anchor_listened_ms)
        pos = max(0, self.position_anchor_ms + delta_ms)
        if duration_ms > 0:
            return min(pos, duration_ms)
        return pos

    def begin_seek(self) -> int:
        """Pause stopwatch and mark an in-flight seek so transient IDLE cannot finalize/skip."""
        self.pause_stopwatch()
        self.seek_pending = True
        self.seek_pending_since_mono = time.monotonic()
        self.seek_revision += 1
        return self.seek_revision

    def apply_confirmed_seek(
        self,
        actual_position_ms: int,
        *,
        duration_ms: int = 0,
        resume_stopwatch: bool = False,
    ) -> None:
        """Anchor playback position to a confirmed seek target without inflating listened_ms."""
        self.pause_stopwatch()
        clamped = max(0, int(actual_position_ms))
        if duration_ms > 0:
            clamped = min(clamped, duration_ms)
        self.position_anchor_ms = clamped
        self.position_anchor_listened_ms = self.current_listened_ms()
        self.position_confirmed = True
        self.seek_confirmed_at_utc = datetime.now(UTC)
        self.seek_revision += 1
        self.seek_pending = False
        self.seek_pending_since_mono = 0.0
        if resume_stopwatch:
            self.play_started_mono = time.monotonic()

    def end_seek(self, *, resume_stopwatch: bool = False) -> None:
        """Clear pending seek flag (e.g. rejected/failed/timed out) without mutating anchor."""
        self.seek_pending = False
        self.seek_pending_since_mono = 0.0
        if resume_stopwatch and self.play_started_mono is None:
            self.play_started_mono = time.monotonic()

    def is_seek_pending_active(self, *, player_state: str | None = None) -> bool:
        """Return True while a seek is in flight and has not exceeded its safety timeout.

        On expiry, resumes stopwatch if player is currently PLAYING so listened_ms never freezes.
        """
        if not self.seek_pending:
            return False
        if (time.monotonic() - self.seek_pending_since_mono) >= _SEEK_PENDING_TIMEOUT_S:
            self.seek_pending = False
            self.seek_pending_since_mono = 0.0
            if player_state == MediaPlayerState.PLAYING and self.play_started_mono is None:
                self.play_started_mono = time.monotonic()
            return False
        return True


class QueueManager:
    """Domain-wide queue orchestrator enforcing single ownership per physical device and strict ACL."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._queues: dict[str, PlayerQueue] = {}  # owner_key -> PlayerQueue
        self._listeners: dict[str, Callable[[], None]] = {}  # owner_key -> unsub
        self._request_gens: dict[str, int] = {}  # owner_key -> monotonic pre-HTTP play request gen
        self._area_locks: dict[str, asyncio.Lock] = {}  # area_id -> serialized switch lock
        self._last_clear_stop: dict[str, _ClearStopEcho] = {}  # owner_key -> recent clear_queue stop echo
        self._last_playback: dict[str, LastPlaybackSnapshot] = {}  # entry_id -> last snapshot
        self._last_playback_loaded: bool = False
        self._last_playback_load_ok: bool = False
        self._last_playback_load_lock = asyncio.Lock()
        self._last_playback_save_lock = asyncio.Lock()
        self._last_playback_save_task: asyncio.Task[None] | None = None
        self._last_playback_store: Store[dict[str, Any]] = Store(
            hass, _LAST_PLAYBACK_STORE_VERSION, _LAST_PLAYBACK_STORE_KEY
        )

    async def _ensure_last_playback_loaded(self) -> bool:
        """Lazy-load and merge persisted last-playback snapshots from HA storage once.

        Returns True iff disk state was safely read (so subsequent saves cannot clobber other accounts).
        """
        if self._last_playback_loaded and self._last_playback_load_ok:
            return True
        async with self._last_playback_load_lock:
            if self._last_playback_loaded and self._last_playback_load_ok:
                return True
            try:
                raw = await self._last_playback_store.async_load()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Failed to load last playback store: %s", type(err).__name__)
                return False
            if isinstance(raw, dict):
                entries = raw.get("entries")
                if isinstance(entries, dict):
                    for eid, payload in entries.items():
                        if not isinstance(eid, str) or eid in self._last_playback:
                            continue
                        try:
                            snap = LastPlaybackSnapshot.from_dict(payload)
                        except Exception as err:  # noqa: BLE001
                            _LOGGER.debug("Skipping malformed last playback entry %s: %s", eid, type(err).__name__)
                            continue
                        if snap is not None and snap.entry_id == eid:
                            self._last_playback[eid] = snap
            self._last_playback_loaded = True
            self._last_playback_load_ok = True
            return True

    def _serialize_last_playback_store(self) -> dict[str, Any]:
        return {"entries": {eid: snap.to_dict() for eid, snap in self._last_playback.items()}}

    async def _async_save_last_playback(self) -> None:
        """Load-merge existing disk snapshots BEFORE writing so other entry_ids are never erased."""
        async with self._last_playback_save_lock:
            loaded_ok = await self._ensure_last_playback_loaded()
            if not loaded_ok:
                return
            try:
                await self._last_playback_store.async_save(self._serialize_last_playback_store())
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Failed to save last playback store: %s", type(err).__name__)

    def _schedule_save_last_playback(self) -> None:
        """Debounced safe save that always runs load-before-save merge."""
        prev = self._last_playback_save_task
        if prev is not None and not prev.done():
            prev.cancel()

        async def _debounced_save() -> None:
            try:
                if _LAST_PLAYBACK_SAVE_DEBOUNCE_S > 0:
                    await asyncio.sleep(_LAST_PLAYBACK_SAVE_DEBOUNCE_S)
                await self._async_save_last_playback()
            except asyncio.CancelledError:
                return

        self._last_playback_save_task = self._hass.async_create_background_task(
            _debounced_save(),
            name="apertonodo_save_last_playback",
        )

    def _capture_last_playback_locked(
        self,
        queue: PlayerQueue,
        *,
        save_now: bool = False,
        position_ms_override: int | None = None,
    ) -> bool:
        """Record current queue snapshot for 'resume music' after stop/restart. Must hold queue.lock."""
        if not queue.active or not queue.items or not queue.entry_id:
            return False
        cur = queue.current_item
        if cur is None:
            return False
        if position_ms_override is not None:
            pos_ms = max(0, int(position_ms_override))
        elif cur.resume_position_ms > 0 and not queue.position_confirmed:
            # Never shift an intended resume bookmark (neither to ~0 nor to stale high telemetry)
            # while the initial seek has not been confirmed yet.
            pos_ms = int(cur.resume_position_ms)
        else:
            st = self._hass.states.get(queue.target_entity_id)
            est_ms = self._estimate_position_ms_optional(queue, st)
            pos_ms = est_ms if est_ms is not None else queue.estimated_anchor_position_ms()
        if cur.kind == "track" and cur.duration_ms > 0 and pos_ms >= cur.duration_ms - 5_000:
            pos_ms = 0
        tail = [
            replace(it, resume_position_ms=0, prepared_token=None, prepared_state=None)
            for it in queue.items[queue.index : queue.index + _LAST_PLAYBACK_MAX_ITEMS]
        ]
        if not tail:
            return False
        self._last_playback[queue.entry_id] = LastPlaybackSnapshot(
            entry_id=queue.entry_id,
            items=tail,
            position_ms=max(0, int(pos_ms)),
            saved_at_epoch=time.time(),
            auto_continue_mode=queue.auto_continue_mode,
            seed_artist=queue.seed_artist,
            seed_genre_id=queue.seed_genre_id,
            cascade_artist_limit=queue.cascade_artist_limit,
            seen_track_ids=list(queue.seen_track_ids)[-_LAST_PLAYBACK_MAX_SEEN:],
            seen_title_keys=list(queue.seen_title_keys)[-_LAST_PLAYBACK_MAX_SEEN:],
            repeat_mode=queue.repeat_mode,
            last_target_entity_id=queue.target_entity_id,
        )
        if not save_now:
            self._schedule_save_last_playback()
        return True

    async def _async_wake_target_if_needed(
        self,
        target_entity_id: str,
        *,
        wake_remote: str | None = None,
        wake_mac: str | None = None,
        wake_broadcast: str | None = None,
        context: Context | None = None,
    ) -> None:
        """Wake an offline/unavailable target via Wake-on-LAN and/or remote entity."""
        clean_mac = wake_mac.strip() if wake_mac else ""
        if clean_mac and not _MAC_RE.match(clean_mac):
            raise HomeAssistantError("Invalid wake_mac format")
        clean_broadcast = ""
        if wake_broadcast and wake_broadcast.strip():
            raw_bc = wake_broadcast.strip()
            try:
                clean_broadcast = str(ipaddress.IPv4Address(raw_bc))
            except ValueError as err:
                raise HomeAssistantError("Invalid wake_broadcast IPv4 address") from err
        if not clean_mac and not wake_remote:
            return
        st = self._hass.states.get(target_entity_id)
        if st is not None and st.state not in (MediaPlayerState.OFF, "unavailable", "unknown"):
            return
        if clean_mac:
            wol_payloads: list[dict[str, Any]] = []
            if clean_broadcast:
                wol_payloads.append({"mac": clean_mac, "broadcast_address": clean_broadcast, "broadcast_port": 9})
                wol_payloads.append({"mac": clean_mac, "broadcast_address": clean_broadcast, "broadcast_port": 7})
            wol_payloads.append({"mac": clean_mac})
            for wol_data in wol_payloads:
                try:
                    await self._hass.services.async_call(
                        "wake_on_lan",
                        "send_magic_packet",
                        wol_data,
                        blocking=False,
                        context=context,
                    )
                except (HomeAssistantError, ServiceNotFound) as err:
                    _LOGGER.debug("Wake-on-LAN call skipped for %s: %s", target_entity_id, type(err).__name__)
                    break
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

    def _area_lock(self, area_id: str) -> asyncio.Lock:
        """Return per-area lock used to serialize competing playback handoffs in one room."""
        return self._area_locks.setdefault(area_id, asyncio.Lock())

    def find_active_area_player(
        self,
        area_id: str,
        *,
        context: Context | None = None,
        entry_id: str | None = None,
        exclude_owner_key: str | None = None,
    ) -> str | None:
        """Find the active (playing or paused) accessible Apertonodo player in a given HA Area."""
        if not area_id:
            return None
        user_id = context.user_id if context is not None else None
        best_entity: str | None = None
        best_score: tuple[int, int, float] = (-1, -1, -1.0)
        for q in self._queues.values():
            if not q.active or not q.items or not q.entry_id:
                continue
            if exclude_owner_key and q.owner_key == exclude_owner_key:
                continue
            if area_id_for_entity(self._hass, q.target_entity_id) != area_id:
                continue
            owner_entry = self._hass.config_entries.async_get_entry(q.entry_id)
            if owner_entry is None or not is_user_allowed(owner_entry, user_id):
                continue
            st = self._hass.states.get(q.target_entity_id)
            st_val = st.state if st is not None else ""
            if st_val == MediaPlayerState.PLAYING:
                state_rank = 3
            elif st_val == MediaPlayerState.BUFFERING:
                state_rank = 2
            elif st_val == MediaPlayerState.PAUSED:
                state_rank = 1
            else:
                continue
            same_entry = 1 if (entry_id and q.entry_id == entry_id) else 0
            score = (state_rank, same_entry, q.item_started_mono)
            if score > best_score:
                best_score = score
                best_entity = q.target_entity_id
        return best_entity

    def _competing_unmanaged_audio_players_in_area(
        self,
        area_id: str,
        *,
        keep_owner_key: str,
        exclude_owner_key: str | None = None,
        managed_targets: set[str] | None = None,
    ) -> list[str]:
        """Return active unmanaged ESPHome audio speakers in the same HA Area (e.g. quick radio on Mini 2).

        Strictly limited to ESPHome audio speakers so normal TV channel watching (Android TV / DLNA / Cast)
        is never interrupted when music starts on a speaker in the same room.
        """
        ent_reg = er.async_get(self._hass)
        skip_targets = managed_targets or set()
        result: list[str] = []
        seen_owners: set[str] = set()
        for reg_entry in list(ent_reg.entities.values()):
            if reg_entry.domain != MEDIA_PLAYER_DOMAIN or reg_entry.platform != "esphome":
                continue
            eid = reg_entry.entity_id
            if eid in skip_targets:
                continue
            owner_key = self._owner_key_for_entity(eid)
            if owner_key == keep_owner_key or owner_key in seen_owners:
                continue
            if exclude_owner_key and owner_key == exclude_owner_key:
                continue
            if area_id_for_entity(self._hass, eid) != area_id:
                continue
            st = self._hass.states.get(eid)
            if st is None or st.state not in (
                MediaPlayerState.PLAYING,
                MediaPlayerState.PAUSED,
                MediaPlayerState.BUFFERING,
            ):
                continue
            seen_owners.add(owner_key)
            result.append(eid)
        return result

    async def _async_check_area_competing_permissions(
        self,
        area_id: str,
        *,
        keep_owner_key: str,
        exclude_owner_key: str | None = None,
        context: Context | None = None,
    ) -> None:
        """Ensure caller has ACL and HA entity control permissions for every competing player in area."""
        managed_targets: set[str] = set()
        for q in list(self._queues.values()):
            if not q.active or not q.items or q.owner_key == keep_owner_key:
                continue
            if exclude_owner_key and q.owner_key == exclude_owner_key:
                continue
            if area_id_for_entity(self._hass, q.target_entity_id) != area_id:
                continue
            managed_targets.add(q.target_entity_id)
            if not self._assert_queue_access_locked(q, context):
                raise Unauthorized(
                    context=context,
                    entity_id=q.target_entity_id,
                    permission="apertonodo_account_access",
                )
            await self._async_ensure_target_control_permission(q.target_entity_id, context)

        for eid in self._competing_unmanaged_audio_players_in_area(
            area_id,
            keep_owner_key=keep_owner_key,
            exclude_owner_key=exclude_owner_key,
            managed_targets=managed_targets,
        ):
            await self._async_ensure_target_control_permission(eid, context)

    async def _async_stop_competing_in_area(
        self,
        area_id: str,
        *,
        keep_owner_key: str,
        exclude_owner_key: str | None = None,
        context: Context | None = None,
    ) -> list[str]:
        """Stop all other active accessible Apertonodo queues and unmanaged ESPHome audio speakers in area.

        Stops transport BEFORE releasing queue ownership so a media_stop failure keeps
        the existing managed session intact and raises instead of starting a second source.
        """
        stopped: list[str] = []
        candidates = [
            q
            for q in list(self._queues.values())
            if q.active
            and q.items
            and q.owner_key != keep_owner_key
            and (not exclude_owner_key or q.owner_key != exclude_owner_key)
            and area_id_for_entity(self._hass, q.target_entity_id) == area_id
        ]
        managed_targets = {q.target_entity_id for q in candidates}
        unmanaged_audio = self._competing_unmanaged_audio_players_in_area(
            area_id,
            keep_owner_key=keep_owner_key,
            exclude_owner_key=exclude_owner_key,
            managed_targets=managed_targets,
        )
        # Verify permissions across all affected players before mutating any state.
        for comp_q in candidates:
            if not self._assert_queue_access_locked(comp_q, context):
                raise Unauthorized(
                    context=context,
                    entity_id=comp_q.target_entity_id,
                    permission="apertonodo_account_access",
                )
            await self._async_ensure_target_control_permission(comp_q.target_entity_id, context)
        for eid in unmanaged_audio:
            await self._async_ensure_target_control_permission(eid, context)

        for comp_q in candidates:
            async with comp_q.lock:
                if not comp_q.active:
                    continue
                if not self._assert_queue_access_locked(comp_q, context):
                    raise Unauthorized(
                        context=context,
                        entity_id=comp_q.target_entity_id,
                        permission="apertonodo_account_access",
                    )
                comp_target = comp_q.target_entity_id
                comp_gen = comp_q.generation

            # Stop player transport first while queue is still tracked; if stop fails on an
            # active/reachable player, keep the queue managed and abort starting the second source.
            st_comp = self._hass.states.get(comp_target)
            if st_comp is not None and st_comp.state not in (
                MediaPlayerState.IDLE,
                MediaPlayerState.OFF,
                "unavailable",
                "unknown",
            ):
                try:
                    await asyncio.wait_for(
                        self._hass.services.async_call(
                            MEDIA_PLAYER_DOMAIN,
                            "media_stop",
                            {ATTR_ENTITY_ID: comp_target},
                            blocking=True,
                            context=context,
                        ),
                        timeout=3.0,
                    )
                except (HomeAssistantError, ServiceNotFound, TimeoutError) as err:
                    raise HomeAssistantError(
                        f"Failed to stop competing player '{comp_target}' in room '{area_id}': {err}"
                    ) from err

            prev_final = None
            async with comp_q.lock:
                if not comp_q.active:
                    continue
                if comp_q.generation != comp_gen:
                    raise HomeAssistantError(
                        f"Competing player '{comp_target}' in room '{area_id}' changed playback during stop"
                    )
                prev_final = self._snapshot_finalize_locked(comp_q, natural_end=False)
                comp_q.cancel_background_tasks(include_resolve=True)
                self._request_gens[comp_q.owner_key] = self._request_gens.get(comp_q.owner_key, 0) + 1
                self._release_locked(comp_q)
            if prev_final is not None:
                await self._persist_finalization(*prev_final)
            stopped.append(comp_target)

        # Also stop unmanaged ESPHome audio speakers in the same room (e.g. direct radio on Mini 2).
        for eid in unmanaged_audio:
            try:
                await asyncio.wait_for(
                    self._hass.services.async_call(
                        MEDIA_PLAYER_DOMAIN,
                        "media_stop",
                        {ATTR_ENTITY_ID: eid},
                        blocking=True,
                        context=context,
                    ),
                    timeout=3.0,
                )
            except (HomeAssistantError, ServiceNotFound, TimeoutError) as err:
                raise HomeAssistantError(
                    f"Failed to stop competing audio player '{eid}' in room '{area_id}': {err}"
                ) from err
            stopped.append(eid)
        return stopped

    async def async_clear_area(
        self,
        area_id: str,
        *,
        context: Context | None = None,
    ) -> list[str]:
        """Stop and clear all accessible active Apertonodo queues in a room."""
        if not area_id:
            return []
        async with self._area_lock(area_id):
            return await self._async_stop_competing_in_area(area_id, keep_owner_key="", context=context)

    def begin_play_request(self, target_entity_id: str) -> int:
        """Allocate a monotonic play request generation for target BEFORE any network I/O."""
        owner_key = self._owner_key_for_entity(target_entity_id)
        gen = self._request_gens.get(owner_key, 0) + 1
        self._request_gens[owner_key] = gen
        return gen

    def current_play_request_gen(self, target_entity_id: str) -> int:
        """Read current play request generation WITHOUT invalidating in-flight replace/add requests."""
        owner_key = self._owner_key_for_entity(target_entity_id)
        return self._request_gens.get(owner_key, 0)

    def invalidate_play_requests(self, target_entity_id: str) -> None:
        """Invalidate any in-flight pre-HTTP play request for target (e.g. on Stop/Clear)."""
        owner_key = self._owner_key_for_entity(target_entity_id)
        self._request_gens[owner_key] = self._request_gens.get(owner_key, 0) + 1

    def is_play_request_current(self, target_entity_id: str, req_gen: int) -> bool:
        """Return True iff req_gen is still the latest play request for target."""
        owner_key = self._owner_key_for_entity(target_entity_id)
        return self._request_gens.get(owner_key, 0) == req_gen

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
            event_gen = queue.generation
            self._hass.async_create_background_task(
                self._handle_player_state_change(owner_key, eid, old_state, new_state, expected_gen=event_gen),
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

    async def _async_ensure_target_permission(
        self,
        target_entity_id: str,
        context: Context | None,
        policy: str = POLICY_CONTROL,
    ) -> None:
        """Verify HA entity permission on target player BEFORE reading or mutating queue state."""
        if context is None or context.user_id is None:
            return
        user = await self._hass.auth.async_get_user(context.user_id)
        if user is None or not user.permissions.check_entity(target_entity_id, policy):
            raise Unauthorized(
                context=context,
                entity_id=target_entity_id,
                permission=policy,
            )

    async def _async_ensure_target_control_permission(
        self,
        target_entity_id: str,
        context: Context | None,
    ) -> None:
        """Verify HA entity control permission on target player BEFORE mutating queue state."""
        await self._async_ensure_target_permission(target_entity_id, context, POLICY_CONTROL)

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

    def mark_manual_stop(self, target_entity_id: str) -> None:
        """Mark active queue as manually stopped so neither natural end nor broken-stream skip fires."""
        queue = self.get_queue(target_entity_id)
        if queue is not None and queue.active:
            queue.manual_stop = True
            queue.pause_stopwatch()

    def _estimate_position_ms_optional(
        self,
        queue: PlayerQueue,
        state: State | None,
        *,
        telemetry_position_ms: int | None = None,
    ) -> int | None:
        """Estimate current position in ms, distinguishing authoritative 0 from missing/reset IDLE telemetry."""
        item = queue.current_item
        duration_ms = (
            item.duration_ms
            if (item is not None and item.duration_ms > 0)
            else queue.observed_duration_ms
        )
        if telemetry_position_ms is not None and telemetry_position_ms >= 0:
            return min(telemetry_position_ms, duration_ms) if duration_ms > 0 else telemetry_position_ms
        if (state is None or state.state != MediaPlayerState.IDLE) and queue.pulsar_play_id is not None:
            pulsar_info = discover_pulsar_target(self._hass, queue.target_entity_id)
            p_state = (
                self._hass.states.get(pulsar_info.status_entity_id)
                if pulsar_info is not None and pulsar_info.status_entity_id
                else None
            )
            pulsar_stale_after_seek = queue.seek_confirmed_at_utc is not None and (
                p_state is None or p_state.last_updated <= queue.seek_confirmed_at_utc
            )
            pulsar_st = get_pulsar_status(self._hass, queue.target_entity_id) if not pulsar_stale_after_seek else None
            if (
                pulsar_st is not None
                and pulsar_st.get("s") in ("play", "pause")
                and pulsar_st.get("p") == queue.pulsar_play_id
                and (not queue.pulsar_boot_id or str(pulsar_st.get("b") or "") == queue.pulsar_boot_id)
            ):
                p_pos = pulsar_st.get("pos")
                if isinstance(p_pos, (int, float)) and p_pos >= 0:
                    p_ms = int(p_pos)
                    return min(p_ms, duration_ms) if duration_ms > 0 else p_ms
        if state is not None:
            pos = state.attributes.get(ATTR_MEDIA_POSITION)
            updated = state.attributes.get(ATTR_MEDIA_POSITION_UPDATED_AT)
            stale_after_seek = queue.seek_confirmed_at_utc is not None and (
                not isinstance(updated, datetime) or updated.astimezone(UTC) <= queue.seek_confirmed_at_utc
            )
            # On IDLE, DLNA DMR and ESPHome commonly reset media_position to 0 even at end of track.
            # On PLAYING/PAUSED/BUFFERING, 0 is an authoritative position unless it predates a confirmed seek.
            if (
                not stale_after_seek
                and isinstance(pos, (int, float))
                and pos >= 0
                and (state.state != MediaPlayerState.IDLE or pos > 0)
            ):
                ms = int(pos * 1000)
                if state.state == MediaPlayerState.PLAYING and isinstance(updated, datetime):
                    delta = (datetime.now(UTC) - updated.astimezone(UTC)).total_seconds()
                    if 0 < delta < 3600:
                        ms += int(delta * 1000)
                return min(ms, duration_ms) if duration_ms > 0 else ms
        if item is None:
            return None
        return queue.estimated_anchor_position_ms(duration_ms)

    def _estimate_position_ms(
        self,
        queue: PlayerQueue,
        state: State | None,
        *,
        telemetry_position_ms: int | None = None,
    ) -> int:
        est = self._estimate_position_ms_optional(queue, state, telemetry_position_ms=telemetry_position_ms)
        return est if est is not None else 0

    def _reached_natural_end(
        self,
        queue: PlayerQueue,
        item: QueueItem | None,
        state: State | None,
        *,
        pulsar_end_reason: str | None = None,
        stream_eof_mono: float | None = None,
    ) -> bool:
        """Distinguish true end-of-media from premature manual Stop or seek-back.

        Uses cached `observed_duration_ms` from PLAYING state (before IDLE clears media_duration)
        and falls back to stream-EOF + effective played position when backend duration_ms is 0.
        """
        if item is None or queue.manual_stop or queue.is_seek_pending_active():
            return False
        if pulsar_end_reason is not None:
            return pulsar_end_reason == "eos"
        eff_duration_ms = item.duration_ms
        if eff_duration_ms <= 0 and queue.observed_duration_ms > 0:
            eff_duration_ms = queue.observed_duration_ms
        if eff_duration_ms <= 0 and state is not None:
            raw_dur = state.attributes.get(ATTR_MEDIA_DURATION)
            if isinstance(raw_dur, (int, float)) and raw_dur > 0:
                eff_duration_ms = int(raw_dur * 1000)
        if eff_duration_ms <= 0:
            if item.kind != "track":
                return False
            effective_pos_ms = max(
                queue.current_listened_ms(),
                queue.estimated_anchor_position_ms(0),
            )
            if self._is_esphome_player(queue.target_entity_id):
                return bool(
                    effective_pos_ms >= _ESPHOME_UNKNOWN_DURATION_MIN_MS
                    or (stream_eof_mono is not None and queue.current_listened_ms() >= 5_000)
                )
            return bool(
                stream_eof_mono is not None
                and effective_pos_ms >= _ESPHOME_UNKNOWN_DURATION_MIN_MS
            )

        tol_ms = min(_END_TOLERANCE_MS, int(eff_duration_ms * 0.1))
        pos_ms = self._estimate_position_ms(queue, state)
        return pos_ms > 0 and pos_ms >= eff_duration_ms - tol_ms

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
            queue.manual_stop = True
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
        seed_genre_id: str | None = None,
        cascade_artist_limit: int = 0,
        seen_track_ids: set[str] | None = None,
        seen_title_keys: set[str] | None = None,
        expected_request_gen: int | None = None,
        preserve_session_id: str | None = None,
        preserve_repeat_mode: str | None = None,
        stop_competing_in_area: bool = True,
        exclude_competing_owner_key: str | None = None,
    ) -> QueueItem:
        """Replace device queue with items and start playback with lock-free network resolve."""
        if not items:
            raise HomeAssistantError("Nothing to play")
        if self._hass.states.get(target_entity_id) is None:
            raise HomeAssistantError(f"Target media player '{target_entity_id}' does not exist")
        await self._async_ensure_target_control_permission(target_entity_id, context)

        queue = self._get_or_create_queue(target_entity_id)
        if stop_competing_in_area:
            target_area = area_id_for_entity(self._hass, target_entity_id)
            if target_area:
                await self._async_check_area_competing_permissions(
                    target_area,
                    keep_owner_key=queue.owner_key,
                    exclude_owner_key=exclude_competing_owner_key,
                    context=context,
                )
        # Install state listener BEFORE issuing play_media to catch all transitions.
        self._ensure_listener(queue.owner_key)

        async with queue.lock:
            if expected_request_gen is not None:
                if self._request_gens.get(queue.owner_key, 0) != expected_request_gen:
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
            queue.queue_revision += 1
            queue.session_id = preserve_session_id or str(uuid4())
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
            cur_kind = ordered[queue.index].kind if ordered else "track"
            if preserve_repeat_mode in (REPEAT_ONE, REPEAT_ALL) and cur_kind not in ("podcast", "book_part"):
                queue.repeat_mode = preserve_repeat_mode
            else:
                queue.repeat_mode = REPEAT_OFF
            queue.repeat_error_retries = 0
            queue.auto_continue_mode = auto_continue_mode
            queue.seed_artist = seed_artist or (ordered[0].artist if ordered else None)
            queue.seed_genre_id = seed_genre_id
            queue.cascade_artist_limit = max(0, int(cascade_artist_limit))
            queue.stop_competing_on_start = stop_competing_in_area
            queue.exclude_competing_owner_key = exclude_competing_owner_key
            queue.replenish_outcome = ""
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
            queue.observed_duration_ms = 0
            queue.manual_stop = False
            queue.seek_pending = False
            queue.seek_pending_since_mono = 0.0
            queue.consecutive_stream_failures = 0
            queue.current_grant_id = None
            queue.current_external_url = None

        if prev_final is not None:
            await self._persist_finalization(*prev_final)

        return await self._run_start_from_index(queue, expected_gen)

    def _get_or_start_replenish_task_locked(
        self,
        queue: PlayerQueue,
        expected_gen: int,
        *,
        expected_qrev: int | None = None,
    ) -> asyncio.Task[str]:
        """Return an in-flight replenish task for this queue or start a new shared one."""
        if queue.mix_task is not None and not queue.mix_task.done():
            return queue.mix_task
        queue.mix_task = self._hass.async_create_background_task(
            self._async_replenish_mix(queue, expected_gen, expected_qrev),
            name=f"apertonodo_mix_{queue.owner_key}",
        )
        return queue.mix_task

    async def async_next(
        self,
        target_entity_id: str,
        *,
        context: Context | None = None,
        only_entry_id: str | None = None,
    ) -> QueueItem | None:
        """Advance to the next item after verifying ACL under queue.lock, replenishing on demand if needed."""
        await self._async_ensure_target_control_permission(target_entity_id, context)
        queue = self.get_queue(target_entity_id)
        if queue is None:
            return None

        replenish_task: asyncio.Task[str] | None = None
        orig_session = ""
        orig_idx = -1

        async with queue.lock:
            if not self._assert_queue_access_locked(queue, context, only_entry_id=only_entry_id):
                return None
            if (
                queue.index + 1 >= len(queue.items)
                and queue.auto_continue_mode in (AUTO_CONTINUE_MIX, AUTO_CONTINUE_ARTIST)
                and queue.repeat_mode != REPEAT_ALL
                and (queue.seed_artist or queue.seed_genre_id)
            ):
                orig_session = queue.session_id
                orig_idx = queue.index
                replenish_task = self._get_or_start_replenish_task_locked(
                    queue,
                    queue.generation,
                    expected_qrev=None,
                )

        replenish_outcome = ""
        if replenish_task is not None:
            try:
                replenish_outcome = await asyncio.wait_for(
                    asyncio.shield(replenish_task),
                    timeout=_ON_DEMAND_REPLENISH_TIMEOUT_S,
                )
            except TimeoutError:
                replenish_outcome = "error"
            except asyncio.CancelledError:
                # If THIS caller task is being cancelled, ALWAYS propagate cancellation even if
                # the shared background replenish task was cancelled concurrently.
                current_task = asyncio.current_task()
                if current_task is not None and current_task.cancelling() > 0:
                    raise
                if replenish_task.cancelled():
                    replenish_outcome = "stale"
                else:
                    raise
            except Exception:  # noqa: BLE001
                replenish_outcome = "error"

        prev_final = None
        async with queue.lock:
            if replenish_task is not None and (not queue.active or queue.session_id != orig_session):
                raise HomeAssistantError("Playback interrupted")
            if not self._assert_queue_access_locked(queue, context, only_entry_id=only_entry_id):
                return None
            if replenish_task is not None:
                if queue.index != orig_idx:
                    # Another transition (e.g. natural end) already advanced the track; avoid double-skip.
                    return queue.current_item
                if queue.index + 1 >= len(queue.items) and replenish_outcome in ("error", "stale"):
                    # Temporary failure or interrupted replenish: preserve current track and active queue!
                    raise HomeAssistantError("Could not load next track right now")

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
            if queue.index > 0 and queue.estimated_anchor_position_ms() <= 5000:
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
                queue.queue_revision += 1
                for attr in ("prefetch_task", "mix_task"):
                    task = getattr(queue, attr)
                    if task is not None and not task.done():
                        task.cancel()
                    setattr(queue, attr, None)
            async_dispatcher_send(self._hass, SIGNAL_QUEUE_UPDATED, queue.target_entity_id)

    async def async_set_repeat(
        self,
        target_entity_id: str,
        repeat: str,
        *,
        context: Context | None = None,
        only_entry_id: str | None = None,
    ) -> str:
        """Set repeat mode (off/one/all) for an active Apertonodo queue."""
        if repeat not in (REPEAT_OFF, REPEAT_ONE, REPEAT_ALL):
            raise HomeAssistantError(f"Unsupported repeat mode: {repeat}")
        await self._async_ensure_target_control_permission(target_entity_id, context)
        queue = self.get_queue(target_entity_id)
        if queue is None:
            raise HomeAssistantError("No active Apertonodo playback found")
        async with queue.lock:
            if not self._assert_queue_access_locked(queue, context, only_entry_id=only_entry_id):
                raise HomeAssistantError("No active Apertonodo playback found")
            if not queue.active or queue.current_item is None:
                raise HomeAssistantError("No active Apertonodo playback found")
            if repeat != REPEAT_OFF and queue.current_item.kind in ("podcast", "book_part"):
                raise HomeAssistantError("Repeat is not supported for podcasts or audiobooks")
            if repeat == REPEAT_ALL and any(it.kind in ("podcast", "book_part") for it in queue.items):
                raise HomeAssistantError("Repeat all is not supported for queues containing podcasts or audiobooks")
            if queue.repeat_mode == repeat:
                return queue.repeat_mode
            queue.repeat_mode = repeat
            queue.repeat_error_retries = 0
            queue.queue_revision += 1
            async_dispatcher_send(self._hass, SIGNAL_QUEUE_UPDATED, queue.target_entity_id)
            return queue.repeat_mode

    async def async_enqueue_items(
        self,
        entry_id: str,
        target_entity_id: str,
        items: list[QueueItem],
        *,
        mode: str = ENQUEUE_ADD,
        shuffle: bool = False,
        context: Context | None = None,
        expected_request_gen: int | None = None,
    ) -> QueueItem:
        """Enqueue items into an active queue ('next' or 'add'), or replace if idle / 'replace'."""
        if not items:
            raise HomeAssistantError("Nothing to enqueue")
        if mode not in (ENQUEUE_REPLACE, ENQUEUE_NEXT, ENQUEUE_ADD):
            raise HomeAssistantError(f"Unsupported enqueue mode: {mode}")
        if mode == ENQUEUE_REPLACE:
            return await self.async_play_items(
                entry_id=entry_id,
                target_entity_id=target_entity_id,
                items=items,
                shuffle=shuffle,
                context=context,
                expected_request_gen=expected_request_gen,
            )

        await self._async_ensure_target_control_permission(target_entity_id, context)
        queue = self.get_queue(target_entity_id)
        if queue is None:
            return await self.async_play_items(
                entry_id=entry_id,
                target_entity_id=target_entity_id,
                items=items,
                shuffle=shuffle,
                context=context,
                expected_request_gen=expected_request_gen,
            )

        ordered = list(items)
        if shuffle and len(ordered) > 1:
            random.shuffle(ordered)

        start_fresh = False
        async with queue.lock:
            if expected_request_gen is not None and self._request_gens.get(queue.owner_key, 0) != expected_request_gen:
                raise HomeAssistantError("Playback cancelled")
            if not queue.active or not queue.items:
                start_fresh = True
            else:
                if queue.entry_id != entry_id and not self._assert_queue_access_locked(queue, context):
                    raise Unauthorized(
                        context=context,
                        entity_id=target_entity_id,
                        permission="apertonodo_account_access",
                    )
                if mode == ENQUEUE_NEXT:
                    insert_at = queue.index + 1
                    queue.items = queue.items[:insert_at] + ordered + queue.items[insert_at:]
                else:
                    queue.items.extend(ordered)
                for it in ordered:
                    if it.track_id:
                        queue.seen_track_ids.add(it.track_id)
                    queue.seen_title_keys.add(_title_key(it.title, it.artist))
                if queue.repeat_mode == REPEAT_ALL and any(it.kind in ("podcast", "book_part") for it in ordered):
                    queue.repeat_mode = REPEAT_OFF
                queue.queue_revision += 1
                expected_gen = queue.generation
                expected_qrev = queue.queue_revision
                # Cancel stale prefetch/mix so old tasks cannot overwrite the updated queue order.
                for attr in ("prefetch_task", "mix_task"):
                    task = getattr(queue, attr)
                    if task is not None and not task.done():
                        task.cancel()
                    setattr(queue, attr, None)
                if mode == ENQUEUE_NEXT and queue.index + 1 < len(queue.items):
                    nxt = queue.items[queue.index + 1]
                    resolved = self._get_runtime(queue.entry_id)
                    if resolved is not None and nxt.kind == "track" and nxt.track_id and not nxt.prepared_token:
                        entry, _ = resolved
                        prefer_raw = entry.options.get(CONF_QUALITY_PREFER, QUALITY_AUTO)
                        prefer = prefer_raw if prefer_raw in ("lossless", "opus") else None
                        queue.prefetch_task = self._hass.async_create_background_task(
                            self._async_prefetch_next(queue, expected_gen, expected_qrev, nxt, prefer),
                            name=f"apertonodo_prefetch_{queue.owner_key}",
                        )
                async_dispatcher_send(self._hass, SIGNAL_QUEUE_UPDATED, queue.target_entity_id)
                return ordered[0]

        if start_fresh:
            return await self.async_play_items(
                entry_id=entry_id,
                target_entity_id=target_entity_id,
                items=ordered,
                shuffle=False,
                preserve_order=True,
                context=context,
                expected_request_gen=expected_request_gen,
            )
        return ordered[0]

    async def async_get_now_playing(
        self,
        target_entity_id: str,
        *,
        context: Context | None = None,
        only_entry_id: str | None = None,
    ) -> dict[str, Any]:
        """Return an atomic read-only snapshot of active playback on target_entity_id."""
        await self._async_ensure_target_permission(target_entity_id, context, POLICY_READ)
        queue = self.get_queue(target_entity_id)
        seek_ok = supports_seek(self._hass, target_entity_id)
        if queue is None:
            return {
                "active": False,
                "target_player": target_entity_id,
                "seek_supported": seek_ok,
            }
        async with queue.lock:
            if not queue.active or queue.current_item is None:
                return {
                    "active": False,
                    "target_player": target_entity_id,
                    "seek_supported": seek_ok,
                }
            if not self._assert_queue_access_locked(queue, context, only_entry_id=only_entry_id):
                return {
                    "active": False,
                    "target_player": target_entity_id,
                    "seek_supported": seek_ok,
                }
            item = queue.current_item
            state = self._hass.states.get(queue.target_entity_id)
            state_str = str(state.state) if state is not None else "unknown"
            pos_ms = self._estimate_position_ms_optional(queue, state)
            dur_ms = item.duration_ms
            if dur_ms <= 0 and state is not None:
                raw_dur = state.attributes.get(ATTR_MEDIA_DURATION)
                if isinstance(raw_dur, (int, float)) and raw_dur > 0:
                    dur_ms = int(raw_dur * 1000)
            if dur_ms <= 0:
                p_st = get_pulsar_status(self._hass, queue.target_entity_id)
                if p_st is not None and isinstance(p_st.get("dur"), (int, float)) and p_st["dur"] > 0:
                    dur_ms = int(p_st["dur"])

            pos_s = round(pos_ms / 1000.0, 1) if pos_ms is not None else None
            dur_s = round(dur_ms / 1000.0, 1) if dur_ms > 0 else None
            rem_s = round(max(0.0, dur_s - pos_s), 1) if pos_s is not None and dur_s is not None else None
            next_item = queue.items[queue.index + 1] if queue.index + 1 < len(queue.items) else None
            return {
                "active": True,
                "target_player": queue.target_entity_id,
                "session_id": queue.session_id,
                "play_id": queue.play_id,
                "state": state_str,
                "kind": item.kind,
                "title": item.title,
                "artist": item.artist,
                "album": item.album,
                "position_seconds": pos_s,
                "duration_seconds": dur_s,
                "remaining_seconds": rem_s,
                "repeat": queue.repeat_mode,
                "shuffle": queue.shuffle,
                "queue_index": queue.index,
                "queue_length": len(queue.items),
                "next_title": next_item.title if next_item is not None else None,
                "next_artist": next_item.artist if next_item is not None else None,
                "seek_supported": seek_ok,
            }

    async def async_seek(
        self,
        target_entity_id: str,
        *,
        offset_seconds: float | None = None,
        position_seconds: float | None = None,
        context: Context | None = None,
        only_entry_id: str | None = None,
    ) -> SeekResult:
        """Seek active Apertonodo playback via Pulsar ESPHome Action or native HA media_seek."""
        if (offset_seconds is None) == (position_seconds is None):
            raise HomeAssistantError("Provide exactly one of offset_seconds or position_seconds")

        await self._async_ensure_target_control_permission(target_entity_id, context)
        queue = self.get_queue(target_entity_id)
        if queue is None:
            return SeekResult(status="rejected", reason="no_media")

        pulsar_info = discover_pulsar_target(self._hass, target_entity_id)
        duration_ms = 0
        expected_gen = 0
        seek_rev = 0
        mode: str = "absolute"
        value_ms = 0
        playback_id = ""
        target_ms = 0

        async with queue.lock:
            if not self._assert_queue_access_locked(queue, context, only_entry_id=only_entry_id):
                return SeekResult(status="rejected", reason="no_media")
            if not queue.active or queue.current_item is None:
                return SeekResult(status="rejected", reason="no_media")
            item = queue.current_item
            state = self._hass.states.get(queue.target_entity_id)
            if state is None or state.state not in (
                MediaPlayerState.PLAYING,
                MediaPlayerState.PAUSED,
                MediaPlayerState.BUFFERING,
            ):
                return SeekResult(status="rejected", reason="not_playing")
            if not self._is_owned_state_content(queue, state.attributes.get(ATTR_MEDIA_CONTENT_ID)):
                return SeekResult(status="rejected", reason="foreign_media")

            duration_ms = item.duration_ms
            if duration_ms <= 0:
                raw_dur = state.attributes.get(ATTR_MEDIA_DURATION)
                if isinstance(raw_dur, (int, float)) and raw_dur > 0:
                    duration_ms = int(raw_dur * 1000)

            if pulsar_info is not None:
                p_st = get_pulsar_status(self._hass, queue.target_entity_id)
                if p_st is not None:
                    p_id = p_st.get("p")
                    if isinstance(p_id, int) and p_id > 0:
                        playback_id = str(p_id)
                    if duration_ms <= 0 and isinstance(p_st.get("dur"), (int, float)) and p_st["dur"] > 0:
                        duration_ms = int(p_st["dur"])
                if position_seconds is not None:
                    mode = "absolute"
                    value_ms = max(0, int(round(position_seconds * 1000)))
                    if duration_ms > 0 and value_ms >= duration_ms:
                        return SeekResult(status="rejected", reason="out_of_range")
                else:
                    mode = "relative"
                    value_ms = int(round((offset_seconds or 0.0) * 1000))
            else:
                features = int(state.attributes.get(ATTR_SUPPORTED_FEATURES) or 0)
                if not (features & MediaPlayerEntityFeature.SEEK):
                    return SeekResult(status="unsupported", reason="unsupported")
                if position_seconds is not None:
                    target_ms = max(0, int(round(position_seconds * 1000)))
                else:
                    cur_ms = self._estimate_position_ms_optional(queue, state)
                    if cur_ms is None:
                        return SeekResult(status="rejected", reason="unknown_position")
                    target_ms = max(0, cur_ms + int(round((offset_seconds or 0.0) * 1000)))
                if duration_ms > 0 and target_ms >= duration_ms:
                    return SeekResult(status="rejected", reason="out_of_range")

            expected_gen = queue.generation
            seek_rev = queue.begin_seek()
            resolved_target_id = queue.target_entity_id

        seek_handled = False
        paused_bookmark: tuple[PlayerQueue, str, QueueItem, int, int, bool, int, int] | None = None
        try:
            if pulsar_info is not None:
                request_id = f"r{uuid4().hex[:12]}"
                res = await async_execute_pulsar_seek(
                    self._hass,
                    pulsar_info,
                    mode="relative" if mode == "relative" else "absolute",
                    value_ms=value_ms,
                    request_id=request_id,
                    playback_id=playback_id,
                    context=context,
                )
            else:
                res = await async_execute_native_seek(
                    self._hass,
                    resolved_target_id,
                    position_ms=target_ms,
                    context=context,
                )

            async with queue.lock:
                seek_handled = True
                if queue.generation == expected_gen and queue.active and queue.seek_revision == seek_rev:
                    st_after = self._hass.states.get(resolved_target_id)
                    is_playing = st_after is not None and st_after.state == MediaPlayerState.PLAYING
                    is_paused = st_after is not None and st_after.state == MediaPlayerState.PAUSED
                    if res.status == "confirmed" and res.position_ms is not None:
                        queue.apply_confirmed_seek(
                            res.position_ms,
                            duration_ms=duration_ms,
                            resume_stopwatch=is_playing,
                        )
                        self._capture_last_playback_locked(
                            queue, save_now=False, position_ms_override=res.position_ms
                        )
                        confirmed_seek_rev = queue.seek_revision
                        cur = queue.current_item
                        # On PAUSED podcast/audiobook, persist the updated bookmark ONLY after confirmed seek.
                        if is_paused and cur is not None and cur.kind in ("podcast", "book_part"):
                            paused_bookmark = (
                                queue,
                                queue.entry_id,
                                cur,
                                res.position_ms,
                                queue.current_listened_ms(),
                                queue.seen_playing,
                                expected_gen,
                                confirmed_seek_rev,
                            )
                        async_dispatcher_send(self._hass, SIGNAL_QUEUE_UPDATED, queue.target_entity_id)
                    else:
                        queue.end_seek(resume_stopwatch=is_playing)
        finally:
            if not seek_handled:
                async with queue.lock:
                    if queue.generation == expected_gen and queue.active and queue.seek_revision == seek_rev:
                        st_after = self._hass.states.get(resolved_target_id)
                        queue.end_seek(
                            resume_stopwatch=(st_after is not None and st_after.state == MediaPlayerState.PLAYING)
                        )

        if paused_bookmark is not None:
            q_ref, eid, cur_item, pos_ms, l_ms, seen, gen, srev = paused_bookmark
            await self._save_progress_serialized(
                q_ref,
                eid,
                cur_item,
                pos_ms,
                listened_ms=l_ms,
                seen_playing=seen,
                completed=False,
                expected_gen=gen,
                expected_seek_rev=srev,
            )

        return res

    def has_other_active_queue(
        self,
        target_entity_id: str,
        *,
        context: Context | None = None,
    ) -> bool:
        """Return True if another device currently has an active Apertonodo queue accessible to caller."""
        target_key = self._owner_key_for_entity(target_entity_id)
        user_id = context.user_id if context is not None else None
        for q in self._queues.values():
            if not q.active or not q.items or q.owner_key == target_key or not q.entry_id:
                continue
            owner_entry = self._hass.config_entries.async_get_entry(q.entry_id)
            if owner_entry is None or not is_user_allowed(owner_entry, user_id):
                continue
            return True
        return False

    async def async_transfer_queue(
        self,
        target_entity_id: str,
        *,
        source_entity_id: str | None = None,
        wake_remote: str | None = None,
        wake_mac: str | None = None,
        wake_broadcast: str | None = None,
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

        clean_broadcast: str | None = None
        if wake_broadcast is not None and str(wake_broadcast).strip():
            raw_bc = str(wake_broadcast).strip()
            try:
                clean_broadcast = str(ipaddress.IPv4Address(raw_bc))
            except ValueError as err:
                raise HomeAssistantError("Invalid wake_broadcast IPv4 address") from err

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
            target_area = area_id_for_entity(self._hass, target_entity_id)
            best_score: tuple[int, int, int, float] = (-1, -1, -1, -1.0)
            for q in self._queues.values():
                if not q.active or not q.items or q.owner_key == target_key or not q.entry_id:
                    continue
                owner_entry = self._hass.config_entries.async_get_entry(q.entry_id)
                if owner_entry is None or not is_user_allowed(owner_entry, user_id):
                    continue
                st_q = self._hass.states.get(q.target_entity_id)
                st_val = st_q.state if st_q is not None else ""
                available = 0 if (st_q is None or st_val in ("unavailable", "unknown", MediaPlayerState.OFF)) else 1
                q_area = area_id_for_entity(self._hass, q.target_entity_id)
                same_area = 1 if (target_area and q_area == target_area) else 0
                if st_val == MediaPlayerState.PLAYING:
                    state_rank = 3
                elif st_val == MediaPlayerState.BUFFERING:
                    state_rank = 2
                elif st_val == MediaPlayerState.PAUSED:
                    state_rank = 1
                else:
                    state_rank = 0
                cand_score = (available, state_rank, same_area, q.item_started_mono)
                if cand_score > best_score:
                    best_score = cand_score
                    src_q = q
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
            repeat_mode = src_q.repeat_mode
            ac_mode = src_q.auto_continue_mode
            seed_art = src_q.seed_artist
            seed_genre = src_q.seed_genre_id
            cascade_limit = src_q.cascade_artist_limit
            seen_ids = set(src_q.seen_track_ids)
            seen_keys = set(src_q.seen_title_keys)
            old_target = src_q.target_entity_id
            src_gen = src_q.generation
            src_session_id = src_q.session_id
            src_state = self._hass.states.get(old_target)
            est_ms = self._estimate_position_ms_optional(src_q, src_state)
            pos_ms = est_ms if est_ms is not None else src_q.estimated_anchor_position_ms()

        await self._async_ensure_target_control_permission(old_target, context)

        # Wake target device via Wake-on-LAN and/or remote entity if currently off/unavailable.
        await self._async_wake_target_if_needed(
            target_entity_id,
            wake_remote=wake_remote,
            wake_mac=clean_mac or None,
            wake_broadcast=clean_broadcast or None,
            context=context,
        )

        st_target = self._hass.states.get(target_entity_id)
        if st_target is None or st_target.state in ("unavailable", "unknown"):
            raise HomeAssistantError(f"Target media player '{target_entity_id}' is unavailable")

        # Re-verify source queue did NOT change during WOL/remote wake and refresh latest edits!
        async with src_q.lock:
            if not src_q.active or src_q.generation != src_gen or src_q.entry_id != entry_id:
                raise HomeAssistantError("Source playback changed during transfer")
            items = [replace(it) for it in src_q.items]
            idx = src_q.index
            shuffle = src_q.shuffle
            repeat_mode = src_q.repeat_mode
            ac_mode = src_q.auto_continue_mode
            seed_art = src_q.seed_artist
            seed_genre = src_q.seed_genre_id
            cascade_limit = src_q.cascade_artist_limit
            seen_ids = set(src_q.seen_track_ids)
            seen_keys = set(src_q.seen_title_keys)
            src_qrev = src_q.queue_revision
            # Refresh current position right before starting target (also distinguishes authoritative 0 from None).
            fresh_state = self._hass.states.get(old_target)
            fresh_est = self._estimate_position_ms_optional(src_q, fresh_state)
            if fresh_est is not None:
                pos_ms = fresh_est

        # Always overwrite current item's resume_position_ms so 0 clears any stale bookmark from before restart.
        # If the source track is within 5s of its end, advance to the next track (or restart cleanly at 0)
        # instead of asking DLNA/Cast renderers to seek directly to EOF.
        if 0 <= idx < len(items):
            cur_dur_ms = items[idx].duration_ms
            if cur_dur_ms > 0 and pos_ms >= cur_dur_ms - _TRANSFER_NEAR_END_MARGIN_MS:
                if idx + 1 < len(items):
                    idx += 1
                    items[idx].resume_position_ms = 0
                else:
                    items[idx].resume_position_ms = 0
            else:
                items[idx].resume_position_ms = pos_ms if pos_ms >= _TRANSFER_MIN_SEEK_MS else 0

        # Start playback on target player FIRST; only stop source player after transfer succeeds.
        transfer_src_area = area_id_for_entity(self._hass, old_target)
        transfer_dst_area = area_id_for_entity(self._hass, target_entity_id)
        exclude_owner = (
            src_q.owner_key if (transfer_dst_area and transfer_dst_area == transfer_src_area) else None
        )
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
            seed_genre_id=seed_genre,
            cascade_artist_limit=cascade_limit,
            seen_track_ids=seen_ids,
            seen_title_keys=seen_keys,
            preserve_session_id=src_session_id,
            preserve_repeat_mode=repeat_mode,
            stop_competing_in_area=True,
            exclude_competing_owner_key=exclude_owner,
        )

        # Atomically clear old source ONLY if its generation and queue_revision still match.
        cleared_gen = await self._async_clear_if_generation(
            old_target,
            expected_generation=src_gen,
            expected_qrev=src_qrev,
            context=context,
            only_entry_id=entry_id,
        )
        if cleared_gen is not None:
            # Re-verify no new playback started on old_target during _persist_finalization() before media_stop!
            async with src_q.lock:
                still_ours_to_stop = not src_q.active and src_q.generation == cleared_gen
            if still_ours_to_stop:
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

    async def _async_clear_if_generation(
        self,
        target_entity_id: str,
        *,
        expected_generation: int,
        expected_qrev: int | None = None,
        context: Context | None = None,
        only_entry_id: str | None = None,
    ) -> int | None:
        """Atomically clear queue under lock iff its generation (and optional qrev) still match."""
        queue = self.get_queue(target_entity_id)
        if queue is None:
            return None
        prev_final = None
        cleared_gen: int | None = None
        async with queue.lock:
            if (
                not queue.active
                or queue.generation != expected_generation
                or (expected_qrev is not None and queue.queue_revision != expected_qrev)
            ):
                return None
            if not self._assert_queue_access_locked(queue, context, only_entry_id=only_entry_id):
                return None
            queue.manual_stop = True
            prev_final = self._snapshot_finalize_locked(queue, natural_end=False)
            self._release_locked(queue)
            cleared_gen = queue.generation
        if prev_final is not None:
            await self._persist_finalization(*prev_final)
        return cleared_gen

    async def async_resume_playback(
        self,
        entry_id: str,
        target_entity_id: str,
        *,
        context: Context | None = None,
        wake_remote: str | None = None,
        wake_mac: str | None = None,
        wake_broadcast: str | None = None,
    ) -> tuple[QueueItem, str]:
        """Resume paused playback or restore the last stopped track/queue for entry_id.

        Follows smart-speaker standard (Yandex Station / Alexa):
        - Active paused queue on target -> instant media_play from paused position.
        - Stopped music track within 2 hours -> resumes from exact stopped position;
          older than 2 hours, near end, or from server history -> starts cleanly from 0:00.
        - Podcasts / audiobooks always preserve their saved position.
        """
        entry = self._hass.config_entries.async_get_entry(entry_id)
        if entry is None:
            raise HomeAssistantError("Apertonodo account is not loaded")
        ensure_entry_access(entry, context)
        entry_gen = self.current_play_request_gen(target_entity_id)
        await self._async_ensure_target_control_permission(target_entity_id, context)
        if not self.is_play_request_current(target_entity_id, entry_gen):
            raise HomeAssistantError("Playback cancelled")

        # 1. If target already has an active owned queue: resume pause or report already_playing.
        #    On polling renderers (DLNA/Cast), refresh live state BEFORE trusting cached PLAYING
        #    so an exited TV app (e.g. switched to Jellyfin) restarts cleanly instead of no-op.
        existing = self.get_queue(target_entity_id)
        if existing is not None:
            needs_live_refresh = False
            async with existing.lock:
                if not self.is_play_request_current(target_entity_id, entry_gen):
                    raise HomeAssistantError("Playback cancelled")
                if existing.active and existing.entry_id == entry_id and existing.current_item is not None:
                    st_cur = self._hass.states.get(target_entity_id)
                    if (
                        st_cur is not None
                        and st_cur.state == MediaPlayerState.PLAYING
                        and not self._is_esphome_player(target_entity_id)
                    ):
                        needs_live_refresh = True

            if needs_live_refresh:
                try:
                    await asyncio.wait_for(
                        self._hass.services.async_call(
                            "homeassistant",
                            "update_entity",
                            {ATTR_ENTITY_ID: target_entity_id},
                            blocking=True,
                            context=context,
                        ),
                        timeout=1.5,
                    )
                except (HomeAssistantError, ServiceNotFound, TimeoutError) as err:
                    _LOGGER.debug(
                        "Live state refresh before resume skipped on %s: %s",
                        target_entity_id,
                        type(err).__name__,
                    )

            resume_paused_item: QueueItem | None = None
            already_playing_item: QueueItem | None = None
            pause_req_gen: int | None = None
            async with existing.lock:
                if not self.is_play_request_current(target_entity_id, entry_gen):
                    raise HomeAssistantError("Playback cancelled")
                if existing.active and existing.entry_id == entry_id and existing.current_item is not None:
                    st_cur = self._hass.states.get(target_entity_id)
                    if st_cur is not None and st_cur.state == MediaPlayerState.PLAYING:
                        already_playing_item = replace(existing.current_item)
                    elif st_cur is not None and st_cur.state == MediaPlayerState.PAUSED:
                        resume_paused_item = replace(existing.current_item)
                        pause_req_gen = self.begin_play_request(target_entity_id)
                    else:
                        # Player is IDLE/OFF despite active queue (stale DLNA/Cast cache just refreshed):
                        # capture latest position so step 2 restarts this track cleanly.
                        self._capture_last_playback_locked(existing, save_now=False)
            if already_playing_item is not None:
                return already_playing_item, "already_playing"
            if resume_paused_item is not None:
                if pause_req_gen is not None and not self.is_play_request_current(target_entity_id, pause_req_gen):
                    raise HomeAssistantError("Playback cancelled")
                try:
                    await self._hass.services.async_call(
                        MEDIA_PLAYER_DOMAIN,
                        "media_play",
                        {ATTR_ENTITY_ID: target_entity_id},
                        blocking=True,
                        context=context,
                    )
                    return resume_paused_item, "resumed"
                except (HomeAssistantError, ServiceNotFound):
                    if self._is_esphome_player(target_entity_id):
                        raise
                    # Stale PAUSED on DLNA/Cast (e.g. UPnP 701 after TV exited renderer):
                    # capture current track/position and fall through to clean play_items restart.
                    async with existing.lock:
                        if existing.active and existing.entry_id == entry_id:
                            self._capture_last_playback_locked(existing, save_now=False)
                    entry_gen = self.current_play_request_gen(target_entity_id)

        # 2. Allocate play request generation BEFORE any async I/O (load/history/WoL)
        #    so a newer user command supersedes a slow resume!
        if not self.is_play_request_current(target_entity_id, entry_gen):
            raise HomeAssistantError("Playback cancelled")
        req_gen = self.begin_play_request(target_entity_id)

        # 3. Load persisted snapshot (or fall back to server listening history ONLY when Store loaded cleanly).
        loaded_ok = await self._ensure_last_playback_loaded()
        if not self.is_play_request_current(target_entity_id, req_gen):
            raise HomeAssistantError("Playback cancelled")
        snap = self._last_playback.get(entry_id)
        if snap is None and not loaded_ok:
            raise HomeAssistantError("Could not read saved Apertonodo playback state")

        if snap is not None and snap.items:
            items = [replace(it) for it in snap.items]
            first = items[0]
            if first.kind in ("podcast", "book_part"):
                first.resume_position_ms = max(0, int(snap.position_ms))
            else:
                age_s = max(0.0, time.time() - snap.saved_at_epoch) if snap.saved_at_epoch > 0 else float("inf")
                near_end = first.duration_ms > 0 and snap.position_ms >= first.duration_ms - 5_000
                if age_s <= RESUME_POSITION_MAX_AGE_S and snap.position_ms >= _TRANSFER_MIN_SEEK_MS and not near_end:
                    first.resume_position_ms = snap.position_ms
                else:
                    first.resume_position_ms = 0
            ac_mode = snap.auto_continue_mode
            seed_artist = snap.seed_artist
            seed_genre = snap.seed_genre_id
            cascade_limit = snap.cascade_artist_limit
            seen_ids = set(snap.seen_track_ids)
            seen_keys = set(snap.seen_title_keys)
            repeat_mode = snap.repeat_mode
        else:
            runtime = entry.runtime_data
            try:
                hist = await runtime.client.history(limit=10)
            except ApertonodoError as err:
                raise HomeAssistantError(f"Could not load Apertonodo history: {err}") from err
            if not self.is_play_request_current(target_entity_id, req_gen):
                raise HomeAssistantError("Playback cancelled")
            first_hist = next(
                (
                    t
                    for t in hist
                    if isinstance(t, dict) and str(t.get("id") or "").strip() and str(t.get("title") or "").strip()
                ),
                None,
            )
            if first_hist is None:
                raise HomeAssistantError("No recent Apertonodo playback to resume")
            art_name = str(first_hist.get("artist") or first_hist.get("artist_name") or "").strip()
            items = [
                QueueItem(
                    kind="track",
                    title=str(first_hist.get("title") or "").strip(),
                    artist=art_name,
                    album=str(first_hist.get("album") or first_hist.get("album_title") or ""),
                    duration_ms=int(first_hist.get("duration_ms") or 0),
                    artwork_path=str(first_hist.get("artwork_url") or "") or None,
                    track_id=str(first_hist["id"]).strip(),
                    resume_position_ms=0,
                )
            ]
            raw_ac = str(entry.options.get(CONF_AUTO_CONTINUE) or AUTO_CONTINUE_MIX)
            ac_mode = raw_ac if raw_ac in AUTO_CONTINUE_CHOICES else AUTO_CONTINUE_MIX
            seed_artist = art_name or None
            seed_genre = None
            cascade_limit = AUTO_CONTINUE_CASCADE_ARTIST_LIMIT if ac_mode == AUTO_CONTINUE_ARTIST else 0
            seen_ids = set()
            seen_keys = set()
            repeat_mode = REPEAT_OFF

        # 4. Wake target if offline and re-check request generation before starting playback.
        await self._async_wake_target_if_needed(
            target_entity_id,
            wake_remote=wake_remote,
            wake_mac=wake_mac,
            wake_broadcast=wake_broadcast,
            context=context,
        )
        if not self.is_play_request_current(target_entity_id, req_gen):
            raise HomeAssistantError("Playback cancelled")
        st_target = self._hass.states.get(target_entity_id)
        if st_target is None or st_target.state in ("unavailable", "unknown", MediaPlayerState.OFF):
            raise HomeAssistantError(f"Target media player '{target_entity_id}' is unavailable")

        item = await self.async_play_items(
            entry_id=entry_id,
            target_entity_id=target_entity_id,
            items=items,
            start_index=0,
            preserve_order=True,
            context=context,
            auto_continue_mode=ac_mode,
            seed_artist=seed_artist,
            seed_genre_id=seed_genre,
            cascade_artist_limit=cascade_limit,
            seen_track_ids=seen_ids,
            seen_title_keys=seen_keys,
            expected_request_gen=req_gen,
            preserve_repeat_mode=repeat_mode,
            stop_competing_in_area=True,
        )
        return item, "resumed"

    async def async_clear(
        self,
        target_entity_id: str,
        *,
        context: Context | None = None,
        only_entry_id: str | None = None,
        bypass_acl: bool = False,
        stop_if_active: bool = False,
        expected_session_id: str | None = None,
    ) -> None:
        """Immediately release ownership and cancel any in-flight resolve/seek/prefetch/search.

        When stop_if_active=True, also stops transport ONLY while this queue still owns active
        playback on target_entity_id (matching expected_session_id if provided and owned content).
        """
        await self._async_ensure_target_control_permission(target_entity_id, context)
        if expected_session_id is None:
            self.invalidate_play_requests(target_entity_id)
        queue = self.get_queue(target_entity_id)
        if queue is None:
            return
        prev_final = None
        captured_snap = False
        async with queue.lock:
            if not queue.active:
                return
            if expected_session_id is not None and queue.session_id != expected_session_id:
                return
            if not bypass_acl and not self._assert_queue_access_locked(queue, context, only_entry_id=only_entry_id):
                return
            if expected_session_id is not None:
                self.invalidate_play_requests(target_entity_id)
            should_stop_transport = False
            stopped_content_ids: set[str] = set()
            stopped_grant_id: str | None = None
            if stop_if_active:
                st = self._hass.states.get(target_entity_id)
                if (
                    st is not None
                    and st.state not in (MediaPlayerState.IDLE, MediaPlayerState.OFF, "unavailable", "unknown")
                    and self._is_owned_state_content(queue, st.attributes.get(ATTR_MEDIA_CONTENT_ID))
                ):
                    should_stop_transport = True
                    st_cid = st.attributes.get(ATTR_MEDIA_CONTENT_ID)
                    if st_cid:
                        stopped_content_ids.add(str(st_cid))
                    if queue.current_external_url:
                        stopped_content_ids.add(str(queue.current_external_url))
                    stopped_grant_id = queue.current_grant_id
            queue.manual_stop = True
            if should_stop_transport:
                # Hold queue.lock across bounded media_stop so no concurrent play_items/session swap
                # can interleave between ownership verification and transport stop.
                # Capture snapshot & finalization ONLY AFTER transport stop succeeds so a failed stop
                # never pauses the stopwatch or marks history_recorded=True prematurely.
                try:
                    await asyncio.wait_for(
                        self._hass.services.async_call(
                            MEDIA_PLAYER_DOMAIN,
                            "media_stop",
                            {ATTR_ENTITY_ID: target_entity_id},
                            blocking=True,
                            context=context,
                        ),
                        timeout=3.0,
                    )
                except (HomeAssistantError, ServiceNotFound, TimeoutError) as err:
                    queue.manual_stop = False
                    raise HomeAssistantError(
                        f"Failed to stop active playback on '{target_entity_id}': {err}"
                    ) from err
                self._last_clear_stop[queue.owner_key] = _ClearStopEcho(
                    stopped_mono=time.monotonic(),
                    content_ids=stopped_content_ids,
                    grant_id=stopped_grant_id,
                )
            captured_snap = self._capture_last_playback_locked(queue, save_now=True)
            prev_final = self._snapshot_finalize_locked(queue, natural_end=False)
            self._release_locked(queue)

        if captured_snap:
            await self._async_save_last_playback()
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
        captured_any = False
        for key in keys:
            queue = self._queues.get(key)
            if queue is None:
                continue
            resolve_task: asyncio.Task[Any] | None = None
            async with queue.lock:
                if queue.entry_id == entry_id:
                    resolve_task = queue.resolve_task
                    if self._capture_last_playback_locked(queue, save_now=True):
                        captured_any = True
                    self._release_locked(queue)
            if resolve_task is not None and not resolve_task.done():
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await resolve_task
            # Re-check under lock: another account may have taken ownership of this device!
            async with queue.lock:
                if not queue.active:
                    self._remove_listener(key)
        if captured_any:
            await self._async_save_last_playback()

    async def async_shutdown(self) -> None:
        """Persist active snapshots, then release all queues and listeners on domain unload."""
        captured_any = False
        for key in list(self._queues):
            queue = self._queues[key]
            async with queue.lock:
                if self._capture_last_playback_locked(queue, save_now=True):
                    captured_any = True
                self._release_locked(queue)
            self._remove_listener(key)
        self._queues.clear()
        save_task = self._last_playback_save_task
        self._last_playback_save_task = None
        had_pending_save = save_task is not None and not save_task.done()
        if had_pending_save:
            save_task.cancel()
        if captured_any or had_pending_save:
            await self._async_save_last_playback()

    def _release_locked(self, queue: PlayerQueue) -> None:
        queue.cancel_background_tasks(include_resolve=True)
        queue.generation += 1
        queue.queue_revision += 1
        queue.session_id = ""
        queue.active = False
        queue.pulsar_play_id = None
        queue.pulsar_boot_id = ""
        queue.items = []
        queue.index = 0
        queue.repeat_mode = REPEAT_OFF
        queue.repeat_error_retries = 0
        queue.current_grant_id = None
        queue.current_external_url = None
        queue.current_artwork_url = None
        queue.current_listen_id = None
        queue.started_at_utc = None
        queue.play_started_mono = None
        queue.accumulated_play_ms = 0
        queue.position_anchor_ms = 0
        queue.position_anchor_listened_ms = 0
        queue.position_confirmed = False
        queue.seek_confirmed_at_utc = None
        queue.seek_pending = False
        queue.seek_pending_since_mono = 0.0
        queue.manual_stop = False
        queue.clear_echo_idle_seen = False
        queue.seen_playing = False
        queue.observed_duration_ms = 0
        queue.consecutive_stream_failures = 0
        queue.playing_event.clear()
        queue.auto_continue_mode = AUTO_CONTINUE_OFF
        queue.seed_artist = None
        queue.seed_genre_id = None
        queue.seen_track_ids.clear()
        queue.seen_title_keys.clear()
        async_dispatcher_send(self._hass, SIGNAL_QUEUE_UPDATED, queue.target_entity_id)

    def _is_recent_clear_stop_echo(self, queue: PlayerQueue, content_id: Any) -> bool:
        """Return True if a non-empty content_id belongs to a just-cleared Apertonodo track."""
        if not content_id:
            return False
        echo = self._last_clear_stop.get(queue.owner_key)
        if echo is None or (time.monotonic() - echo.stopped_mono) > _CLEAR_STOP_ECHO_WINDOW_S:
            return False
        cid_str = str(content_id)
        if cid_str in echo.content_ids:
            return True
        return bool(echo.grant_id and f"/api/apertonodo/stream/{echo.grant_id}" in cid_str)

    def _schedule_unattributed_idle_confirm_locked(self, queue: PlayerQueue) -> None:
        """Defer release on an unattributed IDLE right after clear_queue(stop_if_active=True).

        Stopwatch is paused immediately so idle time is never counted as listening.
        If the player recovers to PLAYING/BUFFERING/PAUSED, the session stays active.
        If the player remains IDLE after the grace delay, finalize and release cleanly.
        """
        queue.cancel_idle_confirm_task()
        expected_gen = queue.generation
        expected_play_id = queue.play_id

        async def _confirm_idle() -> None:
            try:
                await asyncio.sleep(_UNATTRIBUTED_IDLE_CONFIRM_DELAY_S)
            except asyncio.CancelledError:
                return
            prev_final: tuple[Any, ...] | None = None
            async with queue.lock:
                if (
                    not queue.active
                    or queue.generation != expected_gen
                    or queue.play_id != expected_play_id
                    or queue.is_seek_pending_active()
                ):
                    return
                queue.idle_confirm_task = None
                cur_st = self._hass.states.get(queue.target_entity_id)
                cur_cid = cur_st.attributes.get(ATTR_MEDIA_CONTENT_ID) if cur_st is not None else None
                is_foreign_cid = bool(cur_cid) and not self._matches_owned_content(queue, cur_cid)
                if (
                    cur_st is not None
                    and cur_st.state
                    in (
                        MediaPlayerState.PLAYING,
                        MediaPlayerState.BUFFERING,
                        MediaPlayerState.PAUSED,
                    )
                    and not is_foreign_cid
                ):
                    if (
                        cur_st.state == MediaPlayerState.PLAYING
                        and (
                            self._is_owned_state_content(queue, cur_cid)
                            or (queue.seen_playing and not cur_cid)
                        )
                        and queue.play_started_mono is None
                    ):
                        queue.play_started_mono = time.monotonic()
                    return
                queue.pause_stopwatch()
                prev_final = self._snapshot_finalize_locked(queue, natural_end=False)
                self._release_locked(queue)
            if prev_final is not None:
                await self._persist_finalization(*prev_final)

        queue.idle_confirm_task = self._hass.async_create_task(
            _confirm_idle(),
            name=f"apertonodo_idle_confirm_{queue.target_entity_id}",
        )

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
            deadline = time.monotonic() + RESOLVE_TOTAL_BUDGET_S

            while skips < MAX_CONSECUTIVE_SKIP:
                remaining = deadline - time.monotonic()
                if skips > 0 and remaining <= 1.0:
                    _LOGGER.warning(
                        "Resolve total budget (%.1fs) exhausted after %d skip(s)",
                        RESOLVE_TOTAL_BUDGET_S,
                        skips,
                    )
                    break
                async with queue.lock:
                    if queue.generation != expected_gen or not queue.active:
                        raise HomeAssistantError("Playback cancelled")
                    if queue.index >= len(queue.items):
                        break
                    item = queue.items[queue.index]
                    entry_id = queue.entry_id
                    target_entity_id = queue.target_entity_id
                    context = queue.context
                    has_more = (queue.index + 1 < len(queue.items)) and (skips + 1 < MAX_CONSECUTIVE_SKIP)

                resolved_entry = self._get_runtime(entry_id)
                if resolved_entry is None:
                    async with queue.lock:
                        if queue.generation == expected_gen:
                            self._release_locked(queue)
                    raise HomeAssistantError("Apertonodo integration is not loaded")
                entry, runtime = resolved_entry

                prefer_raw = entry.options.get(CONF_QUALITY_PREFER, QUALITY_AUTO)
                prefer = prefer_raw if prefer_raw in ("lossless", "opus") else None
                attempt_cap = PLAYBACK_INTERACTIVE_TIMEOUT if has_more else PLAYBACK_LAST_ITEM_TIMEOUT
                attempt_timeout = max(1.0, min(attempt_cap, remaining))

                # Network I/O happens OUTSIDE queue.lock!
                try:
                    media_url, mime_type, grant_id, ext_url = await self._resolve_item(
                        entry, runtime, item, prefer=prefer, timeout_s=attempt_timeout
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

                    queue.play_id += 1
                    queue.pulsar_play_id = None
                    queue.pulsar_boot_id = ""
                    if item.kind in ("podcast", "book_part"):
                        queue.repeat_mode = REPEAT_OFF
                    queue.current_grant_id = grant_id
                    queue.current_external_url = ext_url
                    queue.current_artwork_url = artwork_url
                    queue.current_listen_id = str(uuid4())
                    queue.started_at_utc = datetime.now(UTC)
                    queue.play_started_mono = None
                    queue.accumulated_play_ms = 0
                    # Start anchor at 0; only advance to resume_position_ms after seek is confirmed!
                    queue.position_anchor_ms = 0
                    queue.position_anchor_listened_ms = 0
                    queue.position_confirmed = False
                    queue.seek_confirmed_at_utc = None
                    queue.seek_revision = 0
                    queue.seek_pending = False
                    queue.seek_pending_since_mono = 0.0
                    queue.manual_stop = False
                    queue.history_recorded = False
                    queue.seen_playing = False
                    queue.observed_duration_ms = 0
                    queue.playing_event = asyncio.Event()
                    queue.item_started_mono = time.monotonic()
                    prev_target_state = self._hass.states.get(target_entity_id)
                    prev_cid = (
                        prev_target_state.attributes.get(ATTR_MEDIA_CONTENT_ID)
                        if prev_target_state is not None
                        else None
                    )
                    queue.stale_content_id_before_start = str(prev_cid) if prev_cid else None
                    queue.play_media_in_flight = True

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

                    stop_competing = queue.stop_competing_on_start
                    exclude_competing = queue.exclude_competing_owner_key
                    queue.stop_competing_on_start = False
                    queue.exclude_competing_owner_key = None

                # Unconditionally snapshot any pre-existing Pulsar playback_id BEFORE play_media
                # (even if HA still shows IDLE/PAUSED with a stale Pulsar status) so _async_seek_when_playing
                # always waits for the NEW seekable session.
                pre_p_st = get_pulsar_status(self._hass, target_entity_id)
                prev_pulsar_p = (
                    int(pre_p_st["p"])
                    if pre_p_st is not None and isinstance(pre_p_st.get("p"), int) and pre_p_st["p"] > 0
                    else 0
                )

                # Call play_media outside queue.lock; serialize competing room stops under area_lock.
                target_area = area_id_for_entity(self._hass, target_entity_id) if stop_competing else None
                try:
                    if target_area:
                        async with self._area_lock(target_area):
                            if queue.generation != expected_gen or not queue.active:
                                if grant_id:
                                    runtime.proxy_store.revoke_grant(grant_id)
                                raise HomeAssistantError("Playback interrupted")
                            await self._async_stop_competing_in_area(
                                target_area,
                                keep_owner_key=queue.owner_key,
                                exclude_owner_key=exclude_competing,
                                context=context,
                            )
                            if queue.generation != expected_gen or not queue.active:
                                if grant_id:
                                    runtime.proxy_store.revoke_grant(grant_id)
                                raise HomeAssistantError("Playback interrupted")
                            await self._hass.services.async_call(
                                MEDIA_PLAYER_DOMAIN,
                                SERVICE_PLAY_MEDIA,
                                service_data,
                                blocking=True,
                                context=context,
                            )
                    else:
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
                finally:
                    if queue.generation == expected_gen:
                        queue.play_media_in_flight = False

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

                    self._capture_last_playback_locked(queue, save_now=False)

                    if item.resume_position_ms > 0:
                        queue.seek_task = self._hass.async_create_background_task(
                            self._async_seek_when_playing(
                                queue,
                                expected_gen,
                                item.resume_position_ms / 1000.0,
                                expected_initial_seek_rev=queue.seek_revision,
                                prev_pulsar_p=prev_pulsar_p,
                            ),
                            name=f"apertonodo_seek_{queue.owner_key}",
                        )

                    if (
                        queue.auto_continue_mode in (AUTO_CONTINUE_MIX, AUTO_CONTINUE_ARTIST)
                        and queue.repeat_mode != REPEAT_ALL
                        and (queue.seed_artist or queue.seed_genre_id)
                        and (len(queue.items) - queue.index) <= _MIX_REPLENISH_THRESHOLD
                        and (queue.mix_task is None or queue.mix_task.done())
                    ):
                        self._get_or_start_replenish_task_locked(
                            queue,
                            expected_gen,
                            expected_qrev=queue.queue_revision,
                        )

                    if queue.index + 1 < len(queue.items):
                        next_item = queue.items[queue.index + 1]
                        if next_item.kind == "track" and next_item.track_id and not next_item.prepared_token:
                            queue.prefetch_task = self._hass.async_create_background_task(
                                self._async_prefetch_next(queue, expected_gen, queue.queue_revision, next_item, prefer),
                                name=f"apertonodo_prefetch_{queue.owner_key}",
                            )

                    @callback
                    def _on_progress_tick(
                        _now: datetime,
                        _q: PlayerQueue = queue,
                        _gen: int = expected_gen,
                        _it: QueueItem = item,
                    ) -> None:
                        self._hass.async_create_task(
                            self._async_periodic_progress_tick(_q, _gen, _it),
                            name=f"apertonodo_progress_{_q.owner_key}",
                        )

                    if queue.progress_unsub is not None:
                        queue.progress_unsub()
                        queue.progress_unsub = None
                    queue.progress_unsub = async_track_time_interval(
                        self._hass,
                        _on_progress_tick,
                        timedelta(seconds=PROGRESS_SAVE_INTERVAL_S),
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
        timeout_s: float | None = None,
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
            data = await runtime.client.playback(
                item.track_id,
                prepare=False,
                prefer=prefer,
                timeout_s=timeout_s,
            )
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

    async def _async_replenish_mix(
        self,
        queue: PlayerQueue,
        expected_gen: int,
        expected_qrev: int | None = None,
    ) -> str:
        """Background or on-demand auto-continuation: artist cascade -> similar artists -> genre fallback."""
        cur_task = asyncio.current_task()
        try:
            async with queue.lock:
                if (
                    queue.generation != expected_gen
                    or not queue.active
                    or queue.repeat_mode == REPEAT_ALL
                    or (expected_qrev is not None and queue.queue_revision != expected_qrev)
                ):
                    return "stale"
                entry_id = queue.entry_id
                mode = queue.auto_continue_mode
                seed = queue.seed_artist
                seed_genre = queue.seed_genre_id
                cascade_limit = queue.cascade_artist_limit
                seen_ids = set(queue.seen_track_ids)
                seen_keys = set(queue.seen_title_keys)
                qrev_snapshot = queue.queue_revision
                seed_cf = seed.strip().casefold() if seed else ""
                seed_in_queue = (
                    sum(1 for it in queue.items if it.artist.strip().casefold() == seed_cf) if seed_cf else 0
                )
            if (not seed and not seed_genre) or mode not in (AUTO_CONTINUE_MIX, AUTO_CONTINUE_ARTIST):
                return "exhausted"

            resolved = self._get_runtime(entry_id)
            if resolved is None:
                return "stale"
            entry, runtime = resolved
            if runtime.unloading:
                return "stale"

            artist_tracks: list[tuple[dict[str, Any], str]] = []
            similar_tracks: list[tuple[dict[str, Any], str]] = []
            had_fetch_error = False

            async def _fetch_similar_artists(sim_names: list[str], *, max_artists: int = 4) -> None:
                nonlocal had_fetch_error
                if not sim_names:
                    return
                pool_names = list(sim_names)
                random.shuffle(pool_names)
                sem = asyncio.Semaphore(3)

                async def _fetch_one(aname: str) -> tuple[str, list[dict[str, Any]], bool]:
                    async with sem:
                        try:
                            return aname, await runtime.client.artist_songs(name=aname, limit=8), False
                        except ApertonodoError as err:
                            _LOGGER.debug("Auto-mix skipped similar artist '%s': %s", aname, type(err).__name__)
                            return aname, [], True

                results = await asyncio.gather(*(_fetch_one(a) for a in pool_names[:max_artists]))
                for aname, songs, failed in results:
                    if failed:
                        had_fetch_error = True
                    similar_tracks.extend((s, aname) for s in songs if isinstance(s, dict))

            async def _fetch_genre_fallback(genre_id: str) -> None:
                art_res = await runtime.client.artists(genre=genre_id, limit=30)
                genre_artists = [
                    str(a.get("name") or "").strip()
                    for a in (art_res.get("artists") or [])
                    if isinstance(a, dict) and str(a.get("name") or "").strip()
                ]
                await _fetch_similar_artists(genre_artists, max_artists=4)

            def _count_unseen(pool: list[tuple[dict[str, Any], str]], fallback_art: str) -> int:
                count = 0
                for tr, fb in pool:
                    tid = str(tr.get("id") or "").strip()
                    title = str(tr.get("title") or "").strip()
                    art = str(tr.get("artist") or tr.get("artist_name") or fb or fallback_art).strip()
                    if tid and title and tid not in seen_ids and _title_key(title, art) not in seen_keys:
                        count += 1
                return count

            try:
                if seed_genre and (mode == AUTO_CONTINUE_MIX or not seed):
                    await _fetch_genre_fallback(seed_genre)
                elif seed:
                    need_artist = (
                        max(0, cascade_limit - seed_in_queue)
                        if (mode == AUTO_CONTINUE_ARTIST and cascade_limit > 0)
                        else _MIX_CANDIDATE_CAP
                    )
                    art_data = await runtime.client.artist(name=seed)
                    sim_names: list[str] = []
                    if isinstance(art_data, dict):
                        if need_artist > 0:
                            artist_tracks.extend(
                                (t, seed) for t in (art_data.get("top_tracks") or []) if isinstance(t, dict)
                            )
                        sim_names = [
                            str(s.get("name") or "").strip()
                            for s in (art_data.get("similar") or [])
                            if isinstance(s, dict) and str(s.get("name") or "").strip()
                        ]
                    if need_artist > 0 and _count_unseen(artist_tracks, seed) < min(need_artist, 3):
                        fallback_songs = await runtime.client.artist_songs(name=seed, limit=30)
                        artist_tracks.extend((t, seed) for t in fallback_songs if isinstance(t, dict))

                    unseen_artist_count = _count_unseen(artist_tracks, seed) if need_artist > 0 else 0
                    want_similar = (
                        mode == AUTO_CONTINUE_MIX
                        or (mode == AUTO_CONTINUE_ARTIST and (cascade_limit > 0 or unseen_artist_count == 0))
                    )
                    if want_similar and sim_names:
                        await _fetch_similar_artists(sim_names, max_artists=4 if mode == AUTO_CONTINUE_ARTIST else 3)
                    if (
                        want_similar
                        and unseen_artist_count == 0
                        and _count_unseen(similar_tracks, "") == 0
                        and seed_genre
                    ):
                        await _fetch_genre_fallback(seed_genre)
            except asyncio.CancelledError:
                raise
            except ApertonodoError as err:
                _LOGGER.warning("Auto-mix replenish failed for '%s': %s", seed_genre or seed, err)
                queue.replenish_outcome = "error"
                return "error"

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

            def _filter_unseen(
                raw: list[tuple[dict[str, Any], str]],
                used_ids: set[str],
                used_keys: set[str],
            ) -> list[tuple[dict[str, Any], str]]:
                fresh: list[tuple[dict[str, Any], str]] = []
                for tr, fb in raw:
                    tid = str(tr.get("id") or "").strip()
                    title = str(tr.get("title") or "").strip()
                    art = str(tr.get("artist") or tr.get("artist_name") or fb).strip()
                    tkey = _title_key(title, art)
                    if not tid or not title or tid in used_ids or tkey in used_keys:
                        continue
                    used_ids.add(tid)
                    used_keys.add(tkey)
                    fresh.append((tr, fb))
                return fresh

            dedup_ids = set(seen_ids)
            dedup_keys = set(seen_keys)
            fresh_artist = _filter_unseen(artist_tracks, dedup_ids, dedup_keys)
            fresh_similar = _filter_unseen(similar_tracks, dedup_ids, dedup_keys)

            merged: list[tuple[dict[str, Any], str]] = []
            if mode == AUTO_CONTINUE_MIX and fresh_similar:
                ai = 0
                si = 0
                while len(merged) < _MIX_CANDIDATE_CAP and (ai < len(fresh_artist) or si < len(fresh_similar)):
                    for _ in range(2):
                        if ai < len(fresh_artist) and len(merged) < _MIX_CANDIDATE_CAP:
                            merged.append(fresh_artist[ai])
                            ai += 1
                    for _ in range(2):
                        if si < len(fresh_similar) and len(merged) < _MIX_CANDIDATE_CAP:
                            merged.append(fresh_similar[si])
                            si += 1
            elif mode == AUTO_CONTINUE_ARTIST:
                artist_cap = (
                    max(0, cascade_limit - seed_in_queue) if cascade_limit > 0 else _MIX_CANDIDATE_CAP
                )
                picked_artist = fresh_artist[:artist_cap]
                merged = (picked_artist + fresh_similar)[:_MIX_CANDIDATE_CAP]
            else:
                merged = (fresh_artist or fresh_similar)[:_MIX_CANDIDATE_CAP]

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
                outcome = "error" if had_fetch_error else "exhausted"
                queue.replenish_outcome = outcome
                return outcome

            added = 0
            async with queue.lock:
                if (
                    queue.generation != expected_gen
                    or not queue.active
                    or queue.entry_id != entry_id
                    or queue.repeat_mode == REPEAT_ALL
                    or (expected_qrev is not None and queue.queue_revision != qrev_snapshot)
                    or runtime.unloading
                ):
                    return "stale"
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
                    outcome = "error" if had_fetch_error else "exhausted"
                    queue.replenish_outcome = outcome
                    return outcome
                queue.queue_revision += 1
                queue.replenish_outcome = "added"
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
                            self._async_prefetch_next(queue, expected_gen, queue.queue_revision, nxt, prefer),
                            name=f"apertonodo_prefetch_{queue.owner_key}",
                        )
                async_dispatcher_send(self._hass, SIGNAL_QUEUE_UPDATED, queue.target_entity_id)
            _LOGGER.debug("Apertonodo auto-%s queued %d continuation track(s)", mode, added)
            return "added"
        finally:
            if queue.mix_task is cur_task:
                queue.mix_task = None

    async def _async_prefetch_next(
        self,
        queue: PlayerQueue,
        expected_gen: int,
        expected_qrev: int,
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
                if (
                    queue.generation != expected_gen
                    or queue.queue_revision != expected_qrev
                    or not queue.active
                    or runtime.unloading
                ):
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
        *,
        expected_initial_seek_rev: int = 0,
        prev_pulsar_p: int = 0,
    ) -> None:
        seek_rev: int | None = None
        target_id = ""
        duration_ms = 0
        pulsar_info = None
        playback_id = ""
        try:
            await asyncio.wait_for(queue.playing_event.wait(), timeout=SEEK_WAIT_TIMEOUT_S)
            # First inspect whether this is a native HA player (e.g. TCL DLNA DMR) or Pulsar speaker
            # that may report PLAYING before stream metadata / seekability is ready.
            need_dlna_settle = False
            need_pulsar_settle = False
            async with queue.lock:
                if (
                    queue.generation != expected_gen
                    or not queue.active
                    or queue.seek_revision != expected_initial_seek_rev
                ):
                    return
                target_id = queue.target_entity_id
                context = queue.context
                state = self._hass.states.get(target_id)
                if state is None or state.state != MediaPlayerState.PLAYING:
                    return
                if not self._is_owned_state_content(queue, state.attributes.get(ATTR_MEDIA_CONTENT_ID)):
                    return
                pulsar_info = discover_pulsar_target(self._hass, target_id)
                cur_item = queue.current_item
                duration_ms = cur_item.duration_ms if cur_item is not None else 0
                if pulsar_info is None:
                    features = int(state.attributes.get(ATTR_SUPPORTED_FEATURES) or 0)
                    if not (features & MediaPlayerEntityFeature.SEEK):
                        return
                    need_dlna_settle = True
                else:
                    need_pulsar_settle = True

            if need_pulsar_settle:
                # Wait up to _PULSAR_SEEK_READY_WAIT_S for Pulsar to transition from s:"load"/sk:0
                # (or old playback_id) into s:"play" with sk:1 so media_seek is not rejected as stale_playback.
                # If readiness never arrives before timeout, abort seek instead of sending a blind seek.
                p_deadline = time.monotonic() + _PULSAR_SEEK_READY_WAIT_S
                pulsar_ready = False
                while time.monotonic() < p_deadline:
                    if (
                        queue.generation != expected_gen
                        or not queue.active
                        or queue.seek_revision != expected_initial_seek_rev
                    ):
                        return
                    p_st_now = get_pulsar_status(self._hass, target_id)
                    if (
                        p_st_now is not None
                        and p_st_now.get("s") == "play"
                        and p_st_now.get("sk") == 1
                        and isinstance(p_st_now.get("p"), int)
                        and p_st_now["p"] > 0
                        and (prev_pulsar_p <= 0 or p_st_now["p"] != prev_pulsar_p)
                    ):
                        pulsar_ready = True
                        break
                    if _PULSAR_SEEK_POLL_INTERVAL_S > 0:
                        await asyncio.sleep(_PULSAR_SEEK_POLL_INTERVAL_S)
                if not pulsar_ready:
                    _LOGGER.debug("Pulsar seek aborted: player %s did not reach seekable play state", target_id)
                    return

            if need_dlna_settle:
                # Wait up to _DLNA_SEEK_DURATION_WAIT_S for renderer to load stream metadata
                # (media_duration > 0) while actively polling update_entity, then let AVTransport settle.
                deadline = time.monotonic() + _DLNA_SEEK_DURATION_WAIT_S
                if duration_ms > 0:
                    while time.monotonic() < deadline:
                        st_now = self._hass.states.get(target_id)
                        if st_now is None or st_now.state in (
                            MediaPlayerState.IDLE,
                            MediaPlayerState.OFF,
                            "unavailable",
                            "unknown",
                        ):
                            return
                        if (
                            queue.generation != expected_gen
                            or not queue.active
                            or queue.seek_revision != expected_initial_seek_rev
                        ):
                            return
                        dur_attr = st_now.attributes.get("media_duration")
                        if (
                            st_now.state == MediaPlayerState.PLAYING
                            and isinstance(dur_attr, (int, float))
                            and dur_attr > 0
                        ):
                            break
                        if _DLNA_SEEK_POLL_INTERVAL_S > 0:
                            await asyncio.sleep(_DLNA_SEEK_POLL_INTERVAL_S)
                        if self._hass.services.has_service("homeassistant", "update_entity"):
                            with contextlib.suppress(Exception):
                                await asyncio.wait_for(
                                    self._hass.services.async_call(
                                        "homeassistant",
                                        "update_entity",
                                        {"entity_id": target_id},
                                        blocking=True,
                                    ),
                                    timeout=2.0,
                                )
                if _DLNA_SEEK_SETTLE_S > 0:
                    await asyncio.sleep(_DLNA_SEEK_SETTLE_S)

            async with queue.lock:
                if (
                    queue.generation != expected_gen
                    or not queue.active
                    or queue.seek_revision != expected_initial_seek_rev
                ):
                    return
                target_id = queue.target_entity_id
                context = queue.context
                state = self._hass.states.get(target_id)
                if state is None or state.state != MediaPlayerState.PLAYING:
                    return
                # Verify media_content_id still matches OUR owned item before seeking!
                if not self._is_owned_state_content(queue, state.attributes.get(ATTR_MEDIA_CONTENT_ID)):
                    return
                pulsar_info = discover_pulsar_target(self._hass, target_id)
                if pulsar_info is None:
                    features = int(state.attributes.get(ATTR_SUPPORTED_FEATURES) or 0)
                    if not (features & MediaPlayerEntityFeature.SEEK):
                        return
                else:
                    p_st = get_pulsar_status(self._hass, target_id)
                    if not (
                        p_st is not None
                        and p_st.get("s") == "play"
                        and p_st.get("sk") == 1
                        and isinstance(p_st.get("p"), int)
                        and p_st["p"] > 0
                        and (prev_pulsar_p <= 0 or p_st["p"] != prev_pulsar_p)
                    ):
                        return
                    playback_id = str(p_st["p"])
                cur_item = queue.current_item
                duration_ms = cur_item.duration_ms if cur_item is not None else 0
                seek_rev = queue.begin_seek()

            target_ms = max(0, int(round(position_s * 1000)))
            if pulsar_info is not None:
                res = await async_execute_pulsar_seek(
                    self._hass,
                    pulsar_info,
                    mode="absolute",
                    value_ms=target_ms,
                    request_id=f"r{uuid4().hex[:12]}",
                    playback_id=playback_id,
                    context=context,
                )
                if res.status == "rejected":
                    retry_deadline = time.monotonic() + min(_PULSAR_SEEK_READY_WAIT_S, 1.5)
                    retry_pid: str | None = None
                    while time.monotonic() < retry_deadline:
                        if _PULSAR_SEEK_POLL_INTERVAL_S > 0:
                            await asyncio.sleep(_PULSAR_SEEK_POLL_INTERVAL_S)
                        if (
                            queue.generation != expected_gen
                            or not queue.active
                            or queue.seek_revision != seek_rev
                        ):
                            break
                        p_retry = get_pulsar_status(self._hass, target_id)
                        if (
                            p_retry is not None
                            and p_retry.get("s") == "play"
                            and p_retry.get("sk") == 1
                            and isinstance(p_retry.get("p"), int)
                            and p_retry["p"] > 0
                            and (prev_pulsar_p <= 0 or p_retry["p"] != prev_pulsar_p)
                        ):
                            retry_pid = str(p_retry["p"])
                            break
                    if (
                        retry_pid is not None
                        and queue.generation == expected_gen
                        and queue.active
                        and queue.seek_revision == seek_rev
                    ):
                        res = await async_execute_pulsar_seek(
                            self._hass,
                            pulsar_info,
                            mode="absolute",
                            value_ms=target_ms,
                            request_id=f"r{uuid4().hex[:12]}",
                            playback_id=retry_pid,
                            context=context,
                        )
            else:
                res = await async_execute_native_seek(
                    self._hass,
                    target_id,
                    position_ms=target_ms,
                    context=context,
                )
                # Retry once on transient UPnP rejection or if renderer explicitly reports position near 0.
                should_retry = res.status == "rejected"
                if not should_retry and target_ms >= 15_000:
                    if _DLNA_SEEK_VERIFY_DELAY_S > 0:
                        await asyncio.sleep(_DLNA_SEEK_VERIFY_DELAY_S)
                    if self._hass.services.has_service("homeassistant", "update_entity"):
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(
                                self._hass.services.async_call(
                                    "homeassistant",
                                    "update_entity",
                                    {"entity_id": target_id},
                                    blocking=True,
                                ),
                                timeout=2.0,
                            )
                    st_chk = self._hass.states.get(target_id)
                    if st_chk is not None and st_chk.state == MediaPlayerState.PLAYING:
                        pos_chk = st_chk.attributes.get("media_position")
                        if isinstance(pos_chk, (int, float)) and 0 <= pos_chk < 5.0:
                            should_retry = True
                if should_retry:
                    if res.status == "rejected" and _DLNA_SEEK_VERIFY_DELAY_S > 0:
                        await asyncio.sleep(_DLNA_SEEK_VERIFY_DELAY_S)
                    st_retry = self._hass.states.get(target_id)
                    if (
                        queue.generation == expected_gen
                        and queue.active
                        and queue.seek_revision == seek_rev
                        and st_retry is not None
                        and st_retry.state == MediaPlayerState.PLAYING
                    ):
                        res = await async_execute_native_seek(
                            self._hass,
                            target_id,
                            position_ms=target_ms,
                            context=context,
                        )

            async with queue.lock:
                if queue.generation == expected_gen and queue.active and queue.seek_revision == seek_rev:
                    st_after = self._hass.states.get(target_id)
                    still_playing = st_after is not None and st_after.state == MediaPlayerState.PLAYING
                    if res.status == "confirmed" and res.position_ms is not None:
                        queue.apply_confirmed_seek(
                            res.position_ms,
                            duration_ms=duration_ms,
                            resume_stopwatch=still_playing,
                        )
                        self._capture_last_playback_locked(
                            queue, save_now=False, position_ms_override=res.position_ms
                        )
                    else:
                        queue.end_seek(resume_stopwatch=still_playing)
        except TimeoutError, asyncio.CancelledError:
            if seek_rev is not None:
                async with queue.lock:
                    if queue.generation == expected_gen and queue.active and queue.seek_revision == seek_rev:
                        st_after = self._hass.states.get(target_id)
                        queue.end_seek(
                            resume_stopwatch=(st_after is not None and st_after.state == MediaPlayerState.PLAYING)
                        )
            return
        except Exception:  # noqa: BLE001
            if seek_rev is not None:
                async with queue.lock:
                    if queue.generation == expected_gen and queue.active and queue.seek_revision == seek_rev:
                        st_after = self._hass.states.get(target_id)
                        queue.end_seek(
                            resume_stopwatch=(st_after is not None and st_after.state == MediaPlayerState.PLAYING)
                        )
            _LOGGER.debug("Best-effort seek failed")

    async def _async_periodic_progress_tick(
        self,
        queue: PlayerQueue,
        expected_gen: int,
        item: QueueItem,
    ) -> None:
        try:
            async with queue.lock:
                if queue.generation != expected_gen:
                    return
                if not queue.active:
                    if queue.progress_unsub is not None:
                        queue.progress_unsub()
                        queue.progress_unsub = None
                    return
                state = self._hass.states.get(queue.target_entity_id)
                if state is None or state.state != MediaPlayerState.PLAYING:
                    return
                if not self._is_owned_state_content(queue, state.attributes.get(ATTR_MEDIA_CONTENT_ID)):
                    return
                if queue.is_seek_pending_active(player_state=state.state):
                    return
                pos_ms = self._estimate_position_ms(queue, state)
                entry_id = queue.entry_id
                listened_ms = queue.current_listened_ms()
                seen = queue.seen_playing
                seek_rev = queue.seek_revision
                pos_confirmed = queue.position_confirmed
                self._capture_last_playback_locked(queue, save_now=False)
            if item.kind in ("podcast", "book_part"):
                await self._save_progress_serialized(
                    queue,
                    entry_id,
                    item,
                    pos_ms,
                    listened_ms=listened_ms,
                    seen_playing=seen,
                    completed=False,
                    expected_gen=expected_gen,
                    expected_seek_rev=seek_rev,
                    position_confirmed=pos_confirmed,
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
        expected_seek_rev: int | None = None,
        position_confirmed: bool | None = None,
    ) -> None:
        key = item.progress_key
        if key is None:
            return
        lock = queue.progress_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if expected_gen is not None and (queue.generation != expected_gen or not queue.active):
                return
            if expected_seek_rev is not None and queue.seek_revision != expected_seek_rev:
                return
            if not completed and key in queue.finalized_keys:
                return
            # Never overwrite server book/podcast bookmark (neither lower nor higher)
            # while initial resume seek has not been confirmed at snapshot time.
            is_confirmed = queue.position_confirmed if position_confirmed is None else position_confirmed
            if (
                not completed
                and item.kind in ("podcast", "book_part")
                and item.resume_position_ms > 0
                and not is_confirmed
            ):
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
            pos_confirmed = queue.position_confirmed
            if not natural_end and item.resume_position_ms > 0 and not pos_confirmed:
                return None
            return (
                "progress",
                queue,
                entry_id,
                item,
                pos_ms,
                listened_ms,
                queue.seen_playing,
                natural_end,
                pos_confirmed,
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
            queue, entry_id, item, pos_ms, listened_ms, seen_playing, natural_end, pos_confirmed = args
            await self._save_progress_serialized(
                queue,
                entry_id,
                item,
                pos_ms,
                listened_ms=listened_ms,
                seen_playing=seen_playing,
                completed=natural_end,
                position_confirmed=pos_confirmed,
            )

    async def _handle_player_state_change(
        self,
        owner_key: str,
        changed_entity_id: str,
        old_state: State | None,
        new_state: State | None,
        *,
        expected_gen: int | None = None,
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
            if expected_gen is not None and queue.generation != expected_gen:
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
                # Ignore stale pre-start content_id echoed by DLNA/Cast while play_media is in flight
                # or during the startup grace window before the player reports our new stream URL.
                cid_str = str(content_id)
                is_stale_pre_start = queue.play_media_in_flight or (
                    not queue.seen_playing
                    and (time.monotonic() - queue.item_started_mono) < _START_STALE_CONTENT_GRACE_S
                    and (
                        (
                            queue.stale_content_id_before_start is not None
                            and cid_str == queue.stale_content_id_before_start
                        )
                        or "/api/apertonodo/stream/" in cid_str
                    )
                )
                is_stale_clear_echo = (
                    new_val == MediaPlayerState.IDLE
                    and not queue.manual_stop
                    and not self._is_esphome_player(queue.target_entity_id)
                    and self._is_recent_clear_stop_echo(queue, content_id)
                )
                if is_stale_pre_start or is_stale_clear_echo:
                    if is_stale_clear_echo:
                        queue.clear_echo_idle_seen = True
                    _LOGGER.debug(
                        "Ignoring stale %s content_id on %s",
                        "clear-stop echo" if is_stale_clear_echo else "pre-start",
                        queue.target_entity_id,
                    )
                else:
                    prev_final = self._snapshot_finalize_locked(queue, natural_end=False)
                    self._release_locked(queue)
            elif new_val == MediaPlayerState.BUFFERING:
                # Buffering must not inflate real listened_ms.
                queue.clear_echo_idle_seen = False
                queue.cancel_idle_confirm_task()
                queue.pause_stopwatch()
            elif new_val == MediaPlayerState.PLAYING:
                # 3. Confirm ownership (ESPHome players do not expose media_content_id in state).
                if self._is_owned_state_content(queue, content_id):
                    queue.clear_echo_idle_seen = False
                    queue.cancel_idle_confirm_task()
                    queue.seen_playing = True
                    queue.playing_event.set()
                    p_st_play = get_pulsar_status(self._hass, queue.target_entity_id)
                    if (
                        p_st_play is not None
                        and p_st_play.get("s") in ("play", "load")
                        and isinstance(p_st_play.get("p"), int)
                        and p_st_play["p"] > 0
                    ):
                        queue.pulsar_play_id = int(p_st_play["p"])
                        queue.pulsar_boot_id = str(p_st_play.get("b") or "")
                    raw_dur_play = new_state.attributes.get(ATTR_MEDIA_DURATION)
                    if isinstance(raw_dur_play, (int, float)) and raw_dur_play > 0:
                        queue.observed_duration_ms = int(raw_dur_play * 1000)
                    elif (
                        p_st_play is not None
                        and isinstance(p_st_play.get("dur"), (int, float))
                        and p_st_play["dur"] > 0
                    ):
                        queue.observed_duration_ms = int(p_st_play["dur"])
                    if not queue.is_seek_pending_active(player_state=new_val) and queue.play_started_mono is None:
                        queue.play_started_mono = time.monotonic()
                    async_dispatcher_send(self._hass, SIGNAL_QUEUE_UPDATED, queue.target_entity_id)
                elif queue.seen_playing and not content_id:
                    # Already-owned track resuming/continuing after a transient unattributed IDLE(None)
                    # on DLNA/Cast when the player reports PLAYING without media_content_id.
                    queue.clear_echo_idle_seen = False
                    queue.cancel_idle_confirm_task()
                    if not queue.is_seek_pending_active(player_state=new_val) and queue.play_started_mono is None:
                        queue.play_started_mono = time.monotonic()
                    async_dispatcher_send(self._hass, SIGNAL_QUEUE_UPDATED, queue.target_entity_id)
            elif new_val == MediaPlayerState.PAUSED:
                # 4. Paused -> stop stopwatch, refresh last-playback snapshot, and persist podcast/book progress.
                queue.clear_echo_idle_seen = False
                queue.cancel_idle_confirm_task()
                queue.pause_stopwatch()
                if queue.seen_playing and not queue.is_seek_pending_active():
                    self._capture_last_playback_locked(queue, save_now=False)
                item = queue.current_item
                if (
                    item is not None
                    and item.kind in ("podcast", "book_part")
                    and queue.seen_playing
                    and not queue.is_seek_pending_active()
                ):
                    pos_ms = self._estimate_position_ms(queue, new_state)
                    pause_progress = (
                        queue,
                        queue.entry_id,
                        item,
                        pos_ms,
                        queue.current_listened_ms(),
                        queue.seen_playing,
                        queue.generation,
                        queue.seek_revision,
                        queue.position_confirmed,
                    )
                async_dispatcher_send(self._hass, SIGNAL_QUEUE_UPDATED, queue.target_entity_id)
            elif new_val == MediaPlayerState.IDLE and (
                old_val in (MediaPlayerState.PLAYING, MediaPlayerState.BUFFERING)
                or (old_val == MediaPlayerState.PAUSED and queue.seen_playing)
                or (old_val == MediaPlayerState.IDLE and queue.seen_playing and queue.clear_echo_idle_seen)
            ):
                queue.clear_echo_idle_seen = False
                # Transient IDLE emitted while a seek is in flight must NEVER finalize, release, or broken-skip.
                if queue.is_seek_pending_active():
                    queue.pause_stopwatch()
                    return
                # Defer release on a delayed unattributed IDLE right after clear_queue(stop_if_active=True):
                # pause stopwatch immediately so idle time is never counted, then confirm whether the player
                # stayed IDLE (real remote stop -> finalize & release) or recovered to PLAYING (stale echo).
                echo = self._last_clear_stop.get(queue.owner_key)
                if (
                    echo is not None
                    and (time.monotonic() - echo.stopped_mono) <= _CLEAR_STOP_ECHO_WINDOW_S
                    and not queue.manual_stop
                    and not self._is_esphome_player(queue.target_entity_id)
                    and not self._matches_owned_content(queue, content_id)
                ):
                    queue.pause_stopwatch()
                    if queue.idle_confirm_task is None or queue.idle_confirm_task.done():
                        self._schedule_unattributed_idle_confirm_locked(queue)
                    return
                queue.pause_stopwatch()
                # 5. PLAYING/BUFFERING -> IDLE: distinguish natural end, broken stream, and manual Stop.
                id_matches = self._is_owned_state_content(queue, content_id)
                item = queue.current_item
                can_auto = self._auto_advance_allowed(queue.target_entity_id) and not queue.manual_stop
                pulsar_st = get_pulsar_status(self._hass, queue.target_entity_id)
                pulsar_end_reason: str | None = None
                if (
                    pulsar_st is not None
                    and pulsar_st.get("s") == "idle"
                    and queue.pulsar_play_id is not None
                    and pulsar_st.get("p") == queue.pulsar_play_id
                    and (not queue.pulsar_boot_id or str(pulsar_st.get("b") or "") == queue.pulsar_boot_id)
                ):
                    raw_end = str(pulsar_st.get("end") or "")
                    if raw_end in ("eos", "stopped", "replaced", "error"):
                        pulsar_end_reason = raw_end
                resolved_rt = self._get_runtime(queue.entry_id)
                was_active_play = old_val in (MediaPlayerState.PLAYING, MediaPlayerState.BUFFERING)
                is_terminal_stalled = bool(
                    was_active_play
                    and can_auto
                    and id_matches
                    and not queue.manual_stop
                    and resolved_rt is not None
                    and resolved_rt[1].proxy_store.is_stream_terminal_stalled(queue.current_grant_id)
                )
                stream_eof_mono = (
                    resolved_rt[1].proxy_store.get_stream_eof_mono(queue.current_grant_id)
                    if resolved_rt is not None
                    else None
                )
                is_natural = bool(
                    not is_terminal_stalled
                    and not queue.manual_stop
                    and old_val == MediaPlayerState.PLAYING
                    and queue.seen_playing
                    and id_matches
                    and self._reached_natural_end(
                        queue,
                        item,
                        new_state,
                        pulsar_end_reason=pulsar_end_reason,
                        stream_eof_mono=stream_eof_mono,
                    )
                )

                stream_failure: str | None = None
                if is_terminal_stalled and resolved_rt is not None:
                    stream_failure = (
                        resolved_rt[1].proxy_store.get_stream_failure(queue.current_grant_id)
                        or "upstream_stalled"
                    )
                elif was_active_play and not is_natural and can_auto and id_matches:
                    if pulsar_end_reason == "error":
                        stream_failure = "pulsar_decoder_error"
                    if stream_failure is None and resolved_rt is not None:
                        _, rt = resolved_rt
                        stream_failure = rt.proxy_store.get_stream_failure(queue.current_grant_id)
                        if stream_failure is None:
                            eof_mono = rt.proxy_store.get_stream_eof_mono(queue.current_grant_id)
                            if eof_mono is not None and (time.monotonic() - eof_mono) <= 3.0:
                                stream_failure = "premature_eof_decoder_error"
                    if stream_failure is None and old_val == MediaPlayerState.BUFFERING and not queue.seen_playing:
                        stream_failure = "buffering_aborted"

                should_retry_repeat_one = bool(
                    stream_failure is not None
                    and can_auto
                    and queue.repeat_mode == REPEAT_ONE
                    and queue.repeat_error_retries < 1
                    and queue.consecutive_stream_failures < MAX_CONSECUTIVE_SKIP
                )
                should_skip_broken = bool(
                    stream_failure is not None
                    and not should_retry_repeat_one
                    and can_auto
                    and queue.index + 1 < len(queue.items)
                    and queue.consecutive_stream_failures < MAX_CONSECUTIVE_SKIP
                )

                if should_retry_repeat_one:
                    queue.repeat_error_retries += 1
                    queue.consecutive_stream_failures += 1
                    if queue.current_grant_id:
                        resolved_rt = self._get_runtime(queue.entry_id)
                        if resolved_rt is not None:
                            resolved_rt[1].proxy_store.revoke_grant(queue.current_grant_id)
                    queue.cancel_background_tasks(include_resolve=True)
                    if item is not None:
                        item.resume_position_ms = 0
                    queue.generation += 1
                    advance_gen = queue.generation
                elif should_skip_broken:
                    queue.consecutive_stream_failures += 1
                    queue.repeat_error_retries = 0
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
                    elif queue.repeat_mode == REPEAT_ONE and item is not None:
                        queue.consecutive_stream_failures = 0
                        queue.repeat_error_retries = 0
                        item.resume_position_ms = 0
                        queue.generation += 1
                        advance_gen = queue.generation
                    elif queue.index + 1 < len(queue.items):
                        queue.consecutive_stream_failures = 0
                        queue.repeat_error_retries = 0
                        queue.index += 1
                        queue.generation += 1
                        advance_gen = queue.generation
                    elif queue.repeat_mode == REPEAT_ALL and len(queue.items) > 0:
                        queue.consecutive_stream_failures = 0
                        queue.repeat_error_retries = 0
                        queue.index = 0
                        queue.items[0].resume_position_ms = 0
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
            q_ref, eid, item, pos_ms, l_ms, seen, gen, srev, pos_conf = pause_progress
            await self._save_progress_serialized(
                q_ref,
                eid,
                item,
                pos_ms,
                listened_ms=l_ms,
                seen_playing=seen,
                completed=False,
                expected_gen=gen,
                expected_seek_rev=srev,
                position_confirmed=pos_conf,
            )

        if advance_gen is not None:
            try:
                await self._run_start_from_index(queue, advance_gen)
            except HomeAssistantError as err:
                _LOGGER.warning("Auto-advance failed for %s: %s", queue.target_entity_id, err)
