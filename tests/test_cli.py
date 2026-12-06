import asyncio
import io
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import cli
from cli import (
    ProxyResources,
    ReplCommand,
    SkimmiSession,
    build_parser,
    format_sensor_label,
    parse_config_probe,
    parse_repl_command,
)
from custom_components.dolphin_skimmi.const import LOG_NOTIFY_CHAR, PROTOCOL_NOTIFY_CHAR
from custom_components.dolphin_skimmi.protocol import (
    ConfigurationReadError,
    ConfigurationReadResponse,
    ProtocolFrame,
    format_debug_notification,
    is_skimmi_manufacturer_data,
    parse_frames,
)
from custom_components.dolphin_skimmi.telemetry import SensorKey, SensorUpdate


def test_cli_formats_debug_notification_like_home_assistant() -> None:
    raw_hex = (
        "5b495d203332363537333320203a205b4d616e616765725d204261743a2076"
        "2031313436342c2063757272203638312c2074656d70203236332c20736f6320"
        "38322c2070762031313633342c2063686743757220350d0a"
    )
    assert format_debug_notification("SKIMMI01", bytes.fromhex(raw_hex)) == (
        f"SKIMMI01: debug notify raw={raw_hex} "
        "text='[I] 3265733  : [Manager] Bat: v 11464, curr 681, temp 263, "
        "soc 82, pv 11634, chgCur 5\\r\\n'"
    )


def test_cli_accepts_proxy_hostname_and_explicit_api_key() -> None:
    args = build_parser().parse_args(
        ["--proxy-host", "proxy.local", "--proxy-api-key", "secret"]
    )
    assert args.proxy_host == "proxy.local"
    assert args.proxy_api_key == "secret"


def test_cli_reads_proxy_settings_from_environment(monkeypatch) -> None:
    monkeypatch.setenv("SKIMMI_PROXY_HOST", "proxy.local")
    monkeypatch.setenv("SKIMMI_PROXY_API_KEY", "secret")

    args = build_parser().parse_args([])

    assert args.proxy_host == "proxy.local"
    assert args.proxy_api_key == "secret"


def test_cli_defaults_to_debug_and_staying_connected(monkeypatch) -> None:
    # The local environment may provide a development-only device name.
    monkeypatch.delenv("SKIMMI_NAME", raising=False)
    args = build_parser().parse_args([])

    assert args.debug is True
    assert args.stay_connected is True
    assert args.name is None


def test_cli_reads_name_from_environment(monkeypatch) -> None:
    monkeypatch.setenv("SKIMMI_NAME", "test-device")

    args = build_parser().parse_args([])

    assert args.name == "test-device"


def test_cli_supports_quiet_bounded_runs() -> None:
    args = build_parser().parse_args(
        ["--no-debug", "--no-stay-connected", "--listen-seconds", "5"]
    )

    assert args.debug is False
    assert args.stay_connected is False
    assert args.listen_seconds == 5


def test_cli_recognizes_skimmi_manufacturer_signature() -> None:
    assert is_skimmi_manufacturer_data({0x0893: bytes.fromhex("641400123456")})
    assert not is_skimmi_manufacturer_data({0x0893: bytes.fromhex("651400123456")})
    assert not is_skimmi_manufacturer_data({0x1234: bytes.fromhex("641400123456")})


def test_proxy_resources_close_stops_every_owned_resource() -> None:
    events: list[str] = []

    class FakeApi:
        async def disconnect(self) -> None:
            events.append("api.disconnect()")

    class FakeManager:
        def async_stop(self) -> None:
            events.append("manager.async_stop()")

    resources = ProxyResources(
        FakeApi(),
        FakeManager(),
        lambda: events.append("unregister_scanner()"),
        lambda: events.append("unsetup_scanner()"),
    )

    asyncio.run(resources.close())
    asyncio.run(resources.close())

    assert events == [
        "unregister_scanner()",
        "unsetup_scanner()",
        "manager.async_stop()",
        "api.disconnect()",
    ]


@pytest.mark.parametrize(
    ("key", "value", "available", "expected"),
    [
        (SensorKey.BATTERY_VOLTAGE, 11.1, True, "11.100 V"),
        (SensorKey.CONSUMPTION_CURRENT, -0.25, True, "-0.250 A"),
        (SensorKey.BATTERY_TEMPERATURE, 24.15, True, "24.1 °C"),
        (SensorKey.BATTERY_SOC, 82, True, "82%"),
        (SensorKey.DEVICE_UPTIME, 41.251, True, "41.251 s"),
        (SensorKey.CYCLE_DURATION, 45, True, "45 min"),
        (
            SensorKey.CYCLE_COMPLETION_TIME,
            datetime(2026, 9, 1, 8, 45, tzinfo=UTC),
            True,
            "2026-09-01T08:45:00+00:00",
        ),
        (SensorKey.OPERATING_STATE, "active", True, "active"),
        (SensorKey.OPERATING_MODE, "pickup", True, "pickup"),
        (SensorKey.PV_VOLTAGE, None, True, "unknown"),
        (SensorKey.PV_VOLTAGE, 1.0, False, "unavailable"),
    ],
)
def test_cli_formats_sensor_values(
    key: str, value: object | None, available: bool, expected: str
) -> None:
    assert SkimmiSession._format_sensor_value(key, value, available) == expected


def test_cli_reports_sensor_update_verbosity_and_previous_value(caplog) -> None:
    class FakeClient:
        pass

    session = SkimmiSession(FakeClient(), "SKIMMI01", asyncio.Event())
    received_at = datetime(2026, 9, 1, tzinfo=UTC)
    updates = [
        SensorUpdate(
            key=SensorKey.BATTERY_SOC,
            value=99,
            previous_value=None,
            available=True,
            previously_available=False,
            source="log",
            received_at=received_at,
        ),
        SensorUpdate(
            key=SensorKey.BATTERY_SOC,
            value=99,
            previous_value=99,
            available=True,
            previously_available=True,
            source="poll",
            received_at=received_at,
        ),
        SensorUpdate(
            key=SensorKey.BATTERY_SOC,
            value=98,
            previous_value=99,
            available=True,
            previously_available=True,
            source="log",
            received_at=received_at,
        ),
        SensorUpdate(
            key=SensorKey.BATTERY_SOC,
            value=None,
            previous_value=98,
            available=False,
            previously_available=True,
            source="poll",
            received_at=received_at,
        ),
        SensorUpdate(
            key=SensorKey.PV_VOLTAGE,
            value=None,
            previous_value=None,
            available=True,
            previously_available=False,
            source="poll",
            received_at=received_at,
        ),
    ]
    caplog.set_level(logging.DEBUG, logger="skimmi-probe")

    for update in updates:
        session._on_sensor_update(update)

    debug_messages = [
        record.getMessage() for record in caplog.records if record.levelno == logging.DEBUG
    ]
    info_messages = [
        record.getMessage() for record in caplog.records if record.levelno == logging.INFO
    ]
    assert len(debug_messages) == 5
    assert any("source=log" in message for message in debug_messages)
    assert any("source=poll" in message for message in debug_messages)
    assert info_messages == [
        "SKIMMI01: Battery SoC: 99%",
        "SKIMMI01: Battery SoC: 99% -> 98%",
        "SKIMMI01: Battery SoC: 98% -> unavailable",
        "SKIMMI01: PV voltage: unknown",
    ]
    assert not any("source=" in message for message in info_messages)


def test_cli_reports_cycle_completion_updates_without_failing(caplog) -> None:
    session = SkimmiSession(object(), "SKIMMI01", asyncio.Event())
    completion = datetime(2026, 9, 1, 8, 45, tzinfo=UTC)
    caplog.set_level(logging.INFO, logger="skimmi-probe")

    session._on_sensor_update(
        SensorUpdate(
            key=SensorKey.CYCLE_COMPLETION_TIME,
            value=completion,
            previous_value=None,
            available=True,
            previously_available=False,
            source="poll",
            received_at=completion,
        )
    )

    assert "SKIMMI01: Cycle completion time: 2026-09-01T08:45:00+00:00" in caplog.messages


def test_cli_uses_shared_sensor_labels_and_falls_back_for_new_keys() -> None:
    assert format_sensor_label(SensorKey.BATTERY_SOC) == "Battery SoC"
    assert format_sensor_label("future_schedule_state") == "Future schedule state"


def test_cli_parser_keeps_command_arguments_separate() -> None:
    assert parse_repl_command("  start edge-free ") == ReplCommand(
        "start", ("edge-free",)
    )
    assert parse_repl_command("   ") is None


def test_cli_reboot_delegates_to_shared_control() -> None:
    async def exercise() -> None:
        session = SkimmiSession(object(), "SKIMMI01", asyncio.Event())
        session.control.async_reboot = AsyncMock()
        await session.execute_command(ReplCommand("reboot", ()))
        session.control.async_reboot.assert_awaited_once_with()
        with pytest.raises(ValueError, match="Usage: reboot"):
            await session.execute_command(ReplCommand("reboot", ("extra",)))

    asyncio.run(exercise())


def test_cli_start_delegates_directly_to_shared_start() -> None:
    async def exercise() -> None:
        session = SkimmiSession(object(), "SKIMMI01", asyncio.Event())
        session.control.async_start_program = AsyncMock()

        command = parse_repl_command("start edge-free")
        assert command is not None
        await session.execute_command(command)

        session.control.async_start_program.assert_awaited_once_with("edge_free")

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("key", "value", "label"),
    [
        (SensorKey.SOFTWARE_VERSION, "21.20", "Software version"),
        (SensorKey.LAST_QUICK_UPDATE, datetime(2026, 9, 1, 8, tzinfo=UTC), "Last quick update"),
        (
            SensorKey.LAST_FULL_UPDATE,
            datetime(2026, 9, 1, 8, tzinfo=UTC),
            "Last full update",
        ),
    ],
)
def test_cli_reports_sensor_updates_without_failing(
    caplog, key: str, value: object, label: str
) -> None:
    session = SkimmiSession(object(), "SKIMMI01", asyncio.Event())
    caplog.set_level(logging.INFO, logger="skimmi-probe")

    session._on_sensor_update(
        SensorUpdate(
            key=key,
            value=value,
            previous_value=None,
            available=True,
            previously_available=False,
            source="log",
            received_at=datetime(2026, 9, 1, tzinfo=UTC),
        )
    )

    assert any(f"SKIMMI01: {label}:" in message for message in caplog.messages)


def test_prompt_aware_handler_uses_current_stderr(monkeypatch) -> None:
    original_stderr = io.StringIO()
    current_stderr = io.StringIO()
    handler = cli._PromptAwareHandler(original_stderr)
    handler.setFormatter(logging.Formatter("%(message)s"))
    monkeypatch.setattr(cli.sys, "stderr", current_stderr)

    handler.emit(logging.LogRecord("test", logging.INFO, "", 0, "update", (), None))

    assert original_stderr.getvalue() == ""
    assert current_stderr.getvalue() == "update\n"


def test_cli_send_accepts_canonical_opcode_and_serializes_little_endian() -> None:
    class FakeClient:
        def __init__(self) -> None:
            self.payloads: list[bytes] = []

        async def write_gatt_char(self, _uuid: str, payload: bytes, *, response: bool) -> None:
            assert response is False
            self.payloads.append(payload)
            frames, _ = parse_frames(payload)
            session.control.accept_protocol_frame(ProtocolFrame(
                raw=b"", destination=0x6E, source=0x64,
                opcode=frames[0].opcode, body=b"response", valid_crc=True,
            ))

    client = FakeClient()
    session = SkimmiSession(client, "SKIMMI01", asyncio.Event())

    asyncio.run(session.send("0x0107"))

    assert client.payloads[0][8:10] == bytes.fromhex("0701")


def test_cli_serializes_concurrent_protocol_writes() -> None:
    class FakeClient:
        def __init__(self) -> None:
            self.session = None
            self.active = 0
            self.maximum = 0

        async def write_gatt_char(
            self, _uuid: str, _payload: bytes, *, response: bool
        ) -> None:
            assert response is False
            self.active += 1
            self.maximum = max(self.maximum, self.active)
            await asyncio.sleep(0)
            self.active -= 1
            frames, _ = parse_frames(_payload)
            self.session.control.accept_protocol_frame(ProtocolFrame(
                raw=b"", destination=0x6E, source=0x64,
                opcode=frames[0].opcode, body=b"response", valid_crc=True,
            ))

    async def exercise() -> int:
        client = FakeClient()
        session = SkimmiSession(client, "SKIMMI01", asyncio.Event())
        client.session = session
        await asyncio.gather(
            session.send("0202", bytes.fromhex("04030400")),
            session.send("0202", bytes.fromhex("04070400")),
        )
        return client.maximum

    assert asyncio.run(exercise()) == 1


def test_cli_read_config_matches_response_and_preserves_raw_frame() -> None:
    class FakeClient:
        def __init__(self) -> None:
            self.payloads: list[bytes] = []

        async def write_gatt_char(
            self, _uuid: str, payload: bytes, *, response: bool
        ) -> None:
            assert response is False
            self.payloads.append(payload)

    async def exercise() -> tuple[ConfigurationReadResponse, bytes]:
        client = FakeClient()
        session = SkimmiSession(client, "SKIMMI01", asyncio.Event())
        read_task = asyncio.create_task(session.read_config(4, 3, timeout=0.5))
        await asyncio.sleep(0)
        response = bytes.fromhex(
            "4d4c4b4a6e640a0a0202080050040302f4010000ec27029d"
        )
        session.handle_protocol_notification(None, response)
        return await read_task, client.payloads[0]

    result, request = asyncio.run(exercise())

    assert result.value == 500
    assert result.raw.hex().endswith("ec27029d")
    assert request.hex() == "4d4c4b4a646e0a0a0202040004030400ef5d5c42"


def test_cli_read_config_reports_configuration_error_response() -> None:
    class FakeClient:
        def __init__(self) -> None:
            self.payloads: list[bytes] = []

        async def write_gatt_char(
            self, _uuid: str, payload: bytes, *, response: bool
        ) -> None:
            assert response is False
            self.payloads.append(payload)

    async def exercise() -> tuple[ConfigurationReadError, bytes]:
        client = FakeClient()
        session = SkimmiSession(client, "SKIMMI01", asyncio.Event())
        read_task = asyncio.create_task(session.read_config(4, 7, timeout=0.5))
        await asyncio.sleep(0)
        response = bytes.fromhex(
            "4d4c4b4a6e640a0a0202040086000000293f0c0b"
        )
        session.handle_protocol_notification(None, response)
        with pytest.raises(ConfigurationReadError) as raised:
            await read_task
        return raised.value, client.payloads[0]

    error, request = asyncio.run(exercise())

    assert error.status == 0x86
    assert error.raw.hex() == "4d4c4b4a6e640a0a0202040086000000293f0c0b"
    assert request.hex() == "4d4c4b4a646e0a0a0202040004070400f3ef3e45"


def test_parse_config_probe_accepts_slash_and_colon() -> None:
    assert parse_config_probe("04/07") == (4, 7)
    assert parse_config_probe("0b:02") == (11, 2)


def test_cli_read_config_many_limits_in_flight_and_preserves_order() -> None:
    async def exercise() -> tuple[list[ConfigurationReadResponse], int]:
        session = SkimmiSession(object(), "SKIMMI01", asyncio.Event())
        active = 0
        maximum = 0

        async def fake_read_config(
            group: int, parameter: int, *, timeout: float
        ) -> ConfigurationReadResponse:
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            await asyncio.sleep(0.01)
            active -= 1
            return ConfigurationReadResponse(
                group=group,
                parameter=parameter,
                value_size=1,
                value=parameter,
                raw=b"",
            )

        session.configuration.read_config = fake_read_config  # type: ignore[method-assign]
        results = await session.read_config_many(
            [(4, 0), (4, 1), (4, 2), (11, 0)],
            timeout=1.0,
            max_in_flight=2,
        )
        return [
            result
            for result in results
            if isinstance(result, ConfigurationReadResponse)
        ], maximum

    results, maximum = asyncio.run(exercise())

    assert [(result.group, result.parameter) for result in results] == [
        (4, 0),
        (4, 1),
        (4, 2),
        (11, 0),
    ]
    assert maximum == 2


def test_no_debug_run_still_subscribes_to_both_telemetry_characteristics(
    monkeypatch,
) -> None:
    class FakeClient:
        def __init__(self, *_args, **_kwargs) -> None:
            self.is_connected = False
            self.notifications: list[str] = []
            self.writes: list[bytes] = []

        async def connect(self) -> None:
            self.is_connected = True

        async def disconnect(self) -> None:
            self.is_connected = False

        async def start_notify(self, uuid: str, _callback) -> None:
            self.notifications.append(uuid)

        async def stop_notify(self, _uuid: str) -> None:
            return

        async def write_gatt_char(
            self, _uuid: str, payload: bytes, *, response: bool
        ) -> None:
            assert response is False
            self.writes.append(payload)

    client = FakeClient()

    async def find_device(*_args):
        return object()

    monkeypatch.setattr(cli, "find_direct_device", find_device)
    monkeypatch.setattr(cli, "BleakClient", lambda *_args, **_kwargs: client)
    monkeypatch.delenv("SKIMMI_PROXY_HOST", raising=False)
    monkeypatch.delenv("SKIMMI_PROXY_API_KEY", raising=False)
    args = build_parser().parse_args(
        [
            "--name",
            "SKIMMI01",
            "--address",
            "00000000-0000-4000-8000-000000000001",
            "--no-debug",
            "--no-stay-connected",
            "--listen-seconds",
            "0",
        ]
    )

    assert asyncio.run(cli.run(args)) == 0
    assert client.notifications == [LOG_NOTIFY_CHAR, PROTOCOL_NOTIFY_CHAR]
    assert [frame[8:10].hex() for frame in client.writes] == [
        "1300", "0701", "0d00"
    ]


async def test_cli_uses_shared_manager_until_raw_response_arrives():
    sent = asyncio.Event()

    class FakeClient:
        async def write_gatt_char(self, _uuid, _payload, *, response):
            sent.set()

    session = SkimmiSession(FakeClient(), "SKIMMI01", asyncio.Event())
    operation = asyncio.create_task(session.send("0013"))
    await sent.wait()
    assert not session.connection_manager.begin_close()
    assert session.control._acquire_lease.__self__ is session.connection_manager
    assert session.telemetry._acquire_lease.__self__ is session.connection_manager
    assert session.configuration._acquire_lease.__self__ is session.connection_manager
    session.control.accept_protocol_frame(
        ProtocolFrame(raw=b"", destination=0x6E, source=0x64,
                      opcode="1300", body=b"device info", valid_crc=True)
    )
    await operation
    assert session.connection_manager.begin_close()
    session.connection_manager.finish_close()
    await session.async_shutdown()


async def test_cli_transport_loss_fails_configuration_and_releases_its_lease():
    sent = asyncio.Event()

    class FakeClient:
        async def write_gatt_char(self, _uuid, _payload, *, response):
            sent.set()

    session = SkimmiSession(FakeClient(), "SKIMMI01", asyncio.Event())
    operation = asyncio.create_task(session.read_config(0x15, 0x01, timeout=30))
    await sent.wait()
    assert not session.connection_manager.can_disconnect()
    session.notify_transport_lost()
    with pytest.raises(ConnectionError, match="transport lost"):
        await operation
    assert session.connection_manager.can_disconnect()
    await session.async_shutdown()


@pytest.mark.parametrize(
    ("name", "address", "expected"),
    [
        ("SECOND", None, "SECOND"),
        ("FIRST", "aa:bb:cc:dd:ee:02", "SECOND"),
        (None, None, "FIRST"),
    ],
)
async def test_proxy_target_precedence(name, address, expected):
    records = [
        SimpleNamespace(
            name=label,
            address=f"AA:BB:CC:DD:EE:{index:02X}",
            manufacturer_data={0x0893: b"\x64"},
        )
        for index, label in enumerate(("FIRST", "SECOND"), start=1)
    ]
    manager = SimpleNamespace(async_discovered_service_info=lambda **kwargs: records)
    result = await cli.find_proxy_service_info(manager, name, address, 1)
    assert result.name == expected


async def test_proxy_missing_name_never_falls_back_to_another_robot():
    other = SimpleNamespace(name="OTHER", manufacturer_data={0x0893: b"\x64"})
    manager = SimpleNamespace(async_discovered_service_info=lambda **kwargs: [other])
    with pytest.raises(RuntimeError, match="TARGET"):
        await cli.find_proxy_service_info(manager, "TARGET", None, 0.1)
