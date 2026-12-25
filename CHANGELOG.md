# Changelog

All notable changes to `apertonodo-homeassistant` will be documented in this file.

## [0.3.0] - 2026-12-25

### Added
- **Seek & Transport Controls (`SeekAdapter`):** Added `apertonodo.seek` (absolute and relative seek via Pulsar ESPHome `media_seek` service or native `media_player.media_seek`), `apertonodo.enqueue`, `apertonodo.set_repeat` (`off` / `one` / `all`), and `apertonodo.now_playing`, exposed to Assist LLM tools and voice intents.
- **Resume Playback (`apertonodo.resume_playback`):** Added persistent last-playback storage (`Store`) with Yandex/Alexa-style resume semantics (continues paused or previously stopped playback, with `fallback_to_resume` support in `transfer_playback` and stale DLNA state refresh).
- **Room Exclusivity & Active Room Inheritance:** Starting playback on a player stops competing Apertonodo queues in the same Home Assistant area; voice requests without an explicit target inherit the active room player; supports structured artist/title search and cascade auto-continue.
- **Genre Search & Replenishment:** Added genre search and background queue replenishment across all 23 catalog genres (`rock-n-roll`, `rnb`, `dance`, `kids`, `easy-listening`, etc.) with resolve budget control.
- **Russian Declension Search Fallbacks (`_ru_declension_fallbacks`):** Two-step fallback search that strips Russian case endings (e.g. genitive/accusative artist names) when the literal query yields no or low-confidence matches.
- **Wake-on-LAN Directed Broadcast (`wake_broadcast`):** Optional directed subnet broadcast IPv4 address (ports 9 and 7) alongside standard WoL in `transfer_playback` and `resume_playback`.

### Fixed
- **Zero-duration Track End on DLNA/ESPHome:** Tracks with `duration_ms == 0` now compute `observed_duration_ms` from proxy `eof_mono - play_started_mono` so natural end auto-advance works reliably instead of stalling at EOF.
- **DLNA Transfer & Proxy Reliability:** Fixed stale `content_id` transfer race, near-EOF transfers, DLNA proxy headers, bitrate-aware stall detection (`410` → single skip), and preferred available native `PLAY_MEDIA` players over Music Assistant/remote wrappers.
- **Queue State Machine Hardening:** Separated `position_ms` / `listened_ms`, added monotonic `queue_revision` and atomic `clear_queue`, fixed `transfer(0)` / WoL races, and added Hypothesis stateful reference-model tests.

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
