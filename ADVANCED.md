# Dolphin Skimmi reference

[Setup and everyday controls](README.md) · [Bluetooth protocol](PROTOCOL.md) · [CLI and tests](CLI.md)

## Sensors and cycle estimates

Battery, operating-state, operating-mode, and diagnostic telemetry entities
report the latest values. Operating state exposes the raw lifecycle state.
Operating mode presents `idle`, `cleaning`, `manual`, or `pickup` for frontend
use. The cleaning program sensor reports only automatic programs and retains
the last automatic program while the robot is under manual or pickup control.

Only Eco provides an estimated completion time.

## Connection modes

For implementation details, see [Connection ownership](CONNECTION_MANAGEMENT.md).

The Configure dialog offers four policies. **Adaptive** is the default.

- **On demand** connects for a control or update request, takes a battery/status
  snapshot, then disconnects.
- **Polling** takes snapshots on the configured interval and disconnects
  afterward, including during automatic cleaning or charging.
- **Adaptive** polls while idle and holds the connection for cleaning or charge
  current above 100 mA. It also holds when charge source indicates charging and
  battery SoC is at least 100%.
- **Stay connected** keeps the connection and continuous telemetry.

Manual control holds the connection until motion is stopped in every mode.
Connection status reports the current BLE transport state. Connection reason
reports the highest-priority connection assertion, including `stay_connected`,
`manual` (including pickup), `temporary`, `full_update`, `quick_update`, `cleaning`,
`charged`, `charging`, `charging_full_update`, `config`, `poll`, `reconnect`, or `none`.

The polling interval defaults to one minute and must be at least one minute.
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
