"""Synthetic J12 cleaning preferences, including incomplete status frames."""

import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components/eureka_robot"))
from protocol.client import EurekaClient
from protocol.commands import command_frame
from protocol.errors import EurekaCommandError, EurekaProtocolError
from protocol.frame import build_frame
from protocol.status import decode_status


class PreferenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_capabilities_and_fine_mopping(self):
        client = EurekaClient("test", j12=True)
        request = client.transport.request = AsyncMock()
        request.return_value = build_frame(bytes.fromhex("aa 01 59 00 80 00 00 81 00 04 01"), 3)
        self.assertEqual(await client.cleaning_preferences(), {
            "fine_mopping", "carpet_boost", "carpet_policy", "crisscross",
            "enhanced_avoidance", "edge_cleaning",
        })
        self.assertEqual(request.call_args.args[0][9:-1], bytes.fromhex("03 aa 01 59"))
        request.return_value = build_frame(bytes.fromhex("aa 01 59") + bytes(8), 3)
        self.assertEqual(await client.cleaning_preferences(), set())
        request.return_value = build_frame(bytes.fromhex("aa 01 59 ff"), 3)
        with self.assertRaises(EurekaProtocolError):
            await client.cleaning_preferences()
        for mode in (b"", b"\0", b"\x03"):
            request.return_value = build_frame(bytes.fromhex("aa 01 aa") + mode, 3)
            with self.assertRaises(EurekaProtocolError):
                await client.fine_mopping()

    def test_policy_requires_both_flags_and_rejects_conflicts(self):
        body = bytearray(66)
        body[:3] = bytes.fromhex("aa 01 01")
        body[56] = 0xa0
        for adaptive, always, expected in [(16, 0, 7), (0, 4, 35), (0, 0, 0), (16, 4, None)]:
            body[50], body[65] = adaptive, always
            frame = build_frame(body, 3)
            state = decode_status(frame, j12=True)
            self.assertEqual(state.carpet_policy, expected)
            self.assertEqual((state.enhanced_avoidance, state.edge_cleaning, state.crisscross),
                             (True, False, True))
            self.assertIsNone(decode_status(frame).crisscross)
            self.assertIsNone(decode_status(frame).carpet_policy)
        self.assertIsNone(decode_status(build_frame(body[:65], 3), j12=True).carpet_policy)
        self.assertIsNone(decode_status(build_frame(body[:56], 3), j12=True).crisscross)

    def test_j12_commands(self):
        for key, value, payload in (
            ("fine_mopping", 1, "c9 00 01"), ("enhanced_avoidance", True, "9c 15 01"),
            ("edge_cleaning", False, "9c 16 00"), ("crisscross", True, "9c 18 01"),
            ("carpet_policy", (7, 35), "9c 23 01"), ("carpet_policy", (35, 0), "9c 23 00"),
            ("carpet_policy", (0, 7), "9c 07 01"), ("carpet_policy", (7, 0), "9c 07 00"),
        ):
            self.assertEqual(command_frame(key, value, j12=True)[9:-1], bytes.fromhex("02 aa 01 "+payload))
            with self.assertRaises(EurekaCommandError):
                command_frame(key, value)
        for key, value in (("fine_mopping", True), ("carpet_policy", (1, 0)), ("crisscross", 1)):
            with self.assertRaises(EurekaCommandError):
                command_frame(key, value, j12=True)
