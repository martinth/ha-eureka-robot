"""Exercise the HA coordinator against a loopback robot, with no live devices."""

import asyncio
import tempfile
import time
import unittest
from importlib.util import find_spec
from unittest.mock import AsyncMock, Mock, patch

if find_spec("homeassistant") is None:
    raise unittest.SkipTest("Run with Home Assistant installed for coordinator tests")

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.eureka_robot.coordinator import EurekaCoordinator
from custom_components.eureka_robot.protocol.client import EurekaClient
from custom_components.eureka_robot.protocol.errors import EurekaConnectionError
from custom_components.eureka_robot.protocol.frame import build_frame
from custom_components.eureka_robot.protocol.status import decode_status
from custom_components.eureka_robot.protocol.transport import _J12_GAP
from custom_components.eureka_robot.rooms import RoomHistory
from custom_components.eureka_robot.select import EurekaOrderPosition
from custom_components.eureka_robot.entity import add_j12_preferences


def status(mode, *, fan=2, water=2, work=18, task=0):
    body = bytearray(66)
    body[:4] = bytes.fromhex("aa 01 01 12")
    body[34] = mode
    body[3], body[8], body[10], body[37] = work, fan, water, task
    return build_frame(body, 3)


MAP = build_frame(bytes.fromhex("aa 01 20 01 02 01 04 01 00"), 3)


def station(drying=True, frequency=1, preset=2, state=8):
    body = bytearray(status(0)[10:-1])
    body[28], body[36], body[56], body[59] = frequency, state, int(drying) << 4, preset
    return build_frame(body, 3)


class ModeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        config = self.enterContext(tempfile.TemporaryDirectory())
        hass = HomeAssistant(config)
        self.addAsyncCleanup(hass.async_stop, force=True)
        self.requests = []
        self.writes = []
        self.payloads = []
        self.sent = asyncio.Event()
        self.ack = b""
        self.replies = []
        server = await asyncio.start_server(self.robot, "127.0.0.1", 0)
        await self.enterAsyncContext(server)
        client = EurekaClient("127.0.0.1", j12=True)
        client.transport.port = server.sockets[0].getsockname()[1]
        self.entry = Mock(entry_id="lab", data={}, options={})
        self.coordinator = EurekaCoordinator(hass, self.entry, client)
        self.coordinator.data = decode_status(status(0))
        self.coordinator._rooms_updated = time.monotonic()
        self.coordinator._wash_updated = time.monotonic()
        self.coordinator._settings_updated = time.monotonic()

    async def test_room_changes_and_reused_id_survive_restart(self):
        c = self.coordinator
        self.entry.data["room_names"] = {"7": "Lab", "9": "Office"}
        await c._accept_rooms(2, {7: "", 9: ""})
        c.selected_room = 9
        await c._accept_rooms(2, {7: "", 12: ""})
        self.assertIsNone(c.selected_room)
        self.assertEqual(c.app_room_names, {7: "Lab"})
        self.assertEqual(c.room_history.changes(), {
            "map_changed": False, "added": [12], "removed": [9], "reused": [],
        })
        c.room_history = RoomHistory(c.hass, self.entry)
        await c._accept_rooms(2, {7: "", 9: ""})
        self.assertEqual(c.app_room_names, {7: "Lab"})
        self.assertEqual(c.room_history.changes()["reused"], [9])
        self.entry.options = c.room_history.options({"9": "New"})
        await c._accept_rooms(2, {7: "", 9: ""})
        self.assertFalse(any(c.room_history.changes().values()))
        self.assertEqual(c.app_room_names, {9: "New"})

    async def test_same_ids_on_other_map_have_independent_labels(self):
        c = self.coordinator
        self.entry.options = {"room_names": {"7": "Lab"}}
        await c._accept_rooms(2, {7: ""})
        c.selected_room = 7
        await c._accept_rooms(3, {7: ""})
        self.assertIsNone(c.selected_room)
        self.assertTrue(c.room_history.changes()["map_changed"])
        self.assertEqual(c.app_room_names, {})
        self.entry.options = c.room_history.options({"7": "Other"})
        await c._accept_rooms(2, {7: ""})
        self.assertEqual(c.app_room_names, {7: "Lab"})
        await c._accept_rooms(3, {7: ""})
        self.assertEqual(c.app_room_names, {7: "Other"})

    async def test_split_then_merge_back_preserves_original_labels(self):
        c = self.coordinator
        self.entry.data["room_names"] = {"7": "Lab", "9": "Office"}
        original = {7: "", 9: ""}
        await c._accept_rooms(2, original)
        await c._accept_rooms(2, {**original, 8: ""})
        self.assertEqual(c.room_history.changes()["added"], [8])
        self.assertNotIn(8, c.app_room_names)
        c.selected_room = 8
        await c._accept_rooms(2, original)
        self.assertIsNone(c.selected_room)
        self.assertFalse(any(c.room_history.changes().values()))
        self.assertEqual(c.app_room_names, {7: "Lab", 9: "Office"})

    async def test_room_failure_keeps_labels_and_does_not_send_stale_command(self):
        c = self.coordinator
        self.entry.data["room_names"] = {"7": "Lab"}
        await c._accept_rooms(2, {7: ""})
        c.selected_room = 7
        c.client.transport.attempts = 1
        c._rooms_updated = 0
        self.replies = [status(0), MAP, build_frame(bytes.fromhex("aa 01 28 00 00"), 3)]
        await c.async_refresh()
        self.assertEqual(c.app_room_names, {7: "Lab"})
        self.assertEqual(c.selected_room, 7)
        self.assertFalse(any(c.room_history.changes().values()))
        self.replies = [MAP, build_frame(bytes.fromhex("aa 01 28 01 00 09 01 02 02 00"), 3), MAP, status(0)]
        with self.assertRaisesRegex(HomeAssistantError, "current local room list"):
            await c.clean_rooms([7], 1)
        self.assertIsNone(c.selected_room)
        self.assertEqual(self.writes, [])

    async def test_room_warning_allows_current_ids(self):
        c = self.coordinator
        await c._accept_rooms(2, {7: ""})
        rooms = build_frame(bytes.fromhex("aa 01 28 01 00 09 01 02 02 00"), 3)
        self.replies = [MAP, rooms, MAP, status(0), status(0, work=5, task=1)]
        await c.clean_rooms([9], 1)
        self.assertEqual(c.room_history.changes()["removed"], [7])
        self.assertEqual(self.writes, [3])

    async def test_confirmed_empty_map_retires_labels(self):
        c = self.coordinator
        self.entry.data["room_names"] = {"7": "Lab"}
        await c._accept_rooms(2, {7: ""})
        c.selected_room = 7
        empty = build_frame(bytes.fromhex("aa 01 28 00 00"), 3)
        self.replies = [MAP, empty, empty, MAP]
        await c.refresh_rooms()
        self.assertEqual(c.rooms, {})
        self.assertIsNone(c.selected_room)
        await c._accept_rooms(2, {7: ""})
        self.assertEqual(c.app_room_names, {})
        self.assertEqual(c.room_history.changes()["reused"], [7])

    async def test_room_order_check_rejects_mid_read_map_change(self):
        self.order_reads([7])
        self.replies[-1] = build_frame(bytes.fromhex("aa 01 20 01 03 02 04 03 00"), 3)
        with self.assertRaisesRegex(HomeAssistantError, "stable J12"):
            await self.coordinator.set_room_order([7], repeats=1)
        self.assertEqual(self.writes, [])
        self.assertIsNone(self.coordinator.client.selection)

    async def test_room_button_rejects_stale_selection_on_map_switch(self):
        c = self.coordinator
        await c._accept_rooms(3, {7: ""})
        c.selected_room = 7
        rooms = build_frame(bytes.fromhex("aa 01 28 01 00 07 01 02 02 00"), 3)
        self.replies = [MAP, rooms, MAP, status(0)]
        with self.assertRaisesRegex(HomeAssistantError, "selection changed"):
            await c.clean_rooms([7], 1, from_selector=True)
        self.assertIsNone(c.selected_room)
        self.assertEqual(self.writes, [])

    def order_reads(self, *orders, map_id=2):
        self.enterContext(patch.dict(_J12_GAP, dict.fromkeys(_J12_GAP, 0)))
        floor = build_frame(bytes([170, 1, 32, 1, map_id, 1, 4, 1, 0]), 3)
        for order in orders:
            rooms = bytes([170, 1, 40, 2, 0]) + b"".join(
                bytes([k, 1, 2, 2, order.index(k)+1 if k in order else 0]) for k in (7, 9))
            self.replies.extend([floor, build_frame(rooms, 3),
                                 build_frame(bytes([170, 1, 42, int(bool(order))]), 3),
                                 status(0), floor])

    async def test_position_dropdown_saves_without_starting(self):
        c = self.coordinator
        self.entry.unique_id = None
        await c._accept_rooms(2, {7: "", 9: ""})
        c.client.selection = [7]
        first, second = [EurekaOrderPosition(c, self.entry, i) for i in range(2)]
        with patch.object(c, "room_names", return_value={7: "Lab", 9: "Office"}):
            self.assertEqual(second.current_option, "—")
            self.order_reads([7], [7, 9], [7, 9], [9, 7], [9, 7], [], [7], [7], [])
            await second.async_select_option("Office")
            await first.async_select_option("Office")
            self.assertEqual(second.current_option, "Lab")
            await first.async_select_option("—")
            self.assertEqual(first.current_option, "Lab")
            await first.async_select_option("—")
            self.assertEqual(c.client.selection, [])
            self.assertEqual(self.writes, [43] * 5)
            self.assertIsNone(c.pending_order)

    async def test_position_dropdown_rejects_stale_order_or_map(self):
        c = self.coordinator
        self.entry.unique_id = None
        await c._accept_rooms(2, {7: "", 9: ""})
        c.client.selection = [7]
        first = EurekaOrderPosition(c, self.entry, 0)
        with patch.object(c, "room_names", return_value={7: "—", 9: "— (7)"}):
            self.assertEqual(first.options, ["—", "— (7)", "— (7) (9)"])
            self.assertEqual(first.current_option, "— (7)")
        async with c._poll_lock:
            with self.assertRaisesRegex(HomeAssistantError, "refresh in progress"):
                await first.async_select_option("—")
        for map_id, previous in ((2, [7]), (3, [9])):
            self.assertEqual(c.client.selection, previous)
            self.order_reads([9], map_id=map_id)
            with self.assertRaisesRegex(HomeAssistantError, "Map or room order changed"):
                await first.async_select_option("—")
        self.assertEqual(self.writes, [])
        c.pending_order = {"previous": [7]}
        self.assertFalse(first.available)
        c.pending_order = None
        c.data = decode_status(status(0, work=5, task=1))
        self.assertFalse(first.available)

    async def test_position_dropdown_never_drops_a_room_at_limit(self):
        c = self.coordinator
        self.entry.unique_id = None
        await c._accept_rooms(2, dict.fromkeys(range(1, 12), ""))
        c.client.selection = list(range(1, 11))
        first = EurekaOrderPosition(c, self.entry, 0)
        with patch.object(c, "room_names", return_value={11: "Lab"}):
            with self.assertRaisesRegex(HomeAssistantError, "Remove a room first"):
                await first.async_select_option("Lab")
        self.assertEqual(self.requests, [])

    async def test_order_restore_after_reload_and_docking(self):
        c = self.coordinator
        self.order_reads([7], [], [9])
        self.replies.append(status(0, work=5, task=1))
        await c.set_room_order([9], repeats=2, restore_order=True)
        self.assertEqual(self.writes, [43, 43, 3])
        self.assertEqual(self.payloads[-1][3], 2)
        c.pending_order = await c.order_store.async_load()
        self.assertEqual(c.pending_order["previous"], [7])
        self.replies.extend([status(0, work=18, task=1), status(0)])
        self.order_reads([9], [], [7])
        await c.async_refresh()
        self.assertEqual(self.writes, [43, 43, 3])
        await c.async_refresh()
        self.assertEqual(self.writes, [43, 43, 3, 43, 43])
        self.assertIsNone(await c.order_store.async_load())
        self.assertEqual(c.client.selection, [7])

    async def test_order_mismatch_never_starts(self):
        self.order_reads([], [7])
        with self.assertRaisesRegex(HomeAssistantError, "unconfirmed"):
            await self.coordinator.set_room_order([9], repeats=1)
        self.assertEqual(self.writes, [43])

    async def test_order_disabled_with_ranks_blocks_changes(self):
        self.order_reads([7])
        self.replies[2] = build_frame(bytes.fromhex("aa 01 2a 00"), 3)
        with self.assertRaisesRegex(HomeAssistantError, "order switch"):
            await self.coordinator.set_room_order([9], repeats=1)
        self.assertEqual(self.writes, [])

    async def test_order_rejected_restore_is_not_replayed(self):
        c = self.coordinator
        await c._save_order(dict(map=2, ids=[7, 9], previous=[], expected=[[9]]))
        self.replies = [status(0)]
        self.order_reads([9])
        self.replies.append(status(0))
        self.ack = build_frame(bytes.fromhex("aa 01 2b 01"))
        await c.async_refresh()
        await c.async_refresh()
        self.assertTrue(c.pending_order["rejected"])
        self.assertEqual(self.writes, [43])

    async def test_order_storage_failure_prevents_writes(self):
        c = self.coordinator
        self.order_reads([7])
        c.order_store = AsyncMock()
        c.order_store.async_load.return_value = None
        with self.assertRaisesRegex(HomeAssistantError, "recovery data"):
            await c.set_room_order([9], repeats=1, restore_order=True)
        self.assertEqual(self.writes, [])

    async def test_order_recovery_after_interrupted_restore(self):
        c = self.coordinator
        await c._save_order(dict(map=2, ids=[7, 9], previous=[7], expected=[[9]]))
        self.order_reads([9], [])
        with patch.object(c.client, "set_room_order", side_effect=[None, EurekaConnectionError()]):
            with self.assertRaises(EurekaConnectionError):
                await c._restore_order()
        c.pending_order = await c.order_store.async_load()
        self.order_reads([], [7])
        await c._restore_order()
        self.assertEqual(self.writes, [43])
        self.assertEqual(c.client.selection, [7])
        self.assertIsNone(c.pending_order)

    async def test_order_map_change_cancels_restore(self):
        c = self.coordinator
        await c._save_order(dict(map=2, ids=[7, 9], previous=[7], expected=[[9]]))
        self.order_reads([9], map_id=3)
        await c._restore_order()
        self.assertIsNone(c.pending_order)
        self.assertEqual(self.writes, [])

    async def test_stop_interrupts_room_relocation(self):
        c = self.coordinator
        self.enterContext(patch.dict(_J12_GAP, dict.fromkeys(_J12_GAP, 0)))
        rooms = build_frame(bytes.fromhex("aa 01 28 01 00 07 01 02 02 00"), 3)
        self.replies = [MAP, rooms, MAP, status(1), status(1, work=11), status(1, work=11), status(1, work=7)]
        launch = asyncio.create_task(c.clean_rooms([7], 1))
        async with asyncio.timeout(3):
            while c.data.work_status != 11:
                await asyncio.sleep(.01)
            await c.command("stop")
        with self.assertRaisesRegex(HomeAssistantError, "interrupted"):
            await launch
        self.assertEqual(self.writes, [3, 1])

    async def test_order_manual_edit_wins(self):
        c = self.coordinator
        self.order_reads([], [9])
        self.replies.extend([status(0, work=5, task=1), status(0)])
        self.order_reads([7])
        self.replies.append(build_frame(bytes.fromhex("aa 01 28 02 00 07 01 02 02 01 09 01 02 02 00"), 3))
        await c.set_room_order([9], repeats=1, restore_order=True)
        await c.async_refresh()
        self.assertIsNone(c.pending_order)
        self.assertEqual(self.writes, [43, 3])

    async def test_order_keep_and_standalone_clear(self):
        c = self.coordinator
        self.order_reads([7], [], [], [9])
        self.replies.append(status(0, work=5, task=1))
        await c.set_room_order([])
        self.assertEqual(self.writes, [43])
        await c.set_room_order([9], repeats=1, restore_order=False)
        self.assertIsNone(c.pending_order)
        self.assertEqual(self.writes, [43, 43, 3])

    async def test_station_discovery_needs_valid_status_but_dust_has_no_capability_bit(self):
        c = self.coordinator
        c._settings_updated = 0
        self.replies = [station(preset=0), build_frame(bytes.fromhex("aa 01 59 00"), 3), station()]
        await c.async_refresh()
        self.assertEqual(c.preferences, set())
        await c.async_refresh()
        self.assertEqual(c.preferences, {"auto_empty_frequency", "emptying_mode"})
        with self.assertRaisesRegex(HomeAssistantError, "Unsupported"):
            await c.command("auto_drying", False)
        self.assertEqual(self.writes, [])

    async def test_j12_drying_missing_ack_requires_program_and_switch(self):
        c = self.coordinator
        c.preferences = {"auto_drying", "drying_program"}
        hot = build_frame(bytes.fromhex("aa 01 94 06"), 3)
        cold = build_frame(bytes.fromhex("aa 01 94 07"), 3)
        self.replies = [station(), hot, station(False), cold, station(False), hot]
        await c.command("auto_drying", False)
        self.assertEqual(self.payloads, [bytes.fromhex("9c 14 00")])
        self.assertEqual(c.drying_program, 6)
        self.assertFalse(c.data.auto_drying)
        self.replies = [station(), hot, station(), cold]
        await c.command("drying_program", 7)
        self.assertEqual(self.writes, [0x9c, 0x9b])
        self.assertEqual(c.drying_program, 7)

    async def test_j12_drying_failed_readback_preserves_fresh_toggle(self):
        c = self.coordinator
        c.preferences = {"auto_drying", "drying_program"}
        self.replies = [station(), build_frame(bytes.fromhex("aa 01 94 05"), 3)]
        self.replies += [station(False), build_frame(bytes.fromhex("aa 01 94"), 3)] * 4
        with self.assertRaisesRegex(HomeAssistantError, "unconfirmed"):
            await c.command("auto_drying", False)
        self.assertFalse(c.data.auto_drying)
        self.assertIsNone(c.drying_program)
        self.assertEqual(self.writes, [0x9c])

    async def test_emptying_guard_and_rejection(self):
        c = self.coordinator
        c.preferences = {"auto_empty_frequency", "emptying_mode"}
        self.replies = [station(state=10), station(state=4), station(preset=0), station()]
        for _ in range(3):
            with self.assertRaises(HomeAssistantError):
                await c.command("auto_empty_frequency", 3)
        self.assertEqual(self.writes, [])
        self.ack = build_frame(bytes.fromhex("aa 01 c7 01"))
        with self.assertRaisesRegex(HomeAssistantError, "rejected"):
            await c.command("emptying_mode", 3)
        self.assertEqual(self.writes, [0xc7])

    async def test_j12_emptying_frequency_without_ack_keeps_preset(self):
        c = self.coordinator
        c.preferences = {"auto_empty_frequency", "emptying_mode"}
        self.replies = [station(preset=3), station(frequency=0, preset=3)]
        await c.command("auto_empty_frequency", 0)
        self.assertEqual(self.payloads, [bytes.fromhex("56 01 00")])
        self.assertEqual(c.data.auto_empty_frequency, 0)
        self.assertEqual(c.data.emptying_mode, 3)

    async def test_drying_invalid_program_blocks_switch(self):
        c = self.coordinator
        c.preferences = {"auto_drying", "drying_program"}
        c.drying_program = 5
        self.replies = [station(), build_frame(bytes.fromhex("aa 01 94 ff"), 3)]
        with self.assertRaisesRegex(HomeAssistantError, "Unknown J12 drying"):
            await c.command("auto_drying", False)
        self.assertIsNone(c.drying_program)
        self.assertEqual(self.writes, [])

    async def test_delayed_preference_discovery_requires_a_valid_reading(self):
        c = self.coordinator
        self.entry.runtime_data = c
        added = []
        add_j12_preferences(self.entry, added.extend, ("fine_mopping", "carpet_boost"), str)
        self.addCleanup(self.entry.async_on_unload.call_args.args[0])
        self.assertEqual(added, [])
        c.preferences = {"fine_mopping"}
        c.async_update_listeners()
        self.assertEqual(added, [])
        c.fine_mopping = 2
        c.async_update_listeners()
        c.async_update_listeners()
        self.assertEqual(added, ["fine_mopping"])

    async def test_preference_writes_require_capability_and_idle_status(self):
        c = self.coordinator
        with self.assertRaisesRegex(HomeAssistantError, "Unsupported"):
            await c.command("enhanced_avoidance", True)
        c.preferences = {"enhanced_avoidance"}
        self.replies = [status(0, task=1), status(0, work=5), status(0, task=255)]
        for _ in range(3):
            with self.assertRaisesRegex(HomeAssistantError, "docked and idle"):
                await c.command("enhanced_avoidance", True)
        self.assertEqual(self.writes, [])

    async def test_fine_mopping_missing_ack_and_rejection(self):
        c = self.coordinator
        c.preferences = {"fine_mopping"}
        deep = build_frame(bytes.fromhex("aa 01 aa 02"), 3)
        daily = build_frame(bytes.fromhex("aa 01 aa 01"), 3)
        self.replies = [status(0), deep, daily, status(0), daily]
        await c.command("fine_mopping", 1)
        self.assertEqual(c.fine_mopping, 1)
        self.ack = build_frame(bytes.fromhex("aa 01 c9 01"))
        with self.assertRaisesRegex(HomeAssistantError, "rejected"):
            await c.command("fine_mopping", 2)
        self.assertEqual(self.writes, [0xc9, 0xc9])
        self.assertEqual(c.fine_mopping, 1)

    async def test_skip_optional_preferences_during_task_and_clear_invalid_fine_mode(self):
        c = self.coordinator
        c._settings_updated = 0
        self.replies = [status(0, work=5, task=1)]
        await c.async_refresh()
        self.assertEqual(self.requests, [1])
        c.preferences = {"fine_mopping"}
        c.fine_mopping = 2
        self.replies = [status(0), build_frame(bytes.fromhex("aa 01 aa 00"), 3)]
        with self.assertRaisesRegex(HomeAssistantError, "Cannot verify"):
            await c.command("fine_mopping", 1)
        self.assertIsNone(c.fine_mopping)
        self.assertEqual(self.writes, [])

    async def test_carpet_policy_verifies_both_flags_without_repeating_write(self):
        c = self.coordinator
        c.preferences = {"carpet_policy"}
        def carpet(adaptive, always):
            body = bytearray(status(0)[10:-1])
            body[50], body[65] = adaptive, always
            return build_frame(body, 3)
        conflict = carpet(16, 4)
        self.replies = [conflict, carpet(16, 0), conflict, carpet(0, 4)]
        with self.assertRaisesRegex(HomeAssistantError, "conflicting"):
            await c.command("carpet_policy", 0)
        await c.command("carpet_policy", 35)
        self.assertEqual(c.data.carpet_policy, 35)
        self.assertEqual(self.payloads, [bytes.fromhex("9c 23 01")])

    async def test_wash_preset_without_ack_checks_all_fields(self):
        self.coordinator.mop_wash = (0, 14, 2, 24, 2)
        target = (0, 10, 3, 20, 3)
        self.replies = [build_frame(bytes([0xAA, 1, 0x93, *values]), 3)
                        for values in ((0, 10, 3, 24, 2), target)]
        await self.coordinator.command("mop_wash_mode", target)
        self.assertEqual(self.requests, [0x59, 0x93, 0x93])
        self.assertEqual(self.coordinator.mop_wash, target)

    async def test_unknown_wash_preset_disables_writes(self):
        self.coordinator._wash_updated = 0
        self.replies = [status(0), build_frame(bytes.fromhex("aa 01 93 00 0a 03 14 ff"), 3)]
        await self.coordinator.async_refresh()
        with self.assertRaisesRegex(HomeAssistantError, "unavailable"):
            await self.coordinator.command("mop_wash_mode", (0, 10, 3, 20, 3))
        self.assertEqual(self.writes, [])

    async def robot(self, reader, writer):
        try:
            header = await reader.readexactly(2)
            frame = header + await reader.readexactly(header[1] - 1)
            self.requests.append(frame[12])
            if frame[9] == 2:
                self.writes.append(frame[12])
                self.payloads.append(frame[12:-1])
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
        self.coordinator.client.transport.j12 = False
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

    async def test_missing_ack_fan_and_delayed_readback(self):
        self.replies = [status(0), status(0, fan=3)]
        await self.coordinator.command("fan", "high")
        self.assertEqual(self.coordinator.data.fan, 3)
        self.assertEqual(self.requests, [0x50, 1, 1])

    async def test_water_requires_fresh_value_even_if_already_set(self):
        self.ack = build_frame(bytes.fromhex("aa 01 51 00"))
        self.replies = [status(0, water=2)]
        await self.coordinator.command("water", 2)
        self.assertEqual(self.requests, [0x51, 1])

    async def test_numeric_water_without_ack(self):
        self.replies = [status(0, water=115)]
        await self.coordinator.command("water", 115)
        self.assertEqual(self.coordinator.data.water, 115)
        self.assertEqual(self.writes, [0x51])

    async def test_positive_ack_cannot_override_wrong_water(self):
        self.ack = build_frame(bytes.fromhex("aa 01 51 00"))
        self.replies = [status(0, water=0)] * 4
        with self.assertRaisesRegex(HomeAssistantError, "still reports 0"):
            await self.coordinator.command("water", 3)
        self.assertEqual(self.writes, [0x51])

    async def test_explicit_rejection_is_final(self):
        self.ack = build_frame(bytes.fromhex("aa 01 50 02"))
        with self.assertRaisesRegex(HomeAssistantError, "rejected"):
            await self.coordinator.command("fan", "normal")
        self.assertEqual(self.requests, [0x50])

    async def test_acknowledged_pause_needs_transition(self):
        self.ack = build_frame(bytes.fromhex("aa 01 01 00"))
        self.replies = [status(0, work=5, task=1), status(0, work=6, task=1)]
        await self.coordinator.command("pause")
        self.assertEqual(self.requests, [1, 1, 1])
        self.assertEqual(self.writes, [1])
        self.assertEqual(self.coordinator.data.activity, "paused")

    async def test_acknowledged_dock_without_transition(self):
        self.ack = build_frame(bytes.fromhex("aa 01 01 00"))
        self.replies = [status(0, work=5, task=1)] * 5
        with self.assertRaisesRegex(HomeAssistantError, "dock unconfirmed"):
            await self.coordinator.command("dock")
        self.assertEqual(self.writes, [1])

    async def test_busy_start_aborts_before_write(self):
        self.replies = [status(0, work=5, task=1)]
        with self.assertRaisesRegex(HomeAssistantError, "busy"):
            await self.coordinator.command("start")
        self.assertEqual(self.writes, [])

    async def test_room_start_with_uncertain_ack(self):
        self.ack = build_frame(bytes.fromhex("aa 01 03 01"))
        rooms = build_frame(bytes.fromhex("aa 01 28 01 00 07 01 02 02 00"), 3)
        self.replies = [MAP, rooms, MAP, status(0), status(0, work=5, task=1)]
        await self.coordinator.clean_rooms([7], 1)
        self.assertEqual(self.requests, [0x20, 0x28, 0x20, 1, 3, 1])
        self.assertEqual(self.writes, [3])

    async def test_room_launch_waits_through_relocation(self):
        rooms = build_frame(bytes.fromhex("aa 01 28 01 00 07 01 02 02 00"), 3)
        self.replies = [MAP, rooms, MAP, status(1)] + [status(1, work=11)] * 6 + [status(1, work=5, task=1)]
        await self.coordinator.clean_rooms([7], 1)
        self.assertEqual(self.writes, [3])
        self.assertEqual(self.coordinator.data.work_status, 5)

    async def test_ordered_rooms_ignore_app_selection_and_use_fresh_settings(self):
        rooms = build_frame(bytes.fromhex("aa 01 28 02 00 07 01 02 02 01 09 01 02 02 00"), 3)
        self.replies = [MAP, rooms, MAP, status(1, fan=3, water=1), status(1, work=5, task=1)]
        await self.coordinator.clean_rooms([9, 7], 1)
        self.assertEqual(self.coordinator.client.selection, [7])
        self.assertEqual(self.payloads, [bytes.fromhex(
            "03 02 09 01 01 00 03 01 00 00 00 00 07 01 01 00 03 01 00 00 00 00"
        ) + bytes(80)])

    async def test_missing_ack_lifecycle_uses_resume_and_never_restarts(self):
        cleaning = status(1, work=5, task=1)
        paused = status(1, work=6, task=1)
        idle = status(1, work=7)
        self.replies = [cleaning, paused, paused, cleaning, cleaning, idle, idle, status(1, work=1)]
        for action, expected in (("pause", "paused"), ("resume", "cleaning"),
                                 ("stop", "idle"), ("dock", "returning")):
            await self.coordinator.command(action)
            self.assertEqual(self.coordinator.data.activity, expected)
        self.assertEqual(self.payloads, [bytes([1, code]) for code in (5, 6, 7, 1)])

    async def test_concurrent_room_launches_send_one_write_without_ack(self):
        rooms = build_frame(bytes.fromhex("aa 01 28 01 00 07 01 02 02 00"), 3)
        self.replies = [MAP, rooms, MAP, status(1), status(1, work=5, task=1)]
        first = asyncio.create_task(self.coordinator.clean_rooms([7], 1))
        await asyncio.wait_for(self.sent.wait(), 3)
        with self.assertRaisesRegex(HomeAssistantError, "command in progress"):
            await self.coordinator.clean_rooms([7], 1)
        with self.assertRaisesRegex(HomeAssistantError, "command in progress"):
            await self.coordinator.command("start")
        await first
        self.assertEqual(self.writes, [3])
        self.assertEqual(self.coordinator.data.activity, "cleaning")
