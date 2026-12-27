"""Keeps the host's computer from going to sleep while the room watches. The host may watch on the
television or go to the kitchen: nobody touches the computer, Windows puts it to sleep after half
an hour, and the film stops for everyone. Only the computer is kept awake, not its screen."""

from __future__ import annotations

import ctypes
import logging
import os
import time

log = logging.getLogger("cowatch.awake")

ES_SYSTEM_REQUIRED = 0x00000001
ES_CONTINUOUS = 0x80000000
AFTER_PAUSE_S = 15 * 60.0  # a break is not the end of the evening


def _set_state(flags: int) -> bool:
    """Lasts until the next call from the same thread, or until the program ends."""
    if os.name != "nt":
        return False
    call = ctypes.WinDLL("kernel32").SetThreadExecutionState
    call.argtypes, call.restype = [ctypes.c_uint32], ctypes.c_uint32
    return bool(call(flags))


class KeepAwake:
    def __init__(self) -> None:
        self.held = False
        self.watched_at = float("-inf")

    def watch(self, playing: bool, someone: bool) -> None:
        """Called every second from the server's loop (always the same thread)."""
        now = time.monotonic()
        if playing and someone:
            self.watched_at = now
        self.hold(someone and now - self.watched_at < AFTER_PAUSE_S)

    def hold(self, on: bool) -> None:
        if on == self.held:
            return
        self.held = on
        if _set_state(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0)):
            log.info("the computer is kept awake" if on else "the computer may sleep again")
