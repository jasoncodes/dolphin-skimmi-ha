# Dolphin Skimmi reference

[Setup and everyday controls](README.md) · [Bluetooth protocol](PROTOCOL.md) · [CLI and tests](CLI.md)

## Sensors and cycle estimates

Battery, operating-state, operating-mode, and diagnostic telemetry entities
report the latest values. Operating state exposes the raw lifecycle state.
Operating mode presents `idle`, `cleaning`, `manual`, or `pickup` for frontend
use. The cleaning program sensor reports only automatic programs and retains
the last automatic program while the robot is under manual or pickup control.

Only Eco provides an estimated completion time. In polling modes, a
missed Eco start is estimated at the
midpoint between consecutive successful idle and cleaning polls, provided the
cleaning cycle counter increases by exactly one. Either poll can include a full
update. A failed poll breaks the pair.

## Manual control and pickup

The [dashboard example](universal-remote-card.yaml) repeats held commands and
uses a five-second timeout for momentary actions if the release is missed.
Latched commands persist until stopped or replaced.

Manual drive and front-paddle actions support bounded momentary commands.
Cleaning and mode-change commands require a matching success ACK within ten
seconds. Manual motor changes are sent immediately, and bounded-command
deadlines start after the write. Current motor intent repeats every second.
Successful motor ACKs form a shared heartbeat, with recovery after five seconds
of ACK silence.

The integration sends the captured manual-exit command when Stop is pressed,
after a 20-second manual idle grace (or once a longer bounded command expires),
and during manual reconnect cleanup.
It does not drop an active manual BLE session just because debug battery-log
telemetry went stale. Battery and status polling continue.

The vacuum also exposes `pickup_control` with `spin`, `come_over`, and `stop`
actions, plus native Spin, Come over, and Cancel pickup buttons. Movement sends
a forward latch for Come over or a left-turn latch for Spin, with pickup mode
enabled. Steering temporarily overrides the latch. Release restores it. Before
either drive motor reverses, both drive motors stop for 250 ms while the front
paddle keeps its requested speed. New input during that pause supersedes the
pending direction. Motor intent repeats every second using the shared manual
ACK heartbeat. An idle status clears the latch, so wall detection cannot
restart motion. Cancel pickup clears
motion, sends all-off, and exits manual/pickup mode. Left and right turns also
support ordinary manual latching.
Effective-command sensors expose observed control state.

## Connection modes

For implementation details, see [Connection ownership](CONNECTION_MANAGEMENT.md).

The Configure dialog offers four policies. **Adaptive** is the default.

- **On demand** connects for a control or update request, takes a battery/status
  snapshot, then disconnects.
- **Polling** takes snapshots on the configured interval and disconnects
  afterward, including during automatic cleaning or charging.
- **Adaptive** polls while idle and holds the connection for cleaning or charge
  current above 100 mA. It also holds when charge source indicates charging and
  battery SoC is at least 100%. After two qualifying low-current battery logs,
  it keeps the existing connection for the configured post-activity hold and
  reports `post_charge`. Resumed charging clears the countdown.
- **Stay connected** keeps the connection and continuous telemetry.

Manual control holds the connection until motion is stopped in every mode.
In short connection modes, a session that observes manual control, pickup, or
cleaning followed by idle stays connected for the configured hold (`post_activity`).
**Post-activity connection hold** sets the duration for both holds. It defaults
to five minutes, and zero disables both.
Ordinary polls do not extend the hold. New activity starts a fresh countdown
when it ends.
Temporary disconnect releases an intentionally held BLE session for 30 seconds.
It is unavailable during ordinary short snapshots or while disconnected.
**Update quick** requests a snapshot in every mode.
**Update full** requests the richer battery telemetry in every mode.
Temporary connect holds a short-mode connection for ten minutes, then resumes
the normal connection policy. It is unavailable in Stay connected mode and
requests a short-mode connection when one is not already active. The assertion
is cleared if the connection drops or Temporary disconnect is pressed.

Connection status reports the current BLE transport state. Connection reason
reports the highest-priority connection assertion, including `stay_connected`,
`manual` (including pickup), `temporary`, `full_update`, `quick_update`, `cleaning`,
`recovery`, `charged`, `charging`, `charging_full_update`, `post_charge`,
`post_activity`, `config`, `poll`, `reconnect`, or `none`.

If the robot changes its Bluetooth address, the integration rediscovers it by
its configured name and Skimmi advertisement signature. When the saved address
is missing, it allows 30 seconds for discovery before requesting a bounded
active scan through Home Assistant. Failed discovery retries at most every five
minutes. This also collects identity fields missing from passive advertisements
when an ESPHome proxy uses Auto scanning mode.

Missing telemetry replies, snapshot timeouts, zero SoC, or implausible battery
voltage start a five-minute recovery hold on the existing connection. Recovery
retries battery, status, and device-information reads every 30 seconds while
retaining debug notifications. Fresh valid replies from all three end recovery
early. Otherwise Bluetooth resets at the fixed deadline. Repeated faults do
not extend the hold. Manual control takes display priority over recovery, and
motor ACK safety timeouts still act immediately. The CLI shares this telemetry
recovery policy.

The polling interval defaults to one minute and must be at least one minute.
Telemetry and configuration reads share a queue. Only one read
is sent at a time, advancing on a matching reply or a ten-second timeout.
Manual motor commands and stop/release writes bypass this read wait. Both the
integration and CLI use this policy, and debug logs include each read's latency
and completion outcome.
After stale scheduled telemetry recovers, the integration requests one full
update regardless of the periodic deadline, reusing any full update already
underway or received in that connection. This restores uptime and other
debug-log telemetry that ordinary status and battery reads cannot provide.
A separate full-update interval defaults to 30 minutes. When due, a
scheduled snapshot waits up to 30 seconds for the richer battery telemetry.
Setting this interval to zero disables these extended samples. Last full
update records the most recent full battery telemetry update.

Snapshot values remain available between short connections. With periodic
full-update sampling enabled, sampled uptime and PV voltage also remain available
until a sample fails. During scheduled polling, consumption and charge current
are unknown between connections. They become available from fresh samples
during a held session.

Ordinary polling gaps retain the observed vacuum activity. After two poll
intervals plus a 30-second grace period without a successful status refresh,
live state becomes unavailable until a successful refresh restores it.

## Firmware message events

Each checksum-valid structured firmware debug message received during an
active BLE session fires a `dolphin_skimmi_debug_message` Home Assistant event.
Event data contains `device_id` (the Home Assistant device shared by the
vacuum, buttons, and sensors), `address` (the configured Bluetooth address),
`severity`
(`info`, `warning`, or `error`), `firmware_timestamp_ms` (the firmware counter, not a
calendar timestamp), `facility`, and `message`. Repeated messages each fire
an event. Battery messages and routine detection messages are included.
Automations choose which messages matter.

For example, this automation trigger matches the explicit IR sensor warning
without interpreting the numeric detection masks. Replace the device ID with
your robot's Home Assistant device ID (also returned by
`device_id('vacuum.your_skimmi')` in Home Assistant's template editor, using
your vacuum's entity ID).

```yaml
triggers:
  - trigger: event
    event_type: dolphin_skimmi_debug_message
    event_data:
      device_id: "YOUR_SKIMMI_DEVICE_ID"
      facility: Scan
      message: Left or Right IR Sensor Stuck Below Object Detection
```

Conditions and recovery actions belong in the automation. The integration
does not automatically reboot in response to firmware messages. These events
do not require DEBUG logging, change the connection policy, or replay messages
missed while disconnected. The decoder only emits complete, structured records.

## Firmware update availability

The Firmware update entity replaces the Software version sensor. It shows the
installed version reported over Bluetooth and checks Maytronics' shared Skimmi
firmware catalogue every six hours over HTTPS. All discovered Skimmi devices
use device type `0x64`, matching the catalogue's `64/SM` path. No account is
required. Install firmware updates through the Maytronics app.

The installed version is retained between Bluetooth sessions and restored after
Home Assistant restarts. Before the first version report, the update state is
unknown. A failed or invalid catalogue response makes the entity unavailable
until a successful check. Catalogue checks do not connect to the robot.

Existing `sensor.<device>_software_version` references need to change to
`update.<device>_firmware`. The version is its `installed_version` attribute.
The obsolete sensor registry entry is removed when the integration reloads.

## Restarting over Bluetooth

Use the **Reboot** configuration button or the interactive CLI command
`reboot` to restart the robot over BLE. The command waits for an acknowledgement.
Bluetooth then disconnects while the robot restarts. It was confirmed on
firmware 21.33 by a successful ACK and reset uptime. It requires a responsive
command handler and has not recovered the observed state where BLE connects
but commands receive no acknowledgements.
