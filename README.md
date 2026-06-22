# TildaANCS

iOS push notifications on your [Tildagon](https://tildagon.badge.emfcamp.org/)
badge, via Apple's [ANCS](https://developer.apple.com/library/archive/documentation/CoreBluetooth/Reference/AppleNotificationCenterServiceSpecification/Introduction/Introduction.html)
(Apple Notification Center Service).

ANCS is built into iOS, so there's **no app to install on the phone** — you
just pair the badge in iOS Bluetooth settings and your notifications start
appearing on the badge: shown on screen, flashing the LEDs in a per-app colour,
and collected in an inbox.

> Android user? See my other  project **Tilda Gadgetbridge**, which does the same thing 
>and more via Gadgetbridge.

## Features

- **Notifications** — app name, title and message shown on screen, app jumps to
  foreground, LEDs flash a per-app colour until you dismiss.
- **Inbox** — last 100 alerts, scroll and re-read, clear all.
- **Per-app filters** — each app that sends an alert is learned automatically;
  enable/disable it and pick its LED colour. New apps start disabled.
- **Open Mode** — show alerts from *every* app, instead of only the ones you've
  enabled.
- **Custom names** — override an app's displayed name (e.g. "Messages" instead
  of `MobileSMS`) via `app_filters.json`.
- **Persistent pairing** — bonds are saved to flash and the badge advertises a
  stable address, so it reconnects automatically after a reboot.
- **Forget phone** — clear the saved pairing from the badge.

## Requirements

- A Tildagon badge running **firmware 2.0.0-alpha.5 or newer**. Earlier
  firmware has a BLE bonding bug that breaks ANCS pairing — the app detects this
  on launch, shows an error, and exits.
- An iPhone (ANCS is part of iOS; nothing to install).



## Pairing

1. Open the **iOS Notifications** app on the badge. The status line shows
   `Advertising`.
2. On your iPhone: **Settings → Bluetooth**, and tap **"Tildagon"** under Other
   Devices.
3. Accept the pairing request (and, if prompted, allow it to show
   notifications).
4. The badge status shows it's connected and notifications begin to arrive.

After this, the badge reconnects on its own whenever it and the phone are in
range.

> Re-pairing trouble? Clear **both** sides: on the badge use **Forget phone**,
> and on the iPhone go to **Settings → Bluetooth → Tildagon → Forget This
> Device**. Then pair again.

## Using it

Buttons: **A** up · **D** down · **C** confirm/select · **F** back/minimise ·
**B** right · **E** left.

### Main screen
The notification inbox.
- **Up/Down** scroll, **C** open an alert, **B** Apps screen, **E** Forget
  phone, **F** minimise. Select **[ Clear All ]** to empty the inbox.

### Apps screen (B)
An **Open Mode** toggle at the top, then one row per learned app:
- **Open Mode** — **C** toggles. When on, alerts from all apps show regardless
  of the per-app setting.
- **App rows** — **C** enables/disables, **E/B** cycle the LED colour. A filled
  dot means enabled, a hollow circle means disabled.

### Custom display names
Apps are identified by their iOS bundle id (e.g. `com.apple.MobileSMS`) and
shown by the last segment (`MobileSMS`). To give one a friendlier name, edit
`app_filters.json` and add a `"name"` to that app's entry:

```json
{
  "open_mode": false,
  "apps": {
    "com.apple.MobileSMS": { "enabled": true, "color": 2, "name": "Messages" }
  }
}
```

## Settings & data files

Written next to the app on the badge:
- `app_filters.json` — Open Mode plus each app's enable / colour / optional name.
- `ancs_secrets.json` — saved Bluetooth bond keys (cleared by **Forget phone**).

## How it works

The badge is a BLE peripheral that acts as an ANCS *Notification Consumer*:

- It advertises with the ANCS service solicitation UUID
  (`7905F431-B5CE-4E99-A40F-4B1E122D00D0`) so iOS knows it wants notifications.
- iOS pairs and **bonds** (ANCS requires an encrypted link — this is why the
  firmware bonding fix matters), then exposes the ANCS characteristics.
- The badge subscribes to the Notification Source, requests each notification's
  attributes (app id, title, message) via the Control Point, and reads them
  back from the Data Source.
- Bond keys are persisted to flash and a stable BLE address is used, so iOS
  reconnects automatically after the badge reboots.

## Development: `test.py`

`test.py` is a standalone proof-of-concept that the app grew out of — it is
**not** part of the installed app and isn't used by it. It's a single
self-contained MicroPython script that implements the ANCS client directly and
prints each received notification as one JSON object per line to the serial
console, with no UI, LEDs, or filtering.

Run it directly on a MicroPython ESP32 (e.g. `mpremote run test.py`, or copy it
to the board and `import test`). It advertises as **"ESP32 ANCS"**, pairs/bonds
with the phone, subscribes to ANCS, and streams notifications like:

```json
{"uid": 42, "event": "added", "category": "Social", "app": "com.apple.MobileSMS", "title": "Alice", "message": "See you at 6", "date": "..."}
```

It's handy for testing the BLE / ANCS / bonding layer in isolation from the
badge app — for example to confirm a new firmware build pairs correctly, or to
inspect the raw notification attributes iOS sends. Config flags at the top of
the file (`_ENABLE_BONDING`, LE Secure Connections vs legacy pairing) help
narrow down pairing issues during bring-up.

## Credits

- Built on the [Tildagon badge software](https://github.com/emfcamp/badge-2024-software).
- Implements Apple's
  [ANCS specification](https://developer.apple.com/library/archive/documentation/CoreBluetooth/Reference/AppleNotificationCenterServiceSpecification/Introduction/Introduction.html).

## License

MIT — see [LICENSE](LICENSE).
