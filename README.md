# Comelit ViP Intercom for Home Assistant

Local control of a Comelit ViP or SimpleBus video door entry system. It speaks
the native ViP protocol on your own network, TCP port 64100. No cloud, no
Comelit account, no polling.

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![CI](https://img.shields.io/github/actions/workflow/status/MaxRink/comelit-vip/ci.yml?label=CI)](https://github.com/MaxRink/comelit-vip/actions/workflows/ci.yml)
[![HACS: custom](https://img.shields.io/badge/HACS-custom-orange.svg)](https://hacs.xyz)

This is a fork of [jfmlima/comelit-vip](https://github.com/jfmlima/comelit-vip).
It adds answering, two-way sound, the picture of a ring, door release during a
ring, a guard for the shared bus, and handling of a monitor that sleeps. The
domain is still `comelit_vip`, so an existing entry keeps working. See the
[changelog](CHANGELOG.md), the [feature matrix](docs/feature-matrix.md), the
guide to [two-way talk](docs/two-way-talk.md), the
[architecture](docs/architecture.md) with state and sequence diagrams of every
flow, the upgrade notes for [0.3.0](docs/upgrade-0.3.0.md) and
[0.3.1](docs/upgrade-0.3.1.md) and [0.3.2](docs/upgrade-0.3.2.md), and the
[live test plan](docs/live-test-plan.md). The additions were tested against a
fake panel, not yet against a real one.

## Entities

| Entity | What it does |
|---|---|
| `button.*` | One per entry in the panel's door and actuator address books. Fires the relay. Reconnects first if the link is down. A door button pressed during a ring answers it, releases inside the call and hangs up. |
| `button.*_answer` | Answers the ring from an entrance. |
| `assist_satellite.*_entrance` | The entrance as an Assist satellite: announce, start a conversation, ask a question. |
| `select.*_assistant`, `select.*_finished_speaking_detection` | The satellite's pipeline, and how long a pause ends a sentence. |
| `switch.*_responder_mode` | Lets the satellite answer a ring for a conversation. Off by default. |
| `button.*` (quick replies) | One per quick reply. Says it at the entrance during a ring or call. |
| `button.*_hang_up` | Hangs up the call Home Assistant answered or placed. |
| `event.*_doorbell` | `ring` for a visitor at an entrance panel, `floor_call` for the bell at your flat door, `internal_call` for any other call. Then `answered` if Home Assistant took it. At the end `missed_call` or `answered_elsewhere` if it did not, and always `call_ended`. Also on the bus as `comelit_vip_event`. |
| `sensor.*_call` | `idle`, `ringing`, `answered` or `live_view`. Its attribute `recent_calls` holds the last 20 calls. |
| `sensor.*_last_ring`, `sensor.*_last_missed_call` | When a visitor last rang, and when a call was last missed. |
| `camera.*_entrance` | One per entrance panel. Shows the last still, or a grey placeholder. Its stream works during a ring, and after **Start live view**. |
| `switch.*_live_view`, `number.*_live_view_timeout`, `sensor.*_live_view_ends` | Camera on and off outside a ring, its timeout, and when it ends. Needs the option. |
| `button.*_start_live_view` | One per entrance panel. Allows one call to the entrance for the next 20 seconds. Needs the option. |
| `button.*_update_snapshot` | One per entrance panel. Takes a fresh still. This places a call. Needs the option. |
| `button.*_grab_video` | Records a 10 second clip and a still. This places a call. Needs the option. |
| `event.*_video_grabbed` | Fires when a clip was grabbed. Carries its paths. |
| `event.*_panel_woke` | Fires when the monitor is back on the network after being off it. |
| `binary_sensor.*_connection` | The link to the monitor. Diagnostic. |
| `binary_sensor.*_power_management_always_on` | The monitor's `pm-always-on` flag. Off means it sleeps between calls. Diagnostic. |
| `sensor.*_last_connected` | When the link last came up. Diagnostic. |
| `number.*_speaking_volume` | Volume of everything said at the entrance, 0 to 200 %. |
| `button.*_reconnect` | Reconnects now. Diagnostic. |
| `select.*_log_level`, `switch.*_protocol_trace`, `button.*_capture_debug_bundle` | See [Debugging](#debugging). |
| `binary_sensor.*_bus_guard` | On while calls to the entrance are refused to spare the shared bus. Diagnostic. |

It can also record a clip on each ring. The panel's own stored recordings
cannot be read over the protocol.

### Which calls count as somebody at the door

`ring` is a visitor at an entrance panel. `floor_call` is the bell outside your
flat door. Any other call, for example from another flat, is `internal_call`.

On a two wire system bridged by the monitor, a floor call and a visitor arrive
with the same addresses, both naming the entrance panel as their origin. They
differ by a two byte tag in the call setup: `PP` for an entrance panel, `FF`
for the floor call (*fuoriporta*). The tag is on every event as `kind`, and an
entrance call also carries the panel's name in `entrance`.

### How a call ended

| Event | Meaning |
|---|---|
| `answered` | Home Assistant answered: the **Answer** button, or a door button pressed during the ring. |
| `answered_elsewhere` | The call ended with cause 10. A wired monitor showed that when the wall monitor took the call. Whether a 6741W sends it is not known. |
| `missed_call` | The call ended and Home Assistant did not answer it, with any other cause. A call somebody took at the wall monitor shows up here if the panel does not say so. |
| `call_ended` | Always, last. With `answered`, `duration` and `cause`. |

The panel keeps no call log that can be read. `recent_calls` is what this
session saw since Home Assistant started.

### Safety of the door buttons

- Doors and actuators are buttons. A button needs a press. They are not locks:
  an "unlock everything" automation or voice command does not reach them.
- They carry the entity category *configuration*. Home Assistant does not
  expose such entities to Assist, Google Assistant or Alexa by default, and
  leaves them out of automatically generated dashboards. Put them on a
  dashboard yourself, best with a confirmation.
- Do not expose them to a voice assistant. Anyone who can be heard through a
  window could open your door.
- Nothing in this integration opens a door or answers a call by itself.

## Not included

- **The panel's stored video messages.** No known way to read them.
- **Calling another flat's monitor.** Not documented anywhere.
- **Do not disturb, mute, ringtones.** The app protocol does not show them.
- **Face recognition events.** Documented, not implemented.
- **Creating app users.** On purpose: it writes to the panel.

## Hardware

Written against a **Comelit 6741W** Mini hands free Wi-Fi monitor, model `MSVF`
on firmware 2.1.3, on a SimpleBus system with one entrance panel. The 6701W,
6742W, 6842W and the 1456 gateways speak the same protocol; the door and
configuration parts are shared with other projects running on them. Ring
events and video are only confirmed on the Mini and 6701W. A 1456B building
gateway is reported to open doors but not to stream.

## Give Home Assistant its own user

The panel keeps a list of app users, one per device, each with its own 32
character token. **Home Assistant needs a slot of its own.** If it shares the
token your phone uses, the panel delivers each call to only one of them, and
the phone may get no notification and be unable to answer.

Add a user from the panel's web interface at `http://<panel>:8080/`:

1. Log in with the installer password, `comelit` from the factory.
   **Change it if it still is `comelit`.** With it, anyone on your network can
   download every user's token, and a token opens the door.
2. Open the **Users** page. Slot 1 is usually your phone, marked `Apps` and
   `Activated`. The rest are `Not Activated`. A 6741W has fifteen.
3. Press the activation code button on an empty slot. A six character code
   appears.
4. Redeem it with the Comelit app on a spare phone or tablet, then point this
   integration at that slot.

To list the users, setup downloads the panel's configuration backup with the
installer password; that archive holds every slot's token. Only the token for
the slot you pick is stored. Nothing is written back to the panel: this
integration adds, deletes and disables nothing.

**Undoing it.** The Users page deletes a pending activation code, and the
panel's Setup menu has *User management* to delete or disable a registered
device. Two actions there cannot be undone and this integration never performs
them: *reset user*, which removes a device's activation, and *unlink device* on
the Device Info page, which cuts the panel off from your Comelit cloud account.

### Why the FACT shortcut is not used

The protocol's `FACT` channel has an undocumented, unauthenticated command that
issues a token for an email address. What it does to an occupied slot is not
known, and in the one public implementation it originally ran right after a
command that deletes every registered user.

## Install

1. In HACS, add this repository as a custom repository of type **Integration**:
   `https://github.com/MaxRink/comelit-vip`
2. Install **Comelit ViP Intercom** and restart Home Assistant.
3. **Settings > Devices & services > Add integration > Comelit ViP Intercom**.

You need the panel's address and its installer password. Setup lists the app
users it finds and asks which one to use, even when it finds only one (on a
fresh panel that one is your phone). If you already hold a token for a spare
slot, paste it and leave the password empty.

If the intercom rejects the token three times in a row, Home Assistant asks
for a new one. The first refusals are logged with the panel's response code,
because a refusal can also mean another client holds the same slot. The
reauthentication prompt changes only the token; the address stays as it is.

## During a ring

Opening the door while a visitor rings is what a door button is mostly for.
The panel does not take a plain door release then. Some panels refuse it as
busy. A 6741W on firmware 2.1.3 in Kit mode closed the whole connection.

So a press on a door button during a ring from an entrance does what the
Comelit app does:

1. it answers the ring,
2. it releases the door inside that call,
3. it hangs up about two seconds later.

Answering makes Home Assistant the station that took the call: the wall
monitor and the phones stop ringing. That happens only on your press. Nothing
in this integration answers a ring by itself, and nothing opens a door by
itself.

What is refused during a ring, with an error and nothing sent:

- an actuator button. An actuator has a command of its own that cannot go
  inside the call.
- a door button during a floor call or another call that is not from an
  entrance.

Press again when the call is over.

### How long a press takes

A press is done when the command is out. Pressing again while it is on its way
sends nothing more: the second press joins the first.

| When | What a press does | What it waits for |
|---|---|---|
| Nobody rings | one command on a connection of its own | the panel's answer to it |
| During a ring | answer, then release inside the call | the panel confirming the answer, at most 1.5 s, then 0.4 s for a refusal |
| In a call you answered | release inside the call | 0.4 s for a refusal |
| Link down | reconnect, then as above | the reconnect |

The integration replies to a ring the moment it arrives, without answering,
so that a press does not have to start there. Each press fires
`comelit_vip_event` with `type: door_released`, `ok`, `path` and `ms`, and
`steps_ms` with the time of each step. The diagnostics list the last 20
presses under `door_presses`.

About every 50 minutes the integration replaces its connection to take a
fresh registration lease. That shows as a reconnect without a disconnect, and
is counted as `planned_recycles`. It takes a second or two. A press in that
moment waits for it. It is skipped while a call is up.

The buttons **Answer** and **Hang up** do just that. An answered call in which
you press a door button stays up until you hang up or the panel ends it. A
ring that nobody here answered cannot be hung up from here: it belongs to the
other stations too.

When the panel closes the connection, the log names the last command sent
before it and whether a call was up. The same is in the diagnostics.

## Building mode, Kit mode and a sleeping monitor

A 6741W is installed in Building mode or in Kit mode, by DIP switch S3-1 on its
back. The mode decides whether Home Assistant can reach it at all.

- **Building mode** (0.1 W in standby). The monitor switches its Wi-Fi off
  between calls. A call on the bus or a touch on its screen wakes it. Nothing
  sent over the network wakes it. Door release and video work only during a
  call or right after it. Self activation and actuators are not available.
- **Kit mode** (1.9 W in standby). The monitor stays on the network. Kit mode
  needs a suitable power supply and has unit count limits; ask your installer.

The integration reads the monitor's `pm-always-on` flag and shows it as the
binary sensor **Power management always on**. Off is taken as Building mode, on
as Kit mode. This is inferred, not documented. The option **Monitor mode**
overrides it.

What the integration does about it:

| | Building mode, or unknown | Kit mode |
|---|---|---|
| Keep-awake probe | after 240 s of silence, as upstream. No traffic keeps a sleeping monitor awake. | after 30 s of silence |
| While the link is down | the port is tried every 3 s (option **Wake probe interval**) | reconnect after 5, 10, 20, then every 30 s |
| Door or actuator press with the link down | one quick attempt, then the error "The panel is asleep (Building mode). Opening works only during a call." | reconnects at once and retries for 20 s |

### Building mode: events are best effort

In Building mode Home Assistant is not connected when somebody rings. The
ring wakes the monitor, the monitor joins the Wi-Fi, and only then can Home
Assistant connect. This integration makes that as short as it can:

- While the link is down it tries the monitor's port every 3 seconds. A try
  is a plain TCP connect. The token is sent only once the port answers.
- When the port answers it authenticates and registers for calls first, and
  reads the configuration after that. The call is delivered to whoever is
  registered.
- A call reported within 10 seconds of such a wake carries `late: true`.
- The event entity **Panel woke**, and `comelit_vip_event` with
  `type: panel_woke`, fire on every wake. A touch on the monitor's screen
  wakes it too, so this event does not mean that somebody rang.
- The diagnostics show how long the last connect took, from the port
  answering to the registration.

Whether the panel hands a ring that is already under way to a client that
registers late is not documented. The Comelit app works that way after a
push, so it is likely. Expect ring events to be late or, at times, missing.
**For reliable events use Kit mode.**

None of this touches the bus.

The keep-awake probe is a `server-info` request. The monitor answers it by
itself. It starts nothing on the shared bus.

A press on a door or actuator button is never lost in silence and never kept
for later. It is sent now, or it fails with an error in the UI and a persistent
notification. The buttons stay available while the link is down for this
reason: Home Assistant drops a press on an unavailable entity without a word.

Home Assistant can start while the monitor is asleep. The integration keeps
the address books of the last connection in its config entry, without the
monitor's cloud settings, and creates the entities from them. The very first
setup needs the monitor awake: tap its screen, then add the integration.

The **Connection** binary sensor and the **Last connected** sensor show the
link. The diagnostics download adds the time since the last word from the
monitor and the counts of disconnects, reconnects and keep-awake probes.

If the panel closes the connection three times within two minutes, the log
says so. That is not a rejected token. The usual cause is a second client on
the same app user.

The **Reconnect** button reconnects at once. An automation can press it when
your access point reports that the monitor joined the Wi-Fi.

## Options

| Option | Default | Meaning |
|---|---|---|
| RTSP port | 8554 | Port the built in relay listens on. |
| Let other devices reach the stream | off | Bind every interface instead of loopback. |
| Address for other devices | detected | Host to advertise in `camera.attributes.stream_url`. |
| Take a picture when somebody rings | off | Capture a still so the camera card shows the last visitor. |
| Record on ring | off | Save a clip when somebody rings. |
| Clip length | 15 s | How long that clip runs. |
| Folder | `comelit_vip` inside Home Assistant's media folder | Where clips are written. Must be a media folder or an allowed path. On Home Assistant OS and in Docker that is `/media/comelit_vip`; in a venv it is `media/comelit_vip` under the configuration directory. |
| Preview on ring | on | Join a ring from an entrance without answering; keep its first picture. Also replies to the ring at once, which makes a door press quicker. |
| Preview clip | 5 s | Length of the clip of a ring, 0 to 30. 0: picture only. |
| Longest conversation of the satellite | 60 s | 10 to 85. |
| Keep transcripts | off | Save the satellite's conversations as text. |
| Days to keep transcripts | 30 | |
| Speaker identification service | empty | Experimental. A local address only. |
| Quick replies | three German sentences | One per line, at most eight. Each becomes a button. |
| Saying something answers the ring | on | Off: replies are refused until the ring was answered. |
| Volume of spoken text and sounds | 100 % | 10 to 400. Not for the live microphone. |
| Live view without a ring | off | Allows calls of Home Assistant's own to the entrance. Kit mode only. |
| Longest call to the entrance | 30 s | Such a call is hung up after this time, 10 to 120. |
| Seconds of call per minute on the shared bus | 45 | How long the relay's own calls may hold the bus within a minute, 5 to 60. |
| Monitor mode | automatic | Building or Kit. Automatic infers it from `pm-always-on`. |
| Keep-awake interval | by mode | Seconds of silence before a `server-info` probe, 10 to 240. Empty: 30 in Kit mode, 240 otherwise. |
| Wake probe interval | 3 s | How often the monitor's port is tried while the link is down, unless the monitor is in Kit mode. 1 to 30. |
| Longest wait between reconnect attempts | 30 s | Kit mode. 5 to 600 seconds. |

## Video

The panel sends video only inside a call. A call holds the Simplebus riser,
which all flats share. So this integration is careful with calls.

There are two kinds of call:

- **A ring.** Somebody rang. The bus is in use anyway.
- **A call of Home Assistant's own** to the entrance, when nobody rang. Comelit
  calls it self activation. It works in Kit mode only.

### Picture and sound of a ring

While a visitor rings, the camera stream works without any option and without
a button. The relay joins the ring's own call. The bus is in use anyway.

- Before an answer: video only. Watching does not answer. The wall monitor
  and the phones keep ringing.
- After **Answer**: video, the sound of the entrance, and talk-back. See
  [docs/two-way-talk.md](docs/two-way-talk.md) for go2rtc, WebRTC and the
  microphone.
- When the last viewer of an answered call leaves, the call is hung up.
- **Preview on ring** (on by default) joins every ring from an entrance by
  itself, without answering, and keeps the first picture and a short clip.

### Preview on ring: what happens when

Times are from the moment the ring reaches Home Assistant. The panel's own
times are from other people's measurements on a 6741W; yours may differ.

| When | What |
|---|---|
| 0 s | `ring` event. The integration replies to the ring without answering. |
| 1 s | It joins the ring's call and asks for video. An ffmpeg starts reading the relay. |
| 2 to 4 s | The first key frame. The picture is saved as `ring-<time>.jpg` in the clip folder and becomes the camera's still. Event `ring_preview` with `stage: picture`, `snapshot`, `snapshot_url`, `first_frame_ms`. |
| 7 to 9 s | The clip is done: `ring-<time>.mp4`, H.264 baseline, index in front, no sound. Event `ring_preview` with `stage: clip`, `video`, `video_url`. |
| any time | **Answer**: the sound opens on the channels the preview already has. Nothing is set up again. If no sound comes within 4 s, the call is joined once more on fresh channels. |
| end of the ring | The preview ends with it. A clip that was cut short is still a valid file. |

`snapshot_url` and `video_url` are paths under `/media/local/`, as phone
notifications take them. They are empty if the clip folder is not inside Home
Assistant's local media folder.

The preview never answers and never places a call. It does not count against
the bus guard. The last 40 ring files are kept; older ones are deleted.

The attribute `last_ring_timing` of `sensor.*_call`, and the diagnostics, hold
the measured times of the last ring: `first_frame_ms`, `snapshot_ms`,
`clip_ms`, and after an answer `answer_ms` and `answer_to_audio_ms`.

After an explicit answer the call is kept for 30 seconds even if nobody
watches yet, so that a view opened from a notification still finds it.

The sound is G.711 A-law. The relay offers it as a second RTSP track to a
client that asks for the ONVIF backchannel, as go2rtc does, and to any client
while a call has its sound open. A third track takes the viewer's microphone.

### Speaking and listening at the entrance

The entrance panel is an **Assist satellite**, `assist_satellite.*_entrance`:
Home Assistant's own model of a device that speaks and listens. It works
inside the call of a ring from an entrance, and nowhere else. It never places
a call.

- `assist_satellite.announce` says a text or plays a sound at the entrance.
- `assist_satellite.start_conversation` says an opening line, then listens to
  the visitor and lets the satellite's Assist pipeline answer, turn by turn:
  speech-to-text, the conversation agent or LLM, text-to-speech.
- `assist_satellite.ask_question` asks and returns what the visitor said.

The pipeline is chosen with `select.*_assistant`, as for any satellite. Its
text-to-speech engine, language and voice are what the visitor hears. Nothing
about voices is configured in this integration.

What the integration adds is the conversion. Sound for the visitor goes
through ffmpeg to G.711 A-law at 8 kHz and to the panel in 20 ms frames. The
visitor's sound is decoded to 16 bit PCM at 16 kHz for speech-to-text. It is
telephone sound, 300 to 3400 Hz: use a speech-to-text model that copes with
that. Whisper models do; models trained on wide-band close-up speech only may
not. The chime Home Assistant plays before an announcement is left out.

A conversation ends when the visitor says nothing for one turn, when the call
ends, or after the time limit in the options (60 s by default; the panel ends
a call about 90 s after the sound opened).

**Quick replies** are a list of short texts in the options, one per line.
Each is a button and can be said with `comelit_vip.quick_reply` (`reply`: its
number from 1, or its exact text). `comelit_vip.speak` (`text` or `media`) is
a thin wrapper over the satellite's announcement. `comelit_vip.answer` and
`comelit_vip.hangup` do what the buttons do.

If the ring was not answered yet, speaking answers it first. The option
**Saying something answers the ring** turns that off. Either way it happens
only on an action of yours.

After a reply the call stays up for 30 seconds, then it is hung up unless
somebody watches or listens.

### Responder mode: the satellite answers for you

For when nobody is home. With the switch **Responder mode** on, the Assist
satellite may answer a ring by itself and talk with the visitor through its
pipeline, for example an LLM that knows what to tell a courier.

The flow is an automation, not part of the integration, so that you can read
and change it: the blueprint
[`responder.yaml`](blueprints/automation/comelit_vip/responder.yaml). It waits
a while so that somebody at home can answer first, optionally asks an AI task
who is at the door from the preview picture, and then calls
`assist_satellite.start_conversation` with your instructions.

What the integration itself enforces, whatever an automation or a model does:

- **The responder never opens anything.** While the satellite converses, a
  door or actuator command is refused unless a person pressed the button in
  Home Assistant. An automation, a notification action, an agent and a tool
  call of a language model are all refused. The door buttons are not exposed
  to Assist, and the satellite has no intent for them.
- **Off unless you switch it on.** With the switch off, a conversation needs a
  ring that somebody answered.
- **A resident comes first.** A ring taken at the wall monitor or in the app
  is gone for the responder, and a conversation ends with its call.
- **Time limit.** A conversation ends after the time in the options, 60 s by
  default, and the panel ends any call after about 90 s.
- **It never places a call.**

What you have to mind yourself:

- **Do not announce that you are away.** A responder that says "we are on
  holiday" tells every stranger that the flat is empty. The blueprint's
  default instructions forbid it. Change that only if you mean to.
- **Privacy.** The visitor's voice, and the picture if you use the
  classification, go to whatever your pipeline and AI task use, which may be
  a cloud service. At a shared building entrance other people's visitors ring
  too. You are responsible for what the law asks there: telling people, and
  a reason to process their data at all. Nothing is recorded or written down
  by default.

**Transcripts** are off by default. With the option on, each conversation of
the satellite is saved under `transcripts/<date>/` in the clip folder, as
`.json` and `.txt`: time, entrance, call type, what an automation noted about
the visitor, and each turn. They are deleted after 30 days (option). The
action `comelit_vip.delete_transcripts` deletes all of them. The bus event
`conversation_transcript` is fired after every conversation; it carries the
text only if transcripts are on. Calls that you take yourself are never
transcribed, and neither are calls taken at the wall monitor.

**Who is speaking** (experimental, off by default). Home Assistant has nothing
for telling voices apart, so the integration can ask a small service on your
own network: see [contrib/speaker-id](contrib/speaker-id). Set its address in
the options; an address outside the local network is refused.

- A visitor's first words are compared once and then dropped. Nothing of an
  unknown voice is stored, here or in the reference service.
- Nobody is enrolled automatically. `comelit_vip.enroll_voice` adds a sample:
  `name` and a `file`, or `record_seconds` from the answered call that is up.
- `comelit_vip.delete_voices` deletes one name or everything.
- The result is on the bus as `speaker_identified`, in the attributes of the
  responder switch, and it is told to the agent before its next turn.

A voice print is biometric data (GDPR Art. 9). Enroll only people who agreed.
You are responsible for their consent and for informing visitors.

### Kit mode, bus-friendly

Calls of Home Assistant's own are **off by default**. The option **Live view
without a ring** switches them on. Even then:

- Only an explicit action starts one: the button **Start live view**, the
  button **Update snapshot**, the button or action **Grab video**, and the two
  ring options if you turned them on.
- Opening the camera never starts one. Dashboards, still pictures, stream
  preloading and the stream keep-alive all open the camera without anybody
  asking. The stream answers `503` unless a button allowed a call in the last
  20 seconds.
- A call is hung up after 30 seconds, whoever is still watching. The option
  **Longest call to the entrance** allows 10 to 120.
- A call is hung up within 2 seconds after the last viewer left.
- A ring ends a call of our own at once. No call is placed while a ring or
  another call is up, and none is placed again after the panel said "busy".
- The camera's still picture is the last snapshot, or a grey placeholder. A
  still never places a call.

**The switch Live view** (`switch.*_live_view`) is the simplest way. On calls
the entrance, off hangs up. It goes off by itself: at the timeout, when
somebody rings, when the panel ends the call, and when the bus guard steps
in. Its state is the real state of the call.

- `number.*_live_view_timeout` sets how long the next call may last, 10 to
  120 s. It starts at the option **Longest call to the entrance** (30 s). A
  call never lasts longer than the bus guard still allows in that minute
  (45 s by default), whatever the slider says.
- `sensor.*_live_view_ends` is the time the call ends, for a countdown. The
  switch has `remaining_seconds` and `until` as attributes.
- **Sound.** The switch opens the sound with the call, as the talk key of a
  monitor does after a self activation: you hear the entrance, and the card's
  microphone, the quick replies, `comelit_vip.speak` and
  `assist_satellite.announce` are heard there. The option **Sound in the live
  view** turns it off. This opens a microphone and a speaker at an entrance
  where nobody rang, in a building you share. It happens only on your switch,
  and each call is logged with who started it. A conversation of the
  satellite, and so the responder, is never held on a live view. A snapshot
  and a grabbed video are silent. With sound a panel is reported to need
  about 20 s before it takes the next call.
- A card that opens the stream while the switch is on joins the call. It
  cannot start one while the switch is off, and it cannot keep the call past
  the timeout.
- The switch needs the option **Live view without a ring**, as every call of
  our own does, and Kit mode. Two steps on purpose: the option says that this
  installation may use the shared bus for looking, the switch says when.

Or, without the switch: press **Start live view**, then open the camera within
20 seconds. One press allows one call, which ends when the viewer leaves.

The diagnostics count these calls and their seconds, and list the last 20 with
who or what started each.

What stays off the bus: the keep-awake probe, the registration, reading the
configuration. The monitor answers those by itself. A door release and an
actuator are one short command each, sent only on a button press.

### Grab a video on demand

The action `comelit_vip.grab_video` calls the entrance, records a clip, hangs
up as soon as the clip is done, and returns the paths. Kit mode only. It needs
**Live view without a ring**.

| Field | Default | Meaning |
|---|---|---|
| `duration` | 10 | Seconds, at most 60, and never above the longest call to the entrance. |
| `filename` | `grab-<time>.mp4` in the clip folder | Has to end in `.mp4` and lie in a media folder or an allowed path. |
| `snapshot` | false | Also save the first picture as a JPEG next to the clip. |
| `device_id` or `entry_id` | the only intercom | Which intercom, if there are several. |

It answers with `video`, `snapshot`, `duration`, `frames` and `entrance`, and
with `cut_short_by` if a ring or the time limit ended the call early. It also
fires `comelit_vip_event` with `type: video_grabbed` and the same fields.

It is refused, and never queued, in Building mode, while a ring or call is up,
while the bus guard is tripped, and within 30 seconds of the last grab.

The button **Grab video** does the same with the defaults and a snapshot.

Grab ten seconds and send them to the phones:

```yaml
automation:
  - alias: Entrance clip to the phones
    triggers:
      - trigger: state
        entity_id: input_button.look_at_the_entrance
    actions:
      - action: comelit_vip.grab_video
        data:
          duration: 10
          snapshot: true
        response_variable: clip
      - action: notify.mobile_app_phone
        data:
          title: Entrance
          message: "{{ clip.duration }} s, {{ clip.frames }} pictures"
          data:
            video: "{{ clip.video | replace('/media/', '/media/local/') }}"
            image: "{{ clip.snapshot | replace('/media/', '/media/local/') }}"
```

### What a call gives

### Picture quality

The panel's picture is small: 320x240 at about 12 frames a second, a key
frame about every three seconds. It will never look like a modern camera.
Grey or coloured blocks and smeared areas are something else, though: that is
a decoder fed with video it cannot follow. Since 0.3.2 the relay passes on
only what decodes:

- **One stream.** The call takes video on whatever channel the panel uses. If
  two streams arrive side by side, only the first is shown. Mixed together
  they are rubble.
- **From a key frame.** A stream, and every viewer that joins, starts at a
  key frame, with the parameter sets in front of it. When a viewer joins, the
  video request is sent again, which has been seen to bring a key frame
  sooner. The protocol has no request for a key frame as such.
- **Not after a loss.** If a packet is missing or out of order, the rest of
  that group of pictures is held back until the next key frame. The picture
  stands still for up to three seconds instead of breaking up.

Video comes inside the TCP connection, so nothing is lost on the way. A gap
can only come from the panel or from a viewer that does not keep up.

After a call the diagnostics say which it was, under
`bus_guard.last_call.video` and in each entry of `calls_of_our_own.recent`:

| Field | Reading |
|---|---|
| `width`, `height`, `profile`, `fields` | what the panel encodes. `fields: true` is an interlaced picture, which looks squashed or combed in a browser. |
| `fps`, `kbps`, `key_frame_interval_s` | the source. A few hundred kbit/s at this size is all there is. |
| `sequence_gaps`, `packets_lost`, `dropped_until_key_frame`, `resyncs` | loss. All zero and still blocky means the source, or the player. |
| `packets_of_other_streams`, `sources` | more than one source means the panel sent two streams. Before 0.3.2 they were mixed. |
| `queue_drops` | the relay could not hand the video on fast enough. |

The option **Ask for the larger picture** requests 800x480 at a higher bit
rate. It is off and experimental: a 6741W is reported to answer with 640x240
fields. Try it, look at the numbers, and turn it off again if it is worse.

In the WebRTC Camera card use `mode: webrtc`. `mse` adds seconds of delay and
carries no microphone. The card scales the small picture up to its width; a
narrower card, or `style: "video {max-width: 640px; margin: auto}"`, looks
sharper than a full-width one.

### The bus guard

The Simplebus riser is shared with the other flats, and a call holds it. So
the relay does not call at will:

- A call that brings no video within 5 seconds is hung up. Its viewers are
  disconnected. It is not repeated.
- A call that ended while somebody still watches is started again at most
  twice.
- The relay's calls may hold the bus 45 seconds within any minute. The option
  **Seconds of call per minute on the shared bus** changes that.
- A call that fails, or cannot be placed because the panel is busy, starts a
  cool-down of 30 seconds. It doubles with every failure in a row, up to 10
  minutes. A call with video ends the row.

While the guard is tripped the stream answers `503` at once and no call is
placed. The **Bus guard** binary sensor is on, the log has a warning with the
reason, and the diagnostics hold the counts and the details of the last call.

A call held by this integration does not stop the doorbell: the wall monitor
still rings, can answer, and can open the door. The panel refuses a new call
from a second client while one is up. While a ring is in progress it refuses
both a call and a door release from this integration (cause 8, "busy"); the
wall monitor and the app are not affected, because they answer the ring. An
unanswered ring keeps the panel busy for about a minute. The panel releases
an answered call when it ends; an unanswered ring it never releases, so the
doorbell reports "call ended" with no cause two minutes after such a ring.

Two options place a call on their own: taking a still after a ring and
recording a clip after a ring. Both are off by default, and both also need
**Live view without a ring**. Because the panel refuses an outbound call during
a ring, both wait for the ring to end and then call the entrance that rang.
Only a visitor's ring counts; a floor call takes no picture.

Expect the first frame two to three seconds after the stream opens, at 320x240
and roughly 12 fps.

### Frigate and other consumers

The relay binds loopback, so out of the box only Home Assistant can open the
stream. Turn on **Let other devices reach the stream** and it binds every
interface instead; the URL is then in each camera's `stream_url` attribute. The
first entrance is served at `/comelit` and every other one at
`/comelit/<its ViP address>`. Nothing else is served: the relay cannot be made
to dial an address the installer never named, and while a call to one entrance
is up a request for another is answered `503`.

The relay has no password, and a `DESCRIBE` starts a call, so any device that
can reach the port can keep the panel in a call for as long as it stays
connected. That does not block the doorbell, but it does block any other
client's calls and the ring captures above.

## Notifications and the intercom view

Two blueprints and a dashboard view are shipped. They are yours to change.

- [`ring_notification.yaml`](blueprints/automation/comelit_vip/ring_notification.yaml):
  one notification per ring, updated in place from text to picture to clip,
  for Android and iOS. The bell at the flat door gets a text of its own,
  with nothing to tap. Buttons: **Annehmen**, **Tür öffnen** (the phone asks
  to be unlocked first), one per quick reply, and **Live**. A tap goes to
  `comelit_vip.ring_action` with the ring's id. The integration does each
  action once and only for that ring, so an old notification opens nothing
  and a restart of Home Assistant loses nothing. Android shows three buttons.
- [`responder.yaml`](blueprints/automation/comelit_vip/responder.yaml): see
  [Responder mode](#responder-mode-the-satellite-answers-for-you).
- [`docs/intercom-view.yaml`](docs/intercom-view.yaml): a view with video,
  sound and microphone through the WebRTC Camera card, big buttons for
  Annehmen, Auflegen, Tür öffnen and the quick replies, and a status line.
  The microphone needs Home Assistant opened over `https://`.

Import a blueprint under **Settings > Automations > Blueprints > Import
blueprint** with its GitHub address.

## History across restarts

The last 50 calls, the last 20 door presses, the times of the last ring and
the last missed call, the timings of the last ring and the last picture of
each entrance are kept in Home Assistant's storage. After a restart the
sensors, the list of recent calls and the camera's still are there at once.
No sound and nothing anybody said is kept there. The action
`comelit_vip.clear_history` forgets it.

## Debugging

Everything needed to find out what happened is switched from the UI. No YAML.

### Which toggle for which symptom

| Symptom | Do this | Look at |
|---|---|---|
| It reconnected, and you want to know why | nothing: the default level already logs it | log lines of `custom_components.comelit_vip.link`: `connected: <cause>`, `connection ... lost (...)`, `recycling: ...`. The same in the diagnostics under `history.link_events`. |
| A door press was slow or needed repeating | nothing | `history.door_presses` in the diagnostics: path and the ms of each step. For more, **Log level** debug with the part `door`. |
| A ring did not show, or showed late | **Log level** debug, parts `call` and `link` | `ring from ...`, `call from ... ended: cause ...` |
| No picture, no sound | **Log level** debug, parts `media` and `rtsp`; then **Protocol trace** | `media on handle ...`, and the frames in the trace |
| The stream answers 503 | nothing | `binary_sensor.*_bus_guard` and the log of `bus_guard` |
| The responder did something odd | **Log level** debug, part `satellite` | turns and decisions; never the words |
| Anything on the wire | **Protocol trace**, repeat the problem, **Capture debug bundle** | the zip |

### The controls

- `select.*_log_level`: warning, info or debug. Info is the default: at info
  every change of state and every reconnect is logged with its cause. The
  option **Parts the log level applies to** narrows it; the other parts stay
  at info. The choice is an option and survives a restart.
- `switch.*_protocol_trace`: records every protocol frame, in hex, into
  memory: the last 2000. It does not write into the Home Assistant log. It
  switches itself off after 30 minutes (option). With the option **Protocol
  trace also to a file** it also writes `comelit_vip/trace-<time>.log` in the
  configuration folder, at most three files of 10 MB.
- `button.*_capture_debug_bundle`: writes one zip into `debug/` in the clip
  folder: `diagnostics.json`, `history.json` (link events with causes, door
  presses with timings, calls, calls of our own, bus guard, ring timings,
  satellite turns as lengths), and `trace.log`.

### The loggers

All under `custom_components.comelit_vip`: `link`, `call`, `door`, `media`,
`rtsp`, `bus_guard`, `satellite` (the responder too), `speaker_id`, and
`viper.wire` for the trace.

### What never appears

In logs, in the trace and in a bundle:

- the user token and the installer password;
- the monitor's cloud settings (`viper-p2p`); a message that carries
  credentials is logged by name and length only;
- sound and video: a media frame is its length, payload type and sequence
  number;
- what a visitor or the responder said: a turn is logged as its length.
  Transcripts exist only as the files you opted into;
- in a bundle also MAC addresses and anything shaped like a token.

Look through a bundle before you share it all the same. It does contain your
panel's ViP addresses and the names of your doors.

## Layout

```
custom_components/comelit_vip/        the Home Assistant integration
custom_components/comelit_vip/viper/  the protocol library, no Home Assistant imports
```

## Development

```bash
uv venv --python 3.14
uv pip install --group dev
.venv/bin/python -m pytest tests -q
.venv/bin/ruff check .
```

Python 3.14.2 is the minimum, as required by Home Assistant 2026.3.1, the
oldest release named in `hacs.json`. CI runs the tests on 3.14 and once more
against Home Assistant 2026.3.1.

pytest and pytest-asyncio are pinned by the Home Assistant test harness and
are not listed separately.

## Credit

Comelit does not document the ViP protocol. This work builds on public reverse
engineering by others:

- [madchicken/comelit-client](https://github.com/madchicken/comelit-client) for channel framing, door open, and where the token lives
- [grdw/viper-client](https://github.com/grdw/viper-client) and [the write-up](https://grdw.nl/2023/01/28/my-intercom-part-1.html) for channel names and UDP discovery
- [ttmx/comelit-vip](https://github.com/ttmx/comelit-vip) for the CTP transport model and the video call
- [antoiba86/hass-comelit-intercom-local](https://github.com/antoiba86/hass-comelit-intercom-local) and Michael Nestrud's protocol reference for registration, renewals and ring events

What this fork added, and where each protocol detail comes from and under
which licence, is in [NOTICE](NOTICE). No GPL code was used.

## Security

- The token travels in clear text on TCP 64100, and whoever has it can open
  the door. Keep the monitor off guest networks and never forward that port.
- The token is stored in the config entry and nowhere else. The diagnostics
  hide it, and hide the monitor's cloud settings.
- The integration contacts the monitor and nothing else. No cloud, no
  telemetry.
- The RTSP relay listens on loopback unless you turn on **Let other devices
  reach the stream**. It has no password.

## Licence

MIT, see [LICENSE](LICENSE).
