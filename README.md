# Dolphin Skimmi 200/300 for Home Assistant

Monitor your Maytronics Dolphin Skimmi from Home Assistant over Bluetooth.
The robot connects locally without a Maytronics account.

The integration has been tested on the Skimmi 300. It should also work with
the Skimmi 200, though that model hasn’t been tested yet.

## Before you start

You need a Bluetooth adapter on your Home Assistant host or a Bluetooth
proxy, such as an ESP32 running ESPHome. The adapter or proxy must be
within range of the pool and support active connections.

Close the Maytronics app so it releases the robot’s Bluetooth connection.

## Installation

Copy the [dolphin_skimmi folder](custom_components/dolphin_skimmi) into
`config/custom_components/` and restart Home Assistant. You should have
`config/custom_components/dolphin_skimmi/manifest.json`.

## Pair your Skimmi

1. Wake the skimmer and keep it within Bluetooth range. Hold its physical
   button for about three seconds. Release it when the blue LED flashes
   three times.
2. In Home Assistant, open **Settings → Devices & services → Add integration**.
3. Search for **Dolphin Skimmi** and select your robot.

Open the device page to see the battery level, cleaning status, and connection status.

## Bluetooth and the Maytronics app

**Adaptive** is the default. Home Assistant checks the robot every minute
while idle and stays connected during cleaning and charging. A disconnected
status between checks is normal.

## Troubleshooting

- **Skimmi doesn’t appear during setup.** Close the app, wake the robot,
  check Bluetooth range, and repeat the three-second pairing step.
- **The robot responds to its button but still doesn’t appear.** Hold the
  button for about 30 seconds and release it after the blue flash. This
  forces a restart. Wait for the green heartbeat, then try pairing again.

## More information

- [Connection settings and sensors](ADVANCED.md)
- [Standalone Bluetooth CLI and tests](CLI.md)
- [Bluetooth protocol](PROTOCOL.md)
- [MIT licence](LICENSE)
