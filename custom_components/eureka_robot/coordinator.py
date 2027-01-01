"""Poll local state and refresh optional room data without cloud access."""

import asyncio
import logging
import time
from datetime import timedelta

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import area_registry as ar, entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN
from .protocol.commands import CLEAN_MODES, FAN_LEVELS, DRYING_PROGRAMS, J12_WASH_PRESETS, MOP_WASH_AREAS
from .protocol.commands import clean_rooms_frame, room_order_frame, FINE_MOPPING, CARPET_POLICY
from .protocol.commands import EMPTYING_MODES, FREQUENCY_OPTIONS, J12_DRYING_PROGRAMS
from .protocol.errors import EurekaCommandError, EurekaError, EurekaOutcomeUnknownError, EurekaProtocolError
from .protocol.status import WATER_SHORTAGE, Status
from .rooms import RoomHistory

_LOGGER = logging.getLogger(__name__)
_TIMING = logging.getLogger("custom_components.eureka_robot.timing")
STATION_ACTIONS = {"wash", "stop_washing", "station_clean", "empty", "dry", "stop_drying"}
J12_SETTINGS = {"mode": ("mop_mode", CLEAN_MODES), "fan": ("fan", FAN_LEVELS), "water": ("water", None)}
RECHECK_INTERVAL = 2
RECHECK_ATTEMPTS = 15
PREFERENCE_VALUES = {
    "fine_mopping": FINE_MOPPING, "carpet_policy": CARPET_POLICY,
    "drying_program": J12_DRYING_PROGRAMS, "auto_empty_frequency": FREQUENCY_OPTIONS,
    "emptying_mode": EMPTYING_MODES,
}
DRYING_SETTINGS = {"auto_drying", "drying_program"}
EMPTYING_SETTINGS = {"auto_empty_frequency", "emptying_mode"}


def order_store(hass, entry):
    return Store(hass, 1, f"{DOMAIN}.order.{entry.entry_id}", atomic_writes=True)


def _order_ready(status):
    return (status.work_status in (2, 4, 18) and status.has_task is False
            and status.station_status in (0, 1, 4, 5, 7, 8)
            and not status.robot_fault and not status.station_fault)


def _room_settings(status):
    water = status.water - 100 if status.water >= 100 else status.water
    return dict(mode=status.mop_mode, fan=status.fan, water=water)


class EurekaCoordinator(DataUpdateCoordinator[Status]):
    def __init__(self, hass, entry, client):
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=timedelta(seconds=10),
        )
        self.client = client
        self.pending_order = None
        if client.j12:
            self.order_store = order_store(hass, entry)
        self._write_lock = asyncio.Lock()
        self._room_interrupt = None
        self._poll_lock = asyncio.Lock()
        self.failures = 0
        self.rooms = {}
        self.room_history = RoomHistory(hass, entry) if client.j12 else None
        self.room_warnings = False
        self.selected_room = None
        self._rooms_updated = 0.0
        self._settings_updated = 0.0
        self.preferences = set()
        self._capabilities_loaded = False
        self.fine_mopping = None
        self._wash_updated = 0.0
        self.drying_program = None
        self.mop_wash = None
        self.cloud = None
        labels = entry.options.get("room_names", entry.data.get("room_names", {}))
        self.app_room_names = {int(k): v for k, v in labels.items()}

    async def _async_update_data(self):
        if self.client.j12:
            async with self._poll_lock:
                return await self._poll()
        return await self._poll()

    async def _poll(self):
        try:
            status = await self.client.status()
        except EurekaError as err:
            self.failures += 1
            if self.failures >= 3 or self.data is None:
                raise UpdateFailed(str(err)) from err
            return self.data
        self.failures = 0
        previous_room_refresh = self._rooms_updated
        if self.pending_order and not self.pending_order.get("rejected") and _order_ready(status):
            try:
                await self._restore_order()
            except (EurekaError, HomeAssistantError) as err:
                _LOGGER.warning("J12 room order restoration incomplete: %s", err)
        if self.client.j12 and _order_ready(status) and time.monotonic() - self._settings_updated >= 60:
            self._settings_updated = time.monotonic()
            try:
                if not self._capabilities_loaded:
                    self.preferences.update(await self.client.cleaning_preferences())
                    self._capabilities_loaded = True
            except EurekaError:
                _LOGGER.debug("Optional J12 capability query unavailable")
            for key in ("fine_mopping", "drying_program"):
                if key in self.preferences:
                    try:
                        setattr(self, key, await getattr(self.client, key)())
                    except EurekaError:
                        setattr(self, key, None)
                        _LOGGER.debug("Optional J12 %s query unavailable", key)
        # The J12 panel uses a model flag for dust collection, not a capability bit.
        # Require both valid device fields; never assume the panel's default preset.
        if self.client.j12 and (
            status.emptying_mode is not None and status.auto_empty_frequency is not None
        ):
            self.preferences.update(EMPTYING_SETTINGS)
        if not self.client.j12 and status.auto_drying is not None and time.monotonic() - self._settings_updated >= 60:
            self._settings_updated = time.monotonic()
            try:
                value = await self.client.drying_program()
                self.drying_program = value if value in DRYING_PROGRAMS else None
            except EurekaError:
                self.drying_program = None
                _LOGGER.debug("Optional drying settings query unavailable")
        if not self._wash_updated or time.monotonic() - self._wash_updated >= 60:
            self._wash_updated = time.monotonic()
            try:
                value = await self.client.mop_wash()
                valid = value in J12_WASH_PRESETS.values() if self.client.j12 else _valid_mop_wash(value)
                self.mop_wash = value if valid else None
            except EurekaError:
                self.mop_wash = None
                _LOGGER.debug("Optional mop wash settings query unavailable")
        finished = (
            self.data is not None
            and self.data.has_task is True
            and status.has_task is False
            and previous_room_refresh == self._rooms_updated
        )
        if time.monotonic() - self._rooms_updated >= (60 if self.client.j12 else 600) or finished:
            self._rooms_updated = time.monotonic()
            try:
                if self.client.j12:
                    await self._refresh_rooms()
                else:
                    self.rooms = await self.client.rooms()
            except EurekaError:
                if not self.client.j12:
                    self.rooms = {}
                _LOGGER.debug("Optional local room query unavailable")
        self.update_interval = timedelta(
            seconds=3 if status.active or status.has_task else 10
        )
        return status

    def preference_value(self, key):
        if key in ("fine_mopping", "drying_program"):
            return getattr(self, key)
        return getattr(self.data, key)

    async def _set_preference(self, action, value):
        if action in PREFERENCE_VALUES:
            valid = type(value) is int and value in PREFERENCE_VALUES[action].values()
        else:
            valid = type(value) is bool
        if not valid:
            raise ServiceValidationError("Invalid J12 preference value")
        try:
            status = await self.client.status()
            self.async_set_updated_data(status)
            if not _order_ready(status):
                raise ServiceValidationError("Change cleaning preferences while docked and idle")
            if action in DRYING_SETTINGS | EMPTYING_SETTINGS and status.station_status in (4, 5):
                raise ServiceValidationError("Wait until the station finishes drying")
            if action in DRYING_SETTINGS:
                self.drying_program = await self.client.drying_program()
                self.async_update_listeners()
                if self.drying_program is None or status.auto_drying is None:
                    raise ServiceValidationError("Unknown J12 drying settings")
            if action in EMPTYING_SETTINGS and (status.emptying_mode is None or status.auto_empty_frequency is None):
                raise ServiceValidationError("Unknown J12 emptying settings")
            if action == "fine_mopping":
                self.fine_mopping = await self.client.fine_mopping()
                self.async_update_listeners()
            current = self.preference_value(action)
        except EurekaError as err:
            if action == "fine_mopping" or action in DRYING_SETTINGS:
                setattr(self, "fine_mopping" if action == "fine_mopping" else "drying_program", None)
                self._settings_updated = 0.0
                self.async_update_listeners()
            raise HomeAssistantError("Cannot verify current cleaning preferences") from err
        if current is None:
            raise ServiceValidationError("Unknown or conflicting J12 preference state")
        if current == value:
            return
        payload = (current, value) if action == "carpet_policy" else value
        if action in DRYING_SETTINGS:
            value = (value, self.drying_program) if action == "auto_drying" else (status.auto_drying, value)
        await self._verify_j12_write(action, value, self.client.command(action, payload))

    async def command(self, action, value=None):
        if self.client.j12:
            preference = action in self.preferences
            if not preference and action not in J12_SETTINGS and action not in {
                "mop_wash_mode", "start", "resume", "pause", "stop", "dock"
            }:
                raise ServiceValidationError("Unsupported J12 command")
            if self._write_lock.locked():
                if action not in ("stop", "dock", "pause") or self._room_interrupt is None or self._room_interrupt.is_set():
                    raise ServiceValidationError("J12 command in progress")
                self._room_interrupt.set()
            async with self._write_lock, self._poll_lock:
                if preference:
                    return await self._set_preference(action, value)
                if action == "mop_wash_mode":
                    if self.mop_wash is None or value not in J12_WASH_PRESETS.values():
                        raise ServiceValidationError("Unsupported or unavailable mop wash preset")
                elif action not in J12_SETTINGS:
                    try:
                        self.async_set_updated_data(await self.client.status())
                    except EurekaError as err:
                        raise HomeAssistantError("Cannot verify J12 state before command") from err
                    if action == "start" and self.data.has_task is not False:
                        raise ServiceValidationError("Cannot start: J12 is busy or its task state is unknown")
                    if action == "resume" and self.data.has_task is not True:
                        raise ServiceValidationError("No confirmed J12 task to resume")
                return await self._verify_j12_write(action, value, self.client.command(action, value))
        return await self._command(action, value)

    async def _verify_j12_write(self, action, value, write):
        """Send once. A positive or uncertain ACK still needs fresh status."""
        before = self.data
        try:
            await write
        except EurekaOutcomeUnknownError as err:
            _LOGGER.debug("J12 %s acknowledgement uncertain; checking status: %s", action, err)
        except EurekaError as err:
            raise HomeAssistantError(str(err)) from err
        if not await self._confirm_outcome(action, value, before):
            raise HomeAssistantError(f"J12 {action} unconfirmed; check robot before retrying")

    async def _command(self, action, value):
        if action in STATION_ACTIONS and self.data.activity != "docked":
            raise ServiceValidationError("Robot must be on the station")
        if action in {"volume", "carpet_boost", "auto_empty_frequency", "tray_clean_frequency", "auto_drying", "smart_auto_empty"} and getattr(self.data, action) is None:
            raise ServiceValidationError("Refresh settings before changing this preference")
        if action == "drying_program" and self.drying_program is None:
            raise ServiceValidationError("Drying program is unavailable; refresh settings first")
        if action == "mop_wash_area":
            if self.mop_wash is None:
                raise ServiceValidationError("Mop wash settings are unavailable; refresh settings first")
            action, value = "mop_wash", (self.mop_wash[0], value, *self.mop_wash[2:])
        if action == "tray_clean_frequency" and self.data.auto_drying is not True:
            raise ServiceValidationError("Enable automatic drying before changing tray cleaning frequency")
        before = self.data
        if action in ("drying_program", "auto_drying"):
            self._settings_updated = 0.0
        if action == "mop_wash":
            self._wash_updated = 0.0
        try:
            if value is None:
                await self.client.command(action)
            else:
                await self.client.command(action, value)
        except EurekaOutcomeUnknownError as err:
            if await self._confirm_outcome(action, value, before):
                return
            await self.async_request_refresh()
            raise HomeAssistantError(str(err)) from err
        except EurekaError as err:
            await self.async_request_refresh()
            raise HomeAssistantError(str(err)) from err
        await self.async_request_refresh()

    async def _confirm_outcome(self, action, value, before):
        """Confirm settings by value and operations by transition."""
        setting = J12_SETTINGS.get(action) if self.client.j12 else None
        if setting:
            field, codes = setting
            expected = codes[value] if codes else value
        delays = [0.4, 1, 1.5, 2] if self.client.j12 else [0, 1, 1]
        relocating = False
        reported = None
        try:
            async with asyncio.timeout(8) as deadline:
                for delay in delays:
                    if action == "rooms" and self._room_interrupt is not None:
                        try:
                            await asyncio.wait_for(self._room_interrupt.wait(), delay)
                        except TimeoutError:
                            pass
                        else:
                            raise HomeAssistantError("J12 room start confirmation interrupted; check robot")
                    elif delay:
                        await asyncio.sleep(delay)
                    try:
                        if action == "fine_mopping":
                            self.fine_mopping = reported = await self.client.fine_mopping()
                            self.async_update_listeners()
                            if reported == value:
                                return True
                            continue
                        if action == "mop_wash_mode":
                            reported = await self.client.mop_wash()
                            self.mop_wash = reported if reported in J12_WASH_PRESETS.values() else None
                            self._wash_updated = time.monotonic()
                            self.async_update_listeners()
                            _TIMING.debug("J12 mop wash requested=%s reported=%s", value, reported)
                            if reported == value:
                                return True
                            continue
                        after = await self.client.status()
                    except EurekaError:
                        continue
                    self.failures = 0
                    self.update_interval = timedelta(
                        seconds=3 if after.active or after.has_task else 10
                    )
                    self.async_set_updated_data(after)
                    if self.client.j12 and action in DRYING_SETTINGS:
                        try:
                            self.drying_program = await self.client.drying_program()
                        except EurekaError:
                            self.drying_program = None
                        self.async_update_listeners()
                        reported = (after.auto_drying, self.drying_program)
                        if reported == value:
                            return True
                        continue
                    # A J12 can spend ~20 s locating itself before the task flag appears.
                    if self.client.j12 and action == "rooms":
                        if after.robot_fault or after.station_fault or after.activity == "error":
                            return False
                        if after.work_status == 11 and not relocating:
                            relocating = True
                            delays.extend([2] * 15)
                            deadline.reschedule(asyncio.get_running_loop().time() + 30)
                    if self.client.j12 and action in self.preferences:
                        if getattr(after, action) == value:
                            return True
                    elif setting:
                        reported = getattr(after, field)
                        _TIMING.debug("J12 %s requested=%s reported=%s", action, expected, reported)
                        if reported == expected:
                            return True
                    elif _observed_transition(action, value, before, after):
                        _LOGGER.debug(
                            "Command %s verified by status transition",
                            action,
                        )
                        return True
        except TimeoutError:
            pass
        if self.client.j12 and action in DRYING_SETTINGS and reported is None:
            self.drying_program = None
            self.async_update_listeners()
        if action == "fine_mopping" and reported is None:
            self.fine_mopping = None
            self.async_update_listeners()
        if action == "mop_wash_mode" and reported is None:
            self.mop_wash = None
            self._wash_updated = 0.0
            self.async_update_listeners()
        if setting:
            current = next((name for name, code in codes.items() if code == reported), None) if codes else reported
            detail = (f"Robot still reports {str(current).replace('_', ' ')}."
                      if current is not None else f"No valid {action} readback. Check the robot before retrying.")
            raise HomeAssistantError(f"Could not confirm {action} {str(value).replace('_', ' ')}. {detail}")
        _LOGGER.debug(
            "Command %s could not be verified", action
        )
        return False

    async def recheck_water(self):
        """Clear a latched empty-tank alert after refilling.

        The station only re-reads the tank when it pumps water, so start a mop
        wash, wait for the alert to clear, then stop washing at once.
        """
        if self.data.activity != "docked":
            raise ServiceValidationError("Robot must be on the station")
        await self.command("wash")
        try:
            status = await self._wait_for_water_check()
        finally:
            await self.command("stop_washing")
        if status is None or status.station_fault == WATER_SHORTAGE:
            raise HomeAssistantError("Clean water tank still reports empty")

    async def _wait_for_water_check(self):
        status = None
        for _ in range(RECHECK_ATTEMPTS):
            try:
                status = await self.client.status()
            except EurekaError:
                await asyncio.sleep(RECHECK_INTERVAL)
                continue
            self.async_set_updated_data(status)
            if status.station_fault != WATER_SHORTAGE:
                return status
            await asyncio.sleep(RECHECK_INTERVAL)
        return status

    async def refresh_rooms(self):
        """Refresh from the options flow without racing polling or room commands."""
        async with self._poll_lock:
            await self._refresh_rooms()
            self.async_update_listeners()

    async def _refresh_rooms(self, *, verify_order=False):
        try:
            map_id = await self.client.active_map()
            rooms = await self.client.rooms()
            if not rooms:
                # Require a second valid empty reply before retiring every label.
                if await self.client.rooms():
                    raise EurekaProtocolError("Inconsistent J12 room lists")
            if verify_order:
                order = self.client.selection
                if not rooms or order is None or len(order) > 10 or await self.client.order_enabled() != bool(order):
                    raise EurekaProtocolError("Cannot verify J12 room ranks and order switch")
                status = await self.client.status()
                if not _order_ready(status):
                    raise ServiceValidationError("Room ordering requires a docked, idle J12")
            if await self.client.active_map() != map_id:
                raise EurekaProtocolError("No stable J12 room list")
        except EurekaError:
            self.client.selection = None
            raise
        await self._accept_rooms(map_id, rooms)
        if verify_order:
            return (map_id, sorted(rooms)), order, status

    async def _accept_rooms(self, map_id, rooms):
        history = self.room_history
        changed = history.map_id != str(map_id) or self.rooms.keys() != rooms.keys()
        await history.observe(map_id, rooms)
        if changed:
            self.selected_room = None
            if self.room_warnings:
                history.warn()
        self.rooms = rooms
        self.app_room_names = history.labels()
        self._rooms_updated = time.monotonic()

    def room_names(self):
        """Room labels: HA area the user mapped > name set in the app > "Room N"."""
        names = {room: self.app_room_names.get(room) or f"Room {room}" for room in self.rooms}
        registry = er.async_get(self.hass)
        entity_id = registry.async_get_entity_id(
            "vacuum", DOMAIN, f"{self.config_entry.entry_id}_vacuum"
        )
        entry = registry.async_get(entity_id) if entity_id else None
        mapping = (entry.options.get("vacuum", {}).get("area_mapping") or {}) if entry else {}
        areas = ar.async_get(self.hass)
        for area_id, segments in mapping.items():
            if (area := areas.async_get_area(area_id)) is None:
                continue
            for segment in segments:
                if segment.isdigit() and int(segment) in names:
                    names[int(segment)] = area.name
        # Two rooms mapped to one area stay distinguishable.
        counts = {}
        for name in names.values():
            counts[name] = counts.get(name, 0) + 1
        return {
            room: f"{name} ({room})" if counts[name] > 1 else name
            for room, name in names.items()
        }

    async def _read_order(self):
        return await self._refresh_rooms(verify_order=True)

    async def _save_order(self, pending):
        if pending:
            await self.order_store.async_save(pending)
            if await self.order_store.async_load() != pending:
                raise HomeAssistantError("Could not save J12 room order recovery data")
        else:
            await self.order_store.async_remove()
        self.pending_order = pending

    async def _replace_order(self, context, old, target, status):
        # Omitted rooms keep stale ranks unless we clear them first.
        steps = [[], target] if target and set(old) - set(target) else [target]
        for rooms in steps:
            try:
                await self.client.set_room_order(context[0], rooms, **_room_settings(status))
            except EurekaOutcomeUnknownError:
                pass  # Only fresh ranks and switch state confirm a write.
            actual, order, status = await self._read_order()
            if actual != context or order != rooms:
                raise HomeAssistantError("J12 room order unconfirmed; check the app")
        return status

    async def _restore_order(self):
        pending = self.pending_order
        context, current, status = await self._read_order()
        if context != (pending["map"], pending["ids"]) or current not in pending["expected"] + [pending["previous"]]:
            _LOGGER.warning("Skipping J12 restoration: map or order changed")
            await self._save_order(None)
            return
        if current != pending["previous"]:
            if pending["previous"] and set(current) - set(pending["previous"]):
                await self._save_order({**pending, "expected": [current, []]})
            try:
                await self._replace_order(context, current, pending["previous"], status)
            except EurekaCommandError:
                # Keep the original ranks for diagnosis, but don't repeat a rejection.
                await self._save_order({**self.pending_order, "rejected": True})
                raise
        await self._save_order(None)

    @property
    def can_edit_order(self):
        return (self.client.selection is not None and _order_ready(self.data)
                and (not self.pending_order or self.pending_order.get("rejected", False)))

    async def set_room_order(self, rooms, *, repeats=None, restore_order=False, expected=None):
        """Persist a sequence or verify it and launch exactly one room job."""
        if not self.client.j12:
            raise ServiceValidationError("Room ordering requires a J12")
        # A poll may already hold new ranks while still verifying the active map.
        if expected is not None and self._poll_lock.locked():
            raise ServiceValidationError("Room refresh in progress. Try again shortly")
        if self._write_lock.locked():
            raise ServiceValidationError("J12 command in progress")
        async with self._write_lock, self._poll_lock:
            if self.pending_order and (repeats is not None or not self.pending_order.get("rejected")):
                raise ServiceValidationError("Previous J12 room order restoration pending")
            try:
                context, old, status = await self._read_order()
                if expected is not None and expected != (str(context[0]), context[1], old):
                    raise ServiceValidationError("Map or room order changed. Review the current order")
                if any(room not in self.rooms for room in rooms):
                    raise ServiceValidationError("Select rooms from the current local room list")
                settings = _room_settings(status)
                room_order_frame(context[0], rooms, **settings)
                if self.pending_order:
                    await self._save_order(None)
                if repeats is not None:
                    clean_rooms_frame(rooms, repeats, j12=True, **settings)
                if old != rooms:
                    pending = dict(map=context[0], ids=context[1], previous=old, expected=[rooms])
                    clearing = rooms and set(old) - set(rooms)
                    if clearing:
                        await self._save_order({**pending, "expected": [[], rooms]})
                    elif restore_order:
                        await self._save_order(pending)
                    status = await self._replace_order(context, old, rooms, status)
                    if clearing:
                        await self._save_order(pending if restore_order else None)
                self.async_set_updated_data(status)
                if repeats is not None:
                    await self._start_rooms(rooms, repeats)
            except EurekaError as err:
                raise HomeAssistantError(str(err)) from err
            finally:
                self.async_update_listeners()

    async def clean_rooms(self, rooms, repeats, *, from_selector=False):
        if self.client.j12:
            if self._write_lock.locked():
                raise ServiceValidationError("J12 command in progress")
            async with self._write_lock, self._poll_lock:
                return await self._clean_rooms(rooms, repeats, from_selector=from_selector)
        return await self._clean_rooms(rooms, repeats)

    async def _clean_rooms(self, rooms, repeats, *, from_selector=False):
        if self.client.j12:
            try:
                await self._refresh_rooms()
                self.async_set_updated_data(await self.client.status())
            except EurekaError as err:
                raise HomeAssistantError("Cannot verify J12 rooms and state") from err
            if from_selector and rooms != [self.selected_room]:
                raise ServiceValidationError("Room selection changed. Pick a room again")
            if self.data.has_task is not False or self.data.work_status not in (2, 4, 7, 10, 18) or self.data.station_status not in (0, 1, 4, 5, 7, 8):
                raise ServiceValidationError("J12 is busy or its task state is unknown")
        if not self.rooms or any(room not in self.rooms for room in rooms):
            raise ServiceValidationError("Select rooms from the current local room list")
        await self._start_rooms(rooms, repeats)

    async def _start_rooms(self, rooms, repeats):
        status = self.data
        if status.mop_mode is None or status.mop_mode not in range(4):
            raise ServiceValidationError("Choose a supported cleaning mode first")
        write = self.client.clean_rooms(rooms, repeats, **_room_settings(status))
        if self.client.j12:
            self._room_interrupt = asyncio.Event()
            try:
                return await self._verify_j12_write("rooms", None, write)
            finally:
                self._room_interrupt = None
        try:
            await write
        except EurekaError as err:
            await self.async_request_refresh()
            raise HomeAssistantError(str(err)) from err
        await self.async_request_refresh()


def _valid_mop_wash(value):
    return (
        isinstance(value, tuple)
        and len(value) == 5
        and all(type(v) is int for v in value)
        and value[1] in MOP_WASH_AREAS
    )


def _observed_transition(action, value, before, after):
    """Require a new reported target state, not a pre-existing condition."""

    if action not in ("fan", "water", "mode") and (
        after.activity == "error" or after.robot_fault or after.station_fault
    ):
        return False

    def target(status):
        if action == "rooms":
            return status.has_task is True or status.work_status == 5 or status.station_status in (2, 3)
        if action == "wash":
            return status.station_status == 3 or status.work_status in (13, 14)
        if action == "stop_washing":
            return status.station_status != 3 and status.work_status not in (13, 14)
        if action == "station_clean":
            return status.station_status == 9
        if action == "empty":
            return status.station_status == 10
        if action == "dry":
            return status.station_status in (4, 5) or status.work_status == 16
        if action in {"volume", "carpet_boost", "auto_empty_frequency", "tray_clean_frequency", "auto_drying", "smart_auto_empty"}:
            return getattr(status, action) == value
        if action == "fan":
            return status.fan == FAN_LEVELS.get(value)
        if action == "water":
            return status.water == value
        if action == "mode":
            return status.mop_mode == CLEAN_MODES.get(value)
        if action == "start":
            return status.has_task is True
        if action == "resume":
            return status.activity == "cleaning" and status.has_task is True
        if action == "pause":
            return status.activity == "paused"
        if action == "stop":
            return status.has_task is False and status.activity in ("idle", "docked")
        if action == "dock":
            return status.activity in ("returning", "docked")
        return False

    return not target(before) and target(after)
