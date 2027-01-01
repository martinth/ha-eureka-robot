"""Exercise the HA coordinator against a loopback robot, with no live devices."""

import asyncio
import tempfile
import time
import unittest
from importlib.util import find_spec
from unittest.mock import Mock

if find_spec("homeassistant") is None:
    raise unittest.SkipTest("Run with Home Assistant installed for coordinator tests")

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.eureka_robot.coordinator import EurekaCoordinator
from custom_components.eureka_robot.protocol.client import EurekaClient
from custom_components.eureka_robot.protocol.frame import build_frame
from custom_components.eureka_robot.protocol.status import decode_status


def status(mode):
    body = bytearray(66)
    body[:4] = bytes.fromhex("aa 01 01 12")
    body[34] = mode
    return build_frame(body, 3)


class ModeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        config = self.enterContext(tempfile.TemporaryDirectory())
        hass = HomeAssistant(config)
        self.addAsyncCleanup(hass.async_stop, force=True)
        self.requests = []
        self.writes = []
        self.sent = asyncio.Event()
        self.ack = b""
        self.replies = []
        server = await asyncio.start_server(self.robot, "127.0.0.1", 0)
        await self.enterAsyncContext(server)
        client = EurekaClient("127.0.0.1", j12=True)
        client.transport.port = server.sockets[0].getsockname()[1]
        self.coordinator = EurekaCoordinator(hass, Mock(data={}, options={}), client)
        self.coordinator.data = decode_status(status(0))
        self.coordinator._rooms_updated = time.monotonic()

    async def robot(self, reader, writer):
        try:
            header = await reader.readexactly(2)
            frame = header + await reader.readexactly(header[1] - 1)
            self.requests.append(frame[12])
            if frame[9] == 2:
                self.writes.append(frame[12])
                self.sent.set()
                writer.write(self.ack)
            elif self.replies:
                writer.write(self.replies.pop(0))
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_empty_reply_delayed_mode(self):
        self.replies = [status(0)] * 3 + [status(1)]
        await self.coordinator.command("mode", "vacuum")
        self.assertEqual(self.coordinator.data.mop_mode, 1)
        self.assertEqual(self.requests, [0x58, 1, 1, 1, 1])

    async def test_unchanged_mode(self):
        self.replies = [status(0)] * 5
        with self.assertRaisesRegex(HomeAssistantError, "still reports vacuum and mop"):
            await self.coordinator.command("mode", "vacuum")
        self.assertEqual(self.requests.count(0x58), 1)

    async def test_missing_status_does_not_confirm_cached_mode(self):
        self.coordinator.client.transport.attempts = 1
        with self.assertRaisesRegex(HomeAssistantError, "No valid mode readback"):
            await self.coordinator.command("mode", "vacuum_and_mop")
        self.assertEqual(self.writes, [0x58])

    async def test_j15_keeps_ack_and_refresh_path(self):
        self.coordinator.client.j12 = False
        self.coordinator.client.transport.single_write = False
        self.coordinator._settings_updated = self.coordinator._wash_updated = time.monotonic()
        self.ack = build_frame(bytes.fromhex("aa 01 58 00"))
        self.replies = [status(1)]
        await self.coordinator.command("mode", "vacuum")
        self.assertEqual(self.requests, [0x58, 1])
        self.assertEqual(self.coordinator.data.mop_mode, 1)

    async def test_poll_cannot_consume_mode_confirmation(self):
        self.ack = build_frame(bytes.fromhex("aa 01 58 00"))
        self.replies = [status(1), status(1)]
        command = asyncio.create_task(self.coordinator.command("mode", "vacuum"))
        await asyncio.wait_for(self.sent.wait(), 2)
        poll = asyncio.create_task(self.coordinator.async_refresh())
        await asyncio.sleep(0.05)
        self.assertEqual(self.requests, [0x58])
        await asyncio.gather(command, poll)
        self.assertEqual(self.coordinator.data.mop_mode, 1)

    async def test_start_stays_single_shot(self):
        self.replies = [status(0)] * 5
        with self.assertRaises(HomeAssistantError):
            await self.coordinator.command("start")
        self.assertEqual(self.writes, [1])
