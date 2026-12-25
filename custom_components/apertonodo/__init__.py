"""Apertonodo native Home Assistant integration."""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from dataclasses import dataclass, field

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import ApertonodoApiClient, ApertonodoAuthError, ApertonodoError
from .const import (
    AUTH_MODE_API_KEY,
    AUTH_MODE_BEARER,
    CONF_API_KEY,
    CONF_AUTH_MODE,
    CONF_BASE_URL,
    CONF_TOKEN,
    CONF_VERIFY_SSL,
    DOMAIN,
)
from .coordinator import ApertonodoCoordinator
from .intent import async_setup_intents
from .media_source import PodcastRefStore
from .proxy import ApertonodoArtworkView, ApertonodoStreamView, ProxyGrantStore
from .queue import QueueManager
from .services import async_register_services, async_unregister_services

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.MEDIA_PLAYER]
AUTH_CHECK_COOLDOWN_S = 30.0


@dataclass
class ApertonodoDomainData:
    """Singleton per-domain resources shared across all loaded config entries."""

    proxy_store: ProxyGrantStore
    queue_manager: QueueManager
    views_registered: bool = False
    intents_registered: bool = False
    loaded_entries: set[str] = field(default_factory=set)
    stop_unsub: CALLBACK_TYPE | None = None


@dataclass
class ApertonodoRuntimeData:
    """Per-config-entry runtime state attached to ConfigEntry.runtime_data."""

    entry: ConfigEntry
    hass: HomeAssistant
    client: ApertonodoApiClient
    coordinator: ApertonodoCoordinator
    proxy_store: ProxyGrantStore
    queue_manager: QueueManager
    podcast_refs: PodcastRefStore
    runtime_id: str = field(default_factory=lambda: secrets.token_urlsafe(12))
    unloading: bool = False
    _reauth_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _reauth_triggered: bool = False
    _auth_check_task: asyncio.Task[None] | None = None
    _last_auth_check_mono: float = 0.0

    def schedule_auth_check(self) -> None:
        """Schedule at most one owned auth verification task with cooldown (no task storms)."""
        if self.unloading or self._reauth_triggered:
            return
        if self._auth_check_task is not None and not self._auth_check_task.done():
            return
        now = time.monotonic()
        if self._last_auth_check_mono and (now - self._last_auth_check_mono) < AUTH_CHECK_COOLDOWN_S:
            return
        self._last_auth_check_mono = now
        self._auth_check_task = self.hass.async_create_background_task(
            self.async_check_auth_after_401(),
            name=f"apertonodo_auth_check_{self.entry.entry_id}",
        )

    def cancel_owned_tasks(self) -> None:
        """Mark runtime unloading and cancel entry-owned background tasks."""
        self.unloading = True
        if self._auth_check_task is not None and not self._auth_check_task.done():
            self._auth_check_task.cancel()
        self._auth_check_task = None

    async def async_check_auth_after_401(self) -> None:
        """Verify credentials via protected endpoint before triggering reauth."""
        async with self._reauth_lock:
            if self.unloading or self._reauth_triggered:
                return
            try:
                await self.client.verify_auth()
            except ApertonodoAuthError:
                if self.unloading:
                    return
                self._reauth_triggered = True
                self.proxy_store.revoke_entry(self.entry.entry_id)
                self.entry.async_start_reauth(self.hass)
            except ApertonodoError, asyncio.CancelledError:
                return


def _get_or_create_domain_data(hass: HomeAssistant) -> ApertonodoDomainData:
    domain_data: ApertonodoDomainData | None = hass.data.get(DOMAIN)
    if domain_data is None:
        domain_data = ApertonodoDomainData(
            proxy_store=ProxyGrantStore(),
            queue_manager=QueueManager(hass),
        )
        hass.data[DOMAIN] = domain_data
    if domain_data.stop_unsub is None:

        async def _on_hass_stop(_event: Event) -> None:
            domain_data.stop_unsub = None
            await domain_data.queue_manager.async_shutdown()

        domain_data.stop_unsub = hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _on_hass_stop)
    return domain_data


def _build_client(hass: HomeAssistant, entry: ConfigEntry) -> ApertonodoApiClient:
    session = async_get_clientsession(hass)
    auth_mode = str(entry.data.get(CONF_AUTH_MODE, AUTH_MODE_BEARER))
    credential = (
        str(entry.data.get(CONF_API_KEY, "")) if auth_mode == AUTH_MODE_API_KEY else str(entry.data.get(CONF_TOKEN, ""))
    )
    return ApertonodoApiClient(
        session=session,
        base_url=str(entry.data[CONF_BASE_URL]),
        auth_mode=auth_mode,
        credential=credential,
        verify_ssl=bool(entry.data.get(CONF_VERIFY_SSL, True)),
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up an Apertonodo config entry."""
    domain_data = _get_or_create_domain_data(hass)
    client = _build_client(hass, entry)
    coordinator = ApertonodoCoordinator(hass, entry, client)

    await coordinator.async_config_entry_first_refresh()

    runtime = ApertonodoRuntimeData(
        entry=entry,
        hass=hass,
        client=client,
        coordinator=coordinator,
        proxy_store=domain_data.proxy_store,
        queue_manager=domain_data.queue_manager,
        podcast_refs=PodcastRefStore(),
    )
    domain_data.proxy_store.unblock_entry(entry.entry_id)
    entry.runtime_data = runtime
    domain_data.loaded_entries.add(entry.entry_id)

    if not domain_data.views_registered and getattr(hass, "http", None) is not None:
        hass.http.register_view(ApertonodoStreamView(domain_data.proxy_store))
        hass.http.register_view(ApertonodoArtworkView(domain_data.proxy_store))
        domain_data.views_registered = True

    async_register_services(hass)

    if not domain_data.intents_registered:
        await async_setup_intents(hass)
        domain_data.intents_registered = True

    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload entry cleanly when options change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Atomically block grants, cancel owned tasks/queues, and revoke grants on unload."""
    domain_data: ApertonodoDomainData | None = hass.data.get(DOMAIN)
    runtime: ApertonodoRuntimeData | None = getattr(entry, "runtime_data", None)

    # 1. Block new grants & mark runtime unloading BEFORE cancelling queues/tasks.
    if runtime is not None:
        runtime.cancel_owned_tasks()
    if domain_data is not None:
        domain_data.proxy_store.block_entry(entry.entry_id)
        await domain_data.queue_manager.async_release_entry(entry.entry_id)
        # 2. Revoke AFTER queues and resolve tasks have terminated so no grant can survive.
        domain_data.proxy_store.revoke_entry(entry.entry_id)

    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        if runtime is not None:
            runtime.podcast_refs.clear_entry(entry.entry_id)
        if domain_data is not None:
            domain_data.loaded_entries.discard(entry.entry_id)
            if not domain_data.loaded_entries:
                if domain_data.stop_unsub is not None:
                    domain_data.stop_unsub()
                    domain_data.stop_unsub = None
                async_unregister_services(hass)
                await domain_data.queue_manager.async_shutdown()
        entry.runtime_data = None
    else:
        # Recover runtime state if HA refused platform unload so entry is not left deadlocked.
        if runtime is not None:
            runtime.unloading = False
        if domain_data is not None:
            domain_data.proxy_store.unblock_entry(entry.entry_id)
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Revoke own bearer device token on permanent entry removal (never on unload/reload or API key)."""
    domain_data: ApertonodoDomainData | None = hass.data.get(DOMAIN)
    if domain_data is not None:
        domain_data.proxy_store.block_entry(entry.entry_id)
        domain_data.proxy_store.revoke_entry(entry.entry_id)

    if entry.data.get(CONF_AUTH_MODE) == AUTH_MODE_BEARER and entry.data.get(CONF_TOKEN):
        client = _build_client(hass, entry)
        await client.logout()
