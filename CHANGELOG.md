# Changelog

All notable changes to `apertonodo-homeassistant` will be documented in this file.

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
