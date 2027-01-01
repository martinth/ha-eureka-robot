"""Synthetic B8 replies; no HA installation or hardware required."""

import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components/eureka_robot"))
from protocol.client import EurekaClient
from protocol.commands import STATUS, clean_rooms_frame, command_frame, room_order_frame
from protocol.errors import EurekaCommandError, EurekaConnectionError, EurekaOutcomeUnknownError, EurekaProtocolError
from protocol.frame import build_frame
from protocol.status import decode_status


class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_saved_order_is_j12_only_and_unpadded(self):
        settings = dict(mode=1, fan=3, water=2)
        frame = room_order_frame(2, [9, 7], **settings)
        self.assertEqual(frame[9:-1], bytes.fromhex(
            "02 aa 01 2b 02 02 09 01 01 00 03 02 01 00 00 00 07 01 01 00 03 02 02 00 00 00"))
        self.assertEqual(room_order_frame(2, [], **settings)[10:-1], bytes.fromhex("aa 01 2b 02 00"))
        for rooms in ([7, 7], [True], [0], list(range(1, 12))):
            with self.assertRaises(EurekaCommandError):
                room_order_frame(2, rooms, **settings)
        with self.assertRaises(EurekaCommandError):
            await EurekaClient("test").set_room_order(2, [7], **settings)

    async def test_j12_connection_spacing_after_empty_replies(self):
        client = EurekaClient("test", j12=True)
        transport = client.transport
        transport.attempts = 1
        reader, writer = AsyncMock(), Mock()
        reader.read.return_value = b""
        writer.drain = writer.wait_closed = AsyncMock()
        write = command_frame("mode", "vacuum")
        with (
            patch("protocol.transport.asyncio.open_connection", return_value=(reader, writer)),
            patch("protocol.transport.asyncio.sleep") as sleep,
            patch("protocol.transport.asyncio.get_running_loop") as loop,
            self.assertLogs("custom_components.eureka_robot.timing", "DEBUG") as logs,
        ):
            loop.return_value.time.return_value = 10
            for frame in (STATUS, STATUS, write, write, STATUS):
                with self.assertRaises(EurekaConnectionError):
                    await transport.request(frame)
            self.assertEqual([c.args[0] for c in sleep.await_args_list], [0.3, 1, 2, 0.75])
            self.assertIn("bytes=0", logs.output[-1])

    def test_j12_status(self):
        body = bytearray(66)
        body[:4] = bytes.fromhex("aa 01 01 12")
        body[9], body[13], body[14], body[36] = 4, 97, 5, 4
        frame = build_frame(body, 3)
        state = decode_status(frame)
        self.assertEqual((state.activity, state.station_status, state.battery), ("docked", 4, 97))
        self.assertEqual((state.area, state.clean_minutes, state.mop_mode), (4, 5, 0))
        with self.assertRaises(EurekaProtocolError):
            decode_status(frame[:-1])

    def test_room_padding(self):
        for j12, count in [(False, 10), (True, 2)]:
            frame = clean_rooms_frame([7, 3], j12=j12, fan=2, water=2)
            self.assertEqual((len(frame), frame[13], frame[14], frame[24]), (115, count, 7, 3))
            self.assertEqual(frame[34:-1], bytes(80))
            self.assertEqual(sum(frame[1:]) % 256, 0)

    async def test_selection_order(self):
        client = EurekaClient("test", j12=True)
        for orders, expected in [([2, 1], [3, 7]), ([0, 0], []), ([1, 1], None)]:
            body = bytearray.fromhex("aa 01 28 02 00 07 01 02 02 00 03 01 02 02 00")
            body[9], body[14] = orders
            client.transport.request = AsyncMock(return_value=build_frame(body, 3))
            self.assertEqual(list(await client.rooms()), [7, 3])
            self.assertEqual(client.selection, expected)

    async def test_acknowledgement_is_model_specific(self):
        for j12, error in [(True, EurekaOutcomeUnknownError), (False, EurekaCommandError)]:
            client = EurekaClient("test", j12=j12)
            client.transport.request = AsyncMock(return_value=build_frame(bytes.fromhex("aa010301")))
            with self.assertRaises(error):
                await client.clean_rooms([7])
            client.transport.request.assert_awaited_once()
            client.transport.request.return_value = build_frame(bytes.fromhex("aa010300"))
            await client.clean_rooms([7])
