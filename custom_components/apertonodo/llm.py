"""Native Home Assistant LLM tools platform for Apertonodo."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

import probatio as p
from homeassistant.components.llm import LLMTools
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers.llm import (
    LLM_API_ASSIST,
    LLMContext,
    Tool,
    ToolAnnotations,
    ToolInput,
    ToolResult,
)

from .acl import (
    get_accessible_entries,
    get_voice_aliases,
    normalize_voice_alias,
    resolve_entry,
)
from .const import CONF_USERNAME, DOMAIN
from .intent import _resolve_player_by_name_or_area
from .services import (
    async_play_album_action,
    async_play_artist_query,
    async_play_audiobook_action,
    async_play_playlist_action,
    async_play_podcast_action,
    async_play_search_query,
    async_play_similar_query,
    resolve_target_player,
)

if TYPE_CHECKING:
    from . import ApertonodoRuntimeData

_ENTRY_TITLE_SUFFIX_RE = re.compile(r"^apertonodo\s*\((.+)\)$", re.IGNORECASE)


class _AccountResolutionError(HomeAssistantError):
    """Structured non-leaking account resolution error."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _is_ru(language: str | None) -> bool:
    return bool(language and language.lower().startswith("ru"))


_MESSAGES: dict[str, dict[str, str]] = {
    "en": {
        "denied": "Access to this Apertonodo account is denied.",
        "account_not_found": "Requested Apertonodo account is not available.",
        "account_ambiguous": "Multiple Apertonodo accounts match that name; use a unique voice alias.",
        "account_multiple": "Multiple Apertonodo accounts are available; specify an account or set a default.",
        "query_required": "Specify what to play.",
        "favorites_empty": "Favorites list is empty; ask for an artist, track, or playlist.",
        "no_player": "No target media player is configured or specified.",
        "queue_not_owned": "No active Apertonodo queue owned by this account on the target player.",
        "play_failed": "Could not start playback in Apertonodo.",
        "podcast_failed": "Could not find or start the requested podcast.",
        "audiobook_failed": "Could not find or start the requested audiobook.",
        "queue_failed": "Could not update the Apertonodo playback queue.",
    },
    "ru": {
        "denied": "Нет доступа к этому профилю Apertonodo.",
        "account_not_found": "Указанный профиль Apertonodo недоступен.",
        "account_ambiguous": "Несколько профилей Apertonodo подходят под это имя; задайте уникальный псевдоним.",
        "account_multiple": "Доступно несколько профилей Apertonodo; укажите профиль или задайте профиль по умолчанию.",
        "query_required": "Укажите, что нужно включить.",
        "favorites_empty": "В Избранном пока нет треков — назовите исполнителя, песню или плейлист.",
        "no_player": "Не выбран и не настроен целевой медиаплеер.",
        "queue_not_owned": "На этом плеере нет активной очереди Apertonodo этого профиля.",
        "play_failed": "Не удалось запустить воспроизведение в Apertonodo.",
        "podcast_failed": "Не удалось найти или запустить подкаст.",
        "audiobook_failed": "Не удалось найти или запустить аудиокнигу.",
        "queue_failed": "Не удалось изменить очередь воспроизведения Apertonodo.",
    },
}


def _msg(language: str | None, key: str) -> str:
    bucket = _MESSAGES["ru"] if _is_ru(language) else _MESSAGES["en"]
    return bucket[key]


def _format_ha_error(err: HomeAssistantError, language: str | None, fallback_key: str) -> str:
    """Map HomeAssistantError to a localized non-leaking message."""
    if isinstance(err, _AccountResolutionError):
        return _msg(language, err.code)
    text = str(err)
    if "Favorites list is empty" in text:
        return _msg(language, "favorites_empty")
    if "No target media player" in text or "cannot be used as a playback target" in text:
        return _msg(language, "no_player")
    if "Multiple Apertonodo accounts" in text:
        return _msg(language, "account_multiple")
    if "No accessible Apertonodo account" in text:
        return _msg(language, "denied")
    return _msg(language, fallback_key)


def _entry_match_keys(entry: ConfigEntry) -> set[str]:
    """Build exact normalized matching keys for a single config entry."""
    keys: set[str] = set(get_voice_aliases(entry))
    raw_username = entry.data.get(CONF_USERNAME)
    if isinstance(raw_username, str) and raw_username.strip():
        try:
            norm_user = normalize_voice_alias(raw_username)
        except ValueError:
            norm_user = ""
        if norm_user:
            keys.add(norm_user)
    raw_title = entry.title
    if isinstance(raw_title, str) and raw_title.strip():
        try:
            norm_title = normalize_voice_alias(raw_title)
        except ValueError:
            norm_title = ""
        if norm_title:
            keys.add(norm_title)
        match = _ENTRY_TITLE_SUFFIX_RE.match(raw_title.strip())
        if match:
            try:
                norm_inner = normalize_voice_alias(match.group(1))
            except ValueError:
                norm_inner = ""
            if norm_inner:
                keys.add(norm_inner)
    return keys


def _resolve_llm_entry(
    hass: HomeAssistant,
    *,
    account: Any,
    llm_context: LLMContext,
) -> tuple[ConfigEntry, ApertonodoRuntimeData]:
    """Resolve and re-authorize the target Apertonodo entry at execution time.

    Security invariants:
    - Missing HA Context is fail-closed (raises Unauthorized).
    - Authenticated HA users (user_id is not None) NEVER select accounts via the
      LLM `account` argument; supplying one is rejected with Unauthorized.
    - Anonymous speaker/satellite contexts (Context with user_id=None) may only
      select among entries already permitted by ACL (`get_accessible_entries`),
      using exact normalized matching with collision detection across entries.
    """
    ctx = llm_context.context
    if ctx is None:
        raise Unauthorized(context=None, entity_id=None, permission="apertonodo_account_access")

    raw_account = "" if account is None else str(account).strip()

    if ctx.user_id is not None:
        if raw_account:
            raise Unauthorized(context=ctx, entity_id=None, permission="apertonodo_account_access")
        return resolve_entry(hass, entry_id=None, context=ctx)

    if not raw_account:
        return resolve_entry(hass, entry_id=None, context=ctx)

    try:
        want = normalize_voice_alias(raw_account)
    except ValueError as err:
        raise _AccountResolutionError("account_not_found") from err
    if not want:
        return resolve_entry(hass, entry_id=None, context=ctx)

    accessible = get_accessible_entries(hass, ctx)
    matched: list[ConfigEntry] = [entry for entry in accessible if want in _entry_match_keys(entry)]

    if not matched:
        raise _AccountResolutionError("account_not_found")
    if len(matched) > 1:
        raise _AccountResolutionError("account_ambiguous")

    return resolve_entry(hass, entry_id=matched[0].entry_id, context=ctx)


class _BaseApertonodoTool(Tool):
    integration = DOMAIN


class ApertonodoPlayMusicTool(_BaseApertonodoTool):
    """Search and play music (track, artist, album, or playlist) from Apertonodo."""

    name = "apertonodo__play_music"
    title = "Play music in Apertonodo"
    description = "Search and play a song, artist, album, or playlist in Apertonodo from the active accessible account."
    annotations = ToolAnnotations(
        read_only=False,
        destructive=False,
        idempotent=False,
        open_world=False,
    )

    def __init__(self, *, allow_account_select: bool) -> None:
        schema: dict[Any, Any] = {
            p.Required("query", description="Song title, artist, album, or playlist name"): str,
            p.Optional(
                "kind",
                default="search",
                description=(
                    "Search type: search (track/general), artist (only this artist), "
                    "similar (similar artists / radio mix for an artist), album, or playlist"
                ),
            ): p.In(["search", "artist", "similar", "album", "playlist"]),
            p.Optional(
                "target_player",
                description="Optional media player name or entity_id if not using the default player",
            ): str,
            p.Optional("area", description="Optional room/area name if the user named a room"): str,
            p.Optional("shuffle", default=False, description="Shuffle queued tracks"): bool,
        }
        if allow_account_select:
            schema[
                p.Optional(
                    "account",
                    description="Optional profile name or voice alias requested on a shared speaker",
                )
            ] = str
        self.parameters = p.Schema(schema)

    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: ToolInput,
        llm_context: LLMContext,
    ) -> ToolResult:
        lang = llm_context.language
        args = tool_input.tool_args
        query = str(args.get("query") or "").strip()
        if not query:
            return ToolResult(data={"status": "error", "message": _msg(lang, "query_required")}, error=True)
        kind = str(args.get("kind") or "search")
        target_name = args.get("target_player")
        area_name = args.get("area")
        shuffle = bool(args.get("shuffle", False))
        account = args.get("account")

        try:
            entry, _runtime = _resolve_llm_entry(hass, account=account, llm_context=llm_context)
            target = _resolve_player_by_name_or_area(
                hass,
                name=str(target_name) if target_name else None,
                area=str(area_name) if area_name else None,
                lang=lang or "en",
            )
            ctx = llm_context.context
            if kind == "artist":
                item = await async_play_artist_query(
                    hass,
                    query=query,
                    target_player=target,
                    entry_id=entry.entry_id,
                    shuffle=shuffle,
                    context=ctx,
                )
            elif kind == "similar":
                item = await async_play_similar_query(
                    hass,
                    query=query,
                    target_player=target,
                    entry_id=entry.entry_id,
                    shuffle=shuffle,
                    context=ctx,
                )
            elif kind == "album":
                item = await async_play_album_action(
                    hass,
                    query=query,
                    target_player=target,
                    entry_id=entry.entry_id,
                    shuffle=shuffle,
                    context=ctx,
                )
            elif kind == "playlist":
                item = await async_play_playlist_action(
                    hass,
                    query=query,
                    target_player=target,
                    entry_id=entry.entry_id,
                    shuffle=shuffle,
                    context=ctx,
                )
            else:
                item = await async_play_search_query(
                    hass,
                    query=query,
                    target_player=target,
                    entry_id=entry.entry_id,
                    shuffle=shuffle,
                    context=ctx,
                )
        except Unauthorized:
            return ToolResult(data={"status": "denied", "message": _msg(lang, "denied")}, error=True)
        except HomeAssistantError as err:
            return ToolResult(
                data={"status": "error", "message": _format_ha_error(err, lang, "play_failed")},
                error=True,
            )

        label = f"{item.artist} — {item.title}" if item.artist else item.title
        return ToolResult(data={"status": "playing", "track": label})


class ApertonodoPlayFavoritesTool(_BaseApertonodoTool):
    """Play the accessible account's Favorites in Apertonodo."""

    name = "apertonodo__play_favorites"
    title = "Play Apertonodo Favorites"
    description = (
        "Play the user's Favorites in Apertonodo. Use for generic requests like "
        "'play music', 'play my favorites', or 'play Apertonodo' without a specific track."
    )
    annotations = ToolAnnotations(
        read_only=False,
        destructive=False,
        idempotent=False,
        open_world=False,
    )

    def __init__(self, *, allow_account_select: bool) -> None:
        schema: dict[Any, Any] = {
            p.Optional("shuffle", default=True, description="Shuffle favorite tracks (default true)"): bool,
            p.Optional(
                "target_player",
                description="Optional media player name or entity_id if not using the default player",
            ): str,
            p.Optional("area", description="Optional room/area name if the user named a room"): str,
        }
        if allow_account_select:
            schema[
                p.Optional(
                    "account",
                    description="Optional profile name or voice alias requested on a shared speaker",
                )
            ] = str
        self.parameters = p.Schema(schema)

    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: ToolInput,
        llm_context: LLMContext,
    ) -> ToolResult:
        lang = llm_context.language
        args = tool_input.tool_args
        shuffle = bool(args.get("shuffle", True))
        target_name = args.get("target_player")
        area_name = args.get("area")
        account = args.get("account")

        try:
            entry, _runtime = _resolve_llm_entry(hass, account=account, llm_context=llm_context)
            target = _resolve_player_by_name_or_area(
                hass,
                name=str(target_name) if target_name else None,
                area=str(area_name) if area_name else None,
                lang=lang or "en",
            )
            item = await async_play_playlist_action(
                hass,
                query="favorites",
                target_player=target,
                entry_id=entry.entry_id,
                shuffle=shuffle,
                context=llm_context.context,
            )
        except Unauthorized:
            return ToolResult(data={"status": "denied", "message": _msg(lang, "denied")}, error=True)
        except HomeAssistantError as err:
            return ToolResult(
                data={"status": "error", "message": _format_ha_error(err, lang, "play_failed")},
                error=True,
            )

        label = f"{item.artist} — {item.title}" if item.artist else item.title
        return ToolResult(data={"status": "playing", "playlist": "favorites", "track": label})


class ApertonodoPlayPodcastTool(_BaseApertonodoTool):
    """Resume or play a podcast from Apertonodo."""

    name = "apertonodo__play_podcast"
    title = "Play podcast in Apertonodo"
    description = "Play a subscribed podcast or resume the latest unfinished episode in Apertonodo."
    annotations = ToolAnnotations(
        read_only=False,
        destructive=False,
        idempotent=False,
        open_world=False,
    )

    def __init__(self, *, allow_account_select: bool) -> None:
        schema: dict[Any, Any] = {
            p.Optional("query", description="Podcast or episode title (omit to resume latest)"): str,
            p.Optional("target_player", description="Optional media player name or entity_id"): str,
            p.Optional("area", description="Optional room/area name"): str,
        }
        if allow_account_select:
            schema[
                p.Optional(
                    "account",
                    description="Optional profile name or voice alias requested on a shared speaker",
                )
            ] = str
        self.parameters = p.Schema(schema)

    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: ToolInput,
        llm_context: LLMContext,
    ) -> ToolResult:
        lang = llm_context.language
        args = tool_input.tool_args
        try:
            entry, _runtime = _resolve_llm_entry(hass, account=args.get("account"), llm_context=llm_context)
            target = _resolve_player_by_name_or_area(
                hass,
                name=str(args["target_player"]) if args.get("target_player") else None,
                area=str(args["area"]) if args.get("area") else None,
                lang=lang or "en",
            )
            item = await async_play_podcast_action(
                hass,
                query=str(args["query"]) if args.get("query") else None,
                target_player=target,
                entry_id=entry.entry_id,
                context=llm_context.context,
            )
        except Unauthorized:
            return ToolResult(data={"status": "denied", "message": _msg(lang, "denied")}, error=True)
        except HomeAssistantError as err:
            return ToolResult(
                data={"status": "error", "message": _format_ha_error(err, lang, "podcast_failed")},
                error=True,
            )
        return ToolResult(data={"status": "playing", "episode": item.title})


class ApertonodoPlayAudiobookTool(_BaseApertonodoTool):
    """Resume or play an audiobook from Apertonodo."""

    name = "apertonodo__play_audiobook"
    title = "Play audiobook in Apertonodo"
    description = "Resume the latest unfinished audiobook or play a shelved book in Apertonodo."
    annotations = ToolAnnotations(
        read_only=False,
        destructive=False,
        idempotent=False,
        open_world=False,
    )

    def __init__(self, *, allow_account_select: bool) -> None:
        schema: dict[Any, Any] = {
            p.Optional("query", description="Book title or author (omit to resume latest)"): str,
            p.Optional("target_player", description="Optional media player name or entity_id"): str,
            p.Optional("area", description="Optional room/area name"): str,
        }
        if allow_account_select:
            schema[
                p.Optional(
                    "account",
                    description="Optional profile name or voice alias requested on a shared speaker",
                )
            ] = str
        self.parameters = p.Schema(schema)

    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: ToolInput,
        llm_context: LLMContext,
    ) -> ToolResult:
        lang = llm_context.language
        args = tool_input.tool_args
        try:
            entry, _runtime = _resolve_llm_entry(hass, account=args.get("account"), llm_context=llm_context)
            target = _resolve_player_by_name_or_area(
                hass,
                name=str(args["target_player"]) if args.get("target_player") else None,
                area=str(args["area"]) if args.get("area") else None,
                lang=lang or "en",
            )
            item = await async_play_audiobook_action(
                hass,
                query=str(args["query"]) if args.get("query") else None,
                target_player=target,
                entry_id=entry.entry_id,
                context=llm_context.context,
            )
        except Unauthorized:
            return ToolResult(data={"status": "denied", "message": _msg(lang, "denied")}, error=True)
        except HomeAssistantError as err:
            return ToolResult(
                data={"status": "error", "message": _format_ha_error(err, lang, "audiobook_failed")},
                error=True,
            )
        return ToolResult(data={"status": "playing", "book": item.title})


class ApertonodoQueueControlTool(_BaseApertonodoTool):
    """Control an active Apertonodo playback queue owned by the resolved account."""

    name = "apertonodo__queue_control"
    title = "Control Apertonodo queue"
    description = (
        "Control the active Apertonodo playback queue: next/previous track, shuffle, clear, "
        "or like/unlike the currently playing track (add/remove in Favorites)."
    )
    annotations = ToolAnnotations(
        read_only=False,
        destructive=False,
        idempotent=False,
        open_world=False,
    )

    def __init__(self, *, allow_account_select: bool) -> None:
        schema: dict[Any, Any] = {
            p.Required(
                "action",
                description="Queue action: next, previous, shuffle, clear, like (add to Favorites), or unlike (remove)",
            ): p.In(["next", "previous", "shuffle", "clear", "like", "unlike"]),
            p.Optional("target_player", description="Optional media player name or entity_id"): str,
            p.Optional("area", description="Optional room/area name"): str,
        }
        if allow_account_select:
            schema[
                p.Optional(
                    "account",
                    description="Optional profile name or voice alias requested on a shared speaker",
                )
            ] = str
        self.parameters = p.Schema(schema)

    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: ToolInput,
        llm_context: LLMContext,
    ) -> ToolResult:
        lang = llm_context.language
        args = tool_input.tool_args
        action = str(args.get("action") or "")
        try:
            entry, runtime = _resolve_llm_entry(hass, account=args.get("account"), llm_context=llm_context)
            resolved_name = _resolve_player_by_name_or_area(
                hass,
                name=str(args["target_player"]) if args.get("target_player") else None,
                area=str(args["area"]) if args.get("area") else None,
                lang=lang or "en",
            )
            target = resolve_target_player(hass, entry, resolved_name)
            existing = runtime.queue_manager.get_queue(target)
            if existing is None or not existing.active or existing.entry_id != entry.entry_id:
                return ToolResult(
                    data={"status": "error", "message": _msg(lang, "queue_not_owned")},
                    error=True,
                )
            ctx = llm_context.context
            if action == "next":
                item = await runtime.queue_manager.async_next(target, context=ctx, only_entry_id=entry.entry_id)
                return ToolResult(data={"status": "next", "track": item.title if item else None})
            if action == "previous":
                item = await runtime.queue_manager.async_previous(target, context=ctx, only_entry_id=entry.entry_id)
                return ToolResult(data={"status": "previous", "track": item.title if item else None})
            if action == "shuffle":
                await runtime.queue_manager.async_set_shuffle(target, True, context=ctx, only_entry_id=entry.entry_id)
                return ToolResult(data={"status": "shuffled"})
            if action == "like":
                item = await runtime.queue_manager.async_set_current_favorite(
                    target, liked=True, context=ctx, only_entry_id=entry.entry_id
                )
                label = f"{item.artist} — {item.title}" if item.artist else item.title
                return ToolResult(data={"status": "liked", "track": label})
            if action == "unlike":
                item = await runtime.queue_manager.async_set_current_favorite(
                    target, liked=False, context=ctx, only_entry_id=entry.entry_id
                )
                label = f"{item.artist} — {item.title}" if item.artist else item.title
                return ToolResult(data={"status": "unliked", "track": label})
            if action == "clear":
                await runtime.queue_manager.async_clear(target, context=ctx, only_entry_id=entry.entry_id)
                return ToolResult(data={"status": "cleared"})
            return ToolResult(
                data={"status": "error", "message": f"Unsupported queue action: {action}"},
                error=True,
            )
        except Unauthorized:
            return ToolResult(data={"status": "denied", "message": _msg(lang, "denied")}, error=True)
        except HomeAssistantError as err:
            return ToolResult(
                data={"status": "error", "message": _format_ha_error(err, lang, "queue_failed")},
                error=True,
            )


def _build_static_prompt(language: str | None, *, allow_account_select: bool) -> str:
    """Return a strictly static, non-PII system prompt for Apertonodo Assist tools."""
    if _is_ru(language):
        account_hint = (
            "\n- Если на общей колонке пользователь явно назвал профиль или псевдоним "
            "(например, «музыка <имя>»), передай это имя в параметр account; иначе оставь account пустым."
            if allow_account_select
            else ""
        )
        return (
            "Музыка, подкасты и аудиокниги работают через сервер Apertonodo "
            "(голосовой ввод может распознавать слово «Apertonodo» с искажениями вроде «апертонодо» / «аперто надо»):\n"
            "- Для включения песни, исполнителя, альбома или плейлиста используй apertonodo__play_music "
            "(если просят «похожее на <артиста>», «что-то вроде <артиста>» или «радио по <артисту>» — "
            'передавай kind="similar" и имя артиста в query).\n'
            "- Для общей просьбы «включи музыку», «включи избранное» или «включи апертонодо» "
            "без конкретного трека используй apertonodo__play_favorites.\n"
            "- Для подкастов используй apertonodo__play_podcast, для аудиокниг — apertonodo__play_audiobook, "
            "для управления очередью и лайков (следующий/предыдущий трек, перемешать, очистить, "
            '«поставь лайк»/«добавь в избранное» → action="like", '
            '«убери лайк»/«удали из избранного» → action="unlike") '
            "— apertonodo__queue_control."
            f"{account_hint}"
        )

    account_hint = (
        "\n- On a shared speaker, if the user explicitly asks for a specific profile or alias, "
        "pass that spoken name in the `account` parameter; otherwise omit `account`."
        if allow_account_select
        else ""
    )
    return (
        "Music, podcasts, and audiobooks are served by Apertonodo:\n"
        "- Use apertonodo__play_music to play a song, artist, album, playlist, or similar artists "
        '(use kind="similar" when the user asks for music similar to an artist, radio, or mix).\n'
        "- Use apertonodo__play_favorites for generic requests like 'play music', 'play my favorites', "
        "or 'play Apertonodo' without a specific track.\n"
        "- Use apertonodo__play_podcast for podcasts, apertonodo__play_audiobook for audiobooks, "
        "and apertonodo__queue_control for next/previous track, shuffle, clearing the queue, "
        'or liking/unliking the current track (action="like" / action="unlike").'
        f"{account_hint}"
    )


@callback
def async_get_tools(hass: HomeAssistant, llm_context: LLMContext, api_id: str) -> LLMTools | None:
    """Expose Apertonodo music/podcast/audiobook tools inside HA AssistAPI."""
    if api_id != LLM_API_ASSIST:
        return None
    ctx = llm_context.context
    if ctx is None:
        return None
    accessible = get_accessible_entries(hass, ctx)
    if not accessible:
        return None

    allow_account_select = ctx.user_id is None and len(accessible) > 1

    tools: list[Tool] = [
        ApertonodoPlayMusicTool(allow_account_select=allow_account_select),
        ApertonodoPlayFavoritesTool(allow_account_select=allow_account_select),
        ApertonodoPlayPodcastTool(allow_account_select=allow_account_select),
        ApertonodoPlayAudiobookTool(allow_account_select=allow_account_select),
        ApertonodoQueueControlTool(allow_account_select=allow_account_select),
    ]
    prompt = _build_static_prompt(llm_context.language, allow_account_select=allow_account_select)
    return LLMTools(tools=tools, prompt=prompt)
