"""Tests for MediaSource, Services, Intents, Wrapper ACL isolation, Diagnostics allowlist, and Sentences."""

from __future__ import annotations

import pytest
import yaml
from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.components.media_player import (
    ATTR_MEDIA_CONTENT_ID,
    BrowseError,
    MediaPlayerEntityFeature,
)
from homeassistant.components.media_player import DOMAIN as MEDIA_PLAYER_DOMAIN
from homeassistant.components.media_source.models import MediaSourceItem
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import Context, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import intent

from custom_components.apertonodo.const import (
    AUTH_MODE_BEARER,
    CONF_ALLOW_AUTOMATIONS,
    CONF_ALLOWED_USERS,
    CONF_AUTH_MODE,
    CONF_BASE_URL,
    CONF_DEFAULT_PLAYER,
    CONF_DEVICE_NAME,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
    CONF_WRAPPED_PLAYERS,
    DOMAIN,
    INTENT_PLAY_AUDIOBOOK,
    INTENT_PLAY_MUSIC,
    INTENT_PLAY_PODCAST,
    INTENT_QUEUE_CONTROL,
    SERVICE_CLEAR_QUEUE,
    SERVICE_NEXT_TRACK,
    SERVICE_PLAY_AUDIOBOOK,
    SERVICE_PLAY_SEARCH,
)
from custom_components.apertonodo.diagnostics import async_get_config_entry_diagnostics
from custom_components.apertonodo.media_source import ApertonodoMediaSource

from .conftest import (
    REPO_ROOT,
    TRACK_1_ID,
    USER_1_ID,
    VALID_BEARER_1,
    MockApertonodoServer,
    register_fake_media_player,
)


async def _add_user_entry(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    username: str,
    password: str,
    options: dict | None = None,
):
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
        {CONF_USERNAME: username, "password": password, CONF_DEVICE_NAME: "HA"},
    )
    assert res["type"] is FlowResultType.CREATE_ENTRY
    entry = res["result"]
    if options:
        hass.config_entries.async_update_entry(entry, options=options)
        await hass.async_block_till_done()
    return entry


async def test_media_source_pure_resolve_feature_flags_and_strict_no_ws_acl(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """MediaSource hides disabled features, omits raw RSS URLs, never mutates queue, enforces no-WS ACL."""
    mock_apertonodo.features = {"books": False, "podcasts": True}
    u1 = await hass.auth.async_create_user("Alice")
    shared_entry = await _add_user_entry(hass, mock_apertonodo, "alice", "secret123")
    private_entry = await _add_user_entry(
        hass,
        mock_apertonodo,
        "bob",
        "secret456",
        options={CONF_ALLOWED_USERS: [u1.id], CONF_ALLOW_AUTOMATIONS: True},
    )
    ms = ApertonodoMediaSource(hass)

    # Without an active WebSocket user, private_entry MUST be hidden even with allow_automations=True!
    root = await ms.async_browse_media(MediaSourceItem(hass, DOMAIN, "", None))
    assert root.identifier == shared_entry.entry_id
    with pytest.raises(BrowseError):
        await ms.async_browse_media(MediaSourceItem(hass, DOMAIN, private_entry.entry_id, None))

    child_ids = [c.identifier for c in (root.children or [])]
    assert f"{shared_entry.entry_id}/favorites" in child_ids
    assert f"{shared_entry.entry_id}/podcasts" in child_ids
    assert f"{shared_entry.entry_id}/books" not in child_ids

    # Browse podcasts -> subscriptions -> feed -> episode: NO raw RSS URL in identifier!
    subs = await ms.async_browse_media(
        MediaSourceItem(hass, DOMAIN, f"{shared_entry.entry_id}/podcasts/subscriptions", None)
    )
    feed_id = subs.children[0].identifier
    assert "feeds.example.com" not in feed_id
    eps = await ms.async_browse_media(MediaSourceItem(hass, DOMAIN, feed_id, None))
    assert "cdn.example.com" not in eps.children[0].identifier

    # Pure resolve returns PlayMedia without mutating QueueManager!
    resolved_track = await ms.async_resolve_media(
        MediaSourceItem(hass, DOMAIN, f"{shared_entry.entry_id}/track/{TRACK_1_ID}", None)
    )
    assert "authSig=" in resolved_track.url
    assert shared_entry.runtime_data.queue_manager.active_queue_count() == 0


async def test_cross_account_queue_isolation_across_services_intents_and_wrapper(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """User B CANNOT next/clear/stop User A's active queue via services, intents, OR wrapper media_player."""
    register_fake_media_player(hass, "media_player.demo_tv", platform="cast")
    u1 = await hass.auth.async_create_user("Alice")
    u2 = await hass.auth.async_create_user("Bob", group_ids=[GROUP_ID_USER])

    e1 = await _add_user_entry(
        hass,
        mock_apertonodo,
        "alice",
        "secret123",
        options={
            CONF_DEFAULT_PLAYER: "media_player.demo_tv",
            CONF_WRAPPED_PLAYERS: ["media_player.demo_tv"],
            CONF_ALLOWED_USERS: [u1.id],
        },
    )
    e2 = await _add_user_entry(
        hass,
        mock_apertonodo,
        "bob",
        "secret456",
        options={
            CONF_DEFAULT_PLAYER: "media_player.demo_tv",
            CONF_WRAPPED_PLAYERS: ["media_player.demo_tv"],
            CONF_ALLOWED_USERS: [u2.id],
        },
    )

    # Alice starts his private queue on shared TV
    await hass.services.async_call(
        DOMAIN,
        SERVICE_PLAY_SEARCH,
        {"query": "Slipknot"},
        blocking=True,
        context=Context(user_id=u1.id),
    )
    q = e1.runtime_data.queue_manager.get_queue("media_player.demo_tv")
    assert q is not None and q.active and q.entry_id == e1.entry_id
    initial_index = q.index

    # 1. Service: Bob CANNOT call next_track or clear_queue on Alice's active queue!
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_NEXT_TRACK,
            {"target_player": "media_player.demo_tv"},
            blocking=True,
            context=Context(user_id=u2.id),
        )
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_CLEAR_QUEUE,
            {"target_player": "media_player.demo_tv"},
            blocking=True,
            context=Context(user_id=u2.id),
        )

    # 2. Intent: Bob CANNOT skip Alice's queue or read his next track title!
    resp = await intent.async_handle(
        hass,
        "test",
        INTENT_QUEUE_CONTROL,
        {"action": {"value": "next"}},
        language="ru",
        context=Context(user_id=u2.id),
    )
    speech = resp.speech["plain"]["speech"].lower()
    assert "нет доступа" in speech
    assert "before i forget" not in speech
    assert q.index == initial_index and q.active

    # 3. Wrapper: Bob's wrapper MUST hide Alice's metadata AND block pause/play/seek/play_media/next/stop/turn_off!
    from homeassistant.helpers.entity_component import DATA_INSTANCES

    hass.states.async_set(
        "media_player.demo_tv",
        "playing",
        {
            "media_title": "Duality",
            "media_artist": "Slipknot",
            "media_album_name": "Vol. 3",
            "media_duration": 252,
            "media_position": 40,
            "media_position_updated_at": "2026-12-10T20:00:00+00:00",
        },
    )

    mp_comp = hass.data[DATA_INSTANCES][MEDIA_PLAYER_DOMAIN]
    ent_reg = er.async_get(hass)
    bob_wrapper_id = next(
        e.entity_id
        for e in ent_reg.entities.values()
        if e.platform == DOMAIN and e.domain == MEDIA_PLAYER_DOMAIN and e.config_entry_id == e2.entry_id
    )
    bob_wrapper = mp_comp.get_entity(bob_wrapper_id)
    assert bob_wrapper is not None
    assert bob_wrapper.media_title is None
    assert bob_wrapper.media_artist is None
    assert bob_wrapper.media_album_name is None
    assert bob_wrapper.media_duration is None
    assert bob_wrapper.media_position is None
    assert bob_wrapper.media_position_updated_at is None

    bob_wrapper.async_set_context(Context(user_id=u2.id))
    for coro in (
        bob_wrapper.async_media_next_track(),
        bob_wrapper.async_media_stop(),
        bob_wrapper.async_turn_off(),
        bob_wrapper.async_media_pause(),
        bob_wrapper.async_media_play(),
        bob_wrapper.async_media_play_pause(),
        bob_wrapper.async_media_seek(10.0),
        bob_wrapper.async_play_media("music", "https://example.com/hijack.mp3"),
    ):
        with pytest.raises(Unauthorized):
            await coro
    assert q.active and q.index == initial_index

    # Deterministic takeover test: if user B takes ownership between wrapper A's release and delegate,
    # wrapper A MUST abort physical stop/turn_off with Unauthorized and still persist A's snapshot!
    alice_wrapper_id = next(
        e.entity_id
        for e in ent_reg.entities.values()
        if e.platform == DOMAIN and e.domain == MEDIA_PLAYER_DOMAIN and e.config_entry_id == e1.entry_id
    )
    alice_wrapper = mp_comp.get_entity(alice_wrapper_id)
    assert alice_wrapper is not None
    q.accumulated_play_ms = 35_000  # Trigger history persistence on stop
    qm = e1.runtime_data.queue_manager
    orig_release = qm.async_release_for_wrapper_command

    async def _release_then_bob_takes_over(*args, **kwargs):
        snap = await orig_release(*args, **kwargs)
        # User B (Bob) immediately takes ownership of the TV before A delegates media_stop!
        await hass.services.async_call(
            DOMAIN,
            SERVICE_PLAY_SEARCH,
            {"query": "Slipknot"},
            blocking=True,
            context=Context(user_id=u2.id),
        )
        return snap

    qm.async_release_for_wrapper_command = _release_then_bob_takes_over  # type: ignore[method-assign]
    mp_calls = hass.data["_fake_mp_calls"]
    mp_calls.clear()
    alice_wrapper.async_set_context(Context(user_id=u1.id))
    try:
        with pytest.raises(Unauthorized):
            await alice_wrapper.async_media_stop()
    finally:
        qm.async_release_for_wrapper_command = orig_release  # type: ignore[method-assign]

    # Physical TV MUST NOT have received media_stop while Bob owns it, yet Alice's history persisted!
    assert not any(c["service"] == "media_stop" for c in mp_calls)
    assert qm.get_queue("media_player.demo_tv").entry_id == e2.entry_id
    assert len(mock_apertonodo.history_posts) == 1

    # Overlapping ACL / shared household takeover test for BOTH media_stop AND turn_off:
    # Even when user u1 has ACL to BOTH entries (shared), wrapper A MUST NOT send stop or turn_off
    # once account B takes ownership during A's command!
    shared_wrap_opts = {
        CONF_DEFAULT_PLAYER: "media_player.demo_tv",
        CONF_WRAPPED_PLAYERS: ["media_player.demo_tv"],
        CONF_ALLOWED_USERS: [],
    }
    hass.config_entries.async_update_entry(e1, options=shared_wrap_opts)
    hass.config_entries.async_update_entry(e2, options=shared_wrap_opts)
    await hass.async_block_till_done()

    alice_wrapper = mp_comp.get_entity(alice_wrapper_id)
    assert alice_wrapper is not None
    qm = e1.runtime_data.queue_manager

    for cmd_name, method_name in (("media_stop", "async_media_stop"), ("turn_off", "async_turn_off")):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_PLAY_SEARCH,
            {"query": "Slipknot", "entry_id": e1.entry_id},
            blocking=True,
            context=Context(user_id=u1.id),
        )
        orig_rel = qm.async_release_for_wrapper_command

        async def _rel_then_b_takes_over(*args, _orig=orig_rel, **kwargs):
            res = await _orig(*args, **kwargs)
            await hass.services.async_call(
                DOMAIN,
                SERVICE_PLAY_SEARCH,
                {"query": "Slipknot", "entry_id": e2.entry_id},
                blocking=True,
                context=Context(user_id=u1.id),
            )
            return res

        qm.async_release_for_wrapper_command = _rel_then_b_takes_over  # type: ignore[method-assign]
        mp_calls.clear()
        alice_wrapper.async_set_context(Context(user_id=u1.id))
        try:
            await getattr(alice_wrapper, method_name)()
        finally:
            qm.async_release_for_wrapper_command = orig_rel  # type: ignore[method-assign]

        assert not any(c["service"] == cmd_name for c in mp_calls)
        active_q = qm.get_queue("media_player.demo_tv")
        assert active_q is not None and active_q.active and active_q.entry_id == e2.entry_id

    # 4. Two shared entries with no default_account -> MUST NOT silently pick first
    with pytest.raises(HomeAssistantError, match="Multiple Apertonodo accounts"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_PLAY_SEARCH,
            {"query": "Slipknot"},
            blocking=True,
            context=Context(user_id=u1.id),
        )


async def test_russian_intents_ambiguity_context_sentences_and_resume_podcast_book(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Intents check ambiguity, propagate Context, resume podcasts/books; Russian sentences map playlist properly."""
    sentences = yaml.safe_load((REPO_ROOT / "docs" / "custom_sentences_ru.yaml").read_text(encoding="utf-8"))
    music_blocks = sentences["intents"][INTENT_PLAY_MUSIC]["data"]
    playlist_block = next(b for b in music_blocks if any("плейлист" in s for s in b["sentences"]))
    assert playlist_block["slots"]["kind"] == "playlist"

    calls = register_fake_media_player(hass, "media_player.tv_living", friendly_name="Телевизор Зал", platform="cast")
    register_fake_media_player(hass, "media_player.tv_bedroom", friendly_name="Телевизор Спальня", platform="cast")
    u1 = await hass.auth.async_create_user("Alice")
    await _add_user_entry(
        hass,
        mock_apertonodo,
        "alice",
        "secret123",
        options={CONF_DEFAULT_PLAYER: "media_player.tv_living", CONF_ALLOWED_USERS: [u1.id]},
    )

    resp_amb = await intent.async_handle(
        hass,
        "test",
        INTENT_PLAY_MUSIC,
        {"query": {"value": "Slipknot"}, "target_player": {"value": "Телевизор"}},
        language="ru",
        context=Context(user_id=u1.id),
    )
    assert "несколько плееров" in resp_amb.speech["plain"]["speech"].lower()
    assert calls == []

    resp_ok = await intent.async_handle(
        hass,
        "test",
        INTENT_PLAY_MUSIC,
        {"query": {"value": "Slipknot"}},
        language="ru",
        context=Context(user_id=u1.id),
    )
    assert "включаю" in resp_ok.speech["plain"]["speech"].lower()
    assert calls[0]["context_user_id"] == u1.id

    resp_pod = await intent.async_handle(
        hass, "test", INTENT_PLAY_PODCAST, {}, language="ru", context=Context(user_id=u1.id)
    )
    assert "halfway.mp3" in calls[-1]["data"][ATTR_MEDIA_CONTENT_ID]
    assert "подкаст" in resp_pod.speech["plain"]["speech"].lower()

    resp_book = await intent.async_handle(
        hass, "test", INTENT_PLAY_AUDIOBOOK, {}, language="ru", context=Context(user_id=u1.id)
    )
    assert "Part 2" in resp_book.speech["plain"]["speech"]


async def test_wrapper_features_and_strict_allowlist_diagnostics_zero_pii(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Wrapper mirrors real features only; diagnostics & sensors omit username, user_id, ACL IDs, token, title."""
    register_fake_media_player(
        hass,
        "media_player.simple_speaker",
        friendly_name="Kitchen Speaker",
        platform="cast",
        features=int(
            MediaPlayerEntityFeature.PLAY | MediaPlayerEntityFeature.PAUSE | MediaPlayerEntityFeature.PLAY_MEDIA
        ),
    )
    u1 = await hass.auth.async_create_user("Alice")
    entry = await _add_user_entry(
        hass,
        mock_apertonodo,
        "alice",
        "secret123",
        options={
            CONF_DEFAULT_PLAYER: "media_player.simple_speaker",
            CONF_WRAPPED_PLAYERS: ["media_player.simple_speaker"],
            CONF_ALLOWED_USERS: [u1.id],
        },
    )

    ent_reg = er.async_get(hass)
    wrapper_id = next(
        e.entity_id for e in ent_reg.entities.values() if e.platform == DOMAIN and e.domain == "media_player"
    )
    w_feats = int(hass.states.get(wrapper_id).attributes["supported_features"])
    assert not (w_feats & MediaPlayerEntityFeature.SEEK)
    assert w_feats & MediaPlayerEntityFeature.NEXT_TRACK

    await hass.services.async_call(DOMAIN, SERVICE_PLAY_AUDIOBOOK, {}, blocking=True, context=Context(user_id=u1.id))

    # Diagnostic allowlist check: ZERO leakage of username, user_id, ACL user IDs, bearer token, or book title!
    diag_str = str(await async_get_config_entry_diagnostics(hass, entry))
    for secret in ("alice", USER_1_ID, u1.id, VALID_BEARER_1, "Dune", "authSig"):
        assert secret not in diag_str

    for st in hass.states.async_all("sensor"):
        if st.entity_id.startswith("sensor.apertonodo"):
            serialized = f"{st.state} {st.attributes} {st.name}"
            for secret in ("alice", USER_1_ID, u1.id, VALID_BEARER_1, "Dune", "authSig"):
                assert secret not in serialized
