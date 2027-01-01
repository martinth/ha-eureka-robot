"""Serialize all requests to the robot's single-client port."""

import asyncio

from .commands import ROOMS, STATUS, clean_rooms_frame, command_frame, room_order_frame
from .frame import build_frame
from .errors import EurekaCommandError, EurekaProtocolError, EurekaOutcomeUnknownError
from .status import Status, decode_rooms, decode_status, decode_drying_program, decode_mop_wash
from .transport import Transport


class EurekaClient:
    def __init__(self, host: str, *, j12=False) -> None:
        self.j12 = j12
        self.selection = None
        self.transport = Transport(host, j12=j12)
        self._lock = asyncio.Lock()

    async def status(self) -> Status:
        async with self._lock:
            return decode_status(await self.transport.request(STATUS), j12=self.j12)

    async def cleaning_preferences(self):
        if not self.j12:
            raise EurekaCommandError("J12 preferences only")
        async with self._lock:
            reply = await self.transport.request(build_frame(bytes.fromhex("aa0159"), 3))
        if len(reply) < 22:
            raise EurekaProtocolError("Short J12 capability response")
        # The app gates the entire obstacle/edge settings page on byte 17 bit 0.
        bits = {"carpet_boost": (14, 128), "edge_cleaning": (17, 1),
                "auto_drying": (16, 64), "drying_program": (16, 64),
                "enhanced_avoidance": (17, 1), "crisscross": (17, 128),
                "fine_mopping": (19, 4), "carpet_policy": (20, 1)}
        return {key for key, (offset, mask) in bits.items() if reply[offset] & mask}

    async def fine_mopping(self):
        if not self.j12:
            raise EurekaCommandError("J12 preferences only")
        async with self._lock:
            reply = await self.transport.request(build_frame(bytes.fromhex("aa01aa"), 3))
        if len(reply) < 15 or reply[13] not in (1, 2):
            raise EurekaProtocolError("Unknown fine mopping mode")
        return reply[13]

    async def rooms(self) -> dict[int, str]:
        async with self._lock:
            frame = await self.transport.request(ROOMS)
            rooms = decode_rooms(frame)
            self.selection = None
            if self.j12 and len(rooms) != frame[13]:
                raise EurekaProtocolError("Incomplete J12 room list")
            if self.j12 and frame[11] == 1 and len(rooms) == frame[13]:
                ordered = sorted((frame[i+4], frame[i]) for i in range(15, 15+5*frame[13], 5)
                                 if frame[i+4])
                if all(rank == i for i, (rank, _) in enumerate(ordered, 1)):
                    self.selection = [room for _, room in ordered]
            return rooms

    async def drying_program(self) -> str | int | None:
        async with self._lock:
            reply = await self.transport.request(build_frame(bytes.fromhex("aa0194"), 3))
        return decode_drying_program(reply, j12=self.j12)

    async def active_map(self):
        if not self.j12:
            raise EurekaCommandError("Room ordering requires a J12")
        async with self._lock:
            frame = await self.transport.request(build_frame(bytes.fromhex("aa0120"), 3))
        if len(frame) != 20 or frame[11] != 1 or not frame[14]:
            raise EurekaProtocolError("Unknown active J12 map")
        return frame[14]

    async def order_enabled(self):
        if not self.j12:
            raise EurekaCommandError("Room ordering requires a J12")
        async with self._lock:
            frame = await self.transport.request(build_frame(bytes.fromhex("aa012a"), 3))
        if len(frame) != 15 or frame[11] != 1 or frame[13] not in (0, 1):
            raise EurekaProtocolError("Unknown J12 order switch")
        return bool(frame[13])

    async def set_room_order(self, map_id, rooms, **settings):
        if not self.j12:
            raise EurekaCommandError("Room ordering requires a J12")
        await self._set(room_order_frame(map_id, rooms, **settings))

    async def mop_wash(self) -> tuple[int, ...]:
        async with self._lock:
            reply = await self.transport.request(build_frame(bytes.fromhex("aa0293"), 3))
        return decode_mop_wash(reply)

    async def command(self, action: str, value=None) -> None:
        await self._set(command_frame(action, value, j12=self.j12))

    async def clean_rooms(self, rooms: list[int], repeats: int = 1, **settings) -> None:
        await self._set(clean_rooms_frame(rooms, repeats, j12=self.j12, **settings))

    async def _set(self, frame: bytes) -> None:
        async with self._lock:
            reply = await self.transport.request(frame)
        if len(reply) < 15:
            if self.j12:
                raise EurekaOutcomeUnknownError("Truncated command acknowledgement")
            raise EurekaProtocolError("Truncated command acknowledgement")
        if self.j12 and reply[13] == 1 and frame[12] in (3, 0x58):
            raise EurekaOutcomeUnknownError("J12 command requires status confirmation")
        if reply[13] != 0:
            raise EurekaCommandError("Robot rejected command")
