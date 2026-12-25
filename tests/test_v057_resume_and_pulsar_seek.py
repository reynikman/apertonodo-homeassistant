"""Regression tests for v0.5.7: resume_playback (Yandex/Alexa semantics), Store persistence, Pulsar seek readiness."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest
from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.components.media_player import MediaPlayerState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.llm import LLMContext, ToolInput

from custom_components.apertonodo import queue as queue_mod
from custom_components.apertonodo.const import (
    AUTO_CONTINUE_ARTIST,
    CONF_ALLOWED_USERS,
    CONF_AUTO_CONTINUE,
    CONF_DEFAULT_PLAYER,
    DOMAIN,
    SERVICE_CLEAR_QUEUE,
    SERVICE_RESUME_PLAYBACK,
    SERVICE_TRANSFER_PLAYBACK,
)
from custom_components.apertonodo.llm import ApertonodoQueueControlTool
from custom_components.apertonodo.queue import QueueItem, QueueManager

from .conftest import (
    BOOK_1_ID,
    TRACK_1_ID,
    TRACK_2_ID,
    TRACK_3_ID,
    MockApertonodoServer,
    register_fake_media_player,
    setup_apertonodo_entry,
)


def _llm_ctx(user_id: str | None = None, lang: str = "ru") -> LLMContext:
    return LLMContext(
        platform="test",
        context=Context(user_id=user_id),
        language=lang,
        assistant="conversation",
        device_id=None,
    )


async def test_resume_after_stop_yandex_position_window_and_podcast(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resume after stop:
    - Music stopped <=2h ago mid-track -> restores exact track & stopped position.
    - Music stopped >2h ago -> restores exact track from 0:00.
    - Music stopped within 5s of end -> restores from 0:00.
    - Podcast stopped >2h ago -> ALWAYS preserves exact stopped position.
    """
    monkeypatch.setattr(queue_mod, "_DLNA_SEEK_SETTLE_S", 0.0)
    monkeypatch.setattr(queue_mod, "_DLNA_SEEK_VERIFY_DELAY_S", 0.0)

    area_reg = ar.async_get(hass)
    living = area_reg.async_create("Гостиная")
    register_fake_media_player(hass, "media_player.mini2", platform="esphome", state=MediaPlayerState.IDLE)
    er.async_get(hass).async_update_entity("media_player.mini2", area_id=living.id)

    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.mini2", CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST},
    )
    qm = entry.runtime_data.queue_manager

    # 1. Start track, simulate listening to 65s, then clear/stop queue.
    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [
            QueueItem(kind="track", title="Чёрный кот", artist="Браво", track_id=TRACK_1_ID, duration_ms=180_000),
            QueueItem(kind="track", title="Вася", artist="Браво", track_id=TRACK_2_ID, duration_ms=190_000),
        ],
        auto_continue_mode=AUTO_CONTINUE_ARTIST,
        seed_artist="Браво",
        cascade_artist_limit=3,
    )
    q = qm.get_queue("media_player.mini2")
    assert q is not None
    q.position_anchor_ms = 65_000
    q.position_anchor_listened_ms = q.accumulated_play_ms
    q.play_started_mono = None  # Anchor exactly at 65_000ms
    await hass.services.async_call(
        DOMAIN, SERVICE_CLEAR_QUEUE, {"target_player": "media_player.mini2"}, blocking=True
    )
    assert q.active is False

    # 1a. Resume immediately (within 2h) -> preserves 65_000ms position AND next track in queue!
    res = await hass.services.async_call(
        DOMAIN, SERVICE_RESUME_PLAYBACK, {}, blocking=True, return_response=True
    )
    assert res and res["status"] == "resumed"
    assert res["track"] == "Браво — Чёрный кот"
    assert q.active is True
    assert q.current_item is not None and q.current_item.resume_position_ms == 65_000
    assert len(q.items) >= 2 and q.items[1].track_id == TRACK_2_ID

    # 1b. Stop again, age snapshot to 3 hours ago (> 7200s) -> starts cleanly from 0:00!
    await qm.async_clear("media_player.mini2")
    snap = qm._last_playback[entry.entry_id]
    snap.position_ms = 65_000
    snap.saved_at_epoch = time.time() - 3 * 3600
    res_old = await hass.services.async_call(
        DOMAIN, SERVICE_RESUME_PLAYBACK, {}, blocking=True, return_response=True
    )
    assert res_old and res_old["status"] == "resumed"
    assert q.current_item is not None and q.current_item.resume_position_ms == 0

    # 1c. Near-end position (178s of 180s) -> resets to 0:00!
    await qm.async_clear("media_player.mini2")
    snap = qm._last_playback[entry.entry_id]
    snap.position_ms = 178_000
    snap.saved_at_epoch = time.time()
    await hass.services.async_call(DOMAIN, SERVICE_RESUME_PLAYBACK, {}, blocking=True)
    assert q.current_item is not None and q.current_item.resume_position_ms == 0

    # 1d. Podcast stopped 5 hours ago at 1200s -> ALWAYS preserves 1_200_000ms!
    await qm.async_clear("media_player.mini2")
    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [
            QueueItem(
                kind="podcast",
                title="Episode 1",
                artist="Podcast",
                feed_url="https://example.com/feed.xml",
                episode_guid="ep-1",
                audio_url="https://example.com/ep1.mp3",
                duration_ms=3_600_000,
            )
        ],
    )
    q.position_anchor_ms = 1_200_000
    q.position_anchor_listened_ms = q.accumulated_play_ms
    q.play_started_mono = None
    await qm.async_clear("media_player.mini2")
    qm._last_playback[entry.entry_id].saved_at_epoch = time.time() - 5 * 3600
    await hass.services.async_call(DOMAIN, SERVICE_RESUME_PLAYBACK, {}, blocking=True)
    assert q.current_item is not None and q.current_item.resume_position_ms == 1_200_000


async def test_resume_persistence_history_fallback_paused_and_acl(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Store reload, server /v1/history fallback, paused instant media_play, WoL wake, and ACL isolation."""
    monkeypatch.setattr(queue_mod, "_TRANSFER_WOL_DELAY_S", 0.0)
    monkeypatch.setattr(queue_mod, "_TRANSFER_WAKE_POLL_INTERVAL_S", 0.0)

    calls = register_fake_media_player(hass, "media_player.mini2", platform="esphome", state=MediaPlayerState.IDLE)
    register_fake_media_player(hass, "media_player.tv_dlna", platform="dlna_dmr", state=MediaPlayerState.OFF)

    wol_calls: list[dict[str, Any]] = []

    async def _fake_wol(call: Any) -> None:
        wol_calls.append(dict(call.data))
        hass.states.async_set("media_player.tv_dlna", MediaPlayerState.IDLE, {})

    hass.services.async_register("wake_on_lan", "send_magic_packet", _fake_wol)

    user_a = await hass.auth.async_create_user("Alice", group_ids=[GROUP_ID_USER])
    user_b = await hass.auth.async_create_user("Bob", group_ids=[GROUP_ID_USER])

    entry_a = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={
            CONF_DEFAULT_PLAYER: "media_player.mini2",
            CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST,
            CONF_ALLOWED_USERS: [user_a.id],
        },
    )
    entry_b = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        username="bob",
        options={
            CONF_DEFAULT_PLAYER: "media_player.mini2",
            CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST,
            CONF_ALLOWED_USERS: [user_b.id],
        },
    )
    qm = entry_a.runtime_data.queue_manager

    # 1. Active PAUSED queue -> instant media_play without re-resolving stream.
    await qm.async_play_items(
        entry_a.entry_id,
        "media_player.mini2",
        [QueueItem(kind="track", title="Группа крови", artist="Кино", track_id=TRACK_1_ID, duration_ms=284_000)],
        context=Context(user_id=user_a.id),
    )
    hass.states.async_set("media_player.mini2", MediaPlayerState.PAUSED, {})
    calls.clear()
    res_p = await hass.services.async_call(
        DOMAIN,
        SERVICE_RESUME_PLAYBACK,
        {"entry_id": entry_a.entry_id},
        blocking=True,
        return_response=True,
        context=Context(user_id=user_a.id),
    )
    assert res_p and res_p["status"] == "resumed"
    assert any(c["service"] == "media_play" and c["data"]["entity_id"] == "media_player.mini2" for c in calls)
    assert not any(c["service"] == "play_media" for c in calls)

    # 2. Stop queue -> snapshot saved to Store -> simulate fresh QueueManager reload after HA restart!
    await qm.async_clear("media_player.mini2", context=Context(user_id=user_a.id))
    qm2 = QueueManager(hass)
    await qm2._ensure_last_playback_loaded()
    assert entry_a.entry_id in qm2._last_playback
    assert qm2._last_playback[entry_a.entry_id].items[0].track_id == TRACK_1_ID
    assert entry_b.entry_id not in qm2._last_playback  # Strictly isolated per entry_id!

    # 3. User B has NO local snapshot -> falls back to server /v1/history (with WoL wake on offline TV!)
    async def _fake_history(*, limit: int = 10) -> list[dict[str, Any]]:
        return [{"id": TRACK_3_ID, "title": "История Трек", "artist": "Артист", "duration_ms": 200_000}]

    monkeypatch.setattr(entry_b.runtime_data.client, "history", _fake_history)
    res_b = await hass.services.async_call(
        DOMAIN,
        SERVICE_RESUME_PLAYBACK,
        {
            "entry_id": entry_b.entry_id,
            "target_player": "media_player.tv_dlna",
            "wake_mac": "00:11:22:33:44:55",
            "wake_broadcast": "192.168.1.255",
        },
        blocking=True,
        return_response=True,
        context=Context(user_id=user_b.id),
    )
    assert res_b and res_b["status"] == "resumed"
    assert res_b["track"] == "Артист — История Трек"
    assert any(w.get("broadcast_address") == "192.168.1.255" and w.get("broadcast_port") == 9 for w in wol_calls)

    # 4. Empty history + no snapshot -> LLM tool action="resume" returns localized Russian no_resume_history!
    qm._last_playback.pop(entry_b.entry_id, None)
    await qm.async_clear("media_player.tv_dlna", context=Context(user_id=user_b.id))
    qm._last_playback.pop(entry_b.entry_id, None)

    async def _empty_history(*, limit: int = 10) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(entry_b.runtime_data.client, "history", _empty_history)
    tool = ApertonodoQueueControlTool(allow_account_select=True)
    tool_res = await tool.async_call(
        hass,
        ToolInput(tool_name=tool.name, tool_args={"action": "resume", "target_player": "media_player.mini2"}),
        _llm_ctx(user_id=user_b.id, lang="ru"),
    )
    assert tool_res.error is True
    assert "истории" in tool_res.data["message"].lower()


async def test_pulsar_seek_waits_for_play_seekable_and_transfer_response(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Transfer TV -> Mini 2 Pulsar:
    1) Waits for Pulsar status s=='play', sk==1, and NEW playback_id != old_p before sending seek!
    2) Retries once on transient rejected (stale_playback).
    3) apertonodo.transfer_playback optional response returns status=='transferred'.
    """
    monkeypatch.setattr(queue_mod, "_PULSAR_SEEK_READY_WAIT_S", 2.0)
    monkeypatch.setattr(queue_mod, "_PULSAR_SEEK_POLL_INTERVAL_S", 0.02)

    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.mini2", CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST},
    )

    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    dev_mini = dev_reg.async_get_or_create(config_entry_id=entry.entry_id, identifiers={("esphome", "mini2_dev")})
    register_fake_media_player(hass, "media_player.mini2", platform="esphome", state=MediaPlayerState.IDLE)
    register_fake_media_player(hass, "media_player.tv_dlna", platform="dlna_dmr", state=MediaPlayerState.PLAYING)
    ent_reg.async_update_entity("media_player.mini2", device_id=dev_mini.id)
    status_ent = ent_reg.async_get_or_create(
        "sensor", "esphome", "mini2_music_status", device_id=dev_mini.id, suggested_object_id="mini2_music_status"
    )
    # Pre-play Pulsar status has OLD playback_id=117, idle
    hass.states.async_set(
        status_ent.entity_id,
        json.dumps({"v": 1, "b": "boot1", "q": 69, "p": 117, "s": "idle", "pos": -1, "dur": 284002, "sk": 0}),
    )

    # Register fake Pulsar seek service:
    # 1st attempt rejects AND drops Pulsar temporarily back to s='load', sk=0 (testing P2-1 readiness loss!)
    # 2nd attempt (only after play/sk=1 returns) succeeds.
    seek_calls: list[dict[str, Any]] = []
    seek_observed_status: list[tuple[str, int, int]] = []
    retry_ready_gate = asyncio.Event()

    async def _fake_pulsar_seek(call: Any) -> None:
        st_now = hass.states.get(status_ent.entity_id)
        parsed = json.loads(st_now.state) if st_now is not None else {}
        seek_observed_status.append((str(parsed.get("s") or ""), int(parsed.get("sk") or 0), int(parsed.get("p") or 0)))
        seek_calls.append(dict(call.data))
        rid = str(call.data["request_id"])
        if len(seek_calls) == 1:
            hass.states.async_set(
                status_ent.entity_id,
                json.dumps(
                    {
                        "v": 1,
                        "b": "boot1",
                        "q": 73,
                        "p": 122,
                        "s": "load",
                        "pos": 0,
                        "dur": 284002,
                        "sk": 0,
                        "rq": rid,
                        "rok": 0,
                        "rerr": "stale_playback",
                        "rpos": 0,
                    }
                ),
            )

            async def _restore_ready_after_delay() -> None:
                await asyncio.sleep(0.06)
                # Ensure NO 2nd seek fired while Pulsar was in load/sk=0!
                assert len(seek_calls) == 1
                retry_ready_gate.set()
                hass.states.async_set(
                    status_ent.entity_id,
                    json.dumps(
                        {
                            "v": 1,
                            "b": "boot1",
                            "q": 74,
                            "p": 122,
                            "s": "play",
                            "pos": 0,
                            "dur": 284002,
                            "sk": 1,
                            "rq": rid,
                            "rok": 0,
                            "rerr": "stale_playback",
                            "rpos": 0,
                        }
                    ),
                )

            asyncio.create_task(_restore_ready_after_delay())
        else:
            hass.states.async_set(
                status_ent.entity_id,
                json.dumps(
                    {
                        "v": 1,
                        "b": "boot1",
                        "q": 75,
                        "p": 122,
                        "s": "play",
                        "pos": int(call.data["value_ms"]),
                        "dur": 284002,
                        "sk": 1,
                        "rq": rid,
                        "rok": 1,
                        "rerr": "",
                        "rpos": int(call.data["value_ms"]),
                    }
                ),
            )

    hass.services.async_register("esphome", "mini2_dev_music_seek", _fake_pulsar_seek)
    # Patch discover_pulsar_target to point at our fake status_ent + service
    from custom_components.apertonodo import seek as seek_mod
    from custom_components.apertonodo.seek import PulsarTargetInfo

    def _fake_discover(_hass: HomeAssistant, eid: str) -> PulsarTargetInfo | None:
        if eid == "media_player.mini2":
            return PulsarTargetInfo(service_name="mini2_dev_music_seek", status_entity_id=status_ent.entity_id)
        return None

    monkeypatch.setattr(queue_mod, "discover_pulsar_target", _fake_discover)
    monkeypatch.setattr(seek_mod, "discover_pulsar_target", _fake_discover)

    qm = entry.runtime_data.queue_manager
    await qm.async_play_items(
        entry.entry_id,
        "media_player.tv_dlna",
        [QueueItem(kind="track", title="Группа крови", artist="Кино", track_id=TRACK_1_ID, duration_ms=284_000)],
    )
    tv_q = qm.get_queue("media_player.tv_dlna")
    assert tv_q is not None
    tv_q.position_anchor_ms = 45_000
    tv_q.position_anchor_listened_ms = tv_q.accumulated_play_ms
    tv_q.play_started_mono = None

    # Simulate Pulsar transitioning: mini2->PLAYING + load (p=122, sk=0) -> play (p=122, sk=1) shortly after play_media
    async def _simulate_pulsar_boot() -> None:
        await asyncio.sleep(0.03)
        hass.states.async_set("media_player.mini2", MediaPlayerState.PLAYING, {})
        hass.states.async_set(
            status_ent.entity_id,
            json.dumps({"v": 1, "b": "boot1", "q": 70, "p": 122, "s": "load", "pos": 0, "dur": -1, "sk": 0}),
        )
        await asyncio.sleep(0.05)
        hass.states.async_set(
            status_ent.entity_id,
            json.dumps({"v": 1, "b": "boot1", "q": 72, "p": 122, "s": "play", "pos": 0, "dur": 284002, "sk": 1}),
        )

    sim_task = asyncio.create_task(_simulate_pulsar_boot())
    tr_res = await hass.services.async_call(
        DOMAIN,
        SERVICE_TRANSFER_PLAYBACK,
        {"source_player": "media_player.tv_dlna", "target_player": "media_player.mini2"},
        blocking=True,
        return_response=True,
    )
    assert tr_res and tr_res["status"] == "transferred"
    assert tr_res["track"] == "Кино — Группа крови"

    mini_q = qm.get_queue("media_player.mini2")
    assert mini_q is not None and mini_q.seek_task is not None
    await asyncio.gather(sim_task, mini_q.seek_task)

    # First seek MUST have waited until p=122 (NOT old p=117!), and retried ONLY after play/sk=1 returned!
    assert retry_ready_gate.is_set()
    assert len(seek_calls) == 2
    assert seek_observed_status == [("play", 1, 122), ("play", 1, 122)]
    assert all(c["playback_id"] == "122" for c in seek_calls)
    assert seek_calls[-1]["value_ms"] == 45_000
    assert mini_q.position_anchor_ms == 45_000


async def test_p0_store_cold_save_preserves_other_entries_and_load_failure_guards_disk(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Astra P0-1 & P2-3 regression:
    1) Cold QueueManager saving entry_a BEFORE ever calling resume/load MUST load existing Store first
       so entry_b's persisted snapshot is NEVER overwritten/erased.
    2) Corrupt entries (non-list seen_track_ids / non-dict payload) are sanitized/isolated without
       breaking valid entries.
    3) If Store.async_load() raises an error, subsequent saves are blocked so on-disk data is never wiped.
    """
    register_fake_media_player(hass, "media_player.mini2", platform="esphome", state=MediaPlayerState.IDLE)

    entry_a = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        username="alice",
        options={CONF_DEFAULT_PLAYER: "media_player.mini2", CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST},
    )
    entry_b = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        username="bob",
        options={CONF_DEFAULT_PLAYER: "media_player.mini2", CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST},
    )

    # Seed disk Store with valid entry_a & entry_b + malformed entry_c & entry_d
    qm_seed = entry_a.runtime_data.queue_manager
    await qm_seed._last_playback_store.async_save(
        {
            "entries": {
                entry_a.entry_id: {
                    "entry_id": entry_a.entry_id,
                    "last_target_entity_id": "media_player.mini2",
                    "items": [
                        {
                            "kind": "track",
                            "title": "Old A",
                            "artist": "Art A",
                            "track_id": TRACK_1_ID,
                            "duration_ms": 180_000,
                        }
                    ],
                    "position_ms": 15_000,
                    "saved_at_epoch": time.time(),
                },
                entry_b.entry_id: {
                    "entry_id": entry_b.entry_id,
                    "last_target_entity_id": "media_player.mini2",
                    "items": [
                        {
                            "kind": "track",
                            "title": "Keep B",
                            "artist": "Bravo",
                            "track_id": TRACK_2_ID,
                            "duration_ms": 210_000,
                        }
                    ],
                    "position_ms": 77_000,
                    "repeat_mode": "all",
                    "seed_artist": "Bravo",
                    "seen_track_ids": [TRACK_2_ID],
                    "saved_at_epoch": time.time(),
                },
                "corrupt_lists_entry": {
                    "entry_id": "corrupt_lists_entry",
                    "last_target_entity_id": "media_player.mini2",
                    "items": [{"kind": "track", "title": "Sanitized C", "artist": "Art C", "track_id": TRACK_3_ID}],
                    "seen_track_ids": 12345,
                    "seen_title_keys": "not-a-list",
                    "saved_at_epoch": time.time(),
                },
                "totally_broken_entry": "not-a-dict",
            }
        }
    )

    # Cold QueueManager: NEVER calls _ensure_last_playback_loaded() directly before play + clear for entry_a!
    qm_cold = QueueManager(hass)
    assert qm_cold._last_playback_loaded is False
    await qm_cold.async_play_items(
        entry_a.entry_id,
        "media_player.mini2",
        [QueueItem(kind="track", title="New A", artist="Kino", track_id=TRACK_3_ID, duration_ms=240_000)],
    )
    await qm_cold.async_clear("media_player.mini2")

    # Verify via 3rd cold QueueManager that entry_b is 100% preserved and corrupt entries didn't break loading!
    qm_verify = QueueManager(hass)
    ok = await qm_verify._ensure_last_playback_loaded()
    assert ok is True
    assert entry_a.entry_id in qm_verify._last_playback
    assert qm_verify._last_playback[entry_a.entry_id].items[0].track_id == TRACK_3_ID
    assert entry_b.entry_id in qm_verify._last_playback
    snap_b = qm_verify._last_playback[entry_b.entry_id]
    assert snap_b.items[0].track_id == TRACK_2_ID
    assert snap_b.position_ms == 77_000
    assert snap_b.repeat_mode == "all"
    assert snap_b.seed_artist == "Bravo"
    assert "corrupt_lists_entry" in qm_verify._last_playback
    assert qm_verify._last_playback["corrupt_lists_entry"].seen_track_ids == []
    assert qm_verify._last_playback["corrupt_lists_entry"].seen_title_keys == []
    assert "totally_broken_entry" not in qm_verify._last_playback

    # Load failure guard: if Store.async_load() raises OSError, _async_save_last_playback MUST NOT write!
    qm_err = QueueManager(hass)
    save_called = False

    async def _boom_load() -> Any:
        raise OSError("simulated disk read failure")

    async def _track_save(_data: Any) -> None:
        nonlocal save_called
        save_called = True

    monkeypatch.setattr(qm_err._last_playback_store, "async_load", _boom_load)
    monkeypatch.setattr(qm_err._last_playback_store, "async_save", _track_save)

    assert await qm_err._ensure_last_playback_loaded() is False
    assert qm_err._last_playback_load_ok is False
    await qm_err._async_save_last_playback()
    assert save_called is False


async def test_p1_pulsar_seek_already_playing_and_timeout_abort(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Astra P1-1 regression:
    1) When Mini 2 is ALREADY playing (p=117, s=='play', sk==1), starting a new track MUST wait for
       a NEW playback_id (p=122, s=='play', sk==1) before sending seek.
    2) If Pulsar stays stuck in s=='load', sk==0 until timeout expires, seek MUST abort cleanly
       without sending any blind seek call.
    """
    monkeypatch.setattr(queue_mod, "_PULSAR_SEEK_READY_WAIT_S", 0.3)
    monkeypatch.setattr(queue_mod, "_PULSAR_SEEK_POLL_INTERVAL_S", 0.02)

    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.mini2", CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST},
    )
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    dev_mini = dev_reg.async_get_or_create(config_entry_id=entry.entry_id, identifiers={("esphome", "mini2_p1")})
    register_fake_media_player(hass, "media_player.mini2", platform="esphome", state=MediaPlayerState.PLAYING)
    ent_reg.async_update_entity("media_player.mini2", device_id=dev_mini.id)
    status_ent = ent_reg.async_get_or_create(
        "sensor", "esphome", "mini2_p1_music_status", device_id=dev_mini.id, suggested_object_id="mini2_p1_music_status"
    )

    seek_calls: list[dict[str, Any]] = []
    seek_observed: list[tuple[str, int, int]] = []

    async def _fake_pulsar_seek(call: Any) -> None:
        st_now = hass.states.get(status_ent.entity_id)
        parsed = json.loads(st_now.state) if st_now is not None else {}
        seek_observed.append((str(parsed.get("s") or ""), int(parsed.get("sk") or 0), int(parsed.get("p") or 0)))
        seek_calls.append(dict(call.data))
        rid = str(call.data["request_id"])
        hass.states.async_set(
            status_ent.entity_id,
            json.dumps(
                {
                    "v": 1,
                    "b": "boot1",
                    "q": 90,
                    "p": int(call.data["playback_id"]),
                    "s": "play",
                    "pos": int(call.data["value_ms"]),
                    "dur": 284002,
                    "sk": 1,
                    "rq": rid,
                    "rok": 1,
                    "rerr": "",
                    "rpos": int(call.data["value_ms"]),
                }
            ),
        )

    hass.services.async_register("esphome", "mini2_p1_music_seek", _fake_pulsar_seek)
    from custom_components.apertonodo import seek as seek_mod
    from custom_components.apertonodo.seek import PulsarTargetInfo

    def _fake_discover(_hass: HomeAssistant, eid: str) -> PulsarTargetInfo | None:
        if eid == "media_player.mini2":
            return PulsarTargetInfo(service_name="mini2_p1_music_seek", status_entity_id=status_ent.entity_id)
        return None

    monkeypatch.setattr(queue_mod, "discover_pulsar_target", _fake_discover)
    monkeypatch.setattr(seek_mod, "discover_pulsar_target", _fake_discover)

    qm = entry.runtime_data.queue_manager

    # Part 1: Already playing p=117 (s=='play', sk==1) -> transitions to p=122 load -> p=122 play/sk=1
    hass.states.async_set(
        status_ent.entity_id,
        json.dumps({"v": 1, "b": "boot1", "q": 60, "p": 117, "s": "play", "pos": 12000, "dur": 200000, "sk": 1}),
    )

    async def _sim_transition() -> None:
        await asyncio.sleep(0.04)
        hass.states.async_set(
            status_ent.entity_id,
            json.dumps({"v": 1, "b": "boot1", "q": 61, "p": 122, "s": "load", "pos": 0, "dur": -1, "sk": 0}),
        )
        await asyncio.sleep(0.04)
        hass.states.async_set(
            status_ent.entity_id,
            json.dumps({"v": 1, "b": "boot1", "q": 62, "p": 122, "s": "play", "pos": 0, "dur": 284002, "sk": 1}),
        )

    t_sim = asyncio.create_task(_sim_transition())
    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [
            QueueItem(
                kind="track",
                title="Группа крови",
                artist="Кино",
                track_id=TRACK_1_ID,
                duration_ms=284_000,
                resume_position_ms=30_000,
            )
        ],
    )
    q = qm.get_queue("media_player.mini2")
    assert q is not None and q.seek_task is not None
    await asyncio.gather(t_sim, q.seek_task)
    assert len(seek_calls) == 1
    assert seek_observed == [("play", 1, 122)]
    assert seek_calls[0]["playback_id"] == "122"
    assert seek_calls[0]["value_ms"] == 30_000

    # Part 2: Stuck in s=='load', sk==0 until readiness deadline expires -> MUST abort with 0 seek calls!
    seek_calls.clear()
    seek_observed.clear()
    monkeypatch.setattr(queue_mod, "_PULSAR_SEEK_READY_WAIT_S", 0.12)
    hass.states.async_set(
        status_ent.entity_id,
        json.dumps({"v": 1, "b": "boot1", "q": 70, "p": 123, "s": "load", "pos": 0, "dur": -1, "sk": 0}),
    )
    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [
            QueueItem(
                kind="track",
                title="Вася",
                artist="Браво",
                track_id=TRACK_2_ID,
                duration_ms=190_000,
                resume_position_ms=40_000,
            )
        ],
    )
    q = qm.get_queue("media_player.mini2")
    assert q is not None and q.seek_task is not None
    await q.seek_task
    assert len(seek_calls) == 0


async def test_p1_resume_playback_cancelled_by_newer_play_request(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Astra P1-2 regression:
    A slow async_resume_playback (blocked in server /v1/history or WoL) MUST be superseded
    by a newer play request on the same player and MUST NOT overwrite the newer track.
    """
    register_fake_media_player(hass, "media_player.mini2", platform="esphome", state=MediaPlayerState.IDLE)
    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.mini2", CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST},
    )
    qm = entry.runtime_data.queue_manager
    qm._last_playback.clear()
    qm._last_playback_loaded = True
    qm._last_playback_load_ok = True

    entered_history = asyncio.Event()
    release_history = asyncio.Event()

    async def _slow_history(*, limit: int = 10) -> list[dict[str, Any]]:
        entered_history.set()
        await release_history.wait()
        return [{"id": TRACK_1_ID, "title": "Stale History", "artist": "Old", "duration_ms": 200_000}]

    monkeypatch.setattr(entry.runtime_data.client, "history", _slow_history)

    resume_task = asyncio.create_task(
        qm.async_resume_playback(entry.entry_id, "media_player.mini2")
    )
    await asyncio.wait_for(entered_history.wait(), timeout=2.0)

    # While resume is still waiting on slow history(), user starts a brand-new track!
    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [QueueItem(kind="track", title="Новый трек", artist="Кино", track_id=TRACK_3_ID, duration_ms=220_000)],
    )
    release_history.set()

    with pytest.raises(HomeAssistantError, match="cancelled"):
        await resume_task

    q = qm.get_queue("media_player.mini2")
    assert q is not None and q.active is True
    assert q.current_item is not None and q.current_item.track_id == TRACK_3_ID


async def test_p1_shutdown_pause_snapshot_and_short_podcast_position(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Astra P1-4 & P2-1 regression:
    1) Clean HA shutdown (async_shutdown) flushes the latest playback position to Store without async_clear.
    2) PAUSED state transition refreshes the snapshot position.
    3) Podcasts/audiobooks preserve short positions (1..2999ms) instead of zeroing below _TRANSFER_MIN_SEEK_MS.
    """
    register_fake_media_player(hass, "media_player.mini2", platform="esphome", state=MediaPlayerState.PLAYING)
    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.mini2", CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST},
    )
    qm = entry.runtime_data.queue_manager

    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [
            QueueItem(
                kind="podcast",
                title="Long Episode",
                artist="Host",
                feed_url="https://example.com/feed.xml",
                episode_guid="ep-long",
                audio_url="https://example.com/ep_long.mp3",
                duration_ms=3_600_000,
            )
        ],
    )
    q = qm.get_queue("media_player.mini2")
    assert q is not None

    # 1. Pause at 90s -> snapshot refreshed with ~90_000ms!
    q.position_anchor_ms = 90_000
    q.position_anchor_listened_ms = q.accumulated_play_ms
    q.play_started_mono = None
    hass.states.async_set("media_player.mini2", MediaPlayerState.PAUSED, {})
    await hass.async_block_till_done()
    assert entry.entry_id in qm._last_playback
    assert qm._last_playback[entry.entry_id].position_ms == 90_000

    # 2. Advance to 1_200_000ms and simulate HA shutdown WITHOUT async_clear!
    q.position_anchor_ms = 1_200_000
    q.position_anchor_listened_ms = q.accumulated_play_ms
    q.play_started_mono = None
    await qm.async_shutdown()

    # Fresh QueueManager after HA restart restores 1_200_000ms!
    qm_restarted = QueueManager(hass)
    hass.states.async_set("media_player.mini2", MediaPlayerState.IDLE, {})
    item, status = await qm_restarted.async_resume_playback(entry.entry_id, "media_player.mini2")
    assert status == "resumed"
    assert item.resume_position_ms == 1_200_000

    # 3. P2-1: Short podcast position (1_500ms < 3_000ms) is preserved (NOT reset to 0)!
    q_r = qm_restarted.get_queue("media_player.mini2")
    assert q_r is not None
    q_r.position_confirmed = True
    q_r.position_anchor_ms = 1_500
    q_r.position_anchor_listened_ms = q_r.accumulated_play_ms
    q_r.play_started_mono = None
    await qm_restarted.async_clear("media_player.mini2")
    item_short, status_short = await qm_restarted.async_resume_playback(entry.entry_id, "media_player.mini2")
    assert status_short == "resumed"
    assert item_short.resume_position_ms == 1_500


async def test_r2_p1_pulsar_idle_paused_stale_p_missing_status_and_retry_exhaustion(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Astra R2 P1-1 & P2-1 regression:
    1) HA in IDLE or PAUSED while Pulsar still reports stale play/sk=1/p=117 MUST NOT seek on p=117.
    2) Missing Pulsar status entity MUST abort cleanly without ever calling seek with empty playback_id.
    3) After rejected seek, if Pulsar stays in load/sk=0 until retry window expires, NO 2nd seek fires.
    """
    monkeypatch.setattr(queue_mod, "_PULSAR_SEEK_READY_WAIT_S", 0.14)
    monkeypatch.setattr(queue_mod, "_PULSAR_SEEK_POLL_INTERVAL_S", 0.02)

    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.mini2", CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST},
    )
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    dev_mini = dev_reg.async_get_or_create(config_entry_id=entry.entry_id, identifiers={("esphome", "mini2_r2")})
    register_fake_media_player(hass, "media_player.mini2", platform="esphome", state=MediaPlayerState.IDLE)
    ent_reg.async_update_entity("media_player.mini2", device_id=dev_mini.id)
    status_ent = ent_reg.async_get_or_create(
        "sensor", "esphome", "mini2_r2_music_status", device_id=dev_mini.id, suggested_object_id="mini2_r2_music_status"
    )

    seek_calls: list[dict[str, Any]] = []
    reject_and_stay_load = False

    async def _fake_seek(call: Any) -> None:
        seek_calls.append(dict(call.data))
        rid = str(call.data["request_id"])
        if reject_and_stay_load:
            hass.states.async_set(
                status_ent.entity_id,
                json.dumps(
                    {
                        "v": 1,
                        "b": "boot1",
                        "q": 81,
                        "p": int(call.data["playback_id"]),
                        "s": "load",
                        "pos": 0,
                        "dur": 284002,
                        "sk": 0,
                        "rq": rid,
                        "rok": 0,
                        "rerr": "stale_playback",
                        "rpos": 0,
                    }
                ),
            )

    hass.services.async_register("esphome", "mini2_r2_music_seek", _fake_seek)
    from custom_components.apertonodo import seek as seek_mod
    from custom_components.apertonodo.seek import PulsarTargetInfo

    status_id_holder: list[str | None] = [status_ent.entity_id]

    def _fake_discover(_hass: HomeAssistant, eid: str) -> PulsarTargetInfo | None:
        if eid == "media_player.mini2":
            return PulsarTargetInfo(service_name="mini2_r2_music_seek", status_entity_id=status_id_holder[0])
        return None

    monkeypatch.setattr(queue_mod, "discover_pulsar_target", _fake_discover)
    monkeypatch.setattr(seek_mod, "discover_pulsar_target", _fake_discover)

    qm = entry.runtime_data.queue_manager

    # 1. Both IDLE and PAUSED with stale p=117 play/sk=1 must NOT seek on unchanged p=117!
    for pre_state in (MediaPlayerState.IDLE, MediaPlayerState.PAUSED):
        seek_calls.clear()
        hass.states.async_set("media_player.mini2", pre_state, {})
        hass.states.async_set(
            status_ent.entity_id,
            json.dumps({"v": 1, "b": "boot1", "q": 50, "p": 117, "s": "play", "pos": 5000, "dur": 200000, "sk": 1}),
        )
        await qm.async_play_items(
            entry.entry_id,
            "media_player.mini2",
            [
                QueueItem(
                    kind="track",
                    title="Stale Check",
                    artist="Кино",
                    track_id=TRACK_1_ID,
                    duration_ms=200_000,
                    resume_position_ms=30_000,
                )
            ],
        )
        hass.states.async_set("media_player.mini2", MediaPlayerState.PLAYING, {})
        q = qm.get_queue("media_player.mini2")
        assert q is not None and q.seek_task is not None
        await q.seek_task
        assert len(seek_calls) == 0, f"Must not seek on unchanged stale p=117 from {pre_state}"

    # 2. Missing status_entity_id MUST abort cleanly (never call seek with empty playback_id!)
    seek_calls.clear()
    status_id_holder[0] = None
    hass.states.async_set("media_player.mini2", MediaPlayerState.PLAYING, {})
    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [
            QueueItem(
                kind="track",
                title="No Status Entity",
                artist="Кино",
                track_id=TRACK_2_ID,
                duration_ms=200_000,
                resume_position_ms=25_000,
            )
        ],
    )
    q = qm.get_queue("media_player.mini2")
    assert q is not None and q.seek_task is not None
    await q.seek_task
    assert len(seek_calls) == 0

    # 3. Retry exhaustion: 1st seek rejected -> Pulsar stays load/sk=0 -> NO 2nd seek sent!
    status_id_holder[0] = status_ent.entity_id
    reject_and_stay_load = True
    seek_calls.clear()
    hass.states.async_set("media_player.mini2", MediaPlayerState.IDLE, {})
    hass.states.async_set(
        status_ent.entity_id,
        json.dumps({"v": 1, "b": "boot1", "q": 79, "p": 117, "s": "idle", "pos": -1, "dur": 0, "sk": 0}),
    )
    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [
            QueueItem(
                kind="track",
                title="Retry Exhaust",
                artist="Кино",
                track_id=TRACK_3_ID,
                duration_ms=284_000,
                resume_position_ms=40_000,
            )
        ],
    )
    hass.states.async_set("media_player.mini2", MediaPlayerState.PLAYING, {})
    hass.states.async_set(
        status_ent.entity_id,
        json.dumps({"v": 1, "b": "boot1", "q": 80, "p": 124, "s": "play", "pos": 0, "dur": 284002, "sk": 1}),
    )
    q = qm.get_queue("media_player.mini2")
    assert q is not None and q.seek_task is not None
    await q.seek_task
    assert len(seek_calls) == 1
    assert seek_calls[0]["playback_id"] == "124"


async def test_r2_p1_resume_superseded_before_begin_play_request_and_paused_branch(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Astra R2 P1-2 regression:
    Overlapping newer play command arriving while old resume awaits permission check (both idle & PAUSED)
    MUST cancel the stale resume without bumping generation or sending stale media_play.
    """
    calls = register_fake_media_player(hass, "media_player.mini2", platform="esphome", state=MediaPlayerState.IDLE)
    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.mini2", CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST},
    )
    qm = entry.runtime_data.queue_manager

    # Seed active PAUSED queue first
    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [QueueItem(kind="track", title="Paused Old", artist="Old", track_id=TRACK_1_ID, duration_ms=180_000)],
    )
    hass.states.async_set("media_player.mini2", MediaPlayerState.PAUSED, {})
    calls.clear()

    perm_entered = asyncio.Event()
    perm_release = asyncio.Event()
    orig_perm = qm._async_ensure_target_control_permission
    block_next_perm = True

    async def _delayed_perm(target_entity_id: str, context: Context | None) -> None:
        nonlocal block_next_perm
        if block_next_perm:
            block_next_perm = False
            perm_entered.set()
            await perm_release.wait()
        await orig_perm(target_entity_id, context)

    monkeypatch.setattr(qm, "_async_ensure_target_control_permission", _delayed_perm)

    stale_resume = asyncio.create_task(qm.async_resume_playback(entry.entry_id, "media_player.mini2"))
    await asyncio.wait_for(perm_entered.wait(), timeout=2.0)

    # Newer command arrives while stale resume is still awaiting permission check!
    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [QueueItem(kind="track", title="Brand New", artist="Кино", track_id=TRACK_3_ID, duration_ms=210_000)],
    )
    perm_release.set()

    with pytest.raises(HomeAssistantError, match="cancelled"):
        await stale_resume

    q = qm.get_queue("media_player.mini2")
    assert q is not None and q.active is True
    assert q.current_item is not None and q.current_item.track_id == TRACK_3_ID
    assert not any(c["service"] == "media_play" for c in calls)


async def test_r2_p1_hass_stop_event_and_periodic_progress_on_mini2_without_content_id(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Astra R2 P1-4 regression:
    1) Periodic progress & snapshot save runs on ESPHome Mini 2 even when media_content_id is absent.
    2) Real EVENT_HOMEASSISTANT_STOP (standard HA shutdown entrypoint) flushes live book position to Store.
    """
    monkeypatch.setattr(queue_mod, "PROGRESS_SAVE_INTERVAL_S", 0.03)
    monkeypatch.setattr(queue_mod, "_LAST_PLAYBACK_SAVE_DEBOUNCE_S", 0.02)

    register_fake_media_player(hass, "media_player.mini2", platform="esphome", state=MediaPlayerState.PLAYING)
    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.mini2", CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST},
    )
    qm = entry.runtime_data.queue_manager

    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [
            QueueItem(
                kind="book_part",
                title="Dune Ch 1",
                artist="Herbert",
                book_id=BOOK_1_ID,
                book_part=1,
                book_total_parts=2,
                duration_ms=3_600_000,
            )
        ],
    )
    # Explicitly set Mini 2 state to PLAYING with NO media_content_id (real ESPHome behavior!)
    hass.states.async_set("media_player.mini2", MediaPlayerState.PLAYING, {})
    q = qm.get_queue("media_player.mini2")
    assert q is not None
    q.position_anchor_ms = 600_000
    q.position_anchor_listened_ms = q.accumulated_play_ms
    q.play_started_mono = None

    # 1. Wait for periodic tick -> snapshot updated to 600_000 even without media_content_id!
    await asyncio.sleep(0.08)
    assert entry.entry_id in qm._last_playback
    assert qm._last_playback[entry.entry_id].position_ms == 600_000

    # 2. Advance to 1_200_000ms and trigger REAL HA stop event (NOT qm.async_shutdown() directly!)
    q.position_anchor_ms = 1_200_000
    q.position_anchor_listened_ms = q.accumulated_play_ms
    q.play_started_mono = None
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()

    # Re-open Store via brand-new QueueManager -> exact 1_200_000ms survived HA shutdown!
    qm_after = QueueManager(hass)
    assert await qm_after._ensure_last_playback_loaded() is True
    assert entry.entry_id in qm_after._last_playback
    assert qm_after._last_playback[entry.entry_id].position_ms == 1_200_000


async def test_r2_new_p1_transient_load_error_and_pending_seek_preserve_bookmark(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Astra R2 New P1 #1 & New P1 #2 regression:
    1) Transient Store.async_load() failure on resume_playback MUST NOT fall back to /v1/history and
       overwrite the same account's intact bookmark on disk once Store recovers.
    2) Resuming a book at 1_200_000ms MUST keep 1_200_000ms on disk across debounced saves both while
       seek is waiting AND if seek fails/times out.
    """
    monkeypatch.setattr(queue_mod, "_LAST_PLAYBACK_SAVE_DEBOUNCE_S", 0.02)
    monkeypatch.setattr(queue_mod, "_PULSAR_SEEK_READY_WAIT_S", 0.14)
    monkeypatch.setattr(queue_mod, "_PULSAR_SEEK_POLL_INTERVAL_S", 0.02)

    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.mini2", CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST},
    )
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    dev_mini = dev_reg.async_get_or_create(config_entry_id=entry.entry_id, identifiers={("esphome", "mini2_bm")})
    register_fake_media_player(hass, "media_player.mini2", platform="esphome", state=MediaPlayerState.IDLE)
    ent_reg.async_update_entity("media_player.mini2", device_id=dev_mini.id)
    status_ent = ent_reg.async_get_or_create(
        "sensor", "esphome", "mini2_bm_music_status", device_id=dev_mini.id, suggested_object_id="mini2_bm_music_status"
    )
    # Keep Pulsar stuck in load/sk=0 so seek times out after 0.14s (> 0.02s debounce!)
    hass.states.async_set(
        status_ent.entity_id,
        json.dumps({"v": 1, "b": "boot1", "q": 10, "p": 200, "s": "load", "pos": 0, "dur": -1, "sk": 0}),
    )

    from custom_components.apertonodo import seek as seek_mod
    from custom_components.apertonodo.seek import PulsarTargetInfo

    def _fake_discover(_hass: HomeAssistant, eid: str) -> PulsarTargetInfo | None:
        if eid == "media_player.mini2":
            return PulsarTargetInfo(service_name="mini2_bm_music_seek", status_entity_id=status_ent.entity_id)
        return None

    monkeypatch.setattr(queue_mod, "discover_pulsar_target", _fake_discover)
    monkeypatch.setattr(seek_mod, "discover_pulsar_target", _fake_discover)

    # Seed disk Store with a rich book bookmark + 2-item queue tail
    orig_book_payload = {
        "entry_id": entry.entry_id,
        "last_target_entity_id": "media_player.mini2",
        "items": [
            {
                "kind": "book_part",
                "title": "Foundation Ch 3",
                "artist": "Asimov",
                "book_id": BOOK_1_ID,
                "book_part": 1,
                "book_total_parts": 2,
                "duration_ms": 3_600_000,
            },
            {
                "kind": "book_part",
                "title": "Foundation Ch 4",
                "artist": "Asimov",
                "book_id": BOOK_1_ID,
                "book_part": 2,
                "book_total_parts": 2,
                "duration_ms": 3_600_000,
            },
        ],
        "position_ms": 1_200_000,
        "saved_at_epoch": time.time() - 600,
        "auto_continue_mode": AUTO_CONTINUE_ARTIST,
        "seed_artist": "Asimov",
        "repeat_mode": "off",
    }
    await entry.runtime_data.queue_manager._last_playback_store.async_save(
        {"entries": {entry.entry_id: orig_book_payload}}
    )

    # Part 1 (New P1 #1): Transient Store.async_load() error MUST NOT clobber bookmark with /v1/history!
    qm_transient = QueueManager(hass)
    orig_load = qm_transient._last_playback_store.async_load
    fail_once = True

    async def _flaky_load() -> Any:
        nonlocal fail_once
        if fail_once:
            fail_once = False
            raise OSError("temporary disk glitch")
        return await orig_load()

    history_called = False

    async def _fake_history(*, limit: int = 10) -> list[dict[str, Any]]:
        nonlocal history_called
        history_called = True
        return [{"id": TRACK_1_ID, "title": "Wrong History Track", "artist": "X", "duration_ms": 180_000}]

    monkeypatch.setattr(qm_transient._last_playback_store, "async_load", _flaky_load)
    monkeypatch.setattr(entry.runtime_data.client, "history", _fake_history)

    with pytest.raises(HomeAssistantError, match="Could not read saved"):
        await qm_transient.async_resume_playback(entry.entry_id, "media_player.mini2")
    assert history_called is False
    assert entry.entry_id not in qm_transient._last_playback

    # Disk recovers on next call -> exact book snapshot A (1_200_000ms + 2 parts) is restored!
    # Part 2 (New P1 #2): Seek stays stuck in load/sk=0 longer than 0.02s debounce AND times out at 0.14s!
    item, status = await qm_transient.async_resume_playback(entry.entry_id, "media_player.mini2")
    assert status == "resumed"
    assert item.title == "Foundation Ch 3"
    assert item.resume_position_ms == 1_200_000

    # Wait longer than _LAST_PLAYBACK_SAVE_DEBOUNCE_S (0.02s) while seek is STILL pending!
    await asyncio.sleep(0.06)
    qm_mid = QueueManager(hass)
    assert await qm_mid._ensure_last_playback_loaded() is True
    assert qm_mid._last_playback[entry.entry_id].position_ms == 1_200_000
    assert len(qm_mid._last_playback[entry.entry_id].items) == 2

    # Wait for seek timeout to finish + another debounced save -> 1_200_000ms STILL preserved on disk!
    q_t = qm_transient.get_queue("media_player.mini2")
    assert q_t is not None and q_t.seek_task is not None
    await q_t.seek_task
    await asyncio.sleep(0.05)

    qm_post = QueueManager(hass)
    assert await qm_post._ensure_last_playback_loaded() is True
    snap_post = qm_post._last_playback[entry.entry_id]
    assert snap_post.position_ms == 1_200_000
    assert [it.title for it in snap_post.items] == ["Foundation Ch 3", "Foundation Ch 4"]
    assert snap_post.seed_artist == "Asimov"


async def test_r3_p1_bookmark_resists_stale_high_and_post_seek_zero_and_protects_server(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Astra R3 P1 #1 & P1 #2 regression:
    1) Pending book seek (1_200_000ms) with stale HIGH HA media_position=1800s MUST still save 1_200_000ms.
    2) Confirmed book seek (1_200_000ms) with lagging HA media_position=0s MUST still save 1_200_000ms.
    3) After Pulsar seek timeout (position_confirmed=False), periodic tick, PAUSED, and async_clear
       MUST NOT send any downgrading (< 1_200_000ms) write to server update_book_position.
    """
    monkeypatch.setattr(queue_mod, "_LAST_PLAYBACK_SAVE_DEBOUNCE_S", 0.02)
    monkeypatch.setattr(queue_mod, "PROGRESS_SAVE_INTERVAL_S", 0.03)
    monkeypatch.setattr(queue_mod, "_PULSAR_SEEK_READY_WAIT_S", 0.12)
    monkeypatch.setattr(queue_mod, "_PULSAR_SEEK_POLL_INTERVAL_S", 0.02)

    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.mini2", CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST},
    )
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    dev_mini = dev_reg.async_get_or_create(config_entry_id=entry.entry_id, identifiers={("esphome", "mini2_r3")})
    register_fake_media_player(hass, "media_player.mini2", platform="esphome", state=MediaPlayerState.PLAYING)
    ent_reg.async_update_entity("media_player.mini2", device_id=dev_mini.id)
    status_ent = ent_reg.async_get_or_create(
        "sensor", "esphome", "mini2_r3_music_status", device_id=dev_mini.id, suggested_object_id="mini2_r3_music_status"
    )
    hass.states.async_set(
        status_ent.entity_id,
        json.dumps({"v": 1, "b": "boot1", "q": 10, "p": 300, "s": "load", "pos": 0, "dur": -1, "sk": 0}),
    )

    from custom_components.apertonodo import seek as seek_mod
    from custom_components.apertonodo.seek import PulsarTargetInfo

    def _fake_discover(_hass: HomeAssistant, eid: str) -> PulsarTargetInfo | None:
        if eid == "media_player.mini2":
            return PulsarTargetInfo(service_name="mini2_r3_music_seek", status_entity_id=status_ent.entity_id)
        return None

    monkeypatch.setattr(queue_mod, "discover_pulsar_target", _fake_discover)
    monkeypatch.setattr(seek_mod, "discover_pulsar_target", _fake_discover)

    server_book_writes: list[int] = []

    async def _spy_update_book(
        book_id: str, part: int, position_ms: int, finished: bool = False, *, updated_at: Any = None
    ) -> None:
        server_book_writes.append(position_ms)

    monkeypatch.setattr(entry.runtime_data.client, "update_book_position", _spy_update_book)

    qm = entry.runtime_data.queue_manager
    # Stale HIGH media_position=1800s (1_800_000ms) while book resumes at 1_200_000ms!
    hass.states.async_set("media_player.mini2", MediaPlayerState.PLAYING, {"media_position": 1800})
    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [
            QueueItem(
                kind="book_part",
                title="Dune Ch 1",
                artist="Herbert",
                book_id=BOOK_1_ID,
                book_part=1,
                book_total_parts=2,
                duration_ms=3_600_000,
                resume_position_ms=1_200_000,
            )
        ],
    )
    q = qm.get_queue("media_player.mini2")
    assert q is not None and q.seek_task is not None

    # 1. During pending seek with stale high 1800s -> Store MUST keep exact 1_200_000ms!
    await asyncio.sleep(0.05)
    qm_check1 = QueueManager(hass)
    assert await qm_check1._ensure_last_playback_loaded() is True
    assert qm_check1._last_playback[entry.entry_id].position_ms == 1_200_000

    # 2. Let seek time out (position_confirmed remains False), report media_position=0,
    #    run periodic tick + PAUSED + async_clear -> ZERO downgrading server writes!
    await q.seek_task
    assert q.position_confirmed is False
    hass.states.async_set("media_player.mini2", MediaPlayerState.PLAYING, {"media_position": 0})
    await asyncio.sleep(0.06)
    hass.states.async_set("media_player.mini2", MediaPlayerState.PAUSED, {"media_position": 0})
    await hass.async_block_till_done()
    await qm.async_clear("media_player.mini2")
    assert all(pos >= 1_200_000 for pos in server_book_writes), f"Downgrading writes: {server_book_writes}"

    # 3. Confirmed seek at 1_200_000ms while HA still lags at media_position=0 -> Store keeps 1_200_000ms!
    hass.states.async_set("media_player.mini2", MediaPlayerState.PLAYING, {"media_position": 0})
    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [
            QueueItem(
                kind="book_part",
                title="Dune Ch 1",
                artist="Herbert",
                book_id=BOOK_1_ID,
                book_part=1,
                book_total_parts=2,
                duration_ms=3_600_000,
                resume_position_ms=1_200_000,
            )
        ],
    )
    q2 = qm.get_queue("media_player.mini2")
    assert q2 is not None
    async with q2.lock:
        q2.apply_confirmed_seek(1_200_000, duration_ms=3_600_000, resume_stopwatch=False)
        qm._capture_last_playback_locked(q2, save_now=False, position_ms_override=1_200_000)
    await asyncio.sleep(0.06)
    qm_check2 = QueueManager(hass)
    assert await qm_check2._ensure_last_playback_loaded() is True
    assert qm_check2._last_playback[entry.entry_id].position_ms == 1_200_000


async def test_r3_p1_atomic_clear_queue_stop_if_active_respects_session_and_owned_content(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Astra R3 P1 #3 regression:
    1) apertonodo.clear_queue(stop_if_active=True) stops TV transport ONLY when Apertonodo owns active playback.
    2) If user switched TV source to foreign content (media_content_id mismatch) OR session changed,
       clear_queue(stop_if_active=True) MUST NOT send media_stop to the new TV source.
    """
    tv_calls = register_fake_media_player(
        hass, "media_player.tv_dlna", platform="dlna_dmr", state=MediaPlayerState.IDLE
    )
    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.tv_dlna", CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST},
    )
    qm = entry.runtime_data.queue_manager

    # 1. Start owned Apertonodo playback on TV and set matching media_content_id -> stop_if_active=True stops it!
    await qm.async_play_items(
        entry.entry_id,
        "media_player.tv_dlna",
        [QueueItem(kind="track", title="Группа крови", artist="Кино", track_id=TRACK_1_ID, duration_ms=284_000)],
    )
    q = qm.get_queue("media_player.tv_dlna")
    assert q is not None and q.current_grant_id is not None
    owned_cid = f"/api/apertonodo/stream/{q.current_grant_id}"
    hass.states.async_set("media_player.tv_dlna", MediaPlayerState.PLAYING, {"media_content_id": owned_cid})
    tv_calls.clear()

    await hass.services.async_call(
        DOMAIN,
        SERVICE_CLEAR_QUEUE,
        {"target_player": "media_player.tv_dlna", "stop_if_active": True},
        blocking=True,
    )
    assert any(c["service"] == "media_stop" and c["data"]["entity_id"] == "media_player.tv_dlna" for c in tv_calls)
    assert q.active is False

    # 2. Foreign content on TV (e.g. user switched to First Channel) -> MUST NOT send media_stop!
    await qm.async_play_items(
        entry.entry_id,
        "media_player.tv_dlna",
        [QueueItem(kind="track", title="Вася", artist="Браво", track_id=TRACK_2_ID, duration_ms=190_000)],
    )
    q = qm.get_queue("media_player.tv_dlna")
    assert q is not None
    old_sid = q.session_id
    hass.states.async_set(
        "media_player.tv_dlna", MediaPlayerState.PLAYING, {"media_content_id": "http://tv.local/first-channel"}
    )
    tv_calls.clear()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_CLEAR_QUEUE,
        {"target_player": "media_player.tv_dlna", "stop_if_active": True},
        blocking=True,
    )
    assert not any(c["service"] == "media_stop" for c in tv_calls)

    # 3. Stale expected_session_id -> MUST NOT clear new queue or send media_stop!
    await qm.async_play_items(
        entry.entry_id,
        "media_player.tv_dlna",
        [QueueItem(kind="track", title="Новый трек", artist="Кино", track_id=TRACK_3_ID, duration_ms=200_000)],
    )
    q = qm.get_queue("media_player.tv_dlna")
    assert q is not None and q.session_id != old_sid and q.current_grant_id is not None
    hass.states.async_set(
        "media_player.tv_dlna",
        MediaPlayerState.PLAYING,
        {"media_content_id": f"/api/apertonodo/stream/{q.current_grant_id}"},
    )
    tv_calls.clear()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_CLEAR_QUEUE,
        {"target_player": "media_player.tv_dlna", "stop_if_active": True, "expected_session_id": old_sid},
        blocking=True,
    )
    assert q.active is True
    assert not any(c["service"] == "media_stop" for c in tv_calls)


async def test_r4_p1_pause_after_seek_stale_pulsar_high_server_and_seek_back_clear(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Astra R4 P1 regressions:
    1) After real confirmed seek (1_200_000ms), pausing while Pulsar status STILL reports pre-seek
       s='play', pos=0 (with matching p and b) MUST preserve 1_200_000ms in local snapshot (NOT 0).
    2) While resume seek is unconfirmed (position_confirmed=False) and player reports stale HIGH 1800s,
       periodic tick, PAUSED, and async_clear MUST send ZERO writes to server update_book_position.
    3) After confirmed seek BACK (1_200_000 -> 300_000ms), immediate async_clear BEFORE any tick
       MUST persist 300_000ms to server update_book_position.
    """
    monkeypatch.setattr(queue_mod, "_LAST_PLAYBACK_SAVE_DEBOUNCE_S", 0.02)
    monkeypatch.setattr(queue_mod, "PROGRESS_SAVE_INTERVAL_S", 0.03)
    monkeypatch.setattr(queue_mod, "_PULSAR_SEEK_READY_WAIT_S", 0.12)
    monkeypatch.setattr(queue_mod, "_PULSAR_SEEK_POLL_INTERVAL_S", 0.02)

    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.mini2", CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST},
    )
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    dev_mini = dev_reg.async_get_or_create(config_entry_id=entry.entry_id, identifiers={("esphome", "mini2_r4")})
    register_fake_media_player(hass, "media_player.mini2", platform="esphome", state=MediaPlayerState.PLAYING)
    ent_reg.async_update_entity("media_player.mini2", device_id=dev_mini.id)
    status_ent = ent_reg.async_get_or_create(
        "sensor", "esphome", "mini2_r4_music_status", device_id=dev_mini.id, suggested_object_id="mini2_r4_music_status"
    )

    from custom_components.apertonodo import seek as seek_mod
    from custom_components.apertonodo.seek import PulsarTargetInfo

    def _fake_discover(_hass: HomeAssistant, eid: str) -> PulsarTargetInfo | None:
        if eid == "media_player.mini2":
            return PulsarTargetInfo(service_name="mini2_r4_music_seek", status_entity_id=status_ent.entity_id)
        return None

    monkeypatch.setattr(queue_mod, "discover_pulsar_target", _fake_discover)
    monkeypatch.setattr(seek_mod, "discover_pulsar_target", _fake_discover)

    server_book_writes: list[int] = []

    async def _spy_update_book(
        book_id: str, part: int, position_ms: int, finished: bool = False, *, updated_at: Any = None
    ) -> None:
        server_book_writes.append(position_ms)

    monkeypatch.setattr(entry.runtime_data.client, "update_book_position", _spy_update_book)
    qm = entry.runtime_data.queue_manager

    # Case 1: Unconfirmed seek (load/sk=0) + stale HIGH media_position=1800s -> ZERO server writes on tick/pause/clear!
    hass.states.async_set(
        status_ent.entity_id,
        json.dumps({"v": 1, "b": "boot1", "q": 10, "p": 401, "s": "load", "pos": 0, "dur": -1, "sk": 0}),
    )
    hass.states.async_set("media_player.mini2", MediaPlayerState.PLAYING, {"media_position": 1800})
    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [
            QueueItem(
                kind="book_part",
                title="Dune Ch 1",
                artist="Herbert",
                book_id=BOOK_1_ID,
                book_part=1,
                book_total_parts=2,
                duration_ms=3_600_000,
                resume_position_ms=1_200_000,
            )
        ],
    )
    q = qm.get_queue("media_player.mini2")
    assert q is not None and q.seek_task is not None
    await q.seek_task
    await asyncio.sleep(0.06)
    hass.states.async_set("media_player.mini2", MediaPlayerState.PAUSED, {"media_position": 1800})
    await hass.async_block_till_done()
    await qm.async_clear("media_player.mini2")
    assert server_book_writes == [], f"Expected ZERO server writes while unconfirmed, got {server_book_writes}"

    # Case 2: Pause after confirmed seek while Pulsar status STILL has pre-seek s='play', pos=0 with matching p & b!
    hass.states.async_set("media_player.mini2", MediaPlayerState.PLAYING, {})
    hass.states.async_set(
        status_ent.entity_id,
        json.dumps({"v": 1, "b": "boot1", "q": 11, "p": 402, "s": "play", "pos": 0, "dur": 3_600_000, "sk": 1}),
    )
    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [
            QueueItem(
                kind="book_part",
                title="Dune Ch 1",
                artist="Herbert",
                book_id=BOOK_1_ID,
                book_part=1,
                book_total_parts=2,
                duration_ms=3_600_000,
                resume_position_ms=1_200_000,
            )
        ],
    )
    q2 = qm.get_queue("media_player.mini2")
    assert q2 is not None
    async with q2.lock:
        q2.pulsar_play_id = 402
        q2.pulsar_boot_id = "boot1"
        q2.seen_playing = True
        q2.apply_confirmed_seek(1_200_000, duration_ms=3_600_000, resume_stopwatch=False)
    # Trigger real PAUSED state change (NO override passed!) while Pulsar still reports stale pos=0
    hass.states.async_set("media_player.mini2", MediaPlayerState.PAUSED, {})
    await hass.async_block_till_done()
    await asyncio.sleep(0.05)
    qm_check = QueueManager(hass)
    assert await qm_check._ensure_last_playback_loaded() is True
    assert qm_check._last_playback[entry.entry_id].position_ms == 1_200_000

    # Case 3: Confirmed seek BACK to 300_000ms followed IMMEDIATELY by async_clear -> server receives 300_000ms!
    server_book_writes.clear()
    async with q2.lock:
        q2.apply_confirmed_seek(300_000, duration_ms=3_600_000, resume_stopwatch=False)
    await qm.async_clear("media_player.mini2")
    assert 300_000 in server_book_writes, f"Confirmed seek-back 300_000 lost on clear: {server_book_writes}"


async def test_r4_p1_atomic_clear_queue_serializes_delayed_media_stop_against_new_session(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Astra R4 P1 #3 regression:
    A delayed media_stop inside clear_queue(stop_if_active=True) MUST hold queue.lock so a concurrent
    async_play_items cannot swap sessions before media_stop executes (the new session starts AFTER stop
    and remains active and unstopped).
    """
    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.tv_dlna", CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST},
    )
    qm = entry.runtime_data.queue_manager

    stop_entered = asyncio.Event()
    release_stop = asyncio.Event()
    event_order: list[str] = []

    async def _custom_play(call: Any) -> None:
        event_order.append("play_media")
        hass.states.async_set(
            "media_player.tv_dlna",
            MediaPlayerState.PLAYING,
            {"media_content_id": call.data.get("media_content_id", "")},
        )

    async def _custom_stop(call: Any) -> None:
        event_order.append("stop_start")
        stop_entered.set()
        await asyncio.wait_for(release_stop.wait(), timeout=2.0)
        event_order.append("stop_end")
        hass.states.async_set("media_player.tv_dlna", MediaPlayerState.IDLE, {})

    hass.states.async_set("media_player.tv_dlna", MediaPlayerState.IDLE, {})
    er.async_get(hass).async_get_or_create("media_player", "dlna_dmr", "tv_dlna_r4", suggested_object_id="tv_dlna")
    hass.services.async_register("media_player", "play_media", _custom_play)
    hass.services.async_register("media_player", "media_stop", _custom_stop)

    await qm.async_play_items(
        entry.entry_id,
        "media_player.tv_dlna",
        [QueueItem(kind="track", title="Old TV Song", artist="Кино", track_id=TRACK_1_ID, duration_ms=284_000)],
    )
    q = qm.get_queue("media_player.tv_dlna")
    assert q is not None
    old_sid = q.session_id
    event_order.clear()

    clear_task = asyncio.create_task(
        qm.async_clear("media_player.tv_dlna", stop_if_active=True, expected_session_id=old_sid)
    )
    await asyncio.wait_for(stop_entered.wait(), timeout=2.0)

    # Start a concurrent new playback while old media_stop is in flight!
    new_play_task = asyncio.create_task(
        qm.async_play_items(
            entry.entry_id,
            "media_player.tv_dlna",
            [QueueItem(kind="track", title="New TV Song", artist="Браво", track_id=TRACK_2_ID, duration_ms=190_000)],
        )
    )
    await asyncio.sleep(0.05)
    # New play MUST NOT have issued play_media while old media_stop is still holding queue.lock!
    assert "play_media" not in event_order

    release_stop.set()
    await asyncio.gather(clear_task, new_play_task)

    assert event_order == ["stop_start", "stop_end", "play_media"]
    assert q.active is True
    assert q.current_item is not None and q.current_item.track_id == TRACK_2_ID

    # R5 P1: Delayed IDLE carrying the OLD cleared track's media_content_id MUST NOT release new session!
    new_sid = q.session_id
    new_url = hass.states.get("media_player.tv_dlna").attributes.get("media_content_id", "")
    assert new_url
    echo = qm._last_clear_stop[q.owner_key]
    old_url = next(iter(echo.content_ids))
    assert old_url != new_url
    hass.states.async_set("media_player.tv_dlna", MediaPlayerState.IDLE, {"media_content_id": old_url})
    await hass.async_block_till_done()
    assert q.active is True
    assert q.session_id == new_sid

    # And a transient unattributed IDLE(None) that recovers to PLAYING keeps the session active!
    hass.states.async_set("media_player.tv_dlna", MediaPlayerState.PLAYING, {"media_content_id": new_url})
    await hass.async_block_till_done()
    hass.states.async_set("media_player.tv_dlna", MediaPlayerState.IDLE, {})
    hass.states.async_set("media_player.tv_dlna", MediaPlayerState.PLAYING, {"media_content_id": new_url})
    await hass.async_block_till_done()
    assert q.active is True
    assert q.session_id == new_sid
    assert q.play_started_mono is not None


async def test_r5_p2_failed_clear_media_stop_preserves_stopwatch_and_history_on_retry(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Astra R5 P2 regression:
    When clear_queue(stop_if_active=True) fails because media_stop raises, the queue MUST remain active,
    stopwatch MUST keep running, history_recorded MUST stay False, and a subsequent successful clear
    MUST record history exactly once.
    """
    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.tv_dlna", CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST},
    )
    qm = entry.runtime_data.queue_manager

    fail_stop = True

    async def _play(call: Any) -> None:
        hass.states.async_set(
            "media_player.tv_dlna",
            MediaPlayerState.PLAYING,
            {"media_content_id": call.data.get("media_content_id", "")},
        )

    async def _flaky_stop(call: Any) -> None:
        if fail_stop:
            raise HomeAssistantError("DLNA busy")
        hass.states.async_set("media_player.tv_dlna", MediaPlayerState.IDLE, {})

    hass.states.async_set("media_player.tv_dlna", MediaPlayerState.IDLE, {})
    er.async_get(hass).async_get_or_create("media_player", "dlna_dmr", "tv_dlna_r5", suggested_object_id="tv_dlna")
    hass.services.async_register("media_player", "play_media", _play)
    hass.services.async_register("media_player", "media_stop", _flaky_stop)

    history_calls: list[tuple[str, int]] = []

    async def _spy_history(track_id: str, duration_ms: int, **_kwargs: Any) -> None:
        history_calls.append((track_id, duration_ms))

    monkeypatch.setattr(entry.runtime_data.client, "record_history", _spy_history)

    await qm.async_play_items(
        entry.entry_id,
        "media_player.tv_dlna",
        [QueueItem(kind="track", title="Группа крови", artist="Кино", track_id=TRACK_1_ID, duration_ms=284_000)],
    )
    q = qm.get_queue("media_player.tv_dlna")
    assert q is not None
    q.accumulated_play_ms = 31_000
    q.play_started_mono = time.monotonic()

    # 1. media_stop fails -> raises, queue stays active, stopwatch still running, history NOT prematurely recorded!
    with pytest.raises(HomeAssistantError, match="Failed to stop active playback"):
        await qm.async_clear("media_player.tv_dlna", stop_if_active=True)

    assert q.active is True
    assert q.manual_stop is False
    assert q.play_started_mono is not None
    assert q.history_recorded is False
    assert history_calls == []

    # 2. Subsequent successful clear -> records history exactly once!
    fail_stop = False
    await qm.async_clear("media_player.tv_dlna", stop_if_active=True)
    assert q.active is False
    assert len(history_calls) == 1
    assert history_calls[0][0] == TRACK_1_ID
    assert history_calls[0][1] >= 31_000


async def test_r6_unattributed_idle_after_clear_distinguishes_transient_echo_from_real_stop(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Astra R6 P1 + P2 regression:
    1) Delayed IDLE with old track's media_content_id within 5s keeps new session active,
       while unrelated external content_id (YouTube) still releases immediately.
    2) Unattributed IDLE(None) within 5s pauses stopwatch immediately; if playback continues
       (recovers to PLAYING) session stays active and stopwatch resumes; if IDLE persists
       (user pressed Stop on TV remote), queue finalizes & releases WITHOUT counting idle time.
    """
    from custom_components.apertonodo import queue as queue_mod

    monkeypatch.setattr(queue_mod, "_UNATTRIBUTED_IDLE_CONFIRM_DELAY_S", 0.08)

    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.tv_dlna", CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST},
    )
    qm = entry.runtime_data.queue_manager

    async def _play(call: Any) -> None:
        hass.states.async_set(
            "media_player.tv_dlna",
            MediaPlayerState.PLAYING,
            {"media_content_id": call.data.get("media_content_id", "")},
        )

    async def _stop(call: Any) -> None:
        hass.states.async_set("media_player.tv_dlna", MediaPlayerState.IDLE, {})

    hass.states.async_set("media_player.tv_dlna", MediaPlayerState.IDLE, {})
    er.async_get(hass).async_get_or_create("media_player", "dlna_dmr", "tv_dlna_r6", suggested_object_id="tv_dlna")
    hass.services.async_register("media_player", "play_media", _play)
    hass.services.async_register("media_player", "media_stop", _stop)

    history_calls: list[tuple[str, int]] = []

    async def _spy_history(track_id: str, duration_ms: int, **_kwargs: Any) -> None:
        history_calls.append((track_id, duration_ms))

    monkeypatch.setattr(entry.runtime_data.client, "record_history", _spy_history)

    # Start Track 1, then clear_queue(stop_if_active=True), then immediately start Track 2.
    await qm.async_play_items(
        entry.entry_id,
        "media_player.tv_dlna",
        [QueueItem(kind="track", title="Old Song", artist="Кино", track_id=TRACK_1_ID, duration_ms=284_000)],
    )
    old_st = hass.states.get("media_player.tv_dlna")
    assert old_st is not None
    old_url = old_st.attributes["media_content_id"]

    await qm.async_clear("media_player.tv_dlna", stop_if_active=True)

    await qm.async_play_items(
        entry.entry_id,
        "media_player.tv_dlna",
        [QueueItem(kind="track", title="New Song", artist="Браво", track_id=TRACK_2_ID, duration_ms=190_000)],
    )
    q = qm.get_queue("media_player.tv_dlna")
    assert q is not None and q.active is True
    new_sid = q.session_id
    new_st = hass.states.get("media_player.tv_dlna")
    assert new_st is not None
    new_url = new_st.attributes["media_content_id"]
    assert new_url != old_url

    # Outcome A: Late IDLE carrying OLD track's URL does NOT release new session.
    hass.states.async_set("media_player.tv_dlna", MediaPlayerState.IDLE, {"media_content_id": old_url})
    await hass.async_block_till_done()
    assert q.active is True
    assert q.session_id == new_sid

    # Restore PLAYING, then Outcome B: transient unattributed IDLE(None) recovers to PLAYING.
    hass.states.async_set("media_player.tv_dlna", MediaPlayerState.PLAYING, {"media_content_id": new_url})
    await hass.async_block_till_done()
    hass.states.async_set("media_player.tv_dlna", MediaPlayerState.IDLE, {})
    await asyncio.sleep(0.02)
    # Stopwatch MUST already be paused while waiting for confirmation!
    assert q.play_started_mono is None
    assert q.active is True
    hass.states.async_set("media_player.tv_dlna", MediaPlayerState.PLAYING, {"media_content_id": new_url})
    await asyncio.sleep(0.12)
    await hass.async_block_till_done()
    assert q.active is True
    assert q.session_id == new_sid
    assert q.play_started_mono is not None

    # Outcome C: persistent unattributed IDLE(None) (user pressed Stop on TV remote).
    # Pause stopwatch at 31_000 ms, wait > confirm delay, assert queue releases & idle time is NOT added!
    q.accumulated_play_ms = 31_000
    q.play_started_mono = time.monotonic()
    hass.states.async_set("media_player.tv_dlna", MediaPlayerState.IDLE, {})
    await asyncio.sleep(0.02)
    assert q.play_started_mono is None  # Frozen immediately at IDLE timestamp
    listened_at_idle = q.current_listened_ms()
    await asyncio.sleep(0.15)
    await hass.async_block_till_done()
    assert q.active is False
    assert len(history_calls) == 1
    assert history_calls[0][0] == TRACK_2_ID
    assert history_calls[0][1] == listened_at_idle
    assert history_calls[0][1] < 31_100  # 150ms idle wait MUST NOT be counted as listening

    # Outcome D: external content (YouTube) during post-clear window still releases immediately.
    await qm.async_play_items(
        entry.entry_id,
        "media_player.tv_dlna",
        [QueueItem(kind="track", title="Third Song", artist="Кино", track_id=TRACK_1_ID, duration_ms=284_000)],
    )
    assert q.active is True
    hass.states.async_set(
        "media_player.tv_dlna",
        MediaPlayerState.IDLE,
        {"media_content_id": "https://www.youtube.com/watch?v=external"},
    )
    await hass.async_block_till_done()
    assert q.active is False


async def test_r7_p2_playing_none_recovery_and_idle_after_old_id_or_paused(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Astra R7 P2 regressions:
    1) PLAYING(new_url) -> IDLE(None) -> PLAYING(None): session stays active AND stopwatch resumes.
    2) PLAYING(new_url) -> IDLE(old_url) -> IDLE(None): stopwatch stops on second IDLE and queue releases.
    3) PLAYING(new_url) -> PAUSED -> IDLE(None): queue finalizes and releases when IDLE persists.
    """
    from custom_components.apertonodo import queue as queue_mod

    monkeypatch.setattr(queue_mod, "_UNATTRIBUTED_IDLE_CONFIRM_DELAY_S", 0.08)

    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.tv_dlna", CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST},
    )
    qm = entry.runtime_data.queue_manager

    async def _play(call: Any) -> None:
        hass.states.async_set(
            "media_player.tv_dlna",
            MediaPlayerState.PLAYING,
            {"media_content_id": call.data.get("media_content_id", "")},
        )

    async def _stop(call: Any) -> None:
        hass.states.async_set("media_player.tv_dlna", MediaPlayerState.IDLE, {})

    hass.states.async_set("media_player.tv_dlna", MediaPlayerState.IDLE, {})
    er.async_get(hass).async_get_or_create("media_player", "dlna_dmr", "tv_dlna_r7", suggested_object_id="tv_dlna")
    hass.services.async_register("media_player", "play_media", _play)
    hass.services.async_register("media_player", "media_stop", _stop)

    async def _start_after_clear() -> tuple[Any, str, str]:
        await qm.async_play_items(
            entry.entry_id,
            "media_player.tv_dlna",
            [QueueItem(kind="track", title="Old Song", artist="Кино", track_id=TRACK_1_ID, duration_ms=284_000)],
        )
        old_url = hass.states.get("media_player.tv_dlna").attributes["media_content_id"]
        await qm.async_clear("media_player.tv_dlna", stop_if_active=True)
        await qm.async_play_items(
            entry.entry_id,
            "media_player.tv_dlna",
            [QueueItem(kind="track", title="New Song", artist="Браво", track_id=TRACK_2_ID, duration_ms=190_000)],
        )
        q = qm.get_queue("media_player.tv_dlna")
        assert q is not None and q.active is True
        new_url = hass.states.get("media_player.tv_dlna").attributes["media_content_id"]
        return q, old_url, new_url

    # Case 1: PLAYING(new_url) -> IDLE(None) -> PLAYING(None)
    q, old_url, new_url = await _start_after_clear()
    sid1 = q.session_id
    hass.states.async_set("media_player.tv_dlna", MediaPlayerState.IDLE, {})
    await asyncio.sleep(0.02)
    assert q.play_started_mono is None
    hass.states.async_set("media_player.tv_dlna", MediaPlayerState.PLAYING, {})
    await asyncio.sleep(0.12)
    await hass.async_block_till_done()
    assert q.active is True
    assert q.session_id == sid1
    assert q.play_started_mono is not None

    # Case 2: PLAYING(new_url) -> IDLE(old_url) -> IDLE(None) (persistent stop!)
    hass.states.async_set("media_player.tv_dlna", MediaPlayerState.PLAYING, {"media_content_id": new_url})
    await hass.async_block_till_done()
    hass.states.async_set("media_player.tv_dlna", MediaPlayerState.IDLE, {"media_content_id": old_url})
    await asyncio.sleep(0.02)
    assert q.active is True
    assert q.play_started_mono is not None
    # Now real IDLE(None) arrives -> stopwatch MUST pause immediately & queue MUST release after confirm delay!
    hass.states.async_set("media_player.tv_dlna", MediaPlayerState.IDLE, {})
    await asyncio.sleep(0.02)
    assert q.play_started_mono is None
    await asyncio.sleep(0.12)
    await hass.async_block_till_done()
    assert q.active is False

    # Case 3: PLAYING(new_url) -> PAUSED -> IDLE(None) (user stopped from paused state with remote!)
    q, _old2, _new2 = await _start_after_clear()
    hass.states.async_set("media_player.tv_dlna", MediaPlayerState.PAUSED, {})
    await hass.async_block_till_done()
    assert q.active is True
    assert q.play_started_mono is None
    hass.states.async_set("media_player.tv_dlna", MediaPlayerState.IDLE, {})
    await asyncio.sleep(0.12)
    await hass.async_block_till_done()
    assert q.active is False


async def test_v059_resume_playback_refreshes_stale_dlna_playing_and_paused_701(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """v0.5.9 regression (12:12:35 bug):
    1) On DLNA/Cast, if HA caches PLAYING after TV exited DLNA to another app, async_resume_playback
       MUST call homeassistant.update_entity first; when live state turns IDLE, it restarts playback
       via play_media instead of falsely returning 'already_playing'.
    2) If HA caches PAUSED and media_play fails with UPnP 701, async_resume_playback falls through
       and restarts playback cleanly via play_media.
    """
    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.tv_dlna", CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST},
    )
    qm = entry.runtime_data.queue_manager

    play_calls: list[str] = []
    update_calls: list[str] = []
    simulate_tv_exited_to_idle = False

    async def _play(call: Any) -> None:
        cid = call.data.get("media_content_id", "")
        play_calls.append(cid)
        hass.states.async_set("media_player.tv_dlna", MediaPlayerState.PLAYING, {"media_content_id": cid})

    async def _update_entity(call: Any) -> None:
        update_calls.append(str(call.data.get("entity_id")))
        if simulate_tv_exited_to_idle:
            hass.states.async_set("media_player.tv_dlna", MediaPlayerState.IDLE, {})

    async def _media_play_701(call: Any) -> None:
        raise HomeAssistantError("upnp error: 701 (Transition not available)")

    hass.states.async_set("media_player.tv_dlna", MediaPlayerState.IDLE, {})
    er.async_get(hass).async_get_or_create("media_player", "dlna_dmr", "tv_dlna_v059", suggested_object_id="tv_dlna")
    hass.services.async_register("media_player", "play_media", _play)
    hass.services.async_register("media_player", "media_play", _media_play_701)
    hass.services.async_register("homeassistant", "update_entity", _update_entity)

    await qm.async_play_items(
        entry.entry_id,
        "media_player.tv_dlna",
        [QueueItem(kind="track", title="Группа крови", artist="Кино", track_id=TRACK_1_ID, duration_ms=284_000)],
    )
    assert len(play_calls) == 1

    # Case 1: TV really exited DLNA (update_entity reveals IDLE) -> MUST restart via play_media!
    simulate_tv_exited_to_idle = True
    item, status = await qm.async_resume_playback(entry.entry_id, "media_player.tv_dlna")
    assert len(update_calls) == 1
    assert status == "resumed"
    assert item.track_id == TRACK_1_ID
    assert len(play_calls) == 2

    # Case 2: TV really IS still playing (update_entity leaves PLAYING) -> returns already_playing, no extra play_media!
    simulate_tv_exited_to_idle = False
    item2, status2 = await qm.async_resume_playback(entry.entry_id, "media_player.tv_dlna")
    assert status2 == "already_playing"
    assert item2.track_id == TRACK_1_ID
    assert len(play_calls) == 2

    # Case 3: Stale PAUSED where media_play raises UPnP 701 -> falls through & restarts cleanly via play_media!
    hass.states.async_set("media_player.tv_dlna", MediaPlayerState.PAUSED, {})
    await hass.async_block_till_done()
    item3, status3 = await qm.async_resume_playback(entry.entry_id, "media_player.tv_dlna")
    assert status3 == "resumed"
    assert item3.track_id == TRACK_1_ID
    assert len(play_calls) == 3


async def test_v059_transfer_playback_fallback_to_resume_avoids_error(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """v0.5.9 regression (12:11:53 bug):
    transfer_playback with fallback_to_resume=True when no other active player exists
    resumes/reports already_playing without raising HomeAssistantError;
    default fallback_to_resume=False keeps raising HomeAssistantError.
    """
    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.mini2", CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST},
    )
    qm = entry.runtime_data.queue_manager

    async def _play(call: Any) -> None:
        hass.states.async_set("media_player.mini2", MediaPlayerState.PLAYING, {})

    hass.states.async_set("media_player.mini2", MediaPlayerState.IDLE, {})
    er.async_get(hass).async_get_or_create("media_player", "esphome", "mini2_v059", suggested_object_id="mini2")
    hass.services.async_register("media_player", "play_media", _play)

    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [QueueItem(kind="track", title="Группа крови", artist="Кино", track_id=TRACK_1_ID, duration_ms=284_000)],
    )

    # Default fallback_to_resume=False still raises!
    with pytest.raises(HomeAssistantError, match="No active Apertonodo playback found on another player"):
        await hass.services.async_call(
            DOMAIN,
            "transfer_playback",
            {"target_player": "media_player.mini2"},
            blocking=True,
            return_response=True,
        )

    # With fallback_to_resume=True -> clean already_playing response, ZERO error!
    resp = await hass.services.async_call(
        DOMAIN,
        "transfer_playback",
        {"target_player": "media_player.mini2", "fallback_to_resume": True},
        blocking=True,
        return_response=True,
    )
    assert resp is not None
    assert resp["status"] == "already_playing"
    assert resp["target_player"] == "media_player.mini2"
