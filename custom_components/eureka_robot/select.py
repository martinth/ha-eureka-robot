"""Cleaning mode and water controls from vendor protocol tables."""

from homeassistant.components.select import SelectEntity
from homeassistant.core import callback
from homeassistant.exceptions import ServiceValidationError

from .coordinator import PREFERENCE_VALUES
from .entity import EurekaEntity, add_j12_preferences
from .protocol.commands import CLEAN_MODES, DRYING_PROGRAMS, J12_WASH_PRESETS, FREQUENCY_OPTIONS

MOP_WASH_OPTIONS = {"every_10_m2": 10, "every_12_m2": 12, "every_15_m2": 15}
PREFERENCES = {"mop_wash_area": MOP_WASH_OPTIONS, "auto_empty_frequency": FREQUENCY_OPTIONS, "tray_clean_frequency": FREQUENCY_OPTIONS, "drying_program": {key: key for key in DRYING_PROGRAMS}}


PARALLEL_UPDATES = 1
EMPTY_POSITION = "—"


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(
        [
            EurekaSelect(entry.runtime_data, entry, key)
            for key in ("clean_mode", "water_level")
        ]
        + [EurekaRoomSelect(entry.runtime_data, entry, "room")]
        + [EurekaPreferenceSelect(entry.runtime_data, entry, key, options)
           for key, options in ({"mop_wash_mode": J12_WASH_PRESETS} if entry.runtime_data.client.j12 else PREFERENCES).items()]
    )
    coordinator = entry.runtime_data
    if not coordinator.client.j12:
        return
    add_j12_preferences(entry, async_add_entities, PREFERENCE_VALUES,
                        lambda key: EurekaPreferenceSelect(coordinator, entry, key, PREFERENCE_VALUES[key]))
    count = 0

    @callback
    def add_positions():
        nonlocal count
        size = min(10, len(coordinator.rooms))
        if size > count:
            async_add_entities([EurekaOrderPosition(coordinator, entry, i) for i in range(count, size)])
            count = size

    add_positions()
    entry.async_on_unload(coordinator.async_add_listener(add_positions))


class EurekaOrderPosition(EurekaEntity, SelectEntity):
    """Edit a single position in the robot's saved sequence."""

    _attr_translation_key = "order_position"
    _attr_icon = "mdi:order-numeric-ascending"

    def __init__(self, coordinator, entry, index):
        super().__init__(coordinator, entry, f"order_position_{index + 1}")
        self.index = index
        self._attr_translation_placeholders = {"position": str(index + 1)}

    @property
    def available(self):
        c = self.coordinator
        return super().available and self.index < len(c.rooms) and c.can_edit_order

    def _labels(self):
        names = self.coordinator.room_names()
        if EMPTY_POSITION in names.values() or len(set(names.values())) != len(names):
            return {room: f"{name} ({room})" for room, name in names.items()}
        return names

    @property
    def options(self):
        return [EMPTY_POSITION, *self._labels().values()]

    @property
    def current_option(self):
        order = self.coordinator.client.selection
        if order is None:
            return None
        return self._labels().get(order[self.index]) if self.index < len(order) else EMPTY_POSITION

    async def async_select_option(self, option):
        c = self.coordinator
        if not self.available:
            raise ServiceValidationError("Room ordering requires a docked, idle J12")
        order = list(c.client.selection)
        expected = (c.room_history.map_id, sorted(c.rooms), order.copy())
        if option == EMPTY_POSITION:
            if self.index >= len(order):
                return
            order.pop(self.index)
        else:
            matches = [i for i, label in self._labels().items() if label == option]
            if len(matches) != 1:
                raise ServiceValidationError("Select a current room with a unique label")
            room = matches[0]
            if room in order:
                order.remove(room)
            elif len(order) >= 10:
                raise ServiceValidationError("Remove a room first. The J12 supports ten positions")
            order.insert(self.index, room)
        await c.set_room_order(order, expected=expected)


class EurekaSelect(EurekaEntity, SelectEntity):
    def __init__(self, coordinator, entry, key):
        super().__init__(coordinator, entry, key)
        self.key = key
        self._attr_translation_key = key

    @property
    def options(self):
        if self.key == "clean_mode":
            return list(CLEAN_MODES)
        return (
            [str(n) for n in range(1, 31)]
            if self.coordinator.data.water >= 100
            else ["off", "low", "normal", "high"]
        )

    @property
    def current_option(self):
        status = self.coordinator.data
        if self.key == "clean_mode":
            return next(
                (k for k, v in CLEAN_MODES.items() if v == status.mop_mode), None
            )
        if status.water >= 100:
            return str(status.water - 100) if 101 <= status.water <= 130 else None
        return (
            ["off", "low", "normal", "high"][status.water]
            if 0 <= status.water <= 3
            else None
        )

    async def async_select_option(self, option):
        if self.key == "clean_mode":
            await self.coordinator.command("mode", option)
        else:
            value = (
                int(option) + 100
                if self.coordinator.data.water >= 100
                else ["off", "low", "normal", "high"].index(option)
            )
            await self.coordinator.command("water", value)


class EurekaRoomSelect(EurekaEntity, SelectEntity):
    """Pick one room for the Clean room button, to learn which ID is which."""

    _attr_translation_key = "room"
    _attr_icon = "mdi:floor-plan"

    @property
    def options(self):
        return list(self.coordinator.room_names().values())

    @property
    def current_option(self):
        return self.coordinator.room_names().get(self.coordinator.selected_room)

    async def async_select_option(self, option):
        self.coordinator.selected_room = next(
            room for room, name in self.coordinator.room_names().items() if name == option
        )
        self.async_write_ha_state()


class EurekaPreferenceSelect(EurekaEntity, SelectEntity):
    """Persistent settings read back from the official local protocol."""
    def __init__(self, coordinator, entry, key, options):
        super().__init__(coordinator, entry, key)
        self.key = key
        self._attr_translation_key = key
        self._values = options
        if coordinator.client.j12 and key == "auto_empty_frequency":
            self._attr_translation_key = "j12_auto_empty_frequency"
        self._attr_options = list(options)

    @property
    def current_option(self):
        if self.key == "fine_mopping":
            value = self.coordinator.fine_mopping
        elif self.key == "drying_program":
            value = self.coordinator.drying_program
        elif self.key == "mop_wash_mode":
            value = self.coordinator.mop_wash
        elif self.key == "mop_wash_area":
            value = self.coordinator.mop_wash[1] if self.coordinator.mop_wash else None
        else:
            value = getattr(self.coordinator.data, self.key)
        return next((k for k, v in self._values.items() if v == value), None)

    @property
    def available(self):
        return super().available and self.current_option is not None

    async def async_select_option(self, option):
        await self.coordinator.command(self.key, self._values[option])
