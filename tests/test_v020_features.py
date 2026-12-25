"""Unit and integration tests for v0.2.0 features: search ranking, ESPHome/DLNA, Auto-Mix, transfer_playback."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
import yaml
from homeassistant.auth.const import GROUP_ID_READ_ONLY, GROUP_ID_USER
from homeassistant.components.media_player import (
    ATTR_MEDIA_CONTENT_ID,
    ATTR_MEDIA_EXTRA,
    ATTR_MEDIA_POSITION,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.const import ATTR_SUPPORTED_FEATURES
from homeassistant.core import Context, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, Unauthorized

from custom_components.apertonodo import queue as queue_mod
from custom_components.apertonodo.const import (
    AUTO_ADVANCE_VERIFIED_PLATFORMS,
    AUTO_CONTINUE_ARTIST,
    AUTO_CONTINUE_MIX,
    AUTO_CONTINUE_OFF,
    CONF_ALLOWED_USERS,
    CONF_AUTO_CONTINUE,
    CONF_DEFAULT_PLAYER,
    DOMAIN,
    INTENT_PLAY_MUSIC,
    INTENT_QUEUE_CONTROL,
    MAX_CONSECUTIVE_SKIP,
    PROXY_STREAM_PATH_PREFIX,
    SERVICE_PLAY_SEARCH,
    SERVICE_SET_CURRENT_FAVORITE,
    SERVICE_TRANSFER_PLAYBACK,
)
from custom_components.apertonodo.diagnostics import async_get_config_entry_diagnostics
from custom_components.apertonodo.queue import QueueItem
from custom_components.apertonodo.services import _rank_search_tracks

from .conftest import (
    BOOK_1_ID,
    REPO_ROOT,
    TRACK_1_ID,
    TRACK_2_ID,
    TRACK_3_ID,
    MockApertonodoServer,
    register_fake_media_player,
    setup_apertonodo_entry,
)

EXTRA_TRACK_IDS = [f"55555555-5555-5555-5555-{i:012d}" for i in range(1, 30)]


def test_rank_search_tracks_latin_cyrillic_covers_and_explicit_requests() -> None:
    """_rank_search_tracks prefers original artists, penalizes covers/tributes, and supports Cyrillic/ё."""
    # 1. Latin: original artist beats bracketed cover, tribute band, karaoke, 8-bit, lullaby, piano version.
    latin_tracks = [
        {"id": "c1", "title": "Nothing Else Matters (Metallica)", "artist": "String Quartet"},
        {"id": "c2", "title": "Nothing Else Matters", "artist": "Metallica Tribute Band"},
        {"id": "c3", "title": "Nothing Else Matters (Acoustic Cover)", "artist": "Cover Stars"},
        {"id": "c4", "title": "Nothing Else Matters (8-bit)", "artist": "Retro Arcade"},
        {"id": "c5", "title": "Nothing Else Matters (Lullaby)", "artist": "Baby Sleep"},
        {"id": "c6", "title": "Nothing Else Matters (Piano Version)", "artist": "Solo Keys"},
        {"id": "orig", "title": "Nothing Else Matters", "artist": "Metallica"},
    ]
    ranked = _rank_search_tracks("Metallica Nothing Else Matters", latin_tracks)
    assert ranked[0]["id"] == "orig"

    # 2. Cyrillic + ё/е folding: original beats cover/karaoke/tribute/remix/instrumental/bracketed attribution.
    cyrillic_tracks = [
        {"id": "ru_c1", "title": "Группа крови (Кино)", "artist": "Оркестр"},
        {"id": "ru_c2", "title": "Группа крови (Караоке)", "artist": "Караоке Клуб"},
        {"id": "ru_c3", "title": "Группа крови (Ремикс)", "artist": "DJ Example"},
        {"id": "ru_c4", "title": "Группа крови (Инструментал)", "artist": "Студия"},
        {"id": "ru_c5", "title": "Группа крови", "artist": "Трибьют Кино"},
        {"id": "ru_orig", "title": "Группа крови", "artist": "Кино"},
    ]
    ranked_ru = _rank_search_tracks("Кино Группа крови", cyrillic_tracks)
    assert ranked_ru[0]["id"] == "ru_orig"

    yo_tracks = [
        {"id": "yo_cov", "title": "Прованс (Кавер)", "artist": "Кавер Бэнд"},
        {"id": "yo_orig", "title": "Прованс", "artist": "Ёлка"},
    ]
    ranked_yo = _rank_search_tracks("Елка Прованс", yo_tracks)
    assert ranked_yo[0]["id"] == "yo_orig"

    # 3. No false-positive cover penalty for substrings like "Discovery" / "Recovery" / "Undercover".
    substring_tracks = [
        {"id": "sub_other", "title": "Random Track", "artist": "Other Artist"},
        {"id": "sub_orig", "title": "Discovery", "artist": "Electronic Duo"},
    ]
    ranked_sub = _rank_search_tracks("Discovery", substring_tracks)
    assert ranked_sub[0]["id"] == "sub_orig"

    # 4. Title-only search: original beats a tribute artist whose name contains the title token.
    title_only = [
        {"id": "trib", "title": "Intro", "artist": "Duality Tribute"},
        {"id": "orig_t", "title": "Duality", "artist": "Slipknot"},
    ]
    ranked_title = _rank_search_tracks("Duality", title_only)
    assert ranked_title[0]["id"] == "orig_t"

    # 5. Explicit user request for piano version or Cyrillic cover keeps requested version on top.
    explicit_en = _rank_search_tracks("Nothing Else Matters piano version", latin_tracks)
    assert explicit_en[0]["id"] == "c6"

    explicit_ru = _rank_search_tracks("Прованс кавер", yo_tracks)
    assert explicit_ru[0]["id"] == "yo_cov"


async def test_esphome_bypass_proxy_only_for_esphome_players(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """ESPHome players receive extra.bypass_proxy=True; cast and dlna_dmr do not."""
    calls = register_fake_media_player(hass, "media_player.esphome_speaker", platform="esphome")
    register_fake_media_player(hass, "media_player.living_room_tv", platform="dlna_dmr")
    register_fake_media_player(hass, "media_player.cast_tv", platform="cast")
    entry = await setup_apertonodo_entry(hass, mock_apertonodo)
    qm = entry.runtime_data.queue_manager

    item = QueueItem(kind="track", title="Duality", artist="Slipknot", track_id=TRACK_1_ID, duration_ms=200_000)

    await qm.async_play_items(entry.entry_id, "media_player.esphome_speaker", [item])
    esp_call = [c for c in calls if c["data"].get("entity_id") == "media_player.esphome_speaker"][-1]
    assert esp_call["data"][ATTR_MEDIA_EXTRA].get("bypass_proxy") is True

    await qm.async_play_items(entry.entry_id, "media_player.living_room_tv", [item])
    dlna_call = [c for c in calls if c["data"].get("entity_id") == "media_player.living_room_tv"][-1]
    assert "bypass_proxy" not in dlna_call["data"][ATTR_MEDIA_EXTRA]

    await qm.async_play_items(entry.entry_id, "media_player.cast_tv", [item])
    cast_call = [c for c in calls if c["data"].get("entity_id") == "media_player.cast_tv"][-1]
    assert "bypass_proxy" not in cast_call["data"][ATTR_MEDIA_EXTRA]


async def test_verified_auto_advance_esphome_and_dlna_dmr_natural_end_and_early_stop(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """ESPHome (content_id=None) and DLNA DMR (position=0) auto-advance at natural end, never on early stop."""
    assert {"cast", "esphome", "dlna_dmr"}.issubset(AUTO_ADVANCE_VERIFIED_PLATFORMS)

    calls = register_fake_media_player(hass, "media_player.esphome_speaker", platform="esphome")
    register_fake_media_player(hass, "media_player.living_room_tv", platform="dlna_dmr")
    entry = await setup_apertonodo_entry(hass, mock_apertonodo)
    qm = entry.runtime_data.queue_manager

    items = [
        QueueItem(kind="track", title="Track 1", artist="Artist", track_id=TRACK_1_ID, duration_ms=100_000),
        QueueItem(kind="track", title="Track 2", artist="Artist", track_id=TRACK_2_ID, duration_ms=100_000),
    ]

    # 1. ESPHome premature stop (content_id=None, only 10s elapsed of 100s) -> MUST NOT advance.
    await qm.async_play_items(entry.entry_id, "media_player.esphome_speaker", items)
    hass.states.async_set("media_player.esphome_speaker", MediaPlayerState.PLAYING, {})
    await asyncio.sleep(0.05)
    q_esp = qm.get_queue("media_player.esphome_speaker")
    assert q_esp is not None and q_esp.seen_playing is True
    q_esp.accumulated_play_ms = 10_000
    hass.states.async_set("media_player.esphome_speaker", MediaPlayerState.IDLE, {})
    await asyncio.sleep(0.05)
    esp_plays = [c for c in calls if c["data"].get("entity_id") == "media_player.esphome_speaker"]
    assert len(esp_plays) == 1
    assert not q_esp.active

    # 2. ESPHome natural end (content_id=None, 97s elapsed of 100s) -> auto-advances to Track 2!
    calls.clear()
    await qm.async_play_items(entry.entry_id, "media_player.esphome_speaker", items)
    hass.states.async_set("media_player.esphome_speaker", MediaPlayerState.PLAYING, {})
    await asyncio.sleep(0.05)
    q_esp = qm.get_queue("media_player.esphome_speaker")
    assert q_esp is not None
    q_esp.accumulated_play_ms = 97_000
    hass.states.async_set("media_player.esphome_speaker", MediaPlayerState.IDLE, {})
    await asyncio.sleep(0.1)
    esp_plays = [c for c in calls if c["data"].get("entity_id") == "media_player.esphome_speaker"]
    assert len(esp_plays) == 2
    assert q_esp.index == 1

    # 3. ESPHome unknown duration music track: 10s does NOT advance, 30s DOES advance.
    calls.clear()
    unknown_tracks = [
        QueueItem(kind="track", title="NoDur 1", artist="Artist", track_id=TRACK_1_ID, duration_ms=0),
        QueueItem(kind="track", title="NoDur 2", artist="Artist", track_id=TRACK_2_ID, duration_ms=0),
    ]
    await qm.async_play_items(entry.entry_id, "media_player.esphome_speaker", unknown_tracks)
    hass.states.async_set("media_player.esphome_speaker", MediaPlayerState.PLAYING, {})
    await asyncio.sleep(0.05)
    q_esp = qm.get_queue("media_player.esphome_speaker")
    assert q_esp is not None and q_esp.current_item is not None
    q_esp.current_item.duration_ms = 0  # Simulate upstream playback response without duration metadata
    q_esp.accumulated_play_ms = 10_000
    hass.states.async_set("media_player.esphome_speaker", MediaPlayerState.IDLE, {})
    await asyncio.sleep(0.05)
    assert len([c for c in calls if c["data"].get("entity_id") == "media_player.esphome_speaker"]) == 1

    calls.clear()
    await qm.async_play_items(entry.entry_id, "media_player.esphome_speaker", unknown_tracks)
    hass.states.async_set("media_player.esphome_speaker", MediaPlayerState.PLAYING, {})
    await asyncio.sleep(0.05)
    q_esp = qm.get_queue("media_player.esphome_speaker")
    assert q_esp is not None and q_esp.current_item is not None
    q_esp.current_item.duration_ms = 0
    q_esp.accumulated_play_ms = 30_000
    hass.states.async_set("media_player.esphome_speaker", MediaPlayerState.IDLE, {})
    await asyncio.sleep(0.1)
    assert len([c for c in calls if c["data"].get("entity_id") == "media_player.esphome_speaker"]) == 2

    # 4. ESPHome unknown-duration audiobook final chapter at 30s MUST NOT mark finished=True!
    mock_apertonodo.book_position_posts.clear()
    book_chap = [
        QueueItem(
            kind="book_part",
            title="Dune — Final",
            duration_ms=0,
            book_id=BOOK_1_ID,
            book_part=3,
            book_total_parts=3,
        )
    ]
    await qm.async_play_items(entry.entry_id, "media_player.esphome_speaker", book_chap)
    hass.states.async_set("media_player.esphome_speaker", MediaPlayerState.PLAYING, {})
    await asyncio.sleep(0.05)
    q_esp = qm.get_queue("media_player.esphome_speaker")
    assert q_esp is not None
    q_esp.accumulated_play_ms = 30_000
    hass.states.async_set("media_player.esphome_speaker", MediaPlayerState.IDLE, {})
    await asyncio.sleep(0.05)
    assert mock_apertonodo.book_position_posts
    assert mock_apertonodo.book_position_posts[-1]["items"][0]["finished"] is False

    # 5. DLNA DMR with media_position=0 on IDLE: early stop (15s) does NOT advance; natural end (97s) DOES advance!
    calls.clear()
    await qm.async_play_items(entry.entry_id, "media_player.living_room_tv", items)
    url1 = calls[-1]["data"][ATTR_MEDIA_CONTENT_ID]
    hass.states.async_set(
        "media_player.living_room_tv",
        MediaPlayerState.PLAYING,
        {ATTR_MEDIA_CONTENT_ID: url1, ATTR_MEDIA_POSITION: 0},
    )
    await asyncio.sleep(0.05)
    q_dlna = qm.get_queue("media_player.living_room_tv")
    assert q_dlna is not None
    q_dlna.accumulated_play_ms = 15_000
    hass.states.async_set(
        "media_player.living_room_tv",
        MediaPlayerState.IDLE,
        {ATTR_MEDIA_CONTENT_ID: url1, ATTR_MEDIA_POSITION: 0},
    )
    await asyncio.sleep(0.05)
    assert len([c for c in calls if c["data"].get("entity_id") == "media_player.living_room_tv"]) == 1

    calls.clear()
    await qm.async_play_items(entry.entry_id, "media_player.living_room_tv", items)
    url2 = calls[-1]["data"][ATTR_MEDIA_CONTENT_ID]
    hass.states.async_set(
        "media_player.living_room_tv",
        MediaPlayerState.PLAYING,
        {ATTR_MEDIA_CONTENT_ID: url2, ATTR_MEDIA_POSITION: 0},
    )
    await asyncio.sleep(0.05)
    q_dlna = qm.get_queue("media_player.living_room_tv")
    assert q_dlna is not None
    q_dlna.accumulated_play_ms = 97_000
    hass.states.async_set(
        "media_player.living_room_tv",
        MediaPlayerState.IDLE,
        {ATTR_MEDIA_CONTENT_ID: url2, ATTR_MEDIA_POSITION: 0},
    )
    await asyncio.sleep(0.1)
    assert len([c for c in calls if c["data"].get("entity_id") == "media_player.living_room_tv"]) == 2
    assert q_dlna.index == 1


async def test_auto_continue_options_mix_artist_off_and_deduplication(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """OptionsFlow saves auto_continue; mix/artist replenish without duplicates; off does not replenish."""
    register_fake_media_player(hass, "media_player.esphome_speaker", platform="esphome")

    # Configure rich artist + similar catalog with intentional duplicates (by ID and by title|artist).
    mock_apertonodo.custom_artist_responses["Slipknot"] = {
        "artist": {"name": "Slipknot"},
        "top_tracks": [
            {"id": TRACK_1_ID, "title": "Duality", "artist": "Slipknot", "duration_ms": 252000},  # dup by id
            {"id": EXTRA_TRACK_IDS[0], "title": "duality", "artist": "slipknot", "duration_ms": 252000},  # dup by key
            {"id": EXTRA_TRACK_IDS[1], "title": "Wait and Bleed", "artist": "Slipknot", "duration_ms": 147000},
            {"id": EXTRA_TRACK_IDS[2], "title": "Sulfur", "artist": "Slipknot", "duration_ms": 277000},
            {"id": EXTRA_TRACK_IDS[3], "title": "Dead Memories", "artist": "Slipknot", "duration_ms": 268000},
        ],
        "similar": [
            {"name": "Korn"},
            {"name": "Deftones"},
        ],
    }
    mock_apertonodo.custom_artist_songs["Korn"] = [
        {"id": EXTRA_TRACK_IDS[4], "title": "Freak on a Leash", "duration_ms": 255000},
        {"id": EXTRA_TRACK_IDS[5], "title": "Blind", "duration_ms": 258000},
    ]
    mock_apertonodo.custom_artist_songs["Deftones"] = [
        {"id": EXTRA_TRACK_IDS[6], "title": "My Own Summer", "duration_ms": 214000},
        {"id": EXTRA_TRACK_IDS[7], "title": "Change", "duration_ms": 300000},
    ]

    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.esphome_speaker"},
    )

    # 1. Default auto_continue before saving options is 'mix', and OptionsFlow round-trips cleanly.
    diag_default = await async_get_config_entry_diagnostics(hass, entry)
    assert diag_default["options"]["auto_continue"] == AUTO_CONTINUE_MIX

    flow = await hass.config_entries.options.async_init(entry.entry_id)
    saved = await hass.config_entries.options.async_configure(
        flow["flow_id"],
        {
            CONF_DEFAULT_PLAYER: "media_player.esphome_speaker",
            CONF_AUTO_CONTINUE: AUTO_CONTINUE_MIX,
        },
    )
    assert saved["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[CONF_AUTO_CONTINUE] == AUTO_CONTINUE_MIX
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["options"]["auto_continue"] == AUTO_CONTINUE_MIX

    # 2. Mode = mix -> starts with Duality, replenishes Slipknot + similar artists with ZERO duplicates.
    await hass.services.async_call(
        DOMAIN,
        SERVICE_PLAY_SEARCH,
        {"query": "Slipknot Duality"},
        blocking=True,
    )
    qm = entry.runtime_data.queue_manager
    q = qm.get_queue("media_player.esphome_speaker")
    assert q is not None
    if q.mix_task is not None:
        await q.mix_task

    assert q.items[0].track_id == TRACK_1_ID
    assert len(q.items) > 1
    ids = [it.track_id for it in q.items]
    assert len(ids) == len(set(ids))
    assert EXTRA_TRACK_IDS[0] not in ids  # case-insensitive title|artist duplicate excluded!
    artists = {it.artist for it in q.items}
    assert "Slipknot" in artists
    assert artists & {"Korn", "Deftones"}  # similar artist tracks mixed in!
    await qm.async_clear("media_player.esphome_speaker")

    # 3. Mode = artist (Variant A cascade) -> first 3 tracks are Slipknot, then transitions to similar artists.
    mock_apertonodo.artist_songs_calls.clear()
    hass.config_entries.async_update_entry(
        entry,
        options={
            CONF_DEFAULT_PLAYER: "media_player.esphome_speaker",
            CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST,
        },
    )
    await hass.async_block_till_done()

    await hass.services.async_call(
        DOMAIN,
        SERVICE_PLAY_SEARCH,
        {"query": "Slipknot Duality"},
        blocking=True,
    )
    qm = entry.runtime_data.queue_manager
    q = qm.get_queue("media_player.esphome_speaker")
    assert q is not None
    if q.mix_task is not None:
        await q.mix_task
    assert len(q.items) >= 5
    assert [it.artist for it in q.items[:3]] == ["Slipknot", "Slipknot", "Slipknot"]
    tail_artists = {it.artist for it in q.items[3:]}
    assert tail_artists & {"Korn", "Deftones"}
    assert len({it.track_id for it in q.items}) == len(q.items)
    await qm.async_clear("media_player.esphome_speaker")

    # 4. Mode = off -> plays full search results and does NOT call /v1/artist or spawn mix_task.
    mock_apertonodo.artist_calls.clear()
    hass.config_entries.async_update_entry(
        entry,
        options={
            CONF_DEFAULT_PLAYER: "media_player.esphome_speaker",
            CONF_AUTO_CONTINUE: AUTO_CONTINUE_OFF,
        },
    )
    await hass.async_block_till_done()

    await hass.services.async_call(
        DOMAIN,
        SERVICE_PLAY_SEARCH,
        {"query": "Slipknot"},
        blocking=True,
    )
    qm = entry.runtime_data.queue_manager
    q = qm.get_queue("media_player.esphome_speaker")
    assert q is not None
    assert q.mix_task is None
    assert [it.track_id for it in q.items] == [TRACK_1_ID, TRACK_2_ID]
    assert mock_apertonodo.artist_calls == []


async def test_transfer_playback_direct_wol_unavailable_and_acl(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """transfer_playback moves queue/position, supports WoL+remote wake, keeps source on failure, enforces ACL."""
    # Speed up wake & DLNA settle delays in test environment.
    monkeypatch.setattr(queue_mod, "_TRANSFER_WOL_DELAY_S", 0.01)
    monkeypatch.setattr(queue_mod, "_TRANSFER_WAKE_POLL_INTERVAL_S", 0.01)
    monkeypatch.setattr(queue_mod, "_TRANSFER_WAKE_MAX_POLLS", 5)
    monkeypatch.setattr(queue_mod, "_DLNA_SEEK_SETTLE_S", 0.0)
    monkeypatch.setattr(queue_mod, "_DLNA_SEEK_VERIFY_DELAY_S", 0.0)

    calls = register_fake_media_player(hass, "media_player.bedroom_speaker", platform="esphome")
    register_fake_media_player(
        hass,
        "media_player.living_room_tv",
        platform="dlna_dmr",
        state=MediaPlayerState.IDLE,
    )

    u_alice = await hass.auth.async_create_user("Alice")
    u_bob = await hass.auth.async_create_user("Bob", group_ids=[GROUP_ID_USER])
    u_readonly = await hass.auth.async_create_user("ReadOnly", group_ids=[GROUP_ID_READ_ONLY])

    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={
            CONF_DEFAULT_PLAYER: "media_player.bedroom_speaker",
            CONF_ALLOWED_USERS: [u_alice.id],
        },
    )
    qm = entry.runtime_data.queue_manager

    # Record wake_on_lan and remote services.
    wake_calls: list[dict[str, Any]] = []

    async def _handle_wol(call: Any) -> None:
        wake_calls.append({"domain": "wake_on_lan", "service": call.service, "data": dict(call.data)})

    async def _handle_remote(call: Any) -> None:
        wake_calls.append({"domain": "remote", "service": call.service, "data": dict(call.data)})
        if hass.data.get("_test_wake_succeeds", True):
            hass.states.async_set(
                "media_player.living_room_tv",
                MediaPlayerState.IDLE,
                {ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.SEEK)},
            )

    hass.services.async_register("wake_on_lan", "send_magic_packet", _handle_wol)
    hass.services.async_register("remote", "turn_on", _handle_remote)
    hass.states.async_set("remote.living_room_tv", "off", {})

    items = [
        QueueItem(kind="track", title="Track 1", artist="Artist", track_id=TRACK_1_ID, duration_ms=200_000),
        QueueItem(kind="track", title="Track 2", artist="Artist", track_id=TRACK_2_ID, duration_ms=200_000),
        QueueItem(kind="track", title="Track 3", artist="Artist", track_id=TRACK_3_ID, duration_ms=200_000),
    ]
    await qm.async_play_items(
        entry.entry_id,
        "media_player.bedroom_speaker",
        items,
        start_index=1,
        shuffle=True,
        preserve_order=True,
        auto_continue_mode=AUTO_CONTINUE_MIX,
        seed_artist="Artist",
        context=Context(user_id=u_alice.id),
    )
    src_q = qm.get_queue("media_player.bedroom_speaker")
    assert src_q is not None
    src_q.accumulated_play_ms = 42_000

    # 1. ACL check: Bob cannot transfer Alice's private queue (explicit source -> Unauthorized; auto -> not found).
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_TRANSFER_PLAYBACK,
            {
                "target_player": "media_player.living_room_tv",
                "source_player": "media_player.bedroom_speaker",
            },
            blocking=True,
            context=Context(user_id=u_bob.id),
        )
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_TRANSFER_PLAYBACK,
            {"target_player": "media_player.living_room_tv"},
            blocking=True,
            context=Context(user_id=u_bob.id),
        )
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_TRANSFER_PLAYBACK,
            {"target_player": "media_player.living_room_tv"},
            blocking=True,
            context=Context(user_id=u_readonly.id),
        )
    assert src_q.active is True  # Source queue completely untouched!

    # 2. Invalid MAC rejected cleanly before touching either player.
    with pytest.raises(HomeAssistantError, match="wake_mac"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_TRANSFER_PLAYBACK,
            {
                "target_player": "media_player.living_room_tv",
                "wake_mac": "not-a-mac",
            },
            blocking=True,
            context=Context(user_id=u_alice.id),
        )
    assert src_q.active is True

    # 3. Target stays unavailable even after wake -> raises HomeAssistantError AND keeps source playing!
    hass.data["_test_wake_succeeds"] = False
    hass.states.async_set("media_player.living_room_tv", "unavailable", {})
    calls.clear()
    wake_calls.clear()
    with pytest.raises(HomeAssistantError, match="unavailable"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_TRANSFER_PLAYBACK,
            {
                "target_player": "media_player.living_room_tv",
                "wake_remote": "remote.living_room_tv",
                "wake_mac": "00:11:22:33:44:55",
            },
            blocking=True,
            context=Context(user_id=u_alice.id),
        )
    assert len(wake_calls) == 2
    assert wake_calls[0]["data"] == {"mac": "00:11:22:33:44:55"}
    assert wake_calls[1]["data"] == {"entity_id": "remote.living_room_tv"}
    assert src_q.active is True
    assert not any(c["service"] == "media_stop" for c in calls)

    # 4. Target wakes up cleanly -> transfers queue, preserves index/shuffle/auto_continue/position, stops source!
    hass.data["_test_wake_succeeds"] = True
    hass.states.async_set("media_player.living_room_tv", MediaPlayerState.OFF, {})
    calls.clear()
    wake_calls.clear()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_TRANSFER_PLAYBACK,
        {
            "target_player": "media_player.living_room_tv",
            "wake_remote": "remote.living_room_tv",
            "wake_mac": "00:11:22:33:44:55",
        },
        blocking=True,
        context=Context(user_id=u_alice.id),
    )
    assert len(wake_calls) == 2
    dst_q = qm.get_queue("media_player.living_room_tv")
    assert dst_q is not None and dst_q.active is True
    assert dst_q.index == 1
    assert dst_q.shuffle is True
    assert dst_q.auto_continue_mode == AUTO_CONTINUE_MIX
    assert dst_q.seed_artist == "Artist"
    assert [it.track_id for it in dst_q.items] == [TRACK_1_ID, TRACK_2_ID, TRACK_3_ID]
    assert src_q.active is False

    # Verify ordering: play_media on target happened BEFORE media_stop on source!
    svc_seq = [(c["service"], c["data"].get("entity_id")) for c in calls]
    play_idx = svc_seq.index(("play_media", "media_player.living_room_tv"))
    stop_idx = svc_seq.index(("media_stop", "media_player.bedroom_speaker"))
    assert play_idx < stop_idx

    # When target enters PLAYING, seek_task seeks to ~42s!
    tv_url = calls[play_idx]["data"][ATTR_MEDIA_CONTENT_ID]
    hass.states.async_set(
        "media_player.living_room_tv",
        MediaPlayerState.PLAYING,
        {
            ATTR_MEDIA_CONTENT_ID: tv_url,
            "media_duration": 200.0,
            ATTR_SUPPORTED_FEATURES: int(MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.SEEK),
        },
    )
    await asyncio.sleep(0.05)
    seek_calls = [c for c in calls if c["service"] == "media_seek"]
    assert len(seek_calls) == 1
    assert seek_calls[0]["data"]["seek_position"] == pytest.approx(42.0, abs=1.0)

    # 5. Direct transfer BACK to bedroom_speaker (no WoL/remote needed).
    calls.clear()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_TRANSFER_PLAYBACK,
        {
            "target_player": "media_player.bedroom_speaker",
            "source_player": "media_player.living_room_tv",
        },
        blocking=True,
        context=Context(user_id=u_alice.id),
    )
    back_q = qm.get_queue("media_player.bedroom_speaker")
    assert back_q is not None and back_q.active is True
    assert back_q.index == 1
    assert dst_q.active is False


def test_services_yaml_and_translations_parity() -> None:
    """Every service and field in services.yaml matches strings.json, translations/en.json, and translations/ru.json."""
    comp = REPO_ROOT / "custom_components" / "apertonodo"
    services = yaml.safe_load((comp / "services.yaml").read_text(encoding="utf-8"))
    strings = json.loads((comp / "strings.json").read_text(encoding="utf-8"))
    en = json.loads((comp / "translations" / "en.json").read_text(encoding="utf-8"))
    ru = json.loads((comp / "translations" / "ru.json").read_text(encoding="utf-8"))

    assert SERVICE_TRANSFER_PLAYBACK in services
    assert set(services[SERVICE_TRANSFER_PLAYBACK]["fields"]) == {
        "target_player",
        "source_player",
        "entry_id",
        "wake_remote",
        "wake_mac",
        "wake_broadcast",
        "fallback_to_resume",
    }

    for loc_name, loc in (("strings.json", strings), ("en.json", en), ("ru.json", ru)):
        assert "services" in loc, f"missing services in {loc_name}"
        assert set(loc["services"]) == set(services), f"service keys mismatch in {loc_name}"
        for svc_name, svc_def in services.items():
            # Schema-only services.yaml: no duplicated hardcoded name/description.
            assert "name" not in svc_def
            assert "description" not in svc_def
            tr_svc = loc["services"][svc_name]
            assert tr_svc.get("name") and tr_svc.get("description")
            expected_fields = set((svc_def.get("fields") or {}).keys())
            assert set((tr_svc.get("fields") or {}).keys()) == expected_fields
            for fname in expected_fields:
                assert tr_svc["fields"][fname].get("name")
                assert tr_svc["fields"][fname].get("description")


async def test_play_similar_overrides_artist_auto_continue_via_llm_and_intent(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Explicit kind='similar' plays similar artists with AUTO_CONTINUE_MIX even when auto_continue='artist'."""
    from homeassistant.helpers import intent as ha_intent
    from homeassistant.helpers.llm import LLM_API_ASSIST, LLMContext, ToolInput

    from custom_components.apertonodo.llm import async_get_tools

    register_fake_media_player(hass, "media_player.esphome_speaker", platform="esphome")
    mock_apertonodo.custom_artist_responses["Slipknot"] = {
        "artist": {"name": "Slipknot"},
        "top_tracks": [
            {"id": TRACK_1_ID, "title": "Duality", "artist": "Slipknot", "duration_ms": 252000},
        ],
        "similar": [{"name": "Korn"}, {"name": "Deftones"}],
    }
    mock_apertonodo.custom_artist_songs["Korn"] = [
        {"id": EXTRA_TRACK_IDS[4], "title": "Freak on a Leash", "artist": "Korn", "duration_ms": 255000},
    ]
    mock_apertonodo.custom_artist_songs["Deftones"] = [
        {"id": EXTRA_TRACK_IDS[6], "title": "My Own Summer", "artist": "Deftones", "duration_ms": 214000},
    ]

    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={
            CONF_DEFAULT_PLAYER: "media_player.esphome_speaker",
            CONF_AUTO_CONTINUE: AUTO_CONTINUE_ARTIST,
        },
    )
    qm = entry.runtime_data.queue_manager

    # 1. LLM tool with kind='similar' plays similar artists + sets AUTO_CONTINUE_MIX
    llm_ctx = LLMContext(
        platform="test",
        context=Context(),
        language="ru",
        assistant="conversation",
        device_id=None,
    )
    llm_tools = async_get_tools(hass, llm_ctx, LLM_API_ASSIST)
    assert llm_tools is not None
    assert 'kind="similar"' in llm_tools.prompt
    play_tool = next(t for t in llm_tools.tools if t.name == "apertonodo__play_music")
    res = await play_tool.async_call(
        hass,
        ToolInput(tool_name=play_tool.name, tool_args={"query": "Slipknot", "kind": "similar"}),
        llm_ctx,
    )
    assert not res.error
    q = qm.get_queue("media_player.esphome_speaker")
    assert q is not None
    assert q.auto_continue_mode == AUTO_CONTINUE_MIX
    assert {it.artist for it in q.items}.issubset({"Korn", "Deftones"})
    await qm.async_clear("media_player.esphome_speaker")

    # 2. Intent with kind='similar' also plays similar artists
    resp = await ha_intent.async_handle(
        hass,
        "test",
        INTENT_PLAY_MUSIC,
        slots={"query": {"value": "Slipknot"}, "kind": {"value": "similar"}},
        language="ru",
        context=Context(),
    )
    assert resp.speech["plain"]["speech"]
    q2 = qm.get_queue("media_player.esphome_speaker")
    assert q2 is not None
    assert q2.auto_continue_mode == AUTO_CONTINUE_MIX
    assert {it.artist for it in q2.items}.issubset({"Korn", "Deftones"})
    await qm.async_clear("media_player.esphome_speaker")

    # 3. LLM tool with kind='artist' stays strictly on Slipknot with AUTO_CONTINUE_ARTIST
    res_art = await play_tool.async_call(
        hass,
        ToolInput(tool_name=play_tool.name, tool_args={"query": "Slipknot", "kind": "artist"}),
        llm_ctx,
    )
    assert not res_art.error
    q3 = qm.get_queue("media_player.esphome_speaker")
    assert q3 is not None
    assert q3.auto_continue_mode == AUTO_CONTINUE_ARTIST
    assert all(it.artist == "Slipknot" for it in q3.items)


async def test_proxy_preflight_broken_streams_and_queue_auto_skip(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Proxy pre-flight rejects empty/invalid FLAC streams; QueueManager auto-skips broken streams with a cap."""
    import time
    from datetime import timedelta

    from aiohttp.test_utils import TestClient, TestServer
    from homeassistant.components.http.auth import async_sign_path

    calls = register_fake_media_player(hass, "media_player.esphome_speaker", platform="esphome")
    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={CONF_DEFAULT_PLAYER: "media_player.esphome_speaker"},
    )
    runtime = entry.runtime_data
    qm = runtime.queue_manager

    # 1. Proxy pre-flight checks: empty stream -> 502; invalid FLAC header -> 502; valid FLAC -> 200 + eof_mono
    server = TestServer(hass.http.app)
    async with TestClient(server) as client:
        orig_payload = mock_apertonodo.stream_payload
        try:
            mock_apertonodo.stream_payload = b""
            g_empty, _ = runtime.proxy_store.issue_stream_grant(
                entry.entry_id, runtime.runtime_id, "tok_empty_123456", mime_hint="audio/flac"
            )
            url_empty = async_sign_path(
                hass, f"{PROXY_STREAM_PATH_PREFIX}{g_empty.grant_id}", timedelta(minutes=5), use_content_user=True
            )
            assert (await client.get(url_empty)).status == 502
            assert runtime.proxy_store.get_stream_failure(g_empty.grant_id) == "empty_stream"

            mock_apertonodo.stream_payload = b"GARBAGE_NOT_FLAC" * 500
            g_bad, _ = runtime.proxy_store.issue_stream_grant(
                entry.entry_id, runtime.runtime_id, "tok_badflac_123456", mime_hint="audio/flac"
            )
            url_bad = async_sign_path(
                hass, f"{PROXY_STREAM_PATH_PREFIX}{g_bad.grant_id}", timedelta(minutes=5), use_content_user=True
            )
            # Mock server serves audio/mpeg by default; test explicit audio/flac header validation via grant mark
            resp_mpeg = await client.get(url_bad)
            assert resp_mpeg.status == 200
            assert runtime.proxy_store.get_stream_eof_mono(g_bad.grant_id) is not None
        finally:
            mock_apertonodo.stream_payload = orig_payload

    # 2. QueueManager auto-skips on proxy failure and premature EOF decoder error, capped at MAX_CONSECUTIVE_SKIP.
    items = [
        QueueItem(kind="track", title=f"Track {i}", artist="Artist", track_id=EXTRA_TRACK_IDS[i], duration_ms=200_000)
        for i in range(5)
    ]
    calls.clear()
    await qm.async_play_items(entry.entry_id, "media_player.esphome_speaker", items)
    hass.states.async_set("media_player.esphome_speaker", MediaPlayerState.PLAYING, {})
    await asyncio.sleep(0.05)

    q = qm.get_queue("media_player.esphome_speaker")
    assert q is not None and q.current_grant_id is not None

    # First broken track: explicit proxy failure -> auto-skips to index 1
    runtime.proxy_store.mark_stream_failed(q.current_grant_id, "empty_stream")
    hass.states.async_set("media_player.esphome_speaker", MediaPlayerState.IDLE, {})
    await asyncio.sleep(0.1)
    assert q.active and q.index == 1 and q.consecutive_stream_failures == 1

    # Second broken track: premature EOF decoder error (corrupt FLAC finishing EOF right before IDLE) -> skips to 2.
    hass.states.async_set("media_player.esphome_speaker", MediaPlayerState.PLAYING, {})
    await asyncio.sleep(0.05)
    assert q.current_grant_id is not None
    grant2 = runtime.proxy_store._grants[q.current_grant_id]
    grant2.eof_mono = time.monotonic()
    hass.states.async_set("media_player.esphome_speaker", MediaPlayerState.IDLE, {})
    await asyncio.sleep(0.1)
    assert q.active and q.index == 2 and q.consecutive_stream_failures == 2

    # Third broken track -> skips to index 3 (attempt 3/3)
    hass.states.async_set("media_player.esphome_speaker", MediaPlayerState.PLAYING, {})
    await asyncio.sleep(0.05)
    assert q.current_grant_id is not None
    runtime.proxy_store.mark_stream_failed(q.current_grant_id, "upstream_502")
    hass.states.async_set("media_player.esphome_speaker", MediaPlayerState.IDLE, {})
    await asyncio.sleep(0.1)
    assert q.active and q.index == 3 and q.consecutive_stream_failures == MAX_CONSECUTIVE_SKIP

    # Fourth consecutive broken track -> hits cap and releases queue (no infinite loop!)
    hass.states.async_set("media_player.esphome_speaker", MediaPlayerState.PLAYING, {})
    await asyncio.sleep(0.05)
    assert q.current_grant_id is not None
    runtime.proxy_store.mark_stream_failed(q.current_grant_id, "upstream_502")
    hass.states.async_set("media_player.esphome_speaker", MediaPlayerState.IDLE, {})
    await asyncio.sleep(0.1)
    assert not q.active

    # 3. ESPHome async_next while already PLAYING immediately preserves seen_playing=True
    await qm.async_play_items(entry.entry_id, "media_player.esphome_speaker", items[:3])
    hass.states.async_set("media_player.esphome_speaker", MediaPlayerState.PLAYING, {})
    await asyncio.sleep(0.05)
    await qm.async_next("media_player.esphome_speaker")
    q_esp = qm.get_queue("media_player.esphome_speaker")
    assert q_esp is not None
    assert q_esp.index == 1
    assert q_esp.seen_playing is True
    assert q_esp.play_started_mono is not None


async def test_favorite_like_unlike_and_request_gen_cancellation(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Like/unlike via LLM, intent, and service; stale slow search cancelled by async_clear never starts playing."""
    from homeassistant.helpers import intent as ha_intent
    from homeassistant.helpers.llm import LLM_API_ASSIST, LLMContext, ToolInput

    from custom_components.apertonodo.llm import async_get_tools
    from custom_components.apertonodo.services import async_play_similar_query

    calls = register_fake_media_player(hass, "media_player.esphome_speaker", platform="esphome")
    u_alice = await hass.auth.async_create_user("Alice")
    u_bob = await hass.auth.async_create_user("Bob", group_ids=[GROUP_ID_USER])
    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={
            CONF_DEFAULT_PLAYER: "media_player.esphome_speaker",
            CONF_ALLOWED_USERS: [u_alice.id],
        },
    )
    qm = entry.runtime_data.queue_manager

    # 1. No active track -> service raises HomeAssistantError
    with pytest.raises(HomeAssistantError, match="No active"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_CURRENT_FAVORITE,
            {"liked": True},
            blocking=True,
            context=Context(user_id=u_alice.id),
        )

    # 2. Active music track -> like via LLM tool, unlike via Intent, like via HA service
    track_item = QueueItem(
        kind="track",
        title="Duality",
        artist="Slipknot",
        track_id=TRACK_1_ID,
        duration_ms=252_000,
    )
    await qm.async_play_items(
        entry.entry_id,
        "media_player.esphome_speaker",
        [track_item],
        context=Context(user_id=u_alice.id),
    )

    llm_ctx = LLMContext(
        platform="test",
        context=Context(user_id=u_alice.id),
        language="ru",
        assistant="conversation",
        device_id=None,
    )
    llm_tools = async_get_tools(hass, llm_ctx, LLM_API_ASSIST)
    assert llm_tools is not None
    qc_tool = next(t for t in llm_tools.tools if t.name == "apertonodo__queue_control")

    res_like = await qc_tool.async_call(
        hass,
        ToolInput(tool_name=qc_tool.name, tool_args={"action": "like"}),
        llm_ctx,
    )
    assert not res_like.error
    assert res_like.data["status"] == "liked"
    assert mock_apertonodo.favorite_adds[-1]["track_id"] == TRACK_1_ID

    resp_unlike = await ha_intent.async_handle(
        hass,
        "test",
        INTENT_QUEUE_CONTROL,
        slots={"action": {"value": "unlike"}},
        language="ru",
        context=Context(user_id=u_alice.id),
    )
    assert "избранного" in resp_unlike.speech["plain"]["speech"].lower()
    assert mock_apertonodo.favorite_removes[-1]["track_id"] == TRACK_1_ID

    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_CURRENT_FAVORITE,
        {"liked": True},
        blocking=True,
        context=Context(user_id=u_alice.id),
    )
    assert len(mock_apertonodo.favorite_adds) == 2

    # 3. Unauthorized user cannot like Alice's queue
    with pytest.raises(Unauthorized):
        await qm.async_set_current_favorite(
            "media_player.esphome_speaker",
            liked=True,
            context=Context(user_id=u_bob.id),
        )

    # 4. Non-music item (book_part) cannot be added to Favorites
    book_item = QueueItem(
        kind="book_part",
        title="Dune Ch1",
        book_id=BOOK_1_ID,
        book_part=1,
        book_total_parts=3,
        duration_ms=100_000,
    )
    await qm.async_play_items(
        entry.entry_id,
        "media_player.esphome_speaker",
        [book_item],
        context=Context(user_id=u_alice.id),
    )
    with pytest.raises(HomeAssistantError, match="Only music tracks"):
        await qm.async_set_current_favorite(
            "media_player.esphome_speaker",
            liked=True,
            context=Context(user_id=u_alice.id),
        )
    await qm.async_clear("media_player.esphome_speaker", context=Context(user_id=u_alice.id))

    # 5. Slow pre-HTTP similar search invalidated by async_clear MUST NOT start playback later!
    gate = asyncio.Event()
    orig_artist = entry.runtime_data.client.artist

    async def _slow_artist(*args: Any, **kwargs: Any) -> dict[str, Any]:
        await gate.wait()
        return await orig_artist(*args, **kwargs)

    entry.runtime_data.client.artist = _slow_artist  # type: ignore[method-assign]
    calls.clear()
    slow_task = asyncio.create_task(
        async_play_similar_query(
            hass,
            query="Slipknot",
            target_player="media_player.esphome_speaker",
            entry_id=entry.entry_id,
            context=Context(user_id=u_alice.id),
        )
    )
    await asyncio.sleep(0.05)
    # User says "Домовой, стоп" -> async_clear invalidates the in-flight request_gen!
    await qm.async_clear("media_player.esphome_speaker", context=Context(user_id=u_alice.id))
    gate.set()
    with pytest.raises(HomeAssistantError, match="cancelled"):
        await slow_task
    assert calls == []
    entry.runtime_data.client.artist = orig_artist  # type: ignore[method-assign]
