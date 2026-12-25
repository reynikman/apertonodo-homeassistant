"""Domain-level services for Apertonodo queue playback and control."""

from __future__ import annotations

import asyncio
import random
import re
from typing import Any

import voluptuous as vol
from homeassistant.components.media_player import DOMAIN as MEDIA_PLAYER_DOMAIN
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Context, HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er

from .acl import resolve_entry
from .api import ApertonodoError, validate_uuid
from .const import (
    AUTO_CONTINUE_ARTIST,
    AUTO_CONTINUE_CASCADE_ARTIST_LIMIT,
    AUTO_CONTINUE_CHOICES,
    AUTO_CONTINUE_MIX,
    AUTO_CONTINUE_OFF,
    CONF_AUTO_CONTINUE,
    CONF_DEFAULT_PLAYER,
    CONF_WRAPPED_PLAYERS,
    DOMAIN,
    ENQUEUE_ADD,
    ENQUEUE_NEXT,
    ENQUEUE_REPLACE,
    REPEAT_ALL,
    REPEAT_OFF,
    REPEAT_ONE,
    SERVICE_CLEAR_QUEUE,
    SERVICE_GET_NOW_PLAYING,
    SERVICE_NEXT_TRACK,
    SERVICE_PLAY_ALBUM,
    SERVICE_PLAY_ARTIST,
    SERVICE_PLAY_AUDIOBOOK,
    SERVICE_PLAY_PLAYLIST,
    SERVICE_PLAY_PODCAST,
    SERVICE_PLAY_SEARCH,
    SERVICE_PREVIOUS_TRACK,
    SERVICE_RESUME_PLAYBACK,
    SERVICE_SEEK,
    SERVICE_SET_CURRENT_FAVORITE,
    SERVICE_SET_REPEAT,
    SERVICE_SHUFFLE_QUEUE,
    SERVICE_TRANSFER_PLAYBACK,
)
from .queue import QueueItem, area_id_for_entity

ATTR_ENTRY_ID = "entry_id"
ATTR_TARGET_PLAYER = "target_player"
ATTR_SOURCE_PLAYER = "source_player"
ATTR_WAKE_REMOTE = "wake_remote"
ATTR_WAKE_MAC = "wake_mac"
ATTR_WAKE_BROADCAST = "wake_broadcast"
ATTR_STOP_IF_ACTIVE = "stop_if_active"
ATTR_EXPECTED_SESSION_ID = "expected_session_id"
ATTR_FALLBACK_TO_RESUME = "fallback_to_resume"
ATTR_QUERY = "query"
ATTR_ARTIST = "artist"
ATTR_TITLE = "title"
ATTR_PLAYLIST_ID = "playlist_id"
ATTR_ALBUM_ID = "album_id"
ATTR_BOOK_ID = "book_id"
ATTR_SHUFFLE = "shuffle"
ATTR_LIKED = "liked"
ATTR_ENQUEUE = "enqueue"
ATTR_REPEAT = "repeat"
ATTR_OFFSET_SECONDS = "offset_seconds"
ATTR_POSITION_SECONDS = "position_seconds"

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

_GENRE_LEAD_FILLER_RE = re.compile(
    r"^(?:(?:в\s+стиле|в\s+жанре|жанр[ае]?|музык[ауи]|стиль|радио|микс|some|genre|music)\s+)+",
    re.UNICODE,
)
_GENRE_TRAIL_FILLER_RE = re.compile(
    r"(?:\s+(?:музык[ауи]|радио|микс|music|radio|mix))+$",
    re.UNICODE,
)

_GENRE_ALIASES: dict[str, str] = {
    "джаз": "jazz",
    "джаза": "jazz",
    "джазе": "jazz",
    "джазом": "jazz",
    "джазовый": "jazz",
    "джазовую": "jazz",
    "джазовая": "jazz",
    "джазовой": "jazz",
    "jazz": "jazz",
    "рок": "rock",
    "рока": "rock",
    "роке": "rock",
    "роком": "rock",
    "роковый": "rock",
    "роковую": "rock",
    "роковая": "rock",
    "рок-н-ролл": "rock",
    "рок н ролл": "rock",
    "рок-н-рол": "rock",
    "рок н рол": "rock",
    "рок энд ролл": "rock",
    "рок-н-ролла": "rock",
    "рок н ролла": "rock",
    "рокнролл": "rock",
    "рокабилли": "rock",
    "классический рок": "rock",
    "rock and roll": "rock",
    "rock n roll": "rock",
    "rock'n'roll": "rock",
    "rock\u2019n\u2019roll": "rock",
    "rock-n-roll": "rock",
    "rockabilly": "rock",
    "classic rock": "rock",
    "rock": "rock",
    "метал": "metal",
    "металл": "metal",
    "метала": "metal",
    "металла": "metal",
    "металлом": "metal",
    "металлический": "metal",
    "хэви метал": "metal",
    "хэви-метал": "metal",
    "heavy metal": "metal",
    "metal": "metal",
    "поп": "pop",
    "попса": "pop",
    "попсу": "pop",
    "попсы": "pop",
    "pop": "pop",
    "классика": "classical",
    "классику": "classical",
    "классики": "classical",
    "классическая": "classical",
    "классическую": "classical",
    "классической": "classical",
    "classical": "classical",
    "блюз": "blues",
    "блюза": "blues",
    "блюзе": "blues",
    "блюзом": "blues",
    "блюзовый": "blues",
    "blues": "blues",
    "электроника": "electronic",
    "электронику": "electronic",
    "электроники": "electronic",
    "электронная": "electronic",
    "электронную": "electronic",
    "электронной": "electronic",
    "электро": "electronic",
    "electronic": "electronic",
    "эмбиент": "electronic",
    "амбиент": "electronic",
    "ambient": "electronic",
    "техно": "electronic",
    "techno": "electronic",
    "хаус": "electronic",
    "хауса": "electronic",
    "house": "electronic",
    "транс": "electronic",
    "транса": "electronic",
    "trance": "electronic",
    "лоу-фай": "electronic",
    "лоу фай": "electronic",
    "лоуфай": "electronic",
    "lo-fi": "electronic",
    "lofi": "electronic",
    "танцевальная": "dance",
    "танцевальную": "dance",
    "танцевальной": "dance",
    "дэнс": "dance",
    "dance": "dance",
    "диско": "dance",
    "disco": "dance",
    "хип-хоп": "hip-hop",
    "хип хоп": "hip-hop",
    "хип-хопа": "hip-hop",
    "хип хопа": "hip-hop",
    "рэп": "hip-hop",
    "рэпа": "hip-hop",
    "рэпе": "hip-hop",
    "rap": "hip-hop",
    "hip-hop": "hip-hop",
    "hip hop": "hip-hop",
    "hiphop": "hip-hop",
    "панк": "punk",
    "панка": "punk",
    "панк-рок": "punk",
    "панк рок": "punk",
    "punk": "punk",
    "соул": "rnb",
    "соула": "rnb",
    "soul": "rnb",
    "фанк": "rnb",
    "фанка": "rnb",
    "funk": "rnb",
    "r&b": "rnb",
    "rnb": "rnb",
    "рнб": "rnb",
    "ар-н-би": "rnb",
    "регги": "reggae",
    "реггей": "reggae",
    "reggae": "reggae",
    "фолк": "folk",
    "фолка": "folk",
    "folk": "folk",
    "кантри": "country",
    "country": "country",
    "лаунж": "easy-listening",
    "lounge": "easy-listening",
    "легкая": "easy-listening",
    "легкую": "easy-listening",
    "easy listening": "easy-listening",
    "easy-listening": "easy-listening",
    "латина": "latin",
    "латино": "latin",
    "latin": "latin",
    "к-поп": "k-pop",
    "кей-поп": "k-pop",
    "k-pop": "k-pop",
    "kpop": "k-pop",
    "джей-поп": "j-pop",
    "j-pop": "j-pop",
    "jpop": "j-pop",
    "детская": "kids",
    "детскую": "kids",
    "детские песни": "kids",
    "kids": "kids",
    "children": "kids",
    "авторская": "singer-songwriter",
    "барды": "singer-songwriter",
    "бардовская": "singer-songwriter",
    "singer-songwriter": "singer-songwriter",
    "singer songwriter": "singer-songwriter",
    "этно": "worldwide",
    "этническая": "worldwide",
    "worldwide": "worldwide",
    "инди": "alternative",
    "indie": "alternative",
    "альтернатива": "alternative",
    "альтернативу": "alternative",
    "альтернативный": "alternative",
    "альтернативную": "alternative",
    "alternative": "alternative",
    "саундтрек": "soundtrack",
    "саундтреки": "soundtrack",
    "саундтреков": "soundtrack",
    "soundtrack": "soundtrack",
}


def _strip_genre_fillers(query: str) -> str:
    """Strip strict leading/trailing music filler words without touching song titles."""
    cleaned = " ".join(query.strip().lower().replace("ё", "е").split())
    cleaned = _GENRE_LEAD_FILLER_RE.sub("", cleaned)
    cleaned = _GENRE_TRAIL_FILLER_RE.sub("", cleaned)
    return cleaned.strip(" .,!?\"'«»")


def _extract_genre_alias(query: str) -> str | None:
    """Return canonical English genre alias ONLY when query is an exact genre request."""
    cleaned = _strip_genre_fillers(query)
    if not cleaned:
        return None
    if cleaned in _GENRE_ALIASES:
        return _GENRE_ALIASES[cleaned]
    compact = cleaned.replace("-", " ")
    return _GENRE_ALIASES.get(compact)


def _match_catalog_genre(query: str, genres: list[dict[str, Any]]) -> str | None:
    """Resolve user genre query against catalog genre objects (matching both id and name)."""
    cleaned = _strip_genre_fillers(query)
    alias = _extract_genre_alias(query)
    candidates: list[str] = []
    for raw in (alias, cleaned):
        if raw and raw not in candidates:
            candidates.append(raw)
    if not candidates:
        return None

    def _key(val: str) -> str:
        return re.sub(r"[\s\-_]+", "", val.strip().lower().replace("ё", "е"))

    cand_keys = {_key(c) for c in candidates if c}
    for g in genres:
        if not isinstance(g, dict):
            continue
        gid = str(g.get("id") or "").strip()
        gname = str(g.get("name") or "").strip()
        if not gid and not gname:
            continue
        if _key(gid) in cand_keys or _key(gname) in cand_keys:
            return gid or gname
    return None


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
    *,
    context: Context | None = None,
    prefer_active_in_room: bool = True,
) -> str:
    """Resolve target media_player entity_id, inheriting active room player when omitted."""
    explicit_clean = (explicit_target or "").strip()
    if explicit_clean:
        resolved = unwrap_target_player(hass, explicit_clean)
        if hass.states.get(resolved) is None:
            raise HomeAssistantError(f"Media player '{resolved}' was not found")
        return resolved

    default_raw = str(entry.options.get(CONF_DEFAULT_PLAYER) or "").strip()
    if not default_raw:
        raise HomeAssistantError(
            "No target media player specified and no default player configured in Apertonodo options"
        )
    default_resolved = unwrap_target_player(hass, default_raw)

    if prefer_active_in_room:
        room_area = area_id_for_entity(hass, default_resolved)
        domain_data = hass.data.get(DOMAIN)
        queue_manager = getattr(domain_data, "queue_manager", None)
        if room_area and queue_manager is not None:
            active_in_room = queue_manager.find_active_area_player(
                room_area,
                context=context,
                entry_id=entry.entry_id,
            )
            if active_in_room and hass.states.get(active_in_room) is not None:
                return active_in_room

    if hass.states.get(default_resolved) is None:
        raise HomeAssistantError(f"Media player '{default_resolved}' was not found")
    return default_resolved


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


def _rank_search_tracks(
    query: str,
    tracks: list[dict[str, Any]],
    *,
    target_artist: str | None = None,
    target_title: str | None = None,
) -> list[dict[str, Any]]:
    """Prefer original artist/title matches and penalize covers/tributes/karaoke unless explicitly requested."""
    q_norm = _norm_search_text(query).strip()
    art_norm = _norm_search_text(target_artist or "").strip()
    tit_norm = _norm_search_text(target_title or "").strip()
    raw_tokens = _SEARCH_TOKEN_RE.findall(q_norm)
    q_tokens = list(dict.fromkeys(tok for tok in raw_tokens if len(tok) >= 2))
    if not q_tokens:
        q_tokens = list(dict.fromkeys(raw_tokens))
    art_tokens = list(dict.fromkeys(tok for tok in _SEARCH_TOKEN_RE.findall(art_norm) if len(tok) >= 2)) or (
        list(dict.fromkeys(_SEARCH_TOKEN_RE.findall(art_norm))) if art_norm else []
    )
    tit_tokens = list(dict.fromkeys(tok for tok in _SEARCH_TOKEN_RE.findall(tit_norm) if len(tok) >= 2)) or (
        list(dict.fromkeys(_SEARCH_TOKEN_RE.findall(tit_norm))) if tit_norm else []
    )
    wants_cover = bool(_COVER_MARKER_RE.search(q_norm))
    wants_live = bool(_LIVE_MARKER_RE.search(q_norm))

    def _score(idx_track: tuple[int, dict[str, Any]]) -> tuple[int, int, int, int, int, int, int, int, int]:
        idx, track = idx_track
        title = _norm_search_text(str(track.get("title") or "")).strip()
        artist = _norm_search_text(str(track.get("artist") or track.get("artist_name") or "")).strip()
        album = _norm_search_text(str(track.get("album") or track.get("album_title") or "")).strip()
        a_tokens = set(_SEARCH_TOKEN_RE.findall(artist))
        t_tokens = set(_SEARCH_TOKEN_RE.findall(title))
        if art_tokens or tit_tokens:
            artist_hits = sum(1 for tok in art_tokens if tok in a_tokens) if art_tokens else 0
            title_hits = sum(1 for tok in tit_tokens if tok in t_tokens) if tit_tokens else 0
            struct_exact = int(bool(art_norm and artist == art_norm)) + int(bool(tit_norm and title == tit_norm))
            both_hit = (
                1 if ((not art_tokens or artist_hits > 0) and (not tit_tokens or title_hits > 0)) else 0
            )
        else:
            artist_hits = sum(1 for tok in q_tokens if tok in a_tokens)
            title_hits = sum(1 for tok in q_tokens if tok in t_tokens)
            struct_exact = 0
            both_hit = 1 if (artist_hits > 0 and title_hits > 0) else 0

        is_cover = 0
        if not wants_cover:
            if _COVER_MARKER_RE.search(title) or _COVER_MARKER_RE.search(artist):
                is_cover = 1
            elif artist_hits == 0 and (art_tokens or q_tokens):
                # e.g. "Nothing Else Matters (Metallica)" by a cover artist
                check_toks = art_tokens or q_tokens
                for seg in _BRACKET_SEGMENT_RE.findall(title):
                    seg_tokens = set(_SEARCH_TOKEN_RE.findall(seg))
                    if any(tok in seg_tokens for tok in check_toks):
                        is_cover = 1
                        break

        is_live = 1 if (not wants_live and bool(_LIVE_MARKER_RE.search(f"{title} {album}"))) else 0
        has_artist = 1 if artist_hits > 0 else 0
        exact_match = 1 if (q_norm and (artist == q_norm or title == q_norm)) else 0
        clean_title = 1 if ("(" not in title and "[" not in title) else 0
        return (
            -is_cover,
            struct_exact,
            has_artist,
            both_hit,
            exact_match,
            artist_hits + title_hits,
            -is_live,
            clean_title,
            -idx,
        )

    return [track for _, track in sorted(enumerate(tracks), key=_score, reverse=True)]


_RU_VOWELS = frozenset("аеёиоуыэюя")
_RU_DECL_STOPWORDS = frozenset(
    {
        "и", "или", "в", "во", "на", "с", "со", "из", "от", "по",
        "для", "без", "про", "под", "над", "при", "к", "ко", "о", "об", "у", "за",
    }
)
_RU_WORD_RE = re.compile(r"^[а-яё]+$", re.IGNORECASE)


def _ru_word_nominative_candidates(word: str) -> list[str]:
    """Generate high-precision Russian nominative fallback forms for a single Cyrillic word.

    Never replaces the original word on first try; used ONLY as a fallback when exact/original
    search returns no matches (e.g. 'Коккера' -> 'Коккер', 'Липу' -> 'Липа', 'Цоя' -> 'Цой',
    'Высоцкого' -> 'Высоцкий', 'Короля' -> 'Король').
    """
    low = word.lower()
    if low in _RU_DECL_STOPWORDS or not _RU_WORD_RE.match(low):
        return []
    out: list[str] = []

    def _add(cand: str) -> None:
        if cand and cand != low and cand not in out:
            out.append(cand)

    n = len(low)
    # 3-letter words ending in vowel + я/ю (e.g. 'Цоя' -> 'Цой', 'Цою' -> 'Цой').
    if n == 3 and low[-1] in ("я", "ю") and low[-2] in _RU_VOWELS:
        _add(low[:-1] + "й")
        return out
    if n < 4:
        return []

    if n >= 6 and low.endswith(("ого", "его")) or n >= 6 and low.endswith(("ому", "ему")):
        stem = low[:-3]
        _add(stem + "ий")
        _add(stem + "ый")
    elif n >= 5 and low.endswith(("ым", "им")):
        stem = low[:-2]
        _add(stem + "ый")
        _add(stem + "ий")
    elif n >= 5 and low.endswith(("ом", "ем")):
        stem = low[:-2]
        if stem[-1] in _RU_VOWELS:
            _add(stem + "й")
        _add(stem)
    elif n >= 5 and low.endswith(("ой", "ей")):
        stem = low[:-2]
        _add(stem + "а")
        _add(stem + "я")
    elif low.endswith("у"):
        stem = low[:-1]
        _add(stem + "а")
        _add(stem)
    elif low.endswith("ю"):
        stem = low[:-1]
        if stem[-1] in _RU_VOWELS:
            _add(stem + "й")
        _add(stem + "я")
        _add(stem + "ь")
        _add(stem)
    elif low.endswith("а"):
        stem = low[:-1]
        _add(stem)
    elif low.endswith("я"):
        stem = low[:-1]
        if stem[-1] in _RU_VOWELS:
            _add(stem + "й")
        _add(stem + "ь")
        _add(stem)
    elif low.endswith("ы"):
        stem = low[:-1]
        _add(stem + "а")
        _add(stem)
    elif low.endswith("и") or low.endswith("е"):
        stem = low[:-1]
        _add(stem + "а")
        _add(stem + "я")
        _add(stem)

    return out


def _ru_declension_fallbacks(query: str, *, max_candidates: int = 6) -> list[str]:
    """Build up to `max_candidates` nominative Russian fallback queries for inflected voice input."""
    words = [w for w in query.strip().split() if w]
    if not words:
        return []
    per_word = [_ru_word_nominative_candidates(w) for w in words]
    if not any(per_word):
        return []

    orig_norm = " ".join(words).lower()
    out: list[str] = []

    def _emit(parts: list[str]) -> None:
        cand = " ".join(parts).strip()
        if cand and cand.lower() != orig_norm and cand not in out:
            out.append(cand)

    # 1) Primary joint normalization: first nominative form for every inflected word simultaneously
    #    (e.g. 'Виктора Цоя' -> 'виктор цой', 'Короля и Шута' -> 'король и шут', 'Джо Коккера' -> 'джо коккер').
    primary = [cands[0] if cands else w for w, cands in zip(words, per_word, strict=True)]
    _emit(primary)

    # 2) Secondary alternatives for multi-option words (e.g. 'Высоцкого' -> 'высоцкий' / 'высоцкый',
    #    'Григория Лепса' -> 'григорий лепс').
    for idx, cands in enumerate(per_word):
        for alt in cands[1:]:
            combo = list(primary)
            combo[idx] = alt
            _emit(combo)
            if len(out) >= max_candidates:
                return out[:max_candidates]

    # 3) Single-word inflection only (in case another word in the name naturally ends in -а/-я,
    #    e.g. 'Дуа Липу' -> keep 'Дуа', normalize only 'Липу' -> 'Дуа липа').
    inflected_indices = [i for i, c in enumerate(per_word) if c]
    if len(inflected_indices) > 1:
        for idx in reversed(inflected_indices):
            for alt in per_word[idx]:
                single = list(words)
                single[idx] = alt
                _emit(single)
                if len(out) >= max_candidates:
                    return out[:max_candidates]

    return out[:max_candidates]


async def async_play_search_query(
    hass: HomeAssistant,
    *,
    query: str = "",
    artist: str | None = None,
    title: str | None = None,
    target_player: str | None = None,
    entry_id: str | None = None,
    shuffle: bool = False,
    enqueue: str = ENQUEUE_REPLACE,
    context: Context | None = None,
    allow_genre: bool = True,
    expected_request_gen: int | None = None,
) -> QueueItem:
    """Search Apertonodo catalog (free-form query or structured artist/title) and start managed queue playback."""
    clean_artist = (artist or "").strip()
    clean_title = (title or "").strip()
    clean_query = (query or "").strip()

    # Structured artist-only request -> delegate directly to artist playback.
    if clean_artist and not clean_title and not clean_query:
        return await async_play_artist_query(
            hass,
            query=clean_artist,
            target_player=target_player,
            entry_id=entry_id,
            shuffle=shuffle,
            enqueue=enqueue,
            context=context,
        )

    effective_query = (
        f"{clean_artist} {clean_title}".strip()
        if (clean_artist or clean_title)
        else clean_query
    )
    if not effective_query:
        raise HomeAssistantError("Search query, artist, or title is required")

    entry, runtime = resolve_entry(hass, entry_id=entry_id, context=context)
    target = resolve_target_player(hass, entry, target_player, context=context)
    if expected_request_gen is not None:
        req_gen = expected_request_gen
    else:
        req_gen = (
            runtime.queue_manager.current_play_request_gen(target)
            if enqueue in (ENQUEUE_NEXT, ENQUEUE_ADD)
            else runtime.queue_manager.begin_play_request(target)
        )
    if allow_genre and not clean_artist and not clean_title and _extract_genre_alias(effective_query) is not None:
        return await async_play_genre_query(
            hass,
            query=effective_query,
            target_player=target,
            entry_id=entry.entry_id,
            shuffle=shuffle,
            enqueue=enqueue,
            context=context,
            expected_request_gen=req_gen,
        )
    try:
        res = await runtime.client.search(effective_query, limit=20)
        tracks = _rank_search_tracks(
            effective_query,
            [t for t in (res.get("tracks") or []) if t.get("id")],
            target_artist=clean_artist or None,
            target_title=clean_title or None,
        )
        # Strict validation when structured artist+title are BOTH supplied:
        # never start a wrong song (or random song of the artist) when the requested title is missing.
        if clean_artist and clean_title:
            norm_a = _norm_search_text(clean_artist)
            norm_t = _norm_search_text(clean_title)
            a_toks = _SEARCH_TOKEN_RE.findall(norm_a)
            t_toks = _SEARCH_TOKEN_RE.findall(norm_t)

            def _has_ordered_tokens(needle: list[str], haystack: list[str]) -> bool:
                if not needle or len(needle) > len(haystack):
                    return False
                n = len(needle)
                return any(haystack[i : i + n] == needle for i in range(len(haystack) - n + 1))

            def _matches_structured_track(tr: dict[str, Any]) -> bool:
                tr_a = _norm_search_text(str(tr.get("artist") or tr.get("artist_name") or "")).strip()
                tr_t = _norm_search_text(str(tr.get("title") or "")).strip()
                if not tr_a or not tr_t:
                    return False
                tr_a_toks = _SEARCH_TOKEN_RE.findall(tr_a)
                tr_t_toks = _SEARCH_TOKEN_RE.findall(tr_t)
                artist_ok = (tr_a == norm_a) or _has_ordered_tokens(a_toks, tr_a_toks)
                title_ok = (tr_t == norm_t) or _has_ordered_tokens(t_toks, tr_t_toks)
                return artist_ok and title_ok

            matched_tracks = [t for t in tracks if _matches_structured_track(t)]
            if not matched_tracks:
                artist_pool = await runtime.client.artist_songs(name=clean_artist, limit=30)
                if not artist_pool:
                    art_res = await runtime.client.search(clean_artist, limit=5)
                    art_hits = art_res.get("artists") or []
                    if art_hits and art_hits[0].get("name"):
                        artist_pool = await runtime.client.artist_songs(name=str(art_hits[0]["name"]), limit=30)
                if not artist_pool:
                    for fb_art in _ru_declension_fallbacks(clean_artist):
                        artist_pool = await runtime.client.artist_songs(name=fb_art, limit=30)
                        if not artist_pool:
                            fb_res = await runtime.client.search(fb_art, limit=5)
                            fb_hits = fb_res.get("artists") or []
                            if fb_hits and fb_hits[0].get("name"):
                                artist_pool = await runtime.client.artist_songs(
                                    name=str(fb_hits[0]["name"]), limit=30
                                )
                        if artist_pool:
                            break
                if artist_pool:
                    ranked_pool = _rank_search_tracks(
                        effective_query,
                        [t for t in artist_pool if t.get("id")],
                        target_artist=clean_artist,
                        target_title=clean_title,
                    )
                    matched_tracks = [t for t in ranked_pool if _matches_structured_track(t)]
                    if matched_tracks:
                        # Keep exact matched song first, followed by artist_pool studio tracks for cascade buffer.
                        seen_ids_m = {str(t["id"]) for t in matched_tracks}
                        tracks = matched_tracks + [t for t in ranked_pool if str(t["id"]) not in seen_ids_m]
                    else:
                        tracks = []
                else:
                    tracks = []
            else:
                seen_ids_m = {str(t["id"]) for t in matched_tracks}
                tracks = matched_tracks + [t for t in tracks if str(t["id"]) not in seen_ids_m]
        elif not tracks:
            artists = res.get("artists") or []
            if artists and artists[0].get("name"):
                tracks = _prefer_studio_tracks(
                    effective_query,
                    await runtime.client.artist_songs(name=str(artists[0]["name"]), limit=30),
                )
            if not tracks:
                for fb_query in _ru_declension_fallbacks(effective_query):
                    fb_res = await runtime.client.search(fb_query, limit=20)
                    fb_tracks = _rank_search_tracks(
                        fb_query,
                        [t for t in (fb_res.get("tracks") or []) if t.get("id")],
                        target_artist=clean_artist or None,
                        target_title=clean_title or None,
                    )
                    if fb_tracks:
                        tracks = fb_tracks
                        break
                    fb_artists = fb_res.get("artists") or []
                    if fb_artists and fb_artists[0].get("name"):
                        fb_art_tracks = _prefer_studio_tracks(
                            fb_query,
                            await runtime.client.artist_songs(name=str(fb_artists[0]["name"]), limit=30),
                        )
                        if fb_art_tracks:
                            tracks = fb_art_tracks
                            break
                    fb_direct = await runtime.client.artist_songs(name=fb_query, limit=30)
                    if fb_direct:
                        tracks = _prefer_studio_tracks(fb_query, fb_direct)
                        break
    except ApertonodoError as err:
        raise HomeAssistantError(f"Apertonodo search failed: {err}") from err
    if not runtime.queue_manager.is_play_request_current(target, req_gen):
        raise HomeAssistantError("Playback cancelled")
    if not tracks:
        raise HomeAssistantError(f"Nothing found in Apertonodo for '{effective_query}'")

    items = [_track_to_item(t) for t in tracks if t.get("id")]
    raw_ac = str(entry.options.get(CONF_AUTO_CONTINUE) or AUTO_CONTINUE_MIX)
    ac_mode = raw_ac if raw_ac in AUTO_CONTINUE_CHOICES else AUTO_CONTINUE_MIX
    seed_artist = items[0].artist if items and items[0].artist else (clean_artist or None)
    cascade_limit = AUTO_CONTINUE_CASCADE_ARTIST_LIMIT if ac_mode == AUTO_CONTINUE_ARTIST else 0
    if ac_mode in (AUTO_CONTINUE_MIX, AUTO_CONTINUE_ARTIST) and seed_artist:
        # Variant A cascade (artist -> similar): keep up to 3 studio tracks of the requested artist
        # in the initial buffer so replenish transitions smoothly to similar artists after track 3.
        max_local = AUTO_CONTINUE_CASCADE_ARTIST_LIMIT if ac_mode == AUTO_CONTINUE_ARTIST else 2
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
            if len(buffered) >= max_local:
                break
        play_list = buffered or [items[0]]
    else:
        play_list = items
    if enqueue in (ENQUEUE_NEXT, ENQUEUE_ADD):
        return await runtime.queue_manager.async_enqueue_items(
            entry.entry_id,
            target,
            [play_list[0]] if len(play_list) > 1 and not shuffle else play_list,
            mode=enqueue,
            shuffle=shuffle,
            context=context,
            expected_request_gen=req_gen,
        )
    return await runtime.queue_manager.async_play_items(
        entry.entry_id,
        target,
        play_list,
        shuffle=shuffle,
        context=context,
        auto_continue_mode=ac_mode,
        seed_artist=seed_artist,
        cascade_artist_limit=cascade_limit,
        expected_request_gen=req_gen,
    )


async def async_play_genre_query(
    hass: HomeAssistant,
    *,
    query: str,
    target_player: str | None = None,
    entry_id: str | None = None,
    shuffle: bool = False,
    enqueue: str = ENQUEUE_REPLACE,
    context: Context | None = None,
    expected_request_gen: int | None = None,
) -> QueueItem:
    """Play a diverse studio track mix for a catalog genre, falling back to search cleanly."""
    entry, runtime = resolve_entry(hass, entry_id=entry_id, context=context)
    target = resolve_target_player(hass, entry, target_player, context=context)
    if expected_request_gen is not None:
        req_gen = expected_request_gen
    else:
        req_gen = (
            runtime.queue_manager.current_play_request_gen(target)
            if enqueue in (ENQUEUE_NEXT, ENQUEUE_ADD)
            else runtime.queue_manager.begin_play_request(target)
        )

    async def _fallback_to_search() -> QueueItem:
        return await async_play_search_query(
            hass,
            query=query,
            target_player=target,
            entry_id=entry.entry_id,
            shuffle=shuffle,
            enqueue=enqueue,
            context=context,
            allow_genre=False,
            expected_request_gen=req_gen,
        )

    try:
        catalog_genres = await runtime.client.genres()
    except ApertonodoError:
        catalog_genres = []
    if not runtime.queue_manager.is_play_request_current(target, req_gen):
        raise HomeAssistantError("Playback cancelled")

    genre_id = _match_catalog_genre(query, catalog_genres)
    if not genre_id:
        return await _fallback_to_search()

    try:
        art_res = await runtime.client.artists(genre=genre_id, limit=30)
    except ApertonodoError as err:
        raise HomeAssistantError(f"Failed to load genre '{query}': {err}") from err
    if not runtime.queue_manager.is_play_request_current(target, req_gen):
        raise HomeAssistantError("Playback cancelled")

    artist_names = [
        str(a.get("name") or "").strip()
        for a in (art_res.get("artists") or [])
        if isinstance(a, dict) and str(a.get("name") or "").strip()
    ]
    if not artist_names:
        return await _fallback_to_search()

    pool = artist_names[:15]
    random.shuffle(pool)
    chosen_artists = pool[:5]
    sem = asyncio.Semaphore(3)

    async def _fetch_artist(name: str) -> list[QueueItem]:
        async with sem:
            if not runtime.queue_manager.is_play_request_current(target, req_gen):
                return []
            try:
                songs = await runtime.client.artist_songs(name=name, limit=6)
            except ApertonodoError:
                return []
            return _select_fast_similar_tracks(query, songs, limit=3)

    per_artist_lists = await asyncio.gather(*(_fetch_artist(name) for name in chosen_artists))
    if not runtime.queue_manager.is_play_request_current(target, req_gen):
        raise HomeAssistantError("Playback cancelled")

    # Round-robin interleave across artists for diversity (3-5 artists, 8-15 tracks).
    items: list[QueueItem] = []
    seen_ids: set[str] = set()
    seen_keys: set[str] = set()
    max_len = max((len(lst) for lst in per_artist_lists), default=0)
    for idx in range(max_len):
        for lst in per_artist_lists:
            if idx >= len(lst):
                continue
            it = lst[idx]
            key = f"{_norm_search_text(it.artist)}::{_norm_search_text(it.title)}"
            if (it.track_id and it.track_id in seen_ids) or key in seen_keys:
                continue
            if it.track_id:
                seen_ids.add(it.track_id)
            seen_keys.add(key)
            items.append(it)
            if len(items) >= 15:
                break
        if len(items) >= 15:
            break

    if not items:
        return await _fallback_to_search()

    raw_ac = str(entry.options.get(CONF_AUTO_CONTINUE) or AUTO_CONTINUE_MIX)
    ac_mode = AUTO_CONTINUE_MIX if raw_ac != AUTO_CONTINUE_OFF else AUTO_CONTINUE_OFF
    seed_artist = items[0].artist or None
    if enqueue in (ENQUEUE_NEXT, ENQUEUE_ADD):
        return await runtime.queue_manager.async_enqueue_items(
            entry.entry_id,
            target,
            items,
            mode=enqueue,
            shuffle=shuffle,
            context=context,
            expected_request_gen=req_gen,
        )
    return await runtime.queue_manager.async_play_items(
        entry.entry_id,
        target,
        items,
        shuffle=shuffle,
        preserve_order=True,
        context=context,
        auto_continue_mode=ac_mode,
        seed_artist=seed_artist,
        seed_genre_id=genre_id,
        expected_request_gen=req_gen,
    )


async def async_play_artist_query(
    hass: HomeAssistant,
    *,
    query: str,
    target_player: str | None = None,
    entry_id: str | None = None,
    shuffle: bool = False,
    enqueue: str = ENQUEUE_REPLACE,
    context: Context | None = None,
) -> QueueItem:
    """Play top songs for a named artist."""
    entry, runtime = resolve_entry(hass, entry_id=entry_id, context=context)
    target = resolve_target_player(hass, entry, target_player, context=context)
    req_gen = (
        runtime.queue_manager.current_play_request_gen(target)
        if enqueue in (ENQUEUE_NEXT, ENQUEUE_ADD)
        else runtime.queue_manager.begin_play_request(target)
    )
    try:
        tracks = await runtime.client.artist_songs(name=query, limit=30)
        if not tracks:
            res = await runtime.client.search(query, limit=10)
            artists = res.get("artists") or []
            if artists and artists[0].get("name"):
                tracks = await runtime.client.artist_songs(name=str(artists[0]["name"]), limit=30)
        if not tracks:
            for fb_query in _ru_declension_fallbacks(query):
                tracks = await runtime.client.artist_songs(name=fb_query, limit=30)
                if not tracks:
                    fb_res = await runtime.client.search(fb_query, limit=10)
                    fb_artists = fb_res.get("artists") or []
                    if fb_artists and fb_artists[0].get("name"):
                        tracks = await runtime.client.artist_songs(name=str(fb_artists[0]["name"]), limit=30)
                if tracks:
                    break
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
    if enqueue in (ENQUEUE_NEXT, ENQUEUE_ADD):
        return await runtime.queue_manager.async_enqueue_items(
            entry.entry_id,
            target,
            items,
            mode=enqueue,
            shuffle=shuffle,
            context=context,
            expected_request_gen=req_gen,
        )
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
    enqueue: str = ENQUEUE_REPLACE,
    context: Context | None = None,
) -> QueueItem:
    """Play popular studio tracks from artists similar to the requested artist with fast parallel start."""
    entry, runtime = resolve_entry(hass, entry_id=entry_id, context=context)
    target = resolve_target_player(hass, entry, target_player, context=context)
    req_gen = (
        runtime.queue_manager.current_play_request_gen(target)
        if enqueue in (ENQUEUE_NEXT, ENQUEUE_ADD)
        else runtime.queue_manager.begin_play_request(target)
    )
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
        if not art_data.get("similar") and not art_data.get("top_tracks"):
            for fb_seed in _ru_declension_fallbacks(seed_name):
                fb_art = await runtime.client.artist(name=fb_seed)
                if not runtime.queue_manager.is_play_request_current(target, req_gen):
                    raise HomeAssistantError("Playback cancelled")
                if fb_art.get("similar") or fb_art.get("top_tracks"):
                    seed_name = fb_seed
                    art_data = fb_art
                    break
                fb_res = await runtime.client.search(fb_seed, limit=5)
                fb_artists = fb_res.get("artists") or []
                if fb_artists and fb_artists[0].get("name"):
                    cand_name = str(fb_artists[0]["name"]).strip()
                    fb_art = await runtime.client.artist(name=cand_name)
                    if not runtime.queue_manager.is_play_request_current(target, req_gen):
                        raise HomeAssistantError("Playback cancelled")
                    if fb_art.get("similar") or fb_art.get("top_tracks"):
                        seed_name = cand_name
                        art_data = fb_art
                        break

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

    if enqueue in (ENQUEUE_NEXT, ENQUEUE_ADD):
        return await runtime.queue_manager.async_enqueue_items(
            entry.entry_id,
            target,
            items,
            mode=enqueue,
            shuffle=shuffle,
            context=context,
            expected_request_gen=req_gen,
        )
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
    enqueue: str = ENQUEUE_REPLACE,
    context: Context | None = None,
) -> QueueItem:
    """Play an album by UUID or by search query."""
    entry, runtime = resolve_entry(hass, entry_id=entry_id, context=context)
    target = resolve_target_player(hass, entry, target_player, context=context)
    req_gen = (
        runtime.queue_manager.current_play_request_gen(target)
        if enqueue in (ENQUEUE_NEXT, ENQUEUE_ADD)
        else runtime.queue_manager.begin_play_request(target)
    )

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
    if not runtime.queue_manager.is_play_request_current(target, req_gen):
        raise HomeAssistantError("Playback cancelled")
    if enqueue in (ENQUEUE_NEXT, ENQUEUE_ADD):
        return await runtime.queue_manager.async_enqueue_items(
            entry.entry_id,
            target,
            items,
            mode=enqueue,
            shuffle=shuffle,
            context=context,
            expected_request_gen=req_gen,
        )
    return await runtime.queue_manager.async_play_items(
        entry.entry_id, target, items, shuffle=shuffle, context=context, expected_request_gen=req_gen
    )


async def async_play_playlist_action(
    hass: HomeAssistant,
    *,
    playlist_id: str | None = None,
    query: str | None = None,
    target_player: str | None = None,
    entry_id: str | None = None,
    shuffle: bool = False,
    enqueue: str = ENQUEUE_REPLACE,
    context: Context | None = None,
) -> QueueItem:
    """Play favorites or a user playlist by ID or name."""
    entry, runtime = resolve_entry(hass, entry_id=entry_id, context=context)
    target = resolve_target_player(hass, entry, target_player, context=context)
    req_gen = (
        runtime.queue_manager.current_play_request_gen(target)
        if enqueue in (ENQUEUE_NEXT, ENQUEUE_ADD)
        else runtime.queue_manager.begin_play_request(target)
    )

    if query and query.strip().lower() in ("favorites", "favourites", "избранное", "любимые", "любимое"):
        tracks = await runtime.client.favorites()
        if not runtime.queue_manager.is_play_request_current(target, req_gen):
            raise HomeAssistantError("Playback cancelled")
        items = [_track_to_item(t) for t in tracks if t.get("id")]
        if not items:
            raise HomeAssistantError("Favorites list is empty")
        if enqueue in (ENQUEUE_NEXT, ENQUEUE_ADD):
            return await runtime.queue_manager.async_enqueue_items(
                entry.entry_id,
                target,
                items,
                mode=enqueue,
                shuffle=shuffle,
                context=context,
                expected_request_gen=req_gen,
            )
        return await runtime.queue_manager.async_play_items(
            entry.entry_id, target, items, shuffle=shuffle, context=context, expected_request_gen=req_gen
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
    if not runtime.queue_manager.is_play_request_current(target, req_gen):
        raise HomeAssistantError("Playback cancelled")
    items = [_track_to_item(t) for t in (data.get("tracks") or []) if t.get("id")]
    if not items:
        raise HomeAssistantError("Playlist is empty")
    if enqueue in (ENQUEUE_NEXT, ENQUEUE_ADD):
        return await runtime.queue_manager.async_enqueue_items(
            entry.entry_id,
            target,
            items,
            mode=enqueue,
            shuffle=shuffle,
            context=context,
            expected_request_gen=req_gen,
        )
    return await runtime.queue_manager.async_play_items(
        entry.entry_id, target, items, shuffle=shuffle, context=context, expected_request_gen=req_gen
    )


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
    target = resolve_target_player(hass, entry, target_player, context=context)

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
    target = resolve_target_player(hass, entry, target_player, context=context)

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
    target = resolve_target_player(hass, entry, target_player, context=context)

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
    target = resolve_target_player(hass, entry, explicit, context=call.context)
    return target, entry.entry_id, runtime


def async_register_services(hass: HomeAssistant) -> None:
    """Register domain services once across all config entries."""
    if hass.services.has_service(DOMAIN, SERVICE_PLAY_SEARCH):
        return

    async def _handle_play_search(call: ServiceCall) -> ServiceResponse:
        enqueue = str(call.data.get(ATTR_ENQUEUE, ENQUEUE_REPLACE))
        item = await async_play_search_query(
            hass,
            query=str(call.data.get(ATTR_QUERY) or ""),
            artist=call.data.get(ATTR_ARTIST),
            title=call.data.get(ATTR_TITLE),
            target_player=call.data.get(ATTR_TARGET_PLAYER),
            entry_id=call.data.get(ATTR_ENTRY_ID),
            shuffle=bool(call.data.get(ATTR_SHUFFLE, False)),
            enqueue=enqueue,
            context=call.context,
        )
        label = f"{item.artist} — {item.title}" if item.artist else item.title
        status = "queued" if enqueue in (ENQUEUE_NEXT, ENQUEUE_ADD) else "playing"
        return {"status": status, "track": label, "artist": item.artist, "title": item.title}

    async def _handle_play_artist(call: ServiceCall) -> ServiceResponse:
        enqueue = str(call.data.get(ATTR_ENQUEUE, ENQUEUE_REPLACE))
        item = await async_play_artist_query(
            hass,
            query=call.data[ATTR_QUERY],
            target_player=call.data.get(ATTR_TARGET_PLAYER),
            entry_id=call.data.get(ATTR_ENTRY_ID),
            shuffle=bool(call.data.get(ATTR_SHUFFLE, False)),
            enqueue=enqueue,
            context=call.context,
        )
        label = f"{item.artist} — {item.title}" if item.artist else item.title
        status = "queued" if enqueue in (ENQUEUE_NEXT, ENQUEUE_ADD) else "playing"
        return {"status": status, "track": label, "artist": item.artist, "title": item.title}

    async def _handle_play_album(call: ServiceCall) -> None:
        await async_play_album_action(
            hass,
            album_id=call.data.get(ATTR_ALBUM_ID),
            query=call.data.get(ATTR_QUERY),
            target_player=call.data.get(ATTR_TARGET_PLAYER),
            entry_id=call.data.get(ATTR_ENTRY_ID),
            shuffle=bool(call.data.get(ATTR_SHUFFLE, False)),
            enqueue=str(call.data.get(ATTR_ENQUEUE, ENQUEUE_REPLACE)),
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
            enqueue=str(call.data.get(ATTR_ENQUEUE, ENQUEUE_REPLACE)),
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
        raw_sid = call.data.get(ATTR_EXPECTED_SESSION_ID)
        await runtime.queue_manager.async_clear(
            target,
            context=call.context,
            only_entry_id=entry_id,
            stop_if_active=bool(call.data.get(ATTR_STOP_IF_ACTIVE, False)),
            expected_session_id=str(raw_sid).strip() if raw_sid else None,
        )

    async def _handle_set_current_favorite(call: ServiceCall) -> None:
        target, entry_id, runtime = _queue_control_target(hass, call)
        await runtime.queue_manager.async_set_current_favorite(
            target,
            liked=bool(call.data.get(ATTR_LIKED, True)),
            context=call.context,
            only_entry_id=entry_id,
        )

    async def _handle_seek(call: ServiceCall) -> ServiceResponse:
        target, entry_id, runtime = _queue_control_target(hass, call)
        res = await runtime.queue_manager.async_seek(
            target,
            offset_seconds=call.data.get(ATTR_OFFSET_SECONDS),
            position_seconds=call.data.get(ATTR_POSITION_SECONDS),
            context=call.context,
            only_entry_id=entry_id,
        )
        return {
            "status": res.status,
            "position_seconds": round(res.position_ms / 1000.0, 1) if res.position_ms is not None else None,
            "reason": res.reason,
        }

    async def _handle_set_repeat(call: ServiceCall) -> None:
        target, entry_id, runtime = _queue_control_target(hass, call)
        await runtime.queue_manager.async_set_repeat(
            target,
            str(call.data[ATTR_REPEAT]),
            context=call.context,
            only_entry_id=entry_id,
        )

    async def _handle_get_now_playing(call: ServiceCall) -> ServiceResponse:
        target, entry_id, runtime = _queue_control_target(hass, call)
        return await runtime.queue_manager.async_get_now_playing(
            target,
            context=call.context,
            only_entry_id=entry_id,
        )

    async def _handle_transfer(call: ServiceCall) -> ServiceResponse:
        target = unwrap_target_player(hass, str(call.data[ATTR_TARGET_PLAYER]))
        raw_source = call.data.get(ATTR_SOURCE_PLAYER)
        source = unwrap_target_player(hass, str(raw_source)) if raw_source else None
        wake_remote = call.data.get(ATTR_WAKE_REMOTE)
        wake_mac = call.data.get(ATTR_WAKE_MAC)
        wake_broadcast = call.data.get(ATTR_WAKE_BROADCAST)
        fallback_to_resume = bool(call.data.get(ATTR_FALLBACK_TO_RESUME, False))

        domain_data = hass.data.get(DOMAIN)
        queue_manager = getattr(domain_data, "queue_manager", None)
        if queue_manager is None:
            raise HomeAssistantError("Apertonodo integration is not loaded")

        if (
            fallback_to_resume
            and not source
            and not queue_manager.has_other_active_queue(target, context=call.context)
        ):
            entry, runtime = resolve_entry(hass, entry_id=call.data.get(ATTR_ENTRY_ID), context=call.context)
            item, status = await runtime.queue_manager.async_resume_playback(
                entry.entry_id,
                target,
                context=call.context,
                wake_remote=str(wake_remote) if wake_remote else None,
                wake_mac=str(wake_mac) if wake_mac else None,
                wake_broadcast=str(wake_broadcast) if wake_broadcast else None,
            )
            label = f"{item.artist} — {item.title}" if item.artist else item.title
            return {
                "status": status,
                "track": label,
                "artist": item.artist,
                "title": item.title,
                "target_player": target,
            }

        item = await queue_manager.async_transfer_queue(
            target,
            source_entity_id=source,
            wake_remote=str(wake_remote) if wake_remote else None,
            wake_mac=str(wake_mac) if wake_mac else None,
            wake_broadcast=str(wake_broadcast) if wake_broadcast else None,
            context=call.context,
        )
        label = f"{item.artist} — {item.title}" if item.artist else item.title
        return {
            "status": "transferred",
            "track": label,
            "artist": item.artist,
            "title": item.title,
            "target_player": target,
        }

    async def _handle_resume(call: ServiceCall) -> ServiceResponse:
        entry, runtime = resolve_entry(hass, entry_id=call.data.get(ATTR_ENTRY_ID), context=call.context)
        target = resolve_target_player(hass, entry, call.data.get(ATTR_TARGET_PLAYER), context=call.context)
        wake_remote = call.data.get(ATTR_WAKE_REMOTE)
        wake_mac = call.data.get(ATTR_WAKE_MAC)
        wake_broadcast = call.data.get(ATTR_WAKE_BROADCAST)
        item, status = await runtime.queue_manager.async_resume_playback(
            entry.entry_id,
            target,
            context=call.context,
            wake_remote=str(wake_remote) if wake_remote else None,
            wake_mac=str(wake_mac) if wake_mac else None,
            wake_broadcast=str(wake_broadcast) if wake_broadcast else None,
        )
        label = f"{item.artist} — {item.title}" if item.artist else item.title
        return {
            "status": status,
            "track": label,
            "artist": item.artist,
            "title": item.title,
            "target_player": target,
        }

    base_fields = {
        vol.Optional(ATTR_TARGET_PLAYER): cv.entity_id,
        vol.Optional(ATTR_ENTRY_ID): cv.string,
    }

    enqueue_field = {
        vol.Optional(ATTR_ENQUEUE, default=ENQUEUE_REPLACE): vol.In([ENQUEUE_REPLACE, ENQUEUE_NEXT, ENQUEUE_ADD]),
    }

    hass.services.async_register(
        DOMAIN,
        SERVICE_PLAY_SEARCH,
        _handle_play_search,
        schema=vol.Schema(
            {
                vol.Optional(ATTR_QUERY): cv.string,
                vol.Optional(ATTR_ARTIST): cv.string,
                vol.Optional(ATTR_TITLE): cv.string,
                vol.Optional(ATTR_SHUFFLE, default=False): cv.boolean,
                **enqueue_field,
                **base_fields,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_PLAY_ARTIST,
        _handle_play_artist,
        schema=vol.Schema(
            {
                vol.Required(ATTR_QUERY): cv.string,
                vol.Optional(ATTR_SHUFFLE, default=False): cv.boolean,
                **enqueue_field,
                **base_fields,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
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
                **enqueue_field,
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
                **enqueue_field,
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
    hass.services.async_register(
        DOMAIN,
        SERVICE_CLEAR_QUEUE,
        _handle_clear,
        schema=vol.Schema(
            {
                vol.Optional(ATTR_STOP_IF_ACTIVE, default=False): cv.boolean,
                vol.Optional(ATTR_EXPECTED_SESSION_ID): cv.string,
                **base_fields,
            }
        ),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_CURRENT_FAVORITE,
        _handle_set_current_favorite,
        schema=vol.Schema({vol.Optional(ATTR_LIKED, default=True): cv.boolean, **base_fields}),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SEEK,
        _handle_seek,
        schema=vol.Schema(
            {
                vol.Optional(ATTR_OFFSET_SECONDS): vol.Coerce(float),
                vol.Optional(ATTR_POSITION_SECONDS): vol.Coerce(float),
                **base_fields,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_REPEAT,
        _handle_set_repeat,
        schema=vol.Schema(
            {
                vol.Required(ATTR_REPEAT): vol.In([REPEAT_OFF, REPEAT_ONE, REPEAT_ALL]),
                **base_fields,
            }
        ),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_NOW_PLAYING,
        _handle_get_now_playing,
        schema=vol.Schema(base_fields),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_TRANSFER_PLAYBACK,
        _handle_transfer,
        schema=vol.Schema(
            {
                vol.Required(ATTR_TARGET_PLAYER): cv.entity_id,
                vol.Optional(ATTR_SOURCE_PLAYER): cv.entity_id,
                vol.Optional(ATTR_ENTRY_ID): cv.string,
                vol.Optional(ATTR_WAKE_REMOTE): cv.entity_id,
                vol.Optional(ATTR_WAKE_MAC): cv.string,
                vol.Optional(ATTR_WAKE_BROADCAST): cv.string,
                vol.Optional(ATTR_FALLBACK_TO_RESUME, default=False): cv.boolean,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_RESUME_PLAYBACK,
        _handle_resume,
        schema=vol.Schema(
            {
                vol.Optional(ATTR_WAKE_REMOTE): cv.entity_id,
                vol.Optional(ATTR_WAKE_MAC): cv.string,
                vol.Optional(ATTR_WAKE_BROADCAST): cv.string,
                **base_fields,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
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
        SERVICE_SEEK,
        SERVICE_SET_REPEAT,
        SERVICE_GET_NOW_PLAYING,
        SERVICE_TRANSFER_PLAYBACK,
        SERVICE_RESUME_PLAYBACK,
    ):
        if hass.services.has_service(DOMAIN, svc):
            hass.services.async_remove(DOMAIN, svc)
