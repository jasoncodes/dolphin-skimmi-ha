#!/usr/bin/env python3
"""Rapid interactive BLE harness for Dolphin Skimmi protocol work."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

from bleak import BleakClient, BleakScanner
from prompt_toolkit import PromptSession
from prompt_toolkit.patch_stdout import patch_stdout

from custom_components.dolphin_skimmi.connection_manager import (
    ConnectionLifecycleManager,
)
from custom_components.dolphin_skimmi.const import (
    DISPLAY_NAME,
    INFO_OPCODE,
    LOG_NOTIFY_CHAR,
    PROTOCOL_NOTIFY_CHAR,
    STATUS_OPCODE,
    WRITE_CHAR,
)
from custom_components.dolphin_skimmi.control import (
    ControlEngine,
    ControlError,
    ControlShutdown,
)
from custom_components.dolphin_skimmi.protocol import (
    START_BODIES,
    ConfigurationReadError,
    ConfigurationReadResponse,
    format_protocol_frame,
    is_skimmi_manufacturer_data,
    parse_frames,
)
from custom_components.dolphin_skimmi.request_session import (
    ConfigurationPollResult,
    ConfigurationRequestSession,
)
from custom_components.dolphin_skimmi.sensor_metadata import SENSOR_LABELS
from custom_components.dolphin_skimmi.telemetry import (
    ResetReason,
    SensorKey,
    SensorUpdate,
    TelemetryEngine,
)
from custom_components.dolphin_skimmi.transport import SerializedFrameWriter

_LOGGER = logging.getLogger("skimmi-probe")


class _PromptAwareHandler(logging.StreamHandler):
    """Write through the current stderr so prompt-toolkit can redraw."""

    def emit(self, record: logging.LogRecord) -> None:
        """Emit through the stream currently wrapped by patch_stdout."""
        original_stream = self.stream
        self.stream = sys.stderr
        try:
            super().emit(record)
        finally:
            self.stream = original_stream


def parse_opcode(value: str) -> int:
    """Parse one canonical 16-bit opcode supplied on the command line."""
    try:
        opcode = int(value, 16)
    except ValueError as err:
        raise argparse.ArgumentTypeError(f"invalid hexadecimal opcode {value!r}") from err
    if not 0 <= opcode <= 0xFFFF:
        raise argparse.ArgumentTypeError("opcode must be between 0x0000 and 0xffff")
    return opcode


def parse_config_byte(value: str) -> int:
    """Parse one hexadecimal configuration group or parameter byte."""
    try:
        parsed = int(value, 16)
    except ValueError as err:
        raise ValueError(f"invalid hexadecimal config byte {value!r}") from err
    if not 0 <= parsed <= 0xFF:
        raise ValueError("configuration group and parameter must be bytes")
    return parsed


def parse_config_probe(value: str) -> tuple[int, int]:
    """Parse a ``group/parameter`` probe specification."""
    parts = value.replace(":", "/").split("/")
    if len(parts) != 2 or not all(parts):
        raise ValueError(
            f"invalid config probe {value!r}; expected group/parameter"
        )
    return parse_config_byte(parts[0]), parse_config_byte(parts[1])


@dataclass(frozen=True)
class ReplCommand:
    """One whitespace-delimited command parsed by the CLI REPL."""

    name: str
    args: tuple[str, ...]


def parse_repl_command(line: str) -> ReplCommand | None:
    """Parse one REPL line without assigning protocol behavior to the parser."""
    parts = line.strip().split()
    if not parts:
        return None
    return ReplCommand(parts[0].lower(), tuple(parts[1:]))


def _parse_program(value: str) -> str:
    """Normalize a program spelling for immediate start control."""
    normalized = value.replace("-", "_").lower()
    if normalized not in START_BODIES:
        raise ValueError(
            f"unsupported cleaning program {value!r}; "
            "choose eco, edge-free, edge, or leaves"
        )
    return normalized


def _wire_opcode_value(value: str) -> int:
    """Convert an existing wire-order constant to a canonical opcode."""
    raw = bytes.fromhex(value)
    if len(raw) != 2:
        raise ValueError(f"invalid wire opcode {value!r}")
    return int.from_bytes(raw, "little")


def format_sensor_label(key: str) -> str:
    """Return the shared HASS label, with a safe label for new sensor keys."""
    return SENSOR_LABELS.get(key, key.replace("_", " ").capitalize())


@dataclass
class ProxyResources:
    """Resources owned by the optional ESPHome proxy transport."""

    api: Any
    manager: Any
    unregister_scanner: Any
    unsetup_scanner: Any
    _closed: bool = field(default=False, init=False, repr=False)

    async def close(self) -> None:
        """Stop all resources owned by the standalone proxy transport."""
        if self._closed:
            return
        self._closed = True
        try:
            self.unregister_scanner()
        finally:
            try:
                self.unsetup_scanner()
            finally:
                try:
                    # habluetooth starts its scheduler and
                    # unavailable-device tracker in async_setup(); stopping
                    # the scanner alone leaves those tasks alive.
                    self.manager.async_stop()
                finally:
                    await self.api.disconnect()


async def find_direct_device(
    name: str | None, address: str | None, timeout: float
) -> Any:
    """Find a directly visible BLE device by name or its advertisement signature."""
    if address:
        return address
    if name:
        _LOGGER.info("Scanning directly for %r for %.1fs", name, timeout)
        device = await BleakScanner.find_device_by_name(name, timeout=timeout)
    else:
        _LOGGER.info("Scanning directly for the Skimmi advertisement for %.1fs", timeout)
        device = await BleakScanner.find_device_by_filter(
            lambda _device, advertisement: is_skimmi_manufacturer_data(
                advertisement.manufacturer_data
            ),
            timeout=timeout,
        )
    if device is None:
        target = repr(name) if name else "the Skimmi advertisement"
        raise RuntimeError(f"Could not find a directly visible BLE device matching {target}")
    _LOGGER.info("Found %s at %s", device.name or name or DISPLAY_NAME, device.address)
    return device


async def find_proxy_service_info(
    manager: Any, name: str | None, address: str | None, timeout: float
) -> Any:
    """Wait for a matching advertisement from an ESPHome proxy scanner."""
    deadline = asyncio.get_running_loop().time() + timeout
    last_infos: list[Any] = []
    while asyncio.get_running_loop().time() < deadline:
        last_infos = list(manager.async_discovered_service_info(connectable=True))
        for info in last_infos:
            if address:
                if info.address.casefold() == address.casefold():
                    return info
            elif name:
                if info.name == name:
                    return info
            elif is_skimmi_manufacturer_data(info.manufacturer_data):
                return info
        await asyncio.sleep(0.2)
    target = address or name or "the Skimmi advertisement"
    _LOGGER.debug(
        "Proxy discovery timeout: saw %d connectable records; names=%s",
        len(last_infos),
        sorted({info.name for info in last_infos if info.name}),
    )
    raise RuntimeError(f"Proxy did not discover Skimmi {target!r} within {timeout:.1f}s")


async def create_proxy_client(
    *, name: str | None, address: str | None, host: str, api_key: str | None,
    port: int, timeout: float, disconnected_callback: Any,
) -> tuple[Any, ProxyResources]:
    """Create a Bleak-compatible ESPHome proxy client.

    This deliberately uses the same ``ESPHomeClient`` backend that Home
    Assistant uses, but owns a small Bluetooth manager locally so the CLI can
    run without Home Assistant.
    """
    resources: ProxyResources | None = None
    try:
        from aioesphomeapi import APIClient
        from bleak_esphome import connect_scanner
        from bleak_esphome.backend.client import ESPHomeClient
        from habluetooth import BluetoothManager, BluetoothScanningMode, set_manager
    except ImportError as err:
        raise RuntimeError(
            "Proxy mode requires the optional dependencies; run "
            "uv sync --extra proxy"
        ) from err

    class CliBluetoothManager(BluetoothManager):
        """Bluetooth manager adapter for the standalone ESPHome harness."""

        def _discover_service_info(self, service_info: Any) -> None:
            """Accept scanner records without HA discovery callbacks."""
            address_matches = (
                address is not None
                and service_info.address.casefold() == address.casefold()
            )
            signature_matches = is_skimmi_manufacturer_data(
                service_info.manufacturer_data
            )
            if not (
                address_matches
                or signature_matches
                or service_info.name == name
            ):
                return
            _LOGGER.debug(
                "Proxy discovery candidate address=%s name=%r rssi=%s "
                "connectable=%s manufacturer=%s services=%s raw=%s",
                service_info.address,
                service_info.name,
                service_info.rssi,
                service_info.connectable,
                {
                    f"0x{company_id:04x}": data.hex()
                    for company_id, data in service_info.manufacturer_data.items()
                },
                service_info.service_uuids,
                service_info.raw.hex() if service_info.raw else None,
            )

    manager = CliBluetoothManager()
    set_manager(manager)
    api: Any | None = None
    try:
        await manager.async_setup()
        api = APIClient(host, port, None, noise_psk=api_key)
        await api.connect(login=True)
        device_info = await api.device_info()
        client_data = connect_scanner(api, device_info, True)
        scanner = client_data.scanner
        assert scanner is not None
        # Match Home Assistant's ESPHome setup: pin the scanner before
        # registration so the proxy actually enters a useful scan mode.
        scanner.async_set_scanning_mode(BluetoothScanningMode.ACTIVE)
        unsetup_scanner = scanner.async_setup()
        unregister_scanner = manager.async_register_scanner(scanner)
        resources = ProxyResources(api, manager, unregister_scanner, unsetup_scanner)
        service_info = await find_proxy_service_info(manager, name, address, timeout)
        client = ESPHomeClient(
            service_info.device,
            client_data=client_data,
            disconnected_callback=disconnected_callback,
        )
        await client.connect(pair=True, timeout=timeout)
        return client, resources
    except Exception:
        if resources is not None:
            await resources.close()
        elif api is not None:
            try:
                await api.disconnect()
            finally:
                manager.async_stop()
        else:
            manager.async_stop()
        raise


class SkimmiSession:
    """Shared notification and command behavior for either transport."""

    def __init__(
        self,
        client: Any,
        title: str,
        stop_event: asyncio.Event,
        proxy_backend: bool = False,
    ) -> None:
        self.client = client
        self.title = title
        self.stop_event = stop_event
        self.proxy_backend = proxy_backend
        self.telemetry_reset = False
        self._protocol_buffer = bytearray()
        self.connection_manager = ConnectionLifecycleManager()
        self._frame_writer = SerializedFrameWriter(
            self._write_raw_frame, acquire_lease=self.connection_manager.acquire,
            serialize_reads=True,
        )
        self.telemetry = TelemetryEngine(
            send_frame=self._frame_writer.write,
            acquire_lease=self.connection_manager.acquire,
            reset_connection=self._reset_from_telemetry,
            on_sensor_update=self._on_sensor_update,
            on_system_status=self._on_system_status,
            title=title,
        )
        self.control = ControlEngine(
            send_frame=self._frame_writer.write,
            acquire_lease=self.connection_manager.acquire,
            request_status=lambda: self.telemetry.request(STATUS_OPCODE),
            reset_transport=self._reset_from_control,
            on_change=self._on_control_change,
            title=title,
        )
        self.configuration = ConfigurationRequestSession(
            send_frame=self._frame_writer.write,
            acquire_lease=self.connection_manager.acquire,
        )

    def _characteristic(self, uuid: str) -> Any:
        """Resolve a UUID for backends that require GATT objects."""
        characteristic = self.client.services.get_characteristic(uuid)
        if characteristic is None:
            raise RuntimeError(f"Connected device has no characteristic {uuid}")
        return characteristic

    async def start_notify(self, uuid: str, callback: Any) -> None:
        """Subscribe through either Bleak's public API or the proxy backend."""
        if self.proxy_backend:
            await self.client.start_notify(
                self._characteristic(uuid), lambda data: callback(None, data)
            )
        else:
            await self.client.start_notify(uuid, callback)

    async def stop_notify(self, uuid: str) -> None:
        """Unsubscribe through either Bleak's public API or the proxy backend."""
        if self.proxy_backend:
            await self.client.stop_notify(self._characteristic(uuid))
        else:
            await self.client.stop_notify(uuid)

    async def _write_raw_frame(self, payload: bytes) -> None:
        """Write one complete frame through the active transport."""
        _LOGGER.debug("%s: protocol write raw=%s", self.title, payload.hex())
        frames, _remaining = parse_frames(payload)
        for frame in frames:
            _LOGGER.debug(format_protocol_frame(self.title, frame))
        characteristic = (
            self._characteristic(WRITE_CHAR) if self.proxy_backend else WRITE_CHAR
        )
        await self.client.write_gatt_char(characteristic, payload, response=False)

    async def _reset_from_telemetry(self, reason: ResetReason) -> None:
        """Stop the CLI session when expected telemetry has gone stale."""
        self.telemetry_reset = True
        if reason == "log_timeout":
            _LOGGER.error(
                "%s: battery log telemetry is stale; disconnecting", self.title
            )
        else:
            _LOGGER.error(
                "%s: telemetry poll responses are stale; disconnecting", self.title
            )
        self.notify_transport_lost()
        self.stop_event.set()
        with suppress(Exception):
            await self.client.disconnect()

    async def _reset_from_control(self, reason: str) -> None:
        """Stop the CLI session after an ambiguous control response."""
        self.telemetry_reset = True
        _LOGGER.error(
            "%s: control transport reset requested (%s); disconnecting",
            self.title,
            reason,
        )
        self.notify_transport_lost()
        self.stop_event.set()
        with suppress(Exception):
            await self.client.disconnect()

    def notify_transport_lost(self) -> None:
        """Invalidate the same transport-bound requests as the integration."""
        self.connection_manager.notify_transport_lost()
        self._frame_writer.reset()
        self.control.notify_transport_lost()
        self.configuration.fail_pending(ConnectionError("Skimmi transport lost"))
        self.telemetry.expire_pending_requests()

    def _on_system_status(self, status: Any, _response_latency: float | None) -> None:
        """Forward decoded status to the shared control engine."""
        self.control.accept_system_status(status)

    def _on_control_change(self) -> None:
        """Keep the CLI's manual state observable in debug logs."""
        snapshot = self.control.manual_snapshot
        _LOGGER.debug(
            "%s: control manual=%r",
            self.title,
            snapshot,
        )

    def _on_sensor_update(self, update: SensorUpdate) -> None:
        """Report shared sensor updates using the CLI verbosity policy."""
        label = format_sensor_label(update.key)
        current = self._format_sensor_value(update.key, update.value, update.available)
        previous = self._format_sensor_value(
            update.key, update.previous_value, update.previously_available
        )
        _LOGGER.debug("%s: sensor %s=%s source=%s", self.title, label, current, update.source)
        changed = (
            update.available != update.previously_available
            or update.value != update.previous_value
        )
        if not changed:
            return
        if update.previous_value is not None and update.previously_available:
            _LOGGER.info("%s: %s: %s -> %s", self.title, label, previous, current)
        else:
            _LOGGER.info("%s: %s: %s", self.title, label, current)

    @staticmethod
    def _format_sensor_value(key: str, value: object | None, available: bool) -> str:
        if not available:
            return "unavailable"
        if value is None:
            return "unknown"
        if key in {SensorKey.BATTERY_VOLTAGE, SensorKey.PV_VOLTAGE}:
            return f"{float(value):.3f} V"
        if key in {SensorKey.CONSUMPTION_CURRENT, SensorKey.CHARGE_CURRENT}:
            return f"{float(value):.3f} A"
        if key == SensorKey.BATTERY_TEMPERATURE:
            return f"{float(value):.1f} °C"
        if key == SensorKey.BATTERY_SOC:
            return f"{value}%"
        if key == SensorKey.CYCLE_DURATION:
            return f"{value} min"
        if key == SensorKey.DEVICE_UPTIME:
            return f"{float(value):.3f} s"
        if key == SensorKey.CYCLE_COMPLETION_TIME:
            return value.isoformat() if hasattr(value, "isoformat") else str(value)
        return str(value)

    async def send(self, opcode: str, body: bytes = b"") -> None:
        """Delegate an arbitrary canonical command to the shared engine."""
        await self.control.async_send_command(parse_opcode(opcode), body)

    def handle_protocol_notification(self, sender: object, data: bytes | bytearray) -> None:
        """Route complete frames to shared control and config sessions."""
        self._protocol_buffer.extend(data)
        frames, remaining = parse_frames(bytes(self._protocol_buffer))
        self._protocol_buffer = bytearray(remaining)
        for frame in frames:
            self._frame_writer.accept_protocol_frame(frame)
            self.control.accept_protocol_frame(frame)
            self.configuration.accept_protocol_frame(frame)
        self.telemetry.handle_protocol_notification(sender, data)

    async def read_config(
        self, group: int, parameter: int, *, timeout: float = 5.0
    ) -> ConfigurationReadResponse:
        """Delegate one read-only config request to the shared session."""
        return await self.configuration.read_config(group, parameter, timeout=timeout)

    async def read_config_many(
        self,
        probes: list[tuple[int, int]],
        *,
        timeout: float = 5.0,
        max_in_flight: int = 4,
    ) -> list[ConfigurationReadResponse | Exception]:
        """Delegate bounded multi-read work to the shared session."""
        return await self.configuration.read_config_many(
            probes,
            timeout=timeout,
            max_in_flight=max_in_flight,
        )

    async def poll_config(
        self,
        probes: list[tuple[int, int]],
        seconds: float,
        interval: float,
        max_in_flight: int,
    ) -> None:
        """Poll shared configuration results and render them for the CLI."""
        async for result in self.configuration.poll_config(
            probes, seconds, interval, max_in_flight
        ):
            self._print_config_result(result)

    async def async_shutdown(self) -> None:
        """Run shared safety cleanup before the CLI releases its transport."""
        self.configuration.fail_pending(
            ControlShutdown("Skimmi CLI session is shutting down")
        )
        try:
            await self.control.async_shutdown()
        finally:
            self._frame_writer.reset()

    def _print_config_result(self, sample: ConfigurationPollResult) -> None:
        """Render one structured configuration result."""
        prefix = (
            f"{sample.timestamp.isoformat(timespec='milliseconds')} "
            f"sample={sample.sample} config group=0x{sample.group:02x} "
            f"parameter=0x{sample.parameter:02x}"
        )
        result = sample.result
        if isinstance(result, ConfigurationReadResponse):
            print(
                f"{prefix} size={result.value_size} value={result.value} "
                f"value_hex=0x{result.value:0{result.value_size * 2}x} "
                f"raw={result.raw.hex()}",
                flush=True,
            )
        elif isinstance(result, ConfigurationReadError):
            print(
                f"{prefix} error_status=0x{result.status:02x} "
                f"body={result.body.hex()} raw={result.raw.hex()}",
                flush=True,
            )
        elif isinstance(result, asyncio.TimeoutError):
            print(f"{prefix} timeout", flush=True)
        else:
            print(f"{prefix} error={result}", flush=True)

    async def execute_command(self, command: ReplCommand) -> None:
        """Execute one parsed REPL command by delegating domain work."""
        name = command.name
        args = command.args
        if name in {"q", "quit", "exit"}:
            self.stop_event.set()
            return
        if name in {"h", "help", "?"}:
            print(
                "Commands:\n"
                "  start [eco|edge-free|edge|leaves]\n"
                "  stop\n"
                "  reboot              restart the robot (disconnects Bluetooth)\n"
                "  manual <right> <left> <front> [seconds]\n"
                "  send <opcode> [payload-hex]\n"
                "                      raw send bypasses ACKs, sequencing, status, and timed stopping\n"
                "  status              request current telemetry\n"
                "  info                request device information\n"
                "  poll-config <seconds> <interval> <max-in-flight> <group>/<parameter> ...\n"
                "  services            list discovered GATT services\n"
                "  quit                disconnect\n",
                flush=True,
            )
            return
        if name == "start":
            if len(args) > 1:
                raise ValueError("Usage: start [eco|edge-free|edge|leaves]")
            program = _parse_program(args[0]) if args else "eco"
            await self.control.async_start_program(program)
            return
        if name == "reboot":
            if args:
                raise ValueError("Usage: reboot")
            await self.control.async_reboot()
            return
        if name == "stop":
            if args:
                raise ValueError("Usage: stop")
            await self.control.async_stop_cleaning()
            return
        if name == "manual":
            if len(args) not in {3, 4}:
                raise ValueError("Usage: manual <right> <left> <front> [seconds]")
            speeds = tuple(int(value, 10) for value in args[:3])
            timeout = float(args[3]) if len(args) == 4 else 1.0
            await self.control.async_manual_control_raw(
                right_speed=speeds[0],
                left_speed=speeds[1],
                front_speed=speeds[2],
                timeout=timeout,
            )
            return
        if name == "send":
            if len(args) not in {1, 2}:
                raise ValueError("Usage: send <opcode> [payload-hex]")
            body = bytes.fromhex(args[1]) if len(args) == 2 else b""
            await self.send(args[0], body)
            return
        if name == "status":
            if args:
                raise ValueError("Usage: status")
            await self.telemetry.request(STATUS_OPCODE)
            return
        if name == "info":
            if args:
                raise ValueError("Usage: info")
            await self.control.async_send_command(_wire_opcode_value(INFO_OPCODE))
            return
        if name == "poll-config":
            if len(args) < 4:
                raise ValueError(
                    "Usage: poll-config <seconds> <interval> "
                    "<max-in-flight> <group>/<parameter> ..."
                )
            seconds = float(args[0])
            interval = float(args[1])
            max_in_flight = int(args[2], 10)
            probes = [parse_config_probe(value) for value in args[3:]]
            await self.poll_config(probes, seconds, interval, max_in_flight)
            return
        if name == "services":
            if args:
                raise ValueError("Usage: services")
            for service in self.client.services:
                print(f"[service] {service.uuid}", flush=True)
                for characteristic in service.characteristics:
                    print(
                        f"  [char] {characteristic.uuid} props={characteristic.properties}",
                        flush=True,
                    )
            return
        raise ValueError(f"Unknown command {name!r}; type help")

    async def repl(self) -> None:
        """Run the readline-style development REPL."""
        session = PromptSession()
        _LOGGER.info("REPL ready; type help for commands")
        while not self.stop_event.is_set():
            with patch_stdout(raw=True):
                try:
                    line = await session.prompt_async("skimmi> ")
                except (EOFError, KeyboardInterrupt):
                    self.stop_event.set()
                    return
            command = parse_repl_command(line)
            if command is None:
                continue
            try:
                await self.execute_command(command)
            except (ValueError, ControlError) as err:
                print(f"Command failed: {err}", flush=True)


async def run(args: argparse.Namespace) -> int:
    """Run one connection session."""
    stop_event = asyncio.Event()
    session_ref: SkimmiSession | None = None

    def disconnected_callback(*_args: Any) -> None:
        _LOGGER.warning("%s: Bluetooth connection lost", args.name)
        if session_ref is not None:
            session_ref.notify_transport_lost()
        stop_event.set()

    resources: ProxyResources | None = None
    if args.proxy_host:
        client, resources = await create_proxy_client(
            name=args.name,
            address=args.address,
            host=args.proxy_host,
            api_key=args.proxy_api_key,
            port=args.proxy_port,
            timeout=args.scan_timeout,
            disconnected_callback=disconnected_callback,
        )
    else:
        device = await find_direct_device(args.name, args.address, args.scan_timeout)
        client = BleakClient(
            device,
            timeout=args.connect_timeout,
            disconnected_callback=disconnected_callback,
        )
        await client.connect()

    skimmi = SkimmiSession(
        client, args.name, stop_event, proxy_backend=resources is not None
    )
    session_ref = skimmi
    try:
        _LOGGER.info("Connected: %s", client.is_connected)
        await skimmi.start_notify(LOG_NOTIFY_CHAR, skimmi.telemetry.handle_debug_notification)
        await skimmi.start_notify(
            PROTOCOL_NOTIFY_CHAR, skimmi.handle_protocol_notification
        )
        await skimmi.telemetry.session_started()
        if args.interactive:
            await skimmi.repl()
        elif args.stay_connected:
            _LOGGER.info("Staying connected; press Ctrl-C to stop")
            await stop_event.wait()
        else:
            await asyncio.sleep(args.listen_seconds)
    finally:
        with suppress(Exception):
            await skimmi.async_shutdown()
        with suppress(Exception):
            await skimmi.telemetry.session_stopped()
        with suppress(Exception):
            await skimmi.stop_notify(PROTOCOL_NOTIFY_CHAR)
        with suppress(Exception):
            await skimmi.stop_notify(LOG_NOTIFY_CHAR)
        with suppress(Exception):
            await client.disconnect()
        if resources is not None:
            await resources.close()
    return 1 if skimmi.telemetry_reset else 0


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI parser."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--name",
        default=os.environ.get("SKIMMI_NAME"),
        help="BLE local name; defaults to SKIMMI_NAME, otherwise use the advertisement signature",
    )
    parser.add_argument("--address", help="BLE address; skips direct scanning")
    parser.add_argument("--scan-timeout", type=float, default=20.0)
    parser.add_argument("--connect-timeout", type=float, default=30.0)
    parser.add_argument("--listen-seconds", type=float, default=30.0)
    parser.add_argument(
        "--stay-connected",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="stay connected until interrupted (default; use --no-stay-connected to stop after the listen window)",
    )
    parser.add_argument("--interactive", "-i", action="store_true")
    parser.add_argument(
        "--proxy-host",
        default=os.environ.get("SKIMMI_PROXY_HOST"),
        help="ESPHome Bluetooth proxy hostname or address; defaults to SKIMMI_PROXY_HOST",
    )
    parser.add_argument("--proxy-port", type=int, default=6053)
    parser.add_argument(
        "--proxy-api-key",
        default=os.environ.get("SKIMMI_PROXY_API_KEY"),
        help="ESPHome API encryption key; defaults to SKIMMI_PROXY_API_KEY",
    )
    parser.add_argument(
        "--debug",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="show debug output (default; use --no-debug for quieter output)",
    )
    return parser


def main_cli() -> int:
    """CLI entry point."""
    parser = build_parser()
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[_PromptAwareHandler()],
    )
    for logger_name in ("aioesphomeapi", "bleak_esphome", "habluetooth"):
        logging.getLogger(logger_name).setLevel(logging.INFO)
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        return 130
    except Exception as err:
        _LOGGER.error("%s", err, exc_info=args.debug)
        return 1


if __name__ == "__main__":
    raise SystemExit(main_cli())
