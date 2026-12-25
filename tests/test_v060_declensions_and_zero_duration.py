"""Tests for v0.6.0: Russian declension search fallbacks and duration_ms=0 queue advancement."""

from __future__ import annotations

import time
from types import SimpleNamespace

from homeassistant.components.media_player import MediaPlayerState
from homeassistant.core import State

from custom_components.apertonodo.queue import PlayerQueue, QueueItem, QueueManager
from custom_components.apertonodo.services import _ru_declension_fallbacks


def test_ru_declension_fallbacks_common_artists() -> None:
    """Genitive/accusative Russian artist forms yield exact nominative candidates."""
    assert "джо коккер" in [c.lower() for c in _ru_declension_fallbacks("Джо Коккера")]
    assert "дуа липа" in [c.lower() for c in _ru_declension_fallbacks("Дуа Липу")]
    assert "виктор цой" in [c.lower() for c in _ru_declension_fallbacks("Виктора Цоя")]
    assert "владимир высоцкий" in [c.lower() for c in _ru_declension_fallbacks("Владимира Высоцкого")]
    assert "король и шут" in [c.lower() for c in _ru_declension_fallbacks("Короля и Шута")]
    assert "земфира" in [c.lower() for c in _ru_declension_fallbacks("Земфиру")]
    assert "металлика" in [c.lower() for c in _ru_declension_fallbacks("Металлику")]
    assert "сплин" in [c.lower() for c in _ru_declension_fallbacks("Сплина")]
    assert "нирвана" in [c.lower() for c in _ru_declension_fallbacks("Нирвану")]
    # Latin queries remain untouched.
    assert _ru_declension_fallbacks("Joe Cocker") == []
    assert _ru_declension_fallbacks("Dua Lipa") == []


def _make_qm(is_esphome: bool) -> QueueManager:
    qm = QueueManager.__new__(QueueManager)
    qm._hass = SimpleNamespace(states=SimpleNamespace(get=lambda _eid: None))
    qm._is_esphome_player = lambda _eid: is_esphome  # type: ignore[method-assign]
    return qm


def test_dlna_zero_duration_uses_observed_duration_on_idle() -> None:
    """When backend duration_ms=0 and DLNA clears media_duration on IDLE, observed_duration_ms advances."""
    qm = _make_qm(is_esphome=False)
    item = QueueItem(
        kind="track",
        track_id="b3b922d1",
        title="Feelin' Alright",
        artist="Joe Cocker",
        duration_ms=0,
    )
    q = PlayerQueue(owner_key="o1", entry_id="e1", target_entity_id="media_player.tv_living_dlna")
    q.items = [item]
    q.index = 0
    q.seen_playing = True
    q.observed_duration_ms = 260_000  # Cached from PLAYING state before IDLE cleared it
    q.accumulated_play_ms = 259_000

    idle_state = State("media_player.tv_living_dlna", MediaPlayerState.IDLE, {})
    assert qm._reached_natural_end(q, item, idle_state, stream_eof_mono=time.monotonic()) is True

    # Premature manual stop at 60s of a 260s song must NOT advance!
    q.accumulated_play_ms = 60_000
    assert qm._reached_natural_end(q, item, idle_state, stream_eof_mono=time.monotonic()) is False


def test_dlna_zero_duration_advances_on_stream_eof_when_player_omits_duration() -> None:
    """If both backend and DLNA omit duration, stream EOF + >=25s played counts as natural end."""
    qm = _make_qm(is_esphome=False)
    item = QueueItem(
        kind="track",
        track_id="b3b922d1",
        title="Feelin' Alright",
        artist="Joe Cocker",
        duration_ms=0,
    )
    q = PlayerQueue(owner_key="o1", entry_id="e1", target_entity_id="media_player.tv_living_dlna")
    q.items = [item]
    q.index = 0
    q.seen_playing = True
    q.accumulated_play_ms = 260_000

    idle_state = State("media_player.tv_living_dlna", MediaPlayerState.IDLE, {})
    assert qm._reached_natural_end(q, item, idle_state, stream_eof_mono=time.monotonic()) is True
    # Without stream EOF, unknown-duration DLNA IDLE must NOT advance.
    assert qm._reached_natural_end(q, item, idle_state, stream_eof_mono=None) is False
    # Too short (<25s) must NOT advance.
    q.accumulated_play_ms = 10_000
    assert qm._reached_natural_end(q, item, idle_state, stream_eof_mono=time.monotonic()) is False


def test_esphome_zero_duration_resumed_tail_advances_after_20s() -> None:
    """Resumed tail (~20s left) of a duration_ms=0 track on Mini 2 advances instead of stopping."""
    qm = _make_qm(is_esphome=True)
    item = QueueItem(
        kind="track",
        track_id="b3b922d1",
        title="Feelin' Alright",
        artist="Joe Cocker",
        duration_ms=0,
        resume_position_ms=240_000,
    )
    q = PlayerQueue(owner_key="o1", entry_id="e1", target_entity_id="media_player.speaker_mini2")
    q.items = [item]
    q.index = 0
    q.seen_playing = True
    q.position_anchor_ms = 240_000
    q.accumulated_play_ms = 19_800  # < 25s, exact Mini 2 13:12:51 case!

    idle_state = State("media_player.iandeks_stantsiia_mini_2_media_player", MediaPlayerState.IDLE, {})
    assert qm._reached_natural_end(q, item, idle_state, stream_eof_mono=time.monotonic()) is True
    # Even without resume_position_ms, 19.8s + stream_eof_mono >= 5s advances on ESPHome.
    q.position_anchor_ms = 0
    item.resume_position_ms = 0
    assert qm._reached_natural_end(q, item, idle_state, stream_eof_mono=time.monotonic()) is True
    # Premature 2s stop does NOT advance.
    q.accumulated_play_ms = 2_000
    assert qm._reached_natural_end(q, item, idle_state, stream_eof_mono=time.monotonic()) is False
