# Feature matrix

What a Comelit 6741W (model id `MSVF`, firmware 2.1.3, Simplebus2) can do over
the ViP protocol on TCP 64100, and what this integration does with it.

Comelit publishes no protocol. Every row comes from public reverse engineering.
The sources are listed in [NOTICE](../NOTICE). Nothing here was tested against a
real panel by the authors of this fork. See [live-test-plan.md](live-test-plan.md).

Status values:

- **upstream**: already in `jfmlima/comelit-vip` at commit `787d1af`.
- **added**: implemented in this fork and tested against the fake panel.
- **not implemented**: documented, left out here. The note says why.
- **not possible**: the protocol or the hardware does not offer it.
- **unknown**: no public source documents it.

## The monitor's mode decides most of it

A 6741W is installed in one of two modes, set by DIP switch S3-1 on its back
(manual MT_6741, "Building mode, Kit mode"; datasheet 11979-6741w).

| | Building mode (S3-1 OFF) | Kit mode (S3-1 ON) |
|---|---|---|
| Standby power | 0.1 W | 1.9 W |
| Wi-Fi between calls | off. The monitor is not on the network. | on |
| Wakes on | a call on the bus, or a touch on its screen | always reachable |
| Answer calls from the app | yes | yes |
| Self activation (video without a ring) | no, by design | yes |
| Actuators | no, by design | yes |
| Needs | nothing extra | a power supply 1210, 1210A, 1209 or 4888C (rev 053 or later), and the unit count within its limits |

The integration reads the flag `pm-always-on` from the monitor's configuration
(`"sbc": {"pm-always-on": false}` on a monitor in Building mode). Off is taken
as Building mode, on as Kit mode. This reading is inferred from the name and
from one monitor. It is not documented. The option **Monitor mode** overrides it.

The column **Mode** below says where a feature works:

- **any**: in both modes, whenever the monitor is reachable.
- **call**: in both modes, but in Building mode only during a call or right
  after it, while the monitor is awake.
- **Kit**: in Kit mode only.

## Is there a way to wake a sleeping monitor?

No local one is documented.

| Mechanism | Local | Finding |
|---|---|---|
| A call on the bus (somebody rings) | yes | Wakes the monitor. This is the designed way. |
| A touch on the monitor's screen | yes | Wakes it. |
| Traffic to its IP address (ping, TCP SYN, UDP 24199) | yes | Does not wake it. The radio is powered down, so no frame reaches it. Observed on 2026-11-28: no answer for three minutes. |
| Wake on LAN, a UDP wake packet | yes | No source documents one. |
| Keep-alive traffic while it is awake | yes | Holds a monitor in Kit mode on the network. No source shows it holding a monitor in Building mode awake after a call. |
| Comelit cloud push | no | The monitor keeps its own cloud link (`viper-p2p`: MQTT and TURN settings in its configuration) and sends rings to the phones through it. The cloud does not wake the monitor; the bus call does. This integration makes no cloud call. |

So in Building mode Home Assistant is connected only around calls. The
integration tries the monitor's port every 3 seconds there, so that it is back
while the call still rings. Ring events are best effort in this mode. Kit mode
is the one to use for reliable events.

## Calls and events

| Capability | Protocol | Status | Mode | Notes |
|---|---|---|---|---|
| Entrance ring | inbound INVITE `0x0001`, tag `PP` | upstream | any | Event `ring`. In Building mode Home Assistant has to reconnect first, after the call woke the monitor. |
| Floor call (flat-door bell) | inbound INVITE, tag `FF` | added | any | Own event type `floor_call`. Upstream reports it as `internal_call`. |
| Other inbound call (intercom, unknown tag) | inbound INVITE | upstream | any | Event `internal_call`. |
| Call ended | RELEASE `0x000E` with a cause, or a timeout | upstream | any | Event `call_ended`. |
| Missed call | call ended and Home Assistant did not answer | added | any | Event `missed_call`. A call taken at the wall monitor can show as missed. |
| Answered elsewhere | RELEASE cause 10 | added | any | Cause 10 is documented for a wired monitor only. |
| Answer a ring | echo INVITE, CAPABILITIES `0x0003`, answer `0x000C` | added | any | Manual button only. Never automatic. |
| Hang up | RELEASE `0x000E` cause 0 | added | any | Manual button. Also when the last viewer of an answered call leaves. |
| Decline a ring | RELEASE during an unanswered ring | not possible | | The panel answers "busy" (cause 8). |
| Call log on the panel | none known | not possible | | The integration keeps the last 20 calls it saw, in a sensor attribute and in the diagnostics. |
| Stored video messages | none known | not possible | | No public source reads them. |
| Call another monitor (intercom call) | outbound INVITE to a monitor | unknown | | No source documents the media setup. Inbound intercom calls are reported. |

## Media

| Capability | Protocol | Status | Mode | Notes |
|---|---|---|---|---|
| Live video, own call ("self activation") | outbound INVITE, media request `0x0011` medium `0x14`, H.264 RTP inside TCP | upstream, now opt-in | Kit | Off by default. Starts only on an explicit action, 30 s limit, yields to a ring. See "Bus use" below. |
| Video grab on demand | the same call, recorded | added | Kit | Action `grab_video`. At most one per 30 s. Refused during a call. |
| Still picture | none | added | any | The last snapshot or a placeholder. Never a call. |
| Video during a ring, before answering | media request on the ring's own call | added | any | The ring preview. It does not answer. It starts no bus session of its own. |
| Video of an answered call | same, after the answer | added | any | |
| Audio from the entrance | media request medium `0x18`, voice status `0x0070` flag 1, G.711 A-law RTP PT 8 | added | any | Only after an answer. A 6741W sends none before. |
| Talk back | RTP PT 8, 160 bytes every 20 ms, in a TCP frame on the panel's media handle | added | any | ONVIF backchannel on the RTSP relay, as go2rtc uses it. Silence while idle. |
| Speak and listen at the entrance | Assist satellite; A-law both ways | added | any | During a ring or its call only. Announce, conversation with the pipeline, quick replies. |
| Sound on a call of our own | the answered-call order at call setup | added | Kit | With the Live view switch. Hear, talk, quick replies. Never a conversation of the satellite. |
| Voice status padding (MSVF) | body padded to 4 bytes | added | any | A test pins the 16 byte frame. |
| No empty DATA frame before the voice status (MSVF) | | added | any | The client never sends one. The fake panel refuses the voice status after one. |
| ACK in the panel's own tag | ACK with the flipped connection id | added | any | Also for the keep-alive probe and for frames of a connection that is gone. |
| Call lifetime | about 30 s without voice, about 90 s after voice on | added | any | The video request repeats every 15 s. Nothing known extends the panel's own limits, and an answered ring cannot be set up again once the panel ended it. |
| HD video | settings block in the video request | upstream | call | A 6741W sends 320x240 or 640x240 fields. |
| Several entrances | one relay path per entrance | upstream | call | |
| CCTV cameras (`rtsp-camera-address-book`) | RTSP URLs in the configuration | unknown | | ViP IP systems only. A Simplebus2 6741W has none. |

## Speaking, responder and debugging

| Capability | Status | Notes |
|---|---|---|
| Ring preview: picture and clip without answering | added | On by default. |
| Assist satellite: announce, conversation, question | added | Inside a ring's call only. |
| Quick replies | added | Buttons and an action. |
| Responder mode | added | Off by default. Never opens a door; refused in code. |
| Visitor classification from the picture | added | In the responder blueprint, through an AI task. |
| Transcripts | added | Opt-in. Satellite conversations only. |
| Speaker identification | added, experimental | Opt-in, local service only. |
| Releases of the entrance door by other flats | no evidence | Nothing known shows the monitor passing them on. The debug capture and `tools/capture_summary.py` settle it. |
| Holding a door open | added | Releases repeated for up to 30 s. The command has no duration. |
| Record of door releases | added | What Home Assistant sent. The panel confirms no door state. |
| Live transcript of the visitor | added | Opt-in. Any call with its sound open, through a local speech-to-text engine. |
| Notification with picture, clip and single-use buttons | added | Blueprint. |
| Log level, protocol trace, debug bundle | added | From the UI. |

## Bus safety

| Capability | Status | Notes |
|---|---|---|
| Media on any handle | added | The panel picks the handle. RTP on a handle nobody claimed belongs to the call. |
| No call loop | added | A call without video is not repeated. At most two restarts per viewer. |
| Call time per minute | added | 45 s by default, an option. |
| Cool-down after a failed or refused call | added | 30 s, doubling up to 10 minutes. |
| Hang up a call without media | added | After 5 s. |
| Clean end of a call | added | FIN after the panel's release. Late frames acknowledged. Late media dropped for 5 s. |
| Bus guard sensor and diagnostics | added | |

## Doors and outputs

| Capability | Protocol | Status | Mode | Notes |
|---|---|---|---|---|
| Door release, no call | `0x002D` on a connection of its own | upstream | call | A short command, no call setup. Checked against two independent implementations: same bytes. In Building mode the monitor is asleep outside calls, so this works only around a call. Some panels are set by the installer to release only during a conversation. |
| Door release with the link down | reconnect now, then the command | added | call | Kit mode: retries for 20 s. Building mode: fails after 5 s as "panel asleep". Never queued. |
| Door release during a ring | answer, `0x002D` on the call's connection, hang up | added | any | A door press during a ring does all three. The plain form is never sent during a ring: a 6741W closed the session on it. |
| Actuator during a ring | | not possible | | Refused with an error. Its command cannot go inside the call. |
| Actuators and extra relays | `0x0020` with module and output | upstream | Kit | The manual lists actuator control as a Kit mode function. |
| Door state or confirmation | none reliable | not possible | | A 6741W sends no confirmation inside a call. |

## Device and connection

| Capability | Protocol | Status | Mode | Notes |
|---|---|---|---|---|
| Model, firmware, MAC | UDP 24199 `INFO` | upstream | call | |
| Capability list | `server-info` on the INFO channel | added | call | In diagnostics. |
| Power management flag | `pm-always-on` in `get-configuration` | added | call | Binary sensor "Power management always on". Building or Kit is inferred from it. |
| Keep-awake | `server-info` after a silence | added | Kit | 30 s in Kit mode. 240 s otherwise, as upstream. It is answered by the monitor itself and starts nothing on the bus. |
| TCP keep-alive | socket options | added | any | A dead connection is noticed in about a minute. |
| Fast reconnect | 5, 10, 20, 30 s | added | Kit | The cap is an option. |
| Wake probe | a TCP connect every 3 s while the link is down | added | Building, unknown | Sends nothing until the port answers. Then registers first. Never touches the bus. |
| Late ring | a call within 10 s of a wake carries `late: true` | added | Building, unknown | Whether the panel hands a ring under way to a late registration is not documented. Best effort. |
| Wake event | `panel_woke` | added | Building, unknown | A touch on the screen causes it too. |
| Storm of closes by the panel | three within two minutes | added | any | Logged with its likely cause. Told apart from a rejected token. |
| Connection state, last connected | | added | any | Binary sensor and sensor, diagnostic. Counters in diagnostics. |
| Start while the monitor is asleep | address books kept in the config entry | added | any | The first setup needs the monitor awake. |
| Reconnect on demand | | added | any | Button, diagnostic. For an automation that knows the monitor just woke. |
| Face recognition events | `FRCG` channel notifications | not implemented | call | Documented for a 6741W. The monitor matches faces through the Comelit cloud. Left for later. |
| Do not disturb, mute, ringtone | none known | not possible | | |
| Create or delete app users | UAUT activation, FACT | not possible | | Left out on purpose. They write to the panel. |
| Cloud push registration | PUSH channel | not possible | | Left out on purpose. No cloud call. |

## Bus use

The Simplebus2 riser is shared with the other flats. A call occupies it.

| What the integration sends | Touches the bus | When |
|---|---|---|
| `access`, `get-configuration`, `server-info` (JSON channels UAUT, UCFG, INFO) | no. The monitor answers by itself. | at connect; `server-info` as keep-awake |
| Registration for calls (CTPP `0x0040` to the apartment's own address) | no | at connect, then every 15 minutes |
| Door release `0x002D`, actuator `0x0020` | yes, one short command | only on a button press |
| Own call to the entrance (self activation) | yes, for as long as it lasts | off by default; explicit start only; 30 s limit; 45 s per minute; ends when a ring comes in |
| Answering a ring, ring preview | no new session. The ring already holds the bus. | during a ring, when a viewer opens the stream or a button is pressed |
