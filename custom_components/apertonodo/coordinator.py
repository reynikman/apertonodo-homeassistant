"""Lightweight coordinator polling Apertonodo health and enabled features."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    ApertonodoApiClient,
    ApertonodoAuthError,
    ApertonodoError,
)
from .const import COORDINATOR_UPDATE_INTERVAL_S, DOMAIN

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class ApertonodoStatusData:
    """Non-PII operational status fetched by coordinator."""

    healthy: bool
    books_enabled: bool
    podcasts_enabled: bool


class ApertonodoCoordinator(DataUpdateCoordinator[ApertonodoStatusData]):
    """Poll server health and feature flags without downloading user library payloads."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: ApertonodoApiClient,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=timedelta(seconds=COORDINATOR_UPDATE_INTERVAL_S),
        )
        self._client = client

    async def _async_update_data(self) -> ApertonodoStatusData:
        try:
            health = await self._client.health()
            features = await self._client.features()
        except ApertonodoAuthError as err:
            raise ConfigEntryAuthFailed("Apertonodo credentials rejected") from err
        except ApertonodoError as err:
            raise UpdateFailed(f"Error communicating with Apertonodo: {err}") from err

        return ApertonodoStatusData(
            healthy=str(health.get("status", "")).lower() == "ok",
            books_enabled=bool(features.get("books", False)),
            podcasts_enabled=bool(features.get("podcasts", False)),
        )
