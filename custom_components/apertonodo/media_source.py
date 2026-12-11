"""Native Home Assistant Media Source for Apertonodo (pure single-item resolve)."""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, unquote

from homeassistant.components import websocket_api
from homeassistant.components.media_player import BrowseError, MediaClass, MediaType
from homeassistant.components.media_source.error import Unresolvable
from homeassistant.components.media_source.models import (
    BrowseMediaSource,
    MediaSource,
    MediaSourceItem,
    PlayMedia,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .acl import get_allowed_users, get_loaded_entries, is_user_allowed
from .api import ApertonodoError, validate_uuid
from .const import CONF_QUALITY_PREFER, DOMAIN, PROXY_STREAM_PATH_PREFIX, QUALITY_AUTO
from .proxy import build_artwork_url_from_path, build_signed_proxy_url
from .queue import _infer_mime, _is_valid_external_audio_url

if TYPE_CHECKING:
    from . import ApertonodoRuntimeData


@dataclass(frozen=True)
class PodcastEpisodeRef:
    """Opaque local reference to a podcast episode (keeps raw RSS URLs out of media IDs)."""

    entry_id: str
    feed_url: str
    guid: str
    audio_url: str
    audio_type: str
    title: str
    duration_ms: int


class PodcastRefStore:
    """Bounded per-entry cache mapping short opaque tokens to podcast feed/episode metadata."""

    def __init__(self, max_items: int = 2000) -> None:
        self._max_items = max_items
        self._feeds: dict[str, tuple[str, str]] = {}  # ref -> (entry_id, feed_url)
        self._feed_reverse: dict[tuple[str, str], str] = {}
        self._episodes: dict[str, PodcastEpisodeRef] = {}
        self._ep_reverse: dict[tuple[str, str, str], str] = {}

    def put_feed(self, entry_id: str, feed_url: str) -> str:
        """Store feed_url and return an opaque short ID."""
        key = (entry_id, feed_url)
        if existing := self._feed_reverse.get(key):
            return existing
        if len(self._feeds) >= self._max_items:
            oldest = next(iter(self._feeds))
            old_val = self._feeds.pop(oldest)
            self._feed_reverse.pop(old_val, None)
        ref = secrets.token_urlsafe(12)
        self._feeds[ref] = key
        self._feed_reverse[key] = ref
        return ref

    def get_feed(self, entry_id: str, ref: str) -> str | None:
        """Return feed_url if ref belongs to entry_id."""
        item = self._feeds.get(ref)
        if item is None or item[0] != entry_id:
            return None
        return item[1]

    def put_episode(self, ref_data: PodcastEpisodeRef) -> str:
        """Store episode metadata and return opaque short ID."""
        key = (ref_data.entry_id, ref_data.feed_url, ref_data.guid)
        if existing := self._ep_reverse.get(key):
            self._episodes[existing] = ref_data
            return existing
        if len(self._episodes) >= self._max_items:
            oldest = next(iter(self._episodes))
            old = self._episodes.pop(oldest)
            self._ep_reverse.pop((old.entry_id, old.feed_url, old.guid), None)
        ref = secrets.token_urlsafe(12)
        self._episodes[ref] = ref_data
        self._ep_reverse[key] = ref
        return ref

    def get_episode(self, entry_id: str, ref: str) -> PodcastEpisodeRef | None:
        """Return episode metadata if ref belongs to entry_id."""
        item = self._episodes.get(ref)
        if item is None or item.entry_id != entry_id:
            return None
        return item

    def clear_entry(self, entry_id: str) -> None:
        """Purge all cached podcast references for entry_id."""
        for ref in [k for k, v in self._feeds.items() if v[0] == entry_id]:
            val = self._feeds.pop(ref, None)
            if val is not None:
                self._feed_reverse.pop(val, None)
        for ref in [k for k, v in self._episodes.items() if v.entry_id == entry_id]:
            ep = self._episodes.pop(ref, None)
            if ep is not None:
                self._ep_reverse.pop((ep.entry_id, ep.feed_url, ep.guid), None)


def _current_ws_user_id() -> str | None:
    """Return current HA user_id from active websocket context when available."""
    conn = websocket_api.current_connection.get()
    if conn is not None and getattr(conn, "user", None) is not None:
        return str(conn.user.id)
    return None


def _is_entry_allowed_for_media_source(entry: ConfigEntry, user_id: str | None) -> bool:
    """Strict MediaSource ACL: without a verified WS user_id, never grant restricted accounts."""
    if user_id is None:
        return len(get_allowed_users(entry)) == 0
    return is_user_allowed(entry, user_id)


def _accessible_entries_for_browse(hass: HomeAssistant) -> list[ConfigEntry]:
    user_id = _current_ws_user_id()
    return [e for e in get_loaded_entries(hass) if _is_entry_allowed_for_media_source(e, user_id)]


def _get_authorized_entry(hass: HomeAssistant, entry_id: str) -> tuple[ConfigEntry, ApertonodoRuntimeData]:
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != DOMAIN or getattr(entry, "runtime_data", None) is None:
        raise BrowseError("Apertonodo account not available")
    user_id = _current_ws_user_id()
    if not _is_entry_allowed_for_media_source(entry, user_id):
        raise BrowseError("Access denied to this Apertonodo account")
    return entry, entry.runtime_data


async def async_get_media_source(hass: HomeAssistant) -> MediaSource:
    """Set up Apertonodo media source."""
    return ApertonodoMediaSource(hass)


class ApertonodoMediaSource(MediaSource):
    """Browse Apertonodo library and resolve single items cleanly without queue side-effects."""

    name = "Apertonodo"

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(DOMAIN)
        self.hass = hass

    async def async_resolve_media(self, item: MediaSourceItem) -> PlayMedia:
        """Resolve a single media-source identifier into a PlayMedia URL (no queue mutation)."""
        ident = (item.identifier or "").strip("/")
        parts = ident.split("/")
        if len(parts) < 3:
            raise Unresolvable("Invalid Apertonodo media identifier")

        entry_id, kind = parts[0], parts[1]
        try:
            entry, runtime = _get_authorized_entry(self.hass, entry_id)
        except BrowseError as err:
            raise Unresolvable(str(err)) from err

        if kind == "track":
            try:
                track_id = validate_uuid(parts[2])
            except ValueError as err:
                raise Unresolvable("Invalid track ID") from err
            prefer_raw = entry.options.get(CONF_QUALITY_PREFER, QUALITY_AUTO)
            prefer = prefer_raw if prefer_raw in ("lossless", "opus") else None
            try:
                data = await runtime.client.playback(track_id, prepare=False, prefer=prefer)
            except ApertonodoError as err:
                raise Unresolvable(f"Track playback unavailable: {err}") from err
            token = str(data["token"])
            mime = _infer_mime(data.get("audio"))
            duration_ms = int((data.get("track") or {}).get("duration_ms") or 0)
            grant, ttl = runtime.proxy_store.issue_stream_grant(
                entry.entry_id,
                runtime.runtime_id,
                token,
                duration_ms=duration_ms,
                mime_hint=mime,
            )
            url = build_signed_proxy_url(
                self.hass,
                entry,
                f"{PROXY_STREAM_PATH_PREFIX}{grant.grant_id}",
                ttl,
            )
            return PlayMedia(url, mime)

        if kind == "book_part" and len(parts) >= 4:
            try:
                book_id = validate_uuid(parts[2])
                part_num = int(parts[3])
            except ValueError as err:
                raise Unresolvable("Invalid audiobook chapter identifier") from err
            try:
                data = await runtime.client.book_play(book_id, part_num)
            except ApertonodoError as err:
                raise Unresolvable(f"Audiobook chapter unavailable: {err}") from err
            token = str(data["token"])
            mime = "audio/mpeg"
            grant, ttl = runtime.proxy_store.issue_stream_grant(
                entry.entry_id, runtime.runtime_id, token, mime_hint=mime
            )
            url = build_signed_proxy_url(
                self.hass,
                entry,
                f"{PROXY_STREAM_PATH_PREFIX}{grant.grant_id}",
                ttl,
            )
            return PlayMedia(url, mime)

        if kind == "podcast_ep":
            ep_ref = runtime.podcast_refs.get_episode(entry.entry_id, parts[2])
            if ep_ref is None or not _is_valid_external_audio_url(ep_ref.audio_url):
                raise Unresolvable("Podcast episode reference expired or invalid")
            return PlayMedia(ep_ref.audio_url, ep_ref.audio_type or "audio/mpeg")

        raise Unresolvable(f"Unsupported Apertonodo media kind: {kind}")

    async def async_browse_media(self, item: MediaSourceItem) -> BrowseMediaSource:
        """Browse Apertonodo hierarchy with strict entry_id encoding and ACL."""
        ident = (item.identifier or "").strip("/")
        if not ident:
            return await self._browse_root()

        parts = ident.split("/")
        entry_id = parts[0]
        entry, runtime = _get_authorized_entry(self.hass, entry_id)

        if len(parts) == 1:
            return await self._browse_account_sections(entry, runtime)

        section = parts[1]
        if section == "favorites":
            return await self._browse_favorites(entry, runtime)
        if section == "playlists":
            if len(parts) == 2:
                return await self._browse_playlists(entry, runtime)
            return await self._browse_playlist_tracks(entry, runtime, parts[2])
        if section == "history":
            return await self._browse_history(entry, runtime)
        if section == "genres":
            if len(parts) == 2:
                return await self._browse_genres(entry, runtime)
            return await self._browse_genre_artists(entry, runtime, unquote(parts[2]))
        if section == "artist" and len(parts) >= 3:
            return await self._browse_artist(entry, runtime, unquote(parts[2]))
        if section == "album" and len(parts) >= 3:
            return await self._browse_album(entry, runtime, parts[2])
        if section == "podcasts":
            return await self._browse_podcasts(entry, runtime, parts[2:])
        if section == "books":
            return await self._browse_books(entry, runtime, parts[2:])

        raise BrowseError(f"Unknown Apertonodo section: {section}")

    async def _browse_root(self) -> BrowseMediaSource:
        entries = _accessible_entries_for_browse(self.hass)
        if not entries:
            raise BrowseError("No accessible Apertonodo account configured")
        if len(entries) == 1:
            entry = entries[0]
            return await self._browse_account_sections(entry, entry.runtime_data)

        children = [
            BrowseMediaSource(
                domain=DOMAIN,
                identifier=entry.entry_id,
                media_class=MediaClass.DIRECTORY,
                media_content_type=MediaType.MUSIC,
                title=entry.title,
                can_play=False,
                can_expand=True,
            )
            for entry in entries
        ]
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier="",
            media_class=MediaClass.DIRECTORY,
            media_content_type=MediaType.MUSIC,
            title="Apertonodo",
            can_play=False,
            can_expand=True,
            children=children,
        )

    async def _browse_account_sections(
        self,
        entry: ConfigEntry,
        runtime: ApertonodoRuntimeData,
    ) -> BrowseMediaSource:
        eid = entry.entry_id
        status = runtime.coordinator.data
        books_on = status.books_enabled if status is not None else False
        podcasts_on = status.podcasts_enabled if status is not None else False

        children: list[BrowseMediaSource] = [
            BrowseMediaSource(
                domain=DOMAIN,
                identifier=f"{eid}/favorites",
                media_class=MediaClass.DIRECTORY,
                media_content_type=MediaType.MUSIC,
                title="Favorites",
                can_play=False,
                can_expand=True,
            ),
            BrowseMediaSource(
                domain=DOMAIN,
                identifier=f"{eid}/playlists",
                media_class=MediaClass.DIRECTORY,
                media_content_type=MediaType.PLAYLIST,
                title="Playlists",
                can_play=False,
                can_expand=True,
            ),
            BrowseMediaSource(
                domain=DOMAIN,
                identifier=f"{eid}/history",
                media_class=MediaClass.DIRECTORY,
                media_content_type=MediaType.MUSIC,
                title="History",
                can_play=False,
                can_expand=True,
            ),
            BrowseMediaSource(
                domain=DOMAIN,
                identifier=f"{eid}/genres",
                media_class=MediaClass.DIRECTORY,
                media_content_type=MediaType.GENRE,
                title="Genres",
                can_play=False,
                can_expand=True,
            ),
        ]
        if podcasts_on:
            children.append(
                BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=f"{eid}/podcasts",
                    media_class=MediaClass.DIRECTORY,
                    media_content_type=MediaType.PODCAST,
                    title="Podcasts",
                    can_play=False,
                    can_expand=True,
                )
            )
        if books_on:
            children.append(
                BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=f"{eid}/books",
                    media_class=MediaClass.DIRECTORY,
                    media_content_type=MediaType.MUSIC,
                    title="Audiobooks",
                    can_play=False,
                    can_expand=True,
                )
            )

        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=eid,
            media_class=MediaClass.DIRECTORY,
            media_content_type=MediaType.MUSIC,
            title=entry.title,
            can_play=False,
            can_expand=True,
            children=children,
        )

    def _track_node(
        self,
        entry: ConfigEntry,
        runtime: ApertonodoRuntimeData,
        track: dict[str, Any],
    ) -> BrowseMediaSource:
        tid = str(track.get("id") or "")
        artist = str(track.get("artist") or "").strip()
        title = str(track.get("title") or "Untitled").strip()
        label = f"{artist} — {title}" if artist else title
        thumb = build_artwork_url_from_path(
            self.hass, entry, runtime.proxy_store, track.get("artwork_url"), absolute=False
        )
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=f"{entry.entry_id}/track/{tid}",
            media_class=MediaClass.TRACK,
            media_content_type=MediaType.TRACK,
            title=label,
            can_play=True,
            can_expand=False,
            thumbnail=thumb,
        )

    async def _browse_favorites(self, entry: ConfigEntry, runtime: ApertonodoRuntimeData) -> BrowseMediaSource:
        try:
            tracks = await runtime.client.favorites()
        except ApertonodoError as err:
            raise BrowseError(f"Failed to load favorites: {err}") from err
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=f"{entry.entry_id}/favorites",
            media_class=MediaClass.PLAYLIST,
            media_content_type=MediaType.PLAYLIST,
            title="Favorites",
            can_play=False,
            can_expand=True,
            children=[self._track_node(entry, runtime, t) for t in tracks if t.get("id")],
        )

    async def _browse_playlists(self, entry: ConfigEntry, runtime: ApertonodoRuntimeData) -> BrowseMediaSource:
        try:
            playlists = await runtime.client.playlists()
        except ApertonodoError as err:
            raise BrowseError(f"Failed to load playlists: {err}") from err
        children = [
            BrowseMediaSource(
                domain=DOMAIN,
                identifier=f"{entry.entry_id}/playlists/{pl['id']}",
                media_class=MediaClass.PLAYLIST,
                media_content_type=MediaType.PLAYLIST,
                title=str(pl.get("name") or "Playlist"),
                can_play=False,
                can_expand=True,
            )
            for pl in playlists
            if pl.get("id")
        ]
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=f"{entry.entry_id}/playlists",
            media_class=MediaClass.DIRECTORY,
            media_content_type=MediaType.PLAYLIST,
            title="Playlists",
            can_play=False,
            can_expand=True,
            children=children,
        )

    async def _browse_playlist_tracks(
        self, entry: ConfigEntry, runtime: ApertonodoRuntimeData, playlist_id: str
    ) -> BrowseMediaSource:
        try:
            data = await runtime.client.playlist(playlist_id)
        except (ApertonodoError, ValueError) as err:
            raise BrowseError(f"Failed to load playlist: {err}") from err
        tracks = data.get("tracks") or []
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=f"{entry.entry_id}/playlists/{playlist_id}",
            media_class=MediaClass.PLAYLIST,
            media_content_type=MediaType.PLAYLIST,
            title=str(data.get("name") or "Playlist"),
            can_play=False,
            can_expand=True,
            children=[self._track_node(entry, runtime, t) for t in tracks if t.get("id")],
        )

    async def _browse_history(self, entry: ConfigEntry, runtime: ApertonodoRuntimeData) -> BrowseMediaSource:
        try:
            tracks = await runtime.client.history(limit=50)
        except ApertonodoError as err:
            raise BrowseError(f"Failed to load history: {err}") from err
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=f"{entry.entry_id}/history",
            media_class=MediaClass.PLAYLIST,
            media_content_type=MediaType.MUSIC,
            title="History",
            can_play=False,
            can_expand=True,
            children=[self._track_node(entry, runtime, t) for t in tracks if t.get("id")],
        )

    async def _browse_genres(self, entry: ConfigEntry, runtime: ApertonodoRuntimeData) -> BrowseMediaSource:
        try:
            genres = await runtime.client.genres()
        except ApertonodoError as err:
            raise BrowseError(f"Failed to load genres: {err}") from err
        children = [
            BrowseMediaSource(
                domain=DOMAIN,
                identifier=f"{entry.entry_id}/genres/{quote(str(g['id']), safe='')}",
                media_class=MediaClass.GENRE,
                media_content_type=MediaType.GENRE,
                title=str(g.get("name") or g["id"]),
                can_play=False,
                can_expand=True,
            )
            for g in genres
            if g.get("id")
        ]
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=f"{entry.entry_id}/genres",
            media_class=MediaClass.DIRECTORY,
            media_content_type=MediaType.GENRE,
            title="Genres",
            can_play=False,
            can_expand=True,
            children=children,
        )

    async def _browse_genre_artists(
        self, entry: ConfigEntry, runtime: ApertonodoRuntimeData, genre_id: str
    ) -> BrowseMediaSource:
        try:
            data = await runtime.client.artists(genre=genre_id, limit=50)
        except ApertonodoError as err:
            raise BrowseError(f"Failed to load artists: {err}") from err
        artists = data.get("artists") or []
        children = []
        for artist in artists:
            name = str(artist.get("name") or "").strip()
            if not name:
                continue
            thumb = build_artwork_url_from_path(
                self.hass, entry, runtime.proxy_store, artist.get("photo"), absolute=False
            )
            children.append(
                BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=f"{entry.entry_id}/artist/{quote(name, safe='')}",
                    media_class=MediaClass.ARTIST,
                    media_content_type=MediaType.ARTIST,
                    title=name,
                    can_play=False,
                    can_expand=True,
                    thumbnail=thumb,
                )
            )
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=f"{entry.entry_id}/genres/{quote(genre_id, safe='')}",
            media_class=MediaClass.GENRE,
            media_content_type=MediaType.GENRE,
            title=genre_id,
            can_play=False,
            can_expand=True,
            children=children,
        )

    async def _browse_artist(
        self, entry: ConfigEntry, runtime: ApertonodoRuntimeData, artist_name: str
    ) -> BrowseMediaSource:
        try:
            data = await runtime.client.artist(name=artist_name)
        except ApertonodoError as err:
            raise BrowseError(f"Failed to load artist: {err}") from err
        children: list[BrowseMediaSource] = []
        for album in data.get("albums") or []:
            aid = album.get("id")
            if not aid:
                continue
            year = f" ({album['year']})" if album.get("year") else ""
            thumb = build_artwork_url_from_path(
                self.hass, entry, runtime.proxy_store, album.get("cover"), absolute=False
            )
            children.append(
                BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=f"{entry.entry_id}/album/{aid}",
                    media_class=MediaClass.ALBUM,
                    media_content_type=MediaType.ALBUM,
                    title=f"{album.get('title', 'Album')}{year}",
                    can_play=False,
                    can_expand=True,
                    thumbnail=thumb,
                )
            )
        for track in data.get("top_tracks") or []:
            if track.get("id"):
                children.append(self._track_node(entry, runtime, track))

        info = data.get("artist") or {}
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=f"{entry.entry_id}/artist/{quote(artist_name, safe='')}",
            media_class=MediaClass.ARTIST,
            media_content_type=MediaType.ARTIST,
            title=str(info.get("name") or artist_name),
            can_play=False,
            can_expand=True,
            children=children,
        )

    async def _browse_album(
        self, entry: ConfigEntry, runtime: ApertonodoRuntimeData, album_id: str
    ) -> BrowseMediaSource:
        try:
            data = await runtime.client.album(album_id)
        except (ApertonodoError, ValueError) as err:
            raise BrowseError(f"Failed to load album: {err}") from err
        album = data.get("album") or {}
        cover = album.get("cover")
        children = []
        for track in data.get("tracks") or []:
            if not track.get("id"):
                continue
            enriched = dict(track)
            if not enriched.get("artwork_url") and cover:
                enriched["artwork_url"] = cover
            children.append(self._track_node(entry, runtime, enriched))
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=f"{entry.entry_id}/album/{album_id}",
            media_class=MediaClass.ALBUM,
            media_content_type=MediaType.ALBUM,
            title=str(album.get("title") or "Album"),
            can_play=False,
            can_expand=True,
            children=children,
        )

    def _podcast_ep_node(
        self,
        entry: ConfigEntry,
        runtime: ApertonodoRuntimeData,
        feed_url: str,
        ep: dict[str, Any],
    ) -> BrowseMediaSource | None:
        audio_url = ep.get("audio_url")
        if not _is_valid_external_audio_url(audio_url):
            return None
        ref = runtime.podcast_refs.put_episode(
            PodcastEpisodeRef(
                entry_id=entry.entry_id,
                feed_url=feed_url,
                guid=str(ep.get("guid") or ep.get("title") or audio_url),
                audio_url=str(audio_url),
                audio_type=str(ep.get("audio_type") or "audio/mpeg"),
                title=str(ep.get("title") or "Episode"),
                duration_ms=int(ep.get("duration_ms") or 0),
            )
        )
        prefix = f"{ep['feed_title']} — " if ep.get("feed_title") else ""
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=f"{entry.entry_id}/podcast_ep/{ref}",
            media_class=MediaClass.EPISODE,
            media_content_type=MediaType.EPISODE,
            title=f"{prefix}{ep.get('title') or 'Episode'}",
            can_play=True,
            can_expand=False,
        )

    async def _browse_podcasts(
        self,
        entry: ConfigEntry,
        runtime: ApertonodoRuntimeData,
        subparts: list[str],
    ) -> BrowseMediaSource:
        eid = entry.entry_id
        if not subparts:
            return BrowseMediaSource(
                domain=DOMAIN,
                identifier=f"{eid}/podcasts",
                media_class=MediaClass.DIRECTORY,
                media_content_type=MediaType.PODCAST,
                title="Podcasts",
                can_play=False,
                can_expand=True,
                children=[
                    BrowseMediaSource(
                        domain=DOMAIN,
                        identifier=f"{eid}/podcasts/continue",
                        media_class=MediaClass.DIRECTORY,
                        media_content_type=MediaType.PODCAST,
                        title="Continue Listening",
                        can_play=False,
                        can_expand=True,
                    ),
                    BrowseMediaSource(
                        domain=DOMAIN,
                        identifier=f"{eid}/podcasts/new",
                        media_class=MediaClass.DIRECTORY,
                        media_content_type=MediaType.PODCAST,
                        title="New Episodes",
                        can_play=False,
                        can_expand=True,
                    ),
                    BrowseMediaSource(
                        domain=DOMAIN,
                        identifier=f"{eid}/podcasts/subscriptions",
                        media_class=MediaClass.DIRECTORY,
                        media_content_type=MediaType.PODCAST,
                        title="Subscriptions",
                        can_play=False,
                        can_expand=True,
                    ),
                ],
            )

        sub = subparts[0]
        try:
            if sub == "continue":
                eps = await runtime.client.podcast_continue()
                nodes = [
                    n
                    for ep in eps
                    if (n := self._podcast_ep_node(entry, runtime, str(ep.get("feed_url") or ""), ep)) is not None
                ]
                return BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=f"{eid}/podcasts/continue",
                    media_class=MediaClass.PODCAST,
                    media_content_type=MediaType.PODCAST,
                    title="Continue Listening",
                    can_play=False,
                    can_expand=True,
                    children=nodes,
                )
            if sub == "new":
                eps = await runtime.client.podcast_new()
                nodes = [
                    n
                    for ep in eps
                    if (n := self._podcast_ep_node(entry, runtime, str(ep.get("feed_url") or ""), ep)) is not None
                ]
                return BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=f"{eid}/podcasts/new",
                    media_class=MediaClass.PODCAST,
                    media_content_type=MediaType.PODCAST,
                    title="New Episodes",
                    can_play=False,
                    can_expand=True,
                    children=nodes,
                )
            if sub == "subscriptions":
                subs = await runtime.client.podcasts()
                children = []
                for s in subs:
                    feed_url = str(s.get("feed_url") or "")
                    if not feed_url:
                        continue
                    fref = runtime.podcast_refs.put_feed(eid, feed_url)
                    children.append(
                        BrowseMediaSource(
                            domain=DOMAIN,
                            identifier=f"{eid}/podcasts/feed/{fref}",
                            media_class=MediaClass.PODCAST,
                            media_content_type=MediaType.PODCAST,
                            title=str(s.get("title") or "Podcast"),
                            can_play=False,
                            can_expand=True,
                        )
                    )
                return BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=f"{eid}/podcasts/subscriptions",
                    media_class=MediaClass.DIRECTORY,
                    media_content_type=MediaType.PODCAST,
                    title="Subscriptions",
                    can_play=False,
                    can_expand=True,
                    children=children,
                )
            if sub == "feed" and len(subparts) >= 2:
                feed_url = runtime.podcast_refs.get_feed(eid, subparts[1])
                if not feed_url:
                    raise BrowseError("Podcast feed reference expired")
                eps = await runtime.client.podcast_episodes(feed_url)
                nodes = [n for ep in eps if (n := self._podcast_ep_node(entry, runtime, feed_url, ep)) is not None]
                return BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=f"{eid}/podcasts/feed/{subparts[1]}",
                    media_class=MediaClass.PODCAST,
                    media_content_type=MediaType.PODCAST,
                    title="Episodes",
                    can_play=False,
                    can_expand=True,
                    children=nodes,
                )
        except ApertonodoError as err:
            raise BrowseError(f"Failed to load podcasts: {err}") from err
        raise BrowseError(f"Unknown podcast path: {sub}")

    async def _browse_books(
        self,
        entry: ConfigEntry,
        runtime: ApertonodoRuntimeData,
        subparts: list[str],
    ) -> BrowseMediaSource:
        eid = entry.entry_id
        try:
            if not subparts:
                shelf = await runtime.client.books_shelf()
                children = [
                    BrowseMediaSource(
                        domain=DOMAIN,
                        identifier=f"{eid}/books/{book['id']}",
                        media_class=MediaClass.ALBUM,
                        media_content_type=MediaType.MUSIC,
                        title=f"{book.get('author', '')} — {book.get('title', 'Book')}".strip(" —"),
                        can_play=False,
                        can_expand=True,
                    )
                    for book in shelf
                    if book.get("id")
                ]
                return BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=f"{eid}/books",
                    media_class=MediaClass.DIRECTORY,
                    media_content_type=MediaType.MUSIC,
                    title="Audiobooks",
                    can_play=False,
                    can_expand=True,
                    children=children,
                )

            book_id = validate_uuid(subparts[0])
            details = await runtime.client.book_details(book_id)
        except (ApertonodoError, ValueError) as err:
            raise BrowseError(f"Failed to load audiobooks: {err}") from err

        book = details.get("book") or {}
        parts = details.get("parts") or []
        children = [
            BrowseMediaSource(
                domain=DOMAIN,
                identifier=f"{eid}/book_part/{book_id}/{p['number']}",
                media_class=MediaClass.TRACK,
                media_content_type=MediaType.TRACK,
                title=p.get("title") or f"Part {p['number']}",
                can_play=True,
                can_expand=False,
            )
            for p in parts
            if isinstance(p.get("number"), int)
        ]
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=f"{eid}/books/{book_id}",
            media_class=MediaClass.ALBUM,
            media_content_type=MediaType.MUSIC,
            title=str(book.get("title") or "Audiobook"),
            can_play=False,
            can_expand=True,
            children=children,
        )
