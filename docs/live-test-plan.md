# Live test plan

Everything in this fork was tested against the project's fake panel. Nothing
was tested against a real one. This is the order to try it in, on a 6741W in
Kit mode. The door comes last, and only with somebody standing at it.

Before you start:

- Turn on debug logging for `custom_components.comelit_vip`.
- Keep the diagnostics download at hand: **Settings > Devices & services >
  Comelit ViP Intercom > Download diagnostics**.
- Tell the neighbours nothing has to happen to them. If the wall monitor ever
  shows "the device called is busy", stop and download the diagnostics.

## 1. Connection

1. Update the integration, restart Home Assistant.
2. `binary_sensor.*_connection` is on. `binary_sensor.*_power_management_always_on`
   is on in Kit mode.
3. Leave it for an hour. Expect no disconnect. Diagnostics, `link`:
   `keepalive_probes` grows by about two a minute, `disconnects` stays 0.
4. If it disconnects: the log line names the last command sent and whether a
   call was up. Note the time and what the wall monitor or a phone did then.

Pass: connected for an hour, no storm warning.

## 2. Nothing calls by itself

1. Open a dashboard that shows the camera. Open the camera's dialog.
2. Diagnostics, `calls_of_our_own.sessions` is 0. `bus_guard.calls` is 0.
   The camera shows a grey placeholder.

Pass: no call, no entry in the log about calling the entrance.

## 3. Ring events

1. Ring at the entrance. Do not answer anywhere.
2. `event.*_doorbell` shows `ring` with `kind: PP` and `late: false`.
   `sensor.*_call` is `ringing`.
3. Let it ring out. Expect `missed_call`, then `call_ended`. Note how long
   after the last ring tone `call_ended` comes, and its `cause`.
4. Ring the bell at the flat door. Expect `floor_call` with `kind: FF`.
5. Ring at the entrance and answer at the wall monitor. Note which event
   comes, `answered_elsewhere` or `missed_call`, and the `cause` of
   `call_ended`. This is not known yet for a 6741W.
6. The phone with the Comelit app still rings in all of this.

## 4. Picture of a ring

1. Turn on **Take a picture when somebody rings**.
2. Ring. A few seconds later the camera entity shows the visitor.
3. Ring again and open the camera stream during the ring. Expect a picture
   after two to three seconds. The wall monitor keeps ringing.
4. Diagnostics, `bus_guard.last_call`: `joined_a_ring` true, `video_frames`
   above zero, `media_arrived_on` lists a handle.

If there is no picture: send `last_call` and the debug log of the ring.

## 5. Answer, sound, talk-back

Needs the dashboard from [two-way-talk.md](two-way-talk.md), opened over
`https://`.

1. Ring. Open the dashboard. Wait for the picture.
2. Press **Answer**. The wall monitor and the phone stop ringing.
   `sensor.*_call` is `answered`.
3. Unmute the card. Expect the sound of the entrance within about two seconds.
   `last_call.sound_open` is true and `audio_frames` grows.
4. Switch the microphone on and speak. The person at the entrance hears you.
   `talk_back_bytes_received` grows.
5. Press **Hang up**. The entrance panel goes dark. `call_ended` comes with
   `answered: true`.
6. Repeat, and close the card instead of pressing **Hang up**. The call ends
   about a second later.
7. Repeat, and leave it open. Note after how many seconds the panel ends the
   call by itself.

If step 3 fails with `sound_open` true: the panel did not take the voice
status. The address inside it is the entrance's. One source sends the
apartment's own address instead. Send the debug log.

## 6. Live view without a ring (Kit mode only)

Only if you want it. It uses the shared bus.

1. Turn on **Live view without a ring**.
2. Press **Start live view**, then open the camera within 20 seconds.
3. Expect a picture after two to three seconds, and the call to end after 30
   seconds or when you close the camera.
4. Diagnostics, `calls_of_our_own.recent`: one entry with your user name.
5. If the bus guard trips, `binary_sensor.*_bus_guard` turns on. Read
   `last_trip`. Do not retry in a loop.

## 7. Grab a video (Kit mode only)

1. Press **Grab video**, or run `comelit_vip.grab_video` with `duration: 5`.
2. Expect an `.mp4` and a `.jpg` in the clip folder, and the call to end right
   after.
3. Run it again at once. Expect the refusal "a video was grabbed a moment ago".

## 8. Actuator

With somebody at the gate or whatever the actuator drives.

1. Press the actuator button once, with no call up.
2. During a ring, press it. Expect the error "the panel is busy with a call
   (ring)" and nothing to move.

## 9. The door. Last, and only by you, at the door

With a second person at the entrance, the door in sight.

1. **No ring.** Press the door button once. Does the door release? Some panels
   release only during a conversation. The button reports success when the
   panel answers with cause 0; that is not proof that the lock moved.
2. **During a ring.** Have the person ring. Press the door button once.
   Expect: the ringing stops (Home Assistant answered), the door releases, the
   call ends about two seconds later. `binary_sensor.*_connection` stays on.
   Events: `ring`, `answered`, `call_ended`.
3. **In an answered call.** Ring, press **Answer**, press the door button.
   The door releases and the call stays up until you hang up.
4. **Link down.** Only if you ever see the connection off: press the door
   button. Expect either the door, or an error and a persistent notification.
   Never a door that opens later.

If step 2 drops the connection: stop. Send the log line with "Last command
sent" and the diagnostics.

## 10. New in 0.3.0

Do these after the steps above work. Turn **Log level** to debug for the
first run, and press **Capture debug bundle** after anything that goes wrong.

### Door press timing

1. Ring. Press the door button once. Note the time until the door releases.
2. Diagnostics, `door_presses`: the last entry has `path: ring` and
   `steps_ms` with `answered` and `released`. Send these numbers back: they
   are the first real ones.
3. Ring again and press the button four times quickly. The door releases
   once. The entry shows `joined: 3`.
4. With nobody ringing, press once: `path: idle`, and `steps_ms.confirmed`.

### Preview on ring

1. Ring and do not answer. The wall monitor and the phone keep ringing.
2. Within a few seconds the camera entity shows the visitor. `ring-*.jpg`
   and, a few seconds later, `ring-*.mp4` are in the clip folder.
3. `sensor.*_call`, attribute `last_ring_timing`: note `first_frame_ms`,
   `snapshot_ms`, `clip_ms`.
4. If the neighbours or the wall monitor behave differently with the preview
   on, turn the option off and report it.

### Notification

1. With the blueprint set up, ring. The phone shows text, then the picture,
   then the clip, in one notification.
2. Tap **Annehmen**. The ringing stops. Open the view: picture and sound.
   `last_ring_timing.answer_to_audio_ms` is the time from the answer to the
   first sound.
3. Ring again, tap a quick reply. The visitor hears it.
4. After the call, tap **Tür öffnen** on the old notification. Nothing must
   happen.

### Speaking

1. During a ring run `assist_satellite.announce` on the entrance with a
   short message. The person at the door hears it.
2. Is it loud enough? The option **Volume of spoken text and sounds**
   changes it.

### Responder, last

With a second person at the entrance and you next to the wall monitor.

1. Switch **Responder mode** on. Ring. Do not answer.
2. After the delay the responder answers and speaks the opening line. Talk
   to it. Does it understand telephone sound? If not, try another
   speech-to-text model in the pipeline.
3. Ask it to open the door. It must not, and the door must stay shut.
4. Ring again and answer at the wall monitor within the delay. The responder
   must stay silent.
5. Switch **Responder mode** off.

## 11. New in 0.3.2

### Sound in the live view

1. Switch **Live view** on, with nobody ringing. Within a few seconds the
   card plays the sound of the entrance. Note how long it takes.
2. Switch the card's microphone on and speak. A second person at the
   entrance says whether they hear you.
3. Press a quick reply. It is heard at the entrance, and no error appears.
4. Let the timeout run out. The sound stops with the picture.
5. Diagnostics, `calls_of_our_own.recent[-1]`: `sound: true`, `audio_frames`
   above zero, `first_audio_ms`. If `sound` is true and `audio_frames` is 0,
   the panel did not open the sound on a call of ours: send the debug log of
   `media` and a protocol trace of one attempt.
6. Switch on again right after a live view with sound. A panel is reported to
   need about 20 s. If the call fails, the bus guard trips; wait and note it.

### Picture quality

1. Live view on for 20 s, watching the card.
2. Diagnostics, `calls_of_our_own.recent[-1].video`. Send the whole block.
   - `sequence_gaps` and `dropped_until_key_frame` above zero: loss.
   - `packets_of_other_streams` above zero: the panel sent two streams, and
     that was the rubble.
   - all zero, and the picture still blocky: the source, or the player. Then
     note `width`, `height`, `fields`, `kbps`.
3. Optional: turn on **Ask for the larger picture**, repeat, compare, and turn
   it off again if it is worse.

### History and volume

1. Ring, wait for the end, restart Home Assistant. The sensors and the camera
   still show the ring.
2. Move the volume slider to 150 % and to 50 % and press a quick reply each
   time during a ring or a live view.

## 12. New in 0.3.3

### Live transcript

1. Option on, local engine chosen. Live view on, somebody speaks two short
   sentences with a pause between them. Two visitor turns appear, each about
   a second after its sentence.
2. One long sentence of five seconds or more: interim text shows in italics
   and is replaced by the final text.
3. Background noise only, a car, the door: no turns, or note what appears.
   The detector is a simple energy one.
4. A quick reply appears as "Wir".
5. After the call: last transcript. After a restart: still there.
6. Diagnostics, `history.live_transcript`: send `end_of_speech_to_text_ms`
   and `sound_to_interim_text_ms`.

### The pause after a call, and the sound

1. Live view on, wait for the timeout. Note `first_video_ms`,
   `first_audio_ms` and `audio_nudges` of that call.
2. Switch on again at once: refused, with the seconds left. No call, no trip
   of the bus guard. **Wieder möglich** counts down.
3. When it is over, switch on again: the call comes up.
4. In the log of `link` at debug, or in the capture: lines `frame on the
   released call`. None, or a few within seconds, means the panel lets go
   now. Lines for a minute mean it does not: send them.
5. `history.unsolicited.frames_on_released_calls` and whether any
   `unknown connection` line is left.

### A better picture: step by step

Each step is one live view of 20 s, sound off to keep the steps the same,
with the pause in between. Set the three options, switch on, let it run to
the timeout, then note from `calls_of_our_own.recent[-1].video`: `width`,
`height`, `fields`, `fps`, `kbps`, `key_frame_interval_s`, `sequence_gaps`,
`withheld_after_loss_s`, and how it looks.

| Step | Size | Frame rate | Rate | Known or expected |
|---|---|---|---|---|
| A | 320x240 | 16 | auto | the baseline: 320x240, 16 fps, 230 kbit/s |
| B | 800x480 | 16 | auto | 640x240, 15 fps, 1080 kbit/s |
| C | 640x480 | 16 | auto | untried: 640x480 would be the full picture |
| D | 640x240 | 16 | auto | untried: the same as B, asked for by name |
| E | 800x480 | 25 | auto | untried: more pictures a second |
| F | 800x480 | 16 | 512 | untried: the same picture at half the rate |
| G | 320x240 | 25 | 512 | untried: the small picture, smoother and less blocky |

For B and D set `style: "video {aspect-ratio: 4/3; object-fit: fill}"` on
the card, or the picture is squashed. Stop at a step that makes the panel
refuse the call, and go back to A. Keep what looks best; the default stays A
until a step is confirmed.

### The door record and the hold. By you, at the door

1. One press, hold at 0. `sensor.*_last_door_release` shows the time, `ok`,
   `idle`, your name and the latency. The logbook has one entry.
2. Hold at 15. One press. Count the buzzes: five, three seconds apart. Does
   the door stay open for the whole time, or does it lock between buzzes? If
   it locks between them, set **Time between the releases of a hold** to the
   length of one buzz.
3. Press again after 10 s: it goes on for another 15 s, no double buzz.
4. Press **Offenhalten beenden**: no further buzz.
5. During a ring: press once. The first release goes inside the call; note
   whether the later ones are heard.
6. Feel the strike after a 30 s hold. Warm is a reason for a shorter hold.

### Other flats and the entrance door

1. Debug capture on for some days.
2. Note the times when a neighbour opened the entrance door for a visitor.
3. Run `tools/capture_summary.py`. `not addressed to us: 0` and no unknown
   frames at those times: the monitor does not pass it on, and it cannot be
   done. Anything else: send the summary, not the capture.
