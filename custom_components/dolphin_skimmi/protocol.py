"""Shared, dependency-free helpers for the observed Skimmi BLE protocol."""

import logging
import re
from dataclasses import dataclass

from .const import ADVERTISEMENT_TYPE, MANUFACTURER_ID, NUS_SERVICE_UUID
from .telemetry import (
    BatteryTelemetry,
    DebugLogMessage,
    DeviceInfoTelemetry,
    SystemStatus,
)

FRAME_PREFIX = b"MLKJ"
SKIMMI_ENDPOINT = 0x64
CENTRAL_ENDPOINT = 0x6E
REQUEST_DESTINATION = SKIMMI_ENDPOINT
REQUEST_SOURCE = CENTRAL_ENDPOINT
RESPONSE_DESTINATION = CENTRAL_ENDPOINT
RESPONSE_SOURCE = SKIMMI_ENDPOINT
RESERVED = b"\x0a\x0a"
CRC_POLYNOMIAL = 0x04C11DB7
CRC_INITIAL = 0xC704DD7B
DEBUG_MAGIC = b"\x4d\x70\x80\xff"
MAX_DEBUG_PAYLOAD = 1024
MAX_BINARY_BODY = 1024
SUCCESS_ACK_BODY = b"\x50\x00\x00\x00"

ECO_PLAN_SECONDS = {
    "short": 1200,
    "medium": 2700,
    "long": 5400,
}
START_BODIES = {
    "eco": bytes.fromhex("0011007800000000"),
    "edge_free": bytes.fromhex("0000005a00780000"),
    "edge": bytes.fromhex("0921005a00780000"),
    "leaves": bytes.fromhex("0020005a00780000"),
}
_LOGGER = logging.getLogger("dolphin_skimmi")


@dataclass(frozen=True)
class ProtocolFrame:
    """A decoded MLKJ frame with raw endpoint byte values."""

    raw: bytes
    destination: int
    source: int
    opcode: str
    body: bytes
    valid_crc: bool

    @property
    def opcode_value(self) -> int:
        """Return the canonical opcode value represented by wire bytes."""
        return int.from_bytes(bytes.fromhex(self.opcode), "little")


@dataclass(frozen=True)
class ConfigurationReadResponse:
    """Decode one successful ``0x0202`` configuration-read response."""

    group: int
    parameter: int
    value_size: int
    value: int
    raw: bytes


class ConfigurationReadError(RuntimeError):
    """Represent a firmware error response to a ``0x0202`` read."""

    def __init__(self, status: int, body: bytes, raw: bytes) -> None:
        self.status = status
        self.body = bytes(body)
        self.raw = bytes(raw)
        super().__init__(
            f"configuration read failed status=0x{status:02x} body={self.body.hex()}"
        )


@dataclass(frozen=True)
class ConfigurationWriteResponse:
    """Decode one four-byte ``0x0201`` configuration-write response."""

    status: int
    body: bytes
    raw: bytes


class ConfigurationWriteError(RuntimeError):
    """Represent a firmware error response to a ``0x0201`` write."""

    def __init__(self, response: ConfigurationWriteResponse) -> None:
        self.status = response.status
        self.body = bytes(response.body)
        self.raw = bytes(response.raw)
        super().__init__(
            f"configuration write failed status=0x{self.status:02x} "
            f"body={self.body.hex()}"
        )


def debug_checksum(data: bytes) -> int:
    """Return the weighted checksum over encoded length and payload."""
    checksum = 0x00FF
    for weight, byte in enumerate(data, start=2):
        checksum += weight * byte
    return checksum & 0xFFFF


class DebugEnvelopeDecoder:
    """Decode fragmented and coalesced debug characteristic records."""

    def __init__(self, *, max_payload: int = MAX_DEBUG_PAYLOAD) -> None:
        self._buffer = bytearray()
        self.max_payload = max_payload

    def feed(self, data: bytes | bytearray) -> list[bytes]:
        """Return checksum-valid payloads from the supplied byte fragment."""
        self._buffer.extend(data)
        payloads: list[bytes] = []
        while True:
            magic_index = self._buffer.find(DEBUG_MAGIC)
            if magic_index < 0:
                self._buffer[:] = self._buffer[-(len(DEBUG_MAGIC) - 1) :]
                return payloads
            if magic_index:
                del self._buffer[:magic_index]
            if len(self._buffer) < len(DEBUG_MAGIC) + 2:
                return payloads
            length = int.from_bytes(self._buffer[4:6], "big")
            if length > self.max_payload:
                # Discard only the current candidate's first byte.  The next
                # magic sequence may already be inside the malformed record.
                del self._buffer[:1]
                continue
            record_length = len(DEBUG_MAGIC) + 2 + length + 2
            if len(self._buffer) < record_length:
                next_record = self._find_complete_record(start=1)
                if next_record is not None:
                    _LOGGER.debug(
                        "Discarding debug record with malformed length; "
                        "resynchronizing at offset %d",
                        next_record,
                    )
                    del self._buffer[:next_record]
                    continue
                return payloads
            length_bytes = bytes(self._buffer[4:6])
            payload = bytes(self._buffer[6 : 6 + length])
            checksum = int.from_bytes(self._buffer[6 + length : record_length], "big")
            if debug_checksum(length_bytes + payload) != checksum:
                _LOGGER.debug("Discarding debug record with invalid checksum")
                # Keep the candidate tail so a valid record embedded after a
                # corrupt length/checksum can be found on the next iteration.
                del self._buffer[:1]
                continue
            del self._buffer[:record_length]
            payloads.append(payload)

    def _find_complete_record(self, *, start: int) -> int | None:
        """Return the offset of a later complete checksum-valid record."""
        offset = self._buffer.find(DEBUG_MAGIC, start)
        while offset >= 0:
            header_end = offset + len(DEBUG_MAGIC) + 2
            if len(self._buffer) < header_end:
                return None
            length = int.from_bytes(self._buffer[offset + 4 : header_end], "big")
            if length <= self.max_payload:
                record_end = header_end + length + 2
                if len(self._buffer) >= record_end:
                    encoded = bytes(self._buffer[offset + 4 : header_end + length])
                    checksum = int.from_bytes(
                        self._buffer[header_end + length : record_end], "big"
                    )
                    if debug_checksum(encoded) == checksum:
                        return offset
            offset = self._buffer.find(DEBUG_MAGIC, offset + 1)
        return None


def encode_debug_record(payload: bytes) -> bytes:
    """Build a debug record for tests and diagnostic tooling."""
    if len(payload) > MAX_DEBUG_PAYLOAD:
        raise ValueError("debug payload exceeds maximum length")
    length = len(payload).to_bytes(2, "big")
    return DEBUG_MAGIC + length + payload + debug_checksum(length + payload).to_bytes(2, "big")


def decode_structured_debug_message(
    payload: bytes | bytearray,
) -> DebugLogMessage | None:
    """Parse one decoded debug payload into a structured firmware message."""
    text = bytes(payload).decode("utf-8", errors="replace")
    while text.endswith("\r\n"):
        text = text[:-2]
    match = re.fullmatch(
        r"\[(?P<severity>[IWE])\][ \t]*(?P<timestamp>\d+)[ \t]*:[ \t]*"
        r"\[(?P<facility>[^\]]+)\][ \t]*(?P<message>.*)",
        text,
    )
    if match is None:
        return None
    return DebugLogMessage(
        severity=match["severity"],
        firmware_timestamp_ms=int(match["timestamp"]),
        facility=match["facility"],
        message=match["message"],
    )


def parse_battery_response(frame: ProtocolFrame) -> BatteryTelemetry | None:
    """Decode a strict ``0x000D`` response frame."""
    if (
        frame.destination != RESPONSE_DESTINATION
        or frame.source != RESPONSE_SOURCE
        or frame.opcode != "0d00"
        or not frame.valid_crc
        or frame.raw[6:8] != RESERVED
    ):
        return None
    body = frame.body
    if len(body) != 12 or body[0] != 0x50:
        return None
    return BatteryTelemetry(
        voltage_v=int.from_bytes(body[2:4], "little") / 1000,
        consumption_current_a=int.from_bytes(body[4:6], "little", signed=True) / 1000,
        temperature_c=int.from_bytes(body[6:8], "little") / 10,
        soc_percent=body[8],
        pv_voltage_v=None,
        charge_current_a=None,
    )


def parse_system_status(frame: ProtocolFrame) -> SystemStatus | None:
    """Decode a strict ``0x0107`` response frame."""
    if (
        frame.destination != RESPONSE_DESTINATION
        or frame.source != RESPONSE_SOURCE
        or frame.opcode != "0701"
        or not frame.valid_crc
        or frame.raw[6:8] != RESERVED
    ):
        return None
    body = frame.body
    if len(body) != 16 or body[0] != 0x50:
        return None
    return SystemStatus(
        main_state=body[1],
        charge_flags=body[3],
        cycle_duration_minutes=body[7],
        cycle_type=body[13],
        operation_type=body[14],
        error_code=body[12],
        reported_soc=body[5],
    )


def parse_device_info_response(frame: ProtocolFrame) -> DeviceInfoTelemetry | None:
    """Decode the 40-byte ``0x0013`` device-information response."""
    if (
        frame.destination != RESPONSE_DESTINATION
        or frame.source != RESPONSE_SOURCE
        or frame.opcode != "1300"
        or not frame.valid_crc
        or frame.raw[6:8] != RESERVED
    ):
        return None
    body = frame.body
    if len(body) != 40 or body[0] != 0x50:
        return None
    return DeviceInfoTelemetry(
        software_version_major=int.from_bytes(body[22:24], "little"),
        software_version_minor=int.from_bytes(body[24:26], "little"),
        pcb_operating_hours=int.from_bytes(body[31:33], "little"),
        pcb_operating_minutes=int.from_bytes(body[33:35], "little"),
        cleaning_cycle_counter=int.from_bytes(body[35:37], "little"),
        charging_counter=int.from_bytes(body[37:39], "little"),
    )


def build_configuration_read_body(group: int, parameter: int) -> bytes:
    """Build the four-byte body for a ``0x0202`` configuration read."""
    if not 0 <= group <= 0xFF or not 0 <= parameter <= 0xFF:
        raise ValueError("configuration group and parameter must be bytes")
    return bytes((group, parameter, 0x04, 0x00))


def build_configuration_write_body(
    group: int, parameter: int, value: int, *, value_size: int = 2
) -> bytes:
    """Build a generic ``0x0201`` configuration write body."""
    if not 0 <= group <= 0xFF or not 0 <= parameter <= 0xFF:
        raise ValueError("configuration group and parameter must be bytes")
    if not 1 <= value_size <= 4:
        raise ValueError("configuration value size must be between 1 and 4 bytes")
    if not 0 <= value < (1 << (value_size * 8)):
        raise ValueError(
            f"configuration value must fit in {value_size} unsigned bytes"
        )
    return bytes((group, parameter, value_size)) + value.to_bytes(
        value_size, "little"
    )


def parse_configuration_read_response(
    frame: ProtocolFrame,
) -> ConfigurationReadResponse | None:
    """Decode a successful ``0x0202`` response with a 1-to-4-byte value."""
    if (
        frame.destination != RESPONSE_DESTINATION
        or frame.source != RESPONSE_SOURCE
        or frame.opcode != "0202"
        or not frame.valid_crc
        or frame.raw[6:8] != RESERVED
    ):
        return None
    body = frame.body
    if len(body) != 8 or body[0] != 0x50 or not 1 <= body[3] <= 4:
        return None
    value_size = body[3]
    return ConfigurationReadResponse(
        group=body[1],
        parameter=body[2],
        value_size=value_size,
        value=int.from_bytes(body[4 : 4 + value_size], "little"),
        raw=frame.raw,
    )


def parse_configuration_read_error(
    frame: ProtocolFrame,
) -> ConfigurationReadError | None:
    """Decode a four-byte non-success ``0x0202`` response."""
    if (
        frame.destination != RESPONSE_DESTINATION
        or frame.source != RESPONSE_SOURCE
        or frame.opcode != "0202"
        or not frame.valid_crc
        or frame.raw[6:8] != RESERVED
    ):
        return None
    body = frame.body
    if len(body) != 4 or body[0] == 0x50:
        return None
    return ConfigurationReadError(body[0], body, frame.raw)


def parse_configuration_write_response(
    frame: ProtocolFrame,
) -> ConfigurationWriteResponse | None:
    """Decode a four-byte successful or error ``0x0201`` response.

    The canonical opcode ``0x0201`` is encoded little-endian on the wire as
    ``01 02``.  The firmware uses that same wire opcode for the generic ACK.
    """
    if (
        frame.destination != RESPONSE_DESTINATION
        or frame.source != RESPONSE_SOURCE
        or frame.opcode != "0102"
        or not frame.valid_crc
        or frame.raw[6:8] != RESERVED
        or len(frame.body) != 4
    ):
        return None
    return ConfigurationWriteResponse(
        status=frame.body[0], body=bytes(frame.body), raw=frame.raw
    )


# Descriptive aliases for callers that prefer the canonical numeric command
# names.  Keep the battery/status names above for readability in the engine.
parse_000d_response = parse_battery_response
parse_0107_response = parse_system_status
parse_structured_debug_message = decode_structured_debug_message
parse_debug_log_message = decode_structured_debug_message
DebugEnvelopeParser = DebugEnvelopeDecoder
build_debug_record = encode_debug_record


def is_skimmi_manufacturer_data(manufacturer_data: dict[int, bytes]) -> bool:
    """Return whether manufacturer data has the observed Skimmi signature."""
    data = manufacturer_data.get(MANUFACTURER_ID)
    return data is not None and data.startswith(bytes((ADVERTISEMENT_TYPE,)))


def is_skimmi_advertisement(
    manufacturer_data: dict[int, bytes], service_uuids: list[str]
) -> bool:
    """Match the Skimmi manufacturer signature and UART service."""
    return is_skimmi_manufacturer_data(manufacturer_data) and any(
        uuid.lower() == NUS_SERVICE_UUID for uuid in service_uuids
    )


def decode_debug_notification(data: bytes | bytearray) -> str:
    """Decode a debug characteristic notification as displayed by the tools."""
    return bytes(data).decode("utf-8", errors="replace").replace("\x00", "")


def format_debug_notification(title: str, data: bytes | bytearray) -> str:
    """Format the common raw/text debug line used by HASS and the CLI."""
    raw = bytes(data)
    return f"{title}: debug notify raw={raw.hex()} text={decode_debug_notification(raw)!r}"


def format_protocol_frame(title: str, frame: ProtocolFrame) -> str:
    """Format the common binary frame debug line used by HASS and the CLI."""
    return (
        f"{title}: frame destination=0x{frame.destination:02x} "
        f"source=0x{frame.source:02x} "
        f"opcode=0x{frame.opcode_value:04x} wire_opcode={frame.opcode} "
        f"body={frame.body.hex()} crc_valid={frame.valid_crc}"
    )


def crc_trailer(frame_without_trailer: bytes) -> bytes:
    """Return the little-endian CRC trailer for a frame."""
    crc = CRC_INITIAL
    for byte in frame_without_trailer[4:]:
        crc ^= byte << 24
        for _ in range(8):
            if crc & 0x80000000:
                crc = ((crc << 1) ^ CRC_POLYNOMIAL) & 0xFFFFFFFF
            else:
                crc = (crc << 1) & 0xFFFFFFFF
    return crc.to_bytes(4, "little")


def build_frame(opcode: str, body: bytes = b"") -> bytes:
    """Build a Skimmi request using a wire-order opcode such as ``0701``."""
    opcode_bytes = bytes.fromhex(opcode)
    if len(opcode_bytes) != 2:
        raise ValueError("opcode must contain exactly two wire-order bytes")
    frame = (
        FRAME_PREFIX
        + bytes((REQUEST_DESTINATION, REQUEST_SOURCE))
        + RESERVED
        + opcode_bytes
        + len(body).to_bytes(2, "little")
        + body
    )
    return frame + crc_trailer(frame)


def build_command_frame(opcode: int | str, body: bytes = b"") -> bytes:
    """Build a request from a canonical numeric opcode such as ``0x0107``."""
    if isinstance(opcode, str):
        try:
            value = int(opcode, 16)
        except ValueError as err:
            raise ValueError(f"invalid hexadecimal opcode {opcode!r}") from err
    else:
        value = opcode
    if not 0 <= value <= 0xFFFF:
        raise ValueError("opcode must be between 0x0000 and 0xffff")
    wire_opcode = value.to_bytes(2, "little").hex()
    return build_frame(wire_opcode, body)


def build_eco_plan_body(plan: str) -> bytes:
    """Build one captured complete ``0x0206`` Eco-plan body."""
    try:
        duration = ECO_PLAN_SECONDS[plan].to_bytes(4, "little")
    except KeyError as err:
        raise ValueError(f"unknown Eco cleaning plan {plan!r}") from err
    return (
        bytes.fromhex("15040001110104")
        + duration
        + bytes.fromhex("0204")
        + duration
        + bytes.fromhex("0304000000000000000000")
    )


def build_manual_body(right_speed: int, left_speed: int, front_speed: int) -> bytes:
    """Build the four-byte signed manual motor body with reserved byte zero."""
    speeds = (right_speed, left_speed, front_speed)
    if any(speed < -128 or speed > 127 for speed in speeds):
        raise ValueError("manual motor speeds must be between -128 and 127")
    return bytes(speed & 0xFF for speed in speeds) + b"\x00"


def parse_frames(buffer: bytes) -> tuple[list[ProtocolFrame], bytes]:
    """Decode complete frames and return the incomplete trailing bytes."""
    frames: list[ProtocolFrame] = []
    remaining = buffer
    while True:
        prefix_index = remaining.find(FRAME_PREFIX)
        if prefix_index < 0:
            return frames, remaining[-3:]
        if prefix_index:
            remaining = remaining[prefix_index:]
        if len(remaining) < 12:
            return frames, remaining
        body_length = int.from_bytes(remaining[10:12], "little")
        if body_length > MAX_BINARY_BODY:
            remaining = remaining[len(FRAME_PREFIX) :]
            continue
        frame_length = 12 + body_length + 4
        if len(remaining) < frame_length:
            next_frame = _find_complete_frame(remaining, start=1)
            if next_frame is not None:
                remaining = remaining[next_frame:]
                continue
            return frames, remaining
        raw = remaining[:frame_length]
        expected_crc = raw[-4:]
        frames.append(
            ProtocolFrame(
                raw=raw,
                destination=raw[4],
                source=raw[5],
                opcode=raw[8:10].hex(),
                body=raw[12:-4],
                valid_crc=crc_trailer(raw[:-4]) == expected_crc,
            )
        )
        remaining = remaining[frame_length:]


def _find_complete_frame(buffer: bytes, *, start: int) -> int | None:
    """Return the offset of a later complete CRC-valid binary frame."""
    offset = buffer.find(FRAME_PREFIX, start)
    while offset >= 0:
        if len(buffer) < offset + 12:
            return None
        body_length = int.from_bytes(buffer[offset + 10 : offset + 12], "little")
        if body_length <= MAX_BINARY_BODY:
            frame_end = offset + 12 + body_length + 4
            if len(buffer) >= frame_end:
                raw = buffer[offset:frame_end]
                if crc_trailer(raw[:-4]) == raw[-4:]:
                    return offset
        offset = buffer.find(FRAME_PREFIX, offset + 1)
    return None
