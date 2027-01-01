"""B8 controls for J15 and J12. No reset, OTA or provisioning."""

from .errors import EurekaCommandError
from .frame import build_frame

FAN_LEVELS = {"off": 0, "soft": 1, "normal": 2, "high": 3, "low": 4, "max": 5}
CLEAN_MODES = {"vacuum_and_mop": 0, "vacuum": 1, "mop": 2, "vacuum_then_mop": 3}
DRYING_PROGRAMS = {"hot_2h": 5, "hot_3h": 6, "air_6h": 7}
J12_DRYING_PROGRAMS = {"hot_2h": 5, "hot_3h": 6, "energy_saving": 7}
EMPTYING_MODES = {"quick": 1, "daily": 2, "deep": 3}
FREQUENCY_OPTIONS = {"off": 0, "every_clean": 1, "every_3_cleans": 3, "every_5_cleans": 5}
FREQUENCIES = (0, 1, 3, 5)
FINE_MOPPING = {"daily": 1, "deep": 2}
CARPET_POLICY = {"adaptive": 7, "always": 0x23, "never": 0}
J12_SWITCHES = {"auto_drying": 0x14, "enhanced_avoidance": 0x15, "edge_cleaning": 0x16, "crisscross": 0x18}
ACTION_BODIES = {
    "start": "aa010104",
    "resume": "aa010106",
    "dock": "aa010101",
    "pause": "aa010105",
    "stop": "aa010107",
    "wash": "aa019901",
    "stop_washing": "aa019900",
    "station_clean": "aa015b01",
    "empty": "aa015a0201",
    "dry": "aa015c01",
    "stop_drying": "aa015c00",
}

# Mop wash frequency: wash the mop after this many m² (official app offers these three).
MOP_WASH_AREAS = (10, 12, 15)
J12_WASH_PRESETS = {
    "quick": (0, 14, 2, 24, 2),
    "daily": (0, 10, 3, 20, 3),
    "deep": (0, 8, 4, 16, 4),
}


def command_frame(action: str, value=None, *, j12=False) -> bytes:
    if action in ACTION_BODIES:
        if value is not None:
            raise EurekaCommandError("This command takes no parameters")
        return build_frame(bytes.fromhex(ACTION_BODIES[action]))
    if action == "volume" and type(value) is int and 0 <= value <= 99:
        body = bytes((0xAA, 1, 0x93, value))
    elif j12 and action == "mop_wash_mode" and value in J12_WASH_PRESETS.values():
        body = bytes((0xAA, 1, 0x59, *value))
    elif j12 and action == "fine_mopping" and type(value) is int and value in FINE_MOPPING.values():
        body = bytes((0xAA, 1, 0xC9, 0, value))
    elif j12 and action in J12_SWITCHES and type(value) is bool:
        body = bytes((0xAA, 1, 0x9C, J12_SWITCHES[action], value))
    elif j12 and action == "carpet_policy" and isinstance(value, tuple) and len(value) == 2:
        old, new = value
        if old == new or any(type(v) is not int or v not in CARPET_POLICY.values() for v in value):
            raise EurekaCommandError("Invalid carpet policy transition")
        # Enabling a policy clears its counterpart. Disable only the active flag.
        body = bytes((0xAA, 1, 0x9C, new or old, bool(new)))
    elif (
        not j12 and action == "mop_wash"
        and isinstance(value, tuple)
        and len(value) == 5
        and all(type(v) is int and 0 <= v <= 255 for v in value)
        and value[1] in MOP_WASH_AREAS
    ):
        body = bytes((0xAA, 1, 0x59, *value))
    elif action == "carpet_boost" and type(value) is bool:
        body = bytes((0xAA, 1, 0x52, int(value)))
    elif not j12 and action in ("auto_drying", "smart_auto_empty") and type(value) is bool:
        body = bytes((0xAA, 1, 0x9C, 4 if action == "auto_drying" else 51, int(value)))
    elif action in ("auto_empty_frequency", "tray_clean_frequency") and type(value) is int and value in FREQUENCIES:
        body = bytes((0xAA, 1, 0x56, 1 if action == "auto_empty_frequency" else 2, value))
    elif j12 and action == "emptying_mode" and type(value) is int and value in EMPTYING_MODES.values():
        body = bytes((0xAA, 1, 0xC7, value))
    elif j12 and action == "drying_program" and type(value) is int and value in J12_DRYING_PROGRAMS.values():
        body = bytes((0xAA, 1, 0x9B, value))
    elif not j12 and action == "drying_program" and isinstance(value, str) and value in DRYING_PROGRAMS:
        body = bytes((0xAA, 1, 0x9B, DRYING_PROGRAMS[value]))
    elif action == "fan" and value in FAN_LEVELS:
        body = bytes((0xAA, 1, 0x50, FAN_LEVELS[value]))
    elif action == "mode" and value in CLEAN_MODES:
        body = bytes((0xAA, 1, 0x58, CLEAN_MODES[value]))
    elif (
        action == "water"
        and type(value) is int
        and (0 <= value <= 3 or 101 <= value <= 130)
    ):
        body = bytes((0xAA, 1, 0x51, value))
    else:
        raise EurekaCommandError("Unsupported command or parameter")
    return build_frame(body)


def room_order_frame(map_id, rooms, *, mode, fan, water):
    """J12 saved order has explicit ranks and no padding."""
    if type(map_id) is not int or not 1 <= map_id <= 255 or not isinstance(rooms, list):
        raise EurekaCommandError("Invalid map or room order")
    if rooms:
        _validate_rooms(rooms, 1, mode, fan, water)
    body = bytearray((0xAA, 1, 0x2B, map_id, len(rooms)))
    for rank, room in enumerate(rooms, 1):
        body.extend((room, 1, mode, 0, fan, water, rank, 0, 0, 0))
    return build_frame(body)


def _validate_rooms(rooms, repeats, mode, fan, water):
    if (
        not isinstance(rooms, list)
        or not 1 <= len(rooms) <= 10
        or any(type(r) is not int or not 1 <= r <= 255 for r in rooms)
        or len(set(rooms)) != len(rooms)
        or type(repeats) is not int
        or not 1 <= repeats <= 3
        or type(mode) is not int
        or mode not in range(4)
        or type(fan) is not int
        or fan not in FAN_LEVELS.values()
        or type(water) is not int
        or not (0 <= water <= 3 or 1 <= water <= 30)
    ):
        raise EurekaCommandError("Invalid room cleaning parameters")


def clean_rooms_frame(
    rooms: list[int], repeats: int = 1, *, mode: int = 0, fan: int = 0, water: int = 0,
    j12: bool = False,
) -> bytes:
    _validate_rooms(rooms, repeats, mode, fan, water)
    # Same ten-record padding used by the official panel, including inactive rooms.
    body = bytearray((0xAA, 1, 3, len(rooms) if j12 else 10))
    for room in rooms:
        body.extend((room, repeats, mode, 0, fan, water, 0, 0, 0, 0))
    body.extend(bytes((10 - len(rooms)) * 10))
    return build_frame(body)


STATUS = build_frame(bytes.fromhex("aa0101"), 3)
ROOMS = build_frame(bytes.fromhex("aa0228"), 3)
START = command_frame("start")
PAUSE = command_frame("pause")
STOP = command_frame("stop")
WASH = command_frame("wash")
STATION_CLEAN = command_frame("station_clean")
