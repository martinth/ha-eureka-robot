"""Stable device and entity identity survives host reconfiguration."""

from homeassistant.core import callback
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, J15
from .util import is_mac


def add_j12_preferences(entry, async_add_entities, keys, factory):
    """Wait for capabilities and a valid first reading, even after a failed startup query."""
    coordinator = entry.runtime_data
    pending = set(keys)

    @callback
    def discover():
        ready = [key for key in sorted(pending & coordinator.preferences)
                 if coordinator.preference_value(key) is not None]
        if ready:
            pending.difference_update(ready)
            async_add_entities([factory(key) for key in ready])

    discover()
    if pending:
        entry.async_on_unload(coordinator.async_add_listener(discover))


class EurekaEntity(CoordinatorEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator, entry, key):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_extra_state_attributes = {"eureka_role": key}
        model = entry.data.get("model", J15)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            connections={(CONNECTION_NETWORK_MAC, entry.unique_id)}
            if is_mac(entry.unique_id)
            else set(),
            name=f"Eureka {model}",
            manufacturer="Eureka",
            model=model,
        )
