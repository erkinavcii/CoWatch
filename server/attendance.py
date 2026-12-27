"""Who came, who went and who was cut off: what the others in the room are told about it, and
how much of the film someone missed meanwhile. A viewer is a browser (the `cw_viewer` cookie), so
a reload or a short cut is the same person coming back, not a new one."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Optional

TELL_AFTER_S = 6.0  # away for this long before the others hear it: a reload is back sooner
MISSED_MIN_S = 10.0  # less film than this passed without them: nothing to go back for
FORGET_AFTER_S = 6 * 3600.0
SEEN_SLACK_S = 180.0  # how far the page's own word on where it stopped may be from ours


@dataclass
class Gone:
    name: str
    film: Optional[str]  # its media key
    at: float  # film seconds when the connection ended
    lost: bool  # cut off, instead of closing the page
    since: float = field(default_factory=time.monotonic)
    told: bool = False


@dataclass
class Back:
    announce: bool  # the others heard that this one was away
    missed_from: Optional[float] = None  # film seconds to go back to, when that much was missed


class Attendance:
    def __init__(self) -> None:
        self.gone: dict[str, Gone] = {}

    def left(self, viewer: str, gone: Gone) -> None:
        self.gone[viewer] = gone

    def forget(self, viewer: str) -> None:
        self.gone.pop(viewer, None)

    def due(self) -> list[tuple[str, Gone]]:
        """Those away long enough to say so now, each once, with their viewer id."""
        now = time.monotonic()
        for viewer in [v for v, g in self.gone.items() if now - g.since > FORGET_AFTER_S]:
            del self.gone[viewer]
        due = [(v, g) for v, g in self.gone.items() if not g.told and now - g.since >= TELL_AFTER_S]
        for _, gone in due:
            gone.told = True
        return due

    def just_lost(self, film: Optional[str], within: float) -> bool:
        """Someone watching this film was cut off that lately and is not back."""
        now = time.monotonic()
        return any(g.lost and g.film == film and now - g.since < within for g in self.gone.values())

    def back(self, viewer: str, film: Optional[str], position: float, seen: object = None) -> Optional[Back]:
        """A viewer joins: None when they were not here before. `seen` is where the page itself
        stopped playing ({"at", "mediaKey"}): a player goes on from what it has in hand after the
        connection is cut, and a dead connection is noticed only half a minute later."""
        gone = self.gone.pop(viewer, None)
        if gone is None:
            return None
        back = Back(announce=gone.told)
        if film is None or gone.film != film:
            return back
        at = gone.at
        if isinstance(seen, dict) and seen.get("mediaKey") == film:
            word = seen.get("at")
            if isinstance(word, (int, float)) and not isinstance(word, bool) and abs(word - at) <= SEEN_SLACK_S:
                at = max(0.0, float(word))
        if position - at >= MISSED_MIN_S:
            back.missed_from = at
        return back
