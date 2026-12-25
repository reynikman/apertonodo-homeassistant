"""Unified SeekAdapter abstraction supporting native HA media_seek and Pulsar ESPHome media_seek."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any, Literal

from homeassistant.components.media_player import (
    ATTR_MEDIA_SEEK_POSITION,
    MediaPlayerEntityFeature,
)
from homeassistant.components.media_player import DOMAIN as MEDIA_PLAYER_DOMAIN
from homeassistant.const import ATTR_ENTITY_ID, ATTR_SUPPORTED_FEATURES
from homeassistant.core import Context, Event, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError, ServiceNotFound
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event

_LOGGER = logging.getLogger(__name__)

ESPHOME_DOMAIN = "esphome"
PULSAR_SEEK_SERVICE_SUFFIX = "_media_seek"
PULSAR_STATUS_UNIQUE_ID_SUFFIX = "/text_sensor/Music status"
PULSAR_SEEK_CONFIRM_TIMEOUT_S = 6.0


@dataclass(frozen=True, slots=True)
class SeekResult:
    """Outcome of a seek operation across any player adapter."""

    status: Literal["confirmed", "rejected", "unknown", "unsupported"]
    position_ms: int | None = None
    reason: str = ""


@dataclass(frozen=True, slots=True)
class PulsarTargetInfo:
    """Resolved ESPHome Pulsar media_seek action and companion music_status sensor."""

    service_name: str
    status_entity_id: str | None


def parse_pulsar_music_status(state: State | None) -> dict[str, Any] | None:
    """Parse compact v1 JSON emitted by Pulsar's Music status diagnostic text sensor."""
    if state is None:
        return None
    raw = state.state
    if not isinstance(raw, str) or not raw.startswith("{"):
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("v") != 1:
        return None
    return data


def discover_pulsar_target(hass: HomeAssistant, target_entity_id: str) -> PulsarTargetInfo | None:
    """Deterministically resolve Pulsar's ESPHome media_seek action via config_entry + device_id.

    Never relies on fragile entity_id string rewriting, supports renamed entities and multiple
    stations, and refuses ambiguous matches.
    """
    ent_reg = er.async_get(hass)
    reg_entry = ent_reg.async_get(target_entity_id)
    if reg_entry is None or reg_entry.platform != ESPHOME_DOMAIN or not reg_entry.config_entry_id:
        return None

    cfg_entry = hass.config_entries.async_get_entry(reg_entry.config_entry_id)
    if cfg_entry is None or cfg_entry.domain != ESPHOME_DOMAIN:
        return None

    device_name = str(cfg_entry.data.get("device_name") or "").strip()
    if not device_name:
        return None

    service_name = f"{device_name.replace('-', '_')}{PULSAR_SEEK_SERVICE_SUFFIX}"
    if not hass.services.has_service(ESPHOME_DOMAIN, service_name):
        return None

    status_entity_id: str | None = None
    if reg_entry.device_id:
        matches = [
            e.entity_id
            for e in er.async_entries_for_device(ent_reg, reg_entry.device_id)
            if e.platform == ESPHOME_DOMAIN
            and e.config_entry_id == reg_entry.config_entry_id
            and isinstance(e.unique_id, str)
            and e.unique_id.endswith(PULSAR_STATUS_UNIQUE_ID_SUFFIX)
        ]
        if len(matches) == 1:
            status_entity_id = matches[0]
        elif len(matches) > 1:
            _LOGGER.warning("Ambiguous Pulsar Music status sensors on device %s: %s", reg_entry.device_id, matches)
            return None

    return PulsarTargetInfo(service_name=service_name, status_entity_id=status_entity_id)


def get_pulsar_status(hass: HomeAssistant, target_entity_id: str) -> dict[str, Any] | None:
    """Return latest parsed Pulsar Music status payload for target_entity_id, if available."""
    info = discover_pulsar_target(hass, target_entity_id)
    if info is None or info.status_entity_id is None:
        return None
    return parse_pulsar_music_status(hass.states.get(info.status_entity_id))


def supports_seek(hass: HomeAssistant, target_entity_id: str) -> bool:
    """Return True if target supports either native HA SEEK or Pulsar ESPHome media_seek."""
    if discover_pulsar_target(hass, target_entity_id) is not None:
        return True
    state = hass.states.get(target_entity_id)
    if state is None:
        return False
    features = int(state.attributes.get(ATTR_SUPPORTED_FEATURES) or 0)
    return bool(features & MediaPlayerEntityFeature.SEEK)


def _interpret_pulsar_ack(
    parsed: dict[str, Any],
    request_id: str,
    *,
    initial_boot: str = "",
) -> SeekResult | None:
    boot = str(parsed.get("b") or "")
    if initial_boot and boot and boot != initial_boot:
        return SeekResult(status="unknown", reason="device_restarted")
    if str(parsed.get("rq") or "") != request_id:
        return None
    raw_pos = parsed.get("rpos")
    pos_ms = int(raw_pos) if isinstance(raw_pos, (int, float)) and raw_pos >= 0 else None
    if parsed.get("rok") == 1:
        if pos_ms is None:
            return SeekResult(status="unknown", reason="missing_position")
        return SeekResult(status="confirmed", position_ms=pos_ms)
    return SeekResult(
        status="rejected",
        position_ms=pos_ms,
        reason=str(parsed.get("rerr") or "seek_failed"),
    )


async def async_execute_pulsar_seek(
    hass: HomeAssistant,
    info: PulsarTargetInfo,
    *,
    mode: Literal["absolute", "relative"],
    value_ms: int,
    request_id: str,
    playback_id: str = "",
    context: Context | None = None,
    timeout_s: float = PULSAR_SEEK_CONFIRM_TIMEOUT_S,
) -> SeekResult:
    """Execute Pulsar ESPHome media_seek and await correlated Music status confirmation."""
    initial_status = (
        parse_pulsar_music_status(hass.states.get(info.status_entity_id)) if info.status_entity_id else None
    )
    initial_boot = str(initial_status.get("b") or "") if initial_status else ""

    done_event = asyncio.Event()
    outcome: list[SeekResult] = []
    unsub = None

    if info.status_entity_id is not None:

        @callback
        def _on_status(event: Event) -> None:
            if outcome:
                return
            new_st = event.data.get("new_state")
            parsed = parse_pulsar_music_status(new_st)
            if parsed is None:
                return
            ack = _interpret_pulsar_ack(parsed, request_id, initial_boot=initial_boot)
            if ack is not None:
                outcome.append(ack)
                done_event.set()

        unsub = async_track_state_change_event(hass, [info.status_entity_id], _on_status)

    try:
        try:
            await hass.services.async_call(
                ESPHOME_DOMAIN,
                info.service_name,
                {
                    "mode": mode,
                    "value_ms": int(value_ms),
                    "request_id": request_id,
                    "playback_id": playback_id,
                },
                blocking=True,
                context=context,
            )
        except (HomeAssistantError, ServiceNotFound) as err:
            return SeekResult(status="rejected", reason=f"service_error:{type(err).__name__}")

        if info.status_entity_id is None:
            return SeekResult(status="unknown", reason="no_status_sensor")

        if outcome:
            return outcome[0]

        # Check current state immediately in case the state update arrived during blocking call.
        cur_parsed = parse_pulsar_music_status(hass.states.get(info.status_entity_id))
        if cur_parsed is not None:
            ack = _interpret_pulsar_ack(cur_parsed, request_id, initial_boot=initial_boot)
            if ack is not None:
                return ack

        try:
            await asyncio.wait_for(done_event.wait(), timeout=timeout_s)
        except TimeoutError:
            if outcome:
                return outcome[0]
            late_parsed = parse_pulsar_music_status(hass.states.get(info.status_entity_id))
            if late_parsed is not None:
                ack = _interpret_pulsar_ack(late_parsed, request_id, initial_boot=initial_boot)
                if ack is not None:
                    return ack
            return SeekResult(status="unknown", reason="timeout")

        return outcome[0] if outcome else SeekResult(status="unknown", reason="timeout")
    finally:
        if unsub is not None:
            unsub()


async def async_execute_native_seek(
    hass: HomeAssistant,
    target_entity_id: str,
    *,
    position_ms: int,
    context: Context | None = None,
) -> SeekResult:
    """Execute standard Home Assistant media_player.media_seek."""
    clamped_ms = max(0, int(position_ms))
    try:
        await hass.services.async_call(
            MEDIA_PLAYER_DOMAIN,
            "media_seek",
            {
                ATTR_ENTITY_ID: target_entity_id,
                ATTR_MEDIA_SEEK_POSITION: clamped_ms / 1000.0,
            },
            blocking=True,
            context=context,
        )
    except (HomeAssistantError, ServiceNotFound) as err:
        return SeekResult(status="rejected", reason=f"service_error:{type(err).__name__}")
    return SeekResult(status="confirmed", position_ms=clamped_ms)
