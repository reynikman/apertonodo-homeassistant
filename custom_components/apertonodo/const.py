"""Constants for the Apertonodo Home Assistant integration."""

from __future__ import annotations

import re
from typing import Final

DOMAIN: Final = "apertonodo"

# Config entry data keys
CONF_BASE_URL: Final = "base_url"
CONF_AUTH_MODE: Final = "auth_mode"
CONF_TOKEN: Final = "token"  # noqa: S105
CONF_API_KEY: Final = "api_key"
CONF_USER_ID: Final = "user_id"
CONF_USERNAME: Final = "username"
CONF_DEVICE_NAME: Final = "device_name"
CONF_VERIFY_SSL: Final = "verify_ssl"

AUTH_MODE_BEARER: Final = "bearer"
AUTH_MODE_API_KEY: Final = "api_key"

DEFAULT_DEVICE_NAME: Final = "Home Assistant"

# Config entry options keys
CONF_DEFAULT_PLAYER: Final = "default_player"
CONF_WRAPPED_PLAYERS: Final = "wrapped_players"
CONF_QUALITY_PREFER: Final = "quality_prefer"
CONF_PROXY_BASE_URL: Final = "proxy_base_url"
CONF_ALLOWED_USERS: Final = "allowed_users"
CONF_ALLOW_AUTOMATIONS: Final = "allow_automations"
CONF_DEFAULT_ACCOUNT: Final = "default_account"
CONF_VOICE_ALIASES: Final = "voice_aliases"
CONF_AUTO_CONTINUE: Final = "auto_continue"

MAX_VOICE_ALIASES: Final = 20
MAX_VOICE_ALIAS_LEN: Final = 40
MAX_VOICE_ALIASES_INPUT_LEN: Final = 1000

QUALITY_AUTO: Final = "auto"
QUALITY_LOSSLESS: Final = "lossless"
QUALITY_OPUS: Final = "opus"
QUALITY_CHOICES: Final = (QUALITY_AUTO, QUALITY_LOSSLESS, QUALITY_OPUS)

AUTO_CONTINUE_MIX: Final = "mix"
AUTO_CONTINUE_ARTIST: Final = "artist"
AUTO_CONTINUE_OFF: Final = "off"
AUTO_CONTINUE_CHOICES: Final = (AUTO_CONTINUE_MIX, AUTO_CONTINUE_ARTIST, AUTO_CONTINUE_OFF)
AUTO_CONTINUE_CASCADE_ARTIST_LIMIT: Final = 3
RESUME_POSITION_MAX_AGE_S: Final = 7200.0  # 2 hours (Yandex/Alexa-like position resume window for music)

REPEAT_OFF: Final = "off"
REPEAT_ONE: Final = "one"
REPEAT_ALL: Final = "all"
REPEAT_MODES: Final = (REPEAT_OFF, REPEAT_ONE, REPEAT_ALL)

ENQUEUE_REPLACE: Final = "replace"
ENQUEUE_NEXT: Final = "next"
ENQUEUE_ADD: Final = "add"
ENQUEUE_MODES: Final = (ENQUEUE_REPLACE, ENQUEUE_NEXT, ENQUEUE_ADD)

# Apertonodo API headers
API_KEY_HEADER: Final = "x-apertonodo-key"

# Validation patterns
STREAM_TOKEN_RE: Final = re.compile(r"^[A-Za-z0-9_-]{8,256}$")  # noqa: S105
GRANT_ID_RE: Final = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
SAFE_ARTWORK_KINDS: Final = frozenset({"cover", "photo"})
ALLOWED_ARTWORK_CONTENT_TYPES: Final = frozenset(
    {
        "image/jpeg",
        "image/jpg",
        "image/png",
        "image/webp",
        "image/gif",
    }
)

# Proxy limits and timeouts
PROXY_STREAM_PATH_PREFIX: Final = "/api/apertonodo/stream/"
PROXY_ARTWORK_PATH_PREFIX: Final = "/api/apertonodo/artwork/"
MAX_CONCURRENT_STREAMS: Final = 8
MAX_ARTWORK_BYTES: Final = 5 * 1024 * 1024  # 5 MiB
STREAM_CHUNK_SIZE: Final = 64 * 1024  # 64 KiB
STREAM_CONNECT_TIMEOUT: Final = 10.0
STREAM_READ_TIMEOUT: Final = 30.0
STREAM_FIRST_BYTE_TIMEOUT: Final = 12.0
STREAM_CHUNK_READ_TIMEOUT: Final = 12.0
STREAM_STALL_WINDOW_S: Final = 12.0
STREAM_MIN_BPS_LOSSLESS: Final = 45 * 1024  # 45 KB/s (~360 kbps) for FLAC/WAV
STREAM_MIN_BPS_LOSSY: Final = 14 * 1024  # 14 KB/s (~112 kbps) for MP3/AAC/M4A
STREAM_MIN_BPS_OPUS: Final = 6 * 1024  # 6 KB/s (~48 kbps) for Opus/OGG
API_TIMEOUT: Final = 20.0
PLAYBACK_TIMEOUT: Final = 35.0
PLAYBACK_INTERACTIVE_TIMEOUT: Final = 12.0
PLAYBACK_LAST_ITEM_TIMEOUT: Final = 22.0
RESOLVE_TOTAL_BUDGET_S: Final = 25.0
DEFAULT_STREAM_GRANT_TTL: Final = 3600  # 1 hour
MAX_STREAM_GRANT_TTL: Final = 6 * 3600  # 6 hours
ARTWORK_GRANT_TTL: Final = 24 * 3600  # 24 hours
MAX_GRANTS_PER_ENTRY: Final = 2000

# Queue behavior
MAX_CONSECUTIVE_SKIP: Final = 3
MIN_HISTORY_LISTEN_MS: Final = 30_000
MIN_PODCAST_DONE_DURATION_MS: Final = 15_000
PROGRESS_SAVE_INTERVAL_S: Final = 30.0
SEEK_WAIT_TIMEOUT_S: Final = 15.0
AUTO_ADVANCE_VERIFIED_PLATFORMS: Final = frozenset({"cast", "esphome", "dlna_dmr"})

# Coordinator polling
COORDINATOR_UPDATE_INTERVAL_S: Final = 300

# Services
SERVICE_PLAY_SEARCH: Final = "play_search"
SERVICE_PLAY_PLAYLIST: Final = "play_playlist"
SERVICE_PLAY_ARTIST: Final = "play_artist"
SERVICE_PLAY_ALBUM: Final = "play_album"
SERVICE_PLAY_PODCAST: Final = "play_podcast"
SERVICE_PLAY_AUDIOBOOK: Final = "play_audiobook"
SERVICE_NEXT_TRACK: Final = "next_track"
SERVICE_PREVIOUS_TRACK: Final = "previous_track"
SERVICE_SHUFFLE_QUEUE: Final = "shuffle_queue"
SERVICE_CLEAR_QUEUE: Final = "clear_queue"
SERVICE_SET_CURRENT_FAVORITE: Final = "set_current_favorite"
SERVICE_TRANSFER_PLAYBACK: Final = "transfer_playback"
SERVICE_RESUME_PLAYBACK: Final = "resume_playback"
SERVICE_SEEK: Final = "seek"
SERVICE_SET_REPEAT: Final = "set_repeat"
SERVICE_GET_NOW_PLAYING: Final = "get_now_playing"

# Intents
INTENT_PLAY_MUSIC: Final = "ApertonodoPlayMusic"
INTENT_PLAY_PODCAST: Final = "ApertonodoPlayPodcast"
INTENT_PLAY_AUDIOBOOK: Final = "ApertonodoPlayAudiobook"
INTENT_QUEUE_CONTROL: Final = "ApertonodoQueueControl"
INTENT_SEEK: Final = "ApertonodoSeek"
INTENT_NOW_PLAYING: Final = "ApertonodoNowPlaying"

# Events / Dispatcher signals
SIGNAL_QUEUE_UPDATED: Final = f"{DOMAIN}_queue_updated"
