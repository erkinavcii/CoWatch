"""When people speak in a film, heard from its sound, in pure Python: the reference for a subtitle
when the film has no other one that fits (align.align_to_sound).

ffmpeg does the listening: the voice band (250–3200 Hz) of one channel, the centre one of a surround
track (the dialogue is there), as a loudness every 50 ms. A film's music and noise change from scene
to scene, so there is no one loudness that means speech; the loudest third of every half minute
counts. That is right for two moments in three at best, which is far too little to write subtitles
from and plenty to place them: a thousand lines only fall on the loud moments at one place.

The whole film has to be read for this, so it is for files on this computer and torrents that
have fully downloaded, like the subtitles inside a file."""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
from typing import Callable, Optional

from .align import AlignError
from .config import Settings
from .thumbs import _creation_flags, _lower_priority

STEP_S = 0.05
RATE = 8000
LOUD_SHARE = 0.35  # of every WINDOW_S
WINDOW_S = 30.0
FLOOR_DB = 25.0  # this far below the film's usual loudness nobody speaks, however quiet the scene
SILENCE_DB = -90.0
TIMEOUT_S = 30 * 60.0

_LEVEL = re.compile(r"pts_time:(\S+)\s+lavfi\.astats\.Overall\.RMS_level=(\S+)")


def command(cfg: Settings, source: str, audio: dict) -> list[str]:
    layout = str(audio.get("channel_layout") or "")
    surround = int(audio.get("channels") or 0) >= 6 or layout.startswith(("5.", "6.", "7."))
    mono = "pan=mono|c0<0.8*FC+0.1*FL+0.1*FR" if surround else "aformat=channel_layouts=mono"
    chain = (f"{mono},aresample={RATE},highpass=f=250,lowpass=f=3200,asetnsamples=n={round(RATE * STEP_S)}:p=1,"
             "astats=metadata=1:reset=1:measure_perchannel=none:measure_overall=RMS_level,"
             "ametadata=mode=print:key=lavfi.astats.Overall.RMS_level:file=-")
    return [cfg.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-vn", "-sn", "-dn", "-i", source,
            "-map", f"0:{audio['index']}", "-af", chain, "-f", "null", "-"]


def parse_levels(text: str) -> tuple[float, list[float]]:
    """(film time of the first one, the loudness every STEP_S in dB). A hole in the sound track is silence."""
    first, levels = 0.0, []
    for at, value in _LEVEL.findall(text):
        try:
            time_s, level = float(at), float(value)
        except ValueError:
            continue
        if not levels:
            first = time_s
        place = round((time_s - first) / STEP_S)
        if place > len(levels) + 10 * 3600 / STEP_S:
            break  # broken time stamps
        levels.extend([SILENCE_DB] * (place - len(levels)))
        levels.append(max(SILENCE_DB, level) if level == level else SILENCE_DB)  # nan, -inf: silence
    return first, levels


def loud_spans(levels: list[float], first: float = 0.0) -> list[tuple[float, float]]:
    """The moments that may be speech, as (start, end) film seconds."""
    count = len(levels)
    if not count:
        return []
    floor = sorted(levels)[count // 2] - FLOOR_DB
    hop = round(WINDOW_S / 2 / STEP_S)
    spans: list[tuple[float, float]] = []
    opened: Optional[int] = None
    for begin in range(0, count, hop):
        around = sorted(levels[max(0, begin - hop // 2):begin + hop + hop // 2])
        limit = max(floor, SILENCE_DB, around[int(len(around) * (1 - LOUD_SHARE))])
        for i in range(begin, min(count, begin + hop)):
            if levels[i] > limit:
                if opened is None:
                    opened = i
            elif opened is not None:
                spans.append((first + opened * STEP_S, first + i * STEP_S))
                opened = None
    if opened is not None:
        spans.append((first + opened * STEP_S, first + count * STEP_S))
    return spans


async def listen(cfg: Settings, source: str, audio: dict, wanted: Callable[[], bool]) -> list[tuple[float, float]]:
    """Reads the whole film. Stops when `wanted` says that nobody waits for it any more."""
    try:
        proc = subprocess.Popen(
            command(cfg, source, audio), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=_creation_flags(), preexec_fn=_lower_priority if os.name != "nt" else None,
        )
    except OSError as exc:
        raise AlignError(f"ffmpeg: {exc}", "align_no_sound") from exc
    reading = asyncio.create_task(asyncio.to_thread(proc.communicate, None, TIMEOUT_S))
    try:
        while not reading.done():
            await asyncio.wait([reading], timeout=1)
            if not wanted():
                raise AlignError("the film was closed", "no_media")
        out, err = reading.result()
    except subprocess.TimeoutExpired as exc:
        raise AlignError("reading the sound took too long", "align_no_sound") from exc
    finally:
        if proc.poll() is None:
            proc.kill()
    first, levels = await asyncio.to_thread(parse_levels, out.decode("utf-8", "replace"))
    spans = await asyncio.to_thread(loud_spans, levels, first)
    if not spans:
        raise AlignError((err or b"").decode("utf-8", "replace").strip()[-200:] or "no sound", "align_no_sound")
    return spans
