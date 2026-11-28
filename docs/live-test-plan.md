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
