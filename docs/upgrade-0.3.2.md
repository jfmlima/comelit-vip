# Upgrading to 0.3.2

For an installation that runs 0.3.1.

## 1. Update

Update the integration to `v0.3.2` and restart Home Assistant. The blueprints
did not change.

## 2. What changes by itself

- **Sound in the live view.** The switch **Live view** now opens the sound
  with its call. The card's microphone and the quick replies work while it is
  on. To keep the live view silent, turn off the option **Sound in the live
  view**.
- **Picture.** The relay shows one stream, starts every viewer at a key
  frame, and holds video back after a loss until the next key frame.
- **History.** From the first ring after the update, the last ring, the last
  missed call, the recent calls and the last picture survive a restart.
- **Volume.** `number.*_speaking_volume` is new. The option goes to 200 % now.

## 3. The intercom view

Add the volume slider next to the live view block:

```yaml
- entity: number.comelit_intercom_speaking_volume
  name: Sprechlautstärke
```

In the video card keep `mode: webrtc` and `media: video,audio,microphone`.

## 4. Check, and send back

1. **Sound in the live view.** Switch on. Do you hear the entrance within a
   few seconds? Switch the card's microphone on and speak: is it heard at
   the entrance? Press a quick reply.
2. **Picture.** Watch for 20 seconds. Then download the diagnostics and send
   `calls_of_our_own.recent[-1].video`. It says whether blocks come from loss
   or from the source.
3. **Restart.** Restart Home Assistant after a ring. The last ring and the
   recent calls are still there, and the camera shows the last visitor.
4. **Volume.** Move the slider and press a quick reply during a live view.
