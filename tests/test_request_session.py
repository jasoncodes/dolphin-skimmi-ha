"""Tests for correlated configuration request and write sessions."""

import asyncio

import pytest

from custom_components.dolphin_skimmi.protocol import (
    ConfigurationWriteError,
    build_frame,
    crc_trailer,
    parse_frames,
)
from custom_components.dolphin_skimmi.request_session import (
    ConfigurationRequestSession,
)


def response_frame(opcode: str, body: bytes) -> object:
    """Build one response-direction protocol frame."""
    request = build_frame(opcode, body)
    without_crc = request[:-4][:4] + bytes((0x6E, 0x64)) + request[:-4][6:]
    frames, remaining = parse_frames(without_crc + crc_trailer(without_crc))
    assert not remaining
    assert len(frames) == 1
    return frames[0]


async def test_write_config_sends_body_and_waits_for_success_ack() -> None:
    writes: list[bytes] = []
    session: ConfigurationRequestSession

    async def send(frame: bytes) -> None:
        writes.append(frame)
        session.accept_protocol_frame(response_frame("0102", bytes.fromhex("50000000")))

    session = ConfigurationRequestSession(send_frame=send)
    response = await session.write_config(0x13, 0x02, 7200)

    frames, remaining = parse_frames(writes[0])
    assert not remaining
    assert len(frames) == 1
    assert frames[0].opcode == "0102"
    assert frames[0].body == bytes.fromhex("130202201c")
    assert response.status == 0x50


async def test_write_config_rejects_firmware_error() -> None:
    session: ConfigurationRequestSession

    async def send(_frame: bytes) -> None:
        session.accept_protocol_frame(response_frame("0102", bytes.fromhex("86000000")))

    session = ConfigurationRequestSession(send_frame=send)
    with pytest.raises(ConfigurationWriteError, match="status=0x86"):
        await session.write_config(0x13, 0x02, 7200)


async def test_fail_pending_ends_configuration_read_without_waiting_for_timeout() -> None:
    writes: list[bytes] = []

    async def send(frame: bytes) -> None:
        writes.append(frame)

    session = ConfigurationRequestSession(send_frame=send)
    read_task = asyncio.create_task(session.read_config(0x15, 0x01, timeout=30))
    await asyncio.sleep(0)
    session.fail_pending(ConnectionError("transport stopped"))

    with pytest.raises(ConnectionError, match="transport stopped"):
        await read_task
    assert len(writes) == 1
