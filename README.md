# Dolphin Skimmi 200/300 for Home Assistant

Control your Maytronics Dolphin Skimmi from Home Assistant over Bluetooth.
Start a cleaning cycle, check the battery, or steer the skimmer back to the
edge of the pool. The robot connects locally without a Maytronics account.

The integration has been tested on the Skimmi 300. It should also work with
the Skimmi 200, though that model hasn’t been tested yet.

## Before you start

You need a Bluetooth adapter on your Home Assistant host or a Bluetooth
proxy, such as an ESP32 running ESPHome. The adapter or proxy must be
within range of the pool and support active connections.

Close the Maytronics app so it releases the robot’s Bluetooth connection.

## Installation

### HACS

1. In [HACS](https://www.hacs.xyz/), open the **⋮** menu and choose
   **Custom repositories**.
2. Enter `https://github.com/jasoncodes/dolphin-skimmi-ha`, select
   **Integration** as the type, and choose **Add**.
3. Search HACS for **Dolphin Skimmi**, open it, and choose **Download**.
4. Restart Home Assistant, then follow the pairing steps below.

### Manual installation

Copy the [dolphin_skimmi folder](custom_components/dolphin_skimmi) into
`config/custom_components/` and restart Home Assistant. You should have
`config/custom_components/dolphin_skimmi/manifest.json`.

## Pair your Skimmi

1. Wake the skimmer and keep it within Bluetooth range. Hold its physical
   button for about three seconds. Release it when the blue LED flashes
   three times.
2. In Home Assistant, open **Settings → Devices & services → Add integration**.
3. Search for **Dolphin Skimmi** and select your robot.

Open the device page to see the battery level, cleaning status, and controls.

## Everyday controls

| What you want to do | Control |
| --- | --- |
| Start a normal clean | Press **Start** on the vacuum entity to run Eco with the robot’s current settings. |
| Choose a program | Press **Start: Eco**, **Start: Edge Free**, **Start: Edge Only**, or **Start: Leaves Capture**. Each starts immediately. |
| Change the Eco schedule | Set the cleaning duration, daytime delay, and nighttime delay in minutes. Changes are written to the robot immediately. |
| Bring the skimmer closer | Use **Pickup: Spin** to aim it, then **Pickup: Come over** or the vacuum’s **Return to dock** action (`vacuum.return_to_base`). Use **Pickup: Cancel** to stop pickup. |
| Stop the robot | Press **Stop** to end cleaning, manual driving, or pickup. |

Only Eco provides an estimated finish time. Stop the other programs manually.

### Optional dashboard remote

Install **Universal Remote Card** from HACS. Add a manual card to your dashboard,
paste the [example YAML](universal-remote-card.yaml), and replace the example
entity IDs with yours. The remote controls steering, the front paddle, and
pickup. Latched controls keep moving after you release them, so use the
corresponding stop button when finished.

## Bluetooth and the Maytronics app

**Adaptive** is the default. Home Assistant checks the robot every minute
while idle and stays connected during cleaning and charging. A disconnected
status between checks is normal. Use **Update quick** for a fresh reading.

To use the Maytronics app while Home Assistant is holding the connection,
press **Temporary disconnect** and open the app within 30 seconds. If you
often use the app, choose **On demand** in the integration’s settings.

Home Assistant checks for firmware updates online every six hours. Install
updates through the Maytronics app.

## Troubleshooting

- **Skimmi doesn’t appear during setup.** Close the app, wake the robot,
  check Bluetooth range, and repeat the three-second pairing step.
- **The robot is connected but needs a restart.** Use **Reboot** on the
  device page. Bluetooth disconnects while the robot restarts.
- **The robot responds to its button but still doesn’t appear.** Hold the
  button for about 30 seconds and release it after the blue flash. This
  forces a restart. Wait for the green heartbeat, then try pairing again.

## More information

- [Connection settings, sensors, firmware events, and automations](ADVANCED.md)
- [Standalone Bluetooth CLI and tests](CLI.md)
- [Bluetooth protocol](PROTOCOL.md)
- [MIT licence](LICENSE)
