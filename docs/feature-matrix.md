# Feature matrix

What a Comelit 6741W (model id `MSVF`, firmware 2.1.3, Simplebus2) can do over
the ViP protocol on TCP 64100, and what this integration does with it.

Comelit publishes no protocol. Every row comes from public reverse engineering.
The sources are listed in [NOTICE](../NOTICE). Nothing here was tested against a
real panel by the authors of this fork. See [live-test-plan.md](live-test-plan.md).

Status values:

- **upstream**: already in `jfmlima/comelit-vip` at commit `787d1af`.
- **added**: implemented in this fork and tested against the fake panel.
- **not possible**: the protocol or the hardware does not offer it.
- **unknown**: no public source documents it.

## Calls and events

| Capability | Protocol | Status | Notes |
|---|---|---|---|
| Entrance ring | inbound INVITE `0x0001`, tag `PP` | upstream | Event `ring`. |
| Floor call (flat-door bell) | inbound INVITE, tag `FF` | added | Own event type `floor_call` and own event entity. Upstream reports it as `internal_call`. |
| Other inbound call (intercom, unknown tag) | inbound INVITE | upstream | Event `internal_call`. |
| Call ended | RELEASE `0x000E` with a cause, or a timeout | upstream | Event `call_ended`. The fork adds `answered` and `duration`. |
| Missed call | call ended and Home Assistant did not answer | added | Event `missed_call`. A call answered on the wall monitor can also show as missed. See the README. |
| Answered elsewhere | RELEASE cause 10 | added | Event `answered_elsewhere`. Cause 10 is documented for a wired monitor only. |
| Answer a ring | echo INVITE, CAPABILITIES `0x0003`, SETUP_ACK `0x000C` | added | Manual button only. Never automatic. |
| Hang up | RELEASE `0x000E` cause 0 | added | Manual button. Also when the last viewer of an answered call leaves. |
| Decline a ring | RELEASE during an unanswered ring | not possible | The panel answers "busy" (cause 8). |
| Call log on the panel | none known | not possible | The fork keeps its own short log in a sensor attribute and in diagnostics. |
| Stored video messages | none known | not possible | No public source reads them. |
| Call another monitor (intercom call) | outbound INVITE to a monitor | unknown | No source documents the media setup. Inbound intercom calls are reported. |

## Media

| Capability | Protocol | Status | Notes |
|---|---|---|---|
| Live video, own call | outbound INVITE, media request `0x0011` medium `0x14`, H.264 RTP inside TCP | upstream | "Self activation". Per the 6741W manual it works in Kit mode only. In Building mode the panel may refuse it. |
| Video during a ring, before answering | media request on the ring's own call | added | The ring preview. It does not answer. |
| Video of an answered call | same, after SETUP_ACK | added | |
| Audio from the entrance | media request medium `0x18`, voice status `0x0070` flag 1, G.711 A-law RTP PT 8 | added | Extra `PCMA/8000` track on the RTSP relay. Only after an answer, or on an own call with sound. |
| Talk back | RTP PT 8, 160 bytes every 20 ms, in a TCP frame on the panel's media handle | added | ONVIF backchannel on the RTSP relay, as go2rtc uses it. |
| Voice status padding (MSVF) | body padded to 4 bytes | added | The CTP builder pads every body. A test pins the 16 byte frame. |
| Empty DATA frame before the voice status (MSVF) | must not be sent | added | The client never sends it. A test pins it. |
| ACK in the panel's own tag | ACK with the flipped connection id | added | Also for keep-alive probes and for frames of a connection that is gone. |
| Call lifetime | about 30 s without voice, about 90 s after voice on | added | The video request repeats every 15 s. When the panel ends a call and a viewer is still there, the relay calls again and keeps the sound. |
| HD video | settings block in the video request | upstream | A 6741W sends 320x240 or 640x240 fields. |
| Several entrances | one relay path per entrance | upstream | |
| CCTV cameras (`rtsp-camera-address-book`) | RTSP URLs in the configuration | unknown | ViP IP systems only. The list is shown in diagnostics. A Simplebus2 6741W has none. |
| UDP media | UDPM channel | not possible | Not needed. A 6741W plays talk-back only over TCP. |

## Doors and outputs

| Capability | Protocol | Status | Notes |
|---|---|---|---|
| Door release | `0x002D` on a connection of its own | upstream | Checked against two independent implementations. Same bytes. |
| Door release inside an answered call | `0x002D` on the call's connection | added | Used when Home Assistant answered the ring. The panel refuses the other form while a call is up. |
| Door release during a live view | hang up, release, call again | added | The panel takes no release while in a call with us. |
| Actuators and extra relays | `0x0020` with module and output | upstream | |
| Door state or confirmation | none reliable | not possible | A 6741W sends no confirmation inside a call. |

## Device and connection

| Capability | Protocol | Status | Notes |
|---|---|---|---|
| Model, firmware, MAC | UDP 24199 `INFO` | upstream | |
| Capability list | `server-info` on the INFO channel | added | In diagnostics. |
| Keep-alive | TCP keep-alive, probe after silence, registration renewal, connection recycle | upstream | The fork adds short TCP keep-alive timers. |
| Wake a sleeping Wi-Fi monitor | retry the connect for a while | added | A sleeping 6741W answers about 30 s after the first packet. |
| Connection state | | added | Binary sensor, diagnostic. |
| Face recognition events | `FRCG` channel notifications | added | Off by default. The monitor matches faces through the Comelit cloud by itself. Home Assistant makes no cloud call. |
| Do not disturb, mute, ringtone | none known | not possible | No public source shows these on the app protocol. |
| Create or delete app users | UAUT activation, FACT | not possible | Left out on purpose. They write to the panel. |
| Cloud push registration | PUSH channel | not possible | Left out on purpose. This integration makes no cloud call. |
