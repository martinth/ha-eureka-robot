"""Poll local state and refresh optional room data without cloud access."""

import asyncio
import logging
import time
from datetime import timedelta

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import area_registry as ar, entity_registry as er
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN
from .protocol.commands import CLEAN_MODES, FAN_LEVELS, DRYING_PROGRAMS, J12_WASH_PRESETS, MOP_WASH_AREAS
from .protocol.errors import EurekaError, EurekaOutcomeUnknownError
from .protocol.status import WATER_SHORTAGE, Status

_LOGGER = logging.getLogger(__name__)
_TIMING = logging.getLogger("custom_components.eureka_robot.timing")
STATION_ACTIONS = {"wash", "stop_washing", "station_clean", "empty", "dry", "stop_drying"}
J12_SETTINGS = {"mode": ("mop_mode", CLEAN_MODES), "fan": ("fan", FAN_LEVELS), "water": ("water", None)}
RECHECK_INTERVAL = 2
RECHECK_ATTEMPTS = 15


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
        self._write_lock = asyncio.Lock()
        self._poll_lock = asyncio.Lock()
        self.failures = 0
        self.rooms = {}
        self.selected_room = None
        self._rooms_updated = 0.0
        self._settings_updated = 0.0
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
        )
        if time.monotonic() - self._rooms_updated >= (60 if self.client.j12 else 600) or finished:
            self._rooms_updated = time.monotonic()
            try:
                self.rooms = await self.client.rooms()
            except EurekaError:
                self.rooms = {}
                _LOGGER.debug("Optional local room query unavailable")
        self.update_interval = timedelta(
            seconds=3 if status.active or status.has_task else 10
        )
        return status

    async def command(self, action, value=None):
        if self.client.j12:
            if action not in J12_SETTINGS and action not in {"mop_wash_mode", "start", "resume", "pause", "stop", "dock"}:
                raise ServiceValidationError("Unsupported J12 command")
            if self._write_lock.locked():
                raise ServiceValidationError("J12 command in progress")
            async with self._write_lock, self._poll_lock:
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
        delays = (0.4, 1, 1.5, 2) if self.client.j12 else (0, 1, 1)
        reported = None
        try:
            async with asyncio.timeout(8):
                for delay in delays:
                    if delay:
                        await asyncio.sleep(delay)
                    try:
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
                    if setting:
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

    async def clean_rooms(self, rooms, repeats):
        if self.client.j12:
            if self._write_lock.locked():
                raise ServiceValidationError("J12 command in progress")
            async with self._write_lock, self._poll_lock:
                return await self._clean_rooms(rooms, repeats)
        return await self._clean_rooms(rooms, repeats)

    async def _clean_rooms(self, rooms, repeats):
        if self.client.j12:
            try:
                self.rooms = await self.client.rooms()
                self.async_set_updated_data(await self.client.status())
            except EurekaError as err:
                raise HomeAssistantError("Cannot verify J12 rooms and state") from err
            if self.data.has_task is not False or self.data.work_status not in (2, 4, 7, 10, 18) or self.data.station_status not in (0, 1, 4, 5, 7, 8):
                raise ServiceValidationError("J12 is busy or its task state is unknown")
        if not self.rooms or any(room not in self.rooms for room in rooms):
            raise ServiceValidationError("Select rooms from the current local room list")
        status = self.data
        if status.mop_mode is None or status.mop_mode not in range(4):
            raise ServiceValidationError("Choose a supported cleaning mode first")
        water = status.water - 100 if status.water >= 100 else status.water
        write = self.client.clean_rooms(rooms, repeats, mode=status.mop_mode, fan=status.fan, water=water)
        if self.client.j12:
            return await self._verify_j12_write("rooms", None, write)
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
