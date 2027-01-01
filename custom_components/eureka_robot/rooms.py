"""Local J12 map review. Room numbers are only meaningful within a map."""

from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store

from .const import DOMAIN


def room_store(hass, entry):
    return Store(hass, 1, f"{DOMAIN}.rooms.{entry.entry_id}", atomic_writes=True)


class RoomHistory:
    """Keep observed removals across restarts, including IDs that later reappear."""

    def __init__(self, hass, entry):
        self.hass = hass
        self.store = room_store(hass, entry)
        self.entry = entry
        self.history = {}
        self.map_id = None

    @property
    def previous_map(self):
        return self.entry.options.get("reviewed_map", self.history["first"])

    @property
    def initial_labels(self):
        return self.entry.options.get("room_names", self.entry.data.get("room_names", {}))

    async def observe(self, map_id, rooms):
        key = str(map_id)
        ids = sorted(rooms)
        if not self.history:
            self.history = await self.store.async_load() or {
                "first": self.entry.data.get("room_map", key), "maps": {},
                "initial_ids": self.entry.data.get("room_ids", sorted(set(ids) | set(map(int, self.initial_labels)))),
            }
        maps = self.history["maps"]
        previous = maps.get(key, {})
        if previous.get("ids") != ids:
            # Revision numbers let a subsequent explicit review accept a reused ID.
            revision = previous.get("revision", 0) + 1
            retired = dict(previous.get("retired", {}))
            initial = self.history["initial_ids"] if key == self.history["first"] else []
            for room in set(previous.get("ids", initial)) - set(ids):
                retired[str(room)] = revision
            maps[key] = {"ids": ids, "revision": revision, "retired": retired}
            await self.store.async_save(self.history)
        self.map_id = key

    @property
    def current(self):
        return self.history["maps"][self.map_id]

    @property
    def reviewed(self):
        saved = self.entry.options.get("room_maps", {}).get(self.map_id)
        if saved is not None:
            return saved
        if self.map_id != self.history["first"]:
            return {"ids": [], "names": {}}
        return {"ids": self.history["initial_ids"], "names": self.initial_labels}

    def changes(self):
        saved = self.reviewed
        ids = set(self.current["ids"])
        baseline = set(saved["ids"])
        reused = {i for i in ids if self.current["retired"].get(str(i), 0) > saved.get("revision", 0)}
        return {
            "map_changed": self.previous_map != self.map_id,
            "added": sorted(ids - baseline),
            "removed": sorted(baseline - ids),
            "reused": sorted(reused),
        }

    def warn(self):
        issue_id = f"room_review_{self.entry.entry_id}"
        if any(self.changes().values()):
            ir.async_create_issue(
                self.hass, DOMAIN, issue_id, config_entry_id=self.entry.entry_id,
                is_fixable=False, severity=ir.IssueSeverity.WARNING,
                translation_key="room_review",
                translation_placeholders={"name": self.entry.title, "map_id": self.map_id},
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    def labels(self):
        reused = self.changes()["reused"]
        return {int(i): name for i, name in self.reviewed["names"].items()
                if int(i) in self.current["ids"] and int(i) not in reused}

    def options(self, names):
        maps = dict(self.entry.options.get("room_maps", {}))
        maps[self.map_id] = {"names": names, "ids": self.current["ids"],
                             "revision": self.current["revision"]}
        return {**self.entry.options, "reviewed_map": self.map_id, "room_maps": maps}
