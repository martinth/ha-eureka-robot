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
from protocol.status import decode_status, decode_drying_program


class PreferenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_smart_drying_capability_is_separate_from_legacy_drying(self):
        client = EurekaClient("test", j12=True)
        request = client.transport.request = AsyncMock()
        for flag, expected in [(0, set()), (64, {"auto_drying", "drying_program"})]:
            request.return_value = build_frame(bytes([170, 1, 89, 0, 0, 4, flag, 0, 0, 0, 0]), 3)
            self.assertEqual(await client.cleaning_preferences(), expected)

    def test_station_preferences_are_model_specific(self):
        self.assertEqual(command_frame("auto_drying", True, j12=True)[10:-1], bytes.fromhex("aa 01 9c 14 01"))
        self.assertEqual(command_frame("auto_drying", True)[10:-1], bytes.fromhex("aa 01 9c 04 01"))
        for key, value, payload in (("drying_program", 7, "9b 07"), ("emptying_mode", 3, "c7 03"),
                                    ("auto_empty_frequency", 0, "56 01 00")):
            self.assertEqual(command_frame(key, value, j12=True)[9:-1], bytes.fromhex("02 aa 01 "+payload))
        for key, value in (("drying_program", "air_6h"), ("drying_program", 4), ("emptying_mode", True),
                           ("emptying_mode", 0), ("auto_drying", 1), ("smart_auto_empty", True)):
            with self.assertRaises(EurekaCommandError):
                command_frame(key, value, j12=True)
        with self.assertRaises(EurekaCommandError):
            command_frame("emptying_mode", 2)
        self.assertEqual(command_frame("drying_program", "air_6h")[12:-1], b"\x9b\x07")

    def test_drying_and_emptying_unknowns(self):
        for code, legacy in ((5, "hot_2h"), (6, "hot_3h"), (7, "air_6h"), (8, None)):
            reply = build_frame(bytes([170, 1, 148, code, 0, 0]), 3)
            self.assertEqual(decode_drying_program(reply), legacy)
            self.assertEqual(decode_drying_program(reply, j12=True), code if legacy else None)
        with self.assertRaises(EurekaProtocolError):
            decode_drying_program(build_frame(bytes([170, 1, 148]), 3), j12=True)
        body = bytearray(60)
        body[:3] = bytes.fromhex("aa 01 01")
        for code in (0, 1, 2, 3, 4):
            body[59] = code
            reply = build_frame(body, 3)
            self.assertEqual(decode_status(reply, j12=True).emptying_mode, code if 1 <= code <= 3 else None)
            self.assertIsNone(decode_status(reply).emptying_mode)
        self.assertIsNone(decode_status(build_frame(body[:-1], 3), j12=True).emptying_mode)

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
