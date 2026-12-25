"""Regression tests for v0.5.6: room ownership, single-source exclusion, cascade auto-continue, structured search."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.components.media_player import MediaPlayerEntityFeature, MediaPlayerState
from homeassistant.const import ATTR_SUPPORTED_FEATURES
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.llm import LLMContext, ToolInput

from custom_components.apertonodo import queue as queue_mod
from custom_components.apertonodo.api import ApertonodoError
from custom_components.apertonodo.const import (
    AUTO_CONTINUE_ARTIST,
    CONF_ALLOWED_USERS,
    CONF_AUTO_CONTINUE,
    CONF_DEFAULT_PLAYER,
    DOMAIN,
    SERVICE_PLAY_SEARCH,
    SERVICE_TRANSFER_PLAYBACK,
)
from custom_components.apertonodo.llm import (
    ApertonodoPlayMusicTool,
    ApertonodoQueueControlTool,
    ApertonodoTransferPlaybackTool,
)
from custom_components.apertonodo.queue import QueueItem

from .conftest import (
    TRACK_1_ID,
    TRACK_2_ID,
    TRACK_3_ID,
    MockApertonodoServer,
    register_fake_media_player,
    setup_apertonodo_entry,
)

BRAVO_IDS = [
    "b1111111-1111-1111-1111-111111111101",
    "b1111111-1111-1111-1111-111111111102",
    "b1111111-1111-1111-1111-111111111103",
    "b1111111-1111-1111-1111-111111111104",
    "b1111111-1111-1111-1111-111111111105",
    "b1111111-1111-1111-1111-111111111106",
]


def _llm_ctx(user_id: str | None = None, lang: str = "ru") -> LLMContext:
    return LLMContext(
        platform="test",
        context=Context(user_id=user_id),
        language=lang,
        assistant="conversation",
        device_id=None,
    )


async def test_room_active_player_inheritance_while_paused_and_mutual_exclusion(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After transferring to TV in the same room (even while TV is paused for voice), next/play inherit TV;
    explicitly playing on speaker stops TV so two sources never play simultaneously in one room."""
    monkeypatch.setattr(queue_mod, "_DLNA_SEEK_SETTLE_S", 0.0)
    monkeypatch.setattr(queue_mod, "_DLNA_SEEK_VERIFY_DELAY_S", 0.0)

    area_reg = ar.async_get(hass)
    living = area_reg.async_create("Гостиная")
    bedroom = area_reg.async_create("Спальня")

    calls = register_fake_media_player(hass, "media_player.mini2", platform="esphome")
    register_fake_media_player(hass, "media_player.tv_dlna", platform="dlna_dmr", state=MediaPlayerState.IDLE)
    register_fake_media_player(hass, "media_player.tv_bedroom", platform="cast", state=MediaPlayerState.IDLE)

    ent_reg = er.async_get(hass)
    ent_reg.async_update_entity("media_player.mini2", area_id=living.id)
    ent_reg.async_update_entity("media_player.tv_dlna", area_id=living.id)
    ent_reg.async_update_entity("media_player.tv_bedroom", area_id=bedroom.id)

    mock_apertonodo.custom_search_tracks = [
        {"id": BRAVO_IDS[0], "title": "Чёрный кот", "artist": "Браво", "duration_ms": 180000},
        {"id": BRAVO_IDS[1], "title": "Вася", "artist": "Браво", "duration_ms": 190000},
        {"id": BRAVO_IDS[2], "title": "Московский бит", "artist": "Браво", "duration_ms": 200000},
    ]
    mock_apertonodo.custom_artist_responses["Браво"] = {
        "artist": {"name": "Браво"},
        "top_tracks": [
            {"id": BRAVO_IDS[0], "title": "Чёрный кот", "artist": "Браво", "duration_ms": 180000},
            {"id": BRAVO_IDS[1], "title": "Вася", "artist": "Браво", "duration_ms": 190000},
            {"id": BRAVO_IDS[2], "title": "Московский бит", "artist": "Браво", "duration_ms": 200000},
        ],
        "similar": [{"name": "Секрет"}],
    }
    mock_apertonodo.custom_artist_songs["Браво"] = [
        {"id": BRAVO_IDS[0], "title": "Чёрный кот", "artist": "Браво", "duration_ms": 180000},
        {"id": BRAVO_IDS[1], "title": "Вася", "artist": "Браво", "duration_ms": 190000},
    ]
    mock_apertonodo.custom_artist_songs["Секрет"] = [
        {"id": BRAVO_IDS[4], "title": "Привет", "artist": "Секрет", "duration_ms": 195000},
    ]

    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={
            CONF_DEFAULT_PLAYER: "media_player.mini2",
            CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST,
        },
    )
    qm = entry.runtime_data.queue_manager

    # Start Bedroom TV in another room to confirm it is NEVER disturbed.
    await qm.async_play_items(
        entry.entry_id,
        "media_player.tv_bedroom",
        [QueueItem(kind="track", title="Bedroom Song", artist="Other", track_id=TRACK_3_ID, duration_ms=180_000)],
    )

    # 1. Start on Mini 2, then transfer to TV DLNA in same room (Гостиная).
    await hass.services.async_call(
        DOMAIN,
        SERVICE_PLAY_SEARCH,
        {"artist": "Браво", "title": "Чёрный кот"},
        blocking=True,
    )
    await hass.services.async_call(
        DOMAIN,
        SERVICE_TRANSFER_PLAYBACK,
        {"target_player": "media_player.tv_dlna"},
        blocking=True,
    )
    tv_q = qm.get_queue("media_player.tv_dlna")
    mini_q = qm.get_queue("media_player.mini2")
    assert tv_q is not None and tv_q.active is True
    assert mini_q is not None and mini_q.active is False

    # 2. Simulate voice auto-mute pausing TV DLNA during user speech.
    hass.states.async_set(
        "media_player.tv_dlna",
        MediaPlayerState.PAUSED,
        {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.SEEK)},
    )
    calls.clear()

    # 3. LLM calls queue_control(next) WITHOUT target_player -> MUST inherit TV DLNA, NOT empty Mini 2!
    qc_tool = ApertonodoQueueControlTool(allow_account_select=False)
    res_next = await qc_tool.async_call(
        hass,
        ToolInput(tool_name="apertonodo__queue_control", tool_args={"action": "next"}),
        _llm_ctx(),
    )
    assert res_next.error is False
    assert res_next.data["status"] == "next"
    assert any(c["service"] == "play_media" and c["data"]["entity_id"] == "media_player.tv_dlna" for c in calls)
    assert not any(c["service"] == "play_media" and c["data"]["entity_id"] == "media_player.mini2" for c in calls)

    # 4. LLM calls play_music WITHOUT target_player -> STILL inherits TV DLNA!
    calls.clear()
    play_tool = ApertonodoPlayMusicTool(allow_account_select=False)
    res_play = await play_tool.async_call(
        hass,
        ToolInput(tool_name="apertonodo__play_music", tool_args={"artist": "Браво", "title": "Московский бит"}),
        _llm_ctx(),
    )
    assert res_play.error is False
    assert any(c["service"] == "play_media" and c["data"]["entity_id"] == "media_player.tv_dlna" for c in calls)
    assert not any(c["service"] == "play_media" and c["data"]["entity_id"] == "media_player.mini2" for c in calls)

    # 5. Explicitly play on Mini 2 -> mutual exclusion stops TV DLNA BEFORE starting Mini 2; Bedroom TV stays active!
    calls.clear()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_PLAY_SEARCH,
        {"query": "Браво Чёрный кот", "target_player": "media_player.mini2"},
        blocking=True,
    )
    svc_seq = [(c["service"], c["data"].get("entity_id")) for c in calls]
    stop_tv_idx = svc_seq.index(("media_stop", "media_player.tv_dlna"))
    play_mini_idx = svc_seq.index(("play_media", "media_player.mini2"))
    assert stop_tv_idx < play_mini_idx
    assert tv_q.active is False
    assert mini_q.active is True
    bedroom_q = qm.get_queue("media_player.tv_bedroom")
    assert bedroom_q is not None and bedroom_q.active is True


async def test_room_mutual_exclusion_respects_acl(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """User without access to another user's active queue in the same room cannot displace it."""
    area_reg = ar.async_get(hass)
    living = area_reg.async_create("Гостиная")
    register_fake_media_player(hass, "media_player.mini2", platform="esphome")
    register_fake_media_player(hass, "media_player.tv_dlna", platform="dlna_dmr")
    ent_reg = er.async_get(hass)
    ent_reg.async_update_entity("media_player.mini2", area_id=living.id)
    ent_reg.async_update_entity("media_player.tv_dlna", area_id=living.id)

    u_alice = await hass.auth.async_create_user("Alice")
    u_bob = await hass.auth.async_create_user("Bob", group_ids=[GROUP_ID_USER])

    entry_alice = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.tv_dlna", CONF_ALLOWED_USERS: [u_alice.id]},
    )
    qm = entry_alice.runtime_data.queue_manager
    await qm.async_play_items(
        entry_alice.entry_id,
        "media_player.tv_dlna",
        [QueueItem(kind="track", title="Alice Song", artist="Artist", track_id=TRACK_1_ID, duration_ms=180_000)],
        context=Context(user_id=u_alice.id),
    )

    with pytest.raises(Unauthorized):
        await qm.async_play_items(
            entry_alice.entry_id,
            "media_player.mini2",
            [QueueItem(kind="track", title="Bob Song", artist="Artist", track_id=TRACK_2_ID, duration_ms=180_000)],
            context=Context(user_id=u_bob.id),
        )
    alice_q = qm.get_queue("media_player.tv_dlna")
    assert alice_q is not None and alice_q.active is True


async def test_on_demand_next_replenish_and_error_preserves_queue(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Calling async_next on a 1-track queue replenishes on demand (Variant A cascade),
    and a temporary API failure preserves current playback instead of destroying the queue."""
    register_fake_media_player(hass, "media_player.mini2", platform="esphome")
    mock_apertonodo.custom_artist_responses["Браво"] = {
        "artist": {"name": "Браво"},
        "top_tracks": [
            {"id": BRAVO_IDS[0], "title": "Чёрный кот", "artist": "Браво", "duration_ms": 180000},
            {"id": BRAVO_IDS[1], "title": "Вася", "artist": "Браво", "duration_ms": 190000},
        ],
        "similar": [{"name": "Секрет"}],
    }
    mock_apertonodo.custom_artist_songs["Браво"] = [
        {"id": BRAVO_IDS[0], "title": "Чёрный кот", "artist": "Браво", "duration_ms": 180000},
        {"id": BRAVO_IDS[1], "title": "Вася", "artist": "Браво", "duration_ms": 190000},
    ]
    mock_apertonodo.custom_artist_songs["Секрет"] = [
        {"id": BRAVO_IDS[4], "title": "Привет", "artist": "Секрет", "duration_ms": 195000},
    ]

    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.mini2", CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST},
    )
    qm = entry.runtime_data.queue_manager

    # 1. Temporary backend error during on-demand next -> raises, keeps queue & current track alive!
    orig_artist = entry.runtime_data.client.artist

    async def _fail_artist(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise ApertonodoError("backend temporary outage")

    monkeypatch.setattr(entry.runtime_data.client, "artist", _fail_artist)
    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [QueueItem(kind="track", title="Чёрный кот", artist="Браво", track_id=BRAVO_IDS[0], duration_ms=180_000)],
        auto_continue_mode=AUTO_CONTINUE_ARTIST,
        seed_artist="Браво",
        cascade_artist_limit=3,
    )
    q = qm.get_queue("media_player.mini2")
    assert q is not None
    if q.mix_task is not None:
        await q.mix_task

    with pytest.raises(HomeAssistantError, match="Could not load next track"):
        await qm.async_next("media_player.mini2")
    assert q.active is True
    assert q.current_item is not None and q.current_item.track_id == BRAVO_IDS[0]


    # 2. Backend recovers -> on-demand next loads Вася (Bravo) AND similar artist Секрет, advances cleanly!
    monkeypatch.setattr(entry.runtime_data.client, "artist", orig_artist)
    nxt = await qm.async_next("media_player.mini2")
    assert nxt is not None
    assert nxt.artist == "Браво"
    assert nxt.track_id == BRAVO_IDS[1]
    nxt2 = await qm.async_next("media_player.mini2")
    assert nxt2 is not None
    assert nxt2.artist == "Секрет"
    assert nxt2.track_id == BRAVO_IDS[4]


async def test_transfer_preserves_seed_genre_and_sends_directed_wol_broadcast(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """transfer_playback preserves seed_genre_id & cascade_artist_limit and sends directed WoL broadcast."""
    monkeypatch.setattr(queue_mod, "_TRANSFER_WOL_DELAY_S", 0.01)
    monkeypatch.setattr(queue_mod, "_TRANSFER_WAKE_POLL_INTERVAL_S", 0.01)
    monkeypatch.setattr(queue_mod, "_TRANSFER_WAKE_MAX_POLLS", 5)

    register_fake_media_player(hass, "media_player.mini2", platform="esphome")
    register_fake_media_player(hass, "media_player.tv_dlna", platform="dlna_dmr", state=MediaPlayerState.OFF)

    wol_calls: list[dict[str, Any]] = []

    async def _handle_wol(call: Any) -> None:
        wol_calls.append(dict(call.data))
        hass.states.async_set(
            "media_player.tv_dlna",
            MediaPlayerState.IDLE,
            {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.SEEK)},
        )

    hass.services.async_register("wake_on_lan", "send_magic_packet", _handle_wol)

    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.mini2"},
    )
    qm = entry.runtime_data.queue_manager
    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [QueueItem(kind="track", title="Jazz 1", artist="Miles", track_id=TRACK_1_ID, duration_ms=180_000)],
        auto_continue_mode=AUTO_CONTINUE_ARTIST,
        seed_artist="Miles",
        seed_genre_id="jazz",
        cascade_artist_limit=3,
    )

    await hass.services.async_call(
        DOMAIN,
        SERVICE_TRANSFER_PLAYBACK,
        {
            "target_player": "media_player.tv_dlna",
            "wake_mac": "00:11:22:33:44:55",
            "wake_broadcast": "192.168.1.255",
        },
        blocking=True,
    )
    dst_q = qm.get_queue("media_player.tv_dlna")
    assert dst_q is not None and dst_q.active is True
    assert dst_q.seed_genre_id == "jazz"
    assert dst_q.cascade_artist_limit == 3
    assert wol_calls == [
        {"mac": "00:11:22:33:44:55", "broadcast_address": "192.168.1.255", "broadcast_port": 9},
        {"mac": "00:11:22:33:44:55", "broadcast_address": "192.168.1.255", "broadcast_port": 7},
        {"mac": "00:11:22:33:44:55"},
    ]


async def test_structured_artist_title_search_and_transfer_anti_loop(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Structured artist+title ranks original above covers and falls back to artist_songs;
    transfer tool surfaces clear error reasons and blocks duplicate retries with retryable=False."""
    register_fake_media_player(hass, "media_player.mini2", platform="esphome")
    mock_apertonodo.custom_search_tracks = [
        {"id": TRACK_2_ID, "title": "Чёрный кот (Кавер)", "artist": "Кавер Бэнд", "duration_ms": 180000},
        {"id": BRAVO_IDS[0], "title": "Чёрный кот", "artist": "Браво", "duration_ms": 180000},
    ]

    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.mini2"},
    )
    qm = entry.runtime_data.queue_manager

    resp = await hass.services.async_call(
        DOMAIN,
        SERVICE_PLAY_SEARCH,
        {"artist": "Браво", "title": "Чёрный кот"},
        blocking=True,
        return_response=True,
    )
    assert resp is not None
    assert resp["artist"] == "Браво"
    assert resp["title"] == "Чёрный кот"

    # Transfer to the same player returns explicit Russian message + retryable=False on duplicate call
    # inside the same turn context, while a brand-new context (new user turn) is NOT blocked;
    # invalid source_player resolution must return clean ToolResult (never UnboundLocalError).
    await qm.async_clear("media_player.mini2")
    tr_tool = ApertonodoTransferPlaybackTool(allow_account_select=False)
    same_turn = _llm_ctx()
    r1 = await tr_tool.async_call(
        hass,
        ToolInput(tool_name="apertonodo__transfer_playback", tool_args={"target_player": "media_player.mini2"}),
        same_turn,
    )
    assert r1.error is True
    assert r1.data["retryable"] is False
    assert "нет активного воспроизведения" in r1.data["message"].lower()
    r2 = await tr_tool.async_call(
        hass,
        ToolInput(tool_name="apertonodo__transfer_playback", tool_args={"target_player": "media_player.mini2"}),
        same_turn,
    )
    assert r2.error is True
    assert r2.data["retryable"] is False
    assert r2.data["message"] == r1.data["message"]

    # Invalid source_player resolution fails cleanly without UnboundLocalError.
    r_bad_src = await tr_tool.async_call(
        hass,
        ToolInput(
            tool_name="apertonodo__transfer_playback",
            tool_args={"target_player": "media_player.mini2", "source_player": "Несуществующий плеер"},
        ),
        _llm_ctx(),
    )
    assert r_bad_src.error is True
    assert r_bad_src.data["retryable"] is False


async def test_audit_p1_regressions_structured_miss_cross_room_transfer_and_similar_error(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Astra P1 fixes:
    1. Structured artist+title miss raises instead of playing a random track by the artist.
    2. Cross-room transfer stops a competing player in the destination room.
    3. Error fetching similar artists during on-demand next preserves current queue (no false exhaustion).
    """
    monkeypatch.setattr(queue_mod, "_DLNA_SEEK_SETTLE_S", 0.0)
    monkeypatch.setattr(queue_mod, "_DLNA_SEEK_VERIFY_DELAY_S", 0.0)

    area_reg = ar.async_get(hass)
    living = area_reg.async_create("Гостиная")
    bedroom = area_reg.async_create("Спальня")

    calls = register_fake_media_player(hass, "media_player.mini2", platform="esphome")
    register_fake_media_player(hass, "media_player.tv_dlna", platform="dlna_dmr", state=MediaPlayerState.IDLE)
    register_fake_media_player(hass, "media_player.tv_bedroom", platform="cast", state=MediaPlayerState.IDLE)
    ent_reg = er.async_get(hass)
    ent_reg.async_update_entity("media_player.mini2", area_id=living.id)
    ent_reg.async_update_entity("media_player.tv_dlna", area_id=living.id)
    ent_reg.async_update_entity("media_player.tv_bedroom", area_id=bedroom.id)

    mock_apertonodo.custom_search_tracks = [
        {"id": BRAVO_IDS[0], "title": "Чёрный кот", "artist": "Браво", "duration_ms": 180000},
    ]
    mock_apertonodo.custom_artist_songs["Браво"] = [
        {"id": BRAVO_IDS[0], "title": "Чёрный кот", "artist": "Браво", "duration_ms": 180000},
    ]
    mock_apertonodo.custom_artist_responses["Браво"] = {
        "artist": {"name": "Браво"},
        "top_tracks": [{"id": BRAVO_IDS[0], "title": "Чёрный кот", "artist": "Браво", "duration_ms": 180000}],
        "similar": [{"name": "Секрет"}],
    }

    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.mini2", CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST},
    )
    qm = entry.runtime_data.queue_manager

    # 1. Existing artist + missing title MUST raise (never play Чёрный кот).
    with pytest.raises(HomeAssistantError, match="Nothing found"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_PLAY_SEARCH,
            {"artist": "Браво", "title": "Несуществующая песня 999"},
            blocking=True,
        )
    assert qm.get_queue("media_player.mini2") is None

    # 2. Cross-room transfer from bedroom (tv_bedroom) to living room (tv_dlna) stops competing mini2 in living room!
    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [QueueItem(kind="track", title="Living Song", artist="Браво", track_id=BRAVO_IDS[0], duration_ms=180_000)],
    )
    hass.states.async_set("media_player.mini2", MediaPlayerState.PLAYING, {})
    await qm.async_play_items(
        entry.entry_id,
        "media_player.tv_bedroom",
        [QueueItem(kind="track", title="Bedroom Song", artist="Other", track_id=TRACK_3_ID, duration_ms=180_000)],
    )
    calls.clear()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_TRANSFER_PLAYBACK,
        {"source_player": "media_player.tv_bedroom", "target_player": "media_player.tv_dlna"},
        blocking=True,
    )
    assert any(c["service"] == "media_stop" and c["data"]["entity_id"] == "media_player.mini2" for c in calls)
    mini_q = qm.get_queue("media_player.mini2")
    assert mini_q is not None and mini_q.active is False
    tv_q = qm.get_queue("media_player.tv_dlna")
    assert tv_q is not None and tv_q.active is True

    # 3. Similar-artist fetch failure during on-demand next preserves current queue instead of exhausting it!
    await qm.async_clear("media_player.tv_dlna")
    orig_artist_songs = entry.runtime_data.client.artist_songs

    async def _fail_similar(name: str | None = None, **kwargs: Any) -> list[dict[str, Any]]:
        if name == "Секрет":
            raise ApertonodoError("similar fetch outage")
        return await orig_artist_songs(name=name, **kwargs)

    monkeypatch.setattr(entry.runtime_data.client, "artist_songs", _fail_similar)
    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [QueueItem(kind="track", title="Чёрный кот", artist="Браво", track_id=BRAVO_IDS[0], duration_ms=180_000)],
        auto_continue_mode=AUTO_CONTINUE_ARTIST,
        seed_artist="Браво",
        cascade_artist_limit=1,
    )
    q = qm.get_queue("media_player.mini2")
    assert q is not None
    if q.mix_task is not None:
        await q.mix_task
    with pytest.raises(HomeAssistantError, match="Could not load next track"):
        await qm.async_next("media_player.mini2")
    assert q.active is True
    assert q.current_item is not None and q.current_item.track_id == BRAVO_IDS[0]


async def test_round2_structured_tokens_idle_and_dedup_cap(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 2 regressions:
    1) Structured artist+title requires whole-token match ('Кот' MUST NOT match 'Который час').
    2) find_active_area_player ignores idle players (only playing/buffering/paused).
    3) _MIX_CANDIDATE_CAP is applied AFTER deduplication so unseen track #23 is not dropped.
    """
    area_reg = ar.async_get(hass)
    living = area_reg.async_create("Гостиная")
    register_fake_media_player(hass, "media_player.mini2", platform="esphome", state=MediaPlayerState.IDLE)
    register_fake_media_player(hass, "media_player.tv_dlna", platform="dlna_dmr", state=MediaPlayerState.IDLE)
    ent_reg = er.async_get(hass)
    ent_reg.async_update_entity("media_player.mini2", area_id=living.id)
    ent_reg.async_update_entity("media_player.tv_dlna", area_id=living.id)

    mock_apertonodo.custom_search_tracks = [
        {"id": BRAVO_IDS[1], "title": "Который час", "artist": "Браво", "album": "Браво", "duration_ms": 180_000},
    ]
    mock_apertonodo.custom_artist_responses["Браво"] = {
        "artist": {"name": "Браво"},
        "top_tracks": [
            {"id": BRAVO_IDS[1], "title": "Который час", "artist": "Браво", "album": "Браво", "duration_ms": 180_000},
        ],
        "similar_artists": [],
    }

    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.mini2", CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST},
    )
    qm = entry.runtime_data.queue_manager

    # 1a. Substring trap: title="Кот" MUST NOT match "Который час"
    with pytest.raises(HomeAssistantError, match="Nothing found"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_PLAY_SEARCH,
            {"artist": "Браво", "title": "Кот"},
            blocking=True,
        )
    assert qm.get_queue("media_player.mini2") is None

    # 1b. Whole-token match with suffix still works ("Чёрный кот" matches "Черный кот (Remastered)")
    mock_apertonodo.custom_search_tracks = [
        {
            "id": BRAVO_IDS[0],
            "title": "Черный кот (Remastered)",
            "artist": "Браво",
            "album": "Браво",
            "duration_ms": 180_000,
        },
    ]
    res = await hass.services.async_call(
        DOMAIN,
        SERVICE_PLAY_SEARCH,
        {"artist": "Браво", "title": "Чёрный кот"},
        blocking=True,
        return_response=True,
    )
    assert res and res["status"] == "playing"

    # 2. find_active_area_player ignores IDLE even if queue is active, returns only playing/buffering/paused
    hass.states.async_set("media_player.mini2", MediaPlayerState.IDLE, {})
    assert qm.find_active_area_player(living.id, entry_id=entry.entry_id) is None
    hass.states.async_set("media_player.mini2", MediaPlayerState.PAUSED, {})
    assert qm.find_active_area_player(living.id, entry_id=entry.entry_id) == "media_player.mini2"

    # 3. _MIX_CANDIDATE_CAP applied AFTER dedup: 3 similar artists x 8 tracks (22 seen + 1 unseen -> NOT exhausted!)
    await qm.async_clear("media_player.mini2")
    seen_sim_ids = [f"c2222222-2222-2222-2222-22222222{i:04d}" for i in range(1, 23)]
    fresh_sim_id = "c2222222-2222-2222-2222-222222229999"
    sim_artists = ["Секрет", "Кино", "Машина времени"]
    mock_apertonodo.custom_artist_responses["Браво"] = {
        "artist": {"name": "Браво"},
        "top_tracks": [],
        "similar": [{"name": a} for a in sim_artists],
    }
    mock_apertonodo.custom_artist_songs["Секрет"] = [
        {"id": tid, "title": f"Seen S {i}", "artist": "Секрет", "album": "Секрет", "duration_ms": 180_000}
        for i, tid in enumerate(seen_sim_ids[:8], 1)
    ]
    mock_apertonodo.custom_artist_songs["Кино"] = [
        {"id": tid, "title": f"Seen K {i}", "artist": "Кино", "album": "Кино", "duration_ms": 180_000}
        for i, tid in enumerate(seen_sim_ids[8:16], 1)
    ]
    mock_apertonodo.custom_artist_songs["Машина времени"] = [
        {"id": tid, "title": f"Seen M {i}", "artist": "Машина времени", "album": "МВ", "duration_ms": 180_000}
        for i, tid in enumerate(seen_sim_ids[16:22], 1)
    ] + [
        {
            "id": fresh_sim_id,
            "title": "Brand New Track 23",
            "artist": "Машина времени",
            "album": "МВ",
            "duration_ms": 180_000,
        }
    ]
    # Deterministic order: put all 22 seen tracks BEFORE the 23rd fresh track!
    monkeypatch.setattr(queue_mod.random, "shuffle", lambda seq: None)

    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [QueueItem(kind="track", title="Чёрный кот", artist="Браво", track_id=BRAVO_IDS[0], duration_ms=180_000)],
        auto_continue_mode=AUTO_CONTINUE_ARTIST,
        seed_artist="Браво",
        cascade_artist_limit=1,
        seen_track_ids=set(seen_sim_ids),
    )
    q = qm.get_queue("media_player.mini2")
    assert q is not None
    if q.mix_task is not None:
        await q.mix_task
    nxt = await qm.async_next("media_player.mini2")
    assert nxt is not None
    assert nxt.track_id == fresh_sim_id


async def test_round2_double_cancel_stale_play_and_session_change(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 2 concurrency regressions:
    1) Double cancellation (caller AND replenish_task both cancelled) propagates CancelledError.
    2) Generation change during competing media_stop aborts BEFORE sending play_media.
    3) Session change during async_next wait reports playback_interrupted (NOT exhausted) in LLM tool.
    """
    area_reg = ar.async_get(hass)
    living = area_reg.async_create("Гостиная")
    calls = register_fake_media_player(hass, "media_player.mini2", platform="esphome", state=MediaPlayerState.IDLE)
    register_fake_media_player(hass, "media_player.tv_dlna", platform="dlna_dmr", state=MediaPlayerState.IDLE)
    ent_reg = er.async_get(hass)
    ent_reg.async_update_entity("media_player.mini2", area_id=living.id)
    ent_reg.async_update_entity("media_player.tv_dlna", area_id=living.id)

    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.mini2", CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST},
    )
    qm = entry.runtime_data.queue_manager

    # 1. Double-cancellation race in async_next
    started = asyncio.Event()
    gate = asyncio.Event()

    async def _slow_replenish(*args: Any, **kwargs: Any) -> str:
        started.set()
        await gate.wait()
        return "added"

    monkeypatch.setattr(qm, "_async_replenish_mix", _slow_replenish)
    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [QueueItem(kind="track", title="Song 1", artist="Браво", track_id=BRAVO_IDS[0], duration_ms=180_000)],
        auto_continue_mode=AUTO_CONTINUE_ARTIST,
        seed_artist="Браво",
        cascade_artist_limit=3,
    )
    q = qm.get_queue("media_player.mini2")
    assert q is not None
    await started.wait()
    next_caller = asyncio.create_task(qm.async_next("media_player.mini2"))
    await asyncio.sleep(0)
    assert q.mix_task is not None
    # Cancel BOTH replenish_task and the calling task before resuming loop!
    q.mix_task.cancel()
    next_caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await next_caller

    # 2. Session change during async_next replenish -> LLM tool reports error/playback_interrupted (NOT exhausted)
    started2 = asyncio.Event()
    gate2 = asyncio.Event()

    async def _slow_replenish_session(*args: Any, **kwargs: Any) -> str:
        started2.set()
        await gate2.wait()
        return "added"

    monkeypatch.setattr(qm, "_async_replenish_mix", _slow_replenish_session)
    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [QueueItem(kind="track", title="Song A", artist="Браво", track_id=BRAVO_IDS[0], duration_ms=180_000)],
        auto_continue_mode=AUTO_CONTINUE_ARTIST,
        seed_artist="Браво",
        cascade_artist_limit=3,
    )
    await started2.wait()
    tool = ApertonodoQueueControlTool(allow_account_select=True)
    llm_ctx = _llm_ctx()
    tool_task = asyncio.create_task(
        tool.async_call(
            hass,
            ToolInput(tool_name=tool.name, tool_args={"action": "next", "target_player": "media_player.mini2"}),
            llm_ctx,
        )
    )
    await asyncio.sleep(0)
    # Simulate another command replacing the session on mini2 while replenish is running!
    q.session_id = "brand-new-session"
    gate2.set()
    res = await tool_task
    assert res.error is True
    assert res.data["status"] == "error"
    assert "изменилось" in res.data["message"]

    # 3. Generation change DURING _async_stop_competing_in_area -> stale play_media MUST NOT be sent!
    monkeypatch.undo()
    await qm.async_clear("media_player.mini2")
    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [QueueItem(kind="track", title="Mini Song", artist="Браво", track_id=BRAVO_IDS[0], duration_ms=180_000)],
    )
    hass.states.async_set("media_player.mini2", MediaPlayerState.PLAYING, {})

    orig_stop_competing = qm._async_stop_competing_in_area

    async def _bump_gen_during_stop(area_id: str, **kwargs: Any) -> None:
        await orig_stop_competing(area_id, **kwargs)
        tv_q = qm.get_queue("media_player.tv_dlna")
        assert tv_q is not None
        tv_q.generation += 1  # Simulate newer command superseding this play during media_stop!

    monkeypatch.setattr(qm, "_async_stop_competing_in_area", _bump_gen_during_stop)
    calls.clear()
    with pytest.raises(HomeAssistantError, match="Playback interrupted"):
        await qm.async_play_items(
            entry.entry_id,
            "media_player.tv_dlna",
            [QueueItem(kind="track", title="TV Song", artist="Браво", track_id=BRAVO_IDS[1], duration_ms=180_000)],
        )
    assert any(c["service"] == "media_stop" and c["data"]["entity_id"] == "media_player.mini2" for c in calls)
    assert not any(c["service"] == "play_media" and c["data"]["entity_id"] == "media_player.tv_dlna" for c in calls)


async def test_round3_competitor_gen_short_tokens_transfer_rank_and_enqueue_status(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 3 regressions:
    1) Competitor generation change during media_stop aborts BEFORE target play_media is sent.
    2) Structured search preserves 1-char tokens ('Я и ты' rejects 'Ты и он', accepts 'Я и ты (Remastered)').
    3) Queue entry_id+session_id switch during async_next wait reports playback_interrupted (NOT exhausted).
    4) Transfer without source_player picks remote PLAYING over local IDLE.
    5) play_search / play_artist return status='queued' when enqueue is 'add' or 'next'.
    """
    monkeypatch.setattr(queue_mod, "_DLNA_SEEK_SETTLE_S", 0.0)
    monkeypatch.setattr(queue_mod, "_DLNA_SEEK_VERIFY_DELAY_S", 0.0)

    area_reg = ar.async_get(hass)
    living = area_reg.async_create("Гостиная")
    bedroom = area_reg.async_create("Спальня")
    calls = register_fake_media_player(hass, "media_player.mini2", platform="esphome", state=MediaPlayerState.IDLE)
    register_fake_media_player(hass, "media_player.tv_dlna", platform="dlna_dmr", state=MediaPlayerState.IDLE)
    register_fake_media_player(hass, "media_player.tv_bedroom", platform="cast", state=MediaPlayerState.IDLE)
    ent_reg = er.async_get(hass)
    ent_reg.async_update_entity("media_player.mini2", area_id=living.id)
    ent_reg.async_update_entity("media_player.tv_dlna", area_id=living.id)
    ent_reg.async_update_entity("media_player.tv_bedroom", area_id=bedroom.id)

    mock_apertonodo.custom_search_tracks = [
        {"id": BRAVO_IDS[1], "title": "Ты и он", "artist": "Браво", "album": "Браво", "duration_ms": 180_000},
    ]
    mock_apertonodo.custom_artist_songs["Браво"] = [
        {"id": BRAVO_IDS[1], "title": "Ты и он", "artist": "Браво", "album": "Браво", "duration_ms": 180_000},
    ]
    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.mini2", CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST},
    )
    qm = entry.runtime_data.queue_manager

    # 1. Short 1-char & ordered tokens: 'Я и ты' MUST reject 'Ты и он' AND 'Ты и я', MUST accept 'Я и ты (Remastered)'
    mock_apertonodo.custom_search_tracks = [
        {"id": BRAVO_IDS[1], "title": "Ты и он", "artist": "Браво", "album": "Браво", "duration_ms": 180_000},
        {"id": BRAVO_IDS[2], "title": "Ты и я", "artist": "Браво", "album": "Браво", "duration_ms": 180_000},
    ]
    mock_apertonodo.custom_artist_songs["Браво"] = list(mock_apertonodo.custom_search_tracks)
    with pytest.raises(HomeAssistantError, match="Nothing found"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_PLAY_SEARCH,
            {"artist": "Браво", "title": "Я и ты"},
            blocking=True,
        )
    mock_apertonodo.custom_search_tracks = [
        {
            "id": BRAVO_IDS[0],
            "title": "Я и ты (Remastered)",
            "artist": "Браво",
            "album": "Браво",
            "duration_ms": 180_000,
        },
    ]
    res_play = await hass.services.async_call(
        DOMAIN,
        SERVICE_PLAY_SEARCH,
        {"artist": "Браво", "title": "Я и ты"},
        blocking=True,
        return_response=True,
    )
    assert res_play and res_play["status"] == "playing"

    # 2. Enqueue 'add'/'next' returns status='queued' for both play_search and play_artist
    res_q1 = await hass.services.async_call(
        DOMAIN,
        SERVICE_PLAY_SEARCH,
        {"artist": "Браво", "title": "Я и ты", "enqueue": "add"},
        blocking=True,
        return_response=True,
    )
    assert res_q1 and res_q1["status"] == "queued"
    res_q2 = await hass.services.async_call(
        DOMAIN,
        "play_artist",
        {"query": "Браво", "enqueue": "next"},
        blocking=True,
        return_response=True,
    )
    assert res_q2 and res_q2["status"] == "queued"

    # 3. Competitor generation change DURING media_stop -> aborts BEFORE target play_media!
    hass.states.async_set("media_player.mini2", MediaPlayerState.PLAYING, {})
    mini_q = qm.get_queue("media_player.mini2")
    assert mini_q is not None
    bump_once = {"done": False}

    async def _bump_competitor_stop(call: Any) -> None:
        calls.append({"service": "media_stop", "data": dict(call.data)})
        if not bump_once["done"] and call.data.get("entity_id") == "media_player.mini2":
            bump_once["done"] = True
            mini_q.generation += 1  # Competitor transitioned to a new active track during stop!

    hass.services.async_register("media_player", "media_stop", _bump_competitor_stop)
    calls.clear()
    with pytest.raises(HomeAssistantError, match="changed playback during stop"):
        await qm.async_play_items(
            entry.entry_id,
            "media_player.tv_dlna",
            [QueueItem(kind="track", title="TV Song", artist="Браво", track_id=BRAVO_IDS[2], duration_ms=180_000)],
        )
    assert not any(c["service"] == "play_media" and c["data"]["entity_id"] == "media_player.tv_dlna" for c in calls)

    # 4. Queue switches to ANOTHER entry_id + session_id during async_next wait -> playback_interrupted (NOT exhausted)
    await qm.async_clear("media_player.mini2")
    started = asyncio.Event()
    gate = asyncio.Event()

    async def _slow_replenish(*args: Any, **kwargs: Any) -> str:
        started.set()
        await gate.wait()
        return "added"

    monkeypatch.setattr(qm, "_async_replenish_mix", _slow_replenish)
    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [QueueItem(kind="track", title="Song A", artist="Браво", track_id=BRAVO_IDS[0], duration_ms=180_000)],
        auto_continue_mode=AUTO_CONTINUE_ARTIST,
        seed_artist="Браво",
        cascade_artist_limit=3,
    )
    q = qm.get_queue("media_player.mini2")
    assert q is not None
    await started.wait()
    tool = ApertonodoQueueControlTool(allow_account_select=True)
    tool_task = asyncio.create_task(
        tool.async_call(
            hass,
            ToolInput(tool_name=tool.name, tool_args={"action": "next", "target_player": "media_player.mini2"}),
            _llm_ctx(),
        )
    )
    await asyncio.sleep(0)
    q.entry_id = "other-account-entry-id"
    q.session_id = "other-account-session"
    gate.set()
    res_next = await tool_task
    assert res_next.error is True
    assert res_next.data["status"] == "error"
    assert "изменилось" in res_next.data["message"]
    assert "other-account" not in res_next.data["message"]

    # 5. Transfer without source_player prefers remote PLAYING over local IDLE
    monkeypatch.undo()
    monkeypatch.setattr(queue_mod, "_DLNA_SEEK_SETTLE_S", 0.0)
    monkeypatch.setattr(queue_mod, "_DLNA_SEEK_VERIFY_DELAY_S", 0.0)
    q.entry_id = entry.entry_id
    await qm.async_clear("media_player.mini2")
    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [QueueItem(kind="track", title="Local Idle Song", artist="Браво", track_id=BRAVO_IDS[0], duration_ms=180_000)],
    )
    hass.states.async_set("media_player.mini2", MediaPlayerState.IDLE, {})
    await qm.async_play_items(
        entry.entry_id,
        "media_player.tv_bedroom",
        [QueueItem(kind="track", title="Remote Active Song", artist="Кино", track_id=TRACK_3_ID, duration_ms=180_000)],
    )
    hass.states.async_set("media_player.tv_bedroom", MediaPlayerState.PLAYING, {})
    await hass.services.async_call(
        DOMAIN,
        SERVICE_TRANSFER_PLAYBACK,
        {"target_player": "media_player.tv_dlna"},
        blocking=True,
    )
    tv_q = qm.get_queue("media_player.tv_dlna")
    assert tv_q is not None and tv_q.current_item is not None
    assert tv_q.current_item.track_id == TRACK_3_ID


async def test_v058_tv_start_stops_unmanaged_esphome_radio_without_touching_normal_tv(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Starting Apertonodo music on living room TV stops unmanaged ESPHome radio on Mini 2,
    while starting music on Mini 2 NEVER stops normal Android TV watching in the same room.
    """
    area_reg = ar.async_get(hass)
    ent_reg = er.async_get(hass)
    living = area_reg.async_create("Гостиная")

    mini_calls = register_fake_media_player(
        hass, "media_player.mini2", platform="esphome", state=MediaPlayerState.PLAYING
    )
    tv_dlna_calls = register_fake_media_player(
        hass, "media_player.tv_dlna", platform="dlna_dmr", state=MediaPlayerState.IDLE
    )
    tv_atv_calls = register_fake_media_player(
        hass, "media_player.tv_gostinaia", platform="androidtv_remote", state=MediaPlayerState.PLAYING
    )
    for eid in ("media_player.mini2", "media_player.tv_dlna", "media_player.tv_gostinaia"):
        ent_reg.async_update_entity(eid, area_id=living.id)

    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.mini2", CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST},
    )
    qm = entry.runtime_data.queue_manager

    # 1. Mini 2 is playing unmanaged Retro FM (no Apertonodo queue). Starting Kino on TV MUST stop Mini 2!
    mini_calls.clear()
    tv_dlna_calls.clear()
    await qm.async_play_items(
        entry.entry_id,
        "media_player.tv_dlna",
        [QueueItem(kind="track", title="Группа крови", artist="Кино", track_id=TRACK_3_ID, duration_ms=284_000)],
        stop_competing_in_area=True,
    )
    assert any(c["service"] == "media_stop" and c["data"]["entity_id"] == "media_player.mini2" for c in mini_calls)
    assert any(c["service"] == "play_media" and c["data"]["entity_id"] == "media_player.tv_dlna" for c in tv_dlna_calls)

    # 2. Normal TV watching on androidtv_remote MUST NOT be stopped when Apertonodo starts on Mini 2!
    await qm.async_clear("media_player.tv_dlna")
    hass.states.async_set("media_player.tv_dlna", MediaPlayerState.IDLE, {})
    hass.states.async_set("media_player.tv_gostinaia", MediaPlayerState.PLAYING, {})
    tv_atv_calls.clear()
    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [QueueItem(kind="track", title="Чёрный кот", artist="Браво", track_id=BRAVO_IDS[0], duration_ms=180_000)],
        stop_competing_in_area=True,
    )
    assert not any(
        c["service"] == "media_stop" and c["data"]["entity_id"] == "media_player.tv_gostinaia"
        for c in tv_atv_calls
    )



