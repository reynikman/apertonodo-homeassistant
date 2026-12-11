"""Full HTTP matrix, streaming Range/HEAD/416, disconnect cleanup, reload race, and security tests."""

from __future__ import annotations

import asyncio
from datetime import timedelta

from aiohttp.test_utils import TestClient, TestServer
from homeassistant.components.http.auth import async_sign_path
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.apertonodo.const import (
    AUTH_MODE_BEARER,
    CONF_ALLOWED_USERS,
    CONF_AUTH_MODE,
    CONF_BASE_URL,
    CONF_DEVICE_NAME,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
    DOMAIN,
    MAX_CONCURRENT_STREAMS,
    PROXY_ARTWORK_PATH_PREFIX,
    PROXY_STREAM_PATH_PREFIX,
)

from .conftest import (
    ALBUM_1_ID,
    VALID_BEARER_1,
    MockApertonodoServer,
    RedirectTrapServer,
)


async def _setup_bearer_entry(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    *,
    allowed_users: list[str] | None = None,
):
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
        {
            CONF_USERNAME: "alice",
            "password": "secret123",
            CONF_DEVICE_NAME: "Home Assistant",
        },
    )
    assert res["type"] is FlowResultType.CREATE_ENTRY
    entry = res["result"]
    if allowed_users is not None:
        hass.config_entries.async_update_entry(entry, options={CONF_ALLOWED_USERS: allowed_users})
        await hass.async_block_till_done()
    return entry


async def test_proxy_access_matrix_head_range_416_system_user_and_reload_revocation(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
    redirect_trap: RedirectTrapServer,
) -> None:
    """Verify full HTTP access matrix including non-signed system_generated rejection and reload revocation."""
    allowed_user = await hass.auth.async_create_user("Alice")
    forbidden_user = await hass.auth.async_create_user("Guest")
    system_user = await hass.auth.async_create_system_user("Other System Principal")

    allowed_rt = await hass.auth.async_create_refresh_token(allowed_user, client_id="https://ha.example.test")
    forbidden_rt = await hass.auth.async_create_refresh_token(forbidden_user, client_id="https://ha.example.test")
    system_rt = await hass.auth.async_create_refresh_token(system_user)

    allowed_jwt = hass.auth.async_create_access_token(allowed_rt)
    forbidden_jwt = hass.auth.async_create_access_token(forbidden_rt)
    system_jwt = hass.auth.async_create_access_token(system_rt)

    entry = await _setup_bearer_entry(hass, mock_apertonodo, allowed_users=[allowed_user.id])
    runtime = entry.runtime_data

    stream_tok = "tok_real_secret_upstream_123456"
    grant, _ = runtime.proxy_store.issue_stream_grant(entry.entry_id, runtime.runtime_id, stream_tok)
    assert stream_tok not in grant.grant_id
    path = f"{PROXY_STREAM_PATH_PREFIX}{grant.grant_id}"

    signed_valid = async_sign_path(hass, path, timedelta(minutes=10), use_content_user=True)
    signed_expired = async_sign_path(hass, path, timedelta(seconds=-10), use_content_user=True)
    other_grant, _ = runtime.proxy_store.issue_stream_grant(entry.entry_id, runtime.runtime_id, "tok_other_99999999")
    sig_query = signed_valid.split("?", 1)[1]
    tampered_url = f"{PROXY_STREAM_PATH_PREFIX}{other_grant.grant_id}?{sig_query}"

    server = TestServer(hass.http.app)
    async with TestClient(server) as client:
        mock_apertonodo.requests.clear()

        # 1. No credentials -> 401 (GET & HEAD), upstream NOT contacted
        for method in ("GET", "HEAD"):
            resp = await client.request(method, path)
            assert resp.status == 401
        assert mock_apertonodo.requests == []

        # 2. Expired authSig -> 401
        assert (await client.get(signed_expired)).status == 401
        assert mock_apertonodo.requests == []

        # 3. Tampered path with valid authSig -> 401
        assert (await client.get(tampered_url)).status == 401
        assert mock_apertonodo.requests == []

        # 4. Forbidden regular HA user Bearer -> 403
        assert (await client.get(path, headers={"Authorization": f"Bearer {forbidden_jwt}"})).status == 403
        assert mock_apertonodo.requests == []

        # 5. Non-signed arbitrary system_generated user Bearer -> MUST be 403!
        assert (await client.get(path, headers={"Authorization": f"Bearer {system_jwt}"})).status == 403
        assert mock_apertonodo.requests == []

        # 6. Allowed regular HA user Bearer -> 200 with sanitized headers
        resp = await client.get(path, headers={"Authorization": f"Bearer {allowed_jwt}"})
        assert resp.status == 200
        assert await resp.read() == mock_apertonodo.stream_payload
        assert "Set-Cookie" not in resp.headers

        # 7. Valid authSig HEAD -> 200 empty body, valid headers
        resp = await client.head(signed_valid)
        assert resp.status == 200
        assert await resp.read() == b""
        assert resp.headers.get("Content-Length") == str(len(mock_apertonodo.stream_payload))
        assert resp.headers.get("Accept-Ranges") == "bytes"

        # 8. Valid authSig Range -> 206 exact slice
        resp = await client.get(signed_valid, headers={"Range": "bytes=100-149"})
        assert resp.status == 206
        assert await resp.read() == mock_apertonodo.stream_payload[100:150]
        assert resp.headers.get("Content-Range") == f"bytes 100-149/{len(mock_apertonodo.stream_payload)}"

        # 9. Out-of-bounds Range -> 416 with Content-Range
        resp = await client.get(signed_valid, headers={"Range": "bytes=999999-"})
        assert resp.status == 416
        assert resp.headers.get("Content-Range") == f"bytes */{len(mock_apertonodo.stream_payload)}"

        # 10. Upstream redirect during stream -> 502 and 0 requests to trap
        mock_apertonodo.redirect_paths.add("/v1/stream")
        assert (await client.get(signed_valid)).status == 502
        assert redirect_trap.requests == []
        mock_apertonodo.redirect_paths.discard("/v1/stream")

        # 11. Reload entry revokes all previous grants permanently
        assert await hass.config_entries.async_reload(entry.entry_id)
        mock_apertonodo.requests.clear()
        assert (await client.get(signed_valid)).status == 404
        assert mock_apertonodo.requests == []


async def test_proxy_reload_during_semaphore_wait_blocks_upstream(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """If entry reloads while a proxy request is waiting on semaphore, it returns 404 with 0 upstream hits."""
    entry = await _setup_bearer_entry(hass, mock_apertonodo)
    runtime = entry.runtime_data
    grant, _ = runtime.proxy_store.issue_stream_grant(entry.entry_id, runtime.runtime_id, "tok_sem_wait_123456")
    signed = async_sign_path(
        hass, f"{PROXY_STREAM_PATH_PREFIX}{grant.grant_id}", timedelta(minutes=10), use_content_user=True
    )

    server = TestServer(hass.http.app)
    async with TestClient(server) as client:
        # Hold all semaphore slots so incoming request blocks on semaphore.acquire()
        for _ in range(MAX_CONCURRENT_STREAMS):
            await runtime.proxy_store.semaphore.acquire()

        mock_apertonodo.requests.clear()
        req_task = asyncio.create_task(client.get(signed))
        await asyncio.sleep(0.05)

        # Reload entry while request is waiting on semaphore
        assert await hass.config_entries.async_reload(entry.entry_id)

        # Release semaphore -> waiting request must re-check grant/runtime and return 404 without hitting upstream!
        for _ in range(MAX_CONCURRENT_STREAMS):
            runtime.proxy_store.semaphore.release()

        resp = await req_task
        assert resp.status == 404
        assert not any(path.startswith("/v1/stream/") for _, path in mock_apertonodo.requests)


async def test_proxy_artwork_head_content_length_limits_and_401_storm_protection(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Artwork HEAD preserves Content-Length; burst of stream 401 triggers at most 1 verify_auth (cooldown)."""
    entry = await _setup_bearer_entry(hass, mock_apertonodo)
    runtime = entry.runtime_data

    art_grant, _ = runtime.proxy_store.issue_artwork_grant(entry.entry_id, runtime.runtime_id, "cover", ALBUM_1_ID)
    art_signed = async_sign_path(
        hass, f"{PROXY_ARTWORK_PATH_PREFIX}{art_grant.grant_id}", timedelta(minutes=10), use_content_user=True
    )

    expired_tok = "tok_only_stream_expired_999"
    mock_apertonodo.expired_stream_tokens.add(expired_tok)
    s_grant, _ = runtime.proxy_store.issue_stream_grant(entry.entry_id, runtime.runtime_id, expired_tok)
    s_signed = async_sign_path(
        hass, f"{PROXY_STREAM_PATH_PREFIX}{s_grant.grant_id}", timedelta(minutes=10), use_content_user=True
    )

    server = TestServer(hass.http.app)
    async with TestClient(server) as client:
        # Valid artwork GET + HEAD with Content-Length preserved
        resp = await client.get(art_signed)
        assert resp.status == 200
        body = await resp.read()
        resp_h = await client.head(art_signed)
        assert resp_h.status == 200
        assert await resp_h.read() == b""
        assert resp_h.headers.get("Content-Length") == str(len(body))

        # Bad content-type & oversize artwork -> 502
        mock_apertonodo.artwork_mode = "bad_type"
        assert (await client.get(art_signed)).status == 502
        mock_apertonodo.artwork_mode = "oversize"
        assert (await client.get(art_signed)).status == 502
        mock_apertonodo.artwork_mode = "valid"

        # Burst of 5 stream 401s while account valid -> cooldown ensures AT MOST 1 /v1/features check, NO reauth!
        mock_apertonodo.requests.clear()
        for _ in range(5):
            assert (await client.get(s_signed)).status == 502
        await asyncio.sleep(0.1)
        features_hits = [p for _, p in mock_apertonodo.requests if p == "/v1/features"]
        assert len(features_hits) == 1
        assert runtime._reauth_triggered is False

        # Revoke bearer + reset cooldown -> next 401 triggers reauth ONCE
        runtime._last_auth_check_mono = 0.0
        mock_apertonodo.valid_bearers.pop(VALID_BEARER_1, None)
        s_grant2, _ = runtime.proxy_store.issue_stream_grant(
            entry.entry_id, runtime.runtime_id, "tok_after_revoke_1111"
        )
        s_signed2 = async_sign_path(
            hass, f"{PROXY_STREAM_PATH_PREFIX}{s_grant2.grant_id}", timedelta(minutes=10), use_content_user=True
        )
        assert (await client.get(s_signed2)).status == 502
        await asyncio.sleep(0.1)
        assert runtime._reauth_triggered is True


async def test_proxy_disconnect_cleanup_and_concurrency_limit(
    hass: HomeAssistant,
    mock_apertonodo: MockApertonodoServer,
) -> None:
    """Verify upstream closes cleanly on client disconnect and semaphore caps concurrent streams."""
    entry = await _setup_bearer_entry(hass, mock_apertonodo)
    runtime = entry.runtime_data
    grant, _ = runtime.proxy_store.issue_stream_grant(entry.entry_id, runtime.runtime_id, "tok_slow_stream_123456")
    signed = async_sign_path(
        hass, f"{PROXY_STREAM_PATH_PREFIX}{grant.grant_id}", timedelta(minutes=10), use_content_user=True
    )

    mock_apertonodo.slow_stream_delay = 0.05
    server = TestServer(hass.http.app)
    async with TestClient(server) as client:
        resp = await client.get(signed)
        assert resp.status == 200
        first_chunk = await resp.content.read(1024)
        assert len(first_chunk) == 1024
        resp.close()
        await asyncio.wait_for(mock_apertonodo.slow_stream_cancelled.wait(), timeout=3.0)

        for _ in range(MAX_CONCURRENT_STREAMS):
            await runtime.proxy_store.semaphore.acquire()
        try:
            resp_busy = await client.get(signed)
            assert resp_busy.status == 503
            assert resp_busy.headers.get("Retry-After") == "5"
        finally:
            for _ in range(MAX_CONCURRENT_STREAMS):
                runtime.proxy_store.semaphore.release()
