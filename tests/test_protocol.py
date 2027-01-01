"""Synthetic B8 replies; no HA installation or hardware required."""

import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components/eureka_robot"))
from protocol.client import EurekaClient
from protocol.commands import clean_rooms_frame
from protocol.errors import EurekaCommandError, EurekaOutcomeUnknownError, EurekaProtocolError
from protocol.frame import build_frame
from protocol.status import decode_status


class ProtocolTests(unittest.IsolatedAsyncioTestCase):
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
