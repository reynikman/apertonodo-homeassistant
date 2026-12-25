"""Async HTTP client for Apertonodo /v1/* API."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlsplit
from uuid import UUID

import aiohttp

from .const import (
    ALLOWED_ARTWORK_CONTENT_TYPES,
    API_KEY_HEADER,
    API_TIMEOUT,
    AUTH_MODE_API_KEY,
    AUTH_MODE_BEARER,
    MAX_ARTWORK_BYTES,
    PLAYBACK_TIMEOUT,
    SAFE_ARTWORK_KINDS,
    STREAM_CONNECT_TIMEOUT,
    STREAM_READ_TIMEOUT,
    STREAM_TOKEN_RE,
)


class ApertonodoError(Exception):
    """Base error for Apertonodo API client."""


class ApertonodoConnectionError(ApertonodoError):
    """Network or transport failure contacting Apertonodo."""


class ApertonodoAuthError(ApertonodoError):
    """Authentication or authorization rejected (401/403)."""


class ApertonodoNotFoundError(ApertonodoError):
    """Requested resource does not exist (404)."""


class ApertonodoUnavailableError(ApertonodoError):
    """Temporary server/source unavailability (409/429/503)."""


class ApertonodoRedirectError(ApertonodoError):
    """Upstream returned an unexpected HTTP redirect (blocked to protect credentials)."""


def normalize_base_url(raw: str) -> str:
    """Validate and normalize a server origin URL (http/https only, no userinfo/query/fragment)."""
    value = raw.strip()
    if not value:
        raise ValueError("Server URL must not be empty")
    parsed = urlsplit(value)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Server URL must use http:// or https://")
    if not parsed.hostname:
        raise ValueError("Server URL must include a hostname")
    if parsed.username or parsed.password:
        raise ValueError("Server URL must not contain embedded credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("Server URL must not contain query parameters or fragments")
    path = parsed.path.rstrip("/")
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme.lower()}://{host}{port}{path}"


def validate_uuid(raw: str) -> str:
    """Validate canonical UUID string and return normalized lowercase form."""
    try:
        return str(UUID(str(raw).strip()))
    except (ValueError, AttributeError, TypeError) as err:
        raise ValueError(f"Invalid UUID: {raw!r}") from err


def validate_stream_token(raw: str) -> str:
    """Validate Apertonodo stream token before embedding in upstream URL path."""
    token = str(raw).strip()
    if not STREAM_TOKEN_RE.match(token):
        raise ValueError("Invalid stream token format")
    return token


def _ssl_param(verify_ssl: bool) -> bool | None:
    return None if verify_ssl else False


class ApertonodoApiClient:
    """Async client wrapping Apertonodo REST API without owning the aiohttp session."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        base_url: str,
        auth_mode: str,
        credential: str,
        *,
        verify_ssl: bool = True,
    ) -> None:
        self._session = session
        self._base_url = normalize_base_url(base_url)
        if auth_mode not in (AUTH_MODE_BEARER, AUTH_MODE_API_KEY):
            raise ValueError(f"Unsupported auth_mode: {auth_mode!r}")
        self._auth_mode = auth_mode
        self._credential = credential.strip()
        self._verify_ssl = verify_ssl

    @property
    def base_url(self) -> str:
        """Normalized base URL."""
        return self._base_url

    @property
    def auth_mode(self) -> str:
        """Authentication mode."""
        return self._auth_mode

    def _auth_headers(self) -> dict[str, str]:
        if self._auth_mode == AUTH_MODE_BEARER:
            return {"Authorization": f"Bearer {self._credential}"}
        return {API_KEY_HEADER: self._credential}

    def _url(self, path: str) -> str:
        if not path.startswith("/"):
            raise ValueError("API path must start with '/'")
        return f"{self._base_url}{path}"

    @staticmethod
    async def login(
        session: aiohttp.ClientSession,
        base_url: str,
        username: str,
        password: str,
        device_name: str,
        *,
        verify_ssl: bool = True,
    ) -> dict[str, str]:
        """Authenticate with username/password and return revocable device token + user_id."""
        origin = normalize_base_url(base_url)
        url = f"{origin}/v1/auth/login"
        timeout = aiohttp.ClientTimeout(total=API_TIMEOUT)
        try:
            async with session.post(
                url,
                json={
                    "username": username,
                    "password": password,
                    "device_name": device_name,
                },
                allow_redirects=False,
                ssl=_ssl_param(verify_ssl),
                timeout=timeout,
            ) as resp:
                if 300 <= resp.status < 400:
                    raise ApertonodoRedirectError("Unexpected redirect during login")
                if resp.status in (401, 403):
                    raise ApertonodoAuthError("Invalid username or password")
                if resp.status == 429:
                    raise ApertonodoUnavailableError("Too many login attempts")
                if resp.status >= 500:
                    raise ApertonodoUnavailableError(f"Server unavailable ({resp.status})")
                if resp.status != 200:
                    raise ApertonodoError(f"Login failed with status {resp.status}")
                data = await resp.json()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise ApertonodoConnectionError(f"Cannot reach Apertonodo: {type(err).__name__}") from err

        if not isinstance(data, dict) or not data.get("token") or not data.get("user_id"):
            raise ApertonodoError("Unexpected login response payload")
        return {"token": str(data["token"]), "user_id": str(data["user_id"])}

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
        authenticated: bool = True,
        timeout_s: float = API_TIMEOUT,
    ) -> Any:
        headers: dict[str, str] = {"Accept": "application/json"}
        if authenticated:
            headers.update(self._auth_headers())
        timeout = aiohttp.ClientTimeout(total=timeout_s)
        try:
            async with self._session.request(
                method,
                self._url(path),
                params=params,
                json=json_body,
                headers=headers,
                allow_redirects=False,
                ssl=_ssl_param(self._verify_ssl),
                timeout=timeout,
            ) as resp:
                if 300 <= resp.status < 400:
                    raise ApertonodoRedirectError(f"Blocked redirect ({resp.status}) on {path}")
                if resp.status in (401, 403):
                    raise ApertonodoAuthError(f"Unauthorized ({resp.status})")
                if resp.status == 404:
                    raise ApertonodoNotFoundError(f"Not found: {path}")
                if resp.status in (409, 429, 502, 503, 504):
                    raise ApertonodoUnavailableError(f"Unavailable ({resp.status})")
                if resp.status >= 400:
                    raise ApertonodoError(f"HTTP {resp.status} on {path}")
                if resp.status == 204:
                    return None
                return await resp.json()
        except ApertonodoError:
            raise
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise ApertonodoConnectionError(f"Request error: {type(err).__name__}") from err

    async def health(self) -> dict[str, Any]:
        """Check server health (unauthenticated)."""
        data = await self._request_json("GET", "/v1/health", authenticated=False)
        return data if isinstance(data, dict) else {}

    async def features(self) -> dict[str, bool]:
        """Return enabled server features (books, podcasts)."""
        data = await self._request_json("GET", "/v1/features")
        if not isinstance(data, dict):
            return {"books": False, "podcasts": False}
        return {
            "books": bool(data.get("books", False)),
            "podcasts": bool(data.get("podcasts", False)),
        }

    async def verify_auth(self) -> dict[str, bool]:
        """Verify stored credentials against a protected endpoint."""
        return await self.features()

    async def logout(self) -> None:
        """Best-effort revoke own device token (only valid for bearer mode)."""
        if self._auth_mode != AUTH_MODE_BEARER:
            return
        try:
            await self._request_json("POST", "/v1/auth/logout")
        except ApertonodoError:
            return

    async def search(self, query: str, *, limit: int = 20) -> dict[str, Any]:
        """Search artists and tracks across the Apertonodo catalog."""
        data = await self._request_json(
            "GET",
            "/v1/search",
            params={"q": query, "limit": str(limit)},
        )
        return data if isinstance(data, dict) else {"artists": [], "tracks": []}

    async def genres(self) -> list[dict[str, Any]]:
        """List available catalog genres."""
        data = await self._request_json("GET", "/v1/genres")
        if isinstance(data, dict) and isinstance(data.get("genres"), list):
            return data["genres"]
        return []

    async def artists(
        self,
        *,
        genre: str | None = None,
        letter: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """List artists filtered by genre/letter."""
        params: dict[str, str] = {"limit": str(limit), "offset": str(offset)}
        if genre:
            params["genre"] = genre
        if letter:
            params["letter"] = letter
        data = await self._request_json("GET", "/v1/artists", params=params)
        return data if isinstance(data, dict) else {"artists": [], "total": 0}

    async def artist(
        self,
        *,
        name: str | None = None,
        artist_id: str | None = None,
    ) -> dict[str, Any]:
        """Fetch artist details, albums, and top tracks."""
        params: dict[str, str] = {}
        if artist_id:
            params["id"] = validate_uuid(artist_id)
        elif name:
            params["name"] = name
        else:
            raise ValueError("Either name or artist_id must be provided")
        data = await self._request_json("GET", "/v1/artist", params=params)
        return data if isinstance(data, dict) else {}

    async def artist_songs(
        self,
        *,
        name: str | None = None,
        artist_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Fetch artist's top tracks."""
        params: dict[str, str] = {"limit": str(limit)}
        if artist_id:
            params["id"] = validate_uuid(artist_id)
        elif name:
            params["name"] = name
        else:
            raise ValueError("Either name or artist_id must be provided")
        data = await self._request_json("GET", "/v1/artist/songs", params=params)
        if isinstance(data, dict) and isinstance(data.get("tracks"), list):
            return data["tracks"]
        return []

    async def album(self, album_id: str) -> dict[str, Any]:
        """Fetch album metadata and tracklist."""
        uid = validate_uuid(album_id)
        data = await self._request_json("GET", f"/v1/albums/{uid}")
        return data if isinstance(data, dict) else {}

    async def favorites(self) -> list[dict[str, Any]]:
        """Fetch user's favorite tracks."""
        data = await self._request_json("GET", "/v1/favorites")
        if isinstance(data, dict) and isinstance(data.get("tracks"), list):
            return data["tracks"]
        return []

    async def add_favorite(
        self,
        track_id: str,
        *,
        artwork_url: str | None = None,
    ) -> dict[str, Any]:
        """Add a track to the user's Favorites (idempotent on server)."""
        payload: dict[str, Any] = {"track_id": validate_uuid(track_id)}
        if artwork_url and artwork_url.startswith("/v1/covers/"):
            payload["artwork_url"] = artwork_url
        data = await self._request_json("POST", "/v1/favorites", json_body=payload)
        return data if isinstance(data, dict) else {}

    async def remove_favorite(self, track_id: str) -> dict[str, Any]:
        """Remove a track from the user's Favorites (idempotent on server)."""
        payload: dict[str, Any] = {"track_id": validate_uuid(track_id)}
        data = await self._request_json("POST", "/v1/favorites/remove", json_body=payload)
        return data if isinstance(data, dict) else {}

    async def playlists(self) -> list[dict[str, Any]]:
        """Fetch user's playlists."""
        data = await self._request_json("GET", "/v1/playlists")
        if isinstance(data, dict) and isinstance(data.get("playlists"), list):
            return data["playlists"]
        return []

    async def playlist(self, playlist_id: str) -> dict[str, Any]:
        """Fetch a single playlist with its tracks."""
        uid = validate_uuid(playlist_id)
        data = await self._request_json("GET", f"/v1/playlists/{uid}")
        return data if isinstance(data, dict) else {}

    async def history(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """Fetch recent listening history."""
        data = await self._request_json("GET", "/v1/history", params={"limit": str(limit)})
        if isinstance(data, dict) and isinstance(data.get("tracks"), list):
            return data["tracks"]
        return []

    async def record_history(
        self,
        track_id: str,
        listened_ms: int,
        *,
        artwork_url: str | None = None,
        listen_id: str | None = None,
        started_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Record a listening event on the server."""
        payload: dict[str, Any] = {
            "track_id": validate_uuid(track_id),
            "listened_ms": max(0, int(listened_ms)),
        }
        if artwork_url and artwork_url.startswith("/v1/covers/"):
            payload["artwork_url"] = artwork_url
        if listen_id:
            payload["listen_id"] = validate_uuid(listen_id)
        if started_at is not None:
            payload["started_at"] = started_at.astimezone(UTC).isoformat()
        data = await self._request_json("POST", "/v1/history", json_body=payload)
        return data if isinstance(data, dict) else {}

    async def playback(
        self,
        track_id: str,
        *,
        prepare: bool = False,
        prefer: str | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Resolve a track into a playable stream token."""
        payload: dict[str, Any] = {
            "track_id": validate_uuid(track_id),
            "prepare": bool(prepare),
        }
        if prefer in ("lossless", "opus"):
            payload["prefer"] = prefer
        data = await self._request_json(
            "POST",
            "/v1/playback",
            json_body=payload,
            timeout_s=PLAYBACK_TIMEOUT if timeout_s is None else timeout_s,
        )
        if not isinstance(data, dict) or not data.get("token"):
            raise ApertonodoUnavailableError("Playback response missing token")
        validate_stream_token(str(data["token"]))
        return data

    # --- Podcasts ---

    async def podcasts(self) -> list[dict[str, Any]]:
        """List subscribed podcasts."""
        data = await self._request_json("GET", "/v1/podcasts")
        if isinstance(data, dict) and isinstance(data.get("podcasts"), list):
            return data["podcasts"]
        return []

    async def podcast_episodes(
        self,
        feed_url: str,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """List episodes for a subscribed podcast feed."""
        data = await self._request_json(
            "GET",
            "/v1/podcasts/episodes",
            params={"feed_url": feed_url, "limit": str(limit), "offset": str(offset)},
        )
        if isinstance(data, dict) and isinstance(data.get("episodes"), list):
            return data["episodes"]
        return []

    async def podcast_new(self, *, limit: int = 30) -> list[dict[str, Any]]:
        """List recent episodes across all subscribed podcasts."""
        data = await self._request_json(
            "GET",
            "/v1/podcasts/new",
            params={"limit": str(limit)},
        )
        if isinstance(data, dict) and isinstance(data.get("episodes"), list):
            return data["episodes"]
        return []

    async def podcast_continue(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """List started and unfinished podcast episodes."""
        data = await self._request_json(
            "GET",
            "/v1/podcasts/continue",
            params={"limit": str(limit)},
        )
        if isinstance(data, dict) and isinstance(data.get("episodes"), list):
            return data["episodes"]
        return []

    async def update_podcast_progress(
        self,
        feed_url: str,
        guid: str,
        position_ms: int,
        done: bool,
        *,
        updated_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Persist podcast episode playback progress."""
        ts = (updated_at or datetime.now(UTC)).astimezone(UTC).isoformat()
        payload = {
            "items": [
                {
                    "feed_url": feed_url,
                    "guid": guid,
                    "position_ms": max(0, int(position_ms)),
                    "done": bool(done),
                    "updated_at": ts,
                }
            ]
        }
        data = await self._request_json("POST", "/v1/podcasts/progress", json_body=payload)
        return data if isinstance(data, dict) else {}

    # --- Audiobooks ---

    async def books_shelf(self) -> list[dict[str, Any]]:
        """List audiobooks on the user's shelf."""
        data = await self._request_json("GET", "/v1/books/shelf")
        if isinstance(data, dict) and isinstance(data.get("books"), list):
            return data["books"]
        return []

    async def book_details(self, book_id: str) -> dict[str, Any]:
        """Fetch audiobook details and chapters."""
        uid = validate_uuid(book_id)
        data = await self._request_json("GET", f"/v1/books/{uid}")
        return data if isinstance(data, dict) else {}

    async def book_play(self, book_id: str, part: int) -> dict[str, Any]:
        """Resolve an audiobook chapter into a stream token."""
        uid = validate_uuid(book_id)
        if not isinstance(part, int) or part < 1:
            raise ValueError("Book part must be a positive integer")
        data = await self._request_json(
            "POST",
            f"/v1/books/{uid}/play",
            json_body={"part": part},
            timeout_s=PLAYBACK_TIMEOUT,
        )
        if not isinstance(data, dict) or not data.get("token"):
            raise ApertonodoUnavailableError("Book playback response missing token")
        validate_stream_token(str(data["token"]))
        return data

    async def books_positions(self, *, after: int = 0, limit: int = 500) -> list[dict[str, Any]]:
        """Fetch saved audiobook positions."""
        data = await self._request_json(
            "GET",
            "/v1/books/positions",
            params={"after": str(after), "limit": str(limit)},
        )
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            return data["items"]
        return []

    async def update_book_position(
        self,
        book_id: str,
        part: int,
        position_ms: int,
        finished: bool,
        *,
        updated_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Persist audiobook playback position."""
        ts = (updated_at or datetime.now(UTC)).astimezone(UTC).isoformat()
        payload = {
            "items": [
                {
                    "book_id": validate_uuid(book_id),
                    "part": int(part),
                    "position_ms": max(0, int(position_ms)),
                    "finished": bool(finished),
                    "updated_at": ts,
                }
            ]
        }
        data = await self._request_json("POST", "/v1/books/positions", json_body=payload)
        return data if isinstance(data, dict) else {}

    # --- Streaming & Artwork (for HA proxy views) ---

    async def open_stream(
        self,
        stream_token: str,
        *,
        method: str = "GET",
        range_header: str | None = None,
    ) -> aiohttp.ClientResponse:
        """Open a raw upstream audio stream response (caller must close it)."""
        token = validate_stream_token(stream_token)
        if method not in ("GET", "HEAD"):
            raise ValueError(f"Unsupported stream method: {method}")
        headers = {
            **self._auth_headers(),
            "Accept-Encoding": "identity",
        }
        if range_header:
            headers["Range"] = range_header
        timeout = aiohttp.ClientTimeout(
            total=None,
            sock_connect=STREAM_CONNECT_TIMEOUT,
            sock_read=STREAM_READ_TIMEOUT,
        )
        url = self._url(f"/v1/stream/{quote(token, safe='')}")
        try:
            resp = await self._session.request(
                method,
                url,
                headers=headers,
                allow_redirects=False,
                auto_decompress=False,
                ssl=_ssl_param(self._verify_ssl),
                timeout=timeout,
            )
        except (aiohttp.ClientError, TimeoutError) as err:
            raise ApertonodoConnectionError(f"Stream connect failed: {type(err).__name__}") from err

        if 300 <= resp.status < 400:
            resp.close()
            raise ApertonodoRedirectError("Blocked upstream redirect on stream")
        return resp

    async def fetch_artwork(
        self,
        kind: str,
        item_id: str,
        *,
        method: str = "GET",
    ) -> tuple[int, str, bytes, int | None]:
        """Fetch cover/photo bytes with strict size limit, content-type check, and no redirects."""
        if kind not in SAFE_ARTWORK_KINDS:
            raise ValueError(f"Invalid artwork kind: {kind!r}")
        uid = validate_uuid(item_id)
        segment = "covers" if kind == "cover" else "photos"
        url = self._url(f"/v1/{segment}/{uid}")
        headers = {
            **self._auth_headers(),
            "Accept-Encoding": "identity",
        }
        timeout = aiohttp.ClientTimeout(total=API_TIMEOUT)
        try:
            async with self._session.request(
                method,
                url,
                headers=headers,
                allow_redirects=False,
                ssl=_ssl_param(self._verify_ssl),
                timeout=timeout,
            ) as resp:
                if 300 <= resp.status < 400:
                    raise ApertonodoRedirectError("Blocked upstream redirect on artwork")
                if resp.status in (401, 403):
                    raise ApertonodoAuthError(f"Artwork unauthorized ({resp.status})")
                if resp.status == 404:
                    raise ApertonodoNotFoundError("Artwork not found")
                if resp.status != 200:
                    raise ApertonodoUnavailableError(f"Artwork error ({resp.status})")

                raw_ct = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if raw_ct not in ALLOWED_ARTWORK_CONTENT_TYPES:
                    raise ApertonodoUnavailableError(f"Disallowed artwork content-type: {raw_ct}")

                content_length: int | None = None
                cl_header = resp.headers.get("Content-Length")
                if cl_header is not None:
                    try:
                        parsed_cl = int(cl_header)
                        if parsed_cl > MAX_ARTWORK_BYTES:
                            raise ApertonodoUnavailableError("Artwork exceeds maximum size")
                        if parsed_cl >= 0:
                            content_length = parsed_cl
                    except ValueError:
                        pass

                if method == "HEAD":
                    return resp.status, raw_ct, b"", content_length

                buf = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    buf.extend(chunk)
                    if len(buf) > MAX_ARTWORK_BYTES:
                        raise ApertonodoUnavailableError("Artwork exceeds maximum size")
                return resp.status, raw_ct, bytes(buf), len(buf)
        except ApertonodoError:
            raise
        except (aiohttp.ClientError, TimeoutError) as err:
            raise ApertonodoConnectionError(f"Artwork error: {type(err).__name__}") from err
