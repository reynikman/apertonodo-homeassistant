"""Card A1: RED->GREEN regression tests + Hypothesis stateful invariants for QueueManager."""

from __future__ import annotations

import asyncio
import time

import pytest
from homeassistant.components.media_player import (
    ATTR_MEDIA_CONTENT_ID,
    ATTR_MEDIA_DURATION,
    ATTR_MEDIA_POSITION,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.const import ATTR_SUPPORTED_FEATURES
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from hypothesis import settings as hyp_settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from custom_components.apertonodo.queue import PlayerQueue, QueueItem

from .conftest import (
    BOOK_1_ID,
    TRACK_1_ID,
    TRACK_2_ID,
    MockApertonodoServer,
    register_fake_media_player,
    setup_apertonodo_entry,
)


async def test_a1_transfer_at_position_zero_overwrites_old_resume_position(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Bug #1: transfer when player position is 0 must NOT fall back to wall_ms or preserve old resume_position_ms."""
    register_fake_media_player(
        hass,
        "media_player.src_tv",
        platform="cast",
        features=int(
            MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.SEEK | MediaPlayerEntityFeature.STOP
        ),
    )
    register_fake_media_player(
        hass,
        "media_player.dst_tv",
        platform="cast",
        features=int(
            MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.SEEK | MediaPlayerEntityFeature.STOP
        ),
    )
    entry = await setup_apertonodo_entry(hass, mock_apertonodo)
    qm = entry.runtime_data.queue_manager

    items = [
        QueueItem(
            kind="book_part",
            title="Dune — Part 1",
            book_id=BOOK_1_ID,
            book_part=1,
            book_total_parts=2,
            duration_ms=600_000,
            resume_position_ms=120_000,
        )
    ]
    await qm.async_play_items(entry.entry_id, "media_player.src_tv", items)
    src_q = qm.get_queue("media_player.src_tv")
    assert src_q is not None
    # Simulate 20s listened, then user restarted to exact 0s.
    src_q.accumulated_play_ms = 20_000
    src_q.play_started_mono = None
    hass.states.async_set(
        "media_player.src_tv",
        MediaPlayerState.PAUSED,
        {
            ATTR_MEDIA_CONTENT_ID: src_q.current_external_url,
            ATTR_MEDIA_POSITION: 0.0,
            ATTR_MEDIA_DURATION: 600.0,
            ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.SEEK),
        },
    )

    transferred = await qm.async_transfer_queue("media_player.dst_tv", source_entity_id="media_player.src_tv")
    assert transferred.resume_position_ms == 0


async def test_a1_long_audiobook_stop_5min_before_end_is_not_natural_end(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Bug #2: Stopping a 2-hour audiobook 5 minutes before end (95.8%) must NOT be treated as natural end."""
    calls = register_fake_media_player(hass, "media_player.demo_tv", platform="cast")
    entry = await setup_apertonodo_entry(hass, mock_apertonodo)
    qm = entry.runtime_data.queue_manager

    chapters = [
        QueueItem(
            kind="track",
            title="Long Track — Part 1",
            artist="Author",
            track_id=TRACK_1_ID,
            duration_ms=7_200_000,  # 2 hours
        ),
        QueueItem(
            kind="track",
            title="Long Track — Part 2",
            artist="Author",
            track_id=TRACK_2_ID,
            duration_ms=7_200_000,
        ),
    ]
    await qm.async_play_items(entry.entry_id, "media_player.demo_tv", chapters)
    q = qm.get_queue("media_player.demo_tv")
    assert q is not None
    url1 = q.current_external_url
    q.accumulated_play_ms = 6_900_000  # 1h55m
    q.play_started_mono = None

    hass.states.async_set(
        "media_player.demo_tv",
        MediaPlayerState.PLAYING,
        {ATTR_MEDIA_CONTENT_ID: url1, ATTR_MEDIA_POSITION: 6900.0, ATTR_MEDIA_DURATION: 7200.0},
    )
    await hass.async_block_till_done()

    # Direct predicate check: 5 minutes before end (95.8%) must NOT be natural end!
    idle_attrs = {ATTR_MEDIA_CONTENT_ID: url1, ATTR_MEDIA_POSITION: 6900.0, ATTR_MEDIA_DURATION: 7200.0}
    hass.states.async_set("media_player.demo_tv", MediaPlayerState.IDLE, idle_attrs)
    assert not qm._reached_natural_end(q, chapters[0], hass.states.get("media_player.demo_tv"))
    await hass.async_block_till_done()

    play_calls = [c for c in calls if c["service"] == "play_media"]
    assert len(play_calls) == 1, "5 minutes before end of a 2h track/book must NOT auto-advance"
    assert not q.active


async def test_a1_seek_back_on_no_telemetry_player_does_not_cause_false_natural_end(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Bug #3: After seeking back near start, high listened_ms must NOT trigger _reached_natural_end."""
    calls = register_fake_media_player(hass, "media_player.mini2", platform="esphome")
    entry = await setup_apertonodo_entry(hass, mock_apertonodo)
    qm = entry.runtime_data.queue_manager

    tracks = [
        QueueItem(kind="track", title="Track 1", artist="Band", track_id=TRACK_1_ID, duration_ms=200_000),
        QueueItem(kind="track", title="Track 2", artist="Band", track_id=TRACK_2_ID, duration_ms=200_000),
    ]
    await qm.async_play_items(entry.entry_id, "media_player.mini2", tracks)
    q = qm.get_queue("media_player.mini2")
    assert q is not None
    url1 = q.current_external_url

    hass.states.async_set("media_player.mini2", MediaPlayerState.PLAYING, {ATTR_MEDIA_CONTENT_ID: url1})
    await hass.async_block_till_done()

    # User listened 192s of a 200s track, then sought back to 10s, then stopped after 5s.
    q.accumulated_play_ms = 192_000
    q.play_started_mono = None
    assert hasattr(q, "apply_confirmed_seek"), "PlayerQueue must separate position anchor from listened_ms"
    q.apply_confirmed_seek(10_000)
    q.accumulated_play_ms += 5_000  # listened_ms is now 197_000, position is 15_000!

    hass.states.async_set("media_player.mini2", MediaPlayerState.IDLE, {ATTR_MEDIA_CONTENT_ID: url1})
    await hass.async_block_till_done()

    play_calls = [c for c in calls if c["service"] == "play_media"]
    assert len(play_calls) == 1, "Seeking back to 10s and stopping at 15s must NOT trigger natural end"
    assert not q.active


async def test_a1_transfer_aborts_cleanly_if_source_changed_during_wol(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bug #4: If source advances/stops during WOL wait, transfer must abort cleanly."""
    from custom_components.apertonodo import queue as queue_mod

    monkeypatch.setattr(queue_mod, "_TRANSFER_WOL_DELAY_S", 0.05)
    monkeypatch.setattr(queue_mod, "_TRANSFER_WAKE_POLL_INTERVAL_S", 0.05)
    monkeypatch.setattr(queue_mod, "_TRANSFER_WAKE_MAX_POLLS", 6)

    register_fake_media_player(hass, "media_player.src_tv", platform="cast")
    dst_calls = register_fake_media_player(
        hass,
        "media_player.dst_tv",
        platform="cast",
        state="unavailable",
    )
    entry = await setup_apertonodo_entry(hass, mock_apertonodo)
    qm = entry.runtime_data.queue_manager

    tracks = [
        QueueItem(kind="track", title="Track 1", artist="Band", track_id=TRACK_1_ID, duration_ms=200_000),
        QueueItem(kind="track", title="Track 2", artist="Band", track_id=TRACK_2_ID, duration_ms=200_000),
    ]
    await qm.async_play_items(entry.entry_id, "media_player.src_tv", tracks)

    async def _wake_and_advance_source() -> None:
        await asyncio.sleep(0.03)
        # User skips track on source while destination is waking up
        await qm.async_next("media_player.src_tv")
        hass.states.async_set("media_player.dst_tv", MediaPlayerState.IDLE, {})

    wake_task = asyncio.create_task(_wake_and_advance_source())
    with pytest.raises(HomeAssistantError, match="Source playback changed during transfer"):
        await qm.async_transfer_queue(
            "media_player.dst_tv",
            source_entity_id="media_player.src_tv",
            wake_mac="aa:bb:cc:dd:ee:ff",
        )
    await wake_task

    assert [
        c for c in dst_calls if c["service"] == "play_media" and c["data"].get("entity_id") == "media_player.dst_tv"
    ] == []
    src_q = qm.get_queue("media_player.src_tv")
    assert src_q is not None and src_q.active and src_q.index == 1


async def test_a1_manual_stop_blocks_broken_stream_skip(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Bug #5: Explicit manual_stop must block BOTH natural end AND broken-stream auto-skip."""
    calls = register_fake_media_player(hass, "media_player.mini2", platform="esphome")
    entry = await setup_apertonodo_entry(hass, mock_apertonodo)
    qm = entry.runtime_data.queue_manager

    tracks = [
        QueueItem(kind="track", title="Track 1", artist="Band", track_id=TRACK_1_ID, duration_ms=200_000),
        QueueItem(kind="track", title="Track 2", artist="Band", track_id=TRACK_2_ID, duration_ms=200_000),
    ]
    await qm.async_play_items(entry.entry_id, "media_player.mini2", tracks)
    q = qm.get_queue("media_player.mini2")
    assert q is not None
    url1 = q.current_external_url
    assert q.current_grant_id is not None

    hass.states.async_set("media_player.mini2", MediaPlayerState.PLAYING, {ATTR_MEDIA_CONTENT_ID: url1})
    await hass.async_block_till_done()

    # Proxy recorded a fresh EOF right before user hit Stop
    grant = entry.runtime_data.proxy_store._grants[q.current_grant_id]
    grant.eof_mono = time.monotonic()

    assert hasattr(qm, "mark_manual_stop"), "QueueManager must support explicit manual_stop guard"
    qm.mark_manual_stop("media_player.mini2")

    hass.states.async_set("media_player.mini2", MediaPlayerState.IDLE, {ATTR_MEDIA_CONTENT_ID: url1})
    await hass.async_block_till_done()

    play_calls = [c for c in calls if c["service"] == "play_media"]
    assert len(play_calls) == 1, "manual_stop must block broken-stream auto-skip too"
    assert not q.active


async def test_a1_seek_pending_ignores_transient_idle_and_stale_progress_is_dropped(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Invariants I1 + I3: Transient IDLE during seek_pending must not release; stale progress rev is dropped."""
    register_fake_media_player(hass, "media_player.mini2", platform="esphome")
    entry = await setup_apertonodo_entry(hass, mock_apertonodo)
    qm = entry.runtime_data.queue_manager

    items = [
        QueueItem(
            kind="book_part",
            title="Dune — Part 1",
            book_id=BOOK_1_ID,
            book_part=1,
            book_total_parts=2,
            duration_ms=600_000,
        )
    ]
    await qm.async_play_items(entry.entry_id, "media_player.mini2", items)
    q = qm.get_queue("media_player.mini2")
    assert q is not None
    url1 = q.current_external_url

    hass.states.async_set("media_player.mini2", MediaPlayerState.PLAYING, {ATTR_MEDIA_CONTENT_ID: url1})
    await hass.async_block_till_done()

    stale_rev = q.seek_revision
    gen = q.generation
    q.begin_seek()

    # Transient IDLE emitted during Pulsar pipeline reopen must NOT finalize or release queue!
    hass.states.async_set("media_player.mini2", MediaPlayerState.IDLE, {ATTR_MEDIA_CONTENT_ID: url1})
    await hass.async_block_till_done()
    assert q.active and q.generation == gen

    q.apply_confirmed_seek(300_000, duration_ms=600_000)

    # Stale progress snapshot captured BEFORE seek must be silently dropped (I1).
    await qm._save_progress_serialized(
        q,
        entry.entry_id,
        items[0],
        position_ms=12_000,
        listened_ms=12_000,
        seen_playing=True,
        completed=False,
        expected_gen=gen,
        expected_seek_rev=stale_rev,
    )
    assert mock_apertonodo.book_position_posts == []

    # Fresh progress snapshot with current seek_revision IS persisted.
    await qm._save_progress_serialized(
        q,
        entry.entry_id,
        items[0],
        position_ms=300_000,
        listened_ms=12_000,
        seen_playing=True,
        completed=False,
        expected_gen=gen,
        expected_seek_rev=q.seek_revision,
    )
    assert len(mock_apertonodo.book_position_posts) == 1
    assert mock_apertonodo.book_position_posts[0]["items"][0]["position_ms"] == 300_000


async def test_a1_identity_lifecycle_and_unconfirmed_resume_anchor(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Verify session_id, queue_revision, play_id lifecycles and that unconfirmed resume does not fake position."""
    register_fake_media_player(
        hass,
        "media_player.mini2",
        platform="esphome",
        features=int(MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.STOP),  # NO SEEK!
    )
    entry = await setup_apertonodo_entry(hass, mock_apertonodo)
    qm = entry.runtime_data.queue_manager

    items = [
        QueueItem(
            kind="book_part",
            title="Dune — Part 1",
            book_id=BOOK_1_ID,
            book_part=1,
            book_total_parts=2,
            duration_ms=600_000,
            resume_position_ms=180_000,
        ),
        QueueItem(kind="track", title="Track 2", artist="Band", track_id=TRACK_2_ID, duration_ms=200_000),
    ]
    await qm.async_play_items(entry.entry_id, "media_player.mini2", items)
    q = qm.get_queue("media_player.mini2")
    assert q is not None
    session1 = q.session_id
    qrev1 = q.queue_revision
    play1 = q.play_id
    assert session1 != ""
    # Player has NO SEEK -> anchor must stay at 0 (not fake 180_000)!
    assert q.position_anchor_ms == 0

    # Shuffle increments queue_revision, keeps session_id and play_id
    await qm.async_set_shuffle("media_player.mini2", True)
    assert q.session_id == session1
    assert q.play_id == play1

    # Next preserves session_id, increments play_id
    await qm.async_next("media_player.mini2")
    assert q.session_id == session1
    assert q.play_id == play1 + 1

    # Replacing queue creates a new session_id and bumps queue_revision
    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [QueueItem(kind="track", title="New", artist="Band", track_id=TRACK_1_ID, duration_ms=200_000)],
    )
    assert q.session_id != session1
    assert q.queue_revision > qrev1


async def test_a1_seek_pending_timeout_resumes_stopwatch_when_playing() -> None:
    """When seek_pending expires while player is PLAYING, stopwatch must resume automatically."""
    clock = _ClockModel()
    orig = time.monotonic
    time.monotonic = clock
    try:
        q = PlayerQueue(owner_key="entity:media_player.test", target_entity_id="media_player.test")
        q.active = True
        q.play_started_mono = clock()
        clock.advance(5.0)
        q.begin_seek()
        assert q.current_listened_ms() == 5_000
        clock.advance(16.0)  # Exceeds _SEEK_PENDING_TIMEOUT_S (15s)
        assert not q.is_seek_pending_active(player_state=MediaPlayerState.PLAYING)
        assert q.play_started_mono == clock()
        clock.advance(4.0)
        assert q.current_listened_ms() == 9_000
    finally:
        time.monotonic = orig


class _ClockModel:
    """Deterministic monotonic clock for Hypothesis stateful tests."""

    def __init__(self) -> None:
        self.now: float = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _PlayerQueueStateMachine(RuleBasedStateMachine):
    """Independent reference-model Hypothesis machine verifying A0 invariants I1, I2, I3, I4."""

    def __init__(self) -> None:
        super().__init__()
        self.clock = _ClockModel()
        self._orig_mono = time.monotonic
        time.monotonic = self.clock
        self.duration_ms = 240_000
        self.q = PlayerQueue(owner_key="entity:media_player.test", target_entity_id="media_player.test")
        self.q.active = True
        self.q.generation = 1
        self.q.play_id = 1
        self.q.items = [
            QueueItem(kind="track", title="T1", artist="A", track_id=TRACK_1_ID, duration_ms=self.duration_ms)
        ]
        # Independent reference model (fails immediately if listened_ms is mutated to 0!)
        self.ref_listened_ms: int = 0
        self.ref_pos_ms: int = 0
        self.ref_playing: bool = False
        self.ref_buffering: bool = False
        self.ref_seek_pending: bool = False
        self.ref_seek_start_s: float = 0.0
        self.ref_seek_target_ms: int = 0
        self.ref_seek_rev: int = 0
        self.stale_saved_revs: list[int] = []

    def teardown(self) -> None:
        time.monotonic = self._orig_mono

    def _sync_stopwatch_ref(self, dt_s: float) -> None:
        if self.ref_playing and not self.ref_buffering and not self.ref_seek_pending:
            delta_ms = int(dt_s * 1000)
            self.ref_listened_ms += delta_ms
            self.ref_pos_ms = min(self.duration_ms, self.ref_pos_ms + delta_ms)

    @rule(seconds=st.integers(min_value=1, max_value=20))
    def tick_clock(self, seconds: int) -> None:
        self.clock.advance(float(seconds))
        self._sync_stopwatch_ref(float(seconds))
        if self.ref_seek_pending and (self.clock() - self.ref_seek_start_s) >= 15.0:
            # Verify timeout expiry also resumes stopwatch if playing!
            player_st = (
                MediaPlayerState.PLAYING if self.ref_playing and not self.ref_buffering else MediaPlayerState.PAUSED
            )
            assert not self.q.is_seek_pending_active(player_state=player_st)
            self.ref_seek_pending = False

    @rule()
    def start_playing(self) -> None:
        if not self.q.is_seek_pending_active(player_state=MediaPlayerState.PLAYING):
            self.ref_playing = True
            self.ref_buffering = False
            if self.q.play_started_mono is None:
                self.q.play_started_mono = self.clock()

    @rule()
    def enter_buffering(self) -> None:
        self.ref_buffering = True
        self.q.pause_stopwatch()

    @rule()
    def enter_paused(self) -> None:
        self.ref_playing = False
        self.ref_buffering = False
        self.q.pause_stopwatch()

    @rule(target_ms=st.integers(min_value=-30_000, max_value=300_000))
    def start_seek(self, target_ms: int) -> None:
        if self.ref_seek_pending:
            return
        self.stale_saved_revs.append(self.q.seek_revision)
        self.ref_seek_rev = self.q.begin_seek()
        self.ref_seek_pending = True
        self.ref_seek_start_s = self.clock()
        self.ref_seek_target_ms = target_ms

    @rule()
    def confirm_seek(self) -> None:
        if not self.ref_seek_pending:
            return
        resume = self.ref_playing and not self.ref_buffering
        self.q.apply_confirmed_seek(
            self.ref_seek_target_ms,
            duration_ms=self.duration_ms,
            resume_stopwatch=resume,
        )
        self.ref_seek_pending = False
        self.ref_pos_ms = max(0, min(self.ref_seek_target_ms, self.duration_ms))
        # I1: every previously captured seek revision is now strictly stale
        for old_rev in self.stale_saved_revs:
            assert old_rev < self.q.seek_revision

    @rule()
    def reject_seek(self) -> None:
        if not self.ref_seek_pending:
            return
        resume = self.ref_playing and not self.ref_buffering
        self.q.end_seek(resume_stopwatch=resume)
        self.ref_seek_pending = False

    @invariant()
    def check_exact_model_parity_and_invariants(self) -> None:
        # Exact parity against independent reference model (catches current_listened_ms=0 mutation!)
        assert abs(self.q.current_listened_ms() - self.ref_listened_ms) <= 2
        assert abs(self.q.estimated_anchor_position_ms(self.duration_ms) - self.ref_pos_ms) <= 2
        assert 0 <= self.q.estimated_anchor_position_ms(self.duration_ms) <= self.duration_ms
        # I3: during active seek_pending, transient IDLE must never finalize
        if self.ref_seek_pending:
            assert self.q.is_seek_pending_active()


TestA1PlayerQueueStateful = _PlayerQueueStateMachine.TestCase
TestA1PlayerQueueStateful.settings = hyp_settings(max_examples=80, stateful_step_count=40, deadline=None)
