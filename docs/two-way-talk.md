# Two-way talk with go2rtc and WebRTC

How to see a visitor, hear them and talk back from the Home Assistant app.

Status: the relay side is tested against the project's fake panel and with an
RTSP client that does what go2rtc does. It was not run against a real go2rtc
or a real panel by the authors. Follow [live-test-plan.md](live-test-plan.md).

## How it fits together

```
entrance panel == Simplebus ==> monitor ==Wi-Fi, TCP 64100==> this integration
                                                                  |
                                              RTSP relay, 127.0.0.1:8554
                                              track 0  H.264 video
                                              track 1  G.711 A-law, the entrance
                                              track 2  G.711 A-law, your microphone
                                                                  |
                                                               go2rtc
                                                                  |
                                                     WebRTC, over HTTPS
                                                                  |
                                                    browser or companion app
```

- The panel sends video and sound only inside a call. During a ring the relay
  joins the ring's own call. That costs the shared bus nothing extra.
- Before an answer there is video only. A 6741W sends no sound before an
  answer.
- After **Answer** the sound of the entrance is on track 1, and what arrives on
  track 2 is played at the entrance.
- Track 2 is an ONVIF backchannel. The relay offers it only to a client that
  sends `Require: www.onvif.org/ver20/backchannel` with its DESCRIBE. go2rtc
  does.
- Talk-back goes to the panel as 20 ms frames over TCP. While you are silent
  the integration sends silence, as the Comelit app does.

## What you need

1. **HTTPS.** A browser gives a page the microphone only on a secure origin.
   That also holds inside the companion app. Open Home Assistant through its
   `https://` address. On plain `http://` you can see and hear, but not talk.
2. **WebRTC.** HLS carries no microphone and drops this sound format.
3. **A card with a microphone.** At the time of writing the built-in camera
   player of Home Assistant only receives. A card that sends the microphone
   through go2rtc is needed, for example the WebRTC Camera custom card.

## go2rtc

### Home Assistant's built-in go2rtc

Nothing to configure for watching and listening. The camera entity hands its
stream to it. Its own RTSP port is 18554, so it does not clash with the relay
on 8554.

For the microphone use a card that talks to go2rtc and give it the relay URL:

```yaml
type: custom:webrtc-camera
url: rtsp://127.0.0.1:8554/comelit
mode: webrtc
media: video,audio,microphone
```

### A go2rtc of your own (add-on, Frigate, container)

```yaml
streams:
  comelit_entrance:
    - rtsp://127.0.0.1:8554/comelit
```

- `127.0.0.1` works when go2rtc shares the host's network with Home Assistant,
  as the add-on does. Otherwise turn on **Let other devices reach the stream**
  and use the host's address. The relay has no password. Read the README
  before you do.
- A go2rtc add-on serves RTSP on 8554 itself. Then move the relay: set the
  option **RTSP port** of this integration to another port, for example 8654,
  and use that port in the URL.
- Do not add `#backchannel=0`. That switches the microphone off.
- A second entrance is at `rtsp://127.0.0.1:8554/comelit/<its ViP address>`.

Card for a stream defined in go2rtc:

```yaml
type: custom:webrtc-camera
streams:
  - url: comelit_entrance
    mode: webrtc
    media: video,audio,microphone
```

## A dashboard for the door

```yaml
type: vertical-stack
cards:
  - type: custom:webrtc-camera
    url: rtsp://127.0.0.1:8554/comelit
    mode: webrtc
    media: video,audio,microphone
  - type: horizontal-stack
    cards:
      - type: button
        entity: button.comelit_intercom_answer
        tap_action: {action: toggle}
      - type: button
        entity: button.comelit_intercom_hang_up
        tap_action: {action: toggle}
      - type: button
        entity: button.comelit_intercom_entrance_lock
        tap_action:
          action: toggle
          confirmation:
            text: Open the entrance door?
```

The entity ids depend on your names. The confirmation on the door button is
on purpose.

## Using it

1. Somebody rings. `event.*_doorbell` fires `ring`.
2. Open the dashboard. The card connects, the relay joins the ring, and the
   picture comes after two to three seconds. The wall monitor and the phones
   keep ringing: watching is not answering.
3. Press **Answer**. The other stations stop ringing. The picture pauses for
   a moment while the call is joined again with its sound.
4. Unmute the card to hear. Switch its microphone on to talk.
5. Press the door button if you want to let the visitor in.
6. Press **Hang up**. Closing the card also hangs up, about a second later.

The panel ends a call by itself: about 30 seconds after an answer without
sound, about 90 seconds after the sound opened. No request extends that.

Outside a ring the card shows nothing. That is intended: a call of Home
Assistant's own needs the option **Live view without a ring** and a press on
**Start live view**, and it has no sound.

## A notification that leads there

```yaml
automation:
  - alias: Somebody at the entrance
    triggers:
      - trigger: state
        entity_id: event.comelit_intercom_doorbell
        attribute: event_type
        to: ring
    actions:
      - action: notify.mobile_app_phone
        data:
          title: Entrance
          message: Somebody is ringing.
          data:
            clickAction: /lovelace/door
            image: /api/camera_proxy/camera.comelit_intercom_entrance
```

With **Take a picture when somebody rings** on, the camera entity holds a
still of the visitor a few seconds into the ring. It is taken from the ring
itself.

## When it does not work

| What you see | Look at |
|---|---|
| No picture during a ring | Diagnostics, `bus_guard.last_call`: `joined_a_ring`, `video_frames`, `media_arrived_on`, `end_reason`. |
| Picture, but no sound after Answer | `sound_open` has to be true and `audio_frames` above zero. If `sound_open` is true and no sound comes, the panel did not take the voice status. Send the debug log of `custom_components.comelit_vip`. |
| You hear, they do not hear you | `talk_back_bytes_received` above zero means the microphone reached the integration. If it is zero: HTTPS, the app's microphone permission, the card's `media`. `talk_back_frames_sent` counts what went to the panel, silence included. `panel_audio_handle` is where it went. |
| The card says the stream is not available | Outside a ring that is intended. During a ring check that the relay port is not taken by another program. |
| Sound stops after about 90 seconds | The panel's own limit. |
