"""Shared fixtures: real Home Assistant 2026.12.0 instance + local mock Apertonodo & redirect trap."""

from __future__ import annotations

import asyncio
import contextlib
import sys
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest_asyncio
from aiohttp import web
from aiohttp.resolver import ThreadedResolver
from homeassistant import bootstrap, loader
from homeassistant.components.media_player import DOMAIN as MEDIA_PLAYER_DOMAIN
from homeassistant.components.media_player import (
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.const import ATTR_SUPPORTED_FEATURES
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import DATA_RESOLVER

# Ensure custom_components/ is importable
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

TRACK_1_ID = "11111111-1111-1111-1111-111111111111"
TRACK_2_ID = "22222222-2222-2222-2222-222222222222"
TRACK_3_ID = "33333333-3333-3333-3333-333333333333"
TRACK_BAD_ID = "44444444-4444-4444-4444-444444444444"
ALBUM_1_ID = "7ff1eff0-a8c8-37dc-807e-eea5a9e173b5"
ARTIST_1_ID = "064db6e8-fdfb-4acb-a327-fc2de75b37de"
PLAYLIST_1_ID = "9b7d8f0e-2c1a-4e5b-8d3f-6a1b2c3d4e5f"
BOOK_1_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

USER_1_ID = "u-1111-1111"
USER_2_ID = "u-2222-2222"
USER_3_ID = "u-3333-3333"
VALID_BEARER_1 = "A" * 43
VALID_BEARER_2 = "B" * 43
VALID_BEARER_3 = "C" * 43
VALID_API_KEY = "K" * 40


class RedirectTrapServer:
    """Second local origin that records any request sent to it (must remain empty)."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.base_url: str = ""
        self._runner: web.AppRunner | None = None

    async def start(self) -> None:
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.base_url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    async def _handle(self, request: web.Request) -> web.Response:
        self.requests.append(
            {
                "method": request.method,
                "path": request.path,
                "headers": dict(request.headers),
            }
        )
        return web.Response(status=200, text="trapped")


class MockApertonodoServer:
    """Realistic loopback Apertonodo API server matching Apertonodo /v1 API contracts."""

    def __init__(self, trap: RedirectTrapServer) -> None:
        self.trap = trap
        self.base_url: str = ""
        self._runner: web.AppRunner | None = None

        # Configurable test state
        self.features: dict[str, bool] = {"books": True, "podcasts": True}
        self.healthy: bool = True
        self.valid_bearers: dict[str, str] = {
            VALID_BEARER_1: USER_1_ID,
            VALID_BEARER_2: USER_2_ID,
            VALID_BEARER_3: USER_3_ID,
        }
        self.login_accounts: dict[str, tuple[str, str, str]] = {
            "alice": ("secret123", VALID_BEARER_1, USER_1_ID),
            "bob": ("secret456", VALID_BEARER_2, USER_2_ID),
            "carol": ("secret789", VALID_BEARER_3, USER_3_ID),
        }
        self.valid_api_keys: set[str] = {VALID_API_KEY}
        self.stream_payload: bytes = bytes(range(256)) * 64  # 16384 bytes deterministic payload
        self.slow_stream_delay: float = 0.0
        self.favorite_adds: list[dict[str, Any]] = []
        self.favorite_removes: list[dict[str, Any]] = []
        self.slow_stream_cancelled: asyncio.Event = asyncio.Event()
        self.playback_delay: float = 0.0
        self.redirect_paths: set[str] = set()
        self.fail_track_ids: set[str] = {TRACK_BAD_ID}
        self.expired_stream_tokens: set[str] = set()
        self.artwork_mode: str = "valid"  # "valid" | "oversize" | "bad_type" | "redirect"
        self.custom_artist_responses: dict[str, dict[str, Any]] = {}
        self.custom_artist_songs: dict[str, list[dict[str, Any]]] = {}
        self.custom_search_tracks: list[dict[str, Any]] | None = None
        self.artist_calls: list[str] = []
        self.artist_songs_calls: list[str] = []

        # Recorded calls
        self.requests: list[tuple[str, str]] = []
        self.history_posts: list[dict[str, Any]] = []
        self.podcast_progress_posts: list[dict[str, Any]] = []
        self.book_position_posts: list[dict[str, Any]] = []
        self.logout_calls: list[str] = []
        self.playback_calls: list[dict[str, Any]] = []

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/v1/health", self._health)
        app.router.add_post("/v1/auth/login", self._login)
        app.router.add_post("/v1/auth/logout", self._logout)
        app.router.add_get("/v1/features", self._features)
        app.router.add_get("/v1/search", self._search)
        app.router.add_get("/v1/genres", self._genres)
        app.router.add_get("/v1/artists", self._artists)
        app.router.add_get("/v1/artist", self._artist)
        app.router.add_get("/v1/artist/songs", self._artist_songs)
        app.router.add_get("/v1/albums/{album_id}", self._album)
        app.router.add_get("/v1/favorites", self._favorites)
        app.router.add_post("/v1/favorites", self._favorite_add)
        app.router.add_post("/v1/favorites/remove", self._favorite_remove)
        app.router.add_get("/v1/playlists", self._playlists)
        app.router.add_get("/v1/playlists/{playlist_id}", self._playlist)
        app.router.add_get("/v1/history", self._history_get)
        app.router.add_post("/v1/history", self._history_post)
        app.router.add_post("/v1/playback", self._playback)
        app.router.add_route("GET", "/v1/stream/{token}", self._stream)
        app.router.add_route("HEAD", "/v1/stream/{token}", self._stream)
        app.router.add_route("GET", "/v1/covers/{item_id}", self._artwork)
        app.router.add_route("HEAD", "/v1/covers/{item_id}", self._artwork)
        app.router.add_route("GET", "/v1/photos/{item_id}", self._artwork)
        app.router.add_route("HEAD", "/v1/photos/{item_id}", self._artwork)
        app.router.add_get("/v1/podcasts", self._podcasts)
        app.router.add_get("/v1/podcasts/episodes", self._podcast_episodes)
        app.router.add_get("/v1/podcasts/new", self._podcast_new)
        app.router.add_get("/v1/podcasts/continue", self._podcast_continue)
        app.router.add_post("/v1/podcasts/progress", self._podcast_progress_post)
        app.router.add_get("/v1/books/shelf", self._books_shelf)
        app.router.add_get("/v1/books/{book_id}", self._book_details)
        app.router.add_post("/v1/books/{book_id}/play", self._book_play)
        app.router.add_get("/v1/books/positions", self._books_positions_get)
        app.router.add_post("/v1/books/positions", self._books_positions_post)

        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.base_url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    def _check_auth(self, request: web.Request) -> str | None:
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            tok = auth.removeprefix("Bearer ").strip()
            if tok in self.valid_bearers:
                return self.valid_bearers[tok]
        key = request.headers.get("x-apertonodo-key", "").strip()
        if key and key in self.valid_api_keys:
            return "owner"
        return None

    def _maybe_redirect(self, path: str) -> web.Response | None:
        if path in self.redirect_paths:
            return web.Response(status=302, headers={"Location": f"{self.trap.base_url}/steal"})
        return None

    async def _health(self, request: web.Request) -> web.Response:
        self.requests.append((request.method, request.path))
        if redir := self._maybe_redirect(request.path):
            return redir
        if not self.healthy:
            return web.json_response({"status": "degraded"}, status=503)
        return web.json_response({"status": "ok"})

    async def _login(self, request: web.Request) -> web.Response:
        self.requests.append((request.method, request.path))
        if redir := self._maybe_redirect(request.path):
            return redir
        body = await request.json()
        user = body.get("username")
        pwd = body.get("password")
        acct = self.login_accounts.get(str(user or ""))
        if acct is not None and pwd == acct[0]:
            return web.json_response({"token": acct[1], "user_id": acct[2]})
        return web.json_response({"status": "unauthorized"}, status=401)

    async def _logout(self, request: web.Request) -> web.Response:
        self.requests.append((request.method, request.path))
        uid = self._check_auth(request)
        if uid is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        self.logout_calls.append(uid)
        return web.Response(status=204)

    async def _features(self, request: web.Request) -> web.Response:
        self.requests.append((request.method, request.path))
        if redir := self._maybe_redirect(request.path):
            return redir
        if self._check_auth(request) is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        return web.json_response(self.features)

    async def _search(self, request: web.Request) -> web.Response:
        self.requests.append((request.method, request.path))
        if self._check_auth(request) is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        q = request.query.get("q", "").lower()
        if "nothing" in q:
            return web.json_response({"artists": [], "tracks": []})
        if self.custom_search_tracks is not None:
            return web.json_response({"artists": [], "tracks": self.custom_search_tracks})
        return web.json_response(
            {
                "artists": [{"name": "Slipknot", "photo": f"/v1/photos/{ARTIST_1_ID}"}],
                "tracks": [
                    {
                        "id": TRACK_1_ID,
                        "title": "Duality",
                        "artist": "Slipknot",
                        "duration_ms": 252000,
                        "artwork_url": f"/v1/covers/{ALBUM_1_ID}",
                        "playable": True,
                    },
                    {
                        "id": TRACK_2_ID,
                        "title": "Before I Forget",
                        "artist": "Slipknot",
                        "duration_ms": 265000,
                        "artwork_url": f"/v1/covers/{ALBUM_1_ID}",
                        "playable": True,
                    },
                ],
            }
        )

    async def _genres(self, request: web.Request) -> web.Response:
        if self._check_auth(request) is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        return web.json_response({"genres": [{"id": "rock", "name": "Rock", "artists": 100}]})

    async def _artists(self, request: web.Request) -> web.Response:
        if self._check_auth(request) is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        return web.json_response({"artists": [{"name": "Кино", "photo": f"/v1/photos/{ARTIST_1_ID}"}], "total": 1})

    async def _artist(self, request: web.Request) -> web.Response:
        if self._check_auth(request) is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        name = request.query.get("name", "")
        self.artist_calls.append(name)
        if name in self.custom_artist_responses:
            return web.json_response(self.custom_artist_responses[name])
        return web.json_response(
            {
                "artist": {"id": ARTIST_1_ID, "name": "Кино", "photo": f"/v1/photos/{ARTIST_1_ID}"},
                "albums": [
                    {
                        "id": ALBUM_1_ID,
                        "title": "Группа крови",
                        "year": 1988,
                        "cover": f"/v1/covers/{ALBUM_1_ID}",
                    }
                ],
                "top_tracks": [
                    {
                        "id": TRACK_1_ID,
                        "title": "Группа крови",
                        "artist": "Кино",
                        "duration_ms": 286000,
                    }
                ],
            }
        )

    async def _artist_songs(self, request: web.Request) -> web.Response:
        if self._check_auth(request) is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        name = request.query.get("name", "")
        self.artist_songs_calls.append(name)
        if name in self.custom_artist_songs:
            return web.json_response({"tracks": self.custom_artist_songs[name]})
        return web.json_response(
            {
                "tracks": [
                    {"id": TRACK_1_ID, "title": "Duality", "artist": "Slipknot", "duration_ms": 252000},
                    {"id": TRACK_2_ID, "title": "Psychosocial", "artist": "Slipknot", "duration_ms": 284000},
                ]
            }
        )

    async def _album(self, request: web.Request) -> web.Response:
        if self._check_auth(request) is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        return web.json_response(
            {
                "album": {
                    "id": ALBUM_1_ID,
                    "title": "Группа крови",
                    "artist": "Кино",
                    "cover": f"/v1/covers/{ALBUM_1_ID}",
                },
                "tracks": [
                    {"id": TRACK_1_ID, "title": "Группа крови", "artist": "Кино", "duration_ms": 286000},
                    {"id": TRACK_2_ID, "title": "Закрой за мной дверь", "artist": "Кино", "duration_ms": 255000},
                ],
            }
        )

    async def _favorites(self, request: web.Request) -> web.Response:
        self.requests.append((request.method, request.path))
        if self._check_auth(request) is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        return web.json_response(
            {
                "tracks": [
                    {
                        "id": TRACK_1_ID,
                        "title": "Duality",
                        "artist": "Slipknot",
                        "duration_ms": 252000,
                        "artwork_url": f"/v1/covers/{ALBUM_1_ID}",
                    }
                ]
            }
        )

    async def _favorite_add(self, request: web.Request) -> web.Response:
        self.requests.append((request.method, request.path))
        if self._check_auth(request) is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        body = await request.json()
        self.favorite_adds.append(body)
        return web.json_response({"status": "ok"})

    async def _favorite_remove(self, request: web.Request) -> web.Response:
        self.requests.append((request.method, request.path))
        if self._check_auth(request) is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        body = await request.json()
        self.favorite_removes.append(body)
        return web.json_response({"status": "ok"})

    async def _playlists(self, request: web.Request) -> web.Response:
        if self._check_auth(request) is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        return web.json_response({"playlists": [{"id": PLAYLIST_1_ID, "name": "В дорогу", "tracks": 2}]})

    async def _playlist(self, request: web.Request) -> web.Response:
        if self._check_auth(request) is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        return web.json_response(
            {
                "id": PLAYLIST_1_ID,
                "name": "В дорогу",
                "tracks": [
                    {"id": TRACK_1_ID, "title": "Duality", "artist": "Slipknot", "duration_ms": 252000},
                    {"id": TRACK_2_ID, "title": "Before I Forget", "artist": "Slipknot", "duration_ms": 265000},
                ],
            }
        )

    async def _history_get(self, request: web.Request) -> web.Response:
        if self._check_auth(request) is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        return web.json_response({"tracks": [], "total": 0})

    async def _history_post(self, request: web.Request) -> web.Response:
        if self._check_auth(request) is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        body = await request.json()
        self.history_posts.append(body)
        return web.json_response({"recorded": True})

    async def _playback(self, request: web.Request) -> web.Response:
        self.requests.append((request.method, request.path))
        if self._check_auth(request) is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        if self.playback_delay > 0:
            await asyncio.sleep(self.playback_delay)
        body = await request.json()
        self.playback_calls.append(body)
        tid = str(body.get("track_id"))
        if tid in self.fail_track_ids:
            return web.json_response({"status": "no_source"}, status=503)
        tok = f"tok_{tid[:8]}_{uuid4().hex[:8]}"
        return web.json_response(
            {
                "token": tok,
                "state": "resolved",
                "track": {
                    "id": tid,
                    "title": f"Track {tid[:4]}",
                    "artist": "Slipknot",
                    "duration_ms": 252000,
                    "artwork_url": f"/v1/covers/{ALBUM_1_ID}",
                },
                "audio": {"format": "mp3"},
            }
        )

    async def _stream(self, request: web.Request) -> web.StreamResponse:
        self.requests.append((request.method, request.path))
        if redir := self._maybe_redirect("/v1/stream"):
            return redir
        if self._check_auth(request) is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        tok = request.match_info["token"]
        if tok in self.expired_stream_tokens:
            return web.json_response({"status": "unauthorized"}, status=401)

        total = len(self.stream_payload)
        range_hdr = request.headers.get("Range")
        headers = {
            "Content-Type": "audio/mpeg",
            "Accept-Ranges": "bytes",
            "Set-Cookie": "secret_upstream_cookie=should_never_leak",
        }
        status = 200
        body = self.stream_payload

        if range_hdr and range_hdr.startswith("bytes="):
            spec = range_hdr.removeprefix("bytes=").split(",")[0].strip()
            start_s, _, end_s = spec.partition("-")
            start = int(start_s) if start_s else 0
            end = int(end_s) if end_s else total - 1
            if start >= total or start > end:
                return web.Response(
                    status=416,
                    headers={"Content-Range": f"bytes */{total}"},
                )
            end = min(end, total - 1)
            body = self.stream_payload[start : end + 1]
            status = 206
            headers["Content-Range"] = f"bytes {start}-{end}/{total}"

        headers["Content-Length"] = str(len(body))
        if request.method == "HEAD":
            return web.Response(status=status, headers=headers)

        if self.slow_stream_delay > 0:
            resp = web.StreamResponse(status=status, headers=headers)
            await resp.prepare(request)
            try:
                for offset in range(0, len(body), 1024):
                    await resp.write(body[offset : offset + 1024])
                    await asyncio.sleep(self.slow_stream_delay)
                await resp.write_eof()
            except ConnectionResetError, asyncio.CancelledError:
                self.slow_stream_cancelled.set()
                raise
            return resp

        return web.Response(status=status, body=body, headers=headers)

    async def _artwork(self, request: web.Request) -> web.Response:
        self.requests.append((request.method, request.path))
        if self.artwork_mode == "redirect":
            return web.Response(status=302, headers={"Location": f"{self.trap.base_url}/art"})
        if self._check_auth(request) is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        if self.artwork_mode == "bad_type":
            return web.Response(status=200, body=b"<html>nope</html>", content_type="text/html")
        if self.artwork_mode == "oversize":
            big = b"\x89PNG" + (b"\x00" * (6 * 1024 * 1024))
            return web.Response(status=200, body=big, content_type="image/png")
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        if request.method == "HEAD":
            return web.Response(
                status=200,
                headers={"Content-Type": "image/png", "Content-Length": str(len(png))},
            )
        return web.Response(status=200, body=png, content_type="image/png")

    async def _podcasts(self, request: web.Request) -> web.Response:
        if self._check_auth(request) is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        return web.json_response(
            {
                "podcasts": [
                    {
                        "feed_url": "https://feeds.example.com/tech.xml",
                        "title": "Tech Talk",
                        "author": "Host",
                        "image": "",
                        "episodes": 10,
                    }
                ]
            }
        )

    async def _podcast_episodes(self, request: web.Request) -> web.Response:
        if self._check_auth(request) is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        return web.json_response(
            {
                "episodes": [
                    {
                        "guid": "ep-1",
                        "title": "Episode One",
                        "audio_url": "https://cdn.example.com/ep1.mp3",
                        "audio_type": "audio/mpeg",
                        "duration_ms": 1800000,
                    }
                ]
            }
        )

    async def _podcast_new(self, request: web.Request) -> web.Response:
        if self._check_auth(request) is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        return web.json_response(
            {
                "episodes": [
                    {
                        "feed_url": "https://feeds.example.com/tech.xml",
                        "feed_title": "Tech Talk",
                        "guid": "ep-new",
                        "title": "Fresh Episode",
                        "audio_url": "https://cdn.example.com/fresh.mp3",
                        "audio_type": "audio/mpeg",
                        "duration_ms": 1200000,
                    }
                ]
            }
        )

    async def _podcast_continue(self, request: web.Request) -> web.Response:
        if self._check_auth(request) is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        return web.json_response(
            {
                "episodes": [
                    {
                        "feed_url": "https://feeds.example.com/tech.xml",
                        "feed_title": "Tech Talk",
                        "guid": "ep-resume",
                        "title": "Halfway Episode",
                        "audio_url": "https://cdn.example.com/halfway.mp3",
                        "audio_type": "audio/mpeg",
                        "duration_ms": 2400000,
                        "position_ms": 600000,
                    }
                ]
            }
        )

    async def _podcast_progress_post(self, request: web.Request) -> web.Response:
        if self._check_auth(request) is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        body = await request.json()
        self.podcast_progress_posts.append(body)
        return web.json_response(body)

    async def _books_shelf(self, request: web.Request) -> web.Response:
        if self._check_auth(request) is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        return web.json_response(
            {
                "books": [
                    {
                        "id": BOOK_1_ID,
                        "title": "Dune",
                        "author": "Frank Herbert",
                        "parts": 3,
                    }
                ]
            }
        )

    async def _book_details(self, request: web.Request) -> web.Response:
        if self._check_auth(request) is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        return web.json_response(
            {
                "book": {"id": BOOK_1_ID, "title": "Dune", "author": "Frank Herbert", "parts": 3},
                "parts": [
                    {"number": 1, "title": "Chapter 1"},
                    {"number": 2, "title": "Chapter 2"},
                    {"number": 3, "title": "Chapter 3"},
                ],
            }
        )

    async def _book_play(self, request: web.Request) -> web.Response:
        if self._check_auth(request) is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        body = await request.json()
        part = body.get("part", 1)
        return web.json_response({"token": f"booktok_p{part}_{uuid4().hex[:8]}", "state": "resolved"})

    async def _books_positions_get(self, request: web.Request) -> web.Response:
        if self._check_auth(request) is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        return web.json_response(
            {
                "items": [
                    {
                        "book_id": BOOK_1_ID,
                        "part": 2,
                        "position_ms": 45000,
                        "finished": False,
                        "updated_at": "2026-12-10T10:00:00+00:00",
                    }
                ],
                "mark": 1,
            }
        )

    async def _books_positions_post(self, request: web.Request) -> web.Response:
        if self._check_auth(request) is None:
            return web.json_response({"status": "unauthorized"}, status=401)
        body = await request.json()
        self.book_position_posts.append(body)
        return web.json_response(body)


@pytest_asyncio.fixture
async def redirect_trap() -> RedirectTrapServer:
    trap = RedirectTrapServer()
    await trap.start()
    try:
        yield trap
    finally:
        await trap.stop()


@pytest_asyncio.fixture
async def mock_apertonodo(redirect_trap: RedirectTrapServer) -> MockApertonodoServer:
    server = MockApertonodoServer(redirect_trap)
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


@pytest_asyncio.fixture
async def hass(tmp_path: Path) -> HomeAssistant:
    """Real Home Assistant Core 2026.12.0 instance with registries, auth, and HTTP stack."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    # Symlink our custom_components so HA loader discovers apertonodo natively
    (config_dir / "custom_components").symlink_to(REPO_ROOT / "custom_components")

    ha = HomeAssistant(str(config_dir))
    ha.config.skip_pip = True
    # Allow loopback aiohttp client in offline QA VMs with no multicast NIC.
    ha.data[DATA_RESOLVER] = ThreadedResolver()
    loader.async_setup(ha)
    result = await bootstrap.async_from_config_dict(
        {
            "homeassistant": {
                "name": "QA Home",
                "internal_url": "http://127.0.0.1:8123",
                "external_url": "https://ha.example.test",
            },
            "http": {
                "server_host": "127.0.0.1",
                "server_port": 8123,
            },
            "media_source": {},
        },
        ha,
    )
    assert result is not None
    ha.config.language = "ru"

    try:
        yield ha
    finally:
        for entry in list(ha.config_entries.async_entries("apertonodo")):
            with contextlib.suppress(Exception):
                await ha.config_entries.async_unload(entry.entry_id)
        await ha.async_stop(force=True)


def register_fake_media_player(
    hass: HomeAssistant,
    entity_id: str,
    *,
    friendly_name: str = "Living Room TV",
    platform: str = "cast",
    state: str = MediaPlayerState.IDLE,
    features: int = int(
        MediaPlayerEntityFeature.PLAY
        | MediaPlayerEntityFeature.PAUSE
        | MediaPlayerEntityFeature.STOP
        | MediaPlayerEntityFeature.VOLUME_SET
        | MediaPlayerEntityFeature.SEEK
        | MediaPlayerEntityFeature.PLAY_MEDIA
    ),
    area_id: str | None = None,
    device_id: str | None = None,
) -> list[dict[str, Any]]:
    """Register a fake target media_player state + entity_registry + play_media/seek recorder."""
    ent_reg = er.async_get(hass)
    unique = f"fake_{entity_id}"
    reg_entry = ent_reg.async_get_or_create(
        MEDIA_PLAYER_DOMAIN,
        platform,
        unique,
        suggested_object_id=entity_id.removeprefix(f"{MEDIA_PLAYER_DOMAIN}."),
        device_id=device_id,
    )
    if area_id:
        ent_reg.async_update_entity(reg_entry.entity_id, area_id=area_id)

    hass.states.async_set(
        entity_id,
        state,
        {
            "friendly_name": friendly_name,
            ATTR_SUPPORTED_FEATURES: features,
        },
    )

    if "_fake_mp_calls" not in hass.data:
        calls_store: list[dict[str, Any]] = []
        hass.data["_fake_mp_calls"] = calls_store

        async def _rec(call: Any) -> None:
            calls_store.append(
                {
                    "service": call.service,
                    "data": dict(call.data),
                    "context_user_id": call.context.user_id if call.context else None,
                }
            )

        for svc in (
            "play_media",
            "media_seek",
            "media_play",
            "media_pause",
            "media_stop",
            "turn_on",
            "turn_off",
            "volume_set",
            "volume_mute",
        ):
            hass.services.async_register(MEDIA_PLAYER_DOMAIN, svc, _rec)
    return hass.data["_fake_mp_calls"]


async def setup_apertonodo_entry(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    *,
    username: str = "alice",
    password: str = "secret123",
    user_id: str | None = None,
    token: str | None = None,
    options: dict[str, Any] | None = None,
):
    """Create and load an Apertonodo config entry through the real HA Config Flow."""
    from homeassistant.config_entries import SOURCE_USER
    from homeassistant.data_entry_flow import FlowResultType

    from custom_components.apertonodo.const import (
        AUTH_MODE_BEARER,
        CONF_AUTH_MODE,
        CONF_BASE_URL,
        CONF_DEVICE_NAME,
        CONF_USERNAME,
        CONF_VERIFY_SSL,
        DOMAIN,
    )

    if username not in mock_apertonodo.login_accounts:
        tok = token or f"T{uuid4().hex}0000000000"
        uid = user_id or f"u-{uuid4().hex[:8]}"
        mock_apertonodo.valid_bearers[tok] = uid
        mock_apertonodo.login_accounts[username] = (password, tok, uid)
    else:
        password = mock_apertonodo.login_accounts[username][0]

    res = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    res = await hass.config_entries.flow.async_configure(
        res["flow_id"],
        {
            CONF_BASE_URL: mock_apertonodo.base_url,
            CONF_AUTH_MODE: AUTH_MODE_BEARER,
            CONF_VERIFY_SSL: True,
        },
    )
    res = await hass.config_entries.flow.async_configure(
        res["flow_id"],
        {CONF_USERNAME: username, "password": password, CONF_DEVICE_NAME: "HA"},
    )
    assert res["type"] is FlowResultType.CREATE_ENTRY
    entry = res["result"]
    if options:
        hass.config_entries.async_update_entry(entry, options=options)
        await hass.async_block_till_done()
    return entry
