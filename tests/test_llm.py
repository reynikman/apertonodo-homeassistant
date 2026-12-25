"""Tests for native Home Assistant LLM tools platform (llm.py), ACL, queue permissions, and voice_aliases."""

from __future__ import annotations

import json

import probatio
import pytest
from homeassistant.auth.const import GROUP_ID_READ_ONLY, GROUP_ID_USER
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import intent as ha_intent
from homeassistant.helpers import llm as ha_llm
from homeassistant.helpers.llm import LLM_API_ASSIST, LLMContext, ToolInput

from custom_components.apertonodo.const import (
    AUTO_CONTINUE_OFF,
    CONF_ALLOW_AUTOMATIONS,
    CONF_ALLOWED_USERS,
    CONF_AUTO_CONTINUE,
    CONF_DEFAULT_ACCOUNT,
    CONF_DEFAULT_PLAYER,
    CONF_VOICE_ALIASES,
    DOMAIN,
    INTENT_QUEUE_CONTROL,
    SERVICE_CLEAR_QUEUE,
    SERVICE_NEXT_TRACK,
)
from custom_components.apertonodo.llm import (
    ApertonodoPlayMusicTool,
    async_get_tools,
)

from .conftest import (
    USER_1_ID,
    USER_2_ID,
    VALID_BEARER_1,
    VALID_BEARER_2,
    MockApertonodoServer,
    register_fake_media_player,
    setup_apertonodo_entry,
)


def _make_llm_ctx(
    context: Context | None,
    *,
    language: str = "en",
) -> LLMContext:
    return LLMContext(
        platform="conversation",
        context=context,
        language=language,
        assistant="conversation",
        device_id=None,
    )


@pytest.mark.asyncio
async def test_llm_discovery_via_real_assist_api_and_zero_pii_in_openapi_schemas(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """AssistAPI discovers all 5 tools and real OpenAPI JSON Schemas + prompt leak zero PII/titles/aliases."""
    register_fake_media_player(hass, "media_player.demo_tv", platform="cast")
    alias_marker_a = "secretaliasalpha"
    alias_marker_b = "secretaliasbeta"
    user_marker_a = "useralpha99"
    user_marker_b = "userbeta88"
    title_marker_a = "RenamedTitleGamma77"

    e1 = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        username=user_marker_a,
        user_id=USER_1_ID,
        token=VALID_BEARER_1,
        options={
            CONF_DEFAULT_PLAYER: "media_player.demo_tv",
            CONF_ALLOW_AUTOMATIONS: True,
            CONF_DEFAULT_ACCOUNT: True,
            CONF_VOICE_ALIASES: [alias_marker_a],
        },
    )
    hass.config_entries.async_update_entry(e1, title=title_marker_a)
    await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        username=user_marker_b,
        user_id=USER_2_ID,
        token=VALID_BEARER_2,
        options={
            CONF_DEFAULT_PLAYER: "media_player.demo_tv",
            CONF_ALLOW_AUTOMATIONS: True,
            CONF_VOICE_ALIASES: [alias_marker_b],
        },
    )

    speaker_ctx = _make_llm_ctx(Context(user_id=None), language="en")
    api = await ha_llm.async_get_api(hass, LLM_API_ASSIST, speaker_ctx)
    apertonodo_tools = {t.name: t for t in api.tools if t.name.startswith("apertonodo__")}
    assert set(apertonodo_tools) == {
        "apertonodo__play_music",
        "apertonodo__play_favorites",
        "apertonodo__play_podcast",
        "apertonodo__play_audiobook",
        "apertonodo__queue_control",
        "apertonodo__seek",
        "apertonodo__now_playing",
        "apertonodo__transfer_playback",
    }

    # Export real OpenAPI JSON Schemas via probatio.to_openapi (actual format sent to LLMs).
    openapi_schemas = {
        name: probatio.to_openapi(tool.parameters, custom_serializer=api.custom_serializer)
        for name, tool in apertonodo_tools.items()
    }
    assert "account" in openapi_schemas["apertonodo__play_music"]["properties"]
    assert "enum" not in openapi_schemas["apertonodo__play_music"]["properties"]["account"]

    prompt_lower = (api.api_prompt or "").lower()
    schema_json = json.dumps(openapi_schemas, ensure_ascii=False).lower()
    desc_dump = " ".join(f"{t.title} {t.description}" for t in apertonodo_tools.values()).lower()
    combined = f"{prompt_lower}\n{schema_json}\n{desc_dump}"
    for forbidden in (
        alias_marker_a,
        alias_marker_b,
        user_marker_a,
        user_marker_b,
        title_marker_a.lower(),
        "media_player.demo_tv",
    ):
        assert forbidden not in combined

    # Non-Assist API returns None; missing Context returns None.
    assert async_get_tools(hass, speaker_ctx, "other_api") is None
    assert async_get_tools(hass, _make_llm_ctx(None, language="en"), LLM_API_ASSIST) is None


@pytest.mark.asyncio
async def test_llm_fail_closed_missing_context_authenticated_override_and_post_issue_acl_revocation(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Missing Context, authenticated override, and post-issue ACL revocation make zero backend/HA calls."""
    calls = register_fake_media_player(hass, "media_player.demo_tv", platform="cast")
    u1 = await hass.auth.async_create_user("User One")
    u2 = await hass.auth.async_create_user("User Two", group_ids=[GROUP_ID_USER])

    e1 = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        username="alpha",
        user_id=USER_1_ID,
        token=VALID_BEARER_1,
        options={
            CONF_DEFAULT_PLAYER: "media_player.demo_tv",
            CONF_ALLOWED_USERS: [u1.id],
            CONF_ALLOW_AUTOMATIONS: False,
            CONF_VOICE_ALIASES: ["first"],
        },
    )
    await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        username="beta",
        user_id=USER_2_ID,
        token=VALID_BEARER_2,
        options={
            CONF_DEFAULT_PLAYER: "media_player.demo_tv",
            CONF_ALLOWED_USERS: [u2.id],
            CONF_ALLOW_AUTOMATIONS: False,
            CONF_VOICE_ALIASES: ["second"],
        },
    )

    reqs_before = len(mock_apertonodo.requests)

    # 1. Missing Context (context=None) fails closed even if tool instance is invoked directly.
    direct_tool = ApertonodoPlayMusicTool(allow_account_select=True)
    res_no_ctx = await direct_tool.async_call(
        hass,
        ToolInput(tool_name=direct_tool.name, tool_args={"query": "Alpha"}),
        _make_llm_ctx(None, language="en"),
    )
    assert res_no_ctx.error is True
    assert res_no_ctx.data["status"] == "denied"
    assert calls == []
    assert len(mock_apertonodo.requests) == reqs_before

    # 2. Authenticated u1 does NOT get `account` in OpenAPI schema, and out-of-schema `account` is REJECTED.
    u1_ctx = _make_llm_ctx(Context(user_id=u1.id), language="en")
    u1_bundle = async_get_tools(hass, u1_ctx, LLM_API_ASSIST)
    assert u1_bundle is not None
    play_tool = next(t for t in u1_bundle.tools if t.name == "apertonodo__play_music")
    u1_schema = probatio.to_openapi(play_tool.parameters)
    assert "account" not in u1_schema.get("properties", {})

    res_override = await play_tool.async_call(
        hass,
        ToolInput(tool_name=play_tool.name, tool_args={"query": "Alpha", "account": "second"}),
        u1_ctx,
    )
    assert res_override.error is True
    assert res_override.data["status"] == "denied"
    assert calls == []
    assert len(mock_apertonodo.requests) == reqs_before

    # 3. Revoke u1 ACL AFTER tool was already issued -> zero HA calls, zero backend calls, no queue created.
    hass.config_entries.async_update_entry(
        e1,
        options={**e1.options, CONF_ALLOWED_USERS: [u2.id]},
    )
    await hass.async_block_till_done()
    reqs_before_revoke = len(mock_apertonodo.requests)
    res_revoked = await play_tool.async_call(
        hass,
        ToolInput(tool_name=play_tool.name, tool_args={"query": "Alpha"}),
        u1_ctx,
    )
    assert res_revoked.error is True
    assert calls == []
    assert len(mock_apertonodo.requests) == reqs_before_revoke
    assert e1.runtime_data.queue_manager.get_queue("media_player.demo_tv") is None


@pytest.mark.asyncio
async def test_llm_speaker_aliases_collisions_restricted_indistinguishability_and_queue_isolation(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Speaker routing handles aliases, rejects username/title collisions & substrings, and isolates queues."""
    calls = register_fake_media_player(hass, "media_player.demo_tv", platform="cast")
    u_priv = await hass.auth.async_create_user("Private User")

    e_a = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        username="alpha",
        user_id=USER_1_ID,
        token=VALID_BEARER_1,
        options={
            CONF_DEFAULT_PLAYER: "media_player.demo_tv",
            CONF_ALLOW_AUTOMATIONS: True,
            CONF_DEFAULT_ACCOUNT: True,
            CONF_AUTO_CONTINUE: AUTO_CONTINUE_OFF,
            CONF_VOICE_ALIASES: ["alex", "sharedclash", "titleclash", "alpha"],
        },
    )
    e_b = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        username="sharedclash",
        user_id=USER_2_ID,
        token=VALID_BEARER_2,
        options={
            CONF_DEFAULT_PLAYER: "media_player.demo_tv",
            CONF_ALLOW_AUTOMATIONS: True,
            CONF_VOICE_ALIASES: ["sam"],
        },
    )
    hass.config_entries.async_update_entry(e_b, title="Apertonodo (TitleClash)")

    # Restricted third entry (allow_automations=False) MUST be invisible to anonymous speaker.
    await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        username="privateone",
        user_id="u-3333-3333",
        token=VALID_BEARER_1,
        options={
            CONF_DEFAULT_PLAYER: "media_player.demo_tv",
            CONF_ALLOWED_USERS: [u_priv.id],
            CONF_ALLOW_AUTOMATIONS: False,
            CONF_VOICE_ALIASES: ["hiddenalias"],
        },
    )

    speaker_ctx_en = _make_llm_ctx(Context(user_id=None), language="en")
    speaker_ctx_ru = _make_llm_ctx(Context(user_id=None), language="ru")
    bundle_en = async_get_tools(hass, speaker_ctx_en, LLM_API_ASSIST)
    bundle_ru = async_get_tools(hass, speaker_ctx_ru, LLM_API_ASSIST)
    assert bundle_en is not None and bundle_ru is not None
    assert "Apertonodo" in bundle_en.prompt
    assert "апертонодо" in bundle_ru.prompt.lower()

    tools = {t.name: t for t in bundle_en.tools}
    play_music = tools["apertonodo__play_music"]
    play_fav = tools["apertonodo__play_favorites"]
    play_pod = tools["apertonodo__play_podcast"]
    play_book = tools["apertonodo__play_audiobook"]
    q_ctrl = tools["apertonodo__queue_control"]

    # 1a. Cross-entry collision (alias of e_a == username of e_b) -> rejected as ambiguous, zero calls.
    res_clash_user = await play_music.async_call(
        hass,
        ToolInput(tool_name=play_music.name, tool_args={"query": "Alpha", "account": "sharedclash"}),
        speaker_ctx_en,
    )
    assert res_clash_user.error is True
    assert "unique voice alias" in res_clash_user.data["message"].lower()
    assert calls == []

    # 1b. Independent cross-entry collision (alias of e_a == inner title of e_b) -> rejected as ambiguous, zero calls.
    res_clash_title = await play_music.async_call(
        hass,
        ToolInput(tool_name=play_music.name, tool_args={"query": "Alpha", "account": "titleclash"}),
        speaker_ctx_en,
    )
    assert res_clash_title.error is True
    assert "unique voice alias" in res_clash_title.data["message"].lower()
    assert calls == []

    # 2. Substring MUST NOT match ("al" must not match "alex" or "alpha").
    res_sub = await play_music.async_call(
        hass,
        ToolInput(tool_name=play_music.name, tool_args={"query": "Alpha", "account": "al"}),
        speaker_ctx_en,
    )
    assert res_sub.error is True
    assert calls == []

    # 3. Restricted account error is IDENTICAL to nonexistent account error and never reflects input.
    res_hidden = await play_music.async_call(
        hass,
        ToolInput(tool_name=play_music.name, tool_args={"query": "Alpha", "account": "hiddenalias"}),
        speaker_ctx_ru,
    )
    res_missing = await play_music.async_call(
        hass,
        ToolInput(tool_name=play_music.name, tool_args={"query": "Alpha", "account": "doesnotexist"}),
        speaker_ctx_ru,
    )
    assert res_hidden.error is True and res_missing.error is True
    assert res_hidden.data == res_missing.data
    assert "hiddenalias" not in str(res_hidden.data)
    assert "doesnotexist" not in str(res_missing.data)
    assert calls == []

    # 4. Same-entry multi-field match ("alpha" is both alias and username on e_a) succeeds!
    res_ok = await play_music.async_call(
        hass,
        ToolInput(tool_name=play_music.name, tool_args={"query": "Alpha", "account": "ALPHA"}),
        speaker_ctx_en,
    )
    assert res_ok.error is not True
    assert res_ok.data["status"] == "playing"
    qm = e_a.runtime_data.queue_manager
    q_before = qm.get_queue("media_player.demo_tv")
    assert q_before is not None and q_before.entry_id == e_a.entry_id
    initial_items = [it.title for it in q_before.items]

    # 5. Queue isolation: e_b ("sam") CANNOT skip OR clear e_a's active queue!
    for foreign_action in ("next", "clear"):
        res_foreign = await q_ctrl.async_call(
            hass,
            ToolInput(tool_name=q_ctrl.name, tool_args={"action": foreign_action, "account": "sam"}),
            speaker_ctx_en,
        )
        assert res_foreign.error is True
        q_check = qm.get_queue("media_player.demo_tv")
        assert q_check is not None and q_check.active is True
        assert q_check.entry_id == e_a.entry_id
        assert q_check.index == 0
        assert [it.title for it in q_check.items] == initial_items

    # 6. Owner e_a ("alex") CAN control its own queue across all 4 actions: shuffle, next, previous, clear.
    res_shuf = await q_ctrl.async_call(
        hass,
        ToolInput(tool_name=q_ctrl.name, tool_args={"action": "shuffle", "account": "alex"}),
        speaker_ctx_en,
    )
    assert res_shuf.error is not True and res_shuf.data["status"] == "shuffled"

    res_next = await q_ctrl.async_call(
        hass,
        ToolInput(tool_name=q_ctrl.name, tool_args={"action": "next", "account": "alex"}),
        speaker_ctx_en,
    )
    assert res_next.error is not True and res_next.data["status"] == "next"

    res_prev = await q_ctrl.async_call(
        hass,
        ToolInput(tool_name=q_ctrl.name, tool_args={"action": "previous", "account": "alex"}),
        speaker_ctx_en,
    )
    assert res_prev.error is not True and res_prev.data["status"] == "previous"

    res_clear = await q_ctrl.async_call(
        hass,
        ToolInput(tool_name=q_ctrl.name, tool_args={"action": "clear", "account": "alex"}),
        speaker_ctx_en,
    )
    assert res_clear.error is not True and res_clear.data["status"] == "cleared"
    q_cleared = qm.get_queue("media_player.demo_tv")
    assert q_cleared is None or not q_cleared.active

    # 7. Favorites (verifying /v1/favorites backend call), podcast, and audiobook work via speaker alias "sam" -> e_b.
    reqs_before_fav = len(mock_apertonodo.requests)
    res_fav = await play_fav.async_call(
        hass,
        ToolInput(tool_name=play_fav.name, tool_args={"account": "sam"}),
        speaker_ctx_en,
    )
    assert res_fav.error is not True and res_fav.data["playlist"] == "favorites"
    new_paths = [path for _, path in mock_apertonodo.requests[reqs_before_fav:]]
    assert "/v1/favorites" in new_paths
    assert qm.get_queue("media_player.demo_tv").entry_id == e_b.entry_id

    res_pod = await play_pod.async_call(
        hass,
        ToolInput(tool_name=play_pod.name, tool_args={"account": "sam"}),
        speaker_ctx_en,
    )
    assert res_pod.error is not True and res_pod.data["status"] == "playing"

    res_book = await play_book.async_call(
        hass,
        ToolInput(tool_name=play_book.name, tool_args={"account": "sam"}),
        speaker_ctx_en,
    )
    assert res_book.error is not True and res_book.data["status"] == "playing"


@pytest.mark.asyncio
async def test_target_player_permission_checked_before_queue_mutation_and_overlapping_acl_service_intent_isolation(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """P1-1 & P1-2 regressions: unauthorized player control preserves queue; services/intents honor only_entry_id."""
    register_fake_media_player(hass, "media_player.demo_tv", platform="cast")

    u_owner = await hass.auth.async_create_user("Owner User")
    u_restricted = await hass.auth.async_create_user("ReadOnly Player User", group_ids=[GROUP_ID_READ_ONLY])

    e1 = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        username="alpha",
        user_id=USER_1_ID,
        token=VALID_BEARER_1,
        options={
            CONF_DEFAULT_PLAYER: "media_player.demo_tv",
            CONF_ALLOWED_USERS: [u_owner.id, u_restricted.id],
            CONF_DEFAULT_ACCOUNT: True,
            CONF_AUTO_CONTINUE: AUTO_CONTINUE_OFF,
        },
    )
    e2 = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        username="beta",
        user_id=USER_2_ID,
        token=VALID_BEARER_2,
        options={
            CONF_DEFAULT_PLAYER: "media_player.demo_tv",
            CONF_ALLOWED_USERS: [u_owner.id],
        },
    )

    # Owner starts queue on e1.
    await hass.services.async_call(
        DOMAIN,
        "play_search",
        {"query": "Alpha", "entry_id": e1.entry_id},
        blocking=True,
        context=Context(user_id=u_owner.id),
    )
    qm = e1.runtime_data.queue_manager
    q_orig = qm.get_queue("media_player.demo_tv")
    assert q_orig is not None and q_orig.active and q_orig.entry_id == e1.entry_id
    orig_items = [it.title for it in q_orig.items]
    orig_index = q_orig.index

    # P1-1: u_restricted lacks control on media_player.demo_tv -> Unauthorized BEFORE mutating queue!
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            "play_search",
            {"query": "Other", "entry_id": e1.entry_id},
            blocking=True,
            context=Context(user_id=u_restricted.id),
        )
    q_after_denied = qm.get_queue("media_player.demo_tv")
    assert q_after_denied is not None and q_after_denied.active
    assert q_after_denied.entry_id == e1.entry_id
    assert [it.title for it in q_after_denied.items] == orig_items
    assert q_after_denied.index == orig_index

    # P1-2 (Service): u_owner has ACL to BOTH e1 & e2; calling next_track/clear_queue for e2 MUST NOT touch e1's queue!
    await hass.services.async_call(
        DOMAIN,
        SERVICE_NEXT_TRACK,
        {"entry_id": e2.entry_id},
        blocking=True,
        context=Context(user_id=u_owner.id),
    )
    await hass.services.async_call(
        DOMAIN,
        SERVICE_CLEAR_QUEUE,
        {"entry_id": e2.entry_id},
        blocking=True,
        context=Context(user_id=u_owner.id),
    )
    q_after_svc = qm.get_queue("media_player.demo_tv")
    assert q_after_svc is not None and q_after_svc.active
    assert q_after_svc.entry_id == e1.entry_id
    assert q_after_svc.index == orig_index
    assert [it.title for it in q_after_svc.items] == orig_items

    # P1-2 (Intent): make e2 the default account for u_owner, restart e1's queue explicitly,
    # then verify intent queue control (which resolves to default e2) MUST NOT mutate e1's queue!
    hass.config_entries.async_update_entry(e1, options={**e1.options, CONF_DEFAULT_ACCOUNT: False})
    hass.config_entries.async_update_entry(e2, options={**e2.options, CONF_DEFAULT_ACCOUNT: True})
    await hass.async_block_till_done()
    await hass.services.async_call(
        DOMAIN,
        "play_search",
        {"query": "Alpha", "entry_id": e1.entry_id},
        blocking=True,
        context=Context(user_id=u_owner.id),
    )
    qm = e1.runtime_data.queue_manager
    await ha_intent.async_handle(
        hass,
        "test",
        INTENT_QUEUE_CONTROL,
        {"action": {"value": "clear"}},
        context=Context(user_id=u_owner.id),
    )
    q_after_intent = qm.get_queue("media_player.demo_tv")
    assert q_after_intent is not None and q_after_intent.active
    assert q_after_intent.entry_id == e1.entry_id
    assert q_after_intent.index == orig_index


@pytest.mark.asyncio
async def test_async_play_items_refuses_takeover_when_active_queue_owner_entry_missing(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """If an active queue references a missing owner entry, async_play_items fails closed before any mutation."""
    register_fake_media_player(hass, "media_player.demo_tv", platform="cast")
    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        username="alpha",
        user_id=USER_1_ID,
        token=VALID_BEARER_1,
        options={
            CONF_DEFAULT_PLAYER: "media_player.demo_tv",
            CONF_AUTO_CONTINUE: AUTO_CONTINUE_OFF,
        },
    )
    qm = entry.runtime_data.queue_manager
    await hass.services.async_call(
        DOMAIN,
        "play_search",
        {"query": "Alpha", "entry_id": entry.entry_id},
        blocking=True,
        context=Context(user_id=None),
    )
    q = qm.get_queue("media_player.demo_tv")
    assert q is not None and q.active
    q.entry_id = "missing-orphan-entry-id"
    orig_items = [it.title for it in q.items]

    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            "play_search",
            {"query": "Other", "entry_id": entry.entry_id},
            blocking=True,
            context=Context(user_id=None),
        )
    assert q.active is True
    assert q.entry_id == "missing-orphan-entry-id"
    assert [it.title for it in q.items] == orig_items
