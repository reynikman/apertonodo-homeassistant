"""Non-PII diagnostic sensors for Apertonodo."""

from __future__ import annotations

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, SIGNAL_QUEUE_UPDATED
from .coordinator import ApertonodoCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up diagnostic sensors for an Apertonodo config entry."""
    runtime = entry.runtime_data
    async_add_entities(
        [
            ApertonodoServerSensor(entry, runtime.coordinator),
            ApertonodoActiveQueuesSensor(entry),
        ]
    )


def _device_info(entry: ConfigEntry) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name=f"Apertonodo ({entry.entry_id[:6]})",
        manufacturer="Apertonodo",
        model="Apertonodo Server",
    )


class ApertonodoServerSensor(CoordinatorEntity[ApertonodoCoordinator], SensorEntity):
    """Server reachability and enabled feature flags (contains zero PII)."""

    _attr_has_entity_name = True
    _attr_translation_key = "server_status"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry: ConfigEntry, coordinator: ApertonodoCoordinator) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_server_status"
        self._attr_device_info = _device_info(entry)

    @property
    def native_value(self) -> str:
        """Return 'online' when healthy, else 'offline'."""
        if self.coordinator.data and self.coordinator.data.healthy:
            return "online"
        return "offline"

    @property
    def extra_state_attributes(self) -> dict[str, bool]:
        """Return non-PII server feature flags."""
        if not self.coordinator.data:
            return {"books_enabled": False, "podcasts_enabled": False}
        return {
            "books_enabled": self.coordinator.data.books_enabled,
            "podcasts_enabled": self.coordinator.data.podcasts_enabled,
        }


class ApertonodoActiveQueuesSensor(SensorEntity):
    """Count of active Apertonodo playback queues for this account (zero PII)."""

    _attr_has_entity_name = True
    _attr_translation_key = "active_queues"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_active_queues"
        self._attr_device_info = _device_info(entry)

    @property
    def native_value(self) -> int:
        """Return number of active queues owned by this config entry."""
        runtime = getattr(self._entry, "runtime_data", None)
        if runtime is None:
            return 0
        return runtime.queue_manager.active_queue_count(self._entry.entry_id)

    async def async_added_to_hass(self) -> None:
        """Subscribe to queue updates."""

        @callback
        def _on_queue_update(_target: str) -> None:
            self.async_write_ha_state()

        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_QUEUE_UPDATED, _on_queue_update))
