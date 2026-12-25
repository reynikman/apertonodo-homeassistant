"""Secure streaming and artwork proxy views for Home Assistant."""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

import aiohttp
from aiohttp import web
from homeassistant.components.http import KEY_HASS_USER, HomeAssistantView
from homeassistant.components.http.auth import (
    KEY_HASS_REFRESH_TOKEN_ID,
    SIGN_QUERY_PARAM,
    async_sign_path,
)
from homeassistant.components.http.auth import STORAGE_KEY as HTTP_AUTH_STORAGE_KEY
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.network import NoURLAvailableError, get_url

from .acl import is_user_allowed
from .api import (
    ApertonodoAuthError,
    ApertonodoConnectionError,
    ApertonodoNotFoundError,
    ApertonodoRedirectError,
    ApertonodoUnavailableError,
    normalize_base_url,
    validate_stream_token,
    validate_uuid,
)
from .const import (
    ARTWORK_GRANT_TTL,
    CONF_PROXY_BASE_URL,
    DEFAULT_STREAM_GRANT_TTL,
    GRANT_ID_RE,
    MAX_CONCURRENT_STREAMS,
    MAX_GRANTS_PER_ENTRY,
    MAX_STREAM_GRANT_TTL,
    PROXY_ARTWORK_PATH_PREFIX,
    PROXY_STREAM_PATH_PREFIX,
    SAFE_ARTWORK_KINDS,
    STREAM_CHUNK_READ_TIMEOUT,
    STREAM_CHUNK_SIZE,
    STREAM_FIRST_BYTE_TIMEOUT,
    STREAM_MIN_BPS_LOSSLESS,
    STREAM_MIN_BPS_LOSSY,
    STREAM_MIN_BPS_OPUS,
    STREAM_STALL_WINDOW_S,
)

if TYPE_CHECKING:
    from . import ApertonodoRuntimeData

_LOGGER = logging.getLogger(__name__)

_SAFE_PASSTHROUGH_HEADERS = (
    "Content-Type",
    "Content-Length",
    "Accept-Ranges",
    "Content-Range",
    "ETag",
    "Last-Modified",
)

_LOSSLESS_MIME_TYPES = frozenset(
    {
        "audio/flac",
        "audio/x-flac",
        "audio/wav",
        "audio/x-wav",
        "audio/l16",
        "audio/aiff",
        "audio/x-aiff",
    }
)
_OPUS_MIME_TYPES = frozenset({"audio/opus", "audio/ogg", "application/ogg"})


def _min_bps_for_content_type(content_type: str) -> int:
    """Return minimum healthy upstream byte rate for a stream Content-Type."""
    if content_type in _LOSSLESS_MIME_TYPES:
        return STREAM_MIN_BPS_LOSSLESS
    if content_type in _OPUS_MIME_TYPES:
        return STREAM_MIN_BPS_OPUS
    return STREAM_MIN_BPS_LOSSY


def _is_probe_range(range_header: str | None) -> bool:
    """Return True for tiny closed byte-range probes (e.g. bytes=0-0, bytes=0-1023)."""
    if not range_header:
        return False
    raw = range_header.strip().lower()
    if not raw.startswith("bytes="):
        return False
    spec = raw.removeprefix("bytes=").split(",", 1)[0].strip()
    if "-" not in spec:
        return False
    start_s, end_s = spec.split("-", 1)
    if not start_s.isdigit() or not end_s.isdigit():
        return False
    start_b, end_b = int(start_s), int(end_s)
    return end_b >= start_b and (end_b - start_b + 1) < STREAM_CHUNK_SIZE


@dataclass
class ProxyGrant:
    """Opaque local handle binding an external proxy path to an upstream resource and runtime instance."""

    grant_id: str
    entry_id: str
    runtime_id: str
    kind: str  # "stream" | "cover" | "photo"
    upstream_id: str  # stream_token for "stream", UUID for "cover"/"photo"
    expires_at: float  # time.monotonic() deadline
    mime_hint: str = "audio/mpeg"
    revoked: bool = False
    failed_reason: str | None = None
    terminal_stalled: bool = False
    bytes_sent: int = 0
    eof_mono: float | None = None


class ProxyGrantStore:
    """In-memory registry of opaque proxy grants with atomic per-entry blocking and revocation."""

    def __init__(self) -> None:
        self._grants: dict[str, ProxyGrant] = {}
        self._artwork_index: dict[tuple[str, str, str, str], str] = {}
        self._blocked_entries: set[str] = set()
        self._semaphore = asyncio.Semaphore(MAX_CONCURRENT_STREAMS)

    @property
    def semaphore(self) -> asyncio.Semaphore:
        """Concurrency limiter shared across active audio streams."""
        return self._semaphore

    def block_entry(self, entry_id: str) -> None:
        """Prevent new grants from being issued for entry_id during unload/reload."""
        self._blocked_entries.add(entry_id)

    def unblock_entry(self, entry_id: str) -> None:
        """Allow grant issuance for a freshly loaded entry_id."""
        self._blocked_entries.discard(entry_id)

    def _purge_expired(self, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        expired = [gid for gid, g in self._grants.items() if g.revoked or g.expires_at <= ts]
        for gid in expired:
            grant = self._grants.pop(gid, None)
            if grant and grant.kind in SAFE_ARTWORK_KINDS:
                self._artwork_index.pop((grant.entry_id, grant.runtime_id, grant.kind, grant.upstream_id), None)

    def _enforce_entry_cap(self, entry_id: str) -> None:
        entry_grants = [g for g in self._grants.values() if g.entry_id == entry_id]
        if len(entry_grants) < MAX_GRANTS_PER_ENTRY:
            return
        entry_grants.sort(key=lambda g: g.expires_at)
        for old in entry_grants[: len(entry_grants) - MAX_GRANTS_PER_ENTRY + 1]:
            old.revoked = True
            self._grants.pop(old.grant_id, None)
            if old.kind in SAFE_ARTWORK_KINDS:
                self._artwork_index.pop((old.entry_id, old.runtime_id, old.kind, old.upstream_id), None)

    def issue_stream_grant(
        self,
        entry_id: str,
        runtime_id: str,
        stream_token: str,
        *,
        duration_ms: int | None = None,
        mime_hint: str = "audio/mpeg",
    ) -> tuple[ProxyGrant, int]:
        """Issue an opaque local stream handle bound to a specific runtime instance."""
        if entry_id in self._blocked_entries:
            raise RuntimeError("Entry is unloading")
        token = validate_stream_token(stream_token)
        now = time.monotonic()
        self._purge_expired(now)
        self._enforce_entry_cap(entry_id)

        duration_s = int((duration_ms or 0) / 1000)
        ttl_s = min(MAX_STREAM_GRANT_TTL, max(DEFAULT_STREAM_GRANT_TTL, duration_s * 2))
        grant_id = secrets.token_urlsafe(24)
        grant = ProxyGrant(
            grant_id=grant_id,
            entry_id=entry_id,
            runtime_id=runtime_id,
            kind="stream",
            upstream_id=token,
            expires_at=now + ttl_s,
            mime_hint=mime_hint,
        )
        self._grants[grant_id] = grant
        return grant, ttl_s

    def issue_artwork_grant(
        self,
        entry_id: str,
        runtime_id: str,
        kind: str,
        item_id: str,
    ) -> tuple[ProxyGrant, int]:
        """Issue (or reuse fresh) opaque handle for a cover or artist photo UUID."""
        if entry_id in self._blocked_entries:
            raise RuntimeError("Entry is unloading")
        if kind not in SAFE_ARTWORK_KINDS:
            raise ValueError(f"Unsupported artwork kind: {kind!r}")
        uid = validate_uuid(item_id)
        now = time.monotonic()
        self._purge_expired(now)

        key = (entry_id, runtime_id, kind, uid)
        existing_id = self._artwork_index.get(key)
        if existing_id is not None:
            existing = self._grants.get(existing_id)
            if existing is not None and not existing.revoked and existing.expires_at - now > 3600:
                return existing, int(existing.expires_at - now)

        self._enforce_entry_cap(entry_id)
        grant_id = secrets.token_urlsafe(24)
        grant = ProxyGrant(
            grant_id=grant_id,
            entry_id=entry_id,
            runtime_id=runtime_id,
            kind=kind,
            upstream_id=uid,
            expires_at=now + ARTWORK_GRANT_TTL,
            mime_hint="image/jpeg",
        )
        self._grants[grant_id] = grant
        self._artwork_index[key] = grant_id
        return grant, ARTWORK_GRANT_TTL

    def get_valid(self, grant_id: str, *, expected_kinds: frozenset[str]) -> ProxyGrant | None:
        """Return active, non-expired grant matching expected kinds, or None."""
        if not GRANT_ID_RE.match(grant_id):
            return None
        grant = self._grants.get(grant_id)
        if grant is None or grant.revoked:
            return None
        if grant.entry_id in self._blocked_entries:
            return None
        if grant.expires_at <= time.monotonic():
            self._grants.pop(grant_id, None)
            return None
        if grant.kind not in expected_kinds:
            return None
        return grant

    def mark_stream_failed(self, grant_id: str, reason: str) -> None:
        """Record a streaming failure for grant_id so QueueManager can auto-skip broken tracks."""
        grant = self._grants.get(grant_id)
        if grant is not None and grant.kind == "stream":
            grant.failed_reason = reason

    def mark_stream_terminal_stalled(self, grant_id: str, reason: str = "upstream_stalled") -> None:
        """Mark a stream grant terminally stalled so retries get HTTP 410 Gone and queue skips once."""
        grant = self._grants.get(grant_id)
        if grant is not None and grant.kind == "stream":
            grant.failed_reason = reason
            grant.terminal_stalled = True

    def is_stream_terminal_stalled(self, grant_id: str | None) -> bool:
        """Return True if a stream grant was confirmed terminally stalled."""
        if not grant_id:
            return False
        grant = self._grants.get(grant_id)
        return bool(grant is not None and grant.terminal_stalled)

    def get_stream_failure(self, grant_id: str | None) -> str | None:
        """Return recorded failure reason for a stream grant, if any."""
        if not grant_id:
            return None
        grant = self._grants.get(grant_id)
        return grant.failed_reason if grant is not None else None

    def get_stream_eof_mono(self, grant_id: str | None) -> float | None:
        """Return monotonic timestamp when the stream proxy reached EOF for grant_id."""
        if not grant_id:
            return None
        grant = self._grants.get(grant_id)
        return grant.eof_mono if grant is not None else None

    def revoke_grant(self, grant_id: str) -> None:
        """Revoke a single grant immediately."""
        grant = self._grants.pop(grant_id, None)
        if grant is not None:
            grant.revoked = True
            if grant.kind in SAFE_ARTWORK_KINDS:
                self._artwork_index.pop((grant.entry_id, grant.runtime_id, grant.kind, grant.upstream_id), None)

    def revoke_entry(self, entry_id: str) -> int:
        """Revoke all grants owned by entry_id."""
        removed = 0
        for gid in list(self._grants):
            grant = self._grants[gid]
            if grant.entry_id == entry_id:
                grant.revoked = True
                self._grants.pop(gid, None)
                if grant.kind in SAFE_ARTWORK_KINDS:
                    self._artwork_index.pop((grant.entry_id, grant.runtime_id, grant.kind, grant.upstream_id), None)
                removed += 1
        return removed


def resolve_proxy_base_url(hass: HomeAssistant, entry: ConfigEntry) -> str:
    """Resolve trusted HA base URL for media players (LAN-first, never from Host header)."""
    override = str(entry.options.get(CONF_PROXY_BASE_URL) or "").strip()
    if override:
        return normalize_base_url(override)
    try:
        return get_url(hass, allow_external=False, allow_ip=True).rstrip("/")
    except NoURLAvailableError:
        return ""


def build_signed_proxy_url(
    hass: HomeAssistant,
    entry: ConfigEntry,
    path: str,
    ttl_seconds: int,
    *,
    absolute: bool = True,
) -> str:
    """Sign a local HA proxy path with use_content_user=True and optionally prepend base URL."""
    signed_path = async_sign_path(
        hass,
        path,
        timedelta(seconds=ttl_seconds),
        use_content_user=True,
    )
    if not absolute:
        return signed_path
    base = resolve_proxy_base_url(hass, entry)
    if not base:
        return signed_path
    return f"{base}{signed_path}"


def build_artwork_url_from_path(
    hass: HomeAssistant,
    entry: ConfigEntry,
    store: ProxyGrantStore,
    raw_path: str | None,
    *,
    absolute: bool = True,
) -> str | None:
    """Convert an internal Apertonodo /v1/covers/<uuid> or /v1/photos/<uuid> path to signed URL."""
    runtime = getattr(entry, "runtime_data", None)
    if runtime is None or runtime.unloading:
        return None
    if not raw_path or not isinstance(raw_path, str):
        return None
    if raw_path.startswith("/v1/covers/"):
        kind = "cover"
        raw_id = raw_path.removeprefix("/v1/covers/").split("?")[0].strip("/")
    elif raw_path.startswith("/v1/photos/"):
        kind = "photo"
        raw_id = raw_path.removeprefix("/v1/photos/").split("?")[0].strip("/")
    else:
        return None
    try:
        grant, ttl = store.issue_artwork_grant(entry.entry_id, runtime.runtime_id, kind, raw_id)
    except ValueError, RuntimeError:
        return None
    return build_signed_proxy_url(
        hass,
        entry,
        f"{PROXY_ARTWORK_PATH_PREFIX}{grant.grant_id}",
        ttl,
        absolute=absolute,
    )


def _is_signed_content_request(request: web.Request, hass: HomeAssistant) -> bool:
    """Return True ONLY when request was authenticated via HA signed path for the content user."""
    if SIGN_QUERY_PARAM not in request.query:
        return False
    content_rt_id = hass.data.get(HTTP_AUTH_STORAGE_KEY)
    req_rt_id = request.get(KEY_HASS_REFRESH_TOKEN_ID)
    return bool(content_rt_id and req_rt_id and req_rt_id == content_rt_id)


def _check_view_acl(
    request: web.Request,
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> web.Response | None:
    """Enforce ACL strictly: only exact HA signed content-user bypasses user ACL."""
    hass_user = request.get(KEY_HASS_USER)
    if hass_user is None:
        return web.Response(status=401)
    if _is_signed_content_request(request, hass):
        return None
    # Reject arbitrary non-signed system_generated principals unless explicitly allowed.
    if getattr(hass_user, "system_generated", False):
        return web.Response(status=403)
    if not is_user_allowed(entry, hass_user.id):
        return web.Response(status=403)
    return None


def _get_live_runtime_for_grant(
    hass: HomeAssistant,
    grant: ProxyGrant,
) -> tuple[ConfigEntry, ApertonodoRuntimeData] | None:
    entry = hass.config_entries.async_get_entry(grant.entry_id)
    if entry is None:
        return None
    runtime: ApertonodoRuntimeData | None = getattr(entry, "runtime_data", None)
    if runtime is None or runtime.unloading or runtime.runtime_id != grant.runtime_id:
        return None
    return entry, runtime


class ApertonodoStreamView(HomeAssistantView):
    """Streaming HTTP proxy for Apertonodo audio with full Range, HEAD, and disconnect cleanup."""

    url = f"{PROXY_STREAM_PATH_PREFIX}{{grant_id}}"
    name = "api:apertonodo:stream"
    requires_auth = True

    def __init__(self, store: ProxyGrantStore) -> None:
        self._store = store

    async def head(self, request: web.Request, grant_id: str) -> web.StreamResponse:
        """Handle HEAD requests without returning body."""
        return await self._handle(request, grant_id, method="HEAD")

    async def get(self, request: web.Request, grant_id: str) -> web.StreamResponse:
        """Handle GET requests with streaming chunks and Range pass-through."""
        return await self._handle(request, grant_id, method="GET")

    async def _handle(
        self,
        request: web.Request,
        grant_id: str,
        *,
        method: str,
    ) -> web.StreamResponse:
        hass: HomeAssistant = request.app["hass"]
        grant = self._store.get_valid(grant_id, expected_kinds=frozenset({"stream"}))
        if grant is None:
            return web.Response(status=404)

        resolved = _get_live_runtime_for_grant(hass, grant)
        if resolved is None:
            return web.Response(status=404)
        entry, runtime = resolved

        denied = _check_view_acl(request, hass, entry)
        if denied is not None:
            return denied

        if grant.terminal_stalled:
            return web.Response(status=410)

        try:
            await asyncio.wait_for(self._store.semaphore.acquire(), timeout=2.0)
        except TimeoutError:
            return web.Response(status=503, headers={"Retry-After": "5"})

        upstream_resp: aiohttp.ClientResponse | None = None
        prepared = False
        is_primary_get = False
        try:
            # Re-verify grant, runtime identity, and unload status AFTER waiting on semaphore!
            fresh_grant = self._store.get_valid(grant_id, expected_kinds=frozenset({"stream"}))
            if fresh_grant is None:
                return web.Response(status=404)
            if fresh_grant.terminal_stalled:
                return web.Response(status=410)
            fresh_resolved = _get_live_runtime_for_grant(hass, fresh_grant)
            if fresh_resolved is None:
                return web.Response(status=404)
            entry, runtime = fresh_resolved

            range_header = request.headers.get("Range")
            is_primary_get = method == "GET" and not _is_probe_range(range_header)
            upstream_resp = await runtime.client.open_stream(
                fresh_grant.upstream_id,
                method=method,
                range_header=range_header,
            )

            if upstream_resp.status == 401:
                runtime.schedule_auth_check()
                self._store.mark_stream_failed(grant_id, "upstream_401")
                return web.Response(status=502)
            if upstream_resp.status == 404:
                self._store.mark_stream_failed(grant_id, "upstream_404")
                return web.Response(status=404)
            if upstream_resp.status == 416:
                headers = {}
                if cr := upstream_resp.headers.get("Content-Range"):
                    headers["Content-Range"] = cr
                return web.Response(status=416, headers=headers)
            if upstream_resp.status not in (200, 206):
                self._store.mark_stream_failed(grant_id, f"upstream_{upstream_resp.status}")
                return web.Response(status=502)

            out_headers: dict[str, str] = {
                "Cache-Control": "no-store",
                "transferMode.dlna.org": "Streaming",
            }
            for name in _SAFE_PASSTHROUGH_HEADERS:
                val = upstream_resp.headers.get(name)
                if val is not None:
                    out_headers[name] = val
            if "Content-Type" not in out_headers:
                out_headers["Content-Type"] = fresh_grant.mime_hint
            dlna_op = "01" if out_headers.get("Accept-Ranges", "").strip().lower() == "bytes" else "00"
            out_headers["contentFeatures.dlna.org"] = (
                f"DLNA.ORG_OP={dlna_op};DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"
            )

            if method == "HEAD":
                return web.Response(status=upstream_resp.status, headers=out_headers)

            # Pre-flight: read the first non-empty chunk before sending HTTP 200 headers so
            # empty or malformed streams fail cleanly with 502 and can be auto-skipped.
            chunk_iter = upstream_resp.content.iter_chunked(STREAM_CHUNK_SIZE)
            first_chunk = b""
            while True:
                try:
                    chunk = await asyncio.wait_for(
                        anext(chunk_iter),
                        timeout=STREAM_FIRST_BYTE_TIMEOUT,
                    )
                except StopAsyncIteration:
                    break
                if chunk:
                    first_chunk = chunk
                    break
            if not first_chunk:
                _LOGGER.warning("Stream proxy received empty body for grant %s", grant_id[:8])
                self._store.mark_stream_failed(grant_id, "empty_stream")
                return web.Response(status=502)

            is_from_start = not range_header or range_header.strip().lower().startswith("bytes=0-")
            ct = out_headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if (
                is_from_start
                and ct in ("audio/flac", "audio/x-flac")
                and len(first_chunk) >= 4
                and not (first_chunk.startswith(b"fLaC") or first_chunk.startswith(b"ID3"))
            ):
                _LOGGER.warning(
                    "Stream proxy rejected invalid FLAC header (%r) for grant %s",
                    first_chunk[:8],
                    grant_id[:8],
                )
                self._store.mark_stream_failed(grant_id, "invalid_flac_header")
                return web.Response(status=502)

            stream_resp = web.StreamResponse(
                status=upstream_resp.status,
                headers=out_headers,
            )
            await stream_resp.prepare(request)
            prepared = True

            await stream_resp.write(first_chunk)
            total_bytes = len(first_chunk)
            fresh_grant.bytes_sent = total_bytes

            min_bps = _min_bps_for_content_type(ct)
            win_upstream_s = 0.0
            win_bytes = 0
            stalled = False
            while True:
                read_start = time.monotonic()
                try:
                    chunk = await asyncio.wait_for(
                        anext(chunk_iter),
                        timeout=STREAM_CHUNK_READ_TIMEOUT,
                    )
                except StopAsyncIteration:
                    break
                read_elapsed = time.monotonic() - read_start
                if read_elapsed > 3.0:
                    _LOGGER.warning("Stream proxy upstream gap %.2fs", read_elapsed)
                if not chunk:
                    if is_primary_get:
                        win_upstream_s += read_elapsed
                    continue
                write_start = time.monotonic()
                await stream_resp.write(chunk)
                write_elapsed = time.monotonic() - write_start
                chunk_len = len(chunk)
                total_bytes += chunk_len
                fresh_grant.bytes_sent = total_bytes
                if write_elapsed > 1.0:
                    _LOGGER.debug("Stream proxy downstream backpressure %.2fs", write_elapsed)
                    win_upstream_s = 0.0
                    win_bytes = 0
                    continue
                if is_primary_get:
                    win_upstream_s += read_elapsed
                    win_bytes += chunk_len
                    if win_upstream_s >= STREAM_STALL_WINDOW_S:
                        rate_bps = win_bytes / win_upstream_s
                        if rate_bps < min_bps:
                            _LOGGER.warning(
                                "Stream proxy upstream stalled (%.1f KB/s < %.1f KB/s over %.1fs, ct=%s) for grant %s",
                                rate_bps / 1024.0,
                                min_bps / 1024.0,
                                win_upstream_s,
                                ct,
                                grant_id[:8],
                            )
                            self._store.mark_stream_terminal_stalled(grant_id, "upstream_stalled")
                            stalled = True
                            break
                        win_upstream_s = 0.0
                        win_bytes = 0

            if stalled:
                stream_resp.force_close()
                if request.transport is not None:
                    request.transport.close()
                return stream_resp

            expected_len_raw = out_headers.get("Content-Length")
            if is_from_start and expected_len_raw and expected_len_raw.isdigit():
                expected_len = int(expected_len_raw)
                if expected_len > 0 and total_bytes < expected_len:
                    _LOGGER.warning(
                        "Stream proxy truncated body (%d/%d bytes) for grant %s",
                        total_bytes,
                        expected_len,
                        grant_id[:8],
                    )
                    self._store.mark_stream_failed(grant_id, "truncated_stream")
            elif is_from_start and ct in ("audio/flac", "audio/x-flac") and total_bytes < 4096:
                _LOGGER.warning(
                    "Stream proxy suspiciously short FLAC (%d bytes) for grant %s",
                    total_bytes,
                    grant_id[:8],
                )
                self._store.mark_stream_failed(grant_id, "truncated_flac")

            await stream_resp.write_eof()
            fresh_grant.eof_mono = time.monotonic()
            return stream_resp
        except TimeoutError:
            if prepared and is_primary_get:
                _LOGGER.warning(
                    "Stream proxy upstream chunk read timeout (>%.1fs) for grant %s",
                    STREAM_CHUNK_READ_TIMEOUT,
                    grant_id[:8],
                )
                self._store.mark_stream_terminal_stalled(grant_id, "upstream_stalled")
                stream_resp.force_close()
                if request.transport is not None:
                    request.transport.close()
                return stream_resp
            _LOGGER.warning("Stream proxy upstream read timeout")
            self._store.mark_stream_failed(grant_id, "upstream_timeout")
            if prepared:
                return stream_resp
            return web.Response(status=504)
        except (ConnectionResetError, aiohttp.ClientConnectionError) as err:
            _LOGGER.debug("Stream proxy disconnected: %s", type(err).__name__)
            if prepared:
                return stream_resp
            raise
        except asyncio.CancelledError as err:
            _LOGGER.debug("Stream proxy cancelled: %s", type(err).__name__)
            raise
        except ApertonodoRedirectError:
            _LOGGER.warning("Blocked upstream redirect during stream proxy")
            self._store.mark_stream_failed(grant_id, "upstream_redirect")
            if prepared:
                return stream_resp
            return web.Response(status=502)
        except ApertonodoConnectionError:
            self._store.mark_stream_failed(grant_id, "upstream_connection_error")
            if prepared:
                return stream_resp
            return web.Response(status=502)
        finally:
            if upstream_resp is not None:
                upstream_resp.close()
            self._store.semaphore.release()


class ApertonodoArtworkView(HomeAssistantView):
    """Strict image-only proxy for Apertonodo album covers and artist photos."""

    url = f"{PROXY_ARTWORK_PATH_PREFIX}{{grant_id}}"
    name = "api:apertonodo:artwork"
    requires_auth = True

    def __init__(self, store: ProxyGrantStore) -> None:
        self._store = store

    async def head(self, request: web.Request, grant_id: str) -> web.Response:
        """Handle HEAD requests for artwork."""
        return await self._handle(request, grant_id, method="HEAD")

    async def get(self, request: web.Request, grant_id: str) -> web.Response:
        """Handle GET requests for artwork."""
        return await self._handle(request, grant_id, method="GET")

    async def _handle(
        self,
        request: web.Request,
        grant_id: str,
        *,
        method: str,
    ) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        grant = self._store.get_valid(grant_id, expected_kinds=SAFE_ARTWORK_KINDS)
        if grant is None:
            return web.Response(status=404)

        resolved = _get_live_runtime_for_grant(hass, grant)
        if resolved is None:
            return web.Response(status=404)
        entry, runtime = resolved

        denied = _check_view_acl(request, hass, entry)
        if denied is not None:
            return denied

        try:
            _, content_type, body, content_length = await runtime.client.fetch_artwork(
                grant.kind,
                grant.upstream_id,
                method=method,
            )
        except ApertonodoNotFoundError:
            return web.Response(status=404)
        except ApertonodoAuthError:
            runtime.schedule_auth_check()
            return web.Response(status=502)
        except ApertonodoRedirectError, ApertonodoUnavailableError, ApertonodoConnectionError:
            return web.Response(status=502)

        headers = {
            "Content-Type": content_type,
            "Cache-Control": "private, max-age=3600",
        }
        if content_length is not None:
            headers["Content-Length"] = str(content_length)
        if method == "HEAD":
            return web.Response(status=200, headers=headers)
        return web.Response(status=200, body=body, headers=headers)
