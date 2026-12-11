"""Access control, voice alias normalization, and multi-account resolution for Apertonodo."""

from __future__ import annotations

import unicodedata
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, Unauthorized

from .const import (
    CONF_ALLOW_AUTOMATIONS,
    CONF_ALLOWED_USERS,
    CONF_DEFAULT_ACCOUNT,
    CONF_VOICE_ALIASES,
    DOMAIN,
    MAX_VOICE_ALIAS_LEN,
    MAX_VOICE_ALIASES,
    MAX_VOICE_ALIASES_INPUT_LEN,
)

if TYPE_CHECKING:
    from . import ApertonodoRuntimeData

_FORBIDDEN_UNICODE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})


def normalize_voice_alias(value: str) -> str:
    """Validate and normalize a single voice alias consistently on write and read.

    Rejects control, format (bidi/zero-width), line/paragraph separator, and
    non-printable characters instead of silently stripping them.
    """
    if not isinstance(value, str):
        raise ValueError("Voice alias must be a string")
    for ch in value:
        if unicodedata.category(ch) in _FORBIDDEN_UNICODE_CATEGORIES:
            raise ValueError("Voice alias contains forbidden control or format characters")
    folded = unicodedata.normalize("NFKC", value).casefold()
    normalized = " ".join(unicodedata.normalize("NFKC", folded).split())
    if "," in normalized:
        raise ValueError("Voice alias must not contain commas")
    if len(normalized) > MAX_VOICE_ALIAS_LEN:
        raise ValueError("Voice alias exceeds maximum length")
    return normalized


def parse_voice_aliases(raw: str | list[str] | tuple[str, ...] | None) -> list[str]:
    """Parse and validate comma-separated string or sequence of voice aliases."""
    if raw is None:
        return []
    if isinstance(raw, str):
        if len(raw) > MAX_VOICE_ALIASES_INPUT_LEN:
            raise ValueError("Voice aliases input exceeds maximum length")
        for ch in raw:
            if unicodedata.category(ch) in _FORBIDDEN_UNICODE_CATEGORIES:
                raise ValueError("Voice aliases input contains forbidden characters")
        nfkc_raw = unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", raw).casefold())
        if len(nfkc_raw) > MAX_VOICE_ALIASES_INPUT_LEN:
            raise ValueError("Voice aliases input exceeds maximum length")
        parts = nfkc_raw.split(",")
    elif isinstance(raw, (list, tuple)):
        parts = []
        for item in raw:
            if not isinstance(item, str):
                raise ValueError("Each voice alias must be a string")
            parts.append(item)
    else:
        raise ValueError("Unsupported voice aliases format")

    result: list[str] = []
    seen: set[str] = set()
    for part in parts:
        norm = normalize_voice_alias(part)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        result.append(norm)
        if len(result) > MAX_VOICE_ALIASES:
            raise ValueError("Too many voice aliases")
    return result


def get_voice_aliases(entry: ConfigEntry) -> tuple[str, ...]:
    """Return normalized voice aliases configured on a config entry."""
    raw = entry.options.get(CONF_VOICE_ALIASES)
    if not raw:
        return ()
    if isinstance(raw, str):
        try:
            return tuple(parse_voice_aliases(raw))
        except ValueError:
            return ()
    if not isinstance(raw, (list, tuple)):
        return ()
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        try:
            norm = normalize_voice_alias(item)
        except ValueError:
            continue
        if norm and norm not in seen:
            seen.add(norm)
            cleaned.append(norm)
            if len(cleaned) >= MAX_VOICE_ALIASES:
                break
    return tuple(cleaned)


def get_allowed_users(entry: ConfigEntry) -> list[str]:
    """Return list of HA user IDs permitted to use this entry (empty = shared household)."""
    raw = entry.options.get(CONF_ALLOWED_USERS)
    if not raw:
        return []
    return [str(uid) for uid in raw if str(uid).strip()]


def automations_allowed(entry: ConfigEntry) -> bool:
    """Return whether context-less automations may access this entry."""
    allowed = get_allowed_users(entry)
    if not allowed:
        return True
    return bool(entry.options.get(CONF_ALLOW_AUTOMATIONS, False))


def is_user_allowed(entry: ConfigEntry, user_id: str | None) -> bool:
    """Check if the given HA user_id (or None for automation) may access this entry."""
    allowed = get_allowed_users(entry)
    if not allowed:
        return True
    if user_id is None:
        return automations_allowed(entry)
    return user_id in allowed


def ensure_entry_access(entry: ConfigEntry, context: Context | None) -> None:
    """Raise Unauthorized if context does not have permission for this entry."""
    user_id = context.user_id if context is not None else None
    if not is_user_allowed(entry, user_id):
        raise Unauthorized(
            context=context,
            entity_id=None,
            permission="apertonodo_account_access",
        )


def get_loaded_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    """Return all currently loaded Apertonodo config entries with runtime data."""
    entries: list[ConfigEntry] = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        if getattr(entry, "runtime_data", None) is not None:
            entries.append(entry)
    return entries


def get_accessible_entries(
    hass: HomeAssistant,
    context: Context | None,
) -> list[ConfigEntry]:
    """Return all loaded Apertonodo entries accessible to the given context."""
    user_id = context.user_id if context is not None else None
    return [entry for entry in get_loaded_entries(hass) if is_user_allowed(entry, user_id)]


def resolve_entry(
    hass: HomeAssistant,
    *,
    entry_id: str | None = None,
    context: Context | None = None,
) -> tuple[ConfigEntry, ApertonodoRuntimeData]:
    """Resolve an Apertonodo config entry with strict ACL and no silent fallback.

    Rules:
    - If entry_id is explicitly provided: verify it exists, is loaded, and caller has ACL.
    - Otherwise filter loaded entries by caller ACL:
      - 0 matches -> raise HomeAssistantError
      - 1 match -> use it
      - >1 matches -> prefer exact personal binding (allowed_users contains user_id) if unique;
        otherwise prefer unique entry marked default_account=True;
        otherwise raise HomeAssistantError (never silently pick the first entry).
    """
    if entry_id:
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN or getattr(entry, "runtime_data", None) is None:
            raise HomeAssistantError(f"Apertonodo account '{entry_id}' is not loaded")
        ensure_entry_access(entry, context)
        return entry, entry.runtime_data

    accessible = get_accessible_entries(hass, context)
    if not accessible:
        raise HomeAssistantError("No accessible Apertonodo account configured")
    if len(accessible) == 1:
        entry = accessible[0]
        return entry, entry.runtime_data

    user_id = context.user_id if context is not None else None
    if user_id is not None:
        personal = [e for e in accessible if user_id in get_allowed_users(e)]
        if len(personal) == 1:
            entry = personal[0]
            return entry, entry.runtime_data

    defaults = [e for e in accessible if e.options.get(CONF_DEFAULT_ACCOUNT)]
    if len(defaults) == 1:
        entry = defaults[0]
        return entry, entry.runtime_data

    raise HomeAssistantError(
        "Multiple Apertonodo accounts are available; specify entry_id or configure a default account"
    )
