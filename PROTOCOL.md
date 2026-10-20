# Dolphin Skimmi 200/300 BLE Protocol

This document defines the BLE protocol used by the Dolphin Skimmi 200/300 and
how to discover, connect to, monitor, and control the device.

The layouts and examples below describe observed Skimmi traffic. Numeric
values outside the documented set must be preserved without assigning them
a meaning.

Unless stated otherwise:

- Opcodes are written in canonical **big-endian notation** as 16-bit values.
  For example, system status is `0x0107`. The opcode field is serialized
  little-endian, so `0x0107` appears on the wire as `07 01`.
- Multi-byte integers in message bodies are little-endian.
- Body offsets start at zero and do not include the 12-byte frame header.
- GATT services and characteristics are identified by UUID.
- “Observed” means the value occurred on the tested Skimmi; it does not imply a
  complete firmware enum.

## Protocol stack at a glance

```text
BLE advertisement
  Nordic UART Service UUID + Maytronics manufacturer signature
    |
BLE connection and OS bond/encryption
    |
Nordic-UART-like GATT service
    |-- write characteristic: framed client requests
    |-- binary notify characteristic: framed responses
    `-- debug notify characteristic: firmware text records
```

The binary and debug characteristics are separate byte streams and require
separate parsers.

## Discovery

### Advertisement signature

A confirmed Skimmi advertisement contains all of the following:

| Item | Confirmed value |
|---|---|
| Complete 128-bit service UUID | `6e400001-b5a3-f393-e0a9-e50e24dcca9e` |
| Manufacturer company ID | `0x0893` |
| First manufacturer payload byte | `0x64` |

The manufacturer element begins:

```text
ff 93 08 64 ...
```

Here, `93 08` is company ID `0x0893` in little-endian order and `64` is the
Skimmi discriminator.

The Maytronics One Android app (1.2.1) lists `skimmi.200` and `skimmi.300`
as separate series. Its BLE scanner checks the first manufacturer payload
byte against a single Skimmi family code (`0x64`). This supports using the
same discovery rule for both models. Only the Skimmi 300 has been tested
with this integration.

The bytes following `0x64` may contain device-specific data and are intentionally
omitted. A scanner should match company ID `0x0893`, payload prefix
`0x64`, and preferably the NUS service UUID. It should not depend on a local
name or fixed BLE address.

The UUID appears little-endian inside the raw AD element:

```text
11 06 9e ca dc 24 0e e5 a9 e0 93 f3 a3 b5 01 00 40 6e
```

Address presentation and stability are platform-specific. Retain the discovery
record supplied by the BLE stack rather than assuming a fixed address.

### Scanning guidance

1. Perform an active BLE scan.
2. Select connectable advertisements containing the service and manufacturer
   signature above.
3. Retain the platform discovery object or identifier for connection.
4. Treat the local name as a display label, not the protocol identity.

## Pairing, connection, and subscription

### Bonding and encryption

Bonded connections reuse a Bluetooth long-term key (LTK): observed connections
issue `LE Start Encryption` and then report `Encryption Enabled`. The
application messages described here contain no PIN, login, or key exchange.

A client should therefore ask its BLE stack to pair/bond when required, then
connect normally. Pairing is managed by the host Bluetooth stack.

Only one BLE central can be connected to the robot at a time. This has been
verified directly. Disconnect an existing central before connecting another.

### GATT service and characteristics

All confirmed application characteristics are under the Nordic UART Service:

| Role | UUID | Confirmed access |
|---|---|---|
| Service | `6e400001-b5a3-f393-e0a9-e50e24dcca9e` | service |
| Binary notification | `6e400002-b5a3-f393-e0a9-e50e24dcca9e` | notify |
| Request write | `6e400003-b5a3-f393-e0a9-e50e24dcca9e` | write without response |
| Debug/log notification | `6e400004-b5a3-f393-e0a9-e50e24dcca9e` | notify |
| Binary CCCD | standard UUID `0x2902` | read/write |

Captured traffic sends requests as ATT Write Commands, so the client should use
write without response. Command completion is signalled by a framed binary
notification, not by an ATT Write Response.

Binary notifications are enabled by writing `01 00` to the binary CCCD and are
disabled with `00 00` on orderly disconnect. Subscribe to both notification
UUIDs before sending requests.

Debug notifications were visible very early in captured connections, sometimes
before the captured binary CCCD write. Do not depend on that accident;
explicitly subscribe to the debug characteristic too.

### MTU and fragmentation

Captured clients requested ATT MTUs of 293 or 527. The Skimmi consistently
answered with MTU 156. Applications should not require either request value.

Binary frames and debug records may be split across notifications. A client
must buffer bytestreams and reconstruct protocol units; one notification is not
necessarily one binary frame or one debug line. It should also accept multiple
complete units in one callback.

## Binary message framing

### Layout

Every confirmed binary request and response has this layout:

| Offset | Size | Meaning |
|---:|---:|---|
| 0 | 4 | Magic value `0x4A4B4C4D`, `u32le` |
| 4 | 1 | Destination: `0x64` (Skimmi) in requests; `0x6E` (central) in responses |
| 5 | 1 | Source: `0x6E` (central) in requests; `0x64` (Skimmi) in responses |
| 6 | 2 | Reserved/constant `0a 0a` |
| 8 | 2 | Opcode, `u16le` |
| 10 | 2 | Body length, `u16le` |
| 12 | N | Message body |
| 12+N | 4 | CRC, `u32le` |

The minimum frame length is 16 bytes and total length is `16 + N`. The canonical
magic value `0x4A4B4C4D` is serialized little-endian, so it appears on the wire
as `4d 4c 4b 4a`.

The destination and source are separate one-byte endpoint fields. Requests
therefore contain destination `0x64`, source `0x6e`; responses contain
destination `0x6e`, source `0x64`. Treat these as numeric endpoint bytes, not
as an ASCII direction or text field. The Skimmi endpoint value `0x64` is the
same value used as the Skimmi discriminator in the advertisement manufacturer
data.

Example status request:

```text
4d4c4b4a 64  6e  0a0a 0701      0000 ec3a542b
magic_le dst src ---- opcode_le len  CRC
```

Example successful stop response:

```text
4d4c4b4a 6e  64  0a0a 0103      0400 50000000 51d6b7e8
magic_le dst src ---- opcode_le len  body     CRC
```

Treat the opcode as a canonical 16-bit value and encode it with `u16le`; do not
construct the field by decoding the displayed big-endian hexadecimal digits
directly as bytes.

### CRC

The trailer is a non-reflected, no-final-XOR CRC-32 variant:

| Property | Value |
|---|---|
| Width | 32 bits |
| Polynomial | `0x04C11DB7` |
| Initial register | `0xC704DD7B` |
| Input reflection | false |
| Output reflection | false |
| Final XOR | none |
| Covered bytes | frame offset 4 through the last body byte |
| Stored form | resulting 32-bit value, little-endian |

The four-byte magic field and the CRC field itself are excluded. The CRC can
be calculated as follows:

```python
def skimmi_crc_trailer(frame_without_crc: bytes) -> bytes:
    crc = 0xC704DD7B
    for byte in frame_without_crc[4:]:
        crc ^= byte << 24
        for _ in range(8):
            if crc & 0x80000000:
                crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF
            else:
                crc = (crc << 1) & 0xFFFFFFFF
    return crc.to_bytes(4, "little")
```

Builder:

```python
def build_request(opcode: int, body: bytes = b"") -> bytes:
    assert 0 <= opcode <= 0xFFFF
    frame = (
        (0x4A4B4C4D).to_bytes(4, "little")
        + bytes((0x64, 0x6E))
        + b"\x0a\x0a" + opcode.to_bytes(2, "little")
        + len(body).to_bytes(2, "little") + body
    )
    return frame + skimmi_crc_trailer(frame)
```

### Stream parser requirements

A robust parser should:

1. Append notification bytes to a persistent buffer.
2. Search for the serialized magic bytes `4d 4c 4b 4a`, retaining the last
   three bytes when no full magic value is found so a split value is not lost.
3. Wait for 12 header bytes, decode the canonical opcode as
   `u16le(buffer[8:10])`, read `N = u16le(buffer[10:12])`, then wait for
   `16 + N` bytes.
4. Validate the destination/source pair, reserved bytes, a sane maximum body
   length, and CRC.
5. Dispatch valid frames and continue parsing any remaining bytes.
6. On malformed data, advance to the next plausible serialized magic value
   rather than losing the entire stream.

Clients should accept responses addressed to `0x6E` from source `0x64`
asynchronously and correlate them by opcode. At least one confirmed request
(`0x0207`) responds with a different opcode (`0x0330`), so a strict same-opcode
waiter is insufficient for every command.

### Response markers and acknowledgements

Control commands normally return the request opcode with four response bytes:

```text
50 00 00 00
```

`0x50` is the confirmed success marker. Invalid configuration requests also
produced:

```text
86 00 00 00
```

This is a confirmed non-success response. Treat any first byte other than
`0x50` as failure or an unspecified value and preserve all four raw bytes for
diagnostics.

## Recommended session startup

The captured reference request cluster was approximately:

1. Subscribe to binary and debug notifications.
2. Query configuration group `0x15`, parameter `0x01` (`0x0202`).
3. Query parameters `0x00` and `0x02`.
4. Request system status (`0x0107`).
5. Request device information (`0x0013`).
6. Repeat parts of the configuration/status cluster.

The duplicated queries are part of the captured reference sequence, not a
protocol requirement. An independent client can subscribe, request `0x0107`
and `0x0013`, then request only the configuration values it needs.

## Confirmed opcode summary

| Request opcode | Wire bytes | Response opcode | Wire bytes | Body length | Purpose |
|---|---|---|---|---:|---|
| `0x0107` | `07 01` | `0x0107` | `07 01` | 0 / 16 | System status |
| `0x0201` | `01 02` | `0x0201` | `01 02` | 5 / 4 | Write configuration parameter |
| `0x0202` | `02 02` | `0x0202` | `02 02` | 4 / 8 | Read configuration parameter |
| `0x0013` | `13 00` | `0x0013` | `13 00` | 0 / 40 | Device information and counters |
| `0x000D` | `0d 00` | `0x000D` | `0d 00` | 0 / 12 | Battery telemetry |
| `0x0207` | `07 02` | `0x0330` | `30 03` | 0 / 24 | Persistent diagnostic counters |
| `0x0206` | `06 02` | `0x0206` | `06 02` | 28 / 4 | Configure an eco duration preset |
| `0x0300` | `00 03` | `0x0300` | `00 03` | 8 / 4 | Start cleaning mode |
| `0x0301` | `01 03` | `0x0301` | `01 03` | 0 / 4 | Stop cleaning |
| `0x0109` | `09 01` | `0x0109` | `09 01` | 4 / 4 | Manual motor command |
| `0x010A` | `0a 01` | `0x010A` | `0a 01` | 0 / 4 | Exit manual-drive mode |
| `0x010C` | `0c 01` | `0x010C` | `0c 01` | 0 / 4 | Enter/request pickup mode |

The wire-byte columns show the canonical opcode serialized little-endian. The
body lengths are request/response lengths. `0x0330` is the response opcode for
`0x0207`.

## Queries and received data

### System status — request `0x0107`, response `0x0107`

Request body: empty.

Request frame:

```text
4d4c4b4a646e0a0a 0701 0000 ec3a542b
```

The response body is 16 bytes:

| Body offset | Size | Confirmed interpretation and values |
|---:|---:|---|
| 0 | 1 | Response marker, `0x50` |
| 1 | 1 | Main state: observed `0`, `2`, `4`, `7` |
| 2 | 1 | Secondary state: `0` while idle, `1` while running |
| 3 | 1 | State/source flags: observed `1`, `3`, `5` |
| 4 | 1 | Opaque byte; observed `0` |
| 5 | 1 | Battery state of charge, percent (`0..100`) |
| 6 | 1 | Opaque byte; observed `0` |
| 7 | 1 | Selected cycle duration in minutes: observed `20`, `45`, `90` |
| 8 | 4 | Opaque little-endian value; observed zero |
| 12 | 1 | Error code: `0x00` normal; `0xCC` during front-motor fault captures |
| 13 | 1 | Cycle type: `0` normal/default; `5` observed in pickup mode; `8` observed in manual mode |
| 14 | 1 | Operation: `0` fast/edge-free, `0x11` eco, `0x20` leaves, `0x21` edge |
| 15 | 1 | Opaque byte; observed `0` |

State correlations established from controlled runs:

- Main state `0` is initializing.
- Main state `2` is active/cleaning.
- Main state `4` is finishing.
- Main state `7` is idle/stopped.
- Preserve undocumented main states as their raw numeric values.
- Secondary state `1` accompanies running; `0` accompanies idle.
- State/source value `1` is the non-charging baseline.
- Bit `0x02` in offset 3 indicates AC-adapter charging. Captured value `3` is
  baseline bit `1` plus this bit.
- Bit `0x04` indicates solar charging. Captured value `5` is baseline bit `1`
  plus this bit.

The error code at offset 12 is not an instantaneous indication of the current
physical condition. `0xCC` can persist after the obstruction has cleared and
the robot has resumed normal operation. Do not assume that a nonzero value
means the fault is still active, or that it will clear immediately after
recovery.

Determine the charge source from offset 3, not from debug `pv` voltage or
charge-current values. In particular, value `5` identifies solar but does not
set the `0x02` AC charging bit.

Example AC-charging response body:

```text
50 07 00 03 00 24 00 5a 00000000 00 00 11 00
```

Example active eco response body:

```text
50 02 01 01 00 46 00 14 00000000 00 00 11 00
```

The status response is a snapshot. Polling every few seconds is sufficient for
UI state; debug telemetry arrives independently.

`0x00` (and the observed baseline value `0x01`) means not charging, `0x02`
means AC adapter, and `0x04` means solar. The source bits are independent of
the debug `pv` voltage and `chgCur` values; analog values alone must not be used
to classify the source. Preserve other flag combinations as raw values.

### Read configuration parameter — request `0x0202`, response `0x0202`

Request body:

```text
<group:u8> <parameter:u8> 04 00
```

For example, group `0x15`, parameter `0x01`:

```text
request body: 15 01 04 00
full frame:   4d4c4b4a646e0a0a 0202 0400 15010400 f5b3946a
```

Successful response body:

| Offset | Size | Meaning |
|---:|---:|---|
| 0 | 1 | `0x50` success |
| 1 | 1 | echoed group |
| 2 | 1 | echoed parameter |
| 3 | 1 | value size, observed `1` or `2` |
| 4 | 4 | value storage; read the first `size` bytes little-endian |

Examples:

```text
50 15 01 02 b0 04 00 00  # 1200
50 15 01 02 8c 0a 00 00  # 2700
50 15 02 02 8c 0a 00 00
```

Invalid queries can return body `86 00 00 00` without echoing the requested
group and parameter.

### Configuration parameters

These are the configuration values observed through `0x0202`. Values outside
the listed observations remain uninterpreted.

| Group | Parameter | Size | Observed value | Interpretation |
|---:|---:|---:|---|---|
| `0x15` | `0x01` | 2 | `1200`, `2700` | Eco cleaning duration, seconds |
| `0x15` | `0x02` | 2 | `0`, `120`, `600`, `2700` | Daytime delay input, seconds |
| `0x13` | `0x02` | 2 | `5400`, `7200` | Nighttime delay input, seconds |
| `0x08` | `0x01` | 1 | `10` | Unknown |
| `0x0a` | `0x00` | 2 | `100` | Unknown |
| `0x0a` | `0x01` | 2 | `300` | Unknown |
| `0x10` | `0x00` | 1 | `0x50` | Success marker returned by this query |

### Device information — request `0x0013`, response `0x0013`

Request body: empty.

Request frame:

```text
4d4c4b4a646e0a0a 1300 0000 cdf76da1
```

The response body is 40 bytes. The identifier encoding, version fields, PCB
operating hours and minutes, cleaning-cycle counter, and charging counter are
confirmed.

| Body offset | Size | Confirmed interpretation |
|---:|---:|---|
| 0 | 1 | `0x50` success |
| 1 | 1 | identifier length; observed value `8` |
| 2 | 20 | NUL-padded ASCII device identifier / serial number |
| 22 | 2 | little-endian cleaner software version major (`sw_version_major`), observed `21` |
| 24 | 2 | little-endian cleaner software version minor (`sw_version_minor`), observed `20` |
| 26 | 2 | little-endian boot software version major (`boot_sw_version_major`), observed `1` |
| 28 | 2 | little-endian boot software version minor (`boot_sw_version_minor`), observed `330` |
| 30 | 1 | observed `0` |
| 31 | 2 | little-endian PCB operating hours |
| 33 | 2 | little-endian PCB operating minutes |
| 35 | 2 | little-endian cleaning-cycle counter |
| 37 | 2 | little-endian charging counter |
| 39 | 1 | observed `0` |

Offsets 22 and 24 contain the cleaner software version major and minor
components. Values `21` and `20` represent version `21.20`.

### Battery telemetry — request `0x000D`, response `0x000D`

Request body: empty. Empty-body requests returned valid responses; a padding
byte is not required.

The response body is 12 bytes:

| Offset | Size | Meaning and unit |
|---:|---:|---|
| 0 | 1 | `0x50` success |
| 1 | 1 | battery type/state, observed `0` |
| 2 | 2 | battery voltage, `u16le` millivolts |
| 4 | 2 | consumption current, `s16le` milliamps |
| 6 | 2 | battery temperature, `u16le` tenths of °C |
| 8 | 1 | state of charge, percent |
| 9 | 1 | additional SOC byte, observed `0` |
| 10 | 2 | status word, observed `0` |

Confirmed examples:

```text
50 00 af2d 2400 f100 63 00 0000
50 00 af2d 2100 f100 63 00 0000
```

The first decodes to 11.695 V, 36 mA, 24.1 °C, and 99%. These values matched
nearby firmware debug telemetry. Treat current as signed even though retained
examples were positive.

### Diagnostic counters — request `0x0207`, response `0x0330`

Request body: empty.

The 24-byte response body is:

| Offset | Size | Confirmed encoding |
|---:|---:|---|
| 0 | 1 | `0x50` success |
| 1 | 4 | `u32le` counter A: PCB operating seconds |
| 5 | 4 | `u32le` counter B: seconds |
| 9 | 4 | `u32le` counter C: seconds |
| 13 | 4 | `u32le` counter D: seconds |
| 17 | 4 | `u32le` counter E: solar charging seconds |
| 21 | 3 | observed zero padding |

Example:

```text
50 3cc13400 4e7f1b00 4e7f1b00 4e7f1b00 9c230100 000000
```

All five counters are measured in seconds. The device refreshes these counters
every five minutes. The device-information response `0x0013` reports PCB
operating hours and minutes separately.

Counters B, C, and D were equal across observed responses and persisted
across reconnects. Each advanced by about 2,700 seconds during a controlled
45-minute cleaning run and stopped advancing during overnight low-battery
sleep. Their individual meanings remain unknown. Expose them as raw seconds.

Counter E tracks solar charging in seconds. It advanced during solar charging
and nearly stopped when charge current fell close to zero, even though PV
voltage was still present. Expose its raw count in seconds.

## Commands and sent data

### `0x0317`: reboot

Send an empty body (wire opcode `17 03`). On firmware 21.33 the robot acknowledged
with `50 00 00 00`, disconnected, and restarted. It can reset even if the
ACK does not reach the client. Send the command once, then reconnect and
check uptime to confirm the restart.

Request: `4d4c4b4a646e0a0a17030000414ef1df`.
ACK: `4d4c4b4a6e640a0a170304005000000091a66a98`.

### `0x0201`: write a configuration parameter

The generic setter body has the form
`<group:u8> <parameter:u8> <length:u8> <value:little-endian>`. The value is
encoded in little-endian order and the request body is five bytes for a
two-byte value.

```text
request opcode: 0x0201
request body:  <group> <parameter> 02 <value:u16le>
success body:  50 00 00 00
```

The four-byte response body uses `0x50` as the success marker. A non-success
response should be treated as a rejected write; this opcode does not imply that
every group/parameter is writable.


### `0x0206`: configure eco duration

This 28-byte request was captured for short, medium, and long eco
selections. It returns the normal four-byte success ACK.

Body template:

```text
15 04 00 01
11 01 04 <duration_seconds:u32le>
02 04    <duration_seconds:u32le>
03 04    00 00 00 00
00 00 00 00 00
```

Confirmed presets:

| Selection | Seconds | Duration bytes | Complete request frame |
|---|---:|---|---|
| Short | 1200 | `b0 04 00 00` | `4d4c4b4a646e0a0a06021c0015040001110104b00400000204b00400000304000000000000000000e5fb40f7` |
| Medium | 2700 | `8c 0a 00 00` | `4d4c4b4a646e0a0a06021c00150400011101048c0a000002048c0a0000030400000000000000000007e01b7a` |
| Long | 5400 | `18 15 00 00` | `4d4c4b4a646e0a0a06021c00150400011101041815000002041815000003040000000000000000000abf8b15` |

Use the complete preset bodies above; no day/night pause fields are defined in
this layout.

Response body:

```text
50 00 00 00
```

### `0x0300`: start cleaning

Request body length: 8. Response: normal success ACK.

The following complete bodies were captured while selecting named modes:

| Action | Body | Operation byte at offset 1 |
|---|---|---:|
| Start eco | `00 11 00 78 00 00 00 00` | `0x11` |
| Start edge-free/fast | `00 00 00 5a 00 78 00 00` | `0x00` |
| Start edge | `09 21 00 5a 00 78 00 00` | `0x21` |
| Start leaves capture | `00 20 00 5a 00 78 00 00` | `0x20` |
| Start from manual-mode context | `00 11 00 00 00 78 00 00` | `0x11` |

The mode association and whole working bodies are confirmed; treat individual
offsets as opaque. Prefer replaying a known complete body instead of
constructing new combinations.

Eco start frame:

```text
4d4c4b4a646e0a0a 0003 0800 0011007800000000 3ab125ed
```

Response:

```text
4d4c4b4a6e640a0a 0003 0400 50000000 9b0a16b3
```

For eco, the captured order is `0x0206` configuration, successful ACK, then
`0x0300` start.

### `0x0301`: stop cleaning

Request body: empty.

```text
request:  4d4c4b4a646e0a0a 0103 0000          3e070ae8
response: 4d4c4b4a6e640a0a 0103 0400 50000000 51d6b7e8
```

The ACK means the command was accepted, not necessarily that all motors are
already stationary. Continue polling `0x0107` until the robot reaches the
observed idle state (`main state 7`, secondary state 0), and use debug messages
for additional diagnostics.

### `0x0109`: manual drive/motor command

Request body:

```text
<right_speed:s8> <left_speed:s8> <front_speed:s8> 00
```

Offsets 0, 1, and 2 are signed 8-bit paddle speeds:

| Body offset | Paddle | Required interpretation |
|---:|---|---|
| 0 | Right drive paddle | `s8` speed |
| 1 | Left drive paddle | `s8` speed |
| 2 | Front leaf-capture paddle | `s8` speed |
| 3 | Reserved | Must be `0x00` |

Tests with nonzero values at offset 3 failed to produce the requested
motor movement. No other function has been established for this byte.

Negative speeds drive the corresponding paddle forward, positive speeds drive
it in reverse, and zero stops it. The absolute value controls speed. Decode a
raw byte below `0x80` as-is and a byte at or above `0x80` as `raw - 0x100`.
For example, `0xFF` is `-1`, `0x01` is `+1`, `0x9C` is `-100`, `0x64` is
`+100`, and `0x80` is `-128`. Controlled tests confirmed that small absolute
values move more slowly than larger values.

Official-app joystick capture examples:

| Action | Body | Decoded speeds `(right, left, front)` |
|---|---|---|
| Drive stopped, front paddle forward | `00 00 f6 00` | `(0, 0, -10)` |
| All paddles stopped / initialization | `00 00 00 00` | `(0, 0, 0)` |
| Full forward | `9c 9c f6 00` | `(-100, -100, -10)` |
| Half forward | `d8 d8 f6 00` | `(-40, -40, -10)` |
| Full reverse | `64 64 f6 00` | `(+100, +100, -10)` |
| Half reverse | `28 28 f6 00` | `(+40, +40, -10)` |
| Full right | `64 9c f6 00` | `(+100, -100, -10)` |
| Half right | `28 d8 f6 00` | `(+40, -40, -10)` |
| Full left | `9c 64 f6 00` | `(-100, +100, -10)` |
| Half left | `d8 28 f6 00` | `(-40, +40, -10)` |

The joystick also generated intermediate pairs while tracing circles, proving
that the drive bytes are not limited to the table's cardinal values.

Captured held joystick commands repeat about every 150 ms (roughly 6–7 Hz),
and the robot ACKs each accepted command with `50 00 00 00`. That rate
describes the official app, not a protocol requirement: user testing
confirms that a refresh every few seconds is sufficient for held manual
control. Motor ACKs contain no request identifier or echoed motor body, so
they cannot distinguish individual commands when multiple writes are
outstanding. Stop periodic motor writes before changing modes. On joystick
release, send `00 00 f6 00` if the front paddle should continue forward, or
`00 00 00 00` to stop all paddles. The official app drives the front paddle
with `f6` (`-10`) during manual control, but this is not a requirement. Use
`00` in the third payload byte to keep the front paddle stopped. The right,
left, and front paddles can be controlled individually. On orderly shutdown
or an internal exception, send one all-off frame before disconnecting.

The first manual `0x0109` can carry the requested motor body (for example,
`00 00 f6 00`) after obtaining system status. Observed success ACKs are
followed by status reporting cycle type `8` (manual mode). A separate all-
off `0x0109` is not required to enter manual mode. Continue refreshing the
requested body while movement is held; an entry ACK alone does not establish
physical motion. When no further manual requests are sent, the motors stop
after about 32 seconds and the robot emitted:

```text
[Mngr] Set state 1
```

Manual commands expire after inactivity. `Set state 1` also occurs in ordinary
stop transitions; interpret it alongside system status and motor commands.

Useful complete frames:

```text
drive-stop/front-forward: 4d4c4b4a646e0a0a090104000000f600de639d86
all-off:                 4d4c4b4a646e0a0a090104000000000099c57390
forward:                 4d4c4b4a646e0a0a090104009c9cf600bbfa0baa
reverse:                 4d4c4b4a646e0a0a090104006464f60043face8b
left:                    4d4c4b4a646e0a0a090104009c64f60053a42c18
right:                   4d4c4b4a646e0a0a09010400649cf600aba4e939
ACK:                     4d4c4b4a6e640a0a09010400500000004ddb95a2
```

Two additional bodies are confirmed in official-app pickup captures:

| Official-app action capture | Body | Decoded speeds `(right, left, front)` |
|---|---|---|
| Pickup spin/search | `e2 1e f6 00` | `(-30, +30, -10)` |
| Come over example | `a6 a6 f6 00` | `(-90, -90, -10)` |

Those captures show the official app driving the front paddle at `-10` during
these actions. This is an observed choice, not a requirement for other
clients. To keep the front paddle stopped during pickup, use `00` in the third
payload byte; for example, send `e2 1e 00 00` for spin/search or
`a6 a6 00 00` for come over.

The signed encoding also permits independent front-paddle control. User testing
confirms equal-magnitude normal forward and reverse commands: `00 00 f6 00`
drives it forward at `-10`, `00 00 0a 00` drives it in reverse at `+10`, and
`00 00 00 00` stops it. Manually reversing the front paddle has cleared
jams on multiple occasions.

### `0x010A`: exit manual-drive mode

Request body: empty. It returns a normal success ACK.

```text
request:  4d4c4b4a646e0a0a 0a01 0000          54742672
response: 4d4c4b4a6e640a0a 0a01 0400 50000000 13be774e
```

The official-app manual-exit capture sends `0x010A` directly. It does not show
a separate all-off `0x0109` immediately before the exit command.

### `0x010C`: enter/request pickup mode

Request body: empty. It returns a normal success ACK.

```text
request:  4d4c4b4a646e0a0a 0c01 0000          8810c9b2
response: 4d4c4b4a6e640a0a 0c01 0400 50000000 18697293
```

A working captured pickup sequence was:

1. Ensure an existing cleaning cycle is stopped and `0x0107` has settled idle.
2. Send all-off with opcode `0x0109` and body `00000000`.
3. Send `0x010C` with an empty body and wait for success.
4. Send the desired `0x0109` movement body for pickup spin/search as needed.
5. In come-over mode, the robot stops the motors when it reaches a wall. This
   behavior does not require the example payload shown above.
6. Send all-off and stop when complete.

Entering pickup while a cleaning cycle was active caused the robot to resume
cleaning later in controlled tests. Waiting for idle before pickup avoids that
confirmed interaction.

For a direct manual-to-pickup handoff, send and ACK the all-off `0x0109`, then
send `0x010C` without sending `0x010A`. The official-app capture showed status
change from manual (cycle type `8`) to pickup (cycle type `5`) after this
sequence. Sending `0x010A` first exits manual mode and was followed by a
rejected `0x010C` in observed traffic.

## Debug/log notification stream

The debug characteristic does not use the binary message framing above. It
carries firmware log records as a byte stream. A complete record observed at
ATT level is:

```text
4d 70 80 ff <text_length:u16be>
<text_length bytes of UTF-8/ASCII text>
<checksum:u16be>
```

The fixed synchronization magic is four bytes, `4d 70 80 ff`. The two bytes
that follow are the big-endian payload length; the leading `00` in all current
records is the high length byte, not part of the magic. The length counts bytes,
including the terminating `0d 0a` when present.

The trailer is a weighted 16-bit additive checksum, serialized big-endian. Let
`data` be the two encoded length bytes followed by the payload. The checksum is:

```python
checksum = 0x00FF
for weight, byte in enumerate(data, start=2):
    checksum += weight * byte
checksum &= 0xFFFF
```

Equivalently, for payload bytes `p[0]` through `p[n-1]`:

```text
checksum = (0x00FF + 3*n + sum((i + 4) * p[i])) mod 65536
```

For example, this complete record has an 89-byte (`0x0059`) payload and checksum
`0x4882`:

```text
4d7080ff 0059
[I] 175549841 : [Manager] Bat: v 11857, curr 47, temp 250, soc 100, pv 12148, chgCur 12\r\n
4882
```

The six-byte header, text, and two-byte checksum can arrive in separate
notifications. Treat the characteristic as a byte stream rather than assuming
one notification per record or per record field.

A correct receiver should maintain a dedicated debug buffer, resynchronize on
`4d 70 80 ff`, wait for the two-byte length and then `length + 2` following
bytes, validate the checksum, and decode only the payload. It should tolerate
malformed, incomplete, or checksum-invalid records and use UTF-8 replacement
rather than terminating the session.

### Text format

Most decoded lines have this form:

```text
[<severity>] <firmware_milliseconds> : [<subsystem>] <message>\r\n
```

Observed severities include `I` and `W`. The numeric timestamp behaves as a
firmware millisecond counter, not wall-clock time. Preserve the client receive
timestamp as well if event correlation matters. A payload can end with more
than one CRLF pair; strip trailing CR and LF bytes before parsing the line.

### Battery line

Confirmed battery telemetry format:

```text
[I] 1088281  : [Manager] Bat: v 11176, curr 89, temp 245,
soc 37, pv 5478, chgCur 1323
```

| Field | Scale |
|---|---|
| `v` | battery voltage in mV; divide by 1000 for V |
| `curr` | consumption current in mA; signed; divide by 1000 for A |
| `temp` | temperature in tenths of °C; divide by 10 |
| `soc` | percent |
| `pv` | PV/input voltage in mV; divide by 1000 for V |
| `chgCur` | charge current in mA; signed; divide by 1000 for A |

These lines were emitted about every 20 seconds. Use `0x0107` offset 3 to
distinguish AC from solar charging. One AC adapter sample reported `pv 175`
and `chgCur 420`. Multiplying those readings would incorrectly attribute
about 0.07 W to solar charging. At `soc 100`, present the battery as full
even when a charge-source flag or residual current remains.

### Confirmed operational messages

The debug stream includes the following text templates:

```text
[Detection] Detections = <integer>
[Scan] OBJECT IR Detection
[Scan] TURN ANGLE Detection
[Scan] HOSE IR Detection
[Scan] WALL IR Detection
[Scan] WALL HIT Detection
[Scan] OOW Detection
[Scan] Motors Fault - detectionBitMap = <integer>
[Detection] Motor fault motor index <n> with fault <n>
[Motion] Motors Rescue Motion Completed <n> Step
[Motion] IR Rescue Motion Completed <n> Step
[Scan] Stop scan - immediately = <0-or-1>
[Mngr] Set state 0
[Mngr] Set state 1
[CleanStat] Stop scan status <signed-status>
```

Additional debug templates:

| Subsystem | Template | Context established from logs |
|---|---|---|
| `Motion` | `SetMotorSpeedAndDir Failed for LEFT Motor. status = <signed-status>` | Left motor command failure |
| `Motion` | `MoveBaseStep::EnterStep: Failed to start motors` | Motion step could not begin |
| `Motion` | `Next Step <n> Iteration <n>` | Rescue/motion progression |
| `Motion` | `IRRescueMotion Completed <n> Iterations` | IR recovery completion |
| `Motion` | `Motors Rescue Motion Completed at Step <n> Iteration <n> with reason <n>` | Detailed motor-recovery completion |
| `Scan` | `Motors Rescue Failed - Stop Scan - Motion Completed Reason = <n>` | Recovery failed and scan was stopped |
| `SM` | `start MD while CLEANING` | Manual drive was requested during an active cleaning cycle |
| `Mngr` | `Set state 0` | Emitted after the initial no-motion `0x0109` request entered manual control |
| `Mngr` | `Set state 1` | Emitted when the manual-control inactivity timeout stopped the motors after about 32 seconds; also seen in ordinary stop transitions |
| `SM` | `Entered night mode = <n>, current PV power = <n> mW (voltage = <n> mV, saved current = <n> mA)` | Solar/night-mode decision telemetry |
| `Manager` | `Sender ID: <n>, status: <signed-status>` | Sender/result diagnostic; preserve numeric values |
| `IdleState` | `Failed to update history` | Persistent-history update failure |
| `CleanStat` | `Failed to update history` | Persistent-history update failure |
| `PRM` | `SetMulti param error <signed-status> at PcbTimeHandler.cpp line <n>` | Parameter update failure |
| `PRM` | `Set param error <signed-status> at ICyclicDataHandler.cpp line <n>` | Parameter update failure |
| `PRM` | `Set param error <signed-status> at CleaningState.cpp line <n>` | Cleaning-state parameter failure |

Directly adjacent named detection lines establish these mask correlations:

| Detection value | Named event seen with it |
|---:|---|
| `32768` (`0x8000`) | `OBJECT IR Detection` |
| `16384` (`0x4000`) | `TURN ANGLE Detection` |
| `64` or `128` | `HOSE IR Detection` in different runs/sensors |
| `48` (`0x30`) | `WALL IR Detection` |

Preserve other detection values, including observed values `32` and `8192`,
as raw masks. Interpret `WALL HIT Detection` as a text event; do not assign
it a numeric mask.

Motor-jam sequences can emit a motor fault bitmap, motor index/fault number,
and one or more rescue-motion step messages. Status error `0xCC` occurred during
front-motor fault captures, but loud physical jams and rescue messages can
occur before or without that status code. Monitor both channels when
diagnosing a jam.

Both timed and manually requested stops have produced:

```text
[Scan] Stop scan - immediately = 0
[Scan] Stop scan - immediately = 1
[Mngr] Set state 1
```

That trio proves a stop transition but does not distinguish why it happened.
During a pickup/wall test, `WALL IR Detection` followed by
`[CleanStat] Stop scan status -21` accompanied firmware-controlled stopping.
Come-over mode stops the motors when the robot reaches a wall and does not
require a particular payload.

## Device interaction workflows

### Read-only monitor

1. Discover by service UUID and manufacturer signature.
2. Pair/bond if the OS requires it, then connect.
3. Subscribe to binary and debug notifications.
4. Request `0x0013`, `0x0107`, desired `0x0202` parameters, and optionally
   `0x000D`.
5. Poll `0x0107` at a modest interval and parse debug records continuously.
6. Unsubscribe and disconnect cleanly.

### Start an eco cycle

1. To reuse the device's current configuration, proceed directly to start.
   To change a setting, write it with `0x0201`, require success, and verify
   it with `0x0202`.
2. To apply a captured duration preset instead, send its complete `0x0206`
   body and require response marker `0x50`.
3. Send `0x0300` body `0011007800000000`; require success.
4. Poll `0x0107` until main state `2` and secondary state `1` are observed.

### Stop a cycle

1. Send `0x0301`; require success.
2. Poll `0x0107` until main state `7` and secondary state `0`.
3. Continue watching debug output for fault/rescue/stop messages during the
   transition.

### Manual drive

1. Send only confirmed `0x0109` bodies.
2. Refresh a held command periodically; the observed app interval is about
   150 ms.
3. On release, immediately send `0000f600` or `00000000` body.
4. To leave manual mode, send `0x010A`; the official capture shows no separate
   all-off `0x0109` immediately before it.
5. If closing the BLE link while motion may still be active, send all-off with
   `0x0109` before disconnecting.

## Binary test vectors

The opcode column uses canonical big-endian notation. The next column shows the
same value as it appears in the frame's little-endian opcode field.

| Meaning | Opcode | Wire bytes | Complete frame |
|---|---|---|---|
| Status request | `0x0107` | `07 01` | `4d4c4b4a646e0a0a07010000ec3a542b` |
| Info request | `0x0013` | `13 00` | `4d4c4b4a646e0a0a13000000cdf76da1` |
| Stop request | `0x0301` | `01 03` | `4d4c4b4a646e0a0a010300003e070ae8` |
| Manual all-off | `0x0109` | `09 01` | `4d4c4b4a646e0a0a090104000000000099c57390` |
| Manual all-off ACK | `0x0109` | `09 01` | `4d4c4b4a6e640a0a09010400500000004ddb95a2` |
| Config `15/01` request | `0x0202` | `02 02` | `4d4c4b4a646e0a0a0202040015010400f5b3946a` |
| Config `15/01 = 1200` response | `0x0202` | `02 02` | `4d4c4b4a6e640a0a0202080050150102b00400000a602ba9` |
| Battery request | `0x000D` | `0d 00` | `4d4c4b4a646e0a0a0d000000b8267c6f` |
| Battery response example | `0x000D` | `0d 00` | `4d4c4b4a6e640a0a0d000c005000af2d2400f100630000003dd5ef8c` |

These vectors are suitable for unit-testing an independent frame builder and
parser.
