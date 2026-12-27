"""Room state and sync rules. The server is the single source of truth for playback:
clients send requests (play/pause/seek/buffering) and follow the broadcast state."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import deque
from typing import Callable, Optional

from starlette.websockets import WebSocket

from .presence import (
    CHAT_HISTORY,
    NETSTAT_BURST,
    NETSTAT_REFILL_S,
    REPORT_BURST,
    REPORT_REFILL_S,
    Bucket,
    no_hevc,
)

log = logging.getLogger("cowatch.room")

# A viewer who stalls STALL_COUNT times within STALL_WINDOW_S: the host hears why, once per
# STALL_NOTICE_EVERY_S for that viewer (main.Controller.note_stall).
STALL_COUNT = 3
STALL_WINDOW_S = 300.0
STALL_NOTICE_EVERY_S = 600.0

BUFFER_TIMEOUT_S = 20.0  # when BUFFER_WAIT=skip, a viewer waited for longer no longer holds the room (`main.watchdog_loop`)
# ...and its stalls do not stop the room for this long after that: it used to stall again a few
# seconds later and pause everyone again, every half minute. "Ready again" is still taken.
BUFFER_GRACE_S = 60.0
EMPTY_PAUSE_S = 10.0  # nobody left in the room for this long: the film stops where the last one left
SHARE_ASK_TIMEOUT_S = 30.0  # a screen share request nobody answers counts as declined
SEND_TIMEOUT_S = 10.0  # a message that takes longer to reach a viewer: that connection is dead


def now_ms() -> float:
    return time.monotonic() * 1000.0


class Client:
    def __init__(self, ws: Optional[WebSocket], viewer: str = "", host: bool = False):
        self.id = uuid.uuid4().hex[:8]
        self.ws = ws
        self.viewer = viewer  # this browser's cookie: unlike `id`, it survives reconnecting
        self.host = host  # the host at this computer (`main.is_local`)
        self.name = "?"
        self.color = ""
        self.animal = "ball"
        self.joined = False  # sent hello: pressed "Join", so it can take part in voice and camera
        self.mic = False
        self.cam = False
        self.hevc: dict[str, bool] = no_hevc()
        self.langs: list[str] = []  # the subtitles this viewer reads (autosubs.py)...
        self.langs_guessed = False  # ...or, never chosen, the language of their page
        self.last_poke = 0.0
        self.chat_bucket = Bucket()
        self.report_bucket = Bucket(REPORT_BURST, REPORT_REFILL_S)
        # Connection panel: the speed this viewer's player measured ({mbps, ahead}), and when
        # it stalled lately (monotonic), for the host's notice (main.Controller.note_stall).
        self.net: Optional[dict] = None
        self.netstat_bucket = Bucket(NETSTAT_BURST, NETSTAT_REFILL_S)
        self.stalls: deque[float] = deque(maxlen=STALL_COUNT)
        self.buffering_since: Optional[float] = None
        self.buffering_ignored_until = 0.0  # monotonic; see BUFFER_GRACE_S
        self.alive = True
        self.on_dead: Optional[Callable[[], None]] = None  # called once when a send fails
        self._lock = asyncio.Lock()
        self._waiting: dict[tuple, dict] = {}  # (type, sender) -> the newest lossy message held back

    @property
    def buffering(self) -> bool:
        return self.buffering_since is not None

    async def send(self, msg: dict, lossy: bool = False) -> bool:
        """`lossy`: for cursor positions, where only the newest matters and a slow link should
        not pile up. While another message is on its way to this client, the position waits,
        replaced by any newer one from the same sender, and goes when the way is clear. (It
        used to be dropped, and when it was the last one, the ball stayed where the pointer
        had been a moment before.)"""
        if not self.alive or self.ws is None:
            return False
        key = (msg.get("type"), msg.get("from"))
        if lossy and self._lock.locked():
            self._waiting[key] = msg
            return True
        self._waiting.pop(key, None)  # this one is newer (a hidden pointer, say)
        sent = await self._send(msg)
        while sent and self._waiting and not self._lock.locked():
            sent = await self._send(self._waiting.pop(next(iter(self._waiting))))
        return sent

    async def _send(self, msg: dict) -> bool:
        try:
            async with self._lock:
                await asyncio.wait_for(self.ws.send_json(msg), timeout=SEND_TIMEOUT_S)
            return True
        except Exception:  # closed socket, timeout...
            # Nothing more goes to this viewer, so it must not stay in the room as a page that
            # hears nothing: `on_dead` (`Controller.drop_dead`) closes the connection, and the
            # page reconnects and gets the room afresh.
            if self.alive:
                self.alive = False
                if self.on_dead is not None:
                    self.on_dead()
            return False


class Room:
    def __init__(self) -> None:
        self.clients: dict[str, Client] = {}
        self.cohosts: set[str] = set()  # viewer cookies the host trusted with the film folders
        self.screen: Optional[str] = None  # client id of the one sharing their screen, one at a time
        self.share_asks: dict[str, float] = {}  # client id -> when they asked to share (monotonic)
        self.chat: deque[dict] = deque(maxlen=CHAT_HISTORY)  # the last chat messages, oldest first
        self.chat_seq = 0
        self.playing = False
        self.position = 0.0  # film seconds at `updated_at`
        self.updated_at = now_ms()
        self.rate = 1.0
        self.loading = False  # server is restarting the stream
        self.paused_by: Optional[dict] = None  # {id, name} of who paused, for "Masha paused"
        # viewer -> name: cut off, and the film stands still until they are back (DROP_WAIT=wait);
        # `held_at` is where. Pressing play lets it go on without them.
        self.held: dict[str, str] = {}
        self.held_at = 0.0
        self.empty: Optional[tuple[float, float]] = None  # (monotonic, film seconds) when the last viewer left
        self.seq = 0

    # ---- time -------------------------------------------------------------
    def waiting(self) -> list[str]:
        return [c.id for c in self.clients.values() if c.buffering]

    def running(self) -> bool:
        return self.playing and not self.loading and not self.waiting()

    def current_position(self) -> float:
        if not self.running():
            return self.position
        return self.position + (now_ms() - self.updated_at) / 1000.0 * self.rate

    def _freeze(self) -> None:
        """Snapshot the position before any change that affects whether time runs."""
        self.position = self.current_position()
        self.updated_at = now_ms()

    def _changed(self) -> bool:
        self.seq += 1
        return True

    # ---- commands (return True when the state changed) ----------------------
    def play(self) -> bool:
        if self.playing:
            return False
        self._freeze()
        self.playing = True
        self.held.clear()
        return self._changed()

    def pause(self, by: Optional[Client] = None) -> bool:
        if not self.playing:
            return False
        self._freeze()
        self.playing = False
        self.paused_by = {"id": by.id, "name": by.name} if by is not None else None
        return self._changed()

    def hold(self, viewer: str, name: str, at: float) -> bool:
        """The film stops at `at` until this viewer is back. In a room that is paused already it
        only counts when it is waiting for someone else."""
        if not self.playing and not self.held:
            return False
        if self.playing:
            self.pause()
            self.seek(at)
            self.held_at = self.position
        self.held[viewer] = name
        return self._changed()

    def seek(self, position: float) -> bool:
        self._freeze()
        self.position = max(0.0, position)
        return self._changed()

    def set_loading(self, value: bool) -> bool:
        if self.loading == value:
            return False
        self._freeze()
        self.loading = value
        return self._changed()

    def set_buffering(self, client: Client, value: bool) -> bool:
        if client.buffering == value:
            return False
        if value and time.monotonic() < client.buffering_ignored_until:
            return False  # let go a moment ago: the room goes on without it for now
        self._freeze()
        client.buffering_since = time.monotonic() if value else None
        return self._changed()

    def reset(self) -> None:
        self.playing = False
        self.paused_by = None
        self.held.clear()
        self.position = 0.0
        self.updated_at = now_ms()
        self.loading = False
        self.empty = None
        for client in self.clients.values():
            client.buffering_since = None
            client.buffering_ignored_until = 0.0
        self._changed()

    # ---- members ------------------------------------------------------------
    def is_cohost(self, viewer: str) -> bool:
        return bool(viewer) and viewer in self.cohosts

    def add(self, ws: Optional[WebSocket], viewer: str = "", host: bool = False) -> Client:
        client = Client(ws, viewer, host)
        self.clients[client.id] = client
        return client

    def remove(self, client_id: str) -> bool:
        """Returns True if removing the client changed the playback state."""
        client = self.clients.get(client_id)
        if client is None:
            return False
        was_buffering = client.buffering
        if was_buffering:
            self._freeze()
        at = self.current_position()
        del self.clients[client_id]
        if client.joined and not any(c.joined for c in self.clients.values()):
            self.empty = (time.monotonic(), at)
        return self._changed() if was_buffering else False

    def empty_for(self) -> Optional[float]:
        """Seconds since the last viewer left a playing room, or None. Pages still on the join
        screen show no film, so they do not count."""
        if self.empty is None or not self.playing:
            return None
        return time.monotonic() - self.empty[0]

    def is_trusted(self, client: Client) -> bool:
        return client.host or self.is_cohost(client.viewer)

    def approvers(self, exclude: Optional[Client] = None) -> list[Client]:
        """Who answers screen share requests: the host and co-hosts in the room."""
        return [c for c in self.clients.values() if c is not exclude and self.is_trusted(c)]

    def expired_share_asks(self) -> list[str]:
        limit = time.monotonic() - SHARE_ASK_TIMEOUT_S
        return [cid for cid, since in self.share_asks.items() if since < limit]

    def screen_msg(self) -> dict:
        return {"type": "screen", "owner": self.screen, "pending": list(self.share_asks)}

    def release_buffering(self, client: Client) -> bool:
        """The room stops waiting for a viewer stuck for BUFFER_TIMEOUT_S, and does not wait for
        it again for BUFFER_GRACE_S."""
        client.buffering_ignored_until = time.monotonic() + BUFFER_GRACE_S
        return self.set_buffering(client, False)

    def expired_buffering(self) -> list[Client]:
        limit = time.monotonic() - BUFFER_TIMEOUT_S
        return [c for c in self.clients.values() if c.buffering_since is not None and c.buffering_since < limit]

    # ---- messages -------------------------------------------------------------
    def state_msg(self) -> dict:
        return {
            "type": "state",
            "playing": self.playing,
            "position": round(self.position, 3),
            "updatedAt": self.updated_at,
            "rate": self.rate,
            "loading": self.loading,
            "waiting": self.waiting(),
            "pausedBy": None if self.playing else self.paused_by,
            "awaited": list(self.held.values()),
            "seq": self.seq,
        }

    def members_msg(self) -> dict:
        return {
            "type": "members",
            "members": [
                {"id": c.id, "name": c.name, "color": c.color, "buffering": c.buffering,
                 "joined": c.joined, "mic": c.mic, "cam": c.cam, "animal": c.animal,
                 "host": c.host, "cohost": self.is_cohost(c.viewer), "net": c.net}
                for c in self.clients.values()
            ],
        }

    async def broadcast(self, msg: dict, exclude: Optional[Client] = None, lossy: bool = False) -> None:
        clients = [c for c in self.clients.values() if c is not exclude]
        if clients:
            await asyncio.gather(*(c.send(msg, lossy=lossy) for c in clients))
