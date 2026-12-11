"""Honest deterministic concurrency, race condition, device ownership, history, and progress tests."""

from __future__ import annotations

import asyncio
import logging

import pytest
from homeassistant.components.media_player import (
    ATTR_MEDIA_CONTENT_ID,
    ATTR_MEDIA_POSITION,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import ATTR_SUPPORTED_FEATURES
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr

from custom_components.apertonodo.const import (
    AUTH_MODE_BEARER,
    CONF_AUTH_MODE,
    CONF_BASE_URL,
    CONF_DEVICE_NAME,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
    DOMAIN,
)
from custom_components.apertonodo.queue import QueueItem

from .conftest import (
    ALBUM_1_ID,
    BOOK_1_ID,
    TRACK_1_ID,
    TRACK_2_ID,
    TRACK_3_ID,
    TRACK_BAD_ID,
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


async def test_real_clear_off_and_reload_during_blocked_resolve_prevent_play_media(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Real async_clear(), real OFF event, and real reload during slow resolve must ALL block play_media."""
    calls = register_fake_media_player(hass, "media_player.demo_tv", platform="cast")
    entry = await _setup_entry(hass, mock_apertonodo)
    qm = entry.runtime_data.queue_manager

    mock_apertonodo.playback_delay = 0.4
    items = [QueueItem(kind="track", title="Duality", artist="Slipknot", track_id=TRACK_1_ID)]

    # 1. Real async_clear() called while resolve is blocked in network I/O
    play_task = asyncio.create_task(qm.async_play_items(entry.entry_id, "media_player.demo_tv", items))
    await asyncio.sleep(0.05)
    await qm.async_clear("media_player.demo_tv")
    with pytest.raises(HomeAssistantError):
        await play_task
    assert calls == []

    # 2. Real player OFF state transition during blocked resolve
    play_task2 = asyncio.create_task(qm.async_play_items(entry.entry_id, "media_player.demo_tv", items))
    await asyncio.sleep(0.05)
    hass.states.async_set("media_player.demo_tv", MediaPlayerState.OFF, {})
    with pytest.raises(HomeAssistantError):
        await play_task2
    assert calls == []

    # 3. Real entry reload during blocked resolve -> 0 play_media and 0 surviving grants!
    hass.states.async_set("media_player.demo_tv", MediaPlayerState.IDLE, {})
    play_task3 = asyncio.create_task(qm.async_play_items(entry.entry_id, "media_player.demo_tv", items))
    await asyncio.sleep(0.05)
    assert await hass.config_entries.async_reload(entry.entry_id)
    with pytest.raises(HomeAssistantError):
        await play_task3
    assert calls == []
    assert entry.runtime_data.proxy_store._grants == {}


async def test_next_cancels_pending_seek_and_foreign_content_blocks_seek(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Advancing via async_next BEFORE seek runs cancels the stale seek; foreign content never receives seek."""
    calls = register_fake_media_player(hass, "media_player.demo_tv", platform="cast")
    entry = await _setup_entry(hass, mock_apertonodo)
    qm = entry.runtime_data.queue_manager

    chapters = [
        QueueItem(
            kind="book_part",
            title="Dune — Part 1",
            book_id=BOOK_1_ID,
            book_part=1,
            book_total_parts=2,
            resume_position_ms=120_000,
        ),
        QueueItem(
            kind="book_part",
            title="Dune — Part 2",
            book_id=BOOK_1_ID,
            book_part=2,
            book_total_parts=2,
            resume_position_ms=0,
        ),
    ]
    await qm.async_play_items(entry.entry_id, "media_player.demo_tv", chapters)
    # Chapter 1 has NOT entered PLAYING yet -> seek_task is pending!
    # Immediately call async_next() -> chapter 1 seek MUST be cancelled!
    await qm.async_next("media_player.demo_tv")
    url2 = [c for c in calls if c["service"] == "play_media"][-1]["data"][ATTR_MEDIA_CONTENT_ID]

    hass.states.async_set(
        "media_player.demo_tv",
        MediaPlayerState.PLAYING,
        {
            ATTR_MEDIA_CONTENT_ID: url2,
            ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.SEEK),
        },
    )
    await asyncio.sleep(0.05)
    assert not any(c["service"] == "media_seek" for c in calls)

    # Also prove that foreign content (YouTube) arriving while seek is pending NEVER receives media_seek!
    calls.clear()
    await qm.async_play_items(entry.entry_id, "media_player.demo_tv", chapters)
    hass.states.async_set(
        "media_player.demo_tv",
        MediaPlayerState.PLAYING,
        {
            ATTR_MEDIA_CONTENT_ID: "https://youtube.com/watch?v=foreign_video",
            ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.SEEK),
        },
    )
    await asyncio.sleep(0.05)
    assert not any(c["service"] == "media_seek" for c in calls)
    assert qm.active_queue_count() == 0


async def test_shared_physical_device_sibling_switch_releases_ownership(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """demo_tv and demo_tv_remote on the same device_id share ownership; YouTube on demo_tv_remote releases demo_tv."""
    dev_reg = dr.async_get(hass)
    entry = await _setup_entry(hass, mock_apertonodo)
    tv_device = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={("test_tv", "demo_tv_hw")},
        name="Demo TV Hardware",
    )
    calls = register_fake_media_player(hass, "media_player.demo_tv", platform="cast", device_id=tv_device.id)
    register_fake_media_player(hass, "media_player.demo_tv_remote", platform="androidtv_remote", device_id=tv_device.id)
    qm = entry.runtime_data.queue_manager

    items = [
        QueueItem(kind="track", title="T1", artist="A", track_id=TRACK_1_ID, duration_ms=100_000),
        QueueItem(kind="track", title="T2", artist="A", track_id=TRACK_2_ID, duration_ms=100_000),
    ]
    await qm.async_play_items(entry.entry_id, "media_player.demo_tv", items)
    url1 = calls[0]["data"][ATTR_MEDIA_CONTENT_ID]
    hass.states.async_set("media_player.demo_tv", MediaPlayerState.PLAYING, {ATTR_MEDIA_CONTENT_ID: url1})
    await asyncio.sleep(0.05)

    # Sibling entity demo_tv_remote switches to YouTube -> MUST release queue immediately!
    hass.states.async_set(
        "media_player.demo_tv_remote",
        MediaPlayerState.PLAYING,
        {ATTR_MEDIA_CONTENT_ID: "https://youtube.com/watch?v=abc"},
    )
    await asyncio.sleep(0.05)
    assert qm.active_queue_count() == 0

    # Subsequent IDLE on demo_tv MUST NOT trigger Track 2!
    hass.states.async_set("media_player.demo_tv", MediaPlayerState.IDLE, {ATTR_MEDIA_CONTENT_ID: url1})
    await asyncio.sleep(0.05)
    assert len(calls) == 1


async def test_ambiguous_idle_and_premature_stop_never_auto_advance_or_finish_book(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Ambiguous IDLE (no content ID) and early manual Stop MUST release without auto-advance or finished=True."""
    calls = register_fake_media_player(hass, "media_player.demo_tv", platform="cast")
    entry = await _setup_entry(hass, mock_apertonodo)
    qm = entry.runtime_data.queue_manager

    # 1. Ambiguous IDLE (no media_content_id) on Cast -> MUST NOT advance to track 2
    items = [
        QueueItem(kind="track", title="T1", artist="A", track_id=TRACK_1_ID, duration_ms=100_000),
        QueueItem(kind="track", title="T2", artist="A", track_id=TRACK_2_ID, duration_ms=100_000),
    ]
    await qm.async_play_items(entry.entry_id, "media_player.demo_tv", items)
    url1 = calls[-1]["data"][ATTR_MEDIA_CONTENT_ID]
    hass.states.async_set(
        "media_player.demo_tv",
        MediaPlayerState.PLAYING,
        {ATTR_MEDIA_CONTENT_ID: url1, ATTR_MEDIA_POSITION: 99},
    )
    await asyncio.sleep(0.05)
    hass.states.async_set("media_player.demo_tv", MediaPlayerState.IDLE, {})  # Missing content_id!
    await asyncio.sleep(0.05)
    assert len(calls) == 1
    assert qm.active_queue_count() == 0

    # 2. Early manual Stop at 20s of a 200s final chapter -> MUST NOT mark book finished=True!
    last_chap = [
        QueueItem(
            kind="book_part",
            title="Dune — Final",
            duration_ms=200_000,
            book_id=BOOK_1_ID,
            book_part=3,
            book_total_parts=3,
        )
    ]
    await qm.async_play_items(entry.entry_id, "media_player.demo_tv", last_chap)
    url_b = calls[-1]["data"][ATTR_MEDIA_CONTENT_ID]
    hass.states.async_set(
        "media_player.demo_tv",
        MediaPlayerState.PLAYING,
        {ATTR_MEDIA_CONTENT_ID: url_b, ATTR_MEDIA_POSITION: 20},
    )
    await asyncio.sleep(0.05)
    hass.states.async_set(
        "media_player.demo_tv",
        MediaPlayerState.IDLE,
        {ATTR_MEDIA_CONTENT_ID: url_b, ATTR_MEDIA_POSITION: 20},
    )
    await asyncio.sleep(0.05)
    assert mock_apertonodo.book_position_posts
    assert mock_apertonodo.book_position_posts[-1]["items"][0]["finished"] is False

    # 3. Unknown duration (duration_ms=0, as created by services.py) after 1s -> MUST save position with finished=False!
    mock_apertonodo.book_position_posts.clear()
    unknown_dur_last_chap = [
        QueueItem(
            kind="book_part",
            title="Dune — Final (no duration)",
            duration_ms=0,
            book_id=BOOK_1_ID,
            book_part=3,
            book_total_parts=3,
        )
    ]
    await qm.async_play_items(entry.entry_id, "media_player.demo_tv", unknown_dur_last_chap)
    url_u = calls[-1]["data"][ATTR_MEDIA_CONTENT_ID]
    hass.states.async_set(
        "media_player.demo_tv",
        MediaPlayerState.PLAYING,
        {ATTR_MEDIA_CONTENT_ID: url_u, ATTR_MEDIA_POSITION: 1},
    )
    await asyncio.sleep(0.05)
    hass.states.async_set(
        "media_player.demo_tv",
        MediaPlayerState.IDLE,
        {ATTR_MEDIA_CONTENT_ID: url_u, ATTR_MEDIA_POSITION: 1},
    )
    await asyncio.sleep(0.05)
    assert mock_apertonodo.book_position_posts
    saved = mock_apertonodo.book_position_posts[-1]["items"][0]
    assert saved["finished"] is False
    assert saved["position_ms"] >= 1000

    # 4. Short final chapter (4s from player state, position 0s) -> MUST NOT be marked finished=True!
    mock_apertonodo.book_position_posts.clear()
    await qm.async_play_items(entry.entry_id, "media_player.demo_tv", unknown_dur_last_chap)
    url_s = calls[-1]["data"][ATTR_MEDIA_CONTENT_ID]
    hass.states.async_set(
        "media_player.demo_tv",
        MediaPlayerState.PLAYING,
        {ATTR_MEDIA_CONTENT_ID: url_s, ATTR_MEDIA_POSITION: 0, "media_duration": 4},
    )
    await asyncio.sleep(0.05)
    hass.states.async_set(
        "media_player.demo_tv",
        MediaPlayerState.IDLE,
        {ATTR_MEDIA_CONTENT_ID: url_s, ATTR_MEDIA_POSITION: 0, "media_duration": 4},
    )
    await asyncio.sleep(0.05)
    assert mock_apertonodo.book_position_posts
    assert mock_apertonodo.book_position_posts[-1]["items"][0]["finished"] is False


async def test_unload_entry_a_preserves_state_listener_for_entry_b(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Unloading entry A while entry B takes over the same physical TV must NOT remove B's state listener."""
    register_fake_media_player(hass, "media_player.demo_tv", platform="cast")
    e_a = await _setup_entry(hass, mock_apertonodo)

    res_b = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    res_b = await hass.config_entries.flow.async_configure(
        res_b["flow_id"],
        {CONF_BASE_URL: mock_apertonodo.base_url, CONF_AUTH_MODE: AUTH_MODE_BEARER, CONF_VERIFY_SSL: True},
    )
    res_b = await hass.config_entries.flow.async_configure(
        res_b["flow_id"],
        {CONF_USERNAME: "bob", "password": "secret456", CONF_DEVICE_NAME: "HA"},
    )
    e_b = res_b["result"]
    qm = e_a.runtime_data.queue_manager

    # Entry A starts a slow resolve; while A releases, Entry B starts playing on the same TV
    mock_apertonodo.playback_delay = 0.2
    task_a = asyncio.create_task(
        qm.async_play_items(
            e_a.entry_id,
            "media_player.demo_tv",
            [QueueItem(kind="track", title="A1", track_id=TRACK_1_ID)],
        )
    )
    await asyncio.sleep(0.05)
    unload_task = asyncio.create_task(hass.config_entries.async_unload(e_a.entry_id))
    await asyncio.sleep(0.02)
    mock_apertonodo.playback_delay = 0.0
    await qm.async_play_items(
        e_b.entry_id,
        "media_player.demo_tv",
        [QueueItem(kind="track", title="B1", track_id=TRACK_2_ID)],
    )
    with pytest.raises(HomeAssistantError):
        await task_a
    assert await unload_task

    # Entry B's queue MUST still be active AND still receive OFF events!
    assert qm.active_queue_count(e_b.entry_id) == 1
    hass.states.async_set("media_player.demo_tv", MediaPlayerState.OFF, {})
    await asyncio.sleep(0.05)
    assert qm.active_queue_count(e_b.entry_id) == 0


async def test_auto_advance_on_cast_natural_end_vs_unverified_platform(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Cast auto-advances on confirmed natural end; unverified platform releases cleanly."""
    calls = register_fake_media_player(hass, "media_player.demo_tv", platform="cast")
    register_fake_media_player(hass, "media_player.mystery_box", platform="unknown_vendor")
    entry = await _setup_entry(hass, mock_apertonodo)
    qm = entry.runtime_data.queue_manager

    items = [
        QueueItem(kind="track", title="T1", artist="A", track_id=TRACK_1_ID, duration_ms=100_000),
        QueueItem(kind="track", title="T2", artist="A", track_id=TRACK_2_ID, duration_ms=100_000),
    ]

    # 1. Cast reaches natural end (99s of 100s) -> advances to Track 2
    await qm.async_play_items(entry.entry_id, "media_player.demo_tv", items)
    url1 = calls[-1]["data"][ATTR_MEDIA_CONTENT_ID]
    hass.states.async_set(
        "media_player.demo_tv",
        MediaPlayerState.PLAYING,
        {ATTR_MEDIA_CONTENT_ID: url1, ATTR_MEDIA_POSITION: 99},
    )
    await asyncio.sleep(0.05)
    hass.states.async_set(
        "media_player.demo_tv",
        MediaPlayerState.IDLE,
        {ATTR_MEDIA_CONTENT_ID: url1, ATTR_MEDIA_POSITION: 100},
    )
    await asyncio.sleep(0.1)
    assert len([c for c in calls if c["data"].get("entity_id") == "media_player.demo_tv"]) == 2

    # 2. Unverified platform -> does NOT auto-advance even at natural end
    await qm.async_play_items(entry.entry_id, "media_player.mystery_box", items)
    url_m = calls[-1]["data"][ATTR_MEDIA_CONTENT_ID]
    hass.states.async_set(
        "media_player.mystery_box",
        MediaPlayerState.PLAYING,
        {ATTR_MEDIA_CONTENT_ID: url_m, ATTR_MEDIA_POSITION: 99},
    )
    await asyncio.sleep(0.05)
    hass.states.async_set(
        "media_player.mystery_box",
        MediaPlayerState.IDLE,
        {ATTR_MEDIA_CONTENT_ID: url_m, ATTR_MEDIA_POSITION: 100},
    )
    await asyncio.sleep(0.1)
    assert len([c for c in calls if c["data"].get("entity_id") == "media_player.mystery_box"]) == 1


async def test_three_strike_skip_history_30s_and_no_private_rss_in_logs(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """3-strike skip, 30s history threshold, and zero private RSS URL/GUID leakage in debug logs."""
    register_fake_media_player(hass, "media_player.demo_tv", platform="cast")
    entry = await _setup_entry(hass, mock_apertonodo)
    qm = entry.runtime_data.queue_manager

    # 2 bad + 1 good -> succeeds on track 3
    items_ok = [
        QueueItem(kind="track", title="Bad 1", track_id=TRACK_BAD_ID),
        QueueItem(kind="track", title="Bad 2", track_id=TRACK_BAD_ID),
        QueueItem(kind="track", title="Good 3", track_id=TRACK_3_ID, artwork_path=f"/v1/covers/{ALBUM_1_ID}"),
    ]
    played = await qm.async_play_items(entry.entry_id, "media_player.demo_tv", items_ok)
    assert played.track_id == TRACK_3_ID
    await qm.async_clear("media_player.demo_tv")
    assert mock_apertonodo.history_posts == []

    # >= 30s listen -> recorded once with listen_id
    await qm.async_play_items(
        entry.entry_id,
        "media_player.demo_tv",
        [QueueItem(kind="track", title="Good 3", track_id=TRACK_3_ID, artwork_path=f"/v1/covers/{ALBUM_1_ID}")],
    )
    q = qm.get_queue("media_player.demo_tv")
    assert q is not None
    q.accumulated_play_ms = 35_000
    await qm.async_clear("media_player.demo_tv")
    assert len(mock_apertonodo.history_posts) == 1
    assert mock_apertonodo.history_posts[0]["listened_ms"] == 35_000

    # Private RSS URL failure must NOT leak secret_rss_token into debug logs!
    secret_feed = "https://private.example.com/feed?secret_rss_token=TOPSECRET999"
    secret_guid = "private-guid-888"
    pod = QueueItem(
        kind="podcast",
        title="Private Pod",
        duration_ms=10_000,
        feed_url=secret_feed,
        episode_guid=secret_guid,
        audio_url="https://cdn.example.com/private.mp3",
    )
    caplog.set_level(logging.DEBUG)
    mock_apertonodo.redirect_paths.add("/v1/podcasts/progress")
    await qm.async_play_items(entry.entry_id, "media_player.demo_tv", [pod])
    q = qm.get_queue("media_player.demo_tv")
    assert q is not None
    q.seen_playing = True
    await qm.async_clear("media_player.demo_tv")
    assert "TOPSECRET999" not in caplog.text
    assert secret_guid not in caplog.text
