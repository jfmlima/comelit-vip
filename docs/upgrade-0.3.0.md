# Upgrading to 0.3.0

For an installation that runs 0.2.0. Nothing here touches the panel.

## 1. Update

1. In your marketplace or HACS open **Comelit ViP Intercom** and update to
   `v0.3.0`.
2. Restart Home Assistant.
3. The integration now depends on Home Assistant's `assist_pipeline` and
   `assist_satellite`. Both are part of a default installation.

## 2. What changes by itself

- **Preview on ring** is on. On a ring from an entrance the integration
  joins the ring without answering and saves a picture and a five second clip
  as `ring-<time>.jpg` and `.mp4` in the clip folder. Turn it off in the
  options if you do not want that.
- New entities: `assist_satellite.*_entrance`, `select.*_assistant`,
  `select.*_log_level`, `switch.*_responder_mode` (off),
  `switch.*_protocol_trace` (off), a button per quick reply,
  `button.*_capture_debug_bundle`.
- A door button pressed several times sends one release.
- The log level of the integration is info. Reconnects and calls are logged
  with their cause.

## 3. Options to look at

**Settings > Devices & services > Comelit ViP Intercom > Configure.**

| Option | Suggested |
|---|---|
| Preview on ring, Preview clip | on, 5 s |
| Quick replies | your own sentences, one per line |
| Saying something answers the ring | on |
| Keep transcripts | off, unless you want them |
| Speaker identification service | empty |

Then pick the pipeline for the entrance with `select.*_assistant`. Its
text-to-speech voice is what visitors hear.

## 4. The WebRTC Camera card

Install **WebRTC Camera** by AlexxIT from HACS or your marketplace
(`https://github.com/AlexxIT/WebRTC`), then restart Home Assistant and reload
the browser.

## 5. The intercom view

1. Open the dashboard you want it on, **Edit dashboard > Raw configuration
   editor**.
2. Paste the content of [`intercom-view.yaml`](intercom-view.yaml) under
   `views:`.
3. Replace the entity ids with yours.
4. Open Home Assistant over `https://` on the phone. Without it the
   microphone stays off.

## 6. The notification blueprint

1. **Settings > Automations & scenes > Blueprints > Import blueprint**, with
   `https://github.com/MaxRink/comelit-vip/blob/main/blueprints/automation/comelit_vip/ring_notification.yaml`.
2. Create an automation from it. Choose the phones, set the intercom view
   path (for example `/lovelace/intercom`), and the titles of the quick reply
   buttons in the order of the quick replies in the options.
3. **Your existing doorbell automations.** Those that trigger on
   `comelit_vip_event` with `type: ring` keep working. To avoid two
   notifications per ring, disable the part of them that notifies phones, or
   disable them and keep only what the blueprint does not do, such as a chime
   on a speaker. A floor call fires `floor_call` since 0.2.0, not
   `internal_call`.
4. Do not add an action that presses a door button by itself.

## 7. The responder, if you want it

1. Import `responder.yaml` the same way and create an automation from it.
2. Write the instructions. Do not say when you are away.
3. Leave the switch **Responder mode** off until you have tried it at the
   door yourself.

## Rolling back

Install `v0.2.0` again and restart. The options that 0.3.0 added are ignored
by 0.2.0. The config entry and its token stay as they are.
