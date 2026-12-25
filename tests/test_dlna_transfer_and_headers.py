"""Regression tests for DLNA transfer race, near-EOF transfer, DLNA headers, and LLM single-play rule."""

from __future__ import annotations

import asyncio
from datetime import timedelta

from aiohttp.test_utils import TestClient, TestServer
from homeassistant.components.http.auth import async_sign_path
from homeassistant.components.media_player import (
    ATTR_MEDIA_CONTENT_ID,
    SERVICE_PLAY_MEDIA,
    MediaPlayerState,
)
from homeassistant.components.media_player import (
    DOMAIN as MEDIA_PLAYER_DOMAIN,
)
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.data_entry_flow import FlowResultType

from custom_components.apertonodo.const import (
    AUTH_MODE_BEARER,
    CONF_AUTH_MODE,
    CONF_BASE_URL,
    CONF_DEVICE_NAME,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
    DOMAIN,
    PROXY_STREAM_PATH_PREFIX,
)
from custom_components.apertonodo.llm import _build_static_prompt
from custom_components.apertonodo.queue import QueueItem

from .conftest import (
    ALBUM_1_ID,
    TRACK_1_ID,
    TRACK_2_ID,
    MockApertonodoServer,
    register_fake_media_player,
)


async def _setup_entry(hass: HomeAssistant, mock_apertonodo: MockApertonodoServer):
    res = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    res = await hass.config_entries.flow.async_configure(
        res["flow_id"],
        {
            CONF_BASE_URL: mock_apertonodo.base_url,
            CONF_AUTH_MODE: AUTH_MODE_BEARER,
            CONF_VERIFY_SSL: True,
        },
    )
    res = await hass.config_entries.flow.async_configure(
        res["flow_id"],
        {CONF_USERNAME: "alice", "password": "secret123", CONF_DEVICE_NAME: "HA"},
    )
    assert res["type"] is FlowResultType.CREATE_ENTRY
    return res["result"]


async def test_dlna_stale_content_id_during_play_media_does_not_cancel_transfer(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Reproduce 11:21:47: DLNA emits PLAYING with old track URL during SERVICE_PLAY_MEDIA."""
    register_fake_media_player(hass, "media_player.mini2", platform="esphome")
    register_fake_media_player(hass, "media_player.googletv_dlna", platform="dlna_dmr")
    entry = await _setup_entry(hass, mock_apertonodo)
    qm = entry.runtime_data.queue_manager

    # Seed TV with a stale cached previous Apertonodo stream URL (like Louis Armstrong from 11:17).
    stale_url = "http://192.0.2.10/api/apertonodo/stream/OLD_GRANT_FROM_1117"
    hass.states.async_set(
        "media_player.googletv_dlna",
        MediaPlayerState.IDLE,
        {ATTR_MEDIA_CONTENT_ID: stale_url, "media_title": "A Kiss to Build a Dream On"},
    )

    # Start track on Mini 2 first.
    items = [
        QueueItem(kind="track", title="The Hatters", artist="The Hatters", track_id=TRACK_1_ID, duration_ms=127_555),
    ]
    await qm.async_play_items(entry.entry_id, "media_player.mini2", items)
    hass.states.async_set("media_player.mini2", MediaPlayerState.PLAYING, {})
    await hass.async_block_till_done()

    # Intercept SERVICE_PLAY_MEDIA on DLNA target to simulate TCL TV emitting PLAYING
    # with the stale media_content_id BEFORE play_media returns.
    captured_urls: list[str] = []
    stop_calls: list[str] = []

    async def _dlna_play(call: ServiceCall) -> None:
        eid = call.data.get("entity_id")
        if eid == "media_player.googletv_dlna":
            captured_urls.append(str(call.data.get(ATTR_MEDIA_CONTENT_ID, "")))
            # Fire stale PLAYING event mid-call (exact 11:21:47 race).
            hass.states.async_set(
                "media_player.googletv_dlna",
                MediaPlayerState.PLAYING,
                {ATTR_MEDIA_CONTENT_ID: stale_url, "media_title": "A Kiss to Build a Dream On"},
            )
            await asyncio.sleep(0.05)

    async def _media_stop(call: ServiceCall) -> None:
        stop_calls.append(str(call.data.get("entity_id", "")))

    hass.services.async_register(MEDIA_PLAYER_DOMAIN, SERVICE_PLAY_MEDIA, _dlna_play)
    hass.services.async_register(MEDIA_PLAYER_DOMAIN, "media_stop", _media_stop)

    # Transfer MUST succeed (no HomeAssistantError("Playback cancelled")!).
    transferred = await qm.async_transfer_queue(
        "media_player.googletv_dlna",
        source_entity_id="media_player.mini2",
    )
    assert transferred.track_id == TRACK_1_ID
    assert len(captured_urls) == 1
    assert "media_player.mini2" in stop_calls

    # Grant on TV queue MUST still be active and NOT revoked!
    tv_q = qm.get_queue("media_player.googletv_dlna")
    assert tv_q is not None
    assert tv_q.active is True
    assert tv_q.current_grant_id is not None
    assert entry.runtime_data.proxy_store.get_valid(tv_q.current_grant_id, expected_kinds=("stream",)) is not None

    # Another stale Apertonodo URL right after play_media returns (before seen_playing) is still ignored.
    hass.states.async_set(
        "media_player.googletv_dlna",
        MediaPlayerState.PLAYING,
        {ATTR_MEDIA_CONTENT_ID: "http://192.0.2.10/api/apertonodo/stream/OTHER_STALE"},
    )
    await hass.async_block_till_done()
    assert tv_q.active is True

    # Genuine external content (e.g. YouTube) MUST still release ownership immediately!
    hass.states.async_set(
        "media_player.googletv_dlna",
        MediaPlayerState.PLAYING,
        {ATTR_MEDIA_CONTENT_ID: "https://youtube.com/watch?v=external"},
    )
    await hass.async_block_till_done()
    assert tv_q.active is False


async def test_near_eof_transfer_advances_or_restarts_cleanly(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Reproduce 11:17:36: transferring at 183s/185s advances to next track or restarts at 0."""
    register_fake_media_player(hass, "media_player.mini2", platform="esphome")
    register_fake_media_player(hass, "media_player.googletv_dlna", platform="dlna_dmr")
    entry = await _setup_entry(hass, mock_apertonodo)
    qm = entry.runtime_data.queue_manager

    # Case 1: 2 tracks in queue, source at 183s of 185s -> transfers directly to track 2 at pos 0.
    two_items = [
        QueueItem(kind="track", title="Track 1", track_id=TRACK_1_ID, duration_ms=185_000),
        QueueItem(kind="track", title="Track 2", track_id=TRACK_2_ID, duration_ms=200_000),
    ]
    await qm.async_play_items(entry.entry_id, "media_player.mini2", two_items)
    src_q = qm.get_queue("media_player.mini2")
    assert src_q is not None
    src_q.seen_playing = True
    src_q.position_anchor_ms = 183_000
    src_q.accumulated_play_ms = 0
    hass.states.async_set("media_player.mini2", MediaPlayerState.PLAYING, {})

    transferred = await qm.async_transfer_queue(
        "media_player.googletv_dlna",
        source_entity_id="media_player.mini2",
    )
    assert transferred.track_id == TRACK_2_ID
    assert transferred.resume_position_ms == 0

    await qm.async_clear("media_player.googletv_dlna")

    # Case 2: Single track in queue at 183s of 185s -> restarts cleanly at 0 (no EOF seek!).
    one_item = [
        QueueItem(kind="track", title="Solo Track", track_id=TRACK_1_ID, duration_ms=185_000),
    ]
    await qm.async_play_items(entry.entry_id, "media_player.mini2", one_item)
    src_q2 = qm.get_queue("media_player.mini2")
    assert src_q2 is not None
    src_q2.seen_playing = True
    src_q2.position_anchor_ms = 183_000
    src_q2.accumulated_play_ms = 0
    hass.states.async_set("media_player.mini2", MediaPlayerState.PLAYING, {})

    transferred2 = await qm.async_transfer_queue(
        "media_player.googletv_dlna",
        source_entity_id="media_player.mini2",
    )
    assert transferred2.track_id == TRACK_1_ID
    assert transferred2.resume_position_ms == 0


async def test_proxy_emits_dlna_streaming_headers_on_head_and_get(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Proxy responses must include DLNA streaming and OP flags for DLNA DMR renderers."""
    register_fake_media_player(hass, "media_player.googletv_dlna", platform="dlna_dmr")
    entry = await _setup_entry(hass, mock_apertonodo)
    qm = entry.runtime_data.queue_manager

    await qm.async_play_items(
        entry.entry_id,
        "media_player.googletv_dlna",
        [QueueItem(kind="track", title="FLAC Track", track_id=TRACK_1_ID, artwork_path=f"/v1/covers/{ALBUM_1_ID}")],
    )
    q = qm.get_queue("media_player.googletv_dlna")
    assert q is not None and q.current_grant_id is not None

    signed = async_sign_path(
        hass,
        f"{PROXY_STREAM_PATH_PREFIX}{q.current_grant_id}",
        timedelta(minutes=5),
    )
    async with TestClient(TestServer(hass.http.app)) as client:
        for method in ("HEAD", "GET"):
            resp = await client.request(method, signed)
            assert resp.status == 200
            assert resp.headers.get("transferMode.dlna.org") == "Streaming"
            cf = resp.headers.get("contentFeatures.dlna.org", "")
            assert "DLNA.ORG_OP=" in cf
            assert "DLNA.ORG_FLAGS=01700000000000000000000000000000" in cf


def test_llm_prompt_forbids_repeated_play_music_loop() -> None:
    """Both RU and EN static prompts must instruct the LLM not to call play_music repeatedly in a turn."""
    ru = _build_static_prompt("ru", allow_account_select=False)
    en = _build_static_prompt("en", allow_account_select=False)
    assert "НЕ БОЛЕЕ ОДНОГО РАЗА" in ru
    assert "AT MOST ONCE" in en
