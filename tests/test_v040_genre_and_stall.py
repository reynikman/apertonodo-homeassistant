"""v0.4.0 regression tests: genre search/replenish, resolve deadline, proxy stall -> 410 -> single skip."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import timedelta
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from homeassistant.components.media_player import (
    ATTR_MEDIA_CONTENT_ID,
    MediaPlayerState,
)
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import intent as ha_intent
from homeassistant.helpers.llm import LLM_API_ASSIST, LLMContext, ToolInput

from custom_components.apertonodo import proxy as proxy_mod
from custom_components.apertonodo import queue as queue_mod
from custom_components.apertonodo.api import ApertonodoUnavailableError
from custom_components.apertonodo.const import (
    AUTH_MODE_BEARER,
    AUTO_CONTINUE_MIX,
    CONF_AUTH_MODE,
    CONF_BASE_URL,
    CONF_DEVICE_NAME,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
    DOMAIN,
    INTENT_PLAY_MUSIC,
    PLAYBACK_INTERACTIVE_TIMEOUT,
    PLAYBACK_LAST_ITEM_TIMEOUT,
    PROXY_STREAM_PATH_PREFIX,
)
from custom_components.apertonodo.llm import _build_static_prompt, async_get_tools
from custom_components.apertonodo.queue import QueueItem
from custom_components.apertonodo.services import (
    _extract_genre_alias,
    _match_catalog_genre,
    async_play_search_query,
)

from .conftest import (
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


def test_genre_alias_positive_and_negative_cases() -> None:
    """RU/EN genres and inflections match; song titles containing genre words MUST NOT match."""
    positives = {
        "джаз": "jazz",
        "джаза": "jazz",
        "джазовая музыка": "jazz",
        "в стиле джаз": "jazz",
        "классику": "classical",
        "классическую музыку": "classical",
        "рок": "rock",
        "рока": "rock",
        "рок-н-ролл": "rock",
        "рок-н-рол": "rock",
        "рок энд ролл": "rock",
        "рок-н-ролла": "rock",
        "rock and roll": "rock",
        "жанр рок": "rock",
        "хэви метал": "metal",
        "хип-хоп": "hip-hop",
        "рэп": "hip-hop",
        "соул": "rnb",
        "танцевальную музыку": "dance",
        "детские песни": "kids",
        "электронную музыку": "electronic",
        "jazz": "jazz",
        "jazz music": "jazz",
        "rock": "rock",
    }
    for phrase, expected in positives.items():
        assert _extract_genre_alias(phrase) == expected, f"Expected {expected!r} for {phrase!r}"

    negatives = [
        "Jazz Police",
        "Rock You Like a Hurricane",
        "Metal Militia",
        "Классика жанра",
        "Джаз на двоих",
        "Поп-корн",
        "Louis Armstrong",
        "Metallica",
    ]
    for phrase in negatives:
        assert _extract_genre_alias(phrase) is None, f"False genre match for {phrase!r}"

    catalog = [
        {"id": "jazz-id", "name": "Jazz"},
        {"id": "hip-hop", "name": "Hip Hop"},
    ]
    assert _match_catalog_genre("джаз", catalog) == "jazz-id"
    assert _match_catalog_genre("хип хоп", catalog) == "hip-hop"
    assert _match_catalog_genre("неизвестныйжанр", catalog) is None


async def test_genre_search_interleaves_multiple_artists_and_replenishes(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Genre playback queries genres+artists, interleaves 3-5 artists, and replenishes by seed_genre_id."""
    register_fake_media_player(hass, "media_player.mini2", platform="esphome")
    entry = await _setup_entry(hass, mock_apertonodo)
    rt = entry.runtime_data

    async def _fake_genres() -> list[dict[str, Any]]:
        return [{"id": "jazz", "name": "Jazz"}, {"id": "rock", "name": "Rock"}]

    async def _fake_artists(*, genre: str | None = None, **kwargs: Any) -> dict[str, Any]:
        if genre == "jazz":
            return {
                "artists": [
                    {"name": "Miles Davis"},
                    {"name": "John Coltrane"},
                    {"name": "Nina Simone"},
                    {"name": "Bill Evans"},
                ]
            }
        return {"artists": []}

    songs_by_artist = {
        "Miles Davis": [
            {"id": "00000000-0000-4000-8000-000000000101", "title": "So What", "artist": "Miles Davis"},
            {"id": "00000000-0000-4000-8000-000000000102", "title": "Blue in Green", "artist": "Miles Davis"},
        ],
        "John Coltrane": [
            {"id": "00000000-0000-4000-8000-000000000201", "title": "Giant Steps", "artist": "John Coltrane"},
            {"id": "00000000-0000-4000-8000-000000000202", "title": "Naima", "artist": "John Coltrane"},
        ],
        "Nina Simone": [
            {"id": "00000000-0000-4000-8000-000000000301", "title": "Feeling Good", "artist": "Nina Simone"},
            {"id": "00000000-0000-4000-8000-000000000302", "title": "My Baby Just Cares", "artist": "Nina Simone"},
        ],
        "Bill Evans": [
            {"id": "00000000-0000-4000-8000-000000000401", "title": "Waltz for Debby", "artist": "Bill Evans"},
            {"id": "00000000-0000-4000-8000-000000000402", "title": "Peace Piece", "artist": "Bill Evans"},
            {"id": "00000000-0000-4000-8000-000000000403", "title": "Autumn Leaves", "artist": "Bill Evans"},
        ],
    }

    async def _fake_artist_songs(*, name: str | None = None, **kwargs: Any) -> list[dict[str, Any]]:
        return list(songs_by_artist.get(name or "", []))

    async def _fake_playback(track_id: str, **kwargs: Any) -> dict[str, Any]:
        return {"token": f"tok_{track_id.replace('-', '')[:16]}", "audio": {"mime": "audio/flac"}}

    monkeypatch.setattr(rt.client, "genres", _fake_genres)
    monkeypatch.setattr(rt.client, "artists", _fake_artists)
    monkeypatch.setattr(rt.client, "artist_songs", _fake_artist_songs)
    monkeypatch.setattr(rt.client, "playback", _fake_playback)

    # Calling search with exact genre word "джаз" auto-routes to genre mix.
    item = await async_play_search_query(
        hass, query="джаз", target_player="media_player.mini2", entry_id=entry.entry_id
    )
    assert item.artist in songs_by_artist

    q = rt.queue_manager.get_queue("media_player.mini2")
    assert q is not None
    assert q.seed_genre_id == "jazz"
    assert q.auto_continue_mode == AUTO_CONTINUE_MIX
    assert len(q.items) >= 8
    # First 4 items must come from 4 different artists (round-robin diversity!).
    assert len({it.artist for it in q.items[:4]}) == 4

    # Replenishment using seed_genre_id adds new unseen jazz tracks.
    songs_by_artist["Bill Evans"].append(
        {"id": "00000000-0000-4000-8000-000000000499", "title": "My Foolish Heart", "artist": "Bill Evans"}
    )
    before = len(q.items)
    await rt.queue_manager._async_replenish_mix(q, q.generation, q.queue_revision)
    assert len(q.items) == before + 1
    assert any(it.title == "My Foolish Heart" for it in q.items)


async def test_genre_fallback_prevents_mutual_recursion_and_keeps_single_req_gen(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When genre is missing from catalog, fallback to search MUST NOT recurse or bump req_gen twice."""
    register_fake_media_player(hass, "media_player.mini2", platform="esphome")
    entry = await _setup_entry(hass, mock_apertonodo)
    rt = entry.runtime_data

    genres_calls = 0

    async def _empty_genres() -> list[dict[str, Any]]:
        nonlocal genres_calls
        genres_calls += 1
        return []

    async def _fake_search(q: str, limit: int = 20) -> dict[str, Any]:
        return {"tracks": [{"id": TRACK_1_ID, "title": "Jazz Fallback", "artist": "Band"}], "artists": []}

    monkeypatch.setattr(rt.client, "genres", _empty_genres)
    monkeypatch.setattr(rt.client, "search", _fake_search)

    gen_before = rt.queue_manager.current_play_request_gen("media_player.mini2")
    item = await async_play_search_query(
        hass, query="джаз", target_player="media_player.mini2", entry_id=entry.entry_id
    )
    gen_after = rt.queue_manager.current_play_request_gen("media_player.mini2")

    assert item.track_id == TRACK_1_ID
    assert genres_calls == 1
    assert gen_after == gen_before + 1


async def test_llm_and_intent_expose_genre_kind(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Intent and LLM play_music both accept kind='genre' and static prompts document it."""
    register_fake_media_player(hass, "media_player.mini2", platform="esphome")
    entry = await _setup_entry(hass, mock_apertonodo)
    assert 'kind="genre"' in _build_static_prompt("ru", allow_account_select=False)
    assert 'kind="genre"' in _build_static_prompt("en", allow_account_select=False)

    called: list[str] = []

    async def _fake_play_genre(*args: Any, **kwargs: Any) -> QueueItem:
        called.append(str(kwargs.get("query")))
        return QueueItem(kind="track", title="So What", artist="Miles Davis", track_id=TRACK_1_ID)

    monkeypatch.setattr("custom_components.apertonodo.intent.async_play_genre_query", _fake_play_genre)
    monkeypatch.setattr("custom_components.apertonodo.llm.async_play_genre_query", _fake_play_genre)

    resp = await ha_intent.async_handle(
        hass,
        DOMAIN,
        INTENT_PLAY_MUSIC,
        {"query": {"value": "джаз"}, "kind": {"value": "genre"}},
        language="ru",
    )
    assert "Miles Davis" in resp.speech["plain"]["speech"]

    from homeassistant.core import Context

    llm_ctx = LLMContext(
        platform="test",
        context=Context(),
        language="ru",
        assistant="conversation",
        device_id=None,
    )
    tools = async_get_tools(hass, llm_ctx, LLM_API_ASSIST)
    assert tools is not None
    play_tool = next(t for t in tools.tools if t.name == "apertonodo__play_music")
    res = await play_tool.async_call(
        hass,
        ToolInput(tool_name="apertonodo__play_music", tool_args={"query": "джаз", "kind": "genre"}),
        llm_ctx,
    )
    assert res.error is False
    assert called == ["джаз", "джаз"]
    assert entry.entry_id


async def test_resolve_uses_interactive_timeouts_and_respects_total_budget(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resolve passes 12s/22s timeouts and aborts cleanly once total budget is exhausted."""
    register_fake_media_player(hass, "media_player.mini2", platform="esphome")
    entry = await _setup_entry(hass, mock_apertonodo)
    rt = entry.runtime_data

    recorded_timeouts: list[float | None] = []
    monkeypatch.setattr(queue_mod, "RESOLVE_TOTAL_BUDGET_S", 0.35)

    async def _slow_fail(
        track_id: str, *, prepare: bool = False, prefer: str | None = None, timeout_s: float | None = None
    ):
        recorded_timeouts.append(timeout_s)
        await asyncio.sleep(0.2)
        raise ApertonodoUnavailableError("timeout")

    monkeypatch.setattr(rt.client, "playback", _slow_fail)

    items = [
        QueueItem(kind="track", title="T1", artist="A", track_id=TRACK_1_ID),
        QueueItem(kind="track", title="T2", artist="A", track_id=TRACK_2_ID),
        QueueItem(kind="track", title="T3", artist="A", track_id="00000000-0000-4000-8000-000000000003"),
    ]
    with pytest.raises(HomeAssistantError):
        await rt.queue_manager.async_play_items(entry.entry_id, "media_player.mini2", items)

    # First attempt ran with remaining budget <= 0.35 (capped below 12s), then budget ran out before 3rd skip!
    assert 1 <= len(recorded_timeouts) <= 2
    assert all(t is not None and t <= PLAYBACK_INTERACTIVE_TIMEOUT for t in recorded_timeouts)

    # Separate check: single last item gets PLAYBACK_LAST_ITEM_TIMEOUT when budget allows.
    monkeypatch.setattr(queue_mod, "RESOLVE_TOTAL_BUDGET_S", 25.0)
    single_timeouts: list[float | None] = []

    async def _ok_playback(
        track_id: str, *, prepare: bool = False, prefer: str | None = None, timeout_s: float | None = None
    ):
        single_timeouts.append(timeout_s)
        return {"token": "tok_single_track_ok_12345", "audio": {"mime": "audio/flac"}}

    monkeypatch.setattr(rt.client, "playback", _ok_playback)
    await rt.queue_manager.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [QueueItem(kind="track", title="Solo", artist="A", track_id=TRACK_1_ID)],
    )
    assert single_timeouts == [pytest.approx(PLAYBACK_LAST_ITEM_TIMEOUT, rel=0.05)]


async def test_proxy_flac_stall_returns_410_and_triggers_single_queue_skip_even_on_eos(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end: 10 KB/s FLAC stalls -> terminal_stalled -> retry gets 410 -> EOS triggers exactly 1 skip."""
    from homeassistant.components.http.auth import async_sign_path

    register_fake_media_player(hass, "media_player.mini2", platform="esphome")
    entry = await _setup_entry(hass, mock_apertonodo)
    rt = entry.runtime_data
    qm = rt.queue_manager

    # Speed up stall window for unit testing (0.25s instead of 12s).
    monkeypatch.setattr(proxy_mod, "STREAM_STALL_WINDOW_S", 0.25)

    # Start 2-track queue on Mini 2.
    items = [
        QueueItem(
            kind="track", title="Stalled Jazz", artist="Louis Armstrong", track_id=TRACK_1_ID, duration_ms=180_000
        ),
        QueueItem(kind="track", title="Healthy Jazz", artist="Miles Davis", track_id=TRACK_2_ID, duration_ms=180_000),
    ]
    await qm.async_play_items(entry.entry_id, "media_player.mini2", items)
    q = qm.get_queue("media_player.mini2")
    assert q is not None and q.current_grant_id is not None
    grant1_id = q.current_grant_id

    # Mark player as PLAYING track 1.
    q.seen_playing = True
    hass.states.async_set(
        "media_player.mini2",
        MediaPlayerState.PLAYING,
        {ATTR_MEDIA_CONTENT_ID: f"http://local{PROXY_STREAM_PATH_PREFIX}{grant1_id}"},
    )
    await hass.async_block_till_done()

    # Replace upstream open_stream with a slow ~8 KB/s FLAC stream (< 45 KB/s lossless threshold).
    class _SlowFlacContent:
        def iter_chunked(self, size: int):
            async def _gen():
                yield b"fLaC" + b"\x00" * 4092
                for _ in range(15):
                    await asyncio.sleep(0.05)
                    yield b"\x01" * 400  # ~8 KB/s
            return _gen()

    class _ProbeContent:
        def iter_chunked(self, size: int):
            async def _gen():
                yield b"fLaC" + b"\x00" * 1020
            return _gen()

    class _FakeProbeResp:
        status = 206
        headers = {
            "Content-Type": "audio/flac",
            "Accept-Ranges": "bytes",
            "Content-Range": "bytes 0-1023/10000000",
            "Content-Length": "1024",
        }
        content = _ProbeContent()

        def close(self) -> None:
            pass

    class _FakeUpstreamResp:
        status = 200
        headers = {"Content-Type": "audio/flac", "Accept-Ranges": "bytes", "Content-Length": "10000000"}
        content = _SlowFlacContent()

        def close(self) -> None:
            pass

    async def _open_slow_stream(token: str, *, method: str = "GET", range_header: str | None = None):
        if range_header == "bytes=0-1023":
            return _FakeProbeResp()
        return _FakeUpstreamResp()

    monkeypatch.setattr(rt.client, "open_stream", _open_slow_stream)

    signed = async_sign_path(
        hass,
        f"{PROXY_STREAM_PATH_PREFIX}{grant1_id}",
        timedelta(minutes=5),
        use_content_user=True,
    )

    async with TestClient(TestServer(hass.http.app)) as client:
        # 1) HEAD does NOT set terminal_stalled.
        head_resp = await client.head(signed)
        assert head_resp.status == 200
        assert not rt.proxy_store.is_stream_terminal_stalled(grant1_id)

        # 2) Probe Range (bytes=0-1023) does NOT set terminal_stalled.
        probe_resp = await client.get(signed, headers={"Range": "bytes=0-1023"})
        await probe_resp.read()
        assert not rt.proxy_store.is_stream_terminal_stalled(grant1_id)

        # 3) Primary GET hits sustained 8 KB/s FLAC stall -> marks terminal_stalled and aborts.
        with contextlib.suppress(Exception):
            get_resp = await client.get(signed)
            await get_resp.read()
        assert rt.proxy_store.is_stream_terminal_stalled(grant1_id) is True

        # 4) GStreamer retry GET immediately receives HTTP 410 Gone (no retry loop!).
        retry_resp = await client.get(signed)
        assert retry_resp.status == 410

    # 5) Player transitions PLAYING -> IDLE (even if Pulsar reported truncated end="eos"):
    #    QueueManager MUST prioritize terminal_stalled over is_natural and skip ONCE to track 2!
    hass.states.async_set(
        "media_player.mini2",
        MediaPlayerState.IDLE,
        {ATTR_MEDIA_CONTENT_ID: f"http://local{PROXY_STREAM_PATH_PREFIX}{grant1_id}"},
    )
    await hass.async_block_till_done()
    await asyncio.sleep(0.05)
    await hass.async_block_till_done()

    q_after = qm.get_queue("media_player.mini2")
    assert q_after is not None
    assert q_after.index == 1
    assert q_after.current_item is not None
    assert q_after.current_item.track_id == TRACK_2_ID
    assert q_after.consecutive_stream_failures == 1
    # Stalled grant1 was revoked cleanly.
    assert rt.proxy_store.get_valid(grant1_id, expected_kinds=frozenset({"stream"})) is None


async def test_proxy_paused_player_backpressure_does_not_false_stall(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Slow downstream write (paused player) must NOT be counted as upstream stall."""
    from homeassistant.components.http.auth import async_sign_path

    register_fake_media_player(hass, "media_player.mini2", platform="esphome")
    entry = await _setup_entry(hass, mock_apertonodo)
    rt = entry.runtime_data
    qm = rt.queue_manager

    monkeypatch.setattr(proxy_mod, "STREAM_STALL_WINDOW_S", 0.2)

    await qm.async_play_items(
        entry.entry_id,
        "media_player.mini2",
        [QueueItem(kind="track", title="FLAC", artist="A", track_id=TRACK_1_ID)],
    )
    q = qm.get_queue("media_player.mini2")
    assert q is not None and q.current_grant_id is not None
    gid = q.current_grant_id

    # Fast upstream, artificially slow StreamResponse.write (>1.0s simulated pause).
    class _FastFlacContent:
        def iter_chunked(self, size: int):
            async def _gen():
                yield b"fLaC" + b"\x00" * 8192
                yield b"\x02" * 8192
                yield b"\x03" * 8192
            return _gen()

    class _FakeResp:
        status = 200
        headers = {"Content-Type": "audio/flac", "Accept-Ranges": "bytes"}
        content = _FastFlacContent()

        def close(self) -> None:
            pass

    async def _open_fast(token: str, *, method: str = "GET", range_header: str | None = None):
        return _FakeResp()

    orig_write = web.StreamResponse.write

    async def _slow_write(self: web.StreamResponse, data: bytes):
        await asyncio.sleep(1.05)
        return await orig_write(self, data)

    monkeypatch.setattr(rt.client, "open_stream", _open_fast)
    monkeypatch.setattr(web.StreamResponse, "write", _slow_write)

    signed = async_sign_path(
        hass,
        f"{PROXY_STREAM_PATH_PREFIX}{gid}",
        timedelta(minutes=5),
        use_content_user=True,
    )
    async with TestClient(TestServer(hass.http.app)) as client:
        resp = await client.get(signed)
        body = await resp.read()
        assert resp.status == 200
        assert body.startswith(b"fLaC")
    assert rt.proxy_store.is_stream_terminal_stalled(gid) is False


async def test_resolve_player_prefers_available_playable_dlna_over_remote_and_ma(
    hass: HomeAssistant,
) -> None:
    """When TV has androidtv_remote (no PLAY_MEDIA), unavailable MA duplicate, and DLNA DMR, pick DLNA DMR."""
    from homeassistant.components.media_player import MediaPlayerEntityFeature
    from homeassistant.const import ATTR_SUPPORTED_FEATURES
    from homeassistant.helpers import entity_registry as er

    from custom_components.apertonodo.intent import _resolve_player_by_name_or_area

    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create("media_player", "androidtv_remote", "tv1", suggested_object_id="tv_gostinaia")
    ent_reg.async_get_or_create("media_player", "music_assistant", "tv2", suggested_object_id="tv_living_ma")
    ent_reg.async_get_or_create("media_player", "dlna_dmr", "tv3", suggested_object_id="tv_living_dlna")

    hass.states.async_set(
        "media_player.tv_gostinaia",
        "on",
        {"friendly_name": "ТВ Гостиная", ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.TURN_OFF)},
    )
    hass.states.async_set(
        "media_player.tv_living_ma",
        "unavailable",
        {"friendly_name": "ТВ Гостиная MA", ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.PLAY_MEDIA)},
    )
    hass.states.async_set(
        "media_player.tv_living_dlna",
        "idle",
        {"friendly_name": "ТВ Гостиная (Аудио)", ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.PLAY_MEDIA)},
    )

    picked = _resolve_player_by_name_or_area(hass, name="ТВ Гостиная", area=None, lang="ru")
    assert picked == "media_player.tv_living_dlna"

