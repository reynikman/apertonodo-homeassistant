"""Domain-level services for Apertonodo queue playback and control."""

from __future__ import annotations

import asyncio
import random
import re
from typing import Any

import voluptuous as vol
from homeassistant.components.media_player import DOMAIN as MEDIA_PLAYER_DOMAIN
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Context, HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er

from .acl import resolve_entry
from .api import ApertonodoError, validate_uuid
from .const import (
    AUTO_CONTINUE_ARTIST,
    AUTO_CONTINUE_CHOICES,
    AUTO_CONTINUE_MIX,
    AUTO_CONTINUE_OFF,
    CONF_AUTO_CONTINUE,
    CONF_DEFAULT_PLAYER,
    CONF_WRAPPED_PLAYERS,
    DOMAIN,
    SERVICE_CLEAR_QUEUE,
    SERVICE_NEXT_TRACK,
    SERVICE_PLAY_ALBUM,
    SERVICE_PLAY_ARTIST,
    SERVICE_PLAY_AUDIOBOOK,
    SERVICE_PLAY_PLAYLIST,
    SERVICE_PLAY_PODCAST,
    SERVICE_PLAY_SEARCH,
    SERVICE_PREVIOUS_TRACK,
    SERVICE_SET_CURRENT_FAVORITE,
    SERVICE_SHUFFLE_QUEUE,
    SERVICE_TRANSFER_PLAYBACK,
)
from .queue import QueueItem

ATTR_ENTRY_ID = "entry_id"
ATTR_TARGET_PLAYER = "target_player"
ATTR_SOURCE_PLAYER = "source_player"
ATTR_WAKE_REMOTE = "wake_remote"
ATTR_WAKE_MAC = "wake_mac"
ATTR_QUERY = "query"
ATTR_PLAYLIST_ID = "playlist_id"
ATTR_ALBUM_ID = "album_id"
ATTR_BOOK_ID = "book_id"
ATTR_SHUFFLE = "shuffle"
ATTR_LIKED = "liked"

_SEARCH_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_BRACKET_SEGMENT_RE = re.compile(r"[\(\[]([^\)\]]+)[\)\]]")
_COVER_MARKER_RE = re.compile(
    r"(?:"
    r"\bcovers?\b|\btributes?\b|\bkaraoke\b|\binstrumentals?\b|\bremixe?s?\b|\blullab(?:y|ies)\b"
    r"|\b8[-\s]?bit\b|\bpiano\s+version\b|\bacoustic\s+cover\b"
    r"|\bкавер\w*|\bтрибьют\w*|\bкараоке\b|\bинструментал\w*|\bремикс\w*"
    r")",
    re.UNICODE,
)
_LIVE_MARKER_RE = re.compile(
    r"\b(?:live|concert|unplugged|bootleg|концерт\w*|вживую|лайв\w*)\b",
    re.UNICODE | re.IGNORECASE,
)


def _prefer_studio_tracks(query: str, tracks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep relative order while moving live/concert recordings after studio versions unless requested."""
    if _LIVE_MARKER_RE.search(_norm_search_text(query)):
        return tracks
    studio: list[dict[str, Any]] = []
    live: list[dict[str, Any]] = []
    for t in tracks:
        meta = f"{t.get('title') or ''} {t.get('album') or t.get('album_title') or ''}"
        if _LIVE_MARKER_RE.search(meta):
            live.append(t)
        else:
            studio.append(t)
    return studio + live


def unwrap_target_player(hass: HomeAssistant, entity_id: str) -> str:
    """If entity_id is an Apertonodo wrapper media_player, resolve its real target via exact unique_id."""
    ent_reg = er.async_get(hass)
    reg_entry = ent_reg.async_get(entity_id)
    if reg_entry is None or reg_entry.platform != DOMAIN:
        return entity_id
    from homeassistant.util import slugify

    cfg_entries = (
        [hass.config_entries.async_get_entry(reg_entry.config_entry_id)]
        if reg_entry.config_entry_id
        else list(hass.config_entries.async_entries(DOMAIN))
    )
    for entry in cfg_entries:
        if entry is None:
            continue
        for wrapped in entry.options.get(CONF_WRAPPED_PLAYERS) or []:
            short = slugify(str(wrapped).removeprefix(f"{MEDIA_PLAYER_DOMAIN}."))
            if reg_entry.unique_id == f"{entry.entry_id}_wrap_{short}":
                return str(wrapped)
    raise HomeAssistantError(f"Cannot unwrap Apertonodo wrapper entity '{entity_id}'")


def resolve_target_player(
    hass: HomeAssistant,
    entry: ConfigEntry,
    explicit_target: str | None,
) -> str:
    """Resolve target media_player entity_id, unwrapping wrappers and checking default_player."""
    candidate = (explicit_target or "").strip() or str(entry.options.get(CONF_DEFAULT_PLAYER) or "").strip()
    if not candidate:
        raise HomeAssistantError(
            "No target media player specified and no default player configured in Apertonodo options"
        )
    resolved = unwrap_target_player(hass, candidate)
    if hass.states.get(resolved) is None:
        raise HomeAssistantError(f"Media player '{resolved}' was not found")
    return resolved


def _track_to_item(track: dict[str, Any], *, album_name: str = "", cover: str | None = None) -> QueueItem:
    return QueueItem(
        kind="track",
        title=str(track.get("title") or "Untitled"),
        artist=str(track.get("artist") or track.get("artist_name") or ""),
        album=album_name or str(track.get("album") or track.get("album_title") or ""),
        duration_ms=int(track.get("duration_ms") or 0),
        artwork_path=str(track.get("artwork_url") or cover or "") or None,
        track_id=str(track["id"]),
    )


def _norm_search_text(value: str) -> str:
    """Casefold and fold Cyrillic 'ё' to 'е' for consistent search matching."""
    return value.casefold().replace("ё", "е")


def _rank_search_tracks(query: str, tracks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Prefer original artist matches and penalize covers/tributes/karaoke unless explicitly requested."""
    q_norm = _norm_search_text(query).strip()
    raw_tokens = _SEARCH_TOKEN_RE.findall(q_norm)
    q_tokens = list(dict.fromkeys(tok for tok in raw_tokens if len(tok) >= 2))
    if not q_tokens:
        q_tokens = list(dict.fromkeys(raw_tokens))
    wants_cover = bool(_COVER_MARKER_RE.search(q_norm))
    wants_live = bool(_LIVE_MARKER_RE.search(q_norm))

    def _score(idx_track: tuple[int, dict[str, Any]]) -> tuple[int, int, int, int, int, int, int, int]:
        idx, track = idx_track
        title = _norm_search_text(str(track.get("title") or "")).strip()
        artist = _norm_search_text(str(track.get("artist") or track.get("artist_name") or "")).strip()
        album = _norm_search_text(str(track.get("album") or track.get("album_title") or "")).strip()
        a_tokens = set(_SEARCH_TOKEN_RE.findall(artist))
        t_tokens = set(_SEARCH_TOKEN_RE.findall(title))
        artist_hits = sum(1 for tok in q_tokens if tok in a_tokens)
        title_hits = sum(1 for tok in q_tokens if tok in t_tokens)

        is_cover = 0
        if not wants_cover:
            if _COVER_MARKER_RE.search(title) or _COVER_MARKER_RE.search(artist):
                is_cover = 1
            elif artist_hits == 0 and q_tokens:
                # e.g. "Nothing Else Matters (Metallica)" by a cover artist
                for seg in _BRACKET_SEGMENT_RE.findall(title):
                    seg_tokens = set(_SEARCH_TOKEN_RE.findall(seg))
                    if any(tok in seg_tokens for tok in q_tokens):
                        is_cover = 1
                        break

        is_live = 1 if (not wants_live and bool(_LIVE_MARKER_RE.search(f"{title} {album}"))) else 0
        has_artist = 1 if artist_hits > 0 else 0
        both_hit = 1 if (artist_hits > 0 and title_hits > 0) else 0
        exact_match = 1 if (q_norm and (artist == q_norm or title == q_norm)) else 0
        clean_title = 1 if ("(" not in title and "[" not in title) else 0
        return (-is_cover, has_artist, both_hit, exact_match, artist_hits + title_hits, -is_live, clean_title, -idx)

    return [track for _, track in sorted(enumerate(tracks), key=_score, reverse=True)]


async def async_play_search_query(
    hass: HomeAssistant,
    *,
    query: str,
    target_player: str | None = None,
    entry_id: str | None = None,
    shuffle: bool = False,
    context: Context | None = None,
) -> QueueItem:
    """Search Apertonodo catalog and start managed queue playback."""
    entry, runtime = resolve_entry(hass, entry_id=entry_id, context=context)
    target = resolve_target_player(hass, entry, target_player)
    req_gen = runtime.queue_manager.begin_play_request(target)
    try:
        res = await runtime.client.search(query, limit=20)
        tracks = _rank_search_tracks(query, [t for t in (res.get("tracks") or []) if t.get("id")])
        if not tracks:
            artists = res.get("artists") or []
            if artists and artists[0].get("name"):
                tracks = _prefer_studio_tracks(
                    query, await runtime.client.artist_songs(name=str(artists[0]["name"]), limit=30)
                )
    except ApertonodoError as err:
        raise HomeAssistantError(f"Apertonodo search failed: {err}") from err
    if not runtime.queue_manager.is_play_request_current(target, req_gen):
        raise HomeAssistantError("Playback cancelled")
    if not tracks:
        raise HomeAssistantError(f"Nothing found in Apertonodo for '{query}'")

    items = [_track_to_item(t) for t in tracks if t.get("id")]
    raw_ac = str(entry.options.get(CONF_AUTO_CONTINUE) or AUTO_CONTINUE_MIX)
    ac_mode = raw_ac if raw_ac in AUTO_CONTINUE_CHOICES else AUTO_CONTINUE_MIX
    seed_artist = items[0].artist if items and items[0].artist else None
    if ac_mode in (AUTO_CONTINUE_MIX, AUTO_CONTINUE_ARTIST) and seed_artist:
        # Keep an immediate local buffer of up to 8 unique studio-ranked tracks so playback
        # never stops after 1 track if background auto-mix replenish fails or returns empty.
        seen_keys: set[str] = set()
        buffered: list[QueueItem] = []
        seed_cf = _norm_search_text(seed_artist)
        for it in items:
            key = f"{_norm_search_text(it.artist)}::{_norm_search_text(it.title)}"
            if key in seen_keys:
                continue
            if buffered and _norm_search_text(it.artist) != seed_cf:
                continue
            seen_keys.add(key)
            buffered.append(it)
            if len(buffered) >= 8:
                break
        play_list = buffered or [items[0]]
    else:
        play_list = items
    return await runtime.queue_manager.async_play_items(
        entry.entry_id,
        target,
        play_list,
        shuffle=shuffle,
        context=context,
        auto_continue_mode=ac_mode,
        seed_artist=seed_artist,
        expected_request_gen=req_gen,
    )


async def async_play_artist_query(
    hass: HomeAssistant,
    *,
    query: str,
    target_player: str | None = None,
    entry_id: str | None = None,
    shuffle: bool = False,
    context: Context | None = None,
) -> QueueItem:
    """Play top songs for a named artist."""
    entry, runtime = resolve_entry(hass, entry_id=entry_id, context=context)
    target = resolve_target_player(hass, entry, target_player)
    req_gen = runtime.queue_manager.begin_play_request(target)
    try:
        tracks = await runtime.client.artist_songs(name=query, limit=30)
        if not tracks:
            res = await runtime.client.search(query, limit=10)
            artists = res.get("artists") or []
            if artists and artists[0].get("name"):
                tracks = await runtime.client.artist_songs(name=str(artists[0]["name"]), limit=30)
    except ApertonodoError as err:
        raise HomeAssistantError(f"Failed to load artist '{query}': {err}") from err
    if not runtime.queue_manager.is_play_request_current(target, req_gen):
        raise HomeAssistantError("Playback cancelled")

    tracks = _prefer_studio_tracks(query, tracks)
    items = [_track_to_item(t) for t in tracks if t.get("id")]
    if not items:
        raise HomeAssistantError(f"No playable songs found for artist '{query}'")
    raw_ac = str(entry.options.get(CONF_AUTO_CONTINUE) or AUTO_CONTINUE_MIX)
    ac_mode = AUTO_CONTINUE_ARTIST if raw_ac != AUTO_CONTINUE_OFF else AUTO_CONTINUE_OFF
    seed_artist = items[0].artist if items[0].artist else query
    return await runtime.queue_manager.async_play_items(
        entry.entry_id,
        target,
        items,
        shuffle=shuffle,
        context=context,
        auto_continue_mode=ac_mode,
        seed_artist=seed_artist,
        expected_request_gen=req_gen,
    )


def _select_fast_similar_tracks(
    query: str,
    raw_tracks: list[dict[str, Any]],
    *,
    limit: int = 2,
) -> list[QueueItem]:
    """Pick top popular studio tracks from a similar artist (preserving Last.fm order and preferring playable)."""
    studio_ordered = _prefer_studio_tracks(query, [t for t in raw_tracks if t.get("id")])
    playable_first = [t for t in studio_ordered if t.get("playable") is not False] + [
        t for t in studio_ordered if t.get("playable") is False
    ]
    seen_ids: set[str] = set()
    seen_keys: set[str] = set()
    selected: list[QueueItem] = []
    for t in playable_first:
        tid = str(t.get("id") or "")
        if not tid or tid in seen_ids:
            continue
        it = _track_to_item(t)
        key = f"{_norm_search_text(it.artist)}::{_norm_search_text(it.title)}"
        if key in seen_keys:
            continue
        seen_ids.add(tid)
        seen_keys.add(key)
        selected.append(it)
        if len(selected) >= limit:
            break
    return selected


async def async_play_similar_query(
    hass: HomeAssistant,
    *,
    query: str,
    target_player: str | None = None,
    entry_id: str | None = None,
    shuffle: bool = False,
    context: Context | None = None,
) -> QueueItem:
    """Play popular studio tracks from artists similar to the requested artist with fast parallel start."""
    entry, runtime = resolve_entry(hass, entry_id=entry_id, context=context)
    target = resolve_target_player(hass, entry, target_player)
    req_gen = runtime.queue_manager.begin_play_request(target)
    seed_name = query.strip()
    art_data: dict[str, Any] = {}
    items: list[QueueItem] = []
    try:
        art_data = await runtime.client.artist(name=seed_name)
        if not runtime.queue_manager.is_play_request_current(target, req_gen):
            raise HomeAssistantError("Playback cancelled")
        if not art_data.get("similar") and not art_data.get("top_tracks"):
            res = await runtime.client.search(seed_name, limit=10)
            artists = res.get("artists") or []
            resolved_name = str(artists[0].get("name") or "").strip() if artists else ""
            if not resolved_name:
                search_tracks = _rank_search_tracks(seed_name, [t for t in (res.get("tracks") or []) if t.get("id")])
                if search_tracks:
                    resolved_name = str(
                        search_tracks[0].get("artist") or search_tracks[0].get("artist_name") or ""
                    ).strip()
            if resolved_name and _norm_search_text(resolved_name) != _norm_search_text(seed_name):
                seed_name = resolved_name
                art_data = await runtime.client.artist(name=seed_name)
                if not runtime.queue_manager.is_play_request_current(target, req_gen):
                    raise HomeAssistantError("Playback cancelled")

        # Race up to 3 top similar artists in parallel via as_completed: start playback as soon as the
        # FIRST artist returns popular studio hits, while QueueManager's background mix_task queues more.
        seed_cf = _norm_search_text(seed_name)
        candidates = [
            str(sim.get("name") or "").strip()
            for sim in (art_data.get("similar") or [])
            if str(sim.get("name") or "").strip() and _norm_search_text(str(sim.get("name") or "")) != seed_cf
        ]
        top_pool = candidates[:6]
        random.shuffle(top_pool)
        chosen_similar = top_pool[:3]

        if chosen_similar:
            tasks = [
                asyncio.create_task(runtime.client.artist_songs(name=sim_name, limit=8)) for sim_name in chosen_similar
            ]
            try:
                for fut in asyncio.as_completed(tasks):
                    if not runtime.queue_manager.is_play_request_current(target, req_gen):
                        raise HomeAssistantError("Playback cancelled")
                    try:
                        sim_songs = await fut
                    except ApertonodoError:
                        continue
                    picked = _select_fast_similar_tracks(query, sim_songs, limit=2)
                    if picked:
                        items = picked
                        break
            finally:
                for t in tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

        if not items:
            fallback = list(art_data.get("top_tracks") or [])
            if not fallback:
                fallback = await runtime.client.artist_songs(name=seed_name, limit=15)
            items = _select_fast_similar_tracks(query, fallback, limit=5)
    except ApertonodoError as err:
        raise HomeAssistantError(f"Failed to load music similar to '{query}': {err}") from err

    if not runtime.queue_manager.is_play_request_current(target, req_gen):
        raise HomeAssistantError("Playback cancelled")
    if not items:
        raise HomeAssistantError(f"No similar music found for '{query}'")

    return await runtime.queue_manager.async_play_items(
        entry.entry_id,
        target,
        items,
        shuffle=shuffle,
        preserve_order=not shuffle,
        context=context,
        auto_continue_mode=AUTO_CONTINUE_MIX,
        seed_artist=seed_name,
        expected_request_gen=req_gen,
    )


async def async_play_album_action(
    hass: HomeAssistant,
    *,
    album_id: str | None = None,
    query: str | None = None,
    target_player: str | None = None,
    entry_id: str | None = None,
    shuffle: bool = False,
    context: Context | None = None,
) -> QueueItem:
    """Play an album by UUID or by search query."""
    entry, runtime = resolve_entry(hass, entry_id=entry_id, context=context)
    target = resolve_target_player(hass, entry, target_player)

    resolved_album_id = album_id
    if not resolved_album_id and query:
        res = await runtime.client.search(query, limit=10)
        artists = res.get("artists") or []
        if artists and artists[0].get("name"):
            artist_data = await runtime.client.artist(name=str(artists[0]["name"]))
            albums = artist_data.get("albums") or []
            q_low = query.lower()
            matched = [a for a in albums if q_low in str(a.get("title", "")).lower()]
            chosen = matched[0] if matched else (albums[0] if albums else None)
            if chosen and chosen.get("id"):
                resolved_album_id = str(chosen["id"])

    if not resolved_album_id:
        raise HomeAssistantError("Album not found")

    try:
        data = await runtime.client.album(resolved_album_id)
    except (ApertonodoError, ValueError) as err:
        raise HomeAssistantError(f"Failed to load album: {err}") from err

    album = data.get("album") or {}
    album_title = str(album.get("title") or "")
    cover = album.get("cover")
    items = [_track_to_item(t, album_name=album_title, cover=cover) for t in (data.get("tracks") or []) if t.get("id")]
    if not items:
        raise HomeAssistantError("Album has no playable tracks")
    return await runtime.queue_manager.async_play_items(entry.entry_id, target, items, shuffle=shuffle, context=context)


async def async_play_playlist_action(
    hass: HomeAssistant,
    *,
    playlist_id: str | None = None,
    query: str | None = None,
    target_player: str | None = None,
    entry_id: str | None = None,
    shuffle: bool = False,
    context: Context | None = None,
) -> QueueItem:
    """Play favorites or a user playlist by ID or name."""
    entry, runtime = resolve_entry(hass, entry_id=entry_id, context=context)
    target = resolve_target_player(hass, entry, target_player)

    if query and query.strip().lower() in ("favorites", "favourites", "избранное", "любимые", "любимое"):
        tracks = await runtime.client.favorites()
        items = [_track_to_item(t) for t in tracks if t.get("id")]
        if not items:
            raise HomeAssistantError("Favorites list is empty")
        return await runtime.queue_manager.async_play_items(
            entry.entry_id, target, items, shuffle=shuffle, context=context
        )

    pid = playlist_id
    if not pid and query:
        playlists = await runtime.client.playlists()
        q_low = query.strip().lower()
        exact = [p for p in playlists if str(p.get("name", "")).strip().lower() == q_low]
        partial = [p for p in playlists if q_low in str(p.get("name", "")).strip().lower()]
        matches = exact or partial
        if not matches:
            raise HomeAssistantError(f"Playlist '{query}' not found")
        if len(matches) > 1 and not exact:
            names = ", ".join(str(p.get("name")) for p in matches[:5])
            raise HomeAssistantError(f"Multiple playlists match '{query}': {names}")
        pid = str(matches[0]["id"])

    if not pid:
        raise HomeAssistantError("Specify playlist_id or playlist name")

    data = await runtime.client.playlist(pid)
    items = [_track_to_item(t) for t in (data.get("tracks") or []) if t.get("id")]
    if not items:
        raise HomeAssistantError("Playlist is empty")
    return await runtime.queue_manager.async_play_items(entry.entry_id, target, items, shuffle=shuffle, context=context)


async def async_play_podcast_action(
    hass: HomeAssistant,
    *,
    query: str | None = None,
    target_player: str | None = None,
    entry_id: str | None = None,
    context: Context | None = None,
) -> QueueItem:
    """Resume unfinished podcast or play matching episode from subscriptions."""
    entry, runtime = resolve_entry(hass, entry_id=entry_id, context=context)
    target = resolve_target_player(hass, entry, target_player)

    status = runtime.coordinator.data
    if status is not None and not status.podcasts_enabled:
        raise HomeAssistantError("Podcasts feature is disabled on this Apertonodo server")

    q_low = (query or "").strip().lower()
    if not q_low:
        cont = await runtime.client.podcast_continue(limit=10)
        if not cont:
            cont = await runtime.client.podcast_new(limit=10)
        if not cont:
            raise HomeAssistantError("No podcast episodes available to play")
        ep = cont[0]
        item = QueueItem(
            kind="podcast",
            title=str(ep.get("title") or "Podcast Episode"),
            artist=str(ep.get("feed_title") or ""),
            duration_ms=int(ep.get("duration_ms") or 0),
            external_artwork_url=str(ep.get("image") or "") or None,
            feed_url=str(ep.get("feed_url") or ""),
            episode_guid=str(ep.get("guid") or ""),
            audio_url=str(ep.get("audio_url") or ""),
            audio_type=str(ep.get("audio_type") or "audio/mpeg"),
            resume_position_ms=int(ep.get("position_ms") or 0),
        )
        return await runtime.queue_manager.async_play_items(entry.entry_id, target, [item], context=context)

    # Search continue list first, then subscribed feeds.
    cont = await runtime.client.podcast_continue(limit=20)
    for ep in cont:
        hay = f"{ep.get('feed_title', '')} {ep.get('title', '')}".lower()
        if q_low in hay and ep.get("audio_url"):
            item = QueueItem(
                kind="podcast",
                title=str(ep.get("title") or "Podcast Episode"),
                artist=str(ep.get("feed_title") or ""),
                duration_ms=int(ep.get("duration_ms") or 0),
                external_artwork_url=str(ep.get("image") or "") or None,
                feed_url=str(ep.get("feed_url") or ""),
                episode_guid=str(ep.get("guid") or ""),
                audio_url=str(ep.get("audio_url") or ""),
                audio_type=str(ep.get("audio_type") or "audio/mpeg"),
                resume_position_ms=int(ep.get("position_ms") or 0),
            )
            return await runtime.queue_manager.async_play_items(entry.entry_id, target, [item], context=context)

    subs = await runtime.client.podcasts()
    matched_sub = next(
        (s for s in subs if q_low in f"{s.get('title', '')} {s.get('author', '')}".lower()),
        None,
    )
    if matched_sub is None:
        raise HomeAssistantError(f"Subscribed podcast '{query}' not found")
    feed_url = str(matched_sub["feed_url"])
    eps = await runtime.client.podcast_episodes(feed_url, limit=20)
    items = [
        QueueItem(
            kind="podcast",
            title=str(ep.get("title") or "Episode"),
            artist=str(matched_sub.get("title") or ""),
            duration_ms=int(ep.get("duration_ms") or 0),
            external_artwork_url=str(ep.get("image") or matched_sub.get("image") or "") or None,
            feed_url=feed_url,
            episode_guid=str(ep.get("guid") or ""),
            audio_url=str(ep.get("audio_url") or ""),
            audio_type=str(ep.get("audio_type") or "audio/mpeg"),
        )
        for ep in eps
        if ep.get("audio_url")
    ]
    if not items:
        raise HomeAssistantError(f"Podcast '{matched_sub.get('title')}' has no playable episodes")
    return await runtime.queue_manager.async_play_items(entry.entry_id, target, items, context=context)


async def async_play_audiobook_action(
    hass: HomeAssistant,
    *,
    book_id: str | None = None,
    query: str | None = None,
    target_player: str | None = None,
    entry_id: str | None = None,
    context: Context | None = None,
) -> QueueItem:
    """Resume last unfinished audiobook or play a specific book from the shelf with saved position."""
    entry, runtime = resolve_entry(hass, entry_id=entry_id, context=context)
    target = resolve_target_player(hass, entry, target_player)

    status = runtime.coordinator.data
    if status is not None and not status.books_enabled:
        raise HomeAssistantError("Audiobooks feature is disabled on this Apertonodo server")

    shelf = await runtime.client.books_shelf()
    if not shelf:
        raise HomeAssistantError("Audiobook shelf is empty")

    positions = await runtime.client.books_positions()
    pos_by_book: dict[str, dict[str, Any]] = {}
    for p in positions:
        bid = str(p.get("book_id") or "")
        if bid:
            pos_by_book[bid] = p

    chosen_book: dict[str, Any] | None = None
    if book_id:
        norm_bid = validate_uuid(book_id)
        chosen_book = next((b for b in shelf if str(b.get("id")) == norm_bid), None)
    elif query:
        q_low = query.strip().lower()
        chosen_book = next(
            (b for b in shelf if q_low in f"{b.get('title', '')} {b.get('author', '')}".lower()),
            None,
        )
    else:
        # Pick most recently updated unfinished book, else most recently shelved book.
        unfinished = [
            (pos_by_book[str(b["id"])].get("updated_at", ""), b)
            for b in shelf
            if str(b.get("id")) in pos_by_book and not pos_by_book[str(b["id"])].get("finished")
        ]
        if unfinished:
            unfinished.sort(key=lambda pair: str(pair[0]), reverse=True)
            chosen_book = unfinished[0][1]
        else:
            chosen_book = shelf[0]

    if chosen_book is None:
        raise HomeAssistantError("Requested audiobook not found on shelf")

    bid = str(chosen_book["id"])
    details = await runtime.client.book_details(bid)
    book_meta = details.get("book") or chosen_book
    parts = details.get("parts") or []
    total_parts = int(book_meta.get("parts") or len(parts) or 1)

    saved = pos_by_book.get(bid)
    start_part = int(saved["part"]) if saved and not saved.get("finished") and saved.get("part") else 1
    resume_ms = int(saved.get("position_ms") or 0) if saved and not saved.get("finished") else 0

    part_numbers = [int(p["number"]) for p in parts if isinstance(p.get("number"), int)] or list(
        range(1, total_parts + 1)
    )
    items: list[QueueItem] = []
    start_idx = 0
    for idx, pnum in enumerate(part_numbers):
        if pnum == start_part:
            start_idx = idx
        items.append(
            QueueItem(
                kind="book_part",
                title=f"{book_meta.get('title', 'Audiobook')} — Part {pnum}",
                artist=str(book_meta.get("author") or ""),
                album=str(book_meta.get("title") or ""),
                book_id=bid,
                book_part=pnum,
                book_total_parts=total_parts,
                resume_position_ms=resume_ms if pnum == start_part else 0,
            )
        )

    return await runtime.queue_manager.async_play_items(
        entry.entry_id, target, items, start_index=start_idx, context=context
    )


async def async_play_media_source_identifier(
    hass: HomeAssistant,
    identifier: str,
    target_player: str,
    *,
    context: Context | None = None,
) -> QueueItem:
    """Launch managed QueueManager playback from a media-source://apertonodo/<ident> path."""
    parts = identifier.strip("/").split("/")
    if len(parts) < 3:
        raise HomeAssistantError("Invalid Apertonodo media identifier")
    entry_id, kind = parts[0], parts[1]
    entry, runtime = resolve_entry(hass, entry_id=entry_id, context=context)
    target = resolve_target_player(hass, entry, target_player)

    if kind == "track":
        tid = validate_uuid(parts[2])
        item = QueueItem(kind="track", title="Track", track_id=tid)
        return await runtime.queue_manager.async_play_items(entry.entry_id, target, [item], context=context)
    if kind == "playlists":
        return await async_play_playlist_action(
            hass, playlist_id=parts[2], target_player=target, entry_id=entry.entry_id, context=context
        )
    if kind == "album":
        return await async_play_album_action(
            hass, album_id=parts[2], target_player=target, entry_id=entry.entry_id, context=context
        )
    if kind == "book_part" and len(parts) >= 4:
        book_id = validate_uuid(parts[2])
        part_num = int(parts[3])
        details = await runtime.client.book_details(book_id)
        book_meta = details.get("book") or {}
        total_parts = int(book_meta.get("parts") or len(details.get("parts") or []) or part_num)
        items = [
            QueueItem(
                kind="book_part",
                title=f"{book_meta.get('title', 'Audiobook')} — Part {p}",
                artist=str(book_meta.get("author") or ""),
                album=str(book_meta.get("title") or ""),
                book_id=book_id,
                book_part=p,
                book_total_parts=total_parts,
            )
            for p in range(1, total_parts + 1)
        ]
        return await runtime.queue_manager.async_play_items(
            entry.entry_id, target, items, start_index=max(0, part_num - 1), context=context
        )
    if kind == "podcast_ep":
        ep_ref = runtime.podcast_refs.get_episode(entry.entry_id, parts[2])
        if ep_ref is None:
            raise HomeAssistantError("Podcast episode reference expired")
        item = QueueItem(
            kind="podcast",
            title=ep_ref.title,
            duration_ms=ep_ref.duration_ms,
            feed_url=ep_ref.feed_url,
            episode_guid=ep_ref.guid,
            audio_url=ep_ref.audio_url,
            audio_type=ep_ref.audio_type,
        )
        return await runtime.queue_manager.async_play_items(entry.entry_id, target, [item], context=context)

    raise HomeAssistantError(f"Unsupported Apertonodo media identifier kind: {kind}")


def _queue_control_target(hass: HomeAssistant, call: ServiceCall) -> tuple[str, str, Any]:
    explicit = call.data.get(ATTR_TARGET_PLAYER)
    entry, runtime = resolve_entry(hass, entry_id=call.data.get(ATTR_ENTRY_ID), context=call.context)
    target = resolve_target_player(hass, entry, explicit)
    return target, entry.entry_id, runtime


def async_register_services(hass: HomeAssistant) -> None:
    """Register domain services once across all config entries."""
    if hass.services.has_service(DOMAIN, SERVICE_PLAY_SEARCH):
        return

    async def _handle_play_search(call: ServiceCall) -> None:
        await async_play_search_query(
            hass,
            query=call.data[ATTR_QUERY],
            target_player=call.data.get(ATTR_TARGET_PLAYER),
            entry_id=call.data.get(ATTR_ENTRY_ID),
            shuffle=bool(call.data.get(ATTR_SHUFFLE, False)),
            context=call.context,
        )

    async def _handle_play_artist(call: ServiceCall) -> None:
        await async_play_artist_query(
            hass,
            query=call.data[ATTR_QUERY],
            target_player=call.data.get(ATTR_TARGET_PLAYER),
            entry_id=call.data.get(ATTR_ENTRY_ID),
            shuffle=bool(call.data.get(ATTR_SHUFFLE, False)),
            context=call.context,
        )

    async def _handle_play_album(call: ServiceCall) -> None:
        await async_play_album_action(
            hass,
            album_id=call.data.get(ATTR_ALBUM_ID),
            query=call.data.get(ATTR_QUERY),
            target_player=call.data.get(ATTR_TARGET_PLAYER),
            entry_id=call.data.get(ATTR_ENTRY_ID),
            shuffle=bool(call.data.get(ATTR_SHUFFLE, False)),
            context=call.context,
        )

    async def _handle_play_playlist(call: ServiceCall) -> None:
        await async_play_playlist_action(
            hass,
            playlist_id=call.data.get(ATTR_PLAYLIST_ID),
            query=call.data.get(ATTR_QUERY),
            target_player=call.data.get(ATTR_TARGET_PLAYER),
            entry_id=call.data.get(ATTR_ENTRY_ID),
            shuffle=bool(call.data.get(ATTR_SHUFFLE, False)),
            context=call.context,
        )

    async def _handle_play_podcast(call: ServiceCall) -> None:
        await async_play_podcast_action(
            hass,
            query=call.data.get(ATTR_QUERY),
            target_player=call.data.get(ATTR_TARGET_PLAYER),
            entry_id=call.data.get(ATTR_ENTRY_ID),
            context=call.context,
        )

    async def _handle_play_audiobook(call: ServiceCall) -> None:
        await async_play_audiobook_action(
            hass,
            book_id=call.data.get(ATTR_BOOK_ID),
            query=call.data.get(ATTR_QUERY),
            target_player=call.data.get(ATTR_TARGET_PLAYER),
            entry_id=call.data.get(ATTR_ENTRY_ID),
            context=call.context,
        )

    async def _handle_next(call: ServiceCall) -> None:
        target, entry_id, runtime = _queue_control_target(hass, call)
        await runtime.queue_manager.async_next(target, context=call.context, only_entry_id=entry_id)

    async def _handle_previous(call: ServiceCall) -> None:
        target, entry_id, runtime = _queue_control_target(hass, call)
        await runtime.queue_manager.async_previous(target, context=call.context, only_entry_id=entry_id)

    async def _handle_shuffle(call: ServiceCall) -> None:
        target, entry_id, runtime = _queue_control_target(hass, call)
        await runtime.queue_manager.async_set_shuffle(
            target, bool(call.data[ATTR_SHUFFLE]), context=call.context, only_entry_id=entry_id
        )

    async def _handle_clear(call: ServiceCall) -> None:
        target, entry_id, runtime = _queue_control_target(hass, call)
        await runtime.queue_manager.async_clear(target, context=call.context, only_entry_id=entry_id)

    async def _handle_set_current_favorite(call: ServiceCall) -> None:
        target, entry_id, runtime = _queue_control_target(hass, call)
        await runtime.queue_manager.async_set_current_favorite(
            target,
            liked=bool(call.data.get(ATTR_LIKED, True)),
            context=call.context,
            only_entry_id=entry_id,
        )

    async def _handle_transfer(call: ServiceCall) -> None:
        target = unwrap_target_player(hass, str(call.data[ATTR_TARGET_PLAYER]))
        raw_source = call.data.get(ATTR_SOURCE_PLAYER)
        source = unwrap_target_player(hass, str(raw_source)) if raw_source else None
        wake_remote = call.data.get(ATTR_WAKE_REMOTE)
        wake_mac = call.data.get(ATTR_WAKE_MAC)

        domain_data = hass.data.get(DOMAIN)
        queue_manager = getattr(domain_data, "queue_manager", None)
        if queue_manager is None:
            raise HomeAssistantError("Apertonodo integration is not loaded")

        await queue_manager.async_transfer_queue(
            target,
            source_entity_id=source,
            wake_remote=str(wake_remote) if wake_remote else None,
            wake_mac=str(wake_mac) if wake_mac else None,
            context=call.context,
        )

    base_fields = {
        vol.Optional(ATTR_TARGET_PLAYER): cv.entity_id,
        vol.Optional(ATTR_ENTRY_ID): cv.string,
    }

    hass.services.async_register(
        DOMAIN,
        SERVICE_PLAY_SEARCH,
        _handle_play_search,
        schema=vol.Schema(
            {
                vol.Required(ATTR_QUERY): cv.string,
                vol.Optional(ATTR_SHUFFLE, default=False): cv.boolean,
                **base_fields,
            }
        ),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_PLAY_ARTIST,
        _handle_play_artist,
        schema=vol.Schema(
            {
                vol.Required(ATTR_QUERY): cv.string,
                vol.Optional(ATTR_SHUFFLE, default=False): cv.boolean,
                **base_fields,
            }
        ),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_PLAY_ALBUM,
        _handle_play_album,
        schema=vol.Schema(
            {
                vol.Optional(ATTR_ALBUM_ID): cv.string,
                vol.Optional(ATTR_QUERY): cv.string,
                vol.Optional(ATTR_SHUFFLE, default=False): cv.boolean,
                **base_fields,
            }
        ),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_PLAY_PLAYLIST,
        _handle_play_playlist,
        schema=vol.Schema(
            {
                vol.Optional(ATTR_PLAYLIST_ID): cv.string,
                vol.Optional(ATTR_QUERY): cv.string,
                vol.Optional(ATTR_SHUFFLE, default=False): cv.boolean,
                **base_fields,
            }
        ),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_PLAY_PODCAST,
        _handle_play_podcast,
        schema=vol.Schema({vol.Optional(ATTR_QUERY): cv.string, **base_fields}),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_PLAY_AUDIOBOOK,
        _handle_play_audiobook,
        schema=vol.Schema(
            {
                vol.Optional(ATTR_BOOK_ID): cv.string,
                vol.Optional(ATTR_QUERY): cv.string,
                **base_fields,
            }
        ),
    )
    hass.services.async_register(DOMAIN, SERVICE_NEXT_TRACK, _handle_next, schema=vol.Schema(base_fields))
    hass.services.async_register(DOMAIN, SERVICE_PREVIOUS_TRACK, _handle_previous, schema=vol.Schema(base_fields))
    hass.services.async_register(
        DOMAIN,
        SERVICE_SHUFFLE_QUEUE,
        _handle_shuffle,
        schema=vol.Schema({vol.Required(ATTR_SHUFFLE): cv.boolean, **base_fields}),
    )
    hass.services.async_register(DOMAIN, SERVICE_CLEAR_QUEUE, _handle_clear, schema=vol.Schema(base_fields))
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_CURRENT_FAVORITE,
        _handle_set_current_favorite,
        schema=vol.Schema({vol.Optional(ATTR_LIKED, default=True): cv.boolean, **base_fields}),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_TRANSFER_PLAYBACK,
        _handle_transfer,
        schema=vol.Schema(
            {
                vol.Required(ATTR_TARGET_PLAYER): cv.entity_id,
                vol.Optional(ATTR_SOURCE_PLAYER): cv.entity_id,
                vol.Optional(ATTR_WAKE_REMOTE): cv.entity_id,
                vol.Optional(ATTR_WAKE_MAC): cv.string,
            }
        ),
    )


def async_unregister_services(hass: HomeAssistant) -> None:
    """Remove domain services when the last config entry unloads."""
    for svc in (
        SERVICE_PLAY_SEARCH,
        SERVICE_PLAY_ARTIST,
        SERVICE_PLAY_ALBUM,
        SERVICE_PLAY_PLAYLIST,
        SERVICE_PLAY_PODCAST,
        SERVICE_PLAY_AUDIOBOOK,
        SERVICE_NEXT_TRACK,
        SERVICE_PREVIOUS_TRACK,
        SERVICE_SHUFFLE_QUEUE,
        SERVICE_CLEAR_QUEUE,
        SERVICE_SET_CURRENT_FAVORITE,
        SERVICE_TRANSFER_PLAYBACK,
    ):
        if hass.services.has_service(DOMAIN, svc):
            hass.services.async_remove(DOMAIN, svc)
