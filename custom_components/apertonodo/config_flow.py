"""Config flow, Reauth flow, and Options flow for Apertonodo."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.components.media_player import DOMAIN as MEDIA_PLAYER_DOMAIN
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_PASSWORD
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .acl import parse_voice_aliases
from .api import (
    ApertonodoApiClient,
    ApertonodoAuthError,
    ApertonodoConnectionError,
    ApertonodoError,
    ApertonodoRedirectError,
    normalize_base_url,
)
from .const import (
    AUTH_MODE_API_KEY,
    AUTH_MODE_BEARER,
    AUTO_CONTINUE_CHOICES,
    AUTO_CONTINUE_MIX,
    CONF_ALLOW_AUTOMATIONS,
    CONF_ALLOWED_USERS,
    CONF_API_KEY,
    CONF_AUTH_MODE,
    CONF_AUTO_CONTINUE,
    CONF_BASE_URL,
    CONF_DEFAULT_ACCOUNT,
    CONF_DEFAULT_PLAYER,
    CONF_DEVICE_NAME,
    CONF_PROXY_BASE_URL,
    CONF_QUALITY_PREFER,
    CONF_TOKEN,
    CONF_USER_ID,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
    CONF_VOICE_ALIASES,
    CONF_WRAPPED_PLAYERS,
    DEFAULT_DEVICE_NAME,
    DOMAIN,
    QUALITY_AUTO,
    QUALITY_CHOICES,
)


def _is_apertonodo_wrapper(hass: HomeAssistant, entity_id: str) -> bool:
    """Return True if entity_id belongs to Apertonodo itself (prevents cycles/self-wrapping)."""
    ent_reg = er.async_get(hass)
    reg_entry = ent_reg.async_get(entity_id)
    return reg_entry is not None and reg_entry.platform == DOMAIN


class ApertonodoConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle config and reauth flows for Apertonodo."""

    VERSION = 1

    def __init__(self) -> None:
        self._base_url: str = ""
        self._verify_ssl: bool = True
        self._reauth_entry: ConfigEntry | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return options flow handler."""
        return ApertonodoOptionsFlow()

    async def async_step_user(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Step 1: server URL and authentication mode."""
        errors: dict[str, str] = {}
        if user_input is not None:
            raw_url = str(user_input.get(CONF_BASE_URL, "")).strip()
            verify_ssl = bool(user_input.get(CONF_VERIFY_SSL, True))
            auth_mode = str(user_input.get(CONF_AUTH_MODE, AUTH_MODE_BEARER))
            try:
                base_url = normalize_base_url(raw_url)
            except ValueError:
                errors[CONF_BASE_URL] = "invalid_url"
            else:
                session = async_get_clientsession(self.hass)
                probe = ApertonodoApiClient(session, base_url, AUTH_MODE_BEARER, "probe", verify_ssl=verify_ssl)
                try:
                    await probe.health()
                except ApertonodoRedirectError:
                    errors["base"] = "redirect_blocked"
                except ApertonodoConnectionError:
                    errors["base"] = "cannot_connect"
                except ApertonodoError:
                    errors["base"] = "cannot_connect"
                else:
                    self._base_url = base_url
                    self._verify_ssl = verify_ssl
                    if auth_mode == AUTH_MODE_API_KEY:
                        return await self.async_step_api_key()
                    return await self.async_step_login()

        url_key = vol.Required(CONF_BASE_URL, default=self._base_url) if self._base_url else vol.Required(CONF_BASE_URL)
        schema = vol.Schema(
            {
                url_key: TextSelector(TextSelectorConfig(type=TextSelectorType.URL)),
                vol.Required(CONF_AUTH_MODE, default=AUTH_MODE_BEARER): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=AUTH_MODE_BEARER, label="login"),
                            SelectOptionDict(value=AUTH_MODE_API_KEY, label="api_key"),
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                        translation_key="auth_mode",
                    )
                ),
                vol.Optional(CONF_VERIFY_SSL, default=self._verify_ssl): BooleanSelector(),
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=schema,
            errors=errors,
            description_placeholders={"example_url": "http://apertonodo.local:18088"},
        )

    async def async_step_login(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Step 2a: login with username & password -> store only revocable device token."""
        errors: dict[str, str] = {}
        if user_input is not None:
            username = str(user_input.get(CONF_USERNAME, "")).strip()
            password = str(user_input.get(CONF_PASSWORD, ""))
            device_name = str(user_input.get(CONF_DEVICE_NAME, DEFAULT_DEVICE_NAME)).strip() or DEFAULT_DEVICE_NAME
            session = async_get_clientsession(self.hass)
            try:
                auth_data = await ApertonodoApiClient.login(
                    session,
                    self._base_url,
                    username,
                    password,
                    device_name,
                    verify_ssl=self._verify_ssl,
                )
            except ApertonodoAuthError:
                errors["base"] = "invalid_auth"
            except ApertonodoRedirectError:
                errors["base"] = "redirect_blocked"
            except ApertonodoConnectionError:
                errors["base"] = "cannot_connect"
            except ApertonodoError:
                errors["base"] = "unknown"
            else:
                unique_id = f"{self._base_url}|{auth_data['user_id']}"
                await self.async_set_unique_id(unique_id)
                self._abort_if_unique_id_configured()
                # Never store the plaintext password!
                return self.async_create_entry(
                    title=f"Apertonodo ({username})",
                    data={
                        CONF_BASE_URL: self._base_url,
                        CONF_AUTH_MODE: AUTH_MODE_BEARER,
                        CONF_TOKEN: auth_data["token"],
                        CONF_USER_ID: auth_data["user_id"],
                        CONF_USERNAME: username,
                        CONF_DEVICE_NAME: device_name,
                        CONF_VERIFY_SSL: self._verify_ssl,
                    },
                )

        schema = vol.Schema(
            {
                vol.Required(CONF_USERNAME): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                vol.Required(CONF_PASSWORD): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
                vol.Optional(CONF_DEVICE_NAME, default=DEFAULT_DEVICE_NAME): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.TEXT)
                ),
            }
        )
        return self.async_show_form(step_id="login", data_schema=schema, errors=errors)

    async def async_step_api_key(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Step 2b: authenticate with server API key (explicitly one entry per server)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            api_key = str(user_input.get(CONF_API_KEY, "")).strip()
            session = async_get_clientsession(self.hass)
            client = ApertonodoApiClient(
                session,
                self._base_url,
                AUTH_MODE_API_KEY,
                api_key,
                verify_ssl=self._verify_ssl,
            )
            try:
                await client.verify_auth()
            except ApertonodoAuthError:
                errors["base"] = "invalid_auth"
            except ApertonodoRedirectError:
                errors["base"] = "redirect_blocked"
            except ApertonodoConnectionError:
                errors["base"] = "cannot_connect"
            except ApertonodoError:
                errors["base"] = "unknown"
            else:
                unique_id = f"{self._base_url}|api_key"
                await self.async_set_unique_id(unique_id)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title="Apertonodo (API Key)",
                    data={
                        CONF_BASE_URL: self._base_url,
                        CONF_AUTH_MODE: AUTH_MODE_API_KEY,
                        CONF_API_KEY: api_key,
                        CONF_VERIFY_SSL: self._verify_ssl,
                    },
                )

        schema = vol.Schema(
            {
                vol.Required(CONF_API_KEY): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
            }
        )
        return self.async_show_form(step_id="api_key", data_schema=schema, errors=errors)

    async def async_step_reauth(
        self,
        entry_data: Mapping[str, Any],
    ) -> ConfigFlowResult:
        """Start reauth when stored token or API key is rejected."""
        self._reauth_entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        if self._reauth_entry is None:
            return self.async_abort(reason="unknown")
        self._base_url = str(self._reauth_entry.data[CONF_BASE_URL])
        self._verify_ssl = bool(self._reauth_entry.data.get(CONF_VERIFY_SSL, True))
        if self._reauth_entry.data.get(CONF_AUTH_MODE) == AUTH_MODE_API_KEY:
            return await self.async_step_reauth_api_key()
        return await self.async_step_reauth_login()

    async def async_step_reauth_login(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Re-authenticate bearer account and verify same user_id."""
        assert self._reauth_entry is not None
        errors: dict[str, str] = {}
        default_user = str(self._reauth_entry.data.get(CONF_USERNAME, ""))
        device_name = str(self._reauth_entry.data.get(CONF_DEVICE_NAME, DEFAULT_DEVICE_NAME))

        if user_input is not None:
            username = str(user_input.get(CONF_USERNAME, "")).strip()
            password = str(user_input.get(CONF_PASSWORD, ""))
            session = async_get_clientsession(self.hass)
            try:
                auth_data = await ApertonodoApiClient.login(
                    session,
                    self._base_url,
                    username,
                    password,
                    device_name,
                    verify_ssl=self._verify_ssl,
                )
            except ApertonodoAuthError:
                errors["base"] = "invalid_auth"
            except ApertonodoRedirectError:
                errors["base"] = "redirect_blocked"
            except ApertonodoConnectionError:
                errors["base"] = "cannot_connect"
            except ApertonodoError:
                errors["base"] = "unknown"
            else:
                expected_uid = str(self._reauth_entry.data.get(CONF_USER_ID, ""))
                if expected_uid and auth_data["user_id"] != expected_uid:
                    return self.async_abort(reason="wrong_account")
                return self.async_update_reload_and_abort(
                    self._reauth_entry,
                    data_updates={
                        CONF_TOKEN: auth_data["token"],
                        CONF_USERNAME: username,
                    },
                )

        schema = vol.Schema(
            {
                vol.Required(CONF_USERNAME, default=default_user): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.TEXT)
                ),
                vol.Required(CONF_PASSWORD): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
            }
        )
        return self.async_show_form(step_id="reauth_login", data_schema=schema, errors=errors)

    async def async_step_reauth_api_key(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Rotate stored API key."""
        assert self._reauth_entry is not None
        errors: dict[str, str] = {}
        if user_input is not None:
            api_key = str(user_input.get(CONF_API_KEY, "")).strip()
            session = async_get_clientsession(self.hass)
            client = ApertonodoApiClient(
                session,
                self._base_url,
                AUTH_MODE_API_KEY,
                api_key,
                verify_ssl=self._verify_ssl,
            )
            try:
                await client.verify_auth()
            except ApertonodoAuthError:
                errors["base"] = "invalid_auth"
            except ApertonodoRedirectError:
                errors["base"] = "redirect_blocked"
            except ApertonodoConnectionError:
                errors["base"] = "cannot_connect"
            except ApertonodoError:
                errors["base"] = "unknown"
            else:
                return self.async_update_reload_and_abort(
                    self._reauth_entry,
                    data_updates={CONF_API_KEY: api_key},
                )

        schema = vol.Schema(
            {
                vol.Required(CONF_API_KEY): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
            }
        )
        return self.async_show_form(step_id="reauth_api_key", data_schema=schema, errors=errors)


class ApertonodoOptionsFlow(OptionsFlow):
    """Options flow for player targets, quality, proxy URL, and per-account ACL."""

    async def async_step_init(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Configure integration options with self-reference, URL, and alias validation."""
        errors: dict[str, str] = {}
        opts = dict(self.config_entry.options)
        existing_aliases = opts.get(CONF_VOICE_ALIASES) or []
        aliases_text = (
            ", ".join(str(a) for a in existing_aliases if str(a).strip())
            if isinstance(existing_aliases, list)
            else str(existing_aliases)
        )

        if user_input is not None:
            default_player = str(user_input.get(CONF_DEFAULT_PLAYER) or "").strip()
            wrapped = [str(eid).strip() for eid in (user_input.get(CONF_WRAPPED_PLAYERS) or []) if str(eid).strip()]
            proxy_base_url = str(user_input.get(CONF_PROXY_BASE_URL) or "").strip()
            allowed_users = [str(u).strip() for u in (user_input.get(CONF_ALLOWED_USERS) or []) if str(u).strip()]
            raw_aliases = user_input.get(CONF_VOICE_ALIASES, "")
            aliases_text = raw_aliases if isinstance(raw_aliases, str) else ", ".join(str(a) for a in raw_aliases)

            if default_player and _is_apertonodo_wrapper(self.hass, default_player):
                errors[CONF_DEFAULT_PLAYER] = "wrapper_not_allowed"

            if any(_is_apertonodo_wrapper(self.hass, eid) for eid in wrapped):
                errors[CONF_WRAPPED_PLAYERS] = "wrapper_not_allowed"

            if proxy_base_url:
                try:
                    proxy_base_url = normalize_base_url(proxy_base_url)
                except ValueError:
                    errors[CONF_PROXY_BASE_URL] = "invalid_url"

            parsed_aliases: list[str] = []
            try:
                parsed_aliases = parse_voice_aliases(raw_aliases)
            except ValueError:
                errors[CONF_VOICE_ALIASES] = "invalid_voice_aliases"

            if not errors:
                raw_ac = str(user_input.get(CONF_AUTO_CONTINUE) or AUTO_CONTINUE_MIX)
                auto_continue = raw_ac if raw_ac in AUTO_CONTINUE_CHOICES else AUTO_CONTINUE_MIX
                return self.async_create_entry(
                    title="",
                    data={
                        CONF_DEFAULT_PLAYER: default_player,
                        CONF_WRAPPED_PLAYERS: list(dict.fromkeys(wrapped)),
                        CONF_QUALITY_PREFER: str(user_input.get(CONF_QUALITY_PREFER) or QUALITY_AUTO),
                        CONF_AUTO_CONTINUE: auto_continue,
                        CONF_PROXY_BASE_URL: proxy_base_url,
                        CONF_ALLOWED_USERS: list(dict.fromkeys(allowed_users)),
                        CONF_ALLOW_AUTOMATIONS: bool(user_input.get(CONF_ALLOW_AUTOMATIONS, False)),
                        CONF_DEFAULT_ACCOUNT: bool(user_input.get(CONF_DEFAULT_ACCOUNT, False)),
                        CONF_VOICE_ALIASES: parsed_aliases,
                    },
                )
            raw_ac_err = str(user_input.get(CONF_AUTO_CONTINUE) or opts.get(CONF_AUTO_CONTINUE) or AUTO_CONTINUE_MIX)
            opts = {
                **opts,
                CONF_DEFAULT_PLAYER: default_player,
                CONF_WRAPPED_PLAYERS: wrapped,
                CONF_QUALITY_PREFER: str(user_input.get(CONF_QUALITY_PREFER) or QUALITY_AUTO),
                CONF_AUTO_CONTINUE: raw_ac_err if raw_ac_err in AUTO_CONTINUE_CHOICES else AUTO_CONTINUE_MIX,
                CONF_PROXY_BASE_URL: proxy_base_url,
                CONF_ALLOWED_USERS: allowed_users,
                CONF_ALLOW_AUTOMATIONS: bool(user_input.get(CONF_ALLOW_AUTOMATIONS, False)),
                CONF_DEFAULT_ACCOUNT: bool(user_input.get(CONF_DEFAULT_ACCOUNT, False)),
            }

        # Build HA user choices for ACL selector.
        ha_users = await self.hass.auth.async_get_users()
        user_options = [
            SelectOptionDict(value=u.id, label=u.name or u.id)
            for u in ha_users
            if not u.system_generated and u.is_active
        ]

        default_player_val = str(opts.get(CONF_DEFAULT_PLAYER) or "").strip()
        default_player_key = (
            vol.Optional(CONF_DEFAULT_PLAYER, description={"suggested_value": default_player_val})
            if default_player_val
            else vol.Optional(CONF_DEFAULT_PLAYER)
        )
        proxy_url_val = str(opts.get(CONF_PROXY_BASE_URL) or "").strip()
        proxy_url_key = (
            vol.Optional(CONF_PROXY_BASE_URL, description={"suggested_value": proxy_url_val})
            if proxy_url_val
            else vol.Optional(CONF_PROXY_BASE_URL)
        )

        schema = vol.Schema(
            {
                default_player_key: EntitySelector(EntitySelectorConfig(domain=MEDIA_PLAYER_DOMAIN)),
                vol.Optional(
                    CONF_WRAPPED_PLAYERS,
                    default=opts.get(CONF_WRAPPED_PLAYERS, []),
                ): EntitySelector(EntitySelectorConfig(domain=MEDIA_PLAYER_DOMAIN, multiple=True)),
                vol.Optional(
                    CONF_QUALITY_PREFER,
                    default=opts.get(CONF_QUALITY_PREFER, QUALITY_AUTO),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[SelectOptionDict(value=q, label=q) for q in QUALITY_CHOICES],
                        mode=SelectSelectorMode.DROPDOWN,
                        translation_key="quality_prefer",
                    )
                ),
                vol.Optional(
                    CONF_AUTO_CONTINUE,
                    default=opts.get(CONF_AUTO_CONTINUE, AUTO_CONTINUE_MIX),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[SelectOptionDict(value=m, label=m) for m in AUTO_CONTINUE_CHOICES],
                        mode=SelectSelectorMode.DROPDOWN,
                        translation_key="auto_continue",
                    )
                ),
                proxy_url_key: TextSelector(TextSelectorConfig(type=TextSelectorType.URL)),
                vol.Optional(
                    CONF_ALLOWED_USERS,
                    default=opts.get(CONF_ALLOWED_USERS, []),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=user_options,
                        multiple=True,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(
                    CONF_ALLOW_AUTOMATIONS,
                    default=opts.get(CONF_ALLOW_AUTOMATIONS, False),
                ): BooleanSelector(),
                vol.Optional(
                    CONF_DEFAULT_ACCOUNT,
                    default=opts.get(CONF_DEFAULT_ACCOUNT, False),
                ): BooleanSelector(),
                vol.Optional(
                    CONF_VOICE_ALIASES,
                    default=aliases_text,
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
