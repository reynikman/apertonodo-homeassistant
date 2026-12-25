"""Native Home Assistant Assist Intent handlers for Apertonodo."""

from __future__ import annotations

import voluptuous as vol
from homeassistant.components.media_player import (
    DOMAIN as MEDIA_PLAYER_DOMAIN,
)
from homeassistant.components.media_player import (
    MediaPlayerEntityFeature,
)
from homeassistant.const import ATTR_SUPPORTED_FEATURES
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import intent

from .acl import resolve_entry
from .const import (
    DOMAIN,
    INTENT_NOW_PLAYING,
    INTENT_PLAY_AUDIOBOOK,
    INTENT_PLAY_MUSIC,
    INTENT_PLAY_PODCAST,
    INTENT_QUEUE_CONTROL,
    INTENT_SEEK,
    REPEAT_ALL,
    REPEAT_OFF,
    REPEAT_ONE,
)
from .services import (
    async_play_album_action,
    async_play_artist_query,
    async_play_audiobook_action,
    async_play_genre_query,
    async_play_playlist_action,
    async_play_podcast_action,
    async_play_search_query,
    async_play_similar_query,
    resolve_target_player,
)


def _is_ru(lang: str | None) -> bool:
    return bool(lang and lang.lower().startswith("ru"))


def _resolve_player_by_name_or_area(
    hass: HomeAssistant,
    *,
    name: str | None,
    area: str | None,
    lang: str | None,
) -> str | None:
    """Resolve media_player entity_id by friendly name or area; never guess on ambiguity."""
    if not name and not area:
        return None

    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    area_reg = ar.async_get(hass)

    # Direct entity_id match
    if name and name.startswith(f"{MEDIA_PLAYER_DOMAIN}."):
        if hass.states.get(name) is not None:
            return name
        raise HomeAssistantError(f"Плеер '{name}' не найден" if _is_ru(lang) else f"Media player '{name}' not found")

    candidates: list[tuple[str, str, str, str, int]] = []
    area_id_filter: str | None = None
    if area:
        area_low = area.strip().lower()
        for a in area_reg.async_list_areas():
            if a.name.lower() == area_low or area_low in [al.lower() for al in (a.aliases or ())]:
                area_id_filter = a.id
                break
        if area_id_filter is None:
            raise HomeAssistantError(f"Комната '{area}' не найдена" if _is_ru(lang) else f"Area '{area}' not found")

    name_low = (name or "").strip().lower()
    for state in hass.states.async_all(MEDIA_PLAYER_DOMAIN):
        reg_entry = ent_reg.async_get(state.entity_id)
        # Skip Apertonodo's own wrappers to avoid duplicates in voice disambiguation.
        if reg_entry is not None and reg_entry.platform == DOMAIN:
            continue
        if area_id_filter is not None:
            ent_area = reg_entry.area_id if reg_entry else None
            if ent_area is None and reg_entry and reg_entry.device_id:
                dev = dev_reg.async_get(reg_entry.device_id)
                ent_area = dev.area_id if dev else None
            if ent_area != area_id_filter:
                continue
        if name_low:
            aliases = {state.name.lower(), state.entity_id.lower()}
            if reg_entry and reg_entry.aliases:
                aliases.update(a.lower() for a in reg_entry.aliases if isinstance(a, str))
            if name_low not in aliases and not any(name_low in al for al in aliases):
                continue
        platform = reg_entry.platform if reg_entry else ""
        feat = int(state.attributes.get(ATTR_SUPPORTED_FEATURES) or 0)
        candidates.append((state.entity_id, state.name, platform, state.state, feat))

    if not candidates:
        raise HomeAssistantError("Подходящий плеер не найден" if _is_ru(lang) else "No matching media player found")
    if len(candidates) > 1:
        # 1) Prefer online/available players over unavailable/unknown ghost entities.
        avail = [c for c in candidates if c[3] not in ("unavailable", "unknown")]
        if avail:
            candidates = avail
    if len(candidates) > 1:
        # 2) Prefer players that actually support PLAY_MEDIA (excludes androidtv_remote remotes).
        playable = [c for c in candidates if c[4] & MediaPlayerEntityFeature.PLAY_MEDIA]
        if playable:
            candidates = playable
    if len(candidates) > 1:
        # 3) Prefer native integrations (dlna_dmr, esphome, cast) over Music Assistant duplicates.
        native = [c for c in candidates if c[2] != "music_assistant"]
        if native:
            candidates = native
    if len(candidates) > 1:
        # 4) Check exact name match before declaring ambiguity.
        if name_low:
            exact = [c for c in candidates if c[1].lower() == name_low]
            if len(exact) == 1:
                return exact[0][0]
        names = ", ".join(c[1] for c in candidates[:5])
        if _is_ru(lang):
            raise HomeAssistantError(f"Найдено несколько плееров ({names}). Уточните, на каком включить.")
        raise HomeAssistantError(f"Multiple players matched ({names}). Please specify which one.")
    return candidates[0][0]


class _BaseApertonodoIntentHandler(intent.IntentHandler):
    """Base handler propagating HA context, ACL, and bilingual speech responses."""

    platforms = {MEDIA_PLAYER_DOMAIN}

    def _reply(self, intent_obj: intent.Intent, speech: str) -> intent.IntentResponse:
        response = intent_obj.create_response()
        response.async_set_speech(speech)
        return response


class ApertonodoPlayMusicIntent(_BaseApertonodoIntentHandler):
    """Play music (track, artist, album, or playlist) from Apertonodo."""

    intent_type = INTENT_PLAY_MUSIC
    description = (
        "Play music from Apertonodo by search query, artist, album, or playlist on a Home Assistant media player."
    )
    slot_schema = {
        vol.Optional("query"): str,
        vol.Optional("artist"): str,
        vol.Optional("title"): str,
        vol.Optional("kind"): vol.In(["search", "artist", "similar", "genre", "album", "playlist"]),
        vol.Optional("target_player"): str,
        vol.Optional("area"): str,
        vol.Optional("shuffle"): bool,
    }

    async def async_handle(self, intent_obj: intent.Intent) -> intent.IntentResponse:
        slots = self.async_validate_slots(intent_obj.slots)
        query = str(slots.get("query", {}).get("value") or "").strip()
        artist = str(slots.get("artist", {}).get("value") or "").strip() or None
        title = str(slots.get("title", {}).get("value") or "").strip() or None
        kind = str(slots.get("kind", {}).get("value") or "search")
        target_name = slots.get("target_player", {}).get("value")
        area_name = slots.get("area", {}).get("value")
        shuffle = bool(slots.get("shuffle", {}).get("value", False))
        lang = intent_obj.language
        if not query and not artist and not title:
            return self._reply(
                intent_obj,
                "Укажите, что нужно включить." if _is_ru(lang) else "Please specify what to play.",
            )
        effective_query = query or f"{artist or ''} {title or ''}".strip()

        try:
            target = _resolve_player_by_name_or_area(intent_obj.hass, name=target_name, area=area_name, lang=lang)
            if kind == "artist" or (kind == "search" and artist and not title and not query):
                item = await async_play_artist_query(
                    intent_obj.hass,
                    query=artist or effective_query,
                    target_player=target,
                    shuffle=shuffle,
                    context=intent_obj.context,
                )
            elif kind == "similar":
                item = await async_play_similar_query(
                    intent_obj.hass,
                    query=artist or effective_query,
                    target_player=target,
                    shuffle=shuffle,
                    context=intent_obj.context,
                )
            elif kind == "genre":
                item = await async_play_genre_query(
                    intent_obj.hass,
                    query=effective_query,
                    target_player=target,
                    shuffle=shuffle,
                    context=intent_obj.context,
                )
            elif kind == "album":
                item = await async_play_album_action(
                    intent_obj.hass,
                    query=effective_query,
                    target_player=target,
                    shuffle=shuffle,
                    context=intent_obj.context,
                )
            elif kind == "playlist":
                item = await async_play_playlist_action(
                    intent_obj.hass,
                    query=effective_query,
                    target_player=target,
                    shuffle=shuffle,
                    context=intent_obj.context,
                )
            else:
                item = await async_play_search_query(
                    intent_obj.hass,
                    query=query,
                    artist=artist,
                    title=title,
                    target_player=target,
                    shuffle=shuffle,
                    context=intent_obj.context,
                )
        except Unauthorized:
            return self._reply(
                intent_obj,
                "Нет доступа к этому аккаунту Apertonodo."
                if _is_ru(lang)
                else "You do not have access to this Apertonodo account.",
            )
        except HomeAssistantError as err:
            return self._reply(intent_obj, str(err))

        label = f"{item.artist} — {item.title}" if item.artist else item.title
        speech = f"Включаю {label}." if _is_ru(lang) else f"Playing {label}."
        return self._reply(intent_obj, speech)


class ApertonodoPlayPodcastIntent(_BaseApertonodoIntentHandler):
    """Resume or start a podcast from Apertonodo."""

    intent_type = INTENT_PLAY_PODCAST
    description = (
        "Play or resume a podcast episode from Apertonodo. Leave query empty to continue the latest unfinished episode."
    )
    slot_schema = {
        vol.Optional("query"): str,
        vol.Optional("target_player"): str,
        vol.Optional("area"): str,
    }

    async def async_handle(self, intent_obj: intent.Intent) -> intent.IntentResponse:
        slots = self.async_validate_slots(intent_obj.slots)
        query = slots.get("query", {}).get("value")
        target_name = slots.get("target_player", {}).get("value")
        area_name = slots.get("area", {}).get("value")
        lang = intent_obj.language

        try:
            target = _resolve_player_by_name_or_area(intent_obj.hass, name=target_name, area=area_name, lang=lang)
            item = await async_play_podcast_action(
                intent_obj.hass,
                query=query,
                target_player=target,
                context=intent_obj.context,
            )
        except Unauthorized:
            return self._reply(
                intent_obj,
                "Нет доступа к этому аккаунту Apertonodo."
                if _is_ru(lang)
                else "You do not have access to this Apertonodo account.",
            )
        except HomeAssistantError as err:
            return self._reply(intent_obj, str(err))

        speech = f"Включаю подкаст: {item.title}." if _is_ru(lang) else f"Playing podcast: {item.title}."
        return self._reply(intent_obj, speech)


class ApertonodoPlayAudiobookIntent(_BaseApertonodoIntentHandler):
    """Resume or start an audiobook from Apertonodo."""

    intent_type = INTENT_PLAY_AUDIOBOOK
    description = "Play or resume an audiobook from Apertonodo from its saved chapter and position."
    slot_schema = {
        vol.Optional("query"): str,
        vol.Optional("target_player"): str,
        vol.Optional("area"): str,
    }

    async def async_handle(self, intent_obj: intent.Intent) -> intent.IntentResponse:
        slots = self.async_validate_slots(intent_obj.slots)
        query = slots.get("query", {}).get("value")
        target_name = slots.get("target_player", {}).get("value")
        area_name = slots.get("area", {}).get("value")
        lang = intent_obj.language

        try:
            target = _resolve_player_by_name_or_area(intent_obj.hass, name=target_name, area=area_name, lang=lang)
            item = await async_play_audiobook_action(
                intent_obj.hass,
                query=query,
                target_player=target,
                context=intent_obj.context,
            )
        except Unauthorized:
            return self._reply(
                intent_obj,
                "Нет доступа к этому аккаунту Apertonodo."
                if _is_ru(lang)
                else "You do not have access to this Apertonodo account.",
            )
        except HomeAssistantError as err:
            return self._reply(intent_obj, str(err))

        speech = f"Продолжаю аудиокнигу: {item.title}." if _is_ru(lang) else f"Playing audiobook: {item.title}."
        return self._reply(intent_obj, speech)


class ApertonodoQueueControlIntent(_BaseApertonodoIntentHandler):
    """Control an active Apertonodo playback queue (next, previous, shuffle, clear)."""

    intent_type = INTENT_QUEUE_CONTROL
    description = (
        "Control active Apertonodo queue: next track, previous track, shuffle, clear, or like/unlike current track."
    )
    slot_schema = {
        vol.Required("action"): vol.In(
            ["next", "previous", "shuffle", "repeat_one", "repeat_all", "repeat_off", "clear", "like", "unlike"]
        ),
        vol.Optional("target_player"): str,
        vol.Optional("area"): str,
    }

    async def async_handle(self, intent_obj: intent.Intent) -> intent.IntentResponse:
        slots = self.async_validate_slots(intent_obj.slots)
        action = str(slots["action"]["value"])
        target_name = slots.get("target_player", {}).get("value")
        area_name = slots.get("area", {}).get("value")
        lang = intent_obj.language

        try:
            entry, runtime = resolve_entry(intent_obj.hass, context=intent_obj.context)
            resolved_name = _resolve_player_by_name_or_area(
                intent_obj.hass, name=target_name, area=area_name, lang=lang
            )
            target = resolve_target_player(intent_obj.hass, entry, resolved_name, context=intent_obj.context)

            if action == "next":
                item = await runtime.queue_manager.async_next(
                    target, context=intent_obj.context, only_entry_id=entry.entry_id
                )
                if item:
                    msg = f"Следующий трек: {item.title}." if _is_ru(lang) else f"Next track: {item.title}."
                else:
                    msg = "Очередь закончилась." if _is_ru(lang) else "End of queue."
            elif action == "previous":
                item = await runtime.queue_manager.async_previous(
                    target, context=intent_obj.context, only_entry_id=entry.entry_id
                )
                if item:
                    msg = f"Предыдущий трек: {item.title}." if _is_ru(lang) else f"Previous track: {item.title}."
                else:
                    msg = "Нет активной очереди." if _is_ru(lang) else "No active queue."
            elif action == "shuffle":
                await runtime.queue_manager.async_set_shuffle(
                    target, True, context=intent_obj.context, only_entry_id=entry.entry_id
                )
                msg = "Перемешал очередь." if _is_ru(lang) else "Queue shuffled."
            elif action in ("repeat_one", "repeat_all", "repeat_off"):
                rep_map = {"repeat_one": REPEAT_ONE, "repeat_all": REPEAT_ALL, "repeat_off": REPEAT_OFF}
                mode = await runtime.queue_manager.async_set_repeat(
                    target, rep_map[action], context=intent_obj.context, only_entry_id=entry.entry_id
                )
                if mode == REPEAT_ONE:
                    msg = "Включил повтор текущего трека." if _is_ru(lang) else "Repeat one enabled."
                elif mode == REPEAT_ALL:
                    msg = "Включил повтор очереди." if _is_ru(lang) else "Repeat all enabled."
                else:
                    msg = "Выключил повтор." if _is_ru(lang) else "Repeat disabled."
            elif action == "like":
                item = await runtime.queue_manager.async_set_current_favorite(
                    target, liked=True, context=intent_obj.context, only_entry_id=entry.entry_id
                )
                label = f"{item.artist} — {item.title}" if item.artist else item.title
                msg = f"Добавил {label} в избранное." if _is_ru(lang) else f"Added {label} to Favorites."
            elif action == "unlike":
                item = await runtime.queue_manager.async_set_current_favorite(
                    target, liked=False, context=intent_obj.context, only_entry_id=entry.entry_id
                )
                label = f"{item.artist} — {item.title}" if item.artist else item.title
                msg = f"Убрал {label} из избранного." if _is_ru(lang) else f"Removed {label} from Favorites."
            elif action == "clear":
                await runtime.queue_manager.async_clear(
                    target, context=intent_obj.context, only_entry_id=entry.entry_id
                )
                msg = "Очередь очищена." if _is_ru(lang) else "Queue cleared."
            else:
                raise HomeAssistantError(f"Unsupported queue action: {action}")
        except Unauthorized:
            return self._reply(
                intent_obj,
                "Нет доступа к этому аккаунту Apertonodo."
                if _is_ru(lang)
                else "You do not have access to this Apertonodo account.",
            )
        except HomeAssistantError as err:
            return self._reply(intent_obj, str(err))

        return self._reply(intent_obj, msg)


class ApertonodoSeekIntent(_BaseApertonodoIntentHandler):
    """Seek forward, backward, or to an exact position in active Apertonodo playback."""

    intent_type = INTENT_SEEK
    description = "Seek forward/backward by offset_seconds or jump to position_seconds."
    slot_schema = {
        vol.Optional("offset_seconds"): vol.Coerce(float),
        vol.Optional("position_seconds"): vol.Coerce(float),
        vol.Optional("target_player"): str,
        vol.Optional("area"): str,
    }

    async def async_handle(self, intent_obj: intent.Intent) -> intent.IntentResponse:
        slots = self.async_validate_slots(intent_obj.slots)
        offset_s = slots.get("offset_seconds", {}).get("value")
        pos_s = slots.get("position_seconds", {}).get("value")
        target_name = slots.get("target_player", {}).get("value")
        area_name = slots.get("area", {}).get("value")
        lang = intent_obj.language
        try:
            entry, runtime = resolve_entry(intent_obj.hass, context=intent_obj.context)
            resolved_name = _resolve_player_by_name_or_area(
                intent_obj.hass, name=target_name, area=area_name, lang=lang
            )
            target = resolve_target_player(intent_obj.hass, entry, resolved_name, context=intent_obj.context)
            res = await runtime.queue_manager.async_seek(
                target,
                offset_seconds=offset_s,
                position_seconds=pos_s,
                context=intent_obj.context,
                only_entry_id=entry.entry_id,
            )
        except Unauthorized:
            return self._reply(
                intent_obj,
                "Нет доступа к этому аккаунту Apertonodo."
                if _is_ru(lang)
                else "You do not have access to this Apertonodo account.",
            )
        except HomeAssistantError as err:
            return self._reply(intent_obj, str(err))

        if res.status == "confirmed":
            msg = "Перемотал." if _is_ru(lang) else "Seek complete."
        elif res.status == "unsupported":
            msg = "Этот плеер не поддерживает перемотку." if _is_ru(lang) else "This player does not support seeking."
        elif res.reason == "out_of_range":
            msg = "Позиция за пределами длительности трека." if _is_ru(lang) else "Target position is out of range."
        elif res.reason == "not_seekable":
            msg = "Этот поток нельзя перемотать." if _is_ru(lang) else "This stream is not seekable."
        else:
            msg = "Не удалось перемотать." if _is_ru(lang) else "Could not seek."
        return self._reply(intent_obj, msg)


class ApertonodoNowPlayingIntent(_BaseApertonodoIntentHandler):
    """Report currently playing Apertonodo track/podcast/audiobook."""

    intent_type = INTENT_NOW_PLAYING
    description = "Report currently playing track, artist, and remaining time."
    slot_schema = {
        vol.Optional("target_player"): str,
        vol.Optional("area"): str,
    }

    async def async_handle(self, intent_obj: intent.Intent) -> intent.IntentResponse:
        slots = self.async_validate_slots(intent_obj.slots)
        target_name = slots.get("target_player", {}).get("value")
        area_name = slots.get("area", {}).get("value")
        lang = intent_obj.language
        try:
            entry, runtime = resolve_entry(intent_obj.hass, context=intent_obj.context)
            resolved_name = _resolve_player_by_name_or_area(
                intent_obj.hass, name=target_name, area=area_name, lang=lang
            )
            target = resolve_target_player(intent_obj.hass, entry, resolved_name, context=intent_obj.context)
            snap = await runtime.queue_manager.async_get_now_playing(
                target,
                context=intent_obj.context,
                only_entry_id=entry.entry_id,
            )
        except Unauthorized:
            return self._reply(
                intent_obj,
                "Нет доступа к этому аккаунту Apertonodo."
                if _is_ru(lang)
                else "You do not have access to this Apertonodo account.",
            )
        except HomeAssistantError as err:
            return self._reply(intent_obj, str(err))

        if not snap.get("active"):
            msg = "Сейчас ничего не играет." if _is_ru(lang) else "Nothing is playing right now."
            return self._reply(intent_obj, msg)
        title = snap.get("title") or ""
        artist = snap.get("artist") or ""
        label = f"{artist} — {title}" if artist else title
        msg = f"Сейчас играет {label}." if _is_ru(lang) else f"Now playing {label}."
        return self._reply(intent_obj, msg)


async def async_setup_intents(hass: HomeAssistant) -> None:
    """Register Apertonodo intent handlers once (idempotent across HA intent loader and entry setup)."""
    existing: dict[str, intent.IntentHandler] = hass.data.get(intent.DATA_KEY) or {}
    for handler in (
        ApertonodoPlayMusicIntent(),
        ApertonodoPlayPodcastIntent(),
        ApertonodoPlayAudiobookIntent(),
        ApertonodoQueueControlIntent(),
        ApertonodoSeekIntent(),
        ApertonodoNowPlayingIntent(),
    ):
        if isinstance(existing.get(handler.intent_type), type(handler)):
            continue
        intent.async_register(hass, handler)
