"""Diagnostics support for Apertonodo using a strict non-PII allowlist."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .acl import get_allowed_users, get_voice_aliases
from .const import (
    AUTO_CONTINUE_MIX,
    CONF_ALLOW_AUTOMATIONS,
    CONF_AUTH_MODE,
    CONF_AUTO_CONTINUE,
    CONF_DEFAULT_ACCOUNT,
    CONF_DEFAULT_PLAYER,
    CONF_PROXY_BASE_URL,
    CONF_QUALITY_PREFER,
    CONF_VERIFY_SSL,
    CONF_WRAPPED_PLAYERS,
    QUALITY_AUTO,
)


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> dict[str, Any]:
    """Return strictly allowlisted non-PII diagnostics (no credentials, usernames, aliases, ACL IDs, or URLs)."""
    runtime = getattr(entry, "runtime_data", None)
    status = None
    active_queues = 0
    if runtime is not None:
        if runtime.coordinator.data is not None:
            status = {
                "healthy": runtime.coordinator.data.healthy,
                "books_enabled": runtime.coordinator.data.books_enabled,
                "podcasts_enabled": runtime.coordinator.data.podcasts_enabled,
            }
        active_queues = runtime.queue_manager.active_queue_count(entry.entry_id)

    return {
        "entry_id": entry.entry_id,
        "auth_mode": str(entry.data.get(CONF_AUTH_MODE, "")),
        "verify_ssl": bool(entry.data.get(CONF_VERIFY_SSL, True)),
        "options": {
            "quality_prefer": str(entry.options.get(CONF_QUALITY_PREFER, QUALITY_AUTO)),
            "auto_continue": str(entry.options.get(CONF_AUTO_CONTINUE, AUTO_CONTINUE_MIX)),
            "has_default_player": bool(entry.options.get(CONF_DEFAULT_PLAYER)),
            "wrapped_players_count": len(entry.options.get(CONF_WRAPPED_PLAYERS) or []),
            "has_proxy_base_url": bool(entry.options.get(CONF_PROXY_BASE_URL)),
            "restricted_users_count": len(get_allowed_users(entry)),
            "allow_automations": bool(entry.options.get(CONF_ALLOW_AUTOMATIONS, False)),
            "default_account": bool(entry.options.get(CONF_DEFAULT_ACCOUNT, False)),
            "voice_aliases_count": len(get_voice_aliases(entry)),
        },
        "status": status,
        "active_queues": active_queues,
    }
