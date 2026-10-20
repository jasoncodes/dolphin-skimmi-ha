# Dolphin Skimmi CLI and tests

Run these commands from the repository root with [uv](https://docs.astral.sh/uv/)
installed. The CLI requires Python 3.11 or newer.

## Direct Bluetooth

Disable the Home Assistant integration for this robot before running the CLI.

```sh
uv run python cli.py --interactive
```

The CLI subscribes to binary and debug notifications, sends startup telemetry
queries, and continues telemetry scheduling. Its prompt uses the same shared
control engine as Home Assistant. `start` starts Eco by default. Passing a mode
starts it immediately.

```text
start [eco|edge-free|edge|leaves]
stop
manual <right> <left> <front> [seconds]
reboot
send <opcode> [payload-hex]
```

`manual` uses signed decimal motor speeds from -128 through 127 and defaults
to a one-second deadline. `manual 0 0 0` sends an immediate all-off. A raw
`send` waits for a matching protocol response without requiring a success
ACK. It bypasses start/stop sequencing, status confirmation, and timed motor
stopping. A four-byte `0x0109` send is followed by an all-off during CLI
shutdown.

The diagnostic commands `status`, `info`, `poll-config`, `services`, and `quit`
remain available. `poll-config` is backed by the same dependency-free request
correlation helper used by any other frontend. Its output is only formatted by
the CLI.

`poll-config <seconds> <interval> <max-in-flight> <group>/<parameter> ...`
repeatedly reads configuration values for a bounded duration, using
hexadecimal group and parameter numbers. It prints timestamps, decoded values,
and raw replies, or an error/timeout for each request. Up to eight requests may
be in flight. This example permits four concurrent requests.

```text
poll-config 60 1 4 15/00 15/01 15/02
```

Without `--interactive`, the CLI stays connected until interrupted. Use
`--no-stay-connected --listen-seconds 30` for a bounded listening session,
`--no-debug` for quieter output, or `--address` to skip scanning. `--name`
defaults to `SKIMMI_NAME`. Without either, discovery uses the manufacturer
advertisement signature.

## ESPHome proxy

Install the optional transport dependencies.

```sh
uv sync --extra proxy
uv run --extra proxy python cli.py --interactive
```

Set `SKIMMI_PROXY_HOST` and `SKIMMI_PROXY_API_KEY`, or pass `--proxy-host` and
`--proxy-api-key`. A proxy host enables proxy mode automatically.
Use `--address` to select a specific device, or `--name` to match its advertised
name. An address takes precedence over a name. Without either, the CLI selects
the first matching Skimmi advertisement.

## Tests

To run the shared protocol and telemetry tests, use the test extra.

```sh
uv sync --extra test
uv run --extra test pytest -q tests/test_dolphin_skimmi_protocol.py tests/test_dolphin_skimmi_telemetry.py
```

Home Assistant tests require Python 3.14.2 or newer.

```sh
uv sync --extra test --extra ha-test
uv run --extra test --extra ha-test pytest -q
```

The `ha-test` and `proxy` extras use separate environments because their
Bluetooth dependency constraints conflict.
