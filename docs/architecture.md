# Architecture

How the integration behaves, as diagrams drawn from the code. When a flow
changes, its diagram changes in the same pull request. CI renders every
diagram, so a broken one fails the build.

Names in the diagrams are the names in the code. The files:

| File | What it holds |
|---|---|
| `viper/session.py` | one TCP connection, channels, CTP connections, the ring, answer, hang up |
| `viper/call.py` | a call with an entrance: media channels, video and sound, talk-back |
| `viper/rtsp.py` | the RTSP relay and the bus guard |
| `hub.py` | the link supervisor, door presses, previews, calls of our own, speaking |
| `assist_satellite.py` | the entrance as an Assist satellite, conversations |
| `speaker_id.py`, `debug.py` | speaker identification, logs and the trace |

Loggers, all under `custom_components.comelit_vip`: `link`, `call`, `door`,
`media`, `rtsp`, `bus_guard`, `satellite`, `speaker_id`, `viper.wire`. Each
diagram names the logger that reports its transitions.

## 1. Link lifecycle

Logger `link`. One task, the supervisor, builds every connection.

```mermaid
stateDiagram-v2
    [*] --> Connecting: setup
    Connecting --> Authenticating: TCP 64100 open
    Connecting --> Down: refused or no answer
    Authenticating --> ReadingConfig: first connection
    Authenticating --> Registering: books known from before
    Authenticating --> AuthRefused: access not 200
    ReadingConfig --> Registering: UCFG get-configuration
    Registering --> Ready: CTPP and CSPB open, REGISTER 0x0040 answered 0x0041
    Registering --> Down: no answer
    Ready --> Ready: quiet for the keepalive interval, INFO server-info
    Ready --> Ready: registration 900 s old, REGISTER again
    Ready --> Connecting: connection 3000 s old and no call, planned recycle
    Ready --> Down: panel closed or network error
    Ready --> Down: keepalive or renewal unanswered
    Down --> Probing: mode Building or unknown, no storm
    Down --> Backoff: mode Kit, or storm
    Probing --> Connecting: every probe interval, 3 s
    Backoff --> Connecting: after 5, 10, 20, 30 s, doubling to the cap
    Down --> Connecting: a button press needs the link now
    AuthRefused --> Down: fewer than 3 refusals
    AuthRefused --> Reauth: 3 refusals in a row
    Reauth --> [*]: supervisor stops, user gives a token
    OfflineStart --> Down: entities built from stored books
    [*] --> OfflineStart: setup, monitor does not answer, books stored
```

- **Kit and Building.** `pm-always-on` true is taken as Kit, false as
  Building. Kit: keepalive after 30 s of silence, backoff when down.
  Building or unknown: keepalive after 240 s, and a plain TCP connect every
  3 s when down, because the monitor is on the network only around a call.
- **Storm.** Three closes by the panel within 120 s set the storm flag. It
  stops the probing and is logged with its likely cause. A connection that
  lasts 120 s clears it.
- **Wake.** A connection that follows an outage in a mode other than Kit
  fires `panel_woke`. A ring within 10 s of it carries `late: true`.
- **Registering before reading.** On every connection but the first the
  registration comes before the configuration is read again.

## 2. Call state machine

Logger `call`. A call the panel raises towards us.

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> Ringing: INVITE 0x0001 tag PP, event ring
    Idle --> FloorCall: INVITE tag FF, event floor_call
    Idle --> OtherCall: INVITE other tag, event internal_call
    Ringing --> Previewed: preview on ring, INVITE echo and capabilities sent
    Previewed --> AnsweredHere: Answer, door press, speak or conversation
    Ringing --> AnsweredHere: same, preview off
    AnsweredHere --> Talking: voice status 0x0070 on, sound both ways
    Talking --> HangingUp: Hang up, last viewer gone, or release after a door press
    AnsweredHere --> HangingUp: same
    HangingUp --> Ended: panel answers RELEASE with FIN
    Talking --> Ended: panel RELEASE 0x000E, its own time limit
    Ringing --> Ended: RELEASE cause 10, event answered_elsewhere
    Previewed --> Ended: RELEASE cause 10, event answered_elsewhere
    Ringing --> Ended: other cause or 120 s without release, event missed_call
    Previewed --> Ended: other cause or 120 s, event missed_call
    FloorCall --> Ended: release or 120 s, event missed_call
    OtherCall --> Ended: release or 120 s, event missed_call
    Ended --> Idle: event call_ended with cause, answered, duration
```

- An unanswered ring cannot be hung up from here.
- Release causes seen: 0 normal, 8 busy, 10 answered elsewhere.
- `sensor.*_call` shows `idle`, `ringing`, `answered`, or `live_view` for a
  call of our own.

## 3. Door release

Logger `door`. `hub.async_open`.

```mermaid
stateDiagram-v2
    [*] --> Pressed
    Pressed --> Joined: a press for this door is in flight
    Joined --> [*]: same result, nothing sent
    Pressed --> Refused: responder talking and no person pressed
    Pressed --> EnsureLink: otherwise
    EnsureLink --> Reconnecting: link down
    Reconnecting --> EnsureLink: up within 20 s, 5 s in Building mode
    Reconnecting --> Failed: not reachable, panel asleep in Building mode
    EnsureLink --> WaitCallOver: our hang-up is under way
    WaitCallOver --> Idle: call over, at most 5 s
    EnsureLink --> Idle: no call
    EnsureLink --> InRing: ring from an entrance, unanswered
    EnsureLink --> InCall: ring already answered here
    EnsureLink --> Refused: actuator, or a floor call, during a call
    Idle --> Sent: 0x002D or 0x0020 on its own connection, RELEASE cause 0
    Idle --> Failed: cause not 0, or no answer in 10 s
    InRing --> InCall: answer 0x000C, confirmed or 1.5 s
    InRing --> Failed: call ended while answering
    InCall --> Sent: 0x002D inside the call, no refusal in 0.4 s
    InCall --> Failed: call ended with a cause
    Sent --> [*]: event door_released ok
    Failed --> [*]: event door_released with error, notification
    Refused --> [*]: error, nothing sent
```

After `Sent` on the `InRing` path a background task hangs up 1.5 s later,
unless Answer was pressed meanwhile. `door_released` carries `path` (`idle`,
`idle_after_reconnect`, `ring`, `answered_call`), `ms` and `steps_ms`.

## 4. Bus guard

Logger `bus_guard`. `BusGuard` in `viper/rtsp.py`. It counts calls of our own.
A call that joins a ring is exempt: the ring holds the bus anyway.

```mermaid
stateDiagram-v2
    [*] --> Clear
    Clear --> InCall: a viewer and an allowed call
    Clear --> Tripped: the call could not be placed
    InCall --> Clear: viewers left, seconds recorded
    InCall --> Restarting: call ended with video, fewer than 2 restarts
    Restarting --> InCall: call again
    InCall --> Tripped: no media in 5 s, or released without video
    InCall --> Tripped: 45 s of call in the last 60 s used up
    InCall --> Tripped: ended a third time for one viewer
    Tripped --> Clear: cool-down over
    Tripped --> Tripped: next failure, cool-down doubles
```

The cool-down is 30 s, doubling with every failure in a row up to 600 s. A
call with video ends the row. While tripped the stream answers 503 and
`binary_sensor.*_bus_guard` is on.

## 5. Calls of our own: live view and grab

Logger `media`. Kit mode only, and only with the option Live view without a
ring. The switch **Live view** is the way to start one; `switch` state is the
state `Viewing` below.

```mermaid
stateDiagram-v2
    [*] --> Off
    Off --> Disarmed: option Live view without a ring on
    Disarmed --> Calling: switch Live view on, the hub holds the call
    Disarmed --> Armed: Start live view, Update snapshot, or grab_video
    Disarmed --> Disarmed: stream opened without a switch or a press, 503
    Armed --> Disarmed: no viewer within 20 s
    Armed --> Calling: a viewer opens the stream
    Calling --> Viewing: INVITE answered, media requested, timer set
    Calling --> Disarmed: panel busy, guard trips, switch stays off
    Viewing --> Viewing: a viewer joins or leaves, the timer does not move
    Viewing --> Disarmed: timeout, the number entity, capped by the bus guard
    Viewing --> Disarmed: switch off, or Hang up
    Viewing --> Disarmed: a ring comes in, we yield
    Viewing --> Disarmed: panel release, or no media
    Viewing --> Disarmed: last viewer gone for 2 s, only without the switch
```

Starting is refused in Building mode, while a call is up, and while the guard
is tripped. The timeout of a call is the value of `number.*_live_view_timeout`
at its start, and never more than the seconds of call the bus guard still
allows in that minute. `sensor.*_live_view_ends` holds the time it ends.
`grab_video` also refuses within 30 s of the last grab; it arms, records with
ffmpeg, and ends the session as soon as the clip is done.

With the option Sound in the live view, the call of the switch is set up with
sound: after the panel answered, audio request, voice status on, audio
request, video request. `Viewing` then carries sound both ways, and speaking
(section 7) uses this call. The sound ends with the call.

### Video on its way to a viewer

Logger `media`. `VideoGate` in `viper/h264.py`, then the relay.

```mermaid
flowchart TD
    P["RTP packet on any handle of the call"] --> A{"audio payload type?"}
    A -- yes --> AU["sound track, if the call has its sound open"]
    A -- no --> S{"source locked?"}
    S -- no --> K0{"starts a key frame?"}
    K0 -- no --> D0["dropped, counted"]
    K0 -- yes --> L["lock this source: handle and SSRC"]
    S -- yes --> O{"same source?"}
    O -- no --> D1["dropped: a second stream is not mixed in"]
    O -- yes --> Q{"sequence number as expected?"}
    L --> Q
    Q -- no --> W["gap: wait for a key frame, ask for video again"]
    Q -- yes --> G{"waiting for a key frame?"}
    W --> G
    G -- "yes, and this is none" --> D2["dropped until the next key frame"]
    G -- "no, or this starts one" --> F["queue to the relay"]
    F --> V{"viewer has had a key frame in this call?"}
    V -- no --> KV{"starts a key frame?"}
    KV -- no --> D3["not sent to this viewer yet"]
    KV -- yes --> PS["parameter sets first, if the packet lacks them"]
    PS --> OUT["sent, with the viewer's own sequence numbers and clock"]
    V -- yes --> OUT
```

## 6. Ring preview and clip

Logger `media`. `hub._ring_preview`.

```mermaid
stateDiagram-v2
    [*] --> Waiting: ring from an entrance, preview on
    Waiting --> Joining: 1 s
    Joining --> Reading: relay joins the ring, ffmpeg reads the relay
    Joining --> [*]: folder not allowed, or the ring is over
    Reading --> Picture: first complete JPEG, still set, event ring_preview picture
    Reading --> [*]: ring ended before a picture
    Picture --> Clip: clip seconds over, event ring_preview clip
    Picture --> [*]: clip length 0
    Picture --> Clip: ring ended, clip cut short but valid
    Clip --> [*]
    Reading --> VoiceOnSameChannels: Answer pressed
    Picture --> VoiceOnSameChannels: Answer pressed
    VoiceOnSameChannels --> Picture: sound arrives
    VoiceOnSameChannels --> Rejoined: no sound in 4 s, call closed and joined again
    Rejoined --> Picture
```

## 7. Speaking, quick replies and conversations

Logger `satellite`. The Assist satellite.

```mermaid
stateDiagram-v2
    [*] --> Checking: announce, speak, quick reply
    Checking --> Refused: no ring and no live view, a floor call, or unanswered and not allowed
    Checking --> LiveCall: no ring, the live view is up
    LiveCall --> Rendering: its sound is open, or is opened now
    Checking --> Rendering: pipeline text-to-speech, or the sound given
    Rendering --> Converting: ffmpeg to A-law 8 kHz
    Converting --> Refused: conversion failed
    Converting --> Answering: ring unanswered and answering allowed
    Converting --> Joining: ring already answered
    Answering --> Joining
    Joining --> Sending: call has its sound open
    Converting --> Sending: on the live view's call
    Joining --> Refused: sound did not open in 6 s
    Sending --> Done: all frames sent, event spoken
    Sending --> Done: call ended, cut short
    Refused --> [*]: error
    Done --> [*]
```

A conversation (`start_conversation`, `ask_question`) and the responder:

```mermaid
stateDiagram-v2
    [*] --> Checking
    Checking --> Refused: nobody rings, also when a live view is up
    Checking --> Refused: unanswered ring and Responder mode off
    Checking --> Opening: conversation_active set, door refusals start
    Opening --> Listening: opening line said
    Listening --> Thinking: pipeline heard a sentence
    Listening --> Ending: nothing heard, or no sound for 5 s
    Thinking --> Identifying: first sentence and speaker identification on
    Identifying --> Replying: name or unknown, sample dropped
    Thinking --> Replying: otherwise
    Replying --> Listening: reply said
    Replying --> Ending: ask_question wanted one answer
    Listening --> Ending: time limit, 60 s
    Listening --> Ending: call ended, a resident took it or the panel released
    Thinking --> Ending: pipeline error
    Ending --> [*]: conversation_active cleared, event conversation_transcript, files if opted in
    Refused --> [*]
```

## 8. Live transcript

Logger `satellite`, lengths and times only. `transcript.py`.

```mermaid
stateDiagram-v2
    [*] --> Off
    Off --> Idle: option on, engine local or allowed
    Idle --> CallOpen: ring or live view with sound starts, engine woken with silence
    CallOpen --> Listening: sound frames arrive, noise level followed
    Listening --> Speaking: a frame louder than the noise, stream to the engine opened with 200 ms of pre-roll
    Speaking --> Speaking: frame streamed as it arrives
    Speaking --> Speaking: every 1.5 s an interim transcription, attribute partial
    Speaking --> Finishing: pause of 500 ms, or 10 s reached
    Finishing --> Listening: engine answers, turn added, event transcript_segment
    Listening --> Listening: we say something, turn wir added from the known text
    CallOpen --> Paused: the satellite converses, its pipeline hands over the visitor's text
    Paused --> Listening: conversation over
    Listening --> Kept: call ends
    Speaking --> Kept: call ends, the open utterance is finished first
    Kept --> Idle: turns stored with the history, last transcript sensor updated
```

## 9. Holding a door open, and the pause after a call

Logger `door`. A hold is pulses, never a held relay.

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> Releasing: press
    Releasing --> Idle: failed, or hold is 0, or the bus guard is tripped
    Releasing --> Holding: first release accepted, hold above 0
    Holding --> Holding: every 3 s one more release, by the cheapest valid path
    Holding --> Holding: a ring is up and not answered, release skipped
    Holding --> Holding: press again, the time starts again
    Holding --> Idle: time up, or the longest hold reached
    Holding --> Idle: stop button
    Holding --> Idle: the panel refuses, or the link is down, or the bus guard trips
```

Logger `link` and `bus_guard`. After a call of our own.

```mermaid
sequenceDiagram
    participant HA as Home Assistant
    participant P as Panel
    HA->>P: voice status off, stop audio, if the sound was open
    HA->>P: RELEASE with FIN
    Note over HA: the connection stays routed for 90 s, the pause of 20 s starts
    P-->>HA: frames on the old call, if any
    HA->>P: ACK in the panel's numbers, FIN for its end of the call
    Note over HA: each such frame puts the next call off by 5 s
    HA->>P: next call, only after the pause
    P-->>HA: RELEASE busy within 90 s
    Note over HA: no strike for the bus guard, the pause starts again
```

## Protocol exchanges

Logger `viper.wire` for the frames. Every frame is
`00 06, length u16le, handle u16le, 00 00, payload`. A CTP packet inside the
CTPP channel is `flags, 0x18, connection, seq, ack, length u16be, body, pad,
FF FF FF FF, source, destination`.

### Connect, authenticate, register

```mermaid
sequenceDiagram
    participant HA as Home Assistant
    participant M as Monitor
    HA->>M: TCP connect 64100
    HA->>M: open channel UAUT
    M-->>HA: open ack
    HA->>M: UAUT access with user-token
    M-->>HA: response-code 200
    HA->>M: close UAUT
    opt first connection
        HA->>M: open UCFG, get-configuration addressbooks all
        M-->>HA: apartment address, entrances, doors, actuators, pm-always-on
    end
    HA->>M: open CTPP with our address, open CSPB
    HA->>M: CTP SYN 0xC0, REGISTER 0x0040
    M-->>HA: CTP DATA, REGISTER_RESPONSE 0x0041
    HA->>M: CTP FIN
    Note over HA,M: registered, calls are delivered here
    opt every connection after the first
        HA->>M: UCFG get-configuration again
    end
```

### Keepalive

```mermaid
sequenceDiagram
    participant HA as Home Assistant
    participant M as Monitor
    Note over HA,M: nothing received for the keepalive interval
    HA->>M: open INFO, server-info
    M-->>HA: model, version, capabilities
    HA->>M: close INFO
    Note over HA,M: answered by the monitor itself, nothing on the bus
    Note over HA,M: no answer in 10 s means reconnect
```

### A ring: INVITE, acknowledgement, sequence numbers

```mermaid
sequenceDiagram
    participant E as Entrance panel
    participant M as Monitor
    participant HA as Home Assistant
    E->>M: call on the bus
    M->>HA: CTP SYN, INVITE 0x0001, seq s, ack a, tag PP or FF
    Note over HA: our first sequence number is a, the INVITE's ack field
    HA-->>M: CTP ACK, ack s+1
    M->>HA: CTP DATA, CAPABILITIES 0x0003
    HA-->>M: CTP ACK
    Note over HA: event ring or floor_call
    opt preview on ring, entrance call
        HA->>M: DATA seq a, INVITE echoed
        HA->>M: DATA seq a+1, CAPABILITIES 49 00 27
    end
    opt after 20 s unanswered
        M->>HA: empty DATA, a keep-alive probe
        HA-->>M: ACK with the same ack number
    end
```

### Video request and media handles

```mermaid
sequenceDiagram
    participant HA as Home Assistant
    participant M as Monitor
    HA->>M: open UDPM
    HA->>M: open RTPC, handle A, for audio
    HA->>M: open RTPC, handle V, for video
    Note over HA: handlers set on A, V, V+1, and a sink for any other handle
    HA->>M: MEDIA_REQUEST 0x0011, medium 0x14 video, handle V, settings
    M->>HA: RTP H.264 on handle V+1, or on a handle of its choice
    loop every 15 s
        HA->>M: MEDIA_REQUEST video again
    end
    Note over HA: no media for 5 s, or none at the start, ends the call
```

### Panel release

```mermaid
sequenceDiagram
    participant HA as Home Assistant
    participant M as Monitor
    M->>HA: CTP DATA, RELEASE 0x000E with a cause byte
    HA-->>M: CTP ACK
    HA->>M: CTP FIN, not a second RELEASE
    HA->>M: close the media channels
    Note over HA: handles muted for 5 s, late media is dropped
    opt the panel sends on that connection again
        M->>HA: DATA on the old connection
        HA-->>M: ACK with its connection id flipped and its numbers
    end
```

### Door release during a ring

```mermaid
sequenceDiagram
    participant U as User
    participant HA as Home Assistant
    participant M as Monitor
    U->>HA: press the door button
    Note over HA: INVITE echo and CAPABILITIES went out when the ring came
    HA->>M: DATA, answer 0x000C
    M-->>HA: 0x000C, or nothing for 1.5 s
    Note over HA: event answered
    HA->>M: DATA, OPEN_DOOR 0x002D, door address, relay
    Note over HA: 0.4 s without a refusal, event door_released, press returns
    Note over HA,M: 1.5 s later, unless Answer was pressed
    HA->>M: DATA and FIN 0x60, RELEASE 0x000E cause 0
    M-->>HA: RELEASE, FIN
    Note over HA: event call_ended
```

### Answer, sound and the backchannel

```mermaid
sequenceDiagram
    participant C as go2rtc or card
    participant R as RTSP relay
    participant HA as Home Assistant
    participant M as Monitor
    C->>R: DESCRIBE with Require onvif backchannel
    R-->>C: SDP video, audio PCMA, backchannel sendonly
    C->>R: SETUP track 0, 1, 2 and PLAY
    R->>HA: join the ring, preview
    HA->>M: MEDIA_REQUEST video
    M->>HA: RTP H.264
    HA->>R: video
    R->>C: track 0
    Note over HA: Answer pressed
    HA->>M: answer 0x000C
    M->>HA: opens RTPC of its own, MEDIA_REQUEST audio naming handle T
    HA->>M: MEDIA_REQUEST 0x0011 medium 0x18 audio, handle A
    HA->>M: VOICE_STATUS 0x0070, entrance address, flag 1, padded to 16
    HA->>M: MEDIA_REQUEST audio again, MEDIA_REQUEST video
    M->>HA: RTP PCMA pt 8 on handle A
    HA->>R: sound
    R->>C: track 1
    C->>R: microphone RTP on the backchannel
    R->>HA: talk
    HA->>M: RTP PCMA, 160 bytes every 20 ms, TCP frame on handle T
    Note over HA,M: silence is sent while nobody talks
```

### The responder

```mermaid
sequenceDiagram
    participant M as Monitor
    participant HA as Integration
    participant B as Blueprint
    participant AI as AI task
    participant P as Assist pipeline
    participant S as Speaker id service
    participant Ph as Phone
    M->>HA: ring
    HA->>B: event ring
    Note over B: Responder mode on, wait the answer delay
    alt a resident answered
        M->>HA: RELEASE cause 10
        Note over B: call sensor not ringing, stop
    else still ringing
        opt classification on
            B->>AI: generate_data with the camera still
            AI-->>B: category
            B->>HA: note_visitor category
        end
        B->>HA: assist_satellite.start_conversation, instructions and context
        HA->>M: answer, sound opened
        HA->>M: opening line as talk-back
        loop until silence, call end or 60 s
            M->>HA: visitor sound, A-law
            HA->>P: PCM 16 kHz
            P-->>HA: text heard, reply text, reply sound
            opt first sentence, speaker identification on
                HA->>S: WAV of the first words
                S-->>HA: name and confidence, or unknown
                Note over HA: sample dropped, event speaker_identified
            end
            HA->>M: reply as talk-back
        end
        Note over HA: door commands without a person are refused all along
        HA->>M: hang up when nobody watches
        HA->>B: event conversation_transcript, text only if opted in
        B->>Ph: summary
    end
```

## The notification blueprint

`blueprints/automation/comelit_vip/ring_notification.yaml`.

```mermaid
flowchart TD
    R["event ring, entrance"] --> G{"seconds since last ring below the minimum?"}
    G -- yes --> X["nothing, and nothing for its picture, clip or end"]
    G -- no --> N1["notify, tag comelit-ring-ID, text and buttons, time-sensitive"]
    P["event ring_preview picture, with a picture URL"] --> G2{"same gap rule"}
    G2 -- passes --> N2["same tag, image added, no second alert"]
    C["event ring_preview clip, with a clip URL"] --> G2
    G2 -- passes --> N3["same tag, video added, no second alert"]
    E["event call_ended"] --> K{"kind PP, a ring id, and the gap rule passes?"}
    K -- no --> X2["nothing: flat door bell, other calls, unannounced rings"]
    K -- yes --> N4["same tag, buttons removed: answered, taken at the monitor, or nobody opened"]
    FL["event floor_call"] --> FQ{"flat door bell wanted?"}
    FQ -- yes --> FN["notify, tag comelit-floor, text only"]
    T["mobile_app_notification_action"] --> Q{"CVIP, entry, ring id, action?"}
    Q -- no --> X3["nothing"]
    Q -- yes --> A["comelit_vip.ring_action for that entry"]
    A --> V{"ring id is the ring that is up, and the action unused?"}
    V -- no --> F["refused, nothing done"]
    V -- yes --> D{"open_door while the responder talks?"}
    D -- yes --> F
    D -- no --> O["answer, open door, hang up or quick reply, once"]
```

The buttons carry the ring's id. The integration, not the automation, decides
whether a tap still counts: only while that ring's call is up, and once per
action. So a restart of Home Assistant loses nothing, and a tap on an old
notification does nothing.

## Entities and events

Which transition changes what. Bus events are all `comelit_vip_event` with a
`type`.

```mermaid
flowchart LR
    subgraph Link
        L1["connected or lost"] --> E1["binary_sensor connection, sensor last_connected"]
        L2["back after an outage"] --> E2["event entity panel_woke, bus panel_woke"]
        L3["configuration read"] --> E3["binary_sensor power_management_always_on"]
    end
    subgraph Call
        C1["INVITE"] --> F1["event entity doorbell, bus ring, floor_call or internal_call"]
        C1 --> F2["sensor call ringing, sensor last_ring"]
        C2["answered here"] --> F3["bus answered, sensor call answered"]
        C3["call over"] --> F4["bus missed_call or answered_elsewhere, then call_ended"]
        C3 --> F5["sensor call idle, sensor last_missed"]
    end
    subgraph Media
        M1["preview picture"] --> G1["camera still, bus ring_preview picture"]
        M2["preview clip"] --> G2["bus ring_preview clip"]
        M3["grab done"] --> G3["event entity video_grabbed, bus video_grabbed"]
        M4["guard trips or clears"] --> G4["binary_sensor bus_guard"]
        M5["call of our own starts or ends"] --> G5["switch live_view, sensor live_view_ends, sensor call live_view"]
    end
    subgraph Actions
        A1["door press done"] --> H1["bus door_released"]
        A2["something said"] --> H2["bus spoken"]
        A3["conversation over"] --> H3["bus conversation_transcript, switch responder_mode attributes"]
        A4["voice compared"] --> H4["bus speaker_identified"]
        A6["utterance transcribed, or something said"] --> H6["sensor live_transcript, bus transcript_segment"]
        A7["call with a transcript over"] --> H7["sensor last_transcript"]
        A5["satellite state"] --> H5["assist_satellite entity idle, listening, processing, responding"]
    end
```
