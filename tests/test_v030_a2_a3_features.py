"""Cards A2 + A3a-A3d: SeekAdapter (Pulsar + Native), now_playing, repeat, enqueue, LLM, Intents, Wrapper."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.components.media_player import (
    ATTR_MEDIA_CONTENT_ID,
    ATTR_MEDIA_DURATION,
    ATTR_MEDIA_POSITION,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    RepeatMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ENTITY_ID, ATTR_SUPPORTED_FEATURES
from homeassistant.core import Context, HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import intent as ha_intent
from homeassistant.helpers import llm as ha_llm
from homeassistant.helpers.llm import LLM_API_ASSIST, LLMContext, ToolInput

from custom_components.apertonodo.const import (
    AUTO_CONTINUE_ARTIST,
    CONF_ALLOW_AUTOMATIONS,
    CONF_ALLOWED_USERS,
    CONF_DEFAULT_PLAYER,
    CONF_WRAPPED_PLAYERS,
    DOMAIN,
    ENQUEUE_ADD,
    ENQUEUE_NEXT,
    INTENT_NOW_PLAYING,
    INTENT_SEEK,
    REPEAT_ALL,
    REPEAT_OFF,
    REPEAT_ONE,
    SERVICE_GET_NOW_PLAYING,
    SERVICE_PLAY_SEARCH,
    SERVICE_SEEK,
    SERVICE_SET_REPEAT,
)
from custom_components.apertonodo.queue import QueueItem
from custom_components.apertonodo.seek import (
    discover_pulsar_target,
    supports_seek,
)

from .conftest import (
    BOOK_1_ID,
    TRACK_1_ID,
    TRACK_2_ID,
    USER_1_ID,
    USER_2_ID,
    VALID_BEARER_1,
    VALID_BEARER_2,
    MockApertonodoServer,
    register_fake_media_player,
    setup_apertonodo_entry,
)


def _setup_pulsar_esphome_device(
    hass: HomeAssistant,
    *,
    device_name: str = "yandex-mini2-921c5e",
    media_entity_id: str = "media_player.iandeks_stantsiia_mini_2_media_player",
    mac: str = "AA:BB:CC:DD:EE:FF",
    status_entity_id: str = "sensor.yandex_mini2_music_status",
    register_action: bool = True,
    duplicate_status_sensor: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    """Create a realistic ESPHome Pulsar device, config entry, media_player, Music status sensor, and seek action."""
    esphome_entry = ConfigEntry(
        version=1,
        minor_version=1,
        domain="esphome",
        title=device_name,
        data={"device_name": device_name, "host": "192.0.2.20"},
        source="user",
        unique_id=mac,
        discovery_keys={},
        options={},
        subentries_data={},
    )
    hass.config_entries._entries[esphome_entry.entry_id] = esphome_entry

    dev_reg = dr.async_get(hass)
    device = dev_reg.async_get_or_create(
        config_entry_id=esphome_entry.entry_id,
        identifiers={("esphome", mac)},
        name=device_name,
    )

    ent_reg = er.async_get(hass)
    mp_obj = media_entity_id.split(".", 1)[1]
    mp_entry = ent_reg.async_get_or_create(
        "media_player",
        "esphome",
        f"{mac}/0/media_player/Media Player",
        suggested_object_id=mp_obj,
        config_entry=esphome_entry,
        device_id=device.id,
    )
    assert mp_entry.entity_id == media_entity_id

    st_obj = status_entity_id.split(".", 1)[1]
    st_entry = ent_reg.async_get_or_create(
        "sensor",
        "esphome",
        f"{mac}/0/text_sensor/Music status",
        suggested_object_id=st_obj,
        config_entry=esphome_entry,
        device_id=device.id,
    )
    assert st_entry.entity_id == status_entity_id

    if duplicate_status_sensor:
        ent_reg.async_get_or_create(
            "sensor",
            "esphome",
            f"{mac}/1/text_sensor/Music status",
            suggested_object_id=f"{st_obj}_dup",
            config_entry=esphome_entry,
            device_id=device.id,
        )

    # Underlying ESPHome media_player intentionally does NOT advertise native SEEK!
    hass.states.async_set(
        media_entity_id,
        MediaPlayerState.IDLE,
        {
            ATTR_SUPPORTED_FEATURES: int(
                MediaPlayerEntityFeature.PLAY_MEDIA
                | MediaPlayerEntityFeature.PAUSE
                | MediaPlayerEntityFeature.PLAY
                | MediaPlayerEntityFeature.STOP
            )
        },
    )

    calls: list[dict[str, Any]] = []
    svc_name = f"{device_name.replace('-', '_')}_media_seek"
    if register_action:

        async def _on_seek(call: ServiceCall) -> None:
            calls.append(dict(call.data))

        hass.services.async_register("esphome", svc_name, _on_seek)

    return svc_name, calls


@pytest.mark.asyncio
async def test_a2_pulsar_discovery_renamed_multi_station_and_ambiguous(hass: HomeAssistant) -> None:
    """Discovery resolves renamed entity_ids via device_id, isolates 2 stations, and rejects ambiguous sensors."""
    svc1, _ = _setup_pulsar_esphome_device(
        hass,
        device_name="yandex-mini2-921c5e",
        media_entity_id="media_player.iandeks_stantsiia_mini_2_media_player",
        mac="11:22:33:44:55:66",
        status_entity_id="sensor.mini_living_music_status",
    )
    svc2, _ = _setup_pulsar_esphome_device(
        hass,
        device_name="yandex-midi-aa11bb",
        media_entity_id="media_player.bedroom_speaker",
        mac="77:88:99:AA:BB:CC",
        status_entity_id="sensor.midi_bedroom_music_status",
    )
    _setup_pulsar_esphome_device(
        hass,
        device_name="yandex-ambig-0001",
        media_entity_id="media_player.ambig_speaker",
        mac="DE:AD:BE:EF:00:01",
        status_entity_id="sensor.ambig_status",
        duplicate_status_sensor=True,
    )

    info1 = discover_pulsar_target(hass, "media_player.iandeks_stantsiia_mini_2_media_player")
    assert info1 is not None
    assert info1.service_name == svc1
    assert info1.status_entity_id == "sensor.mini_living_music_status"
    assert supports_seek(hass, "media_player.iandeks_stantsiia_mini_2_media_player") is True

    info2 = discover_pulsar_target(hass, "media_player.bedroom_speaker")
    assert info2 is not None
    assert info2.service_name == svc2
    assert info2.status_entity_id == "sensor.midi_bedroom_music_status"

    # Ambiguous device with 2 Music status sensors -> safely returns None
    assert discover_pulsar_target(hass, "media_player.ambig_speaker") is None
    assert supports_seek(hass, "media_player.ambig_speaker") is False


@pytest.mark.asyncio
async def test_a2_pulsar_seek_confirm_reject_paused_bookmark_and_restart(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """I2/I4: Pulsar seek updates position without inflating listened_ms; paused bookmark saved ONLY on confirmed."""
    mp = "media_player.iandeks_stantsiia_mini_2_media_player"
    st_ent = "sensor.mini_living_music_status"
    svc_name, _ = _setup_pulsar_esphome_device(
        hass,
        media_entity_id=mp,
        status_entity_id=st_ent,
        register_action=False,
    )
    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: mp, CONF_ALLOW_AUTOMATIONS: True},
    )
    qm = entry.runtime_data.queue_manager

    # Initial Pulsar playing status
    hass.states.async_set(
        st_ent,
        json.dumps(
            {
                "v": 1,
                "b": "a1b2c3d4",
                "q": 1,
                "p": 7,
                "s": "play",
                "pos": 15000,
                "dur": 600000,
                "sk": 1,
                "end": "",
                "rq": "",
                "rok": 0,
                "rerr": "",
                "rpos": -1,
            }
        ),
    )

    # Register dynamic mock ESPHome media_seek handler controlled by `behavior`
    behavior: dict[str, Any] = {"mode": "confirm", "pos": 45000}
    seen_calls: list[dict[str, Any]] = []

    async def _pulsar_seek(call: ServiceCall) -> None:
        seen_calls.append(dict(call.data))
        req_id = call.data["request_id"]
        if behavior["mode"] == "confirm":
            hass.states.async_set(
                st_ent,
                json.dumps(
                    {
                        "v": 1,
                        "b": "a1b2c3d4",
                        "q": len(seen_calls) + 1,
                        "p": 7,
                        "s": "pause",
                        "pos": behavior["pos"],
                        "dur": 600000,
                        "sk": 1,
                        "end": "",
                        "rq": req_id,
                        "rok": 1,
                        "rerr": "",
                        "rpos": behavior["pos"],
                    }
                ),
            )
        elif behavior["mode"] == "reject":
            hass.states.async_set(
                st_ent,
                json.dumps(
                    {
                        "v": 1,
                        "b": "a1b2c3d4",
                        "q": len(seen_calls) + 1,
                        "p": 7,
                        "s": "pause",
                        "pos": 45000,
                        "dur": 600000,
                        "sk": 1,
                        "end": "",
                        "rq": req_id,
                        "rok": 0,
                        "rerr": "not_seekable",
                        "rpos": 45000,
                    }
                ),
            )
        elif behavior["mode"] == "restart":
            hass.states.async_set(
                st_ent,
                json.dumps(
                    {
                        "v": 1,
                        "b": "deadbeef",
                        "q": 1,
                        "p": 0,
                        "s": "idle",
                        "pos": -1,
                        "dur": -1,
                        "sk": 0,
                        "end": "",
                        "rq": "",
                        "rok": 0,
                        "rerr": "",
                        "rpos": -1,
                    }
                ),
            )

    hass.services.async_register("esphome", svc_name, _pulsar_seek)

    # Play an audiobook on Mini 2 and pause it
    book_item = QueueItem(
        kind="book_part",
        title="Dune — Part 1",
        book_id=BOOK_1_ID,
        book_part=1,
        book_total_parts=2,
        duration_ms=600_000,
    )
    await qm.async_play_items(entry.entry_id, mp, [book_item])
    q = qm.get_queue(mp)
    assert q is not None
    hass.states.async_set(mp, MediaPlayerState.PLAYING, {})
    await hass.async_block_till_done()
    q.accumulated_play_ms = 12_000
    q.play_started_mono = None
    hass.states.async_set(mp, MediaPlayerState.PAUSED, {})
    await hass.async_block_till_done()
    await asyncio.sleep(0.05)

    saved_positions: list[int] = []
    orig_save = qm._save_progress_serialized

    async def _spy_save(*args: Any, **kwargs: Any) -> None:
        saved_positions.append(int(args[3]))
        await orig_save(*args, **kwargs)

    monkeypatch.setattr(qm, "_save_progress_serialized", _spy_save)

    # 1) Confirmed relative seek on PAUSED book -> updates anchor, keeps listened_ms, posts bookmark 45000!
    mock_apertonodo.book_position_posts.clear()
    res_ok = await qm.async_seek(mp, offset_seconds=30)
    assert res_ok.status == "confirmed"
    assert res_ok.position_ms == 45000
    assert seen_calls[-1]["mode"] == "relative"
    assert seen_calls[-1]["value_ms"] == 30000
    assert seen_calls[-1]["playback_id"] == "7"
    assert q.position_anchor_ms == 45000
    assert q.current_listened_ms() == 12_000
    assert saved_positions == [45000]
    assert len(mock_apertonodo.book_position_posts) == 1
    assert mock_apertonodo.book_position_posts[0]["items"][0]["position_ms"] == 45000

    # 2) Rejected seek on PAUSED book -> MUST NOT change anchor or save bookmark (I4)
    behavior["mode"] = "reject"
    res_rej = await qm.async_seek(mp, position_seconds=120)
    assert res_rej.status == "rejected"
    assert res_rej.reason == "not_seekable"
    assert q.position_anchor_ms == 45000
    assert saved_positions == [45000]
    assert len(mock_apertonodo.book_position_posts) == 1

    # 3) Device restart (boot_id changes) during seek -> returns unknown, MUST NOT save bookmark (I4)
    behavior["mode"] = "restart"
    res_rst = await qm.async_seek(mp, position_seconds=90)
    assert res_rst.status == "unknown"
    assert res_rst.reason == "device_restarted"
    assert q.position_anchor_ms == 45000
    assert saved_positions == [45000]
    assert len(mock_apertonodo.book_position_posts) == 1


@pytest.mark.asyncio
async def test_a2_audiobook_auto_resume_uses_pulsar_seek_on_mini2(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Audiobook with resume_position_ms > 0 automatically seeks on Pulsar Mini 2 once PLAYING."""
    mp = "media_player.iandeks_stantsiia_mini_2_media_player"
    st_ent = "sensor.mini_living_music_status"
    svc_name, _ = _setup_pulsar_esphome_device(
        hass,
        media_entity_id=mp,
        status_entity_id=st_ent,
        register_action=False,
    )
    entry = await setup_apertonodo_entry(hass, mock_apertonodo, options={CONF_DEFAULT_PLAYER: mp})
    qm = entry.runtime_data.queue_manager

    seek_calls: list[dict[str, Any]] = []

    async def _pulsar_seek(call: ServiceCall) -> None:
        seek_calls.append(dict(call.data))
        hass.states.async_set(
            st_ent,
            json.dumps(
                {
                    "v": 1,
                    "b": "11112222",
                    "q": 2,
                    "p": 3,
                    "s": "play",
                    "pos": 95000,
                    "dur": 600000,
                    "sk": 1,
                    "end": "",
                    "rq": call.data["request_id"],
                    "rok": 1,
                    "rerr": "",
                    "rpos": 95000,
                }
            ),
        )

    hass.services.async_register("esphome", svc_name, _pulsar_seek)
    hass.states.async_set(
        st_ent,
        json.dumps(
            {
                "v": 1,
                "b": "11112222",
                "q": 0,
                "p": 2,
                "s": "idle",
                "pos": -1,
                "dur": 0,
                "sk": 0,
                "end": "",
                "rq": "",
                "rok": 0,
                "rerr": "",
                "rpos": -1,
            }
        ),
    )

    book_item = QueueItem(
        kind="book_part",
        title="Dune — Part 1",
        book_id=BOOK_1_ID,
        book_part=1,
        book_total_parts=2,
        duration_ms=600_000,
        resume_position_ms=95_000,
    )
    await qm.async_play_items(entry.entry_id, mp, [book_item])
    hass.states.async_set(mp, MediaPlayerState.PLAYING, {})
    hass.states.async_set(
        st_ent,
        json.dumps(
            {
                "v": 1,
                "b": "11112222",
                "q": 1,
                "p": 3,
                "s": "play",
                "pos": 0,
                "dur": 600000,
                "sk": 1,
                "end": "",
                "rq": "",
                "rok": 0,
                "rerr": "",
                "rpos": -1,
            }
        ),
    )
    await hass.async_block_till_done()
    # Allow background seek task to finish
    await asyncio.sleep(0.05)
    assert len(seek_calls) == 1
    assert seek_calls[0]["mode"] == "absolute"
    assert seek_calls[0]["value_ms"] == 95_000
    q = qm.get_queue(mp)
    assert q is not None and q.position_anchor_ms == 95_000


@pytest.mark.asyncio
async def test_a2_native_seek_and_unsupported_player(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Native player with SEEK handles relative/absolute/out_of_range; player without SEEK returns unsupported."""
    register_fake_media_player(
        hass,
        "media_player.cast_tv",
        platform="cast",
        features=int(MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.SEEK),
    )
    register_fake_media_player(
        hass,
        "media_player.dumb_speaker",
        platform="dlna_dmr",
        features=int(MediaPlayerEntityFeature.PLAY_MEDIA),
    )
    entry = await setup_apertonodo_entry(hass, mock_apertonodo, options={CONF_DEFAULT_PLAYER: "media_player.cast_tv"})
    qm = entry.runtime_data.queue_manager

    seek_calls: list[dict[str, Any]] = []

    async def _native_seek(call: ServiceCall) -> None:
        seek_calls.append(dict(call.data))

    hass.services.async_register("media_player", "media_seek", _native_seek)

    item = QueueItem(kind="track", title="Song A", artist="Artist A", track_id=TRACK_1_ID, duration_ms=180_000)
    await qm.async_play_items(entry.entry_id, "media_player.cast_tv", [item])
    q = qm.get_queue("media_player.cast_tv")
    assert q is not None
    hass.states.async_set(
        "media_player.cast_tv",
        MediaPlayerState.PLAYING,
        {
            ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.SEEK),
            ATTR_MEDIA_CONTENT_ID: f"/api/apertonodo/stream/{q.current_grant_id}",
            ATTR_MEDIA_POSITION: 20,
            ATTR_MEDIA_DURATION: 180,
        },
    )
    await hass.async_block_till_done()

    # Relative +30s -> 50s
    r1 = await qm.async_seek("media_player.cast_tv", offset_seconds=30)
    assert r1.status == "confirmed"
    assert r1.position_ms == 50_000
    assert seek_calls[-1]["seek_position"] == 50.0

    # Out of range -> rejected without calling media_seek
    n_before = len(seek_calls)
    r_oor = await qm.async_seek("media_player.cast_tv", position_seconds=200)
    assert r_oor.status == "rejected"
    assert r_oor.reason == "out_of_range"
    assert len(seek_calls) == n_before

    # XOR validation error
    with pytest.raises(HomeAssistantError):
        await qm.async_seek("media_player.cast_tv", offset_seconds=10, position_seconds=10)

    # Unsupported player
    await qm.async_play_items(entry.entry_id, "media_player.dumb_speaker", [item])
    q2 = qm.get_queue("media_player.dumb_speaker")
    assert q2 is not None
    hass.states.async_set(
        "media_player.dumb_speaker",
        MediaPlayerState.PLAYING,
        {
            ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.PLAY_MEDIA),
            ATTR_MEDIA_CONTENT_ID: f"/api/apertonodo/stream/{q2.current_grant_id}",
        },
    )
    r_unsup = await qm.async_seek("media_player.dumb_speaker", position_seconds=10)
    assert r_unsup.status == "unsupported"


@pytest.mark.asyncio
async def test_a3a_get_now_playing_service_and_acl(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """get_now_playing returns atomic snapshot with session_id & next track and enforces ACL."""
    register_fake_media_player(
        hass,
        "media_player.demo_tv",
        platform="cast",
        features=int(MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.SEEK),
    )
    u1 = await hass.auth.async_create_user("User One", group_ids=[GROUP_ID_USER])
    u2 = await hass.auth.async_create_user("User Two", group_ids=[GROUP_ID_USER])
    e1 = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        username="user1",
        user_id=USER_1_ID,
        token=VALID_BEARER_1,
        options={
            CONF_DEFAULT_PLAYER: "media_player.demo_tv",
            CONF_ALLOW_AUTOMATIONS: True,
            CONF_ALLOWED_USERS: [u1.id],
        },
    )
    await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        username="user2",
        user_id=USER_2_ID,
        token=VALID_BEARER_2,
        options={
            CONF_DEFAULT_PLAYER: "media_player.demo_tv",
            CONF_ALLOW_AUTOMATIONS: True,
            CONF_ALLOWED_USERS: [u2.id],
        },
    )
    qm = e1.runtime_data.queue_manager
    items = [
        QueueItem(
            kind="track", title="First Song", artist="Band A", album="Album X", track_id=TRACK_1_ID, duration_ms=200_000
        ),
        QueueItem(kind="track", title="Second Song", artist="Band B", track_id=TRACK_2_ID, duration_ms=150_000),
    ]
    await qm.async_play_items(e1.entry_id, "media_player.demo_tv", items)
    q = qm.get_queue("media_player.demo_tv")
    assert q is not None
    hass.states.async_set(
        "media_player.demo_tv",
        MediaPlayerState.PLAYING,
        {
            ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.SEEK),
            ATTR_MEDIA_CONTENT_ID: f"/api/apertonodo/stream/{q.current_grant_id}",
            ATTR_MEDIA_POSITION: 40,
            ATTR_MEDIA_DURATION: 200,
        },
    )

    resp = await hass.services.async_call(
        DOMAIN,
        SERVICE_GET_NOW_PLAYING,
        {"target_player": "media_player.demo_tv"},
        blocking=True,
        return_response=True,
        context=Context(user_id=u1.id),
    )
    assert isinstance(resp, dict)
    assert resp["active"] is True
    assert resp["session_id"] == q.session_id
    assert resp["title"] == "First Song"
    assert resp["artist"] == "Band A"
    assert resp["position_seconds"] == 40.0
    assert resp["duration_seconds"] == 200.0
    assert resp["remaining_seconds"] == 160.0
    assert resp["next_title"] == "Second Song"
    assert resp["repeat"] == REPEAT_OFF
    assert resp["seek_supported"] is True

    # User 2 cannot read User 1's active queue (explicit Unauthorized ACL enforcement)
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_GET_NOW_PLAYING,
            {"target_player": "media_player.demo_tv"},
            blocking=True,
            return_response=True,
            context=Context(user_id=u2.id),
        )


@pytest.mark.asyncio
async def test_a3b_repeat_one_all_book_forbid_and_corrupt_cap(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Repeat one/all on EOS, forbid books, cap corrupt retries to 1, preserve on transfer."""
    register_fake_media_player(
        hass,
        "media_player.cast_a",
        platform="cast",
        features=int(
            MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.SEEK | MediaPlayerEntityFeature.STOP
        ),
    )
    register_fake_media_player(
        hass,
        "media_player.cast_b",
        platform="cast",
        features=int(
            MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.SEEK | MediaPlayerEntityFeature.STOP
        ),
    )
    entry = await setup_apertonodo_entry(hass, mock_apertonodo, options={CONF_DEFAULT_PLAYER: "media_player.cast_a"})
    qm = entry.runtime_data.queue_manager

    # 1) Book forbids repeat != off
    book = QueueItem(
        kind="book_part", title="Dune", book_id=BOOK_1_ID, book_part=1, book_total_parts=2, duration_ms=600_000
    )
    await qm.async_play_items(entry.entry_id, "media_player.cast_a", [book])
    with pytest.raises(HomeAssistantError):
        await qm.async_set_repeat("media_player.cast_a", REPEAT_ONE)
    with pytest.raises(HomeAssistantError):
        await qm.async_set_repeat("media_player.cast_a", REPEAT_ALL)

    # 2) Repeat ONE on track restarts index 0 on natural EOS
    items = [
        QueueItem(kind="track", title="Track 1", artist="Artist", track_id=TRACK_1_ID, duration_ms=100_000),
        QueueItem(kind="track", title="Track 2", artist="Artist", track_id=TRACK_2_ID, duration_ms=100_000),
    ]
    await qm.async_play_items(entry.entry_id, "media_player.cast_a", items)
    await qm.async_set_repeat("media_player.cast_a", REPEAT_ONE)
    q = qm.get_queue("media_player.cast_a")
    assert q is not None
    old_gen = q.generation

    def _cid(queue_obj: Any) -> str:
        return f"/api/apertonodo/stream/{queue_obj.current_grant_id}"

    hass.states.async_set(
        "media_player.cast_a",
        MediaPlayerState.PLAYING,
        {ATTR_MEDIA_CONTENT_ID: _cid(q), ATTR_MEDIA_POSITION: 99, ATTR_MEDIA_DURATION: 100},
    )
    await hass.async_block_till_done()
    hass.states.async_set(
        "media_player.cast_a",
        MediaPlayerState.IDLE,
        {ATTR_MEDIA_CONTENT_ID: _cid(q), ATTR_MEDIA_POSITION: 100, ATTR_MEDIA_DURATION: 100},
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert q.active is True
    assert q.index == 0
    assert q.generation > old_gen

    # 3) Repeat ONE broken stream retry capped to 1, then skips to index 1
    assert q.current_grant_id is not None
    entry.runtime_data.proxy_store.mark_stream_failed(q.current_grant_id, "http_502")
    hass.states.async_set(
        "media_player.cast_a",
        MediaPlayerState.PLAYING,
        {ATTR_MEDIA_CONTENT_ID: _cid(q), ATTR_MEDIA_POSITION: 2, ATTR_MEDIA_DURATION: 100},
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    hass.states.async_set(
        "media_player.cast_a",
        MediaPlayerState.IDLE,
        {ATTR_MEDIA_CONTENT_ID: _cid(q), ATTR_MEDIA_POSITION: 2, ATTR_MEDIA_DURATION: 100},
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    # First failure retried index 0
    assert q.index == 0
    assert q.repeat_error_retries == 1

    # Second failure on same track MUST skip to index 1 (no infinite loop!)
    assert q.current_grant_id is not None
    entry.runtime_data.proxy_store.mark_stream_failed(q.current_grant_id, "http_502")
    hass.states.async_set(
        "media_player.cast_a",
        MediaPlayerState.PLAYING,
        {ATTR_MEDIA_CONTENT_ID: _cid(q), ATTR_MEDIA_POSITION: 2, ATTR_MEDIA_DURATION: 100},
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    hass.states.async_set(
        "media_player.cast_a",
        MediaPlayerState.IDLE,
        {ATTR_MEDIA_CONTENT_ID: _cid(q), ATTR_MEDIA_POSITION: 2, ATTR_MEDIA_DURATION: 100},
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert q.index == 1

    # 4) Repeat ALL wraps from last track (index 1) back to index 0 and is preserved on transfer
    await qm.async_set_repeat("media_player.cast_a", REPEAT_ALL)
    hass.states.async_set(
        "media_player.cast_a",
        MediaPlayerState.PLAYING,
        {ATTR_MEDIA_CONTENT_ID: _cid(q), ATTR_MEDIA_POSITION: 99, ATTR_MEDIA_DURATION: 100},
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    hass.states.async_set(
        "media_player.cast_a",
        MediaPlayerState.IDLE,
        {ATTR_MEDIA_CONTENT_ID: _cid(q), ATTR_MEDIA_POSITION: 100, ATTR_MEDIA_DURATION: 100},
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert q.active is True
    assert q.index == 0

    await qm.async_transfer_queue("media_player.cast_b", source_entity_id="media_player.cast_a")
    q_b = qm.get_queue("media_player.cast_b")
    assert q_b is not None
    assert q_b.repeat_mode == REPEAT_ALL


@pytest.mark.asyncio
async def test_a3c_enqueue_next_add_and_stale_prefetch_mix_dropped_on_queue_revision(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """I1: enqueue next/add bumps queue_revision and causes in-flight prefetch/mix with old qrev to drop cleanly."""
    register_fake_media_player(hass, "media_player.cast_tv", platform="cast")
    entry = await setup_apertonodo_entry(hass, mock_apertonodo, options={CONF_DEFAULT_PLAYER: "media_player.cast_tv"})
    qm = entry.runtime_data.queue_manager

    it1 = QueueItem(kind="track", title="T1", artist="A", track_id=TRACK_1_ID, duration_ms=180_000)
    it2 = QueueItem(kind="track", title="T2", artist="A", track_id=TRACK_2_ID, duration_ms=180_000)
    it_next = QueueItem(kind="track", title="TNext", artist="B", track_id=TRACK_2_ID, duration_ms=180_000)
    it_add = QueueItem(kind="track", title="TAdd", artist="C", track_id=TRACK_1_ID, duration_ms=180_000)

    await qm.async_play_items(
        entry.entry_id,
        "media_player.cast_tv",
        [it1, it2],
        auto_continue_mode=AUTO_CONTINUE_ARTIST,
        seed_artist="A",
    )
    q = qm.get_queue("media_player.cast_tv")
    assert q is not None
    old_gen = q.generation
    old_qrev = q.queue_revision

    # Enqueue next inserts at index 1, bumps queue_revision
    await qm.async_enqueue_items(entry.entry_id, "media_player.cast_tv", [it_next], mode=ENQUEUE_NEXT)
    assert [it.title for it in q.items] == ["T1", "TNext", "T2"]
    assert q.queue_revision == old_qrev + 1

    # Enqueue add appends at tail
    await qm.async_enqueue_items(entry.entry_id, "media_player.cast_tv", [it_add], mode=ENQUEUE_ADD)
    assert [it.title for it in q.items] == ["T1", "TNext", "T2", "TAdd"]

    # Stale prefetch with old_qrev MUST NOT populate prepared_token!
    stale_target = QueueItem(kind="track", title="Stale", artist="X", track_id=TRACK_2_ID)
    await qm._async_prefetch_next(q, old_gen, old_qrev, stale_target, None)
    assert stale_target.prepared_token is None

    # Stale mix with old_qrev MUST NOT append to queue.items!
    len_before = len(q.items)
    await qm._async_replenish_mix(q, old_gen, old_qrev)
    assert len(q.items) == len_before


@pytest.mark.asyncio
async def test_a3d_wrapper_llm_and_intents_end_to_end(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Wrapper exposes SEEK+REPEAT_SET on Pulsar; LLM tools & Intents call seek, now_playing, repeat, enqueue."""
    mp = "media_player.iandeks_stantsiia_mini_2_media_player"
    st_ent = "sensor.mini_living_music_status"
    svc_name, _ = _setup_pulsar_esphome_device(
        hass,
        media_entity_id=mp,
        status_entity_id=st_ent,
        register_action=False,
    )

    async def _pulsar_seek(call: ServiceCall) -> None:
        hass.states.async_set(
            st_ent,
            json.dumps(
                {
                    "v": 1,
                    "b": "9999aaaa",
                    "q": 2,
                    "p": 11,
                    "s": "play",
                    "pos": 60000,
                    "dur": 200000,
                    "sk": 1,
                    "end": "",
                    "rq": call.data["request_id"],
                    "rok": 1,
                    "rerr": "",
                    "rpos": 60000,
                }
            ),
        )

    hass.services.async_register("esphome", svc_name, _pulsar_seek)
    hass.states.async_set(
        st_ent,
        json.dumps(
            {
                "v": 1,
                "b": "9999aaaa",
                "q": 1,
                "p": 11,
                "s": "play",
                "pos": 10000,
                "dur": 200000,
                "sk": 1,
                "end": "",
                "rq": "",
                "rok": 0,
                "rerr": "",
                "rpos": -1,
            }
        ),
    )

    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={
            CONF_DEFAULT_PLAYER: mp,
            CONF_WRAPPED_PLAYERS: [mp],
            CONF_ALLOW_AUTOMATIONS: True,
        },
    )
    qm = entry.runtime_data.queue_manager

    # Wrapper entity exists and advertises SEEK + REPEAT_SET even though ESPHome mp does not!
    wrapper_states = [
        s for s in hass.states.async_all("media_player") if s.entity_id.startswith("media_player.apertonodo_")
    ]
    assert len(wrapper_states) == 1
    wrapper_id = wrapper_states[0].entity_id
    feats = int(wrapper_states[0].attributes.get(ATTR_SUPPORTED_FEATURES) or 0)
    assert feats & MediaPlayerEntityFeature.SEEK
    assert feats & MediaPlayerEntityFeature.REPEAT_SET

    # Play via service + enqueue next via service
    await hass.services.async_call(
        DOMAIN,
        SERVICE_PLAY_SEARCH,
        {"query": "Test Song", "target_player": mp},
        blocking=True,
    )
    hass.states.async_set(mp, MediaPlayerState.PLAYING, {})
    await hass.async_block_till_done()

    await hass.services.async_call(
        DOMAIN,
        SERVICE_PLAY_SEARCH,
        {"query": "Second Song", "target_player": mp, "enqueue": ENQUEUE_NEXT},
        blocking=True,
    )
    q = qm.get_queue(mp)
    assert q is not None and len(q.items) >= 2

    # Service seek + set_repeat
    seek_resp = await hass.services.async_call(
        DOMAIN,
        SERVICE_SEEK,
        {"position_seconds": 60, "target_player": mp},
        blocking=True,
        return_response=True,
    )
    assert seek_resp == {"status": "confirmed", "position_seconds": 60.0, "reason": ""}

    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_REPEAT,
        {"repeat": REPEAT_ONE, "target_player": mp},
        blocking=True,
    )
    assert q.repeat_mode == REPEAT_ONE

    # LLM tools: apertonodo__seek & apertonodo__now_playing
    llm_ctx = LLMContext(
        platform="conversation",
        context=Context(user_id=None),
        language="ru",
        assistant="conversation",
        device_id=None,
    )
    api = await ha_llm.async_get_api(hass, LLM_API_ASSIST, llm_ctx)
    tools = {t.name: t for t in api.tools if t.name.startswith("apertonodo__")}

    np_res = await tools["apertonodo__now_playing"].async_call(
        hass, ToolInput(tool_name="apertonodo__now_playing", tool_args={}), llm_ctx
    )
    assert np_res.data["active"] is True
    assert np_res.data["repeat"] == REPEAT_ONE

    sk_res = await tools["apertonodo__seek"].async_call(
        hass, ToolInput(tool_name="apertonodo__seek", tool_args={"position_seconds": 60}), llm_ctx
    )
    assert sk_res.data["status"] == "confirmed"

    # Intents: ApertonodoSeekIntent & ApertonodoNowPlayingIntent
    intent_np = await ha_intent.async_handle(
        hass, "test", INTENT_NOW_PLAYING, {}, text_input="что играет", context=Context(user_id=None), language="ru"
    )
    assert "Сейчас играет" in intent_np.speech["plain"]["speech"]

    intent_sk = await ha_intent.async_handle(
        hass,
        "test",
        INTENT_SEEK,
        {"position_seconds": {"value": 60}},
        text_input="перемотай на минуту",
        context=Context(user_id=None),
        language="ru",
    )
    assert "Перемотал" in intent_sk.speech["plain"]["speech"]

    # Wrapper media_player repeat & seek service calls route cleanly
    await hass.services.async_call(
        "media_player",
        "repeat_set",
        {ATTR_ENTITY_ID: wrapper_id, "repeat": RepeatMode.ALL},
        blocking=True,
    )
    assert q.repeat_mode == REPEAT_ALL
