# Upgrading to 0.3.1

For an installation that runs 0.3.0.

## 1. Update

Update the integration to `v0.3.1` and restart Home Assistant.

## 2. Update the blueprints

A blueprint that was imported does not update with the integration.

1. **Settings > Automations & scenes > Blueprints.**
2. On **Comelit intercom, ring notification** open the menu and choose
   **Re-import blueprint**. Do the same for the responder if you use it.
3. Open the automation made from the notification blueprint and save it once.
   New inputs: **Announce the bell at the flat door** (on) and its text.
4. Notifications that are on a phone from before the update have buttons in
   the old format. They do nothing any more.

The notification blueprint now covers the entrance and the flat door. Older
doorbell automations that notify phones can be switched off.

## 3. Camera on and off from the dashboard

1. **Settings > Devices & services > Comelit ViP Intercom > Configure**: turn
   on **Live view without a ring**. Without it the switch refuses with a
   message that says so.
2. Add to your intercom view, or take the block from
   [`intercom-view.yaml`](intercom-view.yaml):

   ```yaml
   - type: entities
     entities:
       - entity: switch.comelit_intercom_live_view
         name: Kamera live
       - entity: number.comelit_intercom_live_view_timeout
         name: Dauer
       - entity: sensor.comelit_intercom_live_view_ends
         name: Endet
         format: relative
   ```

3. The video card on the same view shows the picture a few seconds after the
   switch goes on. If it shows nothing, reload the card: it tried while the
   switch was off.

The call uses the building's shared bus. It ends at the timeout whatever the
dashboard does, and at once when somebody rings.

## 4. Check

- Switch on: picture within a few seconds, the countdown runs, the switch
  goes off by itself.
- Switch on, then ring at the entrance: the switch goes off, the ring comes
  through.
- Ring the flat door bell: one text notification, and no "Niemand hat
  geöffnet." after it.
