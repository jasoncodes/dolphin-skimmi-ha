from dataclasses import replace

import pytest

from custom_components.dolphin_skimmi.protocol import (
    DEBUG_MAGIC,
    MAX_DEBUG_PAYLOAD,
    START_BODIES,
    ConfigurationReadError,
    ConfigurationWriteError,
    DebugEnvelopeDecoder,
    ProtocolFrame,
    build_command_frame,
    build_configuration_read_body,
    build_configuration_write_body,
    build_eco_plan_body,
    build_frame,
    build_manual_body,
    crc_trailer,
    decode_structured_debug_message,
    encode_debug_record,
    format_protocol_frame,
    parse_battery_response,
    parse_configuration_read_error,
    parse_configuration_read_response,
    parse_configuration_write_response,
    parse_device_info_response,
    parse_frames,
    parse_system_status,
)


def response_frame(opcode: str, body: bytes) -> ProtocolFrame:
    """Build and parse one response-direction protocol frame."""
    request = build_frame(opcode, body)
    without_crc = request[:-4][:4] + bytes((0x6E, 0x64)) + request[:-4][6:]
    frames, remaining = parse_frames(without_crc + crc_trailer(without_crc))
    assert not remaining
    assert len(frames) == 1
    return frames[0]


def status_body(
    *,
    main_state: int = 7,
    charge_flags: int = 1,
    soc: int = 70,
    duration: int = 45,
    error: int = 0,
    cycle_type: int = 0,
    operation_type: int = 0x11,
) -> bytes:
    """Build a strict 16-byte status response body."""
    return bytes(
        [
            0x50,
            main_state,
            0,
            charge_flags,
            0,
            soc,
            0,
            duration,
            0,
            0,
            0,
            0,
            error,
            cycle_type,
            operation_type,
            0,
        ]
    )


def test_build_status_frame() -> None:
    assert build_frame("0701") == bytes.fromhex(
        "4d4c4b4a646e0a0a07010000ec3a542b"
    )


def test_build_command_frame_accepts_canonical_numeric_opcode() -> None:
    assert build_command_frame(0x0107) == build_frame("0701")
    assert build_command_frame("0x0107") == build_frame("0701")


def test_build_configuration_read_body() -> None:
    assert build_configuration_read_body(0x04, 0x03) == bytes.fromhex("04030400")


def test_build_configuration_write_body_uses_little_endian_two_byte_values() -> None:
    assert build_configuration_write_body(0x13, 0x02, 7200) == bytes.fromhex(
        "130202201c"
    )


@pytest.mark.parametrize(
    ("group", "parameter", "value", "value_size"),
    [(-1, 0, 0, 2), (0, 256, 0, 2), (0, 0, -1, 2), (0, 0, 65536, 2)],
)
def test_build_configuration_write_body_rejects_values_out_of_range(
    group: int, parameter: int, value: int, value_size: int
) -> None:
    with pytest.raises(ValueError):
        build_configuration_write_body(
            group, parameter, value, value_size=value_size
        )


def test_parse_configuration_read_response_decodes_observed_500_value() -> None:
    frame = response_frame("0202", bytes.fromhex("50040302f4010000"))

    response = parse_configuration_read_response(frame)

    assert response is not None
    assert response.group == 4
    assert response.parameter == 3
    assert response.value_size == 2
    assert response.value == 500
    assert response.raw.hex() == (
        "4d4c4b4a6e640a0a0202080050040302f4010000ec27029d"
    )


def test_parse_configuration_read_error_decodes_status_86() -> None:
    frame = response_frame("0202", bytes.fromhex("86000000"))

    assert parse_configuration_read_response(frame) is None
    error = parse_configuration_read_error(frame)

    assert isinstance(error, ConfigurationReadError)
    assert error.status == 0x86
    assert error.body == bytes.fromhex("86000000")
    assert error.raw.hex() == "4d4c4b4a6e640a0a0202040086000000293f0c0b"


def test_parse_configuration_write_ack_and_error() -> None:
    success = parse_configuration_write_response(
        response_frame("0102", bytes.fromhex("50000000"))
    )
    assert success is not None
    assert success.status == 0x50

    rejected = parse_configuration_write_response(
        response_frame("0102", bytes.fromhex("86000000"))
    )
    assert rejected is not None
    with pytest.raises(ConfigurationWriteError, match="status=0x86"):
        raise ConfigurationWriteError(rejected)


@pytest.mark.parametrize(
    ("plan", "expected"),
    [
        (
            "short",
            "15040001110104b00400000204b00400000304000000000000000000",
        ),
        (
            "medium",
            "150400011101048c0a000002048c0a00000304000000000000000000",
        ),
        (
            "long",
            "15040001110104181500000204181500000304000000000000000000",
        ),
    ],
)
def test_build_eco_plan_body(plan: str, expected: str) -> None:
    assert build_eco_plan_body(plan) == bytes.fromhex(expected)


def test_confirmed_start_bodies_are_stable() -> None:
    assert {key: body.hex() for key, body in START_BODIES.items()} == {
        "eco": "0011007800000000",
        "edge_free": "0000005a00780000",
        "edge": "0921005a00780000",
        "leaves": "0020005a00780000",
    }


def test_build_manual_body_encodes_signed_speeds_and_reserved_zero() -> None:
    assert build_manual_body(-100, 100, -10) == bytes.fromhex("9c64f600")
    assert build_manual_body(0, 0, 10) == bytes.fromhex("00000a00")


@pytest.mark.parametrize("speed", [-129, 128])
def test_build_manual_body_rejects_out_of_range_speed(speed: int) -> None:
    with pytest.raises(ValueError, match="between -128 and 127"):
        build_manual_body(speed, 0, 0)


@pytest.mark.parametrize("opcode", ["", "01", "010203", "not-hex"])
def test_build_frame_rejects_invalid_opcode(opcode: str) -> None:
    with pytest.raises(ValueError):
        build_frame(opcode)


def test_parse_frames_handles_leading_garbage_combined_and_fragmented_frames() -> None:
    first = build_frame("0701")
    second = build_frame("0d00", b"\x01")
    frames, remaining = parse_frames(b"garbage" + first + second[:-2])
    assert [frame.opcode for frame in frames] == ["0701"]
    assert remaining == second[:-2]

    more, remaining = parse_frames(remaining + second[-2:])
    assert [frame.opcode for frame in more] == ["0d00"]
    assert not remaining


def test_parse_frames_resynchronizes_after_oversized_body_length() -> None:
    malformed = b"MLKJ" + bytes((0x6E, 0x64)) + b"\x0a\x0a\x07\x01\xff\xff"
    valid = build_frame("0701")
    frames, remaining = parse_frames(malformed + valid)
    assert [frame.opcode for frame in frames] == ["0701"]
    assert not remaining


def test_parse_frames_resynchronizes_after_plausible_incomplete_body_length() -> None:
    malformed = (
        b"MLKJ" + bytes((0x6E, 0x64)) + b"\x0a\x0a\x07\x01"
        + (1000).to_bytes(2, "little") + b"bad"
    )
    valid = build_frame("0701")

    frames, remaining = parse_frames(malformed + valid)

    assert [frame.opcode for frame in frames] == ["0701"]
    assert not remaining


def test_parse_status_frame_and_format_numeric_endpoints() -> None:
    raw = bytes.fromhex(
        "4d4c4b4a6e640a0a07011000500700010050001400000000000011004792f6fd"
    )
    frames, remaining = parse_frames(raw)
    assert not remaining
    assert len(frames) == 1
    assert frames[0].destination == 0x6E
    assert frames[0].source == 0x64
    assert frames[0].opcode == "0701"
    assert frames[0].valid_crc
    formatted = format_protocol_frame("SKIMMI01", frames[0])
    assert "destination=0x6e source=0x64" in formatted
    assert "opcode=0x0107 wire_opcode=0701" in formatted
    assert "direction=" not in formatted


def test_protocol_frame_exposes_canonical_opcode_value() -> None:
    frame = response_frame("0901", bytes.fromhex("50000000"))
    assert frame.opcode == "0901"
    assert frame.opcode_value == 0x0109


def test_debug_decoder_handles_fragments_combined_records_and_leading_garbage() -> None:
    first_payload = b"[I] 1: [Manager] first\r\n"
    second_payload = b"[W] 2: [Other] second\r\n"
    records = b"garbage" + encode_debug_record(first_payload) + encode_debug_record(
        second_payload
    )
    decoder = DebugEnvelopeDecoder()
    assert decoder.feed(records[:2]) == []
    assert decoder.feed(records[2:17]) == []
    assert decoder.feed(records[17:]) == [first_payload, second_payload]


def test_debug_decoder_preserves_partial_magic_between_fragments() -> None:
    payload = b"[I] 1: [Manager] ok\r\n"
    decoder = DebugEnvelopeDecoder()
    assert decoder.feed(b"noise" + DEBUG_MAGIC[:3]) == []
    assert decoder.feed(DEBUG_MAGIC[3:] + encode_debug_record(payload)[4:]) == [payload]


def test_debug_decoder_skips_oversized_length_and_invalid_checksum() -> None:
    oversized = DEBUG_MAGIC + (MAX_DEBUG_PAYLOAD + 1).to_bytes(2, "big")
    invalid = bytearray(encode_debug_record(b"bad"))
    invalid[-1] ^= 0x01
    valid_payload = b"[E] 3: [Manager] recovered\r\n"
    assert DebugEnvelopeDecoder().feed(
        oversized + bytes(invalid) + encode_debug_record(valid_payload)
    ) == [valid_payload]


def test_debug_decoder_resynchronizes_immediately_after_plausible_bad_length() -> None:
    malformed = DEBUG_MAGIC + (1000).to_bytes(2, "big") + b"bad"
    valid_payload = b"[I] 4: [Manager] recovered\r\n"
    assert DebugEnvelopeDecoder().feed(
        malformed + encode_debug_record(valid_payload)
    ) == [valid_payload]


def test_debug_decoder_resynchronizes_when_bad_length_consumes_next_record() -> None:
    invalid = bytearray(encode_debug_record(b"bad"))
    invalid[4:6] = (len(b"bad") + 20).to_bytes(2, "big")
    valid_payload = b"[I] 5: [Manager] ok\r\n"
    assert DebugEnvelopeDecoder().feed(
        bytes(invalid) + encode_debug_record(valid_payload)
    ) == [valid_payload]


@pytest.mark.parametrize("severity", ["I", "W", "E"])
def test_structured_debug_message_parses_severity_and_variable_spacing(
    severity: str,
) -> None:
    message = decode_structured_debug_message(
        f"[{severity}]\t42  :   [Manager]\tmessage\r\n".encode()
    )
    assert message is not None
    assert message.severity == severity
    assert message.firmware_timestamp_ms == 42
    assert message.facility == "Manager"
    assert message.message == "message"


def test_structured_debug_message_replaces_invalid_utf8() -> None:
    message = decode_structured_debug_message(b"[I]1:[Manager]bad \xff\r\n")
    assert message is not None
    assert message.message == "bad \ufffd"


@pytest.mark.parametrize("ending", [b"", b"\r\n", b"\r\n\r\n"])
def test_structured_debug_message_accepts_trailing_crlfs(ending: bytes) -> None:
    message = decode_structured_debug_message(
        b"[W] 12130090 : [PRM] SetMulti param error -161 at PcbTimeHandler.cpp line 96"
        + ending
    )
    assert message is not None
    assert message.severity == "W"
    assert message.firmware_timestamp_ms == 12130090
    assert message.facility == "PRM"
    assert message.message == "SetMulti param error -161 at PcbTimeHandler.cpp line 96"


@pytest.mark.parametrize(
    "payload",
    [
        b"not structured",
        b"[D] 1: [Manager] message\r\n",
        b"[I] timestamp: [Manager] message\r\n",
        b"[I] 1: Manager message\r\n",
    ],
)
def test_structured_debug_message_rejects_unstructured_payload(payload: bytes) -> None:
    assert decode_structured_debug_message(payload) is None


def test_parse_polled_battery_response_scales_signed_values() -> None:
    frame = response_frame(
        "0d00", bytes.fromhex("5000af2d f1ff f100 63 00 0000")
    )
    telemetry = parse_battery_response(frame)
    assert telemetry is not None
    assert telemetry.voltage_v == 11.695
    assert telemetry.consumption_current_a == -0.015
    assert telemetry.temperature_c == 24.1
    assert telemetry.soc_percent == 0x63
    assert telemetry.pv_voltage_v is None
    assert telemetry.charge_current_a is None


def test_parse_device_info_response_names_four_trailing_values() -> None:
    body = bytes.fromhex(
        "5008534b494d4d493031000000000000000000000000"
        "1500140001004a0100a4002a0065000b0000"
    )
    telemetry = parse_device_info_response(response_frame("1300", body))
    assert telemetry is not None
    assert telemetry.software_version_major == 21
    assert telemetry.software_version_minor == 20
    assert telemetry.software_version == "21.20"
    assert telemetry.pcb_operating_hours == 164
    assert telemetry.pcb_operating_minutes == 42
    assert telemetry.cleaning_cycle_counter == 101
    assert telemetry.charging_counter == 11


@pytest.mark.parametrize(
    "mutate",
    [
        lambda frame: replace(frame, destination=0x64),
        lambda frame: replace(frame, source=0x6E),
        lambda frame: replace(frame, opcode="0701"),
        lambda frame: replace(frame, valid_crc=False),
        lambda frame: replace(frame, raw=frame.raw[:6] + b"\x00\x00" + frame.raw[8:]),
        lambda frame: replace(frame, body=frame.body[:-1]),
        lambda frame: replace(frame, body=b"\x51" + frame.body[1:]),
    ],
)
def test_parse_polled_battery_response_rejects_invalid_frame(mutate) -> None:
    frame = response_frame(
        "0d00", bytes.fromhex("5000af2d f1ff f100 63 00 0000")
    )
    assert parse_battery_response(mutate(frame)) is None


@pytest.mark.parametrize(
    ("main_state", "expected"),
    [
        (0, "initializing"),
        (2, "active"),
        (4, "finishing"),
        (7, "idle"),
        (9, "unknown_9"),
    ],
)
def test_system_status_operating_state(main_state: int, expected: str) -> None:
    status = parse_system_status(response_frame("0701", status_body(main_state=main_state)))
    assert status is not None
    assert status.operating_state == expected


@pytest.mark.parametrize(
    ("main_state", "cycle_type", "operation_type", "expected"),
    [
        (7, 0, 0x11, "idle"),
        (0, 0, 0x11, "cleaning"),
        (2, 0, 0x11, "cleaning"),
        (4, 0, 0x11, "cleaning"),
        (2, 8, 0x11, "manual"),
        (2, 5, 0x11, "pickup"),
        (9, 0, 0x11, None),
    ],
)
def test_system_status_operating_mode(
    main_state: int,
    cycle_type: int,
    operation_type: int,
    expected: str | None,
) -> None:
    status = parse_system_status(
        response_frame(
            "0701",
            status_body(
                main_state=main_state,
                cycle_type=cycle_type,
                operation_type=operation_type,
            ),
        )
    )
    assert status is not None
    assert status.operating_mode == expected


@pytest.mark.parametrize(
    ("charge_flags", "expected"),
    [
        (0, "not_charging"),
        (1, "not_charging"),
        (3, "ac_adapter"),
        (5, "solar"),
        (7, "unknown_0x07"),
    ],
)
def test_system_status_charge_source(charge_flags: int, expected: str) -> None:
    status = parse_system_status(
        response_frame("0701", status_body(charge_flags=charge_flags))
    )
    assert status is not None
    assert status.charge_source == expected


@pytest.mark.parametrize(
    ("cycle_type", "operation_type", "expected"),
    [
        (5, 0x11, "pickup"),
        (8, 0x11, "manual"),
        (0, 0, "edge_free"),
        (0, 0x11, "eco"),
        (0, 0x20, "leaves"),
        (0, 0x21, "edge"),
        (6, 0x22, "unknown_cycle_0x06_operation_0x22"),
    ],
)
def test_system_status_cleaning_program(
    cycle_type: int, operation_type: int, expected: str
) -> None:
    status = parse_system_status(
        response_frame(
            "0701",
            status_body(cycle_type=cycle_type, operation_type=operation_type),
        )
    )
    assert status is not None
    assert status.cleaning_program == expected


def test_parse_system_status_retains_raw_fields() -> None:
    status = parse_system_status(
        response_frame(
            "0701",
            status_body(
                main_state=2,
                charge_flags=3,
                soc=82,
                duration=90,
                error=0xCC,
                cycle_type=0,
                operation_type=0x20,
            ),
        )
    )
    assert status is not None
    assert status.main_state == 2
    assert status.charge_flags == 3
    assert status.reported_soc == 82
    assert status.cycle_duration_minutes == 90
    assert status.error_code == 0xCC


@pytest.mark.parametrize(
    "mutate",
    [
        lambda frame: replace(frame, destination=0x64),
        lambda frame: replace(frame, source=0x6E),
        lambda frame: replace(frame, opcode="0d00"),
        lambda frame: replace(frame, valid_crc=False),
        lambda frame: replace(frame, raw=frame.raw[:6] + b"\x00\x00" + frame.raw[8:]),
        lambda frame: replace(frame, body=frame.body + b"\x00"),
        lambda frame: replace(frame, body=b"\x51" + frame.body[1:]),
    ],
)
def test_parse_system_status_rejects_invalid_frame(mutate) -> None:
    assert parse_system_status(mutate(response_frame("0701", status_body()))) is None
