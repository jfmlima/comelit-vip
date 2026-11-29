"""Constants for the Comelit ViP integration."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "comelit_vip"
MANUFACTURER: Final = "Comelit"

CONF_TOKEN: Final = "token"
CONF_WEB_PORT: Final = "web_port"
CONF_USER_SLOT: Final = "user_slot"
CONF_RTSP_PORT: Final = "rtsp_port"
CONF_RTSP_HOST: Final = "rtsp_host"
CONF_EXPOSE_STREAM: Final = "expose_stream"
CONF_RECORD_ON_RING: Final = "record_on_ring"
CONF_SNAPSHOT_ON_RING: Final = "snapshot_on_ring"
CONF_RECORD_SECONDS: Final = "record_seconds"
CONF_RECORD_PATH: Final = "record_path"
CONF_KEEPALIVE_INTERVAL: Final = "keepalive_interval"
CONF_RECONNECT_MAX: Final = "reconnect_max"
CONF_MONITOR_MODE: Final = "monitor_mode"
CONF_PROBE_INTERVAL: Final = "probe_interval"
CONF_CALL_BUDGET: Final = "call_budget"
# On a ring from an entrance, join the ring's call without answering and take
# a still, and a short clip if wanted. The ring holds the bus anyway.
CONF_PREVIEW_ON_RING: Final = "preview_on_ring"
CONF_PREVIEW_CLIP_SECONDS: Final = "preview_clip_seconds"
DEFAULT_PREVIEW_CLIP_SECONDS: Final = 5
MAX_PREVIEW_CLIP_SECONDS: Final = 30
RING_FILES_KEPT: Final = 40  # stills and clips of rings; older ones are deleted
EVENT_RING_PREVIEW: Final = "ring_preview"

# Saying something at the entrance, through the intercom's Assist satellite.
CONF_QUICK_REPLIES: Final = "quick_replies"
CONF_SPEAK_AUTO_ANSWER: Final = "speak_auto_answer"
CONF_TALK_GAIN: Final = "talk_gain"
DEFAULT_QUICK_REPLIES: Final = ("Ich komme gleich.", "Bitte legen Sie das Paket vor die Tür.", "Einen Moment bitte.")
DEFAULT_TALK_GAIN: Final = 100  # percent
MAX_QUICK_REPLIES: Final = 8
# A cleared field keeps what was stored, so that saving the form never wipes the replies. This line means none.
NO_QUICK_REPLIES: Final = "-"
SPEAK_MAX_SECONDS: Final = 30
# How long the satellite may converse with a visitor in one call.
CONF_CONVERSATION_SECONDS: Final = "conversation_seconds"
DEFAULT_CONVERSATION_SECONDS: Final = 60
MAX_CONVERSATION_SECONDS: Final = 85  # the panel ends a call about 90 s after the sound opened
# Responder: the satellite talks with a visitor by itself. Off unless the switch is on.
# Transcripts and speaker identification are opt-in each, and off by default.
CONF_LOG_LEVEL: Final = "log_level"
CONF_LOG_SUBSYSTEMS: Final = "log_subsystems"
CONF_CALL_COOLDOWN: Final = "call_cooldown"
DEFAULT_CALL_COOLDOWN: Final = 20
MAX_CALL_COOLDOWN: Final = 120
CONF_CAPTURE_DAYS: Final = "capture_days"
CONF_CAPTURE_MAX_MB: Final = "capture_max_mb"
CONF_CAPTURE_BUNDLE_HOURS: Final = "capture_bundle_hours"
CONF_TRACE_MINUTES: Final = "trace_minutes"
CONF_TRACE_FILE: Final = "trace_file"
DEFAULT_TRACE_MINUTES: Final = 30
# A live transcript of what the visitor says. Opt-in.
CONF_LIVE_TRANSCRIPT: Final = "live_transcript"
CONF_TRANSCRIPT_STT: Final = "transcript_stt"
CONF_TRANSCRIPT_VAD_MS: Final = "transcript_vad_ms"
CONF_TRANSCRIPT_INTERIM: Final = "transcript_interim"
CONF_TRANSCRIPT_CLOUD_OK: Final = "transcript_cloud_ok"
DEFAULT_TRANSCRIPT_VAD_MS: Final = 500
EVENT_TRANSCRIPT_SEGMENT: Final = "transcript_segment"
CONF_TRANSCRIPTS: Final = "transcripts"
CONF_TRANSCRIPT_DAYS: Final = "transcript_days"
DEFAULT_TRANSCRIPT_DAYS: Final = 30
CONF_SPEAKER_ID_URL: Final = "speaker_id_url"
TRANSCRIPT_DIRNAME: Final = "transcripts"
SPEAKER_SAMPLE_SECONDS: Final = 8  # of a visitor's first words, kept in memory for the comparison only
EVENT_TRANSCRIPT: Final = "conversation_transcript"
EVENT_SPEAKER: Final = "speaker_identified"
SERVICE_RING_ACTION: Final = "ring_action"
SERVICE_NOTE_VISITOR: Final = "note_visitor"
SERVICE_ENROLL_VOICE: Final = "enroll_voice"
SERVICE_DELETE_VOICES: Final = "delete_voices"
SERVICE_DELETE_TRANSCRIPTS: Final = "delete_transcripts"
SERVICE_CLEAR_HISTORY: Final = "clear_history"
MAX_TALK_GAIN: Final = 200
SERVICE_ANSWER: Final = "answer"
SERVICE_HANGUP: Final = "hangup"
SERVICE_SPEAK: Final = "speak"
SERVICE_QUICK_REPLY: Final = "quick_reply"
EVENT_SPOKEN: Final = "spoken"
# Self activation: a call Home Assistant places to see the entrance when
# nobody rang. It holds the shared bus, so it is off unless switched on, and
# even then only an explicit action starts one.
CONF_LIVE_VIEW: Final = "live_view"
CONF_LIVE_VIEW_SECONDS: Final = "live_view_seconds"
# Open the sound when the Live view switch calls the entrance: hear it, and
# talk. Only that switch does; a snapshot or a grab stays silent.
CONF_LIVE_VIEW_SOUND: Final = "live_view_sound"
# Ask the panel for its larger picture. What a panel sends then is its own
# matter; a 6741W is reported to send 640x240 fields. Off until tried.
CONF_VIDEO_HD: Final = "video_hd"  # before 0.3.3; read when no size is stored
CONF_VIDEO_SIZE: Final = "video_size"
CONF_VIDEO_FPS: Final = "video_fps"
CONF_VIDEO_BITRATE: Final = "video_bitrate"
# What a 6741W is known to give: 320x240, and 640x240 fields for the 800x480 request. The others are to be tried.
VIDEO_SIZES: Final = ["320x240", "640x240", "640x480", "800x480"]
DEFAULT_VIDEO_SIZE: Final = "320x240"
DEFAULT_VIDEO_FPS: Final = 16
VIDEO_BITRATES: Final = ["auto", "0", "512", "1000", "1024"]
CONF_DOOR_HOLD: Final = "door_hold_seconds"
CONF_DOOR_HOLD_INTERVAL: Final = "door_hold_interval"
MAX_DOOR_HOLD: Final = 30
DEFAULT_DOOR_HOLD_INTERVAL: Final = 3
EVENT_DOOR_HOLD_ENDED: Final = "door_hold_ended"
DEFAULT_LIVE_VIEW_SECONDS: Final = 30
MIN_LIVE_VIEW_SECONDS: Final = 10
MAX_LIVE_VIEW_SECONDS: Final = 120
# After the action, how long a viewer has to open the stream.
LIVE_VIEW_ARM_WINDOW: Final = 20.0

GRAB_SECONDS: Final = 10
GRAB_MAX_SECONDS: Final = 60
GRAB_INTERVAL: Final = 30.0  # at most one grab in this many seconds
SERVICE_GRAB_VIDEO: Final = "grab_video"
EVENT_VIDEO_GRABBED: Final = "video_grabbed"
# Seconds per minute the relay's own calls may hold the shared bus.
DEFAULT_CALL_BUDGET: Final = 45
MIN_CALL_BUDGET: Final = 5
MAX_CALL_BUDGET: Final = 60
# The address books from the last connection, kept in the entry so that the
# entities exist while the monitor is off the network.
CONF_PANEL_CACHE: Final = "panel_cache"

# How the monitor is installed, set by DIP switch S3-1 on a 6741W. In Building
# mode it draws 0.1 W in standby: the Wi-Fi is off until a call or a touch
# wakes it. In Kit mode (1.9 W) it stays on the network.
MODE_AUTO: Final = "auto"
MODE_BUILDING: Final = "building"
MODE_KIT: Final = "kit"
MODE_UNKNOWN: Final = "unknown"
MONITOR_MODES: Final = [MODE_BUILDING, MODE_KIT, MODE_UNKNOWN]

DEFAULT_PORT: Final = 64100
DEFAULT_WEB_PORT: Final = 8080
DEFAULT_WEB_PASSWORD: Final = "comelit"
DEFAULT_RTSP_PORT: Final = 8554
DEFAULT_RECORD_SECONDS: Final = 15
# Relative to hass.config.media_dirs["local"]; that is /media only in Docker.
DEFAULT_RECORD_DIRNAME: Final = "comelit_vip"

EVENT_RING: Final = "ring"
EVENT_INTERNAL_CALL: Final = "internal_call"
EVENT_CALL_ENDED: Final = "call_ended"
# The link came back after the monitor was off the network. A ring causes
# that, and so does a touch on the monitor's screen.
EVENT_PANEL_WOKE: Final = "panel_woke"
EVENT_FLOOR_CALL: Final = "floor_call"  # the bell at the flat door
EVENT_ANSWERED: Final = "answered"  # Home Assistant answered the ring
EVENT_ANSWERED_ELSEWHERE: Final = "answered_elsewhere"  # another station took the call
EVENT_MISSED_CALL: Final = "missed_call"  # the call ended and nobody here answered
# A door or actuator command went out, or failed. On the bus only.
EVENT_DOOR_RELEASED: Final = "door_released"
EVENT_TYPES: Final = [
    EVENT_RING,
    EVENT_FLOOR_CALL,
    EVENT_INTERNAL_CALL,
    EVENT_ANSWERED,
    EVENT_ANSWERED_ELSEWHERE,
    EVENT_MISSED_CALL,
    EVENT_CALL_ENDED,
]

CALL_IDLE: Final = "idle"
CALL_RINGING: Final = "ringing"
CALL_ANSWERED: Final = "answered"
CALL_LIVE_VIEW: Final = "live_view"
CALL_STATES: Final = [CALL_IDLE, CALL_RINGING, CALL_ANSWERED, CALL_LIVE_VIEW]

BUS_EVENT: Final = f"{DOMAIN}_event"

# First waits between reconnect attempts. Later ones double, up to the
# configured cap (CONF_RECONNECT_MAX), which also limits these.
RECONNECT_BACKOFF: Final = (5, 10, 20, 30)
DEFAULT_RECONNECT_MAX: Final = 30
# A monitor in Building mode is on the network only around a call, so a long
# backoff misses the call that woke it. While the link is down and the mode is
# not Kit, the port is tried at this pace instead. A try is a TCP connect and
# nothing more: the token is only sent once the port answers. Nothing of this
# reaches the bus.
PROBE_INTERVAL: Final = 3.0
MIN_PROBE_INTERVAL: Final = 1
MAX_PROBE_INTERVAL: Final = 30
# A call reported this soon after the link came back was probably ringing
# before it: the ring is what woke the monitor. Such a ring is marked late.
LATE_RING_WINDOW: Final = 10.0
MIN_RECONNECT_MAX: Final = 5
MAX_RECONNECT_MAX: Final = 600
# Consecutive UAUT refusals before reauth. The panel's response code for a
# slot held by another client is unknown; it may be the same as for a bad token.
AUTH_FAILURES_BEFORE_REAUTH: Final = 3
# Connection lifetime after which the backoff resets.
STABLE_CONNECTION: Final = 120.0
WATCHDOG_INTERVAL: Final = 60.0
# An idle panel sends nothing between calls. After this many seconds of
# silence it is asked for its server info, which is a cheap read. This is the
# default except in Kit mode; CONF_KEEPALIVE_INTERVAL overrides both.
KEEPALIVE_INTERVAL: Final = 240.0
# In Kit mode the monitor stays on the network, and regular traffic keeps its
# radio from dozing. In Building mode no traffic can: the Wi-Fi is powered down.
KIT_KEEPALIVE_INTERVAL: Final = 30.0
MIN_KEEPALIVE_INTERVAL: Final = 10
MAX_KEEPALIVE_INTERVAL: Final = 240

# The panel closing the connection this many times within this many seconds is
# a storm. It is not a rejected token; the usual cause is a second client on
# the same app user.
STORM_COUNT: Final = 3
STORM_WINDOW: Final = 120.0

# A button press with the link down reconnects at once, ignoring the backoff,
# and retries for this long. The command is never kept for later. In Building
# mode a panel that does not answer is asleep, so the press fails sooner.
ON_DEMAND_CONNECT: Final = 20.0
ON_DEMAND_CONNECT_BUILDING: Final = 5.0
ON_DEMAND_RETRY_GAP: Final = 1.0

# Registration lease, measured on a 6741W (firmware 2.1.3): the diagnostics
# page counts down from 3600 s, and at zero calls stop arriving on a
# connection that stays open.
REGISTRATION_TTL: Final = 3600.0
REGISTRATION_REFRESH: Final = REGISTRATION_TTL / 4
# Whether an in-band renewal extends the panel's lease is not confirmed, so a
# fresh connection is taken before the TTL runs out.
CONNECTION_MAX_AGE: Final = REGISTRATION_TTL - 600.0


def reconnect_delay(attempt: int, cap: float, steps: tuple[float, ...] = RECONNECT_BACKOFF) -> float:
    """Return the wait before reconnect attempt ``attempt`` (from 0): the steps, then doubling, never above ``cap``."""
    if attempt < len(steps):
        return min(steps[attempt], cap)
    # The exponent is bounded: a link can be down for days.
    return min(steps[-1] * 2 ** min(attempt - len(steps) + 1, 16), cap)
