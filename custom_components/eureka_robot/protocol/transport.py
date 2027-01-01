"""Short-lived local TCP requests; send immediately after connecting."""

import asyncio
import logging
import random

from .errors import EurekaConnectionError, EurekaOutcomeUnknownError
from .frame import FrameParser

_LOGGER = logging.getLogger(__name__)
_TIMING = logging.getLogger("custom_components.eureka_robot.timing")
# Seconds from the last socket close to the next connection (2=set, 3=query).
_J12_GAP = {(3, 3): 0.3, (3, 2): 1.0, (2, 3): 0.75, (2, 2): 2.0}


class Transport:
    def __init__(
        self,
        host: str,
        port: int = 12127,
        *,
        attempts: int = 3,
        timeout: float = 2,
        connect_timeout: float | None = None,
        retry_connect_failures: bool = True,
        accept_status_notify: bool = False,
        j12: bool = False,
    ) -> None:
        self.host = host
        self.port = port
        self.attempts = attempts
        self.timeout = timeout
        self.connect_timeout = timeout if connect_timeout is None else connect_timeout
        self.retry_connect_failures = retry_connect_failures
        self.accept_status_notify = accept_status_notify
        self.j12 = j12
        self._closed_at = None
        self._previous_type = None

    async def request(self, frame: bytes) -> bytes:
        last_error = None
        attempts = 1 if frame[9] == 2 and self.j12 else self.attempts
        clock = asyncio.get_running_loop().time
        for attempt in range(attempts):
            if self.j12 and self._closed_at is not None:
                delay = _J12_GAP[self._previous_type, frame[9]] - (clock() - self._closed_at)
                if delay > 0:
                    await asyncio.sleep(delay)
            started = clock()
            ack = None
            last_error = None
            writer = None
            sent = False
            received_bytes = 0
            received_frames = 0
            try:
                async with asyncio.timeout(self.connect_timeout):
                    reader, writer = await asyncio.open_connection(self.host, self.port)
                    sent = True
                    _LOGGER.debug("B8 TX attempt=%d frame=%s", attempt + 1, frame.hex())
                    writer.write(frame)
                    await writer.drain()
                parser = FrameParser()
                async with asyncio.timeout(self.timeout):
                    while data := await reader.read(4096):
                        received_bytes += len(data)
                        _LOGGER.debug("B8 RX chunk=%s", data[:256].hex())
                        for reply in parser.feed(data):
                            received_frames += 1
                            _LOGGER.debug("B8 RX valid frame=%s", reply.hex())
                            if (
                                reply[9] == frame[9]
                                or (
                                    self.accept_status_notify
                                    and frame[9] == 3
                                    and reply[9] == 4
                                    and frame[10:13] == b"\xaa\x01\x01"
                                )
                            ) and (
                                reply[10:13] == frame[10:13]
                                or (
                                    frame[9] == 3
                                    and frame[10:12] == b"\xaa\x02"
                                    and reply[10] == 0xAA
                                    and reply[11] in (1, 2)
                                    and reply[12] == frame[12]
                                )
                            ):
                                if frame[9] == 2 and len(reply) >= 15:
                                    ack = reply[13]
                                return reply
                last_error = "Connection closed before matching response"
            except (OSError, TimeoutError) as err:
                last_error = type(err).__name__
            finally:
                if writer is not None:
                    writer.close()
                    try:
                        async with asyncio.timeout(0.5):
                            await writer.wait_closed()
                    except (OSError, TimeoutError):
                        pass
                if self.j12:
                    closed = clock()
                    _TIMING.debug(
                        "J12 %s function=%02x attempt=%d gap_ms=%s elapsed_ms=%d bytes=%d ack=%s result=%s",
                        "write" if frame[9] == 2 else "read", frame[12], attempt + 1,
                        round((started - self._closed_at) * 1000) if self._closed_at is not None else "first",
                        round((closed - started) * 1000), received_bytes, ack, last_error or "matched",
                    )
                    self._closed_at = closed
                    self._previous_type = frame[9]
            # A reset before any reply means the robot refused the connection
            # (busy slot) without executing the command, so it is safe to retry.
            refused = last_error == "ConnectionResetError" and received_bytes == 0
            if sent and frame[9] == 2 and (not refused or self.j12):
                raise EurekaOutcomeUnknownError(
                    "Command outcome is unknown; "
                    f"{last_error}; received={received_bytes} bytes, valid_frames={received_frames}. "
                    "Inspect robot status before retrying"
                )
            if not sent and not self.retry_connect_failures:
                break
            if attempt < attempts - 1:
                await asyncio.sleep(random.uniform(0.3, 0.8))
        raise EurekaConnectionError(f"No response from robot ({last_error})")
