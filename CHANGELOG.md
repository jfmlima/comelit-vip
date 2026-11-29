# Changelog

This fork starts from `jfmlima/comelit-vip` at commit `787d1af` (version 0.1.0).

## 0.3.4 - 2026-11-29

### Fixed

- 0.3.3 did not start on Home Assistant 2026.11: the new device lookup
  `async_get_device_by_identifier` needs the config entry id as a second
  argument. A test now calls it with the real signature; before, the test
  environment had no such method, so the code path never ran.

## 0.3.3 - 2026-11-29

Tested against the fake panel and a fake speech-to-text engine. Not yet
tested with a real engine or a real panel. The fixes answer what 0.3.2
showed on a 6741W.

### Fixed

- A call of our own was not let go by the panel for about a minute, and the
  next one was refused as busy and tripped the bus guard. The release now
  carries the FIN, as the hang-up of an answered ring does, and the frames
  the panel still sends on the call are acknowledged and its end is closed.
- The options form showed the quick replies as a suggestion, so a client that
  saved the form as shown wiped them. They are a default now; a list is read
  as well as text; a single `-` means none.
- The deprecated `device_registry.async_get_device` is no longer called where
  the newer lookup exists.
- A channel the panel closes (`ef010300`, logged as an unknown management
  frame) is acknowledged.
- Refused RTSP viewers are logged once a minute at info, the rest at debug.
- A key frame sent as several slices was counted as several key frames.

### Changed

- After a call of our own the next one is refused for 20 s (option), in
  words and with the seconds left, instead of being placed. A frame on the
  old call puts it off further. "Busy" within 90 s of our own call is no
  strike for the bus guard. New `sensor.*_live_view_possible_again`, and
  `cooldown_until` on the switch.
- Sound of a call of our own: the audio request is sent once before the
  voice status, and repeated after 0.5 s, 1.5 s and 3.5 s while no sound has
  come. Untested on a panel.
- The ring preview starts 0.4 s after the ring, not 1 s.
- Speech is converted while it arrives when it comes as WAV, without ffmpeg.
  Quick replies are rendered once, kept, and rendered ahead after the start.
- **Ask for the larger picture** became **Picture size to ask for**; a stored
  "on" becomes 800x480.

### Added

- `sensor.*_last_door_release` with result, door, path, who and latency, the
  last 20 releases, kept across restarts; one logbook entry a press.
- Holding the door open: releases repeated for up to 30 s after a press, with
  a number entity, a stop button, and the hold in the record. Off by default.
- The long debug capture: every frame and event to disk for up to 14 days,
  hourly files, a size limit, no media content and no token. A switch, a
  size sensor, `tools/capture_summary.py`, and the last hours in the bundle.
- Video request options: picture size, frame rate, rate. The video stats
  show what was asked for next to what came, `half_height_fields` and
  `withheld_after_loss_s`.
- Diagnostics: `history.latency` with p50 and p95 of door releases by path,
  first picture and first sound of a live view, speech; the steps of the
  last ring; `history.unsolicited`, traffic nobody asked for, without
  addresses.
- `ring_preview` events carry `ring_at` and `since_ring_ms`.

- Live transcript, opt-in. While a call has its sound open, what the visitor
  says is cut into utterances and streamed to Home Assistant's speech-to-text
  as it is spoken. `sensor.*_live_transcript` holds the latest utterance, the
  turns of the call and interim text; `sensor.*_last_transcript` the last
  call and previews of earlier ones. Bus event `transcript_segment`.
- What Home Assistant says is added to the transcript from its known text.
- Transcripts of the last 50 calls are kept with the history, for the days
  set for transcripts. `delete_transcripts` and `clear_history` remove them.
- An engine that is not known to run locally is refused unless allowed, in
  the options form and at run time.
- Options: the engine, the pause that ends an utterance (500 ms), interim
  text, and the permission for a non-local engine.
- Diagnostics: time from the end of speech to the text and from sound to
  interim text, as p50 and p95. No words.
- A transcript card in `docs/intercom-view.yaml`.

### Notes

- Home Assistant's speech-to-text has no partial results. Interim text is the
  utterance so far, transcribed again every 1.5 s.
- The history store now holds words, if and only if the live transcript is on.

## 0.3.2 - 2026-11-29

Tested against the fake panel. Not yet tested against a real one.

### Added

- Sound in the live view. The switch **Live view** opens the sound with its
  call, in the order of an answered ring: audio request, voice status on,
  audio request, video request. You hear the entrance, and the card's
  microphone, the quick replies, `comelit_vip.speak` and
  `assist_satellite.announce` are heard there. New option **Sound in the live
  view**, on by default. A snapshot and a grabbed video stay silent.
- Speaking is refused only when no call is up at all, and the error says what
  is needed.
- The log of calls of our own carries `sound`, `audio_frames`,
  `first_audio_ms` and `talk_back_frames_sent`.

- History survives a restart. The last 50 calls, the last 20 door presses,
  the times of the last ring and the last missed call, the timings of the
  last ring and the last picture of each entrance are kept in Home
  Assistant's storage and are there again before the panel answers. The
  camera shows the last visitor, not a placeholder. No sound and no words
  are stored. Action `comelit_vip.clear_history`.
- `number.*_tts_volume`, 0 to 200 %, for everything said at the entrance. It
  applies from the next utterance and is kept across a restart. The option is
  its starting value. `comelit_vip.speak` takes `volume` for one utterance.
- A limiter after the gain, before the A-law encoding, so that loud is
  compressed instead of clipped.

### Changed

- The option **Volume of spoken text and sounds** goes from 0 to 200 %. A
  value above 200 from 0.3.0 is read as 200.

### Fixed, picture quality

- Video of two sources was mixed into one stream. The call takes video on any
  channel since 0.2.0; if a panel sends two streams, they were interleaved,
  which shows as blocks and smears. One source is shown now.
- A viewer that joined a running call got video from the middle of a group of
  pictures. Every viewer now starts at a key frame, with the parameter sets
  in front.
- After a missing or reordered packet the rest of the group was passed on,
  and the renumbering for each viewer hid the gap from the decoder. It is
  held back until the next key frame now.
- Video thrown away by a full queue left a hole nobody saw. It closes the
  stream until the next key frame and is counted.

### Added, picture quality

- Per call: picture size, profile, fields or frames, frames per second, bit
  rate, key frame interval, gaps, packets held back, other streams. In the
  diagnostics and in a debug line of the logger `media`.
- The video request is sent again when a viewer joins and after a loss, to
  get a key frame sooner.
- Option **Ask for the larger picture**, off and experimental.

### Unchanged on purpose

- A conversation of the satellite, and with it the responder, needs a ring.
  It is never held on a live view.

## 0.3.1 - 2026-11-29

Tested against the fake panel and, for the blueprints, as real automations
in Home Assistant with mocked phones. Not yet tested against a real panel.

### Added

- Switch **Live view**: on calls the entrance, off hangs up, and it goes off
  by itself at the timeout, on a ring, on a panel release and when the bus
  guard steps in. Number **Live view timeout** sets the timeout per use, 10
  to 120 s, capped by the bus guard. Sensor **Live view ends** for a
  countdown. The switch needs the option **Live view without a ring**.
- Notification blueprint: the bell at the flat door gets a text of its own.
- `call_ended`, `missed_call` and `answered_elsewhere` carry `ring_id`,
  `seconds_since_last_ring` and `call_type`.

### Fixed, notification blueprint

- "Niemand hat geöffnet." was sent for every call that ended: the flat door
  bell, calls from other flats, and rings that were never announced. It is
  now sent only for an entrance ring that this automation announced.
- A ring taken at the wall monitor was reported as "Niemand hat geöffnet.".
  It now says "Am Monitor angenommen.", and an answered call "Gespräch
  beendet.".
- The picture, the clip and the end of a ring that was not announced, because
  it followed another too soon, were still sent.
- Each update of the notification alerted the phone again. Updates are now
  quiet (`alert_once`, passive on iOS). Only the ring alerts.
- A second ring replaced the notification of the first, and the end of the
  first then overwrote the second. The tag is now per ring.
- The clip was attached for iOS with a content type that does not exist. The
  `image` and `video` keys are used, which both apps read.
- An empty intercom view path produced a notification that opened nothing and
  a Live button without a target. Both are left out now.
- A camera that is unavailable was still given to iOS as the preview.
- A picture or clip event without a URL, when the clip folder is not a media
  folder, sent an update with nothing new.
- With more than one intercom a tap could not name its intercom. The button
  ids carry the config entry now. Buttons of notifications sent by 0.3.0 no
  longer work.
- A ring delivered late said "Es klingelt" as if it were now.
- An empty quick reply title made a button without text.

### Fixed, responder blueprint

- The category from the picture never reached the agent: it was set inside a
  block and gone after it. It is read back from the integration now.
- The AI task was asked about the camera's still even when that was a
  placeholder or the picture of an earlier visitor. It is asked only if the
  still is from the last minute.
- The switch is checked again after the classification.

## 0.3.0 - 2026-11-29

Tested against the project's fake panel, a fake Assist pipeline and a fake
speaker service. Not yet tested against a real panel. See
`docs/live-test-plan.md` and `docs/upgrade-0.3.0.md`.

### Added

- Blueprints `ring_notification.yaml` and `responder.yaml`, the dashboard
  view `docs/intercom-view.yaml`, and `docs/architecture.md` with state and
  sequence diagrams of every flow. CI renders the diagrams.
- A logger per part of the integration (`link`, `call`, `door`, `media`,
  `rtsp`, `bus_guard`, `satellite`, `speaker_id`, `viper.wire`). At info, the
  default, every change of state and every reconnect is logged with its
  cause.
- Select **Log level**, switch **Protocol trace** (into memory, optionally a
  rotating file, off by itself after 30 minutes) and button **Capture debug
  bundle**. No YAML needed.
- Tokens, passwords, cloud settings, media content and spoken words are kept
  out of logs, trace and bundle.
- Diagnostics: the last 50 link events with causes, and the satellite's turn
  metadata.

- Responder mode. A switch, off by default, that lets the Assist satellite
  answer a ring for a conversation. While the satellite converses, door and
  actuator commands are refused unless a person pressed the button in Home
  Assistant.
- Transcripts of the satellite's conversations, opt-in, with retention and a
  delete action. Bus event `conversation_transcript`.
- Speaker identification, experimental and opt-in: an interface, a backend
  for a local HTTP service, a reference service in `contrib/speaker-id`, and
  the actions `enroll_voice` and `delete_voices`. Bus event
  `speaker_identified`.
- `comelit_vip.ring_action`: one action for one ring, once, for notification
  buttons. Ring events carry `ring_id` and `seconds_since_last_ring`.
- `comelit_vip.note_visitor`, for what an automation found out about who
  rings.

- The entrance panel is an Assist satellite. `assist_satellite.announce`,
  `start_conversation` and `ask_question` work inside the call of a ring. The
  pipeline select decides speech-to-text, agent and voice. The visitor's
  sound is decoded to 16 kHz PCM for the pipeline; replies go to the panel as
  talk-back. New option for the longest conversation.
- Quick replies from the options, each as a button and through
  `comelit_vip.quick_reply`. `comelit_vip.speak` wraps the satellite's
  announcement. Options for the replies, whether speaking answers the ring,
  and the volume. Bus event `spoken`.
- Actions `comelit_vip.answer` and `comelit_vip.hangup`.

- Preview on ring, on by default. A ring from an entrance is joined without
  answering. Its first picture is saved and becomes the camera's still. A
  short clip follows, as H.264 baseline MP4 with the index in front. New
  options **Preview on ring** and **Preview clip**. Bus event `ring_preview`
  with paths, media URLs and the time to the first frame.
- Answering during a preview opens the sound on the preview's channels. No
  channel is closed and opened again, and the viewers stay connected.
- After an explicit answer the call is kept for 30 s without a viewer.
- `last_ring_timing` in the diagnostics and on the call sensor.

- A door press is one command however often the button is pressed. A second
  press while one is on its way joins it and gets its result.
- On a ring from an entrance the integration replies at once, without
  answering (INVITE echo and capabilities). A press then only has to answer
  and release.
- Bus event `door_released` with `ok`, `path`, `ms` and `steps_ms`. The last
  20 presses are in the diagnostics as `door_presses`.
- Diagnostics count `planned_recycles`: the fresh connection taken every 50
  minutes for a fresh registration lease. These were the reconnects without
  a disconnect.

### Fixed

- The planned connection recycle no longer starts while a door press is on
  its way.
- A stream stopped in the moment its call ended could leave the call half
  closed, with its timers still running.

### Changed

- **Take a picture when somebody rings** is covered by **Preview on ring**.
- Background work of the integration no longer delays unloading it.
- A door press during a ring returns when the release is out, about 4 s
  sooner than before. The hang-up follows by itself 1.5 s later.
- A press while that hang-up is under way waits for the call to end and then
  releases. It used to send a command the panel may drop the connection on.
- An explicit answer after a door press keeps the call up.

## 0.2.0 - 2026-11-28

Tested against the project's fake panel. Not yet tested against a real one.
See `docs/live-test-plan.md`.

### Fixed

- Frames sent on a call the panel raised used a random sequence number. The
  panel acknowledges such frames and then drops them. They now continue from
  the acknowledgement number of the panel's INVITE.

- Ending a stream while its call was up could leave the call open on the
  panel: the close was cut short and no release was sent.

- Video of a call was dropped as "frame on unknown handle". The panel picks
  the handle its media arrives on. The call now listens before it asks for
  media and takes RTP on any handle nobody else claimed.
- The relay no longer calls the entrance again and again while a viewer is
  connected. Seen on a 6741W in Kit mode: the panel released each call, the
  relay called again at once, and the shared bus stayed busy.
- A call released by the panel is answered with a FIN, not with a second
  release. Frames the panel still sends on a call that is closed are
  acknowledged in its own terms, and late media of a closed call is dropped
  for 5 s instead of being logged or reaching the next call.

### Added

- Events `floor_call`, `answered`, `answered_elsewhere` and `missed_call`.
  `call_ended` carries `answered` and `duration`.
- Sensors **Call**, **Last ring** and **Last missed call**. **Call** lists the
  last 20 calls.
- Door and actuator buttons carry the category *configuration*, which keeps
  them away from voice assistants and generated dashboards by default.

- Picture of a ring before anybody answers. The relay joins the ring's own
  call. No option, no call of our own, no answer.
- Sound of the entrance after **Answer**, as a G.711 A-law track on the RTSP
  relay.
- Talk-back. The relay takes the viewer's microphone on an ONVIF backchannel,
  as go2rtc sends it, and plays it at the entrance in 20 ms frames over TCP.
  Silence is sent while nobody talks.
- The voice status `0x0070` is sent padded, and no empty data frame is ever
  sent before it: a 6741W needs both.
- Answering while watching keeps the viewer: the preview gives way to the
  call with sound.
- The last viewer leaving an answered call hangs it up.
- The still on a ring is taken from the ring itself.
- `docs/two-way-talk.md`: go2rtc, WebRTC, the microphone, a dashboard.

- Wake probe. While the link is down and the monitor is not in Kit mode, its
  port is tried every 3 s (option) instead of backing off. A try sends
  nothing. Not during a storm of closes by the panel.
- On a reconnect the registration for calls comes before the configuration
  is read again.
- Ring events carry `late`: true if the call came within 10 s of a wake.
- New event entity **Panel woke** and bus event type `panel_woke`.
- Diagnostics: wakes, the length of the last outage, and the time from the
  port answering to the registration.

- A door button pressed during a ring from an entrance answers the ring,
  releases the door inside the call and hangs up, as the Comelit app does. A
  release on a connection of its own is never sent during a ring: a 6741W
  closed the whole session on it.
- Buttons **Answer** and **Hang up**. Nothing answers by itself.
- An actuator, and a door during a floor call, are refused during a ring with
  a clear error. Nothing is sent.
- The log and the diagnostics name the last command sent before the panel
  closed the connection.
- The panel's keep-alive probe during a ring is acknowledged.

- Calls of Home Assistant's own to the entrance are off by default. New option
  **Live view without a ring**. With it on, only an explicit action places a
  call. Opening the camera stream never does.
- New button **Start live view** per entrance: allows one call for a viewer
  who opens the camera within 20 seconds.
- A call of our own is hung up after 30 s (option, 10 to 120), ends at once
  when a ring comes in, and is not placed while a call is up.
- New action `comelit_vip.grab_video`, button **Grab video** and event
  `video_grabbed`: record a clip on demand, hang up, return the paths.
- The camera shows a placeholder until a still exists.
- Diagnostics count the calls of our own and name who started each.

- Bus guard. A call that brings no video, or cannot be placed, is not
  repeated. A call that ended is restarted at most twice per viewer. The
  relay's calls may hold the bus 45 s per minute (option, 5 to 60). Each
  failure starts a cool-down of 30 s that doubles up to 10 minutes. A trip is
  logged as a warning, shown by the **Bus guard** binary sensor and counted in
  the diagnostics, with the handles and the release cause of the last call.
- A call that brings no media within 5 s is hung up and its viewers are
  dropped.
- The debug log puts releases (`0x000E`, with the cause) and media requests
  (`0x0011`, with medium, transport and handle) in words.

- Monitor mode. The integration reads the monitor's `pm-always-on` flag and
  infers Building mode (the monitor sleeps between calls) or Kit mode from it.
  New option **Monitor mode** to override. New binary sensor **Power management
  always on**.
- Keep-awake. In Kit mode the monitor is probed with `server-info` after 30 s
  of silence. New option **Keep-awake interval**, 10 to 240 s.
- Fast recovery. Reconnect waits are 5, 10, 20, then 30 s. New option for the
  longest wait.
- A door or actuator press with the link down reconnects at once, ignoring the
  backoff. It fails with an error and a persistent notification if the panel
  cannot be reached. Nothing is queued.
- Door and actuator buttons stay available while the link is down, so a press
  is not dropped by Home Assistant.
- Start without the monitor. The address books of the last connection are
  kept in the config entry. If the monitor is off the network when Home
  Assistant starts, the entities are created from them and the link comes up
  when the monitor is back.
- The log tells a storm of closes by the panel from a rejected token.
- New entities: **Connection** binary sensor, **Last connected** sensor,
  **Reconnect** button.
- Diagnostics: time since the last word from the monitor, counts of connects,
  disconnects and keep-awake probes, the monitor's `server-info`.
- TCP keep-alive timers: a dead connection is noticed in about a minute.
- `docs/feature-matrix.md` and `NOTICE`.
- German texts for the new entities and for the "panel asleep" error.

### Changed

- A floor call (tag `FF`) now fires `floor_call`. It used to fire
  `internal_call`. Adjust automations that waited for `internal_call`.

- Clips are written with AAC sound, because MP4 does not take G.711.

- The camera stream no longer starts a call by itself. Press **Start live
  view** first. The options for a still or a clip after a ring now also need
  **Live view without a ring**.

- The reconnect backoff no longer climbs to 600 s. Set the option to get the
  old behaviour.
- Diagnostics hide the monitor's cloud relay settings (`viper-p2p`).
