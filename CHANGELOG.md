# Changelog

All notable changes to `apertonodo-homeassistant` will be documented in this file.

## [0.2.1] - 2026-12-22

### Added
- **Similar-artist radio mode (`kind="similar"`):** Added explicit `similar` playback mode to `apertonodo__play_music` LLM tool, `ApertonodoPlayMusic` intent, and `async_play_similar_query()` — races up to 3 top similar artists in parallel via `asyncio.as_completed()`, starts immediately from popular studio tracks, and continues in `mix` mode even when global `auto_continue` is set to `artist`.
- **Like / Unlike to Favorites:** Added `add_favorite()` (`POST /v1/favorites`) and `remove_favorite()` (`POST /v1/favorites/remove`) in `ApertonodoClient`, `QueueManager.async_set_current_favorite()` (with ACL, active-track, and music-only guards), `action="like"` / `action="unlike"` in `apertonodo__queue_control` and `ApertonodoQueueControl` intent, and the `apertonodo.set_current_favorite` service with full EN/RU translations.
- **Broken-stream detection & auto-skip:** Added pre-flight stream inspection in `ApertonodoStreamView` (rejects empty bodies and invalid FLAC headers with HTTP 502 before preparing response, tracks truncated streams and EOF timestamps) and automatic next-track skip in `QueueManager` on confirmed proxy failures, aborted buffering, or decoder crashes immediately after EOF (capped at `MAX_CONSECUTIVE_SKIP = 3`, preserving manual Stop).
- **Pre-HTTP play request cancellation (`request_gen`):** Allocates a monotonic per-target request generation before network search I/O so `async_clear` / Stop or a newer play request immediately invalidates any slow in-flight search.
- **Studio-first track ranking:** Deprioritizes live/concert/unplugged/bootleg recordings in search, artist playback, and auto-mix replenishment unless explicitly requested, and keeps an immediate local studio buffer of up to 8 unique seed-artist tracks in `async_play_search_query()`.

### Fixed
- **ESPHome `seen_playing` across track switches:** Preserves `seen_playing` and `play_started_mono` after `play_media` when an ESPHome media player is already in `PLAYING` state so natural end auto-advance remains reliable after `async_next`.
- **Proxy log hygiene:** Downgraded normal 1× playback downstream backpressure logs to `DEBUG` and raised upstream stall warning threshold to `> 3.0s`.

## [0.2.0] - 2026-12-21

### Added
- **Smart search ranking (`_rank_search_tracks`):** Prioritizes original artists and exact artist/title matches over covers, tributes, karaoke, instrumentals, remixes, 8-bit, and lullaby versions for both Latin and Cyrillic queries (including `ё`/`е` folding) unless explicitly requested.
- **ESPHome direct stream bypass:** Sends `extra={"bypass_proxy": True}` to `esphome` media players to bypass HAOS `ffmpeg_proxy` live transcoding and eliminate start-of-track audio artifacts.
- **Verified auto-advance for `esphome` and `dlna_dmr`:** Added `"esphome"` and `"dlna_dmr"` to `AUTO_ADVANCE_VERIFIED_PLATFORMS` with safe ownership handling when ESPHome omits `media_content_id` and wall-clock natural-end verification when DLNA DMR or ESPHome reports `media_position` as `None` or `0`.
- **Auto-Continue / Auto-Mix (`auto_continue` option):** Added `mix` (default: artist top tracks + similar artists interleaved), `artist` (same artist only), and `off` modes in Options Flow with non-blocking background queue replenishment (`_async_replenish_mix`), deduplication, and generation/cancellation guards.
- **Playback transfer service (`apertonodo.transfer_playback`):** Moves active queue, current track, shuffle/auto-continue state, and playback position to another `media_player` with optional Wake-on-LAN (`wake_mac`) and remote wake-up (`wake_remote`), strict ACL enforcement, and source stop only after the target succeeds.
- **Localized service metadata:** Migrated service names and field descriptions into `strings.json`, `translations/en.json`, and `translations/ru.json` with schema-only `services.yaml`.

## [0.1.0] - 2026-12-11

### Added
- Initial public release of the native HACS-compatible Apertonodo Home Assistant integration: UI Config Flow & Reauth, authenticated audio/artwork proxy, native `media-source://apertonodo`, deterministic `QueueManager`, optional wrapper `media_player`, Assist LLM tools & voice intents, per-user ACL & voice aliases, diagnostics allowlist, and local brand icons.
