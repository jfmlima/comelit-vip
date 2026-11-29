# Upgrading to 0.3.3

For an installation that runs 0.3.2.

## 1. Update

Update the integration to `v0.3.3` and restart Home Assistant. The blueprints
did not change. Nothing has to be configured for the fixes.

What changes by itself:

- After a live view the switch refuses the next one for 20 s and says so.
- **Ask for the larger picture** is now **Picture size to ask for**. If it was
  on, the size is 800x480.
- Quick replies survive a save of the options form. If they were wiped,
  enter them again once.

New entities. In a German installation the ids follow the German names.

| Entity | Name |
|---|---|
| `sensor.*_live_view_possible_again` | Live-Ansicht wieder möglich |
| `sensor.*_last_door_release` | Letzte Türöffnung |
| `number.*_hold_the_door_open` | Tür offen halten |
| `button.*_stop_holding_the_door` | Tür offen halten beenden |
| `switch.*_debug_capture` | Debug-Aufzeichnung |
| `sensor.*_debug_capture_size` | Debug-Aufzeichnung Größe |
| `sensor.*_live_transcript`, `sensor.*_last_transcript` | Live-Transkript, Letztes Transkript |

## 2. Turn the live transcript on

It is off until you do.

1. **Settings > Devices & services > Comelit ViP Intercom > Configure.**
2. Turn on **Live transcript of what the visitor says**.
3. **Speech-to-text engine for the live transcript**: pick your local engine,
   for example `stt.faster_whisper`. Empty uses the engine of the entrance's
   Assist pipeline.
4. Leave **Allow a speech-to-text engine that is not local** off.
5. **Pause that ends an utterance**: 500 ms. Lower shows text sooner and cuts
   sentences at short pauses.
6. **Days to keep transcripts**: as you want; 30 by default.

## 3. Hold the door open

Set `number.*_hold_the_door_open` to 15. A press on a door button then sends
five releases, three seconds apart. `button.*_stop_holding_the_door` ends it.
Read the note on the duty cycle in the README first.

## 4. The long debug capture

Turn on `switch.*_debug_capture`, or set **Debug capture (days)**. It writes
to `comelit_vip/capture/` in the configuration folder, at most 2 GB. After
some days:

```sh
python3 tools/capture_summary.py /config/comelit_vip/capture
```

The line `not addressed to us` answers whether the monitor ever passes on
traffic of other flats. Have a neighbour open the entrance door at a time you
note, and look at that hour.

## 5. The cards

From [`intercom-view.yaml`](intercom-view.yaml): the row **Wieder möglich**
in the live view card, and the last three cards: Transkript, Tür,
Türöffnungen. Replace the entity ids with yours.

## 6. Check, and send back

The steps are in the [live test plan](live-test-plan.md), section 12. After
them, download the diagnostics and send `history`:

- `calls_of_our_own.recent`: `first_video_ms`, `first_audio_ms`,
  `audio_nudges`, and `video` with `requested` next to `width`, `height`,
  `fps`, `kbps`;
- `latency`;
- `unsolicited`;
- `live_transcript`;
- `door_presses`.
