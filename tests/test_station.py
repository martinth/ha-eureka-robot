"""Synthetic station replies. No station actions are sent."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components/eureka_robot"))
from protocol.commands import command_frame
from protocol.errors import EurekaCommandError, EurekaProtocolError
from protocol.frame import build_frame
from protocol.status import (
    STATION_FAULTS, WATER_SHORTAGE, decode_drying_program, decode_mop_wash, decode_status,
)


class StationTests(unittest.TestCase):
    def test_j12_wash_frames_are_model_specific(self):
        for values in ((0, 14, 2, 24, 2), (0, 10, 3, 20, 3), (0, 8, 4, 16, 4)):
            frame = command_frame("mop_wash_mode", values, j12=True)
            self.assertEqual(frame[9:-1], bytes([2, 0xAA, 1, 0x59, *values]))
            with self.assertRaises(EurekaCommandError):
                command_frame("mop_wash_mode", values)
        with self.assertRaises(EurekaCommandError):
            command_frame("mop_wash_mode", (0, 10, 3, 20, 4), j12=True)

    def test_drying_program_and_unknown_code(self):
        for code, expected in [(5, "hot_2h"), (6, "hot_3h"), (7, "air_6h"), (255, None)]:
            frame = build_frame(bytes([0xAA, 1, 0x94, code, 0, 0]), 3)
            self.assertEqual(decode_drying_program(frame), expected)

    def test_unknown_wash_area_is_readable_but_not_writable(self):
        values = (0, 8, 3, 10, 2)
        frame = build_frame(bytes([0xAA, 1, 0x93, *values]), 3)
        self.assertEqual(decode_mop_wash(frame), values)
        with self.assertRaises(EurekaCommandError):
            command_frame("mop_wash", values)
        for area in (10, 12, 15):
            settings = (0, area, 3, 10, 3)
            self.assertEqual(command_frame("mop_wash", settings)[13:-1], bytes(settings))

    def test_invalid_station_replies(self):
        for decode, body in (
            (decode_drying_program, bytes.fromhex("aa 01 94 05")),
            (decode_mop_wash, bytes.fromhex("aa 01 93 00 0a 03 0a 03")),
        ):
            frame = build_frame(body, 3)
            for bad in (build_frame(body[:-1], 3), build_frame(body, 2),
                        frame[:-1] + bytes([frame[-1] ^ 1])):
                with self.assertRaises(EurekaProtocolError):
                    decode(bad)

    def test_fault_codes_and_short_status(self):
        body = bytearray(66)
        body[:4] = bytes.fromhex("aa 01 01 12")
        for code, expected in [(0, None), (0x6A, WATER_SHORTAGE), (0x98, "ff98"), (0xFE, "fffe")]:
            body[35] = code
            state = decode_status(build_frame(body, 3))
            self.assertEqual(state.station_fault, expected)
            self.assertIsNone(state.smart_auto_empty)
        self.assertEqual(STATION_FAULTS["ff98"], "waste_tank_full")
