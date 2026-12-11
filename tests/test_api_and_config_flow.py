"""Tests for HACS layout, API client security, ConfigFlow/Reauth/Options, and lifecycle."""

from __future__ import annotations

import json

import aiohttp
import pytest
import yaml
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er

from custom_components.apertonodo.api import (
    ApertonodoApiClient,
    ApertonodoRedirectError,
    normalize_base_url,
)
from custom_components.apertonodo.const import (
    AUTH_MODE_API_KEY,
    AUTH_MODE_BEARER,
    CONF_API_KEY,
    CONF_AUTH_MODE,
    CONF_BASE_URL,
    CONF_DEFAULT_PLAYER,
    CONF_DEVICE_NAME,
    CONF_PROXY_BASE_URL,
    CONF_TOKEN,
    CONF_USER_ID,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
    CONF_WRAPPED_PLAYERS,
    DOMAIN,
)

from .conftest import (
    REPO_ROOT,
    USER_1_ID,
    VALID_API_KEY,
    VALID_BEARER_1,
    MockApertonodoServer,
    RedirectTrapServer,
    register_fake_media_player,
    setup_apertonodo_entry,
)


def test_hacs_and_translation_files_valid() -> None:
    """Validate HACS layout, manifest.json, translations, and services.yaml."""
    hacs = json.loads((REPO_ROOT / "hacs.json").read_text(encoding="utf-8"))
    assert hacs["name"] == "Apertonodo"

    comp = REPO_ROOT / "custom_components" / "apertonodo"
    manifest = json.loads((comp / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["domain"] == DOMAIN
    assert manifest["config_flow"] is True
    assert manifest["requirements"] == []
    assert "http" in manifest["dependencies"]
    assert "media_source" in manifest["dependencies"]

    strings = json.loads((comp / "strings.json").read_text(encoding="utf-8"))
    en = json.loads((comp / "translations" / "en.json").read_text(encoding="utf-8"))
    ru = json.loads((comp / "translations" / "ru.json").read_text(encoding="utf-8"))
    assert set(strings.keys()) == set(en.keys()) == set(ru.keys())

    services = yaml.safe_load((comp / "services.yaml").read_text(encoding="utf-8"))
    assert "play_search" in services
    assert "play_audiobook" in services
    assert "play_podcast" in services


def test_normalize_base_url_rejects_unsafe_inputs() -> None:
    """URL normalization blocks non-HTTP schemes, embedded credentials, and query strings."""
    assert normalize_base_url("HTTP://apertonodo.test:18088/") == "http://apertonodo.test:18088"
    for bad in (
        "",
        "ftp://apertonodo.test",
        "http://user:pass@apertonodo.test:18088",
        "http://apertonodo.test:18088/?a=1",
        "http://apertonodo.test:18088/#frag",
    ):
        with pytest.raises(ValueError):
            normalize_base_url(bad)


async def test_api_blocks_redirects_with_zero_credential_leak(
    mock_apertonodo: MockApertonodoServer,
    redirect_trap: RedirectTrapServer,
) -> None:
    """302 redirects on login, protected API, and artwork must never forward credentials to 2nd origin."""
    async with aiohttp.ClientSession() as session:
        # 1. Login redirect
        mock_apertonodo.redirect_paths.add("/v1/auth/login")
        with pytest.raises(ApertonodoRedirectError):
            await ApertonodoApiClient.login(session, mock_apertonodo.base_url, "alice", "secret123", "HA")
        mock_apertonodo.redirect_paths.discard("/v1/auth/login")

        # 2. Protected endpoint redirect with API key
        client = ApertonodoApiClient(session, mock_apertonodo.base_url, AUTH_MODE_API_KEY, VALID_API_KEY)
        mock_apertonodo.redirect_paths.add("/v1/features")
        with pytest.raises(ApertonodoRedirectError):
            await client.features()
        mock_apertonodo.redirect_paths.discard("/v1/features")

        # 3. Artwork redirect
        mock_apertonodo.artwork_mode = "redirect"
        with pytest.raises(ApertonodoRedirectError):
            await client.fetch_artwork("cover", "7ff1eff0-a8c8-37dc-807e-eea5a9e173b5")

    assert redirect_trap.requests == []


async def test_config_flow_login_reauth_and_lifecycle(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Test login flow (no password stored), reload, unload (no logout), reauth, and remove (logout)."""
    # Step 1: user
    res = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert res["type"] is FlowResultType.FORM
    assert res["step_id"] == "user"

    res = await hass.config_entries.flow.async_configure(
        res["flow_id"],
        {
            CONF_BASE_URL: mock_apertonodo.base_url,
            CONF_AUTH_MODE: AUTH_MODE_BEARER,
            CONF_VERIFY_SSL: True,
        },
    )
    assert res["type"] is FlowResultType.FORM
    assert res["step_id"] == "login"

    # Step 2: login
    res = await hass.config_entries.flow.async_configure(
        res["flow_id"],
        {
            CONF_USERNAME: "alice",
            "password": "secret123",
            CONF_DEVICE_NAME: "Home Assistant QA",
        },
    )
    assert res["type"] is FlowResultType.CREATE_ENTRY
    entry = res["result"]
    assert entry.data[CONF_TOKEN] == VALID_BEARER_1
    assert entry.data[CONF_USER_ID] == USER_1_ID
    assert "password" not in entry.data
    assert entry.state is ConfigEntryState.LOADED

    # Reload must NOT call /v1/auth/logout
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert entry.state is ConfigEntryState.LOADED
    assert mock_apertonodo.logout_calls == []

    # Reauth with WRONG user must abort with wrong_account
    reauth_res = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=entry.data,
    )
    assert reauth_res["step_id"] == "reauth_login"
    wrong = await hass.config_entries.flow.async_configure(
        reauth_res["flow_id"],
        {CONF_USERNAME: "bob", "password": "secret456"},
    )
    assert wrong["type"] is FlowResultType.ABORT
    assert wrong["reason"] == "wrong_account"

    # Reauth with SAME user succeeds
    reauth_ok = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=entry.data,
    )
    done = await hass.config_entries.flow.async_configure(
        reauth_ok["flow_id"],
        {CONF_USERNAME: "alice", "password": "secret123"},
    )
    assert done["type"] is FlowResultType.ABORT
    assert done["reason"] == "reauth_successful"
    await hass.async_block_till_done()

    # Unload must NOT call logout
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert mock_apertonodo.logout_calls == []

    # Permanent remove MUST call logout exactly once for bearer token
    await hass.config_entries.async_remove(entry.entry_id)
    assert mock_apertonodo.logout_calls == [USER_1_ID]


async def test_api_key_flow_and_options_reject_wrapper_self_reference(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """API-key entry uses honest unique_id, never calls logout on remove, and options block wrapper cycles."""
    register_fake_media_player(hass, "media_player.demo_tv", friendly_name="Demo TV")

    res = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    res = await hass.config_entries.flow.async_configure(
        res["flow_id"],
        {
            CONF_BASE_URL: mock_apertonodo.base_url,
            CONF_AUTH_MODE: AUTH_MODE_API_KEY,
            CONF_VERIFY_SSL: True,
        },
    )
    assert res["step_id"] == "api_key"

    res = await hass.config_entries.flow.async_configure(
        res["flow_id"],
        {CONF_API_KEY: VALID_API_KEY},
    )
    assert res["type"] is FlowResultType.CREATE_ENTRY
    entry = res["result"]
    assert entry.unique_id == f"{mock_apertonodo.base_url}|api_key"

    # Enable wrapper for demo_tv
    opt = await hass.config_entries.options.async_init(entry.entry_id)
    opt = await hass.config_entries.options.async_configure(
        opt["flow_id"],
        {
            CONF_DEFAULT_PLAYER: "media_player.demo_tv",
            CONF_WRAPPED_PLAYERS: ["media_player.demo_tv"],
            CONF_PROXY_BASE_URL: "http://127.0.0.1:8123",
        },
    )
    assert opt["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    # Find created wrapper entity_id
    ent_reg = er.async_get(hass)
    wrapper = next(
        e.entity_id for e in ent_reg.entities.values() if e.platform == DOMAIN and e.domain == "media_player"
    )

    # Attempting to select wrapper in default_player or wrapped_players must be rejected!
    bad_opt = await hass.config_entries.options.async_init(entry.entry_id)
    bad_res = await hass.config_entries.options.async_configure(
        bad_opt["flow_id"],
        {
            CONF_DEFAULT_PLAYER: wrapper,
            CONF_WRAPPED_PLAYERS: [wrapper],
        },
    )
    assert bad_res["type"] is FlowResultType.FORM
    assert bad_res["errors"][CONF_DEFAULT_PLAYER] == "wrapper_not_allowed"
    assert bad_res["errors"][CONF_WRAPPED_PLAYERS] == "wrapper_not_allowed"

    # Remove API-key entry must NOT call /v1/auth/logout
    await hass.config_entries.async_remove(entry.entry_id)
    assert mock_apertonodo.logout_calls == []


@pytest.mark.asyncio
async def test_options_flow_voice_aliases_validation_roundtrip_and_diagnostics_redaction(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """OptionsFlow validates/normalizes voice_aliases, preserves other options, and diagnostics leaks zero aliases."""
    from custom_components.apertonodo.const import (
        CONF_ALLOW_AUTOMATIONS,
        CONF_ALLOWED_USERS,
        CONF_DEFAULT_ACCOUNT,
        CONF_VOICE_ALIASES,
    )
    from custom_components.apertonodo.diagnostics import async_get_config_entry_diagnostics

    user = await hass.auth.async_create_user("Options User")
    entry = await setup_apertonodo_entry(
        hass,
        mock_apertonodo,
        options={
            CONF_ALLOWED_USERS: [user.id],
            CONF_ALLOW_AUTOMATIONS: True,
            CONF_DEFAULT_ACCOUNT: True,
        },
    )

    # 1. Reject control characters (newline) and zero-width/bidi characters instead of silently stripping.
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    bad_nl = await hass.config_entries.options.async_configure(
        flow["flow_id"],
        user_input={
            CONF_ALLOWED_USERS: [user.id],
            CONF_ALLOW_AUTOMATIONS: True,
            CONF_DEFAULT_ACCOUNT: True,
            CONF_VOICE_ALIASES: "alpha,\nbeta",
        },
    )
    assert bad_nl["type"] == FlowResultType.FORM
    assert bad_nl["errors"][CONF_VOICE_ALIASES] == "invalid_voice_aliases"

    bad_zw = await hass.config_entries.options.async_configure(
        flow["flow_id"],
        user_input={
            CONF_ALLOWED_USERS: [user.id],
            CONF_ALLOW_AUTOMATIONS: True,
            CONF_DEFAULT_ACCOUNT: True,
            CONF_VOICE_ALIASES: "alpha\u200b, beta",
        },
    )
    assert bad_zw["type"] == FlowResultType.FORM
    assert bad_zw["errors"][CONF_VOICE_ALIASES] == "invalid_voice_aliases"

    # 2. Reject >20 aliases.
    too_many = ", ".join(f"alias{i}" for i in range(21))
    bad_count = await hass.config_entries.options.async_configure(
        flow["flow_id"],
        user_input={
            CONF_ALLOWED_USERS: [user.id],
            CONF_ALLOW_AUTOMATIONS: True,
            CONF_DEFAULT_ACCOUNT: True,
            CONF_VOICE_ALIASES: too_many,
        },
    )
    assert bad_count["type"] == FlowResultType.FORM
    assert bad_count["errors"][CONF_VOICE_ALIASES] == "invalid_voice_aliases"

    # 3. Valid save normalizes, deduplicates, and preserves ACL/automations/default_account.
    marker = "synthmarker987"
    saved = await hass.config_entries.options.async_configure(
        flow["flow_id"],
        user_input={
            CONF_ALLOWED_USERS: [user.id],
            CONF_ALLOW_AUTOMATIONS: True,
            CONF_DEFAULT_ACCOUNT: True,
            CONF_VOICE_ALIASES: f"  {marker.upper()} ,  Demo  Alias , {marker} ",
        },
    )
    assert saved["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[CONF_VOICE_ALIASES] == [marker, "demo alias"]
    assert entry.options[CONF_ALLOWED_USERS] == [user.id]
    assert entry.options[CONF_ALLOW_AUTOMATIONS] is True
    assert entry.options[CONF_DEFAULT_ACCOUNT] is True

    # 4. Re-opening OptionsFlow shows comma-separated text and supports explicit clearing.
    flow2 = await hass.config_entries.options.async_init(entry.entry_id)
    assert flow2["type"] == FlowResultType.FORM
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["options"]["voice_aliases_count"] == 2
    assert marker not in str(diag).lower()
    assert "demo alias" not in str(diag).lower()

    cleared = await hass.config_entries.options.async_configure(
        flow2["flow_id"],
        user_input={
            CONF_ALLOWED_USERS: [user.id],
            CONF_ALLOW_AUTOMATIONS: True,
            CONF_DEFAULT_ACCOUNT: True,
            CONF_VOICE_ALIASES: "",
        },
    )
    assert cleared["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[CONF_VOICE_ALIASES] == []


@pytest.mark.asyncio
async def test_options_flow_fullwidth_comma_max_aliases_and_optional_player_roundtrip(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """P1-3 & P2-3 regressions: fullwidth comma, 20x40 max aliases, and default_player/proxy_base_url round-trip."""
    from custom_components.apertonodo.const import (
        CONF_DEFAULT_PLAYER,
        CONF_PROXY_BASE_URL,
        CONF_VOICE_ALIASES,
    )

    register_fake_media_player(hass, "media_player.demo_tv", friendly_name="Demo TV")
    entry = await setup_apertonodo_entry(hass, mock_apertonodo)

    # 1. Fullwidth comma (U+FF0C) splits on first save and round-trips identically on reopen + re-save!
    f1 = await hass.config_entries.options.async_init(entry.entry_id)
    r1 = await hass.config_entries.options.async_configure(
        f1["flow_id"],
        user_input={
            CONF_DEFAULT_PLAYER: "media_player.demo_tv",
            CONF_PROXY_BASE_URL: "http://apertonodo.test:8123",
            CONF_VOICE_ALIASES: "зал，кухня",
        },
    )
    assert r1["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[CONF_VOICE_ALIASES] == ["зал", "кухня"]
    assert entry.options[CONF_DEFAULT_PLAYER] == "media_player.demo_tv"
    assert entry.options[CONF_PROXY_BASE_URL] == "http://apertonodo.test:8123"

    # Reopen -> inspect schema suggested values/defaults -> re-save verbatim -> identical state!
    f2 = await hass.config_entries.options.async_init(entry.entry_id)
    assert f2["type"] == FlowResultType.FORM
    schema_keys = {str(k): k for k in f2["data_schema"].schema}
    assert schema_keys[CONF_VOICE_ALIASES].default() == "зал, кухня"
    assert schema_keys[CONF_DEFAULT_PLAYER].description == {"suggested_value": "media_player.demo_tv"}
    assert schema_keys[CONF_PROXY_BASE_URL].description == {"suggested_value": "http://apertonodo.test:8123"}

    r2 = await hass.config_entries.options.async_configure(
        f2["flow_id"],
        user_input={
            CONF_DEFAULT_PLAYER: "media_player.demo_tv",
            CONF_PROXY_BASE_URL: "http://apertonodo.test:8123",
            CONF_VOICE_ALIASES: schema_keys[CONF_VOICE_ALIASES].default(),
        },
    )
    assert r2["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[CONF_VOICE_ALIASES] == ["зал", "кухня"]

    # 2. Maximum valid 20 aliases x 40 chars (838 chars formatted with ", ") round-trips without error!
    max_aliases_list = [f"a{i:02d}" + ("x" * 37) for i in range(20)]
    f3 = await hass.config_entries.options.async_init(entry.entry_id)
    r3 = await hass.config_entries.options.async_configure(
        f3["flow_id"],
        user_input={CONF_VOICE_ALIASES: ",".join(max_aliases_list)},
    )
    assert r3["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[CONF_VOICE_ALIASES] == max_aliases_list
    assert entry.options[CONF_DEFAULT_PLAYER] == ""
    assert entry.options[CONF_PROXY_BASE_URL] == ""

    f4 = await hass.config_entries.options.async_init(entry.entry_id)
    formatted_max = {str(k): k for k in f4["data_schema"].schema}[CONF_VOICE_ALIASES].default()
    assert len(formatted_max) == 838
    r4 = await hass.config_entries.options.async_configure(
        f4["flow_id"],
        user_input={CONF_VOICE_ALIASES: formatted_max},
    )
    assert r4["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[CONF_VOICE_ALIASES] == max_aliases_list


@pytest.mark.asyncio
async def test_voice_aliases_nfkc_casefold_fixed_point_idempotence() -> None:
    """NFKC-casefold-NFKC normalization is strictly idempotent across re-serialization (e.g. ß+combining acute)."""
    from custom_components.apertonodo.acl import parse_voice_aliases

    sample = "ß\u0301,sś"
    first = parse_voice_aliases(sample)
    second = parse_voice_aliases(", ".join(first))
    assert first == second == ["sś"]
