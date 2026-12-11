# Apertonodo for Home Assistant

English | [Русский](README.ru.md)

Native HACS-compatible Home Assistant custom integration for **[Apertonodo](https://github.com/reynikman/apertonodo)** — a self-hosted music, podcasts, and audiobooks server.

## Requirements

- **Minimum tested Home Assistant version:** `2026.12.0` (tested with the native Assist LLM tools platform, Probatio schemas, and local `brand/` assets).
- **Apertonodo server:** reachable from Home Assistant over `/v1/*` REST API (tested with `v0.9.x`).

## Features

- **UI Config Flow & Reauth:** Sign in with username/password (stores only a revocable device Bearer token, never your password) or a shared server API key (`x-apertonodo-key`). Supports multiple accounts with optional per-user Home Assistant ACL.
- **Secure Streaming & Artwork Proxy:** Streams audio and artwork through authenticated Home Assistant HTTP views (`requires_auth = True`, signed with `async_sign_path` + opaque local grant handles). Supports `HEAD`, `200`/`206`/`416`, `Range`, disconnect cleanup, concurrency limits, and blocks upstream redirects (`allow_redirects=False`).
- **Native Media Browser (`media-source://apertonodo`):** Browse Favorites, Playlists, History, Genres, Artists, Albums, Podcasts (when enabled), and Audiobooks (when enabled).
- **Deterministic Queue Manager:** Managed playback queues per target `media_player` with next-track pre-warming (`prepare: true`), generation guards (never hijacks a TV back after switching to another app), 3-strike skip on unavailable tracks, monotonic listening history (≥ 30 s), and serialized podcast/audiobook progress sync.
- **Optional Wrapper `media_player`:** Opt-in per target player in Options Flow to expose native `Next` / `Previous` / `Shuffle` / `Browse Media` controls and artwork on standard Home Assistant cards.
- **Native Assist LLM Tools & Voice Intents:** Exposes 5 native Assist LLM tools (`apertonodo__play_music`, `apertonodo__play_favorites`, `apertonodo__play_podcast`, `apertonodo__play_audiobook`, `apertonodo__queue_control`) alongside `apertonodo.*` services and Assist intents (`ApertonodoPlayMusic`, `ApertonodoPlayPodcast`, `ApertonodoPlayAudiobook`, `ApertonodoQueueControl`).
- **Configurable Voice Aliases for Shared Speakers:** Optionally set comma-separated voice aliases per account in Options Flow so anonymous voice satellites can route requests (e.g. `"play Alice's music"`) locally inside Home Assistant without injecting profile names or aliases into LLM prompts or schemas.
- **Local Brand Icons:** Ships with light and dark `brand/` icons for Home Assistant.

## Security & Privacy Notes

- **Zero PII in LLM prompts and schemas:** Profile names, usernames, and configured `voice_aliases` are never injected into LLM system prompts, tool descriptions, or parameter enums. Account matching runs locally inside Home Assistant.
- **Fail-closed ACL:** Authenticated Home Assistant users are strictly bound to their own ACL (`allowed_users`) and cannot override accounts via LLM tool arguments. Enabling `allow_automations` on a restricted account explicitly opens that account to user-less automations and shared voice satellites — voice aliases are convenience routing labels, not speaker authentication.
- **LAN-first media proxy:** Proxy links default to Home Assistant's internal URL (`get_url(allow_external=False, allow_ip=True)`) and never silently fall back to an external URL unless `proxy_base_url` is explicitly configured. If your Home Assistant is exposed publicly and you only stream on LAN, block `/api/apertonodo/*` at your external reverse proxy.
- **Strict allowlisted diagnostics:** Diagnostics output never includes credentials, URLs, usernames, ACL user IDs, or voice alias values.

## Installation

### Via HACS (Custom Repository)

1. Open **HACS** in Home Assistant.
2. Open the top-right menu (`⋮`) → **Custom repositories**.
3. Add repository URL: `https://github.com/reynikman/apertonodo-homeassistant`
4. Select category: **Integration** and click **Add**.
5. Search for **Apertonodo**, click **Download**, and restart Home Assistant.
6. Go to **Settings → Devices & Services → Add Integration → Apertonodo**.

### Manual Installation

1. Copy `custom_components/apertonodo` into your Home Assistant `/config/custom_components/apertonodo` directory.
2. Restart Home Assistant.
3. Go to **Settings → Devices & Services → Add Integration → Apertonodo**.

## Development & Tests

```bash
ruff check .
pytest -q
```

## License

[MIT](LICENSE)
