"""Co-Watch server: one room, one film, everyone with their own subtitles.

HTTP:  /            the web app (needs the access key once: /?k=KEY sets a cookie)
       /api/...     media, torrent and subtitle actions
       /hls/...     the HLS stream produced by ffmpeg
WS:    /ws          sync channel (state, members, clock pings)
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import mimetypes
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal, Optional

import anyio
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
import httpx
from pydantic import BaseModel, Field
from starlette.requests import HTTPConnection
from starlette.websockets import WebSocketState

from .addons import AddonError, AddonStore, episode_label, magnet, subtitle_key, subtitle_lang
from .config import AI_PRESETS, CHOICES, get_settings, load_saved, locked_settings, new_access_key, save_saved
from . import align, episodes, filepicker, library, netpanel, onboarding, speech, stremio, tailscale, translate, updates
from .attendance import Attendance, Back, Gone
from .autosubs import LANGS_PER_VIEWER, AutoSubs
from .awake import KeepAwake
from .version import VERSION
from .positions import PositionStore
from .thumbs import ThumbMaker, ThumbStore
from .stremio import StremioError
from .media import (MediaError, MediaSession, MediaSource, clean_title, clear_hls_dir, extract_subtitles,
                    prepare_converting, probe)
from .oshash import CHUNK, hash_file, hash_from_chunks
from .presence import (ANIMALS, PALETTE, POKE_INTERVAL_S, chat_text, erase_message, hevc_caps, netstat_values,
                       no_hevc, pick_color, playback_report, point, stroke_message)
from .presence import REPAIR_INTERVAL_S, LumaTrack, black_viewers, describe_luma, luma_sample, number
from .room import EMPTY_PAUSE_S, Client, Room, now_ms
from .signaling import ice_servers, rtc_data
from .subtitles import (
    MAX_SUBTITLE_BYTES,
    OpenSubtitlesClient,
    OpenSubtitlesError,
    SubtitleError,
    SubtitleStore,
    decode_bytes,
    parse_cues,
    pick_best,
    to_vtt,
)
from .net import tls
from .torrent_client import HelperError, TorrentHelper

log = logging.getLogger("cowatch")
SOUND = "sound"  # in place of a subtitle's id: align to the film's own sound (speech.py)
PLAYBACK_LOG = "playback.log"
PLAYBACK_LOG_MAX = 1_000_000
AUTO_NEXT_S = 10  # NEXT_EPISODE=auto: the countdown at the end of an episode
AUTO_START_S = 2.0  # ...the pages load the new one for this long before it starts
AUTO_NEXT_IN_A_ROW = 3  # ...and after so many with nobody touching anything it rests

COOKIE = "cw_key"
VIEWER_COOKIE = "cw_viewer"  # one per browser, so the host's trust survives a reconnect
KICKED_CLOSE = 4003  # the host removed this viewer: the page does not reconnect by itself
DEAD_CLOSE = 4000  # a send to this viewer failed or timed out: the page reconnects
LANG_RE = re.compile(r"^[a-z]{2,3}(-[a-z]{2,4})?$")
LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost"}
# Set by a reverse proxy in front of us. Tailscale Serve adds Tailscale-User-Login (and drops
# forged copies) and X-Forwarded-For; any of them means the request came from someone else.
PROXY_HEADERS = ("tailscale-user-login", "x-forwarded-for", "forwarded")

cfg = get_settings()
# Set by run.py: restarts the server with the saved settings and knows the friends' link.
# None when the app is started some other way (the tests, plain uvicorn).
launcher = None


def clean_name(value) -> str:
    text = re.sub(r"[\x00-\x1f\x7f]", "", str(value or "")).strip()
    return text[:24] or "?"


async def url_hash(url: str) -> tuple[int, Optional[str]]:
    """Size and OpenSubtitles hash of a file behind an HTTP address, read with two range
    requests (first and last 64 KB). (0, None) if the server does not say its size or
    does not serve ranges; the film still plays, subtitles are then found by id or name."""
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True, verify=tls()) as http:
            head = await http.head(url)
            size = int(head.headers.get("content-length") or 0)
            if size < CHUNK or head.headers.get("accept-ranges", "").lower() != "bytes":
                return size, None
            ends = [await _url_part(http, url, start) for start in (0, size - CHUNK)]
    except (httpx.HTTPError, ValueError):
        return 0, None
    if None in ends:
        return size, None
    return size, hash_from_chunks(size, *ends)


async def _url_part(http: httpx.AsyncClient, url: str, start: int) -> Optional[bytes]:
    """64 KB from `start`; None from a server that says it serves ranges and then sends the whole
    file: not one byte more of that is read (it would all go to memory)."""
    async with http.stream("GET", url, headers={"Range": f"bytes={start}-{start + CHUNK - 1}"}) as res:
        if res.status_code != 206:
            return None
        got = b""
        async for part in res.aiter_bytes():
            got += part
            if len(got) >= CHUNK:
                break
    return got[:CHUNK] if len(got) >= CHUNK else None


def local_path(text: Optional[str]) -> Path:
    """A file path typed or pasted by the host. Windows Explorer's "Copy as path" wraps it
    in double quotes; PowerShell users tend to paste single quotes."""
    return Path((text or "").strip().strip("\"'").strip()).expanduser()


class Controller:
    def __init__(self) -> None:
        self.room = Room()
        self.helper = TorrentHelper(cfg.helper_url)
        self.store = SubtitleStore(cfg.subs_dir)
        self.os = OpenSubtitlesClient(cfg.os_api_key, cfg.os_user_agent, cfg.os_username, cfg.os_password)
        self.addons = AddonStore(cfg.data_dir / "addons.json", builtin=cfg.addons_builtin)
        self.session: Optional[MediaSession] = None
        self.opening = False
        self.open_lock = asyncio.Lock()
        self.restart_target: Optional[float] = None
        self.restart_task: Optional[asyncio.Task] = None
        self.last_progress: dict = {}
        self.download_throttled = False
        self.tasks: list[asyncio.Task] = []
        self._relays: set[asyncio.Task] = set()
        self.screen_paused = False  # the film was paused for a screen share: it goes on afterwards
        self.awake = KeepAwake()  # the host's computer does not sleep while the room watches (awake.py)
        self.attendance = Attendance()  # who left or was cut off, until they are back (attendance.py)
        self.translating: dict[str, str] = {}  # film -> the language of its translation running now
        self.aligning: Optional[str] = None  # the subtitle being aligned now (server/align.py)
        self.sound: tuple[tuple, list] = ((), [])  # the last film listened to (key, audio stream) and its speech
        self.open_task: Optional[asyncio.Task] = None  # the film being opened, to cancel
        self.opening_hash: Optional[str] = None  # its torrent, for the progress shown while it opens
        self.embedded_task: Optional[asyncio.Task] = None  # the reading of them that runs now
        self.autosubs = AutoSubs(self)  # AUTO_SUBS: finds the missing subtitles by itself (autosubs.py)
        self.embedded_tried: set[str] = set()  # films whose own subtitles were read (or tried) this run
        self.briefs: dict[tuple[str, str], str] = {}  # (film, source subtitle) -> its brief, for the next language
        # (film, source subtitle, language, model) -> what a translation that failed had finished
        self.unfinished: dict[tuple, translate.Memo] = {}
        self.luma: dict[str, LumaTrack] = {}  # client id -> brightness samples, for the black picture check
        self.net_noticed: dict[str, float] = {}  # viewer -> when the host last heard they keep stalling
        self.hevc_logged: dict[str, tuple[bool, bool, bool]] = {}  # viewer -> last logged HEVC capabilities
        self.last_jump = -math.inf  # monotonic: the last seek, after which everyone loads for a moment
        self.jumped_to = 0.0  # its film time: a stall is never taken back before it
        self.next_item: Optional[dict] = None  # the next episode of the film playing (find_next)
        self.auto_task: Optional[asyncio.Task] = None  # NEXT_EPISODE=auto: the countdown, then the opening
        self.auto_counting = False  # ...while the countdown shows on the pages
        self.auto_off: Optional[str] = None  # the film whose countdown was stopped by hand
        self.auto_run = 0  # episodes opened by themselves since anyone last touched anything
        self.positions = PositionStore(cfg.data_dir / "positions.json")  # where each film was left
        self.thumbs = ThumbMaker(cfg, ThumbStore(cfg.thumbs_dir))  # pictures over the seek bar (thumbs.py)

    # ---- messages -------------------------------------------------------------
    @property
    def ready(self) -> bool:
        return self.session is not None and self.session.stream is not None

    def media_public(self) -> Optional[dict]:
        if not self.ready:
            return None
        public = self.session.public()
        return {**public, "streamKbps": netpanel.stream_kbps(public, cfg.audio_kbps), "next": self.next_public(),
                "thumbs": self.thumbs.store.public(public["mediaKey"])}

    # ---- connection panel (netpanel.py) ---------------------------------------------------
    def on_netstat(self, client: Client, msg: dict) -> None:
        values = netstat_values(msg)
        if values is None or not client.netstat_bucket.take(time.monotonic()):
            return
        client.net = values
        self._relay(None, {"type": "netstat", "id": client.id, **values})

    def note_stall(self, client: Client) -> None:
        """A viewer reported a stall while the film ran: the third in five minutes tells the
        host and co-hosts why and what to do (netpanel.stall_notice)."""
        now = time.monotonic()
        if not self.room.playing or self.room.loading or now - self.last_jump < netpanel.STALL_CALM_AFTER_SEEK_S:
            return
        public = self.media_public()
        notice = netpanel.stall_notice(client, now, self.net_noticed, public and public["streamKbps"],
                                       cfg.connection == "funnel")
        if notice is not None:
            for target in self.room.approvers(exclude=client):
                self._relay_to(target, notice)

    def tracks(self) -> list[dict]:
        if not self.session:
            return []
        # An add-on's track carries the key its entry in the add-on list has (see addon_subtitles).
        return [{**t, "key": subtitle_key(t["url"])} if t.get("url") else t
                for t in self.store.list(self.session.source.media_key)]

    async def status(self, key: str, level: str = "info", **params) -> None:
        await self.room.broadcast({"type": "status", "key": key, "level": level, "params": params})

    async def broadcast_state(self) -> None:
        await self.room.broadcast(self.room.state_msg())

    async def broadcast_media(self) -> None:
        await self.room.broadcast({"type": "media", "media": self.media_public()})
        if self.ready:
            self.last_progress = self.session.progress()
            await self.room.broadcast({"type": "progress", **self.last_progress})

    async def broadcast_tracks(self) -> None:
        await self.room.broadcast({"type": "subtitles", "tracks": self.tracks()})

    def welcome(self, client: Client) -> dict:
        return {
            "type": "welcome",
            "clientId": client.id,
            "serverTime": now_ms(),
            "state": self.room.state_msg(),
            "media": self.media_public(),
            "progress": self.session.progress() if self.ready else None,
            "members": self.room.members_msg()["members"],
            "tracks": self.tracks(),
            "osEnabled": self.os.enabled,
            "opening": self.opening,
            "palette": list(PALETTE),
            "iceServers": ice_servers(cfg.ice_servers),
            "screen": self.room.screen_msg(),
            "chat": list(self.room.chat),
        }

    def _relay(self, sender: Optional[Client], msg: dict, lossy: bool = False) -> None:
        """Pass a pointer or drawing message to everyone else (everyone, with no sender) without
        waiting for it, so a slow viewer never holds up the sender's own commands (play, pause, seek)."""
        task = asyncio.create_task(self.room.broadcast(msg, exclude=sender, lossy=lossy))
        self._relays.add(task)
        task.add_done_callback(self._relays.discard)

    async def tell_viewers(self, msg: dict, exclude: Optional[Client] = None) -> None:
        """To those watching, not to pages still on the join screen."""
        for member in list(self.room.clients.values()):
            if member.joined and member is not exclude:
                self._relay_to(member, msg)

    def _here(self, client: Client) -> bool:
        """This viewer is in the room with another tab, too."""
        return bool(client.viewer) and any(c.joined and c is not client and c.viewer == client.viewer
                                           for c in self.room.clients.values())

    async def leave(self, client: Client, how: str = "left") -> None:
        """A viewer goes. `how`: "left" (closed the page), "lost" (cut off) or "removed" (by the
        host, who knows). Twice is harmless."""
        if client.id not in self.room.clients:
            return
        if client.joined and not self._here(client):
            viewer = client.viewer or client.id
            if how == "removed":
                self.attendance.forget(viewer)
            else:  # the others hear it after a moment, unless it was only a reload (_watch_room)
                self.attendance.left(viewer, Gone(client.name, self.film_key(), self.room.current_position(),
                                                  lost=how == "lost"))
        changed = self.room.remove(client.id)
        self.luma.pop(client.id, None)  # its picture no longer counts for the others
        await self.room.broadcast(self.room.members_msg())
        if changed:
            await self.broadcast_state()
        if self.room.screen == client.id:
            await self.set_screen(None)
        elif self.room.share_asks.pop(client.id, None) is not None:
            await self.room.broadcast(self.room.screen_msg())

    def film_key(self) -> Optional[str]:
        return self.session.source.media_key if self.session is not None else None

    async def arrived(self, client: Client, seen: object, again: bool = False) -> None:
        """A viewer pressed "Join" or is back after a cut: the others hear it, and when the film
        went on without them for a while, everyone can take it back to where they were. `again`: the
        page was in the room before. When nobody here knows of it, the server has restarted (settings
        saved) and everyone comes back at once: no news."""
        viewer = client.viewer or client.id
        back = self.attendance.back(viewer, self.film_key(), self.room.current_position(), seen)
        if viewer in self.room.held:
            await self.lost_one_back(viewer, back.missed_from if back is not None else None)
            back = Back(announce=True)  # nothing was missed: no card, only the news
        if back is None:
            key = None if again else "viewer_joined"
        elif back.announce and back.missed_from is None:
            key = "viewer_back"
        else:
            key = None  # a reload nobody noticed, or the card below says it
        if key is not None:
            await self.tell_viewers({"type": "status", "key": key, "level": "info", "params": {"name": client.name}},
                                    exclude=client)
        if back is not None and back.missed_from is not None:
            log.info("%s is back and missed %.0f s", client.name, self.room.current_position() - back.missed_from)
            await self.tell_viewers({"type": "returned", "id": client.id, "name": client.name,
                                     "at": round(back.missed_from, 1), "mediaKey": self.film_key(),
                                     "missed": round(self.room.current_position() - back.missed_from)})

    async def wait_for_lost(self, viewer: str, gone: Gone) -> None:
        """DROP_WAIT=wait: the film stops where this viewer was cut off (as for a stall: at most
        10 s back, and never to before the last seek) and goes on by itself when they are back.
        Whoever does not want to wait presses play."""
        if gone.film is None or gone.film != self.film_key() or not any(c.joined for c in self.room.clients.values()):
            return
        now_at = self.room.current_position()
        earliest = max(now_at - 10, self.jumped_to - 0.5)
        if self.room.hold(viewer, gone.name, gone.at if earliest <= gone.at < now_at else now_at):
            log.info("waiting for %s at %.1f", gone.name, self.room.position)
            await self.broadcast_state()

    async def lost_one_back(self, viewer: str, missed_from: Optional[float]) -> None:
        """Someone the film stands still for is here again: when they were the last one it goes on,
        from where their page had stopped, if that was well before (a cut is noticed late)."""
        self.room.held.pop(viewer, None)
        if not self.room.held:
            if missed_from is not None and abs(self.room.position - self.room.held_at) < 0.5:
                await self.seek(missed_from)
            if len({c.viewer or c.id for c in self.room.clients.values() if c.joined}) > 1:
                self.room.play()
        await self.broadcast_state()

    async def stop_empty_room(self) -> None:
        """Everyone has gone (laptops closed, the browser quit) while the film played. It used to
        run on to its end by itself, and the end forgets where the film was left; now it stops
        where the last viewer left it."""
        away = self.room.empty_for()
        if away is None or away < EMPTY_PAUSE_S:
            return
        _, left_at = self.room.empty
        self.room.empty = None
        self.room.pause()
        self.room.seek(left_at)
        self.note_position(flush=True)
        log.info("nobody in the room: stopped at %.1f", left_at)
        await self.broadcast_state()

    async def back_to_empty_room(self) -> None:
        """Someone is back before that: nobody saw what played meanwhile, so it plays again."""
        if self.room.empty_for() is not None:
            await self.seek(self.room.empty[1])
        self.room.empty = None

    def drop_dead(self, client: Client) -> None:
        """A send to this viewer failed or took longer than `room.SEND_TIMEOUT_S`: it would
        hear nothing more (a zombie with an open page and no state). It leaves the room at once,
        and its connection is closed so that the page, if it is still there, reconnects. Not on
        the turn of whoever was sending."""
        if client.id not in self.room.clients:
            return  # gone already (kicked, or the connection closed)

        async def drop() -> None:
            await self.leave(client, "lost")
            try:
                await asyncio.wait_for(client.ws.close(code=DEAD_CLOSE), timeout=5)
            except Exception:
                pass

        task = asyncio.create_task(drop())
        self._relays.add(task)
        task.add_done_callback(self._relays.discard)

    async def kick(self, target: Client) -> None:
        """The host removes someone, usually a ghost: a page left open on a phone, or a join
        that never finished while the server was slow. They go from the room at once; the page,
        if it is still there, is told so and does not reconnect by itself."""
        await self.leave(target, "removed")

        async def close() -> None:  # a dead connection may take a while: not on the host's turn
            await target.send({"type": "kicked"})
            target.alive = False
            try:
                await asyncio.wait_for(target.ws.close(code=KICKED_CLOSE), timeout=5)
            except Exception:
                pass

        task = asyncio.create_task(close())
        self._relays.add(task)
        task.add_done_callback(self._relays.discard)

    def _relay_to(self, target: Client, msg: dict) -> None:
        """Like `_relay`, to one viewer. Messages to the same viewer keep their order: each send
        waits for the previous one on that viewer's lock, and the lock serves in turn."""
        task = asyncio.create_task(target.send(msg))
        self._relays.add(task)
        task.add_done_callback(self._relays.discard)

    @staticmethod
    def _set_langs(client: Client, msg: dict) -> None:
        langs = msg.get("langs")
        clean = [x for x in dict.fromkeys(langs if isinstance(langs, list) else []) if isinstance(x, str) and LANG_RE.match(x)]
        client.langs, client.langs_guessed = clean[:LANGS_PER_VIEWER], msg.get("langsGuessed") is True

    async def tell_readers(self, lang: str, msg: dict) -> None:
        """To those who read subtitles in this language."""
        for client in list(self.room.clients.values()):
            if client.joined and lang in client.langs:
                self._relay_to(client, msg)

    def can_auto_translate(self, lang: str) -> bool:
        """AUTO_SUBS=translate is the host's own yes to the cost, for a language someone chose."""
        return cfg.ai_enabled and any(c.joined and not c.langs_guessed and lang in c.langs
                                      for c in self.room.clients.values())

    @staticmethod
    def _set_av(client: Client, msg: dict) -> bool:
        mic, cam = bool(msg.get("mic")), bool(msg.get("cam"))
        changed = (mic, cam) != (client.mic, client.cam)
        client.mic, client.cam = mic, cam
        return changed

    def log_report(self, client: Client, report: dict) -> None:
        """A viewer's player trouble: to the console and to data/playback.log (1 MB, then .old)."""
        title = self.session.source.title if self.session else "-"
        at = f"{report['position']:.1f}s" if "position" in report else "-"
        line = f"{client.name} [{report['kind']}] {title} @ {at}: {report.get('detail', '')} | {report.get('ua', '')}"
        log.warning("player: %s", line)
        path = cfg.data_dir / PLAYBACK_LOG
        try:
            if path.exists() and path.stat().st_size > PLAYBACK_LOG_MAX:
                path.replace(path.with_suffix(".old.log"))
            with path.open("a", encoding="utf-8") as fh:
                fh.write(time.strftime("%Y-%m-%d %H:%M:%S ") + line + "\n")
        except OSError as exc:
            log.warning("could not write %s: %s", path, exc)

    # ---- black picture and buffering, for playback.log ----------------------------------------
    def note_luma(self, client: Client, msg: dict) -> None:
        """A brightness sample from a playing page (see `presence.black_viewers`). Whoever sees
        black while someone else is bright at the same film moment gets a log line and `repair`."""
        sample = luma_sample(msg)
        now = time.monotonic()
        track = self.luma.setdefault(client.id, LumaTrack())
        if sample is None or not track.bucket.take(now):
            return
        track.samples.append((now, sample["t"], sample["luma"]))
        track.diag = sample
        for gone in [cid for cid in self.luma if cid not in self.room.clients]:
            del self.luma[gone]
        stream = self.session.stream.id if self.session and self.session.stream else None
        for cid in black_viewers({cid: list(tr.samples) for cid, tr in self.luma.items()}, now):
            tr, target = self.luma[cid], self.room.clients.get(cid)
            if target is None or now - tr.last_repair < REPAIR_INTERVAL_S:
                continue
            tr.last_repair = now
            tr.samples.clear()  # the next alarm needs new dark samples
            self.log_report(target, {"kind": "black_picture", "position": tr.diag["t"],
                                     "detail": describe_luma(tr.diag, stream)})
            self._relay_to(target, {"type": "repair"})

    def log_buffering(self, client: Client, msg: dict, since: Optional[float], released: bool = False) -> None:
        """A wait starts or ends: who, where, how long, and how much film they had in hand."""
        report: dict = {"kind": "buffering" if client.buffering else "buffered"}
        position = number(msg.get("position"), 0, 1e6)
        if position is not None:
            report["position"] = round(position, 1)
        parts = []
        if since is not None and not client.buffering:
            parts.append(f"waited {time.monotonic() - since:.1f} s")
        if released:
            parts.append("the room went on without them")
        ahead = number(msg.get("ahead"), 0, 3600)
        if ahead is not None:
            parts.append(f"{ahead:.1f} s in hand")
        report["detail"] = "; ".join(parts) or "waiting"
        self.log_report(client, report)

    # ---- websocket commands ---------------------------------------------------------
    async def handle(self, client: Client, msg: dict) -> None:
        kind = msg.get("type")
        if kind == "ping":
            await client.send({"type": "pong", "t0": msg.get("t0"), "ts": now_ms()})
        elif kind == "cursor":
            if msg.get("hidden"):
                self._relay(client, {"type": "cursor", "from": client.id, "hidden": True})
            else:
                at = point(msg.get("x"), msg.get("y"))
                if at is not None:
                    self._relay(client, {"type": "cursor", "from": client.id, "x": at[0], "y": at[1]}, lossy=True)
        elif kind == "poke":
            at = point(msg.get("x"), msg.get("y"))
            now = time.monotonic()
            if at is not None and now - client.last_poke >= POKE_INTERVAL_S:
                client.last_poke = now
                self._relay(client, {"type": "poke", "from": client.id, "x": at[0], "y": at[1]})
        elif kind == "draw":
            out = stroke_message(msg, client.id, client.color or PALETTE[0])
            if out is not None:
                self._relay(client, out)
        elif kind == "draw_erase":
            out = erase_message(msg, client.id)
            if out is not None:
                self._relay(client, out)
        elif kind == "draw_clear":
            self._relay(client, {"type": "draw_clear", "from": client.id})
        elif kind == "chat" and client.joined:
            # Back to the sender too: everyone sees the messages in the server's order.
            text = chat_text(msg.get("text"))
            if text is None:
                return
            if not client.chat_bucket.take(time.monotonic()):
                await client.send({"type": "status", "key": "chat_slow", "level": "error", "params": {}})
                return
            self.auto_run = 0
            self.room.chat_seq += 1
            out = {"type": "chat", "id": self.room.chat_seq, "from": client.id, "name": client.name,
                   "color": client.color, "text": text, "ts": now_ms()}
            self.room.chat.append(out)
            self._relay(None, out)
        elif kind == "report":
            report = playback_report(msg)
            if report is not None:
                if client.report_bucket.take(time.monotonic()):
                    self.log_report(client, report)
                if report["kind"] == "codec_failed":
                    await self.on_codec_failed(client)
        elif kind == "luma" and client.joined:
            self.note_luma(client, msg)
        elif kind == "color":  # the colour, the animal, or both
            changed = False
            color = str(msg.get("color", "")).lower()
            if color in PALETTE and color != client.color:
                client.color, changed = color, True
            animal = msg.get("animal")
            if animal in ANIMALS and animal != client.animal:
                client.animal, changed = animal, True
            if changed:
                await self.room.broadcast(self.room.members_msg())
        elif kind == "rtc":
            target = self.room.clients.get(str(msg.get("to", "")))
            data = rtc_data(msg.get("data"))
            if target is not None and target is not client and data is not None:
                self._relay_to(target, {"type": "rtc", "from": client.id, "data": data})
        elif kind == "av":
            if self._set_av(client, msg):
                await self.room.broadcast(self.room.members_msg())
        elif kind == "share_request":
            # Screen sharing. The host and co-hosts take the screen at once; anyone else asks
            # them first, unless none of them is in the room. The browser has already opened the
            # capture (it needs the click) but sends no picture until it owns the screen.
            if client.id == self.room.screen:
                return
            if self.room.is_trusted(client) or not self.room.approvers(exclude=client):
                await self.set_screen(client.id)
            else:
                self.room.share_asks[client.id] = time.monotonic()
                await self.room.broadcast(self.room.screen_msg())
        elif kind == "share_answer" and self.room.is_trusted(client):
            asker = str(msg.get("to", ""))
            if self.room.share_asks.pop(asker, None) is None:
                return  # answered by someone else already, or expired
            if msg.get("allow") and asker in self.room.clients:
                await self.set_screen(asker)
            else:
                await self.room.broadcast(self.room.screen_msg())
        elif kind == "share_stop":
            # The one sharing stops (or takes back their request); the host and co-hosts can stop anyone.
            if self.room.share_asks.pop(client.id, None) is not None and client.id != self.room.screen:
                await self.room.broadcast(self.room.screen_msg())
            elif self.room.screen is not None and (client.id == self.room.screen or (
                    self.room.is_trusted(client) and msg.get("to") == self.room.screen)):
                await self.set_screen(None)
        elif kind == "grant" and client.host:
            # The host trusts a friend with the film folders, or takes it back. Bound to the
            # friend's browser, not to the connection, so a reconnect keeps it.
            target = self.room.clients.get(str(msg.get("to", "")))
            if target is not None and not target.host and target.viewer:
                if msg.get("value"):
                    self.room.cohosts.add(target.viewer)
                else:
                    self.room.cohosts.discard(target.viewer)
                await self.room.broadcast(self.room.members_msg())
        elif kind == "kick" and client.host:
            target = self.room.clients.get(str(msg.get("to", "")))
            if target is not None and not target.host:
                await self.kick(target)
        elif kind == "hello":
            client.name = clean_name(msg.get("name"))
            first = not client.joined and not self._here(client)
            client.joined = True
            client.animal = msg.get("animal") if msg.get("animal") in ANIMALS else "ball"
            client.hevc = hevc_caps(msg.get("hevc"))
            self._set_av(client, msg)
            self._set_langs(client, msg)
            taken = {c.color for c in self.room.clients.values() if c is not client and c.color}
            client.color = pick_color(msg.get("color"), taken)
            if "hevc" in msg:
                self.log_hevc(client)
            await self.room.broadcast(self.room.members_msg())
            await self.back_to_empty_room()
            if first:
                await self.arrived(client, msg.get("seen"), again=msg.get("again") is True)
            await self.check_remote()
            await self.check_codecs(who=client)
            self.autosubs.soon(cfg.auto_subs)
        elif kind == "langs" and client.joined:
            self._set_langs(client, msg)
            self.autosubs.soon(cfg.auto_subs)
        elif kind == "netstat":
            self.on_netstat(client, msg)
        elif kind == "buffering":
            value = bool(msg.get("value"))
            if value:
                self.note_stall(client)
            since = client.buffering_since
            if self.room.set_buffering(client, value):
                self.log_buffering(client, msg, since)
                if value and self.room.playing:
                    # Pause everyone where the slow viewer stopped, so they miss nothing (at most
                    # 10 s back, in case the reported position is off, and never to before the
                    # last seek: a report sent just before it arrives just after). A paused room
                    # stays where it was paused.
                    try:
                        stalled_at = float(msg.get("position"))
                    except (TypeError, ValueError):
                        stalled_at = math.nan
                    earliest = max(self.room.position - 10, self.jumped_to - 0.5)
                    if math.isfinite(stalled_at) and earliest <= stalled_at < self.room.position:
                        self.room.seek(stalled_at)
                await self.broadcast_state()
                await self.room.broadcast(self.room.members_msg())
        elif kind == "next_stop" and client.joined:  # "Stop" on the countdown, "Not now" on the card before it
            if msg.get("mediaKey") == self.film_key():
                self.auto_off, self.auto_run = self.film_key(), 0
                await self.stop_auto_next()
        elif kind in ("play", "pause", "seek") and self.ready:
            self.auto_run = 0
            await self.stop_auto_next()
            if kind == "play":
                if self.room.current_position() >= self.session.duration - 1.0:
                    await self.seek(0.0)  # play again from the start
                if self.room.play():
                    await self.broadcast_state()
            elif kind == "pause" and self.room.pause(by=client):
                await self.broadcast_state()
            elif kind == "seek":
                try:
                    target = float(msg.get("position"))
                except (TypeError, ValueError):
                    return
                if math.isfinite(target):
                    await self.seek(target)

    async def set_screen(self, owner: Optional[str]) -> None:
        """Who shares their screen (None: nobody). The film pauses for everyone while a screen
        is shared and goes on afterwards if it was playing."""
        if owner is not None:
            self.room.share_asks.pop(owner, None)
        started = owner is not None and self.room.screen is None
        self.room.screen = owner
        if started and self.ready and self.room.pause():
            self.screen_paused = True
            await self.broadcast_state()
        await self.room.broadcast(self.room.screen_msg())
        if owner is None and self.screen_paused:
            self.screen_paused = False
            if self.ready and self.room.play():
                await self.broadcast_state()

    async def seek(self, target: float) -> None:
        session = self.session
        if session is None:
            return
        target = max(0.0, min(target, max(0.0, session.duration - 0.5)))
        self.last_jump = time.monotonic()
        self.jumped_to = target
        self.room.seek(target)
        if self.restart_task and not self.restart_task.done():
            self.restart_target = target  # picked up when the current restart finishes
            await self.broadcast_state()
            return
        session.set_viewers_hevc(self.joined_hevc())  # if an unsupported viewer left, next seek can return to copy
        if session.can_serve(target):
            await self.broadcast_state()
            return
        session.set_remote(self.remote_viewers())  # restarting anyway: made for whoever is here now
        self.room.set_loading(True)
        self.restart_target = target
        self.restart_task = asyncio.create_task(self._restart_loop(session))
        await self.broadcast_state()
        await self.status("restarting", at=round(target))

    def _cancel_restart(self) -> None:
        self.restart_target = None
        task = self.restart_task
        if task is not None and not task.done():
            task.cancel()
        self.restart_task = None

    async def set_audio(self, index: int) -> None:
        """Another sound track: the stream starts again where the room is, with it."""
        session = self.session
        if session is None or not session.set_audio(index):
            raise HTTPException(400, detail="bad_audio")
        await self.broadcast_media()
        await self.seek(self.room.current_position())

    async def _restart_loop(self, session: MediaSession) -> None:
        """Until no seek is left. Telling everyone at the end takes a while when a viewer's link is
        slow, and a seek of that moment still finds this task running and only leaves its target:
        so it is looked for once more, with nothing awaited between that and the end."""
        while True:
            await self._restart_until_done(session)
            if self.restart_target is None or session is not self.session:
                return
            self.room.set_loading(True)
            await self.broadcast_state()

    async def _restart_until_done(self, session: MediaSession) -> None:
        try:
            while self.restart_target is not None and session is self.session:
                target = self.restart_target
                self.restart_target = None
                if session.can_serve(target, slack=0):
                    continue
                try:
                    async with session.lock:
                        await session.start_at(target)
                except Exception as exc:  # keep the room usable whatever happened
                    log.exception("stream restart failed")
                    await self.status("stream_error", "error", detail=str(exc)[:300])
                    break
        finally:
            if session is self.session:
                self.room.set_loading(False)
                await self.broadcast_media()
                await self.broadcast_state()

    # ---- Funnel's relay: the bitrate follows the number of friends coming over it
    # (media.funnel_share). A film opens, and restarts for a far seek, with the number in the
    # room then. When more come while it plays, the stream is not restarted by itself, since
    # everyone's picture would stop for a few seconds: the host and co-hosts are asked once for
    # each new, higher number, and their answer restarts it where the room is. Fewer viewers ask
    # nothing (a better picture is not worth a cut); the next far seek or film picks it up.
    def remote_viewers(self) -> int:
        """Viewers who joined over Funnel; one per browser (`viewer` cookie), so that a page
        reconnecting before its old connection is gone does not count twice."""
        if not cfg.tailscale_funnel:
            return 0
        return len({c.viewer or c.id for c in self.room.clients.values() if c.joined and not c.host})

    async def check_remote(self) -> None:
        session = self.session
        if not self.ready or cfg.funnel_budget_kbps <= 0:
            return
        count = self.remote_viewers()
        if count <= session.notified_remote:
            return
        mode, kbps = session.plan_for(count)
        if (mode, kbps) == session.plan_for(session.remote):
            return  # the stream fits them as it is (a light film, or already at the floor)
        session.notified_remote = count
        msg = {"type": "retune", "count": count, "mode": mode, "kbps": kbps}
        for client in list(self.room.clients.values()):
            if self.room.is_trusted(client):
                self._relay_to(client, msg)

    async def retune(self) -> bool:
        """The host's answer: the stream again from where the room is, for the viewers here now."""
        session = self.session
        if not self.ready or not session.set_remote(self.remote_viewers()):
            return False
        await self.seek(self.room.current_position())
        return True

    # ---- HEVC copy capability & live fallback ------------------------------------
    def joined_hevc(self) -> list[dict]:
        """Joined viewers' HEVC capabilities (host included), with names for the film card."""
        return [{"name": c.name, **c.hevc} for c in self.room.clients.values() if c.joined]

    def log_hevc(self, client: Client) -> None:
        who = client.viewer or client.id
        sig = (client.hevc["main"], client.hevc["main10"], client.hevc["uhd"])
        if self.hevc_logged.get(who) == sig:
            return
        self.hevc_logged[who] = sig
        detail = " ".join(f"{k}={int(client.hevc[k])}" for k in ("main", "main10", "uhd"))
        self.log_report(client, {"kind": "hevc", "detail": detail})

    async def on_codec_failed(self, client: Client) -> None:
        if not client.joined:
            return
        client.hevc = no_hevc()
        await self.check_codecs(who=client)

    async def check_codecs(self, who: Optional[Client] = None) -> None:
        """Switch an active HEVC copy stream to transcode right away if any joined viewer
        cannot play it."""
        session = self.session
        if not self.ready or session is None:
            return
        was_hevc_copy = session.mode == "copy" and session.info.video_codec == "hevc"
        need_restart = session.set_viewers_hevc(self.joined_hevc())
        if was_hevc_copy and session.mode == "transcode" and need_restart:
            if who is not None:
                await self.status("hevc_fallback", name=who.name)
            await self.seek(self.room.current_position())

    # ---- opening media ------------------------------------------------------------
    async def _addon_torrent(self, stream: dict) -> dict:
        """Add an add-on's torrent to the helper and pick the file: the one the add-on named,
        else the largest video."""
        self.opening_hash = stream["infoHash"].lower()
        await self.status("torrent_adding")
        info = await self.helper.add(magnet(stream["infoHash"], stream.get("filename") or stream.get("title"),
                                            stream.get("trackers") or []))
        files = info.get("files", [])
        index = stream.get("fileIndex")
        if index is None or not any(f["index"] == index for f in files):
            videos = [f for f in files if f.get("isVideo")] or files
            if not videos:
                raise ValueError("no files in torrent")
            index = max(videos, key=lambda f: f["length"])["index"]
        return {"infoHash": info.get("infoHash", stream["infoHash"]), "fileIndex": index}

    async def _resolve_source(self, torrent: Optional[dict], path: Optional[str],
                              stream: Optional[dict] = None) -> MediaSource:
        if stream and stream["kind"] == "torrent":
            source = await self._resolve_source(await self._addon_torrent(stream), None)
        elif stream:
            await self.status("reading_hash")
            size, moviehash = await url_hash(stream["url"])
            key = moviehash or hashlib.sha1(stream["url"].encode()).hexdigest()[:16]
            source = MediaSource(kind="url", url=stream["url"], title=stream.get("filename") or "", size=size,
                                 media_key=key, moviehash=moviehash)
        if stream:
            source.content_type, source.content_id = stream["type"], stream["id"]
            name = stream.get("title") or ""
            if name:
                episode = episode_label(stream["id"])
                source.title = f"{name} {episode}".strip() if episode and episode not in name else name
            return source
        if torrent:
            info_hash = str(torrent.get("infoHash", "")).lower()
            self.opening_hash = info_hash
            index = int(torrent.get("fileIndex", -1))
            info = await self.helper.prepare(info_hash, index)
            entry = next((f for f in info.get("files", []) if f["index"] == index), None)
            if entry is None:
                raise ValueError("file not found in torrent")
            size = int(entry["length"])
            moviehash = None
            try:
                await self.status("reading_hash")
                head, tail = await asyncio.gather(
                    self.helper.read_range(info_hash, index, 0, min(CHUNK, size) - 1, timeout=180),
                    self.helper.read_range(info_hash, index, max(0, size - CHUNK), size - 1, timeout=180),
                )
                moviehash = hash_from_chunks(size, head, tail)
            except HelperError as exc:
                log.warning("could not hash torrent file: %s", exc)
            key = moviehash or hashlib.sha1(f"{info_hash}:{index}".encode()).hexdigest()[:16]
            return MediaSource(
                kind="torrent", url=self.helper.file_url(info_hash, index), title=entry["name"], size=size,
                media_key=key, moviehash=moviehash, info_hash=info_hash, file_index=index,
            )
        file_path = local_path(path)
        if not file_path.is_file():
            raise ValueError(f"file not found: {file_path}")
        moviehash = await asyncio.to_thread(hash_file, file_path)
        return MediaSource(
            kind="file", url=str(file_path.resolve()), title=file_path.name, size=file_path.stat().st_size,
            media_key=moviehash, moviehash=moviehash,
        )

    async def open_media(self, torrent: Optional[dict] = None, path: Optional[str] = None,
                         audio: Optional[int] = None, stream: Optional[dict] = None,
                         audio_lang: Optional[str] = None, content: Optional[dict] = None) -> None:
        async with self.open_lock:
            self.opening = True
            session: Optional[MediaSession] = None
            try:
                await self.status("opening")
                source = await self._resolve_source(torrent, path, stream)
                if content:  # the next episode of an add-on's series: its id, for subtitles
                    source.content_type, source.content_id = content["type"], content["id"]
                await self.status("probing")
                info = await probe(cfg, source.url, timeout=240)
                if audio is None and audio_lang:
                    audio = same_language_audio(info, audio_lang)
                session = MediaSession(cfg, source, info, audio, remote=self.remote_viewers(),
                                       viewers_hevc=self.joined_hevc())
                self.note_position()  # the same film opened again: from where it is now
                resume = self.positions.resume_at(source.media_key, session.duration)
                await self.status("stream_starting", mode=session.mode, reason=session.mode_reason)
                await session.start_at(resume or 0.0)
                upcoming = await self.find_next(session)  # before the switch: the room waits for nothing
                if session.info.video_codec == "hevc" and session.set_viewers_hevc(self.joined_hevc()):
                    session.set_remote(self.remote_viewers())
                    await session.start_at(resume or 0.0)
            except (MediaError, HelperError, OSError, ValueError) as exc:
                if session is not None:
                    session.stop()
                log.warning("open failed: %s", exc)
                await self.status("open_failed", "error", detail=str(exc)[:300])
                await self._drop_opening_torrent()
                return
            except asyncio.CancelledError:
                # Cancelled, or another film was opened instead: the film playing so far goes on.
                if session is not None:
                    session.stop()
                log.info("open cancelled")
                await self.status("open_cancelled")
                await self._drop_opening_torrent()
                raise
            finally:
                self.opening = False
                self.opening_hash = None
            self.note_position(flush=True)  # where the film playing so far was left
            self._cancel_restart()
            old, self.session = self.session, session
            if old is not None:
                old.stop()
                await self._drop_torrent(old.source.info_hash, keep=source.info_hash)
            self.download_throttled = False
            self.room.reset()
            self.jumped_to = resume or 0.0
            if resume:
                self.room.seek(resume)  # paused there; everyone is told and may start from 0
            self.next_item = upcoming
            self.auto_off = None
            # State first: clients pick their start position from it when the new stream loads.
            await self.broadcast_state()
            await self.broadcast_media()
            await self.broadcast_tracks()
            await self.status("stream_ready", mode=session.mode, title=source.title)
            if resume:
                await self.room.broadcast({"type": "resumed", "at": round(resume, 1), "mediaKey": source.media_key})
            self.embedded_soon(session)
            self.autosubs.soon(cfg.auto_subs, opened=True)
            self.thumbs_soon(session)

    # ---- the next episode and resuming (episodes.py, positions.py)
    # The next episode is the video after the one playing in the same torrent, or in the same
    # folder (a film folder or, for the host, any folder on this computer). The server keeps
    # what to open; the page sees only a label and asks POST /api/media/next.
    def next_public(self) -> Optional[dict]:
        item = self.next_item
        return {"label": item["label"], "kind": item["kind"]} if item else None

    async def find_next(self, session: MediaSession) -> Optional[dict]:
        try:
            return await asyncio.wait_for(self._find_next(session), 10)
        except Exception as exc:  # a missing next episode never keeps a film from opening
            log.info("no next episode: %r", exc)
            return None

    async def _find_next(self, session: MediaSession) -> Optional[dict]:
        src = session.source
        audio_lang = None
        if len(session.info.audio) > 1 and session.audio:
            audio_lang = subtitle_lang((session.audio.get("tags") or {}).get("language"))
        item: Optional[dict] = None
        if src.kind == "torrent" and src.info_hash:
            info = await self.helper.info(src.info_hash)
            videos = {str(f.get("path") or f["name"]).replace("\\", "/"): f
                      for f in info.get("files", []) if f.get("isVideo")}
            current = next((p for p, f in videos.items() if f["index"] == src.file_index), None)
            after = current and episodes.pick_next(list(videos), current)
            if after:
                item = {"kind": "torrent", "label": episodes.label(after), "sure": episodes.follows(current, after),
                        "torrent": {"infoHash": src.info_hash, "fileIndex": videos[after]["index"]}}
                content = next_content(src.content_type, src.content_id, episodes.episode(after))
                if content:
                    item["content"] = content
        elif src.kind == "file":
            path = Path(src.url)
            names = await asyncio.to_thread(sibling_videos, path.parent)
            after = episodes.pick_next(names, path.name) if path.name in names else None
            if after:
                kind = "library" if in_library(path) else "local"
                item = {"kind": kind, "label": episodes.label(after), "sure": episodes.follows(path.name, after),
                        "path": str(path.parent / after)}
        if item is not None and audio_lang and audio_lang != "und":
            item["audioLang"] = audio_lang
        return item

    def open_next(self) -> None:
        item = self.next_item
        self.start_open(torrent=item.get("torrent"), path=item.get("path"),
                        audio_lang=item.get("audioLang"), content=item.get("content"))

    # NEXT_EPISODE=auto: at the end of an episode every page counts down and shows a button to stop
    # it; then the next one opens and starts. The server decides, so the host need not be there.
    async def plan_auto_next(self, session: MediaSession) -> None:
        item, film = self.next_item, session.source.media_key
        if cfg.next_episode != "auto" or item is None or not item.get("sure") or self.opening or film == self.auto_off:
            return
        if cfg.drop_wait == "wait" and self.attendance.just_lost(film, 60):
            return  # cut off right at the end: the next one does not start without them
        if self.auto_run >= AUTO_NEXT_IN_A_ROW:
            await self.status("auto_next_rest", n=self.auto_run)  # everyone may be asleep
            return
        await self.stop_auto_next()
        self.auto_counting = True
        await self.tell_viewers({"type": "next_soon", "in": AUTO_NEXT_S, "label": item["label"], "mediaKey": film})

        async def count_down() -> None:
            await asyncio.sleep(AUTO_NEXT_S)
            self.auto_counting = False
            await self.tell_viewers({"type": "next_soon", "in": 0})
            if (session is self.session and item is self.next_item and not self.opening and not self.room.playing
                    and self.room.screen is None and self._anyone()):
                self.auto_run += 1
                await self._open_next_and_play()
        self.auto_task = asyncio.create_task(count_down())

    async def stop_auto_next(self) -> None:
        """Someone pressed something: the countdown ends, and what is opening waits for a press."""
        task, self.auto_task = self.auto_task, None
        if task is not None:
            task.cancel()
        if self.auto_counting:
            self.auto_counting = False
            await self.tell_viewers({"type": "next_soon", "in": 0})

    async def _open_next_and_play(self) -> None:
        before = self.session
        self.open_next()
        await asyncio.wait([self.open_task])
        session = self.session
        if session is None or session is before:
            return  # it did not open: the message says why
        await asyncio.sleep(AUTO_START_S)
        if session is self.session and self.ready and self.room.screen is None and self._anyone() and self.room.play():
            await self.broadcast_state()

    def _anyone(self) -> bool:
        return any(c.joined for c in self.room.clients.values())

    def note_position(self, flush: bool = False) -> None:
        """Remembers where the room is in the film playing (written every 15 s at most)."""
        session = self.session
        if session is not None and session.stream is not None:
            self.positions.note(session.source.media_key, self.room.current_position(), session.duration,
                                session.source.title)
        if flush:
            self.positions.flush()
        else:
            self.positions.maybe_save()

    # ---- subtitles inside the film's file
    # Text subtitle streams (an MKV's Turkish, English... tracks) become tracks of their own, in
    # sync with the file by nature (hashMatch). They are spread over the whole file, so reading
    # them means reading all of it: a file on this computer at once; a torrent once it has fully
    # downloaded (throttle_loop looks every 5 s); an add-on's web address not at all (that would
    # download the whole film once more). Once per film per run, and never twice the same stream.
    def embedded_soon(self, session: MediaSession) -> None:
        key = session.source.media_key
        if not session.info.subtitles or key in self.embedded_tried or session.source.kind == "url":
            return
        have = {t.get("stream") for t in self.store.list(key) if t.get("source") == "embedded"}
        if all(s["index"] in have for s in session.info.subtitles):
            self.embedded_tried.add(key)
            return
        self.embedded_task = asyncio.create_task(self.extract_embedded(session))

    async def extract_embedded(self, session: MediaSession) -> None:
        key = session.source.media_key
        if key in self.embedded_tried:
            return
        if session.source.kind == "torrent":
            try:
                info = await self.helper.info(session.source.info_hash)
            except HelperError:
                return
            files = [f for f in info.get("files", []) if f.get("index") == session.source.file_index]
            if not files or files[0].get("progress", 0) < 1:
                return  # not all of it is here yet: the next look
            if key in self.embedded_tried:
                return  # a slow answer: the look after this one was faster
        self.embedded_tried.add(key)
        have = {t.get("stream") for t in self.store.list(key) if t.get("source") == "embedded"}
        wanted = [s for s in session.info.subtitles if s["index"] not in have]
        try:
            texts = await extract_subtitles(cfg, session.source.url, wanted)
        except MediaError as exc:
            log.warning("subtitles in the file could not be read: %s", exc)
            return
        added = 0
        for number, stream in enumerate(wanted, start=1):
            text = texts.get(stream["index"])
            if not text:
                continue
            try:
                cues = parse_cues(text)
            except SubtitleError:
                continue
            tags = stream.get("tags") or {}
            label = re.sub(r"[\x00-\x1f\x7f]", "", str(tags.get("title") or "")).strip()[:60] or f"#{number}"
            extra = {"stream": stream["index"], "hashMatch": True}
            if (stream.get("disposition") or {}).get("forced"):  # only the signs and the foreign lines
                extra["forced"] = True
                label += " (forced)"
            self.store.add(key, subtitle_lang(tags.get("language")), label, "embedded", cues, extra)
            added += 1
        log.info("%d subtitles from the file of %s", added, session.source.title)
        if added and self.session is session:
            await self.broadcast_tracks()
            await self.status("embedded_subs", n=added)

    # ---- pictures over the seek bar (thumbs.py): made once per film, sent in `media` when ready
    def thumbs_soon(self, session: MediaSession) -> None:
        self.thumbs.soon(session, self._torrent_complete, self._thumbs_ready)

    async def _torrent_complete(self, session: MediaSession) -> bool:
        try:
            info = await self.helper.info(session.source.info_hash)
        except HelperError:
            return False
        files = [f for f in info.get("files", []) if f.get("index") == session.source.file_index]
        return bool(files) and files[0].get("progress", 0) >= 1

    async def _thumbs_ready(self, session: MediaSession) -> None:
        if self.session is session and self.ready:
            await self.broadcast_media()

    def start_open(self, **kwargs) -> None:
        self.opening = True  # at once: a second request now finds it busy and cancels it
        self.open_task = asyncio.create_task(self.open_media(**kwargs))

    async def cancel_open(self) -> None:
        """Stops a film that is still opening (a torrent without peers can take many minutes)."""
        task = self.open_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.wait([task], timeout=15)

    async def _drop_torrent(self, info_hash: Optional[str], keep: Optional[str] = None) -> None:
        """Stop downloading a torrent that is no longer needed (files stay on disk until cleanup)."""
        if not info_hash or info_hash == keep or info_hash == self.opening_hash:
            return
        try:
            await self.helper.remove(info_hash)
        except HelperError:
            pass

    async def _drop_opening_torrent(self) -> None:
        """A torrent that did not open stops downloading, unless the film playing is that torrent."""
        playing = self.session.source.info_hash if self.session is not None else None
        if self.opening_hash and self.opening_hash != playing:
            try:
                await self.helper.remove(self.opening_hash)
            except HelperError:
                pass

    async def close_media(self) -> None:
        await self.stop_auto_next()
        await self.cancel_open()
        self._cancel_restart()
        self.note_position(flush=True)
        self.next_item = None
        self.thumbs.stop()
        old_hash = None
        if self.session is not None:
            old_hash = self.session.source.info_hash
            self.session.stop()
            self.session = None
        if old_hash:
            await self._drop_torrent(old_hash)
        self.room.reset()
        await self.broadcast_media()
        await self.broadcast_state()
        await self.broadcast_tracks()

    # ---- subtitles ------------------------------------------------------------------
    def _require_session(self) -> MediaSession:
        if self.session is None:
            raise HTTPException(409, detail="no_media")
        return self.session

    async def add_uploaded_subtitle(self, data: bytes, filename: str, lang: str, label: str) -> dict:
        session = self._require_session()
        cues = parse_cues(decode_bytes(data, lang))
        track = self.store.add(session.source.media_key, lang, label or filename, "upload", cues,
                               extra={"fileName": filename})
        await self.broadcast_tracks()
        return track

    async def search_subtitles(self, languages: list[str]) -> dict:
        session = self._require_session()
        if not self.os.enabled:
            raise HTTPException(400, detail="os_not_configured")
        langs: list[str] = []
        for lang in languages:
            code = lang.strip().lower()
            if LANG_RE.match(code) and code not in langs:
                langs.append(code)
        if not langs:
            raise HTTPException(400, detail="no_languages")
        langs = langs[:5]

        results: list[dict] = []
        if session.source.moviehash:
            results += await self.os.search(langs, moviehash=session.source.moviehash)
        missing = [lang for lang in langs if pick_best(results, lang) is None]
        content_id = session.source.content_id or ""
        if missing and content_id.startswith("tt"):  # opened from an add-on: the film's id beats its title
            results += await self.os.search(missing, imdb_id=content_id)
            missing = [lang for lang in missing if pick_best(results, lang) is None]
        if missing:
            results += await self.os.search(missing, query=clean_title(session.source.title))

        added, not_found = [], []
        for lang in langs:
            best = pick_best(results, lang)
            if best is None:
                not_found.append(lang)
                continue
            added.append(await self.take_opensubtitle(session, best, lang))
        await self.broadcast_tracks()
        return {"added": added, "notFound": not_found}

    async def take_opensubtitle(self, session: MediaSession, best: dict, lang: str) -> dict:
        """Downloads a search result into the film's subtitles; one that is there costs nothing."""
        attrs = best["attributes"]
        file_id = attrs["files"][0]["file_id"]
        existing = self.store.find(session.source.media_key, fileId=file_id)
        if existing:
            return existing
        data, meta = await self.os.download(file_id)
        cues = parse_cues(decode_bytes(data, lang))
        release = (attrs.get("release") or attrs["files"][0].get("file_name") or "").strip()
        return self.store.add(
            session.source.media_key, lang, release[:80] or "OpenSubtitles", "opensubtitles", cues,
            extra={"fileId": file_id, "hashMatch": bool(attrs.get("moviehash_match")),
                   "remaining": meta.get("remaining")},
        )

    async def addon_subtitles(self, session: Optional[MediaSession] = None) -> list[dict]:
        """Subtitles the add-ons offer for the open film, found by its id and file hash."""
        src = (session or self._require_session()).source
        if not src.content_id:
            return []
        # Each carries a `key`; a track made from it has the same one, so the page sees which
        # are in the room (and which no longer are, after a delete) without a new search.
        return await self.addons.subtitles(src.content_type, src.content_id, src.moviehash, src.size, src.title)

    def ai_translation(self, source_id: str, lang: str) -> Optional[dict]:
        """A translation of this subtitle into this language made before: it costs nothing again."""
        if self.session is None:
            return None
        return self.store.find(self.session.source.media_key, source="ai", lang=lang, fromTrack=source_id)

    async def translate_subtitle(self, source: dict, lang: str) -> None:
        """Runs in the background (see the API). Everyone sees one notice that follows the steps;
        the translation then joins everyone's subtitle list. It belongs to its film: when the room
        opens another one meanwhile, it finishes quietly (it is paid for) and is there next time."""
        session = self.session
        key, title = session.source.media_key, session.source.title
        memo_key = (key, source["id"], lang, cfg.ai_label)
        memo = self.unfinished.setdefault(memo_key, translate.Memo())

        async def tell(status: str, level: str = "info", **params) -> None:
            if self.session is not None and self.session.source.media_key == key:
                await self.status(status, level, lang=lang, **params)

        try:
            model = translate.model_for(cfg)
            kind = "MT" if cfg.ai_service else "AI"  # machine translation or a language model
            label, model_name = f"{kind} · {cfg.ai_label}", cfg.ai_model  # the settings may change meanwhile
            cues = self.store.cues(key, source["id"])

            async def progress(done: int, total: int) -> None:
                await tell("translating", done=done, total=total)

            await progress(0, 0)
            result = await translate.translate(
                model, cues, source["lang"], lang, title=title,
                brief=self.briefs.get((key, source["id"])), progress=progress, memo=memo)
            self.unfinished.pop(memo_key, None)
            if result.brief:
                self.briefs[(key, source["id"])] = result.brief
            track = self.store.add(key, lang, label, "ai", result.cues,
                                   extra={"fromTrack": source["id"], "model": model_name})
            if self.session is not None and self.session.source.media_key == key:
                await self.broadcast_tracks()
            await tell("translated", track=track["id"], label=track["label"], missing=result.missing)
        except translate.TranslateError as exc:
            log.warning("translation failed: %s", exc)
            await tell("translate_failed", "error", code=exc.code, detail=str(exc)[:200])
        except Exception as exc:  # keep the room usable whatever happened
            log.exception("translation failed")
            await tell("translate_failed", "error", code="ai_error", detail=str(exc)[:200])
        finally:
            self.translating.pop(key, None)

    # ---- subtitle-to-subtitle alignment (server/align.py) ----
    def aligned_track(self, source_id: str, reference_id: str) -> Optional[dict]:
        """This subtitle aligned to this reference before: the same pair is not aligned twice."""
        if self.session is None:
            return None
        return self.store.find(self.session.source.media_key, source="aligned", fromTrack=source_id,
                               reference=reference_id)

    def has_sound(self) -> bool:
        """The film's sound may be listened to (speech.py reads the whole file): a file on this
        computer, or a torrent. That a torrent is all here is asked when it starts."""
        session = self.session
        return session is not None and bool(session.audio) and session.source.kind in ("file", "torrent")

    async def _speech(self, session: MediaSession) -> list:
        """When people speak in the film. Kept for the next subtitle of the same film."""
        audio = session.audio
        key = (session.source.media_key, audio["index"])
        if self.sound[0] != key:
            if session.source.kind == "torrent" and not await self._torrent_complete(session):
                raise align.AlignError("the torrent is not all here yet", "align_not_ready")
            spans = await speech.listen(cfg, session.source.url, audio, lambda: session is self.session)
            self.sound = (key, spans)
        return self.sound[1]

    async def align_subtitle(self, source: dict, reference: Optional[dict]) -> dict:
        """Fits `source` onto `reference` (None: the film's sound) in a worker thread; the result
        joins everyone's list as a new subtitle. Everyone sees one notice for it. Raises
        align.AlignError."""
        session = self.session
        key = session.source.media_key
        about = {"lang": source["lang"], "label": source["label"], "sound": reference is None}
        self.aligning = source["id"]
        try:
            await self.status("aligning", **about)
            cues = self.store.cues(key, source["id"])
            if reference is None:
                result = await asyncio.to_thread(align.align_to_sound, await self._speech(session), cues)
            else:
                result = await asyncio.to_thread(align.align, self.store.cues(key, reference["id"]), cues)
            summary = result.summary()
            log.info("aligned %s to %s: %s", source["id"], reference["id"] if reference else "the sound", summary)
            if reference is not None and result.score < align.MIN_SCORE:
                raise align.AlignError(f"confidence {result.score:.2f}", "align_unsure")
            if session is not self.session:
                raise align.AlignError("the film was closed", "no_media")
            track = self.store.add(key, source["lang"], source["label"], "aligned", result.apply(cues),
                                   extra={"fromTrack": source["id"], "reference": reference["id"] if reference else SOUND,
                                          "alignment": summary})
            await self.broadcast_tracks()
            await self.status("aligned", **about, track=track["id"], **{k: summary[k] for k in
                                                                       ("shift", "fps", "scale", "segments", "score")})
            return track
        except align.AlignError as exc:
            log.info("%s was not aligned: %s", source["id"], exc)
            await self.status("align_failed", "error", **about, code=exc.code)
            raise
        except Exception as exc:  # keep the room usable whatever happened
            log.exception("alignment failed")
            await self.status("align_failed", "error", **about, code="align_failed")
            raise align.AlignError(str(exc)[:200]) from exc
        finally:
            self.aligning = None

    async def add_addon_subtitle(self, ref: str) -> dict:
        track = await self.take_addon_subtitle(self._require_session(), ref)
        await self.broadcast_tracks()
        return {**track, "key": subtitle_key(track["url"])}

    async def take_addon_subtitle(self, session: MediaSession, ref: str) -> dict:
        item = self.addons.lookup(ref)
        if not item or item.get("kind") != "subtitle":
            raise HTTPException(404, detail="unknown_subtitle")
        existing = self.store.find(session.source.media_key, url=item["url"])
        if existing:
            return existing
        data = await self.addons.download(item["url"], MAX_SUBTITLE_BYTES)
        cues = parse_cues(decode_bytes(data, item["lang"]))
        return self.store.add(session.source.media_key, item["lang"], item.get("label") or item["addon"], "addon", cues,
                              extra={"url": item["url"]})

    # ---- background loops ---------------------------------------------------------------
    async def progress_loop(self) -> None:
        while True:
            await asyncio.sleep(2)
            try:
                await self._check_progress()
            except Exception:
                log.exception("progress loop")

    async def _check_progress(self) -> None:
        session = self.session
        if session is None or session.stream is None:
            return
        if self.room.running() and session.duration and self.room.current_position() >= session.duration - 0.2:
            # End of the film: stop the clock instead of running past the end.
            self.room.pause()
            self.room.seek(session.duration)
            await self.broadcast_state()
            if session is not self.session or session.stream is None:
                return
            await self.plan_auto_next(session)
        self.note_position()
        progress = session.progress()
        if progress != self.last_progress:
            self.last_progress = progress
            await self.room.broadcast({"type": "progress", **progress})
            if session is not self.session or session.stream is None:
                return
        stream = session.stream
        restarting = self.restart_task is not None and not self.restart_task.done()
        if stream.running or progress["ended"] or restarting:
            return
        # ffmpeg died before the end of the film: restart where the room is.
        if session.auto_restarts < 3:
            session.auto_restarts += 1
            target = self.room.current_position()
            log.warning("ffmpeg exited (%s), restarting at %.1f", stream.returncode, target)
            await self.status("stream_recovering", "error", detail=stream.log_tail(3))
            if session is not self.session or session.stream is None:
                return
            if self.restart_task is not None and not self.restart_task.done():
                return
            self.room.seek(target)
            self.room.set_loading(True)
            self.restart_target = target
            self.restart_task = asyncio.create_task(self._restart_loop(session))
            await self.broadcast_state()
        elif session.auto_restarts == 3:
            session.auto_restarts += 1
            await self.status("stream_error", "error", detail=stream.log_tail(4))

    async def watchdog_loop(self) -> None:
        """A screen share request nobody answers runs out; a room everyone has left stops playing;
        when the optional 60 s rule is on (`buffer_wait == "skip"`), a client stuck buffering for
        too long no longer holds the room."""
        while True:
            await asyncio.sleep(1)
            try:
                await self._watch_room()
            except Exception:  # one bad moment must not end the watch for the rest of the evening
                log.exception("watchdog loop")

    async def _watch_room(self) -> None:
        expired = self.room.expired_share_asks()
        if expired:
            for client_id in expired:
                self.room.share_asks.pop(client_id, None)
            await self.room.broadcast(self.room.screen_msg())
        await self.stop_empty_room()
        self.awake.watch(self.room.playing, any(c.joined for c in self.room.clients.values()))
        for viewer, gone in self.attendance.due():
            await self.tell_viewers({"type": "status", "key": "viewer_lost" if gone.lost else "viewer_left",
                                     "level": "info", "params": {"name": gone.name}})
            if gone.lost and cfg.drop_wait == "wait":
                await self.wait_for_lost(viewer, gone)
        if cfg.buffer_wait == "skip":
            for client in self.room.expired_buffering():
                log.info("ignoring buffering client %s", client.name)
                since = client.buffering_since
                if self.room.release_buffering(client):
                    self.log_buffering(client, {}, since, released=True)
                    await self.broadcast_state()
                    await self.room.broadcast(self.room.members_msg())

    async def throttle_loop(self) -> None:
        """Slow the torrent down once ffmpeg is far ahead of playback, so the
        download does not crowd the host's connection (bufferbloat)."""
        while True:
            await asyncio.sleep(5)
            try:
                session = self.session
                if session is not None and session.source.kind == "torrent":
                    self.embedded_soon(session)
                    self.thumbs_soon(session)
                if session is None or session.source.kind != "torrent" or session.stream is None:
                    if self.download_throttled:
                        await self.helper.throttle(download_kb=0)
                        self.download_throttled = False
                    continue
                lead = session.produced_end() - self.room.current_position()
                if not self.download_throttled and lead > 600:
                    rate_kb = max(256, int(session.info.bitrate_kbps / 8 * 1.5))
                    await self.helper.throttle(download_kb=rate_kb)
                    self.download_throttled = True
                elif self.download_throttled and lead < 240:
                    await self.helper.throttle(download_kb=0)
                    self.download_throttled = False
            except HelperError:
                pass
            except Exception:
                log.exception("throttle loop")


def same_language_audio(info, lang: str) -> Optional[int]:
    """The sound track in this language (the one chosen for the episode before), if the file has one."""
    return next((i for i, a in enumerate(info.audio)
                 if subtitle_lang((a.get("tags") or {}).get("language")) == lang), None)


def next_content(content_type: Optional[str], content_id: Optional[str],
                 episode: Optional[tuple[int, int]]) -> Optional[dict]:
    """An add-on's series episode id ("tt0903747:1:2") for the next file, so its subtitles are found by id."""
    match = re.fullmatch(r"([^:]+):(\d+):(\d+)", content_id or "")
    if not match or not episode:
        return None
    return {"type": content_type or "series", "id": f"{match.group(1)}:{episode[0]}:{episode[1]}"}


SIBLINGS_MAX = 2000


def sibling_videos(folder: Path) -> list[str]:
    """The names of the videos in a folder (not in its subfolders)."""
    names = []
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if library.is_video(entry.name) and entry.is_file():
                    names.append(entry.name)
                    if len(names) >= SIBLINGS_MAX:
                        break
    except OSError:
        return []
    return names


def in_library(path: Path) -> bool:
    try:
        resolved = path.resolve()
        return any(resolved.is_relative_to(root.resolve()) for root in cfg.library_dirs)
    except OSError:
        return False


ctl = Controller()
update_check = updates.UpdateCheck(cfg.update_url)  # a newer release: the host's notice


def _key_ok(value: Optional[str]) -> bool:
    return bool(value) and secrets.compare_digest(value.encode(), cfg.access_key.encode())


def authorized(conn) -> bool:
    return _key_ok(conn.cookies.get(COOKIE)) or _key_ok(conn.query_params.get("k"))


def host_name(value: str) -> str:
    """The name part of a Host header: "localhost:8000" -> "localhost", "[::1]:8000" -> "::1"."""
    value = value.strip().lower()
    if value.startswith("["):
        return value[1:].split("]", 1)[0]
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


def is_local(request: HTTPConnection) -> bool:
    """The host at this computer, opening the localhost link. Tailscale Serve also connects
    from 127.0.0.1, so the address alone is not enough: the Host header must be a local name
    and no proxy header may be present."""
    if not request.client or request.client.host not in LOCAL_HOSTS:
        return False
    if host_name(request.headers.get("host", "")) not in LOCAL_HOSTS:
        return False
    return not any(name in request.headers for name in PROXY_HEADERS)


def is_trusted(request: HTTPConnection) -> bool:
    """The host, or a friend the host trusted (co-host): film folders, screen sharing without asking."""
    return is_local(request) or ctl.room.is_cohost(request.cookies.get(VIEWER_COOKIE, ""))


def can_change_media(request: HTTPConnection) -> bool:
    """Opening and closing films: everyone by default, MEDIA_CONTROL=trusted keeps it to the trusted."""
    return cfg.media_control != "trusted" or is_trusted(request)


def require_media_control(request: HTTPConnection) -> None:
    if not can_change_media(request):
        raise HTTPException(403, detail="media_trusted_only")


def can_translate(request: HTTPConnection) -> bool:
    """Translating costs the host money: the host and co-hosts by default, AI_TRANSLATE=everyone opens it."""
    return cfg.ai_translate == "everyone" or is_trusted(request)


def with_viewer(request: Request, response: Response) -> Response:
    if not request.cookies.get(VIEWER_COOKIE):
        response.set_cookie(VIEWER_COOKIE, secrets.token_urlsafe(12), max_age=60 * 60 * 24 * 365,
                            httponly=True, samesite="lax")
    return response


class HideKey(logging.Filter):
    """uvicorn writes every request line to the log, and an invite link carries the room's key:
    `GET /?k=…`. The log is what people send when something goes wrong."""

    KEY = re.compile(r"([?&]k=)[^&\s\"]+")

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(self.KEY.sub(r"\1***", a) if isinstance(a, str) else a for a in record.args)
        return True


def _setup_logging() -> None:
    for name in ("uvicorn.access", "uvicorn.error"):
        uvicorn_log = logging.getLogger(name)
        if not any(isinstance(f, HideKey) for f in uvicorn_log.filters):
            uvicorn_log.addFilter(HideKey())
    logger = logging.getLogger("cowatch")
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%H:%M:%S"))
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _setup_logging()
    clear_hls_dir(cfg)
    # Which graphics card encoder works takes a few seconds to find out: ready before a film needs it.
    encoder_check = asyncio.create_task(asyncio.to_thread(prepare_converting, cfg))
    if cfg.addons_stremio and not ctl.addons.user_urls():
        try:
            await ctl.addons.import_urls(await asyncio.to_thread(stremio.addon_urls))
        except StremioError as exc:
            log.info("Stremio add-ons were not imported: %s", exc)
    ctl.tasks = [
        asyncio.create_task(ctl.progress_loop()),
        asyncio.create_task(ctl.watchdog_loop()),
        asyncio.create_task(ctl.throttle_loop()),
    ]
    if cfg.update_check:
        ctl.tasks.append(asyncio.create_task(update_check.loop(cfg.update_delay_s)))
    yield
    ctl.awake.hold(False)
    ctl.note_position(flush=True)
    ctl.thumbs.stop()
    ctl._cancel_restart()
    ctl.autosubs.stop()
    if ctl.auto_task is not None:
        ctl.auto_task.cancel()
    if ctl.open_task is not None and not ctl.open_task.done():
        ctl.open_task.cancel()
    encoder_check.cancel()
    for task in ctl.tasks:
        task.cancel()
    if ctl.session is not None:
        ctl.session.stop()
    await ctl.helper.aclose()
    await ctl.addons.aclose()


app = FastAPI(title="Co-Watch", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


# The room is never shown inside another site's page (clicks could be stolen there), files are only
# what their type says, and no other site learns the address of the room.
SAFE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
}


@app.middleware("http")
async def require_key(request: Request, call_next):
    path = request.url.path
    if (path.startswith("/api/") or path.startswith("/hls/")) and not authorized(request):
        response = JSONResponse({"detail": "unauthorized"}, status_code=401)
    else:
        response = await call_next(request)
    for name, value in SAFE_HEADERS.items():
        response.headers.setdefault(name, value)
    return response


UNAUTHORIZED_PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Co-Watch</title><body style="font-family:system-ui;background:#111;color:#ddd;display:grid;place-items:center;height:100vh;margin:0">
<div style="max-width:28rem;padding:1rem"><h2>Co-Watch</h2>
<p>Bu link geçersiz ya da eksik. Davet linkini tekrar aç.</p>
<p>This link is invalid or incomplete. Open the invite link again.</p>
<p>Ссылка недействительна. Откройте ссылку-приглашение ещё раз.</p></div></body>"""


@app.get("/", include_in_schema=False)
async def index(request: Request):
    key = request.query_params.get("k")
    if key is not None:
        if not _key_ok(key):
            return HTMLResponse(UNAUTHORIZED_PAGE, status_code=401)
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(COOKIE, key, max_age=60 * 60 * 24 * 30, httponly=True, samesite="lax")
        return with_viewer(request, response)
    if not authorized(request):
        return HTMLResponse(UNAUTHORIZED_PAGE, status_code=401)
    return with_viewer(request, FileResponse(cfg.web_dir / "index.html", headers={"Cache-Control": "no-cache"}))


# Windows can map .js/.css to odd types through the registry; browsers then refuse them.
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/css", ".css")


class FreshStaticFiles(StaticFiles):
    """Without Cache-Control, browsers reuse app.js for a while without asking, so after a
    `git pull` a normal refresh could still run the old client. `no-cache` makes them ask
    every time; unchanged files answer with a quick 304."""

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


app.mount("/static", FreshStaticFiles(directory=cfg.web_dir), name="static")

HLS_FILE = re.compile(r"^(index\.m3u8|init\.mp4|seg_\d{5}\.m4s)$")


@app.get("/hls/{stream_id}/{name}", include_in_schema=False)
async def hls_file(stream_id: str, name: str):
    if not re.fullmatch(r"[a-f0-9]{12}", stream_id) or not HLS_FILE.match(name):
        raise HTTPException(404)
    path = cfg.hls_dir / stream_id / name
    if name.endswith(".m3u8"):
        try:
            data = path.read_bytes()  # ffmpeg replaces this file while we serve it
        except FileNotFoundError:
            raise HTTPException(404) from None
        except PermissionError:  # Windows: caught mid-replace; hls.js simply retries
            raise HTTPException(503) from None
        return Response(data, media_type="application/vnd.apple.mpegurl", headers={"Cache-Control": "no-cache"})
    if not path.is_file():
        raise HTTPException(404)
    media_type = "video/mp4" if name.endswith(".mp4") else "video/iso.segment"
    return FileResponse(path, media_type=media_type, headers={"Cache-Control": "private, max-age=3600"})


@app.get("/api/thumbs/{key}/{name}", include_in_schema=False)
async def thumb_file(key: str, name: str):
    """A sheet of the pictures over the seek bar (thumbs.py), of the film playing only."""
    session = ctl.session
    path = ctl.thumbs.store.file(key, name) if session is not None and session.source.media_key == key else None
    if path is None:
        raise HTTPException(404)
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


# ---- API ------------------------------------------------------------------------------------
class MagnetBody(BaseModel):
    magnet: str
    peers: Optional[list[str]] = None


class TorrentRef(BaseModel):
    infoHash: str
    fileIndex: int


class LibraryRef(BaseModel):
    dir: int
    path: str


class OpenBody(BaseModel):
    torrent: Optional[TorrentRef] = None
    path: Optional[str] = None
    library: Optional[LibraryRef] = None  # a video from /api/library
    audio: Optional[int] = None
    stream: Optional[str] = None  # a `ref` from /api/addons/streams


class AddonBody(BaseModel):
    url: str


class PickBody(BaseModel):
    title: str = "Co-Watch"


class RefBody(BaseModel):
    ref: str


class SearchBody(BaseModel):
    languages: list[str]


async def opening_torrent() -> Optional[dict]:
    """While a torrent opens: its peers, speed and what came so far, for the loader on the stage."""
    if not ctl.opening or not ctl.opening_hash:
        return None
    try:
        info = await ctl.helper.info(ctl.opening_hash)
    except HelperError:
        return None
    return {key: info.get(key) for key in ("ready", "numPeers", "downloadSpeed", "downloaded")}


@app.get("/api/status")
async def api_status(request: Request):
    session = ctl.session
    torrent = None
    if session is not None and session.source.kind == "torrent":
        try:
            torrent = await ctl.helper.info(session.source.info_hash)
            torrent.pop("files", None)
        except HelperError:
            torrent = None
    return {
        "media": ctl.media_public(),
        "progress": session.progress() if ctl.ready else None,
        "torrent": torrent,
        "opening": ctl.opening,
        "openingTorrent": await opening_torrent(),
        "helper": await ctl.helper.healthy(),
        "osEnabled": ctl.os.enabled,
        "isHost": is_local(request),
        "update": update_check.latest if is_local(request) else None,
        "canLibrary": is_trusted(request),
        "canChangeMedia": can_change_media(request),
        "libraryConfigured": bool(cfg.library_dirs),
        "downloadThrottled": ctl.download_throttled,
        "ai": {
            "enabled": cfg.ai_enabled,
            "allowed": can_translate(request),
            "provider": cfg.ai_label,
            "busy": ctl.translating.get(ctl.session.source.media_key) if ctl.session is not None else None,
        },
        "canAlign": can_translate(request),
        "canAlignSound": can_translate(request) and ctl.has_sound(),
    }


@app.post("/api/torrent/add")
async def api_torrent_add(body: MagnetBody, request: Request):
    require_media_control(request)
    try:
        return await ctl.helper.add(body.magnet.strip(), body.peers)
    except HelperError as exc:
        raise HTTPException(exc.status if 400 <= exc.status < 600 else 502, detail=str(exc)) from None


@app.post("/api/media/open", status_code=202)
async def api_media_open(body: OpenBody, request: Request):
    if body.path and not is_local(request):
        raise HTTPException(403, detail="local_files_host_only")
    require_media_control(request)
    path = body.path
    if body.library is not None:
        if not is_trusted(request):
            raise HTTPException(403, detail="library_not_allowed")
        try:
            path = str(library.resolve(cfg.library_dirs, body.library.dir, body.library.path))
        except library.LibraryError:
            raise HTTPException(404, detail="library_unknown_file") from None
    stream = None
    if body.stream:
        stream = ctl.addons.lookup(body.stream)
        if not stream or stream.get("kind") not in ("torrent", "url"):
            raise HTTPException(404, detail="unknown_stream")
    if not path and body.torrent is None and stream is None:
        raise HTTPException(400, detail="nothing_to_open")
    ctl.auto_run = 0
    await ctl.stop_auto_next()
    if ctl.opening:
        await ctl.cancel_open()  # the latest choice wins: no waiting for one that may never open
    torrent = body.torrent.model_dump() if body.torrent else None
    ctl.start_open(torrent=torrent, path=path, audio=body.audio, stream=stream)
    return {"ok": True}


class NextBody(BaseModel):
    after: str = ""  # the film the page saw: two clicks at the end of an episode do not skip one


@app.post("/api/media/next", status_code=202)
async def api_media_next(body: NextBody, request: Request):
    """Opens the next episode the server found (the `next` of the `media` message)."""
    require_media_control(request)
    item = ctl.next_item
    if item is None or ctl.session is None:
        raise HTTPException(404, detail="no_next")
    if body.after and body.after != ctl.session.source.media_key:
        raise HTTPException(409, detail="next_moved")
    if item["kind"] == "local" and not is_local(request):
        raise HTTPException(403, detail="local_files_host_only")
    if item["kind"] == "library" and not is_trusted(request):
        raise HTTPException(403, detail="library_not_allowed")
    ctl.auto_run = 0
    await ctl.stop_auto_next()
    if ctl.opening:
        await ctl.cancel_open()
        if ctl.next_item is not item:  # that film did open, or the room was closed meanwhile
            raise HTTPException(409, detail="next_moved")
    if cfg.next_episode == "auto":  # chosen to run on: this one starts by itself, too
        ctl.auto_task = asyncio.create_task(ctl._open_next_and_play())
        await asyncio.sleep(0)  # so that a second click finds it opening
    else:
        ctl.open_next()
    return {"ok": True}


class AudioBody(BaseModel):
    index: int = Field(ge=0, le=99)


@app.post("/api/media/audio")
async def api_media_audio(body: AudioBody, request: Request):
    """The film's sound track (dubbed or original), for everyone in the room."""
    require_media_control(request)
    await ctl.set_audio(body.index)
    return {"ok": True}


@app.post("/api/media/retune")
async def api_media_retune(request: Request):
    """Restart the stream for the number of friends over Funnel now (the `retune` notice)."""
    if not is_trusted(request):
        raise HTTPException(403, detail="media_trusted_only")
    return {"ok": True, "restarted": await ctl.retune()}


@app.post("/api/media/cancel")
async def api_media_cancel(request: Request):
    require_media_control(request)
    await ctl.cancel_open()
    return {"ok": True}


@app.post("/api/media/pick")
async def api_media_pick(body: PickBody, request: Request):
    """Opens the file dialog on the host's screen; the path picked comes back to the host's
    browser, which then opens it like a typed path."""
    if not is_local(request):
        raise HTTPException(403, detail="local_files_host_only")
    try:
        return {"path": await asyncio.to_thread(filepicker.pick_video, body.title)}
    except filepicker.PickerError as exc:
        raise HTTPException(409 if exc.code == "picker_busy" else 501, detail=exc.code) from None


@app.get("/api/library")
async def api_library(request: Request):
    """The videos in the film folders, for the host and co-hosts. Paths are relative to their
    folder; the folders themselves are shown by name only."""
    if not is_trusted(request):
        raise HTTPException(403, detail="library_not_allowed")
    files = await asyncio.to_thread(library.scan, cfg.library_dirs)
    return {"dirs": [d.name or str(d) for d in cfg.library_dirs], "files": files}


# ---- settings, sharing and Tailscale: the host only ----------------------------------------------
class SettingsBody(BaseModel):
    connection: Literal[CHOICES["connection"]]
    quality: Literal[CHOICES["quality"]]
    qualityMbps: float = Field(ge=1, le=200)
    bufferWait: Literal[CHOICES["bufferWait"]] = "wait"
    dropWait: Literal[CHOICES["dropWait"]] = "go"
    nextEpisode: Literal[CHOICES["nextEpisode"]] = "ask"
    autoSubs: Literal[CHOICES["autoSubs"]] = "off"
    libraryDirs: list[str] = Field(max_length=50)
    mediaControl: Literal[CHOICES["mediaControl"]]
    port: int = Field(ge=1024, le=65535)
    torrentUploadLimit: int = Field(ge=0, le=1_000_000)
    iceServers: str = Field(max_length=2000)
    osApiKey: str = Field(max_length=200)
    osUsername: str = Field(max_length=200)
    osPassword: Optional[str] = Field(None, max_length=200)  # None keeps the saved one
    aiProvider: Literal[CHOICES["aiProvider"]] = "deepseek"
    aiProtocol: Literal[CHOICES["aiProtocol"]] = ""
    aiBaseUrl: str = Field("", max_length=300)
    aiApiKey: Optional[str] = Field(None, max_length=300)  # None keeps the saved one
    aiModel: str = Field("", max_length=120)
    aiTranslate: Literal[CHOICES["aiTranslate"]] = "trusted"


class SetupBody(BaseModel):
    """One step of the setup wizard: only what it asks, the rest of the settings stays."""
    connection: Optional[Literal[CHOICES["connection"]]] = None
    tailscaleExe: Optional[str] = Field(None, max_length=500)
    osApiKey: Optional[str] = Field(None, max_length=200)
    osUsername: Optional[str] = Field(None, max_length=200)
    osPassword: Optional[str] = Field(None, max_length=200)
    done: Optional[bool] = None


class AiBody(BaseModel):
    """The settings page's AI fields before saving: list the models, or try one line."""
    aiProvider: Literal[CHOICES["aiProvider"]]
    aiProtocol: Literal[CHOICES["aiProtocol"]] = ""
    aiBaseUrl: str = Field("", max_length=300)
    aiApiKey: Optional[str] = Field(None, max_length=300)  # None: the saved one
    aiModel: str = Field("", max_length=120)
    lang: str = Field("tr", max_length=10)


def require_local(request: HTTPConnection) -> None:
    if not is_local(request):
        raise HTTPException(403, detail="host_only")


def local_link(port: int, key: str) -> str:
    return f"http://localhost:{port}/?k={key}"


def restart_soon() -> bool:
    """Restarts after the answer has gone out. False when not started by run.py."""
    if launcher is None:
        return False
    asyncio.get_running_loop().call_later(0.5, launcher.restart)
    return True


@app.get("/api/settings")
async def api_settings(request: Request):
    require_local(request)
    saved = load_saved(cfg.data_dir)
    password = saved.pop("osPassword")
    ai_key = saved.pop("aiApiKey")
    return {
        "values": {**saved, "hasPassword": bool(password), "hasAiKey": bool(ai_key)},
        "aiPresets": AI_PRESETS,
        "locked": locked_settings(),
        # what runs now: for the locked choices, the value from .env
        "current": {
            "connection": cfg.connection, "maxCopyKbps": cfg.max_copy_kbps, "transcodeKbps": cfg.transcode_kbps,
            "bufferWait": cfg.buffer_wait, "dropWait": cfg.drop_wait, "nextEpisode": cfg.next_episode,
            "autoSubs": cfg.auto_subs,
            "libraryDirs": [str(d) for d in cfg.library_dirs], "mediaControl": cfg.media_control,
            "port": cfg.port, "torrentUploadLimit": cfg.torrent_upload_limit, "iceServers": cfg.ice_servers,
            "osApiKey": cfg.os_api_key, "osUsername": cfg.os_username,
            "aiProvider": cfg.ai_provider, "aiProtocol": cfg.ai_protocol, "aiBaseUrl": cfg.ai_base_url,
            "aiModel": cfg.ai_model, "aiTranslate": cfg.ai_translate, "aiEnabled": cfg.ai_enabled,
        },
        "keyLocked": "ACCESS_KEY" in os.environ,
        "canRestart": launcher is not None,
        "mediaOpen": ctl.session is not None,
        "version": VERSION,
        "update": update_check.latest,
    }


@app.post("/api/settings")
async def api_settings_save(body: SettingsBody, request: Request):
    require_local(request)
    values = body.model_dump()
    values["libraryDirs"] = [str(local_path(d)) for d in values["libraryDirs"] if d.strip()]
    for folder in values["libraryDirs"]:
        if not Path(folder).is_dir():
            raise HTTPException(400, detail=f"library_dir_missing: {folder}")
    urls = [part.strip() for part in values["iceServers"].split(",") if part.strip()]
    values["iceServers"] = ",".join(urls)
    if len(ice_servers(values["iceServers"])) != len(urls):
        raise HTTPException(400, detail="ice_invalid")
    if values["aiBaseUrl"] and not re.match(r"https?://", values["aiBaseUrl"]):
        raise HTTPException(400, detail="ai_base_invalid")
    saved = load_saved(cfg.data_dir)
    if values["osPassword"] is None:
        values["osPassword"] = saved["osPassword"]
    if values["aiApiKey"] is None:
        values["aiApiKey"] = saved["aiApiKey"]
    for key in locked_settings():  # .env wins anyway; keep what was saved for the day it goes
        values[key] = saved[key]
    for key, value in saved.items():  # what this page does not show (the wizard's Tailscale path)
        values.setdefault(key, value)
    save_saved(cfg.data_dir, values)
    port = cfg.port if "port" in locked_settings() else values["port"]
    return {"restart": restart_soon(), "localLink": local_link(port, cfg.access_key)}


def ai_model_from(body: AiBody):
    preset = AI_PRESETS[body.aiProvider]
    key = body.aiApiKey if body.aiApiKey is not None else (cfg.ai_api_key or load_saved(cfg.data_dir)["aiApiKey"])
    return translate.make_model(body.aiProtocol or preset["protocol"], body.aiBaseUrl or preset["baseUrl"],
                                key, body.aiModel or preset["model"])


@app.post("/api/settings/ai-models")
async def api_ai_models(body: AiBody, request: Request):
    """What the provider offers, for the model list (GET /models)."""
    require_local(request)
    try:
        return {"models": await ai_model_from(body).models()}
    except translate.TranslateError as exc:
        raise HTTPException(400, detail=exc.code) from None


@app.post("/api/settings/ai-test")
async def api_ai_test(body: AiBody, request: Request):
    """Two short lines through the chosen model, before saving."""
    require_local(request)
    try:
        result = await translate.translate(ai_model_from(body), translate.SAMPLE, "en", body.lang, brief="(none)")
    except translate.TranslateError as exc:
        raise HTTPException(400, detail=exc.code) from None
    return {"lines": [text for _, _, text in result.cues], "missing": result.missing}


@app.post("/api/settings/key")
async def api_settings_new_key(request: Request):
    """A new room key: every link sent so far stops working."""
    require_local(request)
    if "ACCESS_KEY" in os.environ:
        raise HTTPException(409, detail="key_locked")
    key = new_access_key(cfg.data_dir)
    return {"restart": restart_soon(), "localLink": local_link(cfg.port, key)}


@app.post("/api/settings/pick-folder")
async def api_settings_pick_folder(body: PickBody, request: Request):
    require_local(request)
    try:
        return {"path": await asyncio.to_thread(filepicker.pick_folder, body.title)}
    except filepicker.PickerError as exc:
        raise HTTPException(409 if exc.code == "picker_busy" else 501, detail=exc.code) from None


@app.get("/api/share")
async def api_share(request: Request):
    """The links and what stands in their way: Tailscale missing, off, logged out, or Funnel
    waiting for the tailnet's consent."""
    require_local(request)
    share = launcher.share_state() if launcher is not None else {"state": "unknown"}
    return {
        "connection": cfg.connection,
        "localLink": local_link(cfg.port, cfg.access_key),
        "friendLink": launcher.friend_link if launcher is not None else None,
        "share": share,
        "tailscale": await asyncio.to_thread(tailscale.status, tailscale.exe(cfg.tailscale_exe))
        if cfg.connection != "http" else None,
        "canRestart": launcher is not None,
        "setupOpen": onboarding.should_open(cfg.data_dir, launcher is not None),
    }


# ---- the first-run setup wizard (onboarding.py) -------------------------------------------------
@app.get("/api/setup")
async def api_setup(request: Request):
    """Everything the wizard checks, asked again every few seconds while it is open: Tailscale
    installed, running and logged in, the friends' link, the subtitle account, the add-ons."""
    require_local(request)
    saved = load_saved(cfg.data_dir)
    installed = {url for url, _builtin in ctl.addons.urls()}
    return {
        "done": onboarding.is_done(cfg.data_dir),
        "connection": cfg.connection,
        "savedConnection": saved["connection"],
        "locked": locked_settings(),
        "canRestart": launcher is not None,
        "tailscale": await asyncio.to_thread(tailscale.status, tailscale.exe(cfg.tailscale_exe)),
        "tailscaleExe": tailscale.exe(cfg.tailscale_exe),
        "downloadUrl": tailscale.download_url(),
        "share": launcher.share_state() if launcher is not None else {"state": "unknown"},
        "friendLink": launcher.friend_link if launcher is not None else None,
        "localLink": local_link(cfg.port, cfg.access_key),
        # what was saved, even before the restart that puts it to use
        "os": {"apiKey": saved["osApiKey"] or cfg.os_api_key, "username": saved["osUsername"] or cfg.os_username,
               "hasPassword": bool(saved["osPassword"] or cfg.os_password)},
        "addons": [{**addon, "installed": addon["url"] in installed} for addon in onboarding.RECOMMENDED_ADDONS],
        "builtinAddons": ctl.addons.builtin,
    }


@app.post("/api/setup")
async def api_setup_save(body: SetupBody, request: Request):
    """Saves one step. A changed setting restarts the server (as the settings page does);
    `done` alone does not."""
    require_local(request)
    values = body.model_dump(exclude_none=True)
    done = values.pop("done", None)
    if "tailscaleExe" in values:
        path = values["tailscaleExe"].strip()
        if path and not await asyncio.to_thread(tailscale.valid_exe, path):
            raise HTTPException(400, detail="tailscale_exe_invalid")
        values["tailscaleExe"] = path
    saved = load_saved(cfg.data_dir)
    locked = set(locked_settings())
    changed = {key: value for key, value in values.items() if key not in locked and saved[key] != value}
    if changed:
        save_saved(cfg.data_dir, {**saved, **changed})
    onboarding.save_state(cfg.data_dir, bool(done))
    restart = restart_soon() if changed else False
    return {"saved": sorted(changed), "restart": restart}


@app.post("/api/setup/pick-tailscale")
async def api_setup_pick_tailscale(body: PickBody, request: Request):
    require_local(request)
    try:
        return {"path": await asyncio.to_thread(filepicker.pick_program, body.title)}
    except filepicker.PickerError as exc:
        raise HTTPException(409 if exc.code == "picker_busy" else 501, detail=exc.code) from None


# ---- the Funnel speed test (netpanel.py) ---------------------------------------------------------
@app.get("/api/speedtest", include_in_schema=False)
async def api_speedtest(bytes: int = 0):
    """Random bytes for the speed test, which the server downloads from its own public link.
    Behind the room key like all of /api; 32 MB at most, one download at a time."""
    size = netpanel.speedtest_bytes(bytes)
    if not netpanel.speedtest.take_serving():
        raise HTTPException(429, detail="speedtest_busy")
    return StreamingResponse(netpanel.random_body(size), media_type="application/octet-stream",
                             headers={"Content-Length": str(size), "Cache-Control": "no-store"})


@app.post("/api/speedtest/run")
async def api_speedtest_run(request: Request):
    """The host measures the friends' link: only with Funnel, where it goes through Tailscale's
    relay as it does for every friend (with Serve each friend has a path of their own)."""
    require_local(request)
    link = launcher.friend_link if launcher is not None else None
    if cfg.connection != "funnel" or not link or not link.startswith("https://"):
        raise HTTPException(409, detail="speedtest_no_funnel")
    if netpanel.speedtest.measuring:
        raise HTTPException(429, detail="speedtest_busy")
    netpanel.speedtest.measuring = True
    try:
        return await netpanel.measure(link, cfg.access_key, netpanel.SPEEDTEST_DEFAULT_BYTES)
    except httpx.HTTPError as exc:
        log.warning("speed test failed: %s", exc)
        raise HTTPException(502, detail="speedtest_failed") from None
    finally:
        netpanel.speedtest.measuring = False


def _torrents_in_use() -> list[str]:
    """The torrents the room still needs: the film playing and one being opened."""
    hashes = {ctl.opening_hash, ctl.session.source.info_hash if ctl.session else None}
    return sorted(h for h in hashes if h)


@app.get("/api/torrents/storage")
async def api_torrent_storage(request: Request):
    """How much the downloaded torrents take on this computer (settings page)."""
    require_local(request)
    try:
        return await ctl.helper.storage(_torrents_in_use())
    except HelperError as exc:
        raise HTTPException(503, detail="helper_down") from exc


@app.post("/api/torrents/cleanup")
async def api_torrent_cleanup(request: Request):
    """Delete the downloaded torrents, except the film playing (and one being opened)."""
    require_local(request)
    try:
        return await ctl.helper.cleanup(_torrents_in_use())
    except HelperError as exc:
        raise HTTPException(503, detail="helper_down") from exc


@app.post("/api/torrents/folder")
async def api_torrent_folder(request: Request):
    """Open the download folder in the host's file manager (the torrent row of the film card)."""
    require_local(request)
    folder = cfg.torrent_dir
    folder.mkdir(parents=True, exist_ok=True)
    if not await asyncio.to_thread(filepicker.open_folder, folder):
        raise HTTPException(500, detail="folder_open_failed")
    return {"ok": True}


@app.post("/api/share/retry")
async def api_share_retry(request: Request):
    require_local(request)
    if not restart_soon():
        raise HTTPException(409, detail="restart_unavailable")
    return {"ok": True}


@app.post("/api/tailscale/open")
async def api_tailscale_open(request: Request):
    require_local(request)
    if not await asyncio.to_thread(tailscale.open_app, tailscale.exe(cfg.tailscale_exe)):
        raise HTTPException(501, detail="tailscale_open_failed")
    return {"ok": True}


# ---- add-ons: everyone can browse and open; only the host changes the list ----------------------
def _addon_error(exc: AddonError) -> HTTPException:
    status = 400 if exc.code in ("addon_bad_url", "addon_bad_request", "addon_exists") else 502
    return HTTPException(status, detail=exc.code)


@app.get("/api/addons")
async def api_addons(request: Request):
    return {"addons": await ctl.addons.listing(), "canEdit": is_local(request)}


@app.post("/api/addons")
async def api_addon_add(body: AddonBody, request: Request):
    if not is_local(request):
        raise HTTPException(403, detail="addons_host_only")
    try:
        return await ctl.addons.add(body.url)
    except AddonError as exc:
        raise _addon_error(exc) from None


@app.post("/api/addons/stremio")
async def api_addon_stremio(request: Request):
    if not is_local(request):
        raise HTTPException(403, detail="addons_host_only")
    try:
        urls = await asyncio.to_thread(stremio.addon_urls)
    except StremioError as exc:
        status = 404 if exc.code == "stremio_not_found" else 400
        raise HTTPException(status, detail=exc.code) from None
    result = await ctl.addons.import_urls(urls)
    return {**result, "found": len(urls)}


@app.delete("/api/addons")
async def api_addon_remove(url: str, request: Request):
    if not is_local(request):
        raise HTTPException(403, detail="addons_host_only")
    if not ctl.addons.remove(url):
        raise HTTPException(404, detail="unknown_addon")
    return {"ok": True}


@app.get("/api/addons/catalog")
async def api_addon_catalog(addon: str, type: str, id: str, search: str = "", genre: str = "", skip: int = 0):
    try:
        return {"metas": await ctl.addons.catalog(addon, type, id, search, genre, skip)}
    except AddonError as exc:
        raise _addon_error(exc) from None


@app.get("/api/addons/meta")
async def api_addon_meta(type: str, id: str):
    try:
        return {"meta": await ctl.addons.meta(type, id)}  # null: no add-on has details for it
    except AddonError as exc:
        raise _addon_error(exc) from None


@app.get("/api/addons/streams")
async def api_addon_streams(type: str, id: str, name: str = ""):
    try:
        return {"streams": await ctl.addons.streams(type, id, name)}
    except AddonError as exc:
        raise _addon_error(exc) from None


@app.get("/api/addons/subtitles")
async def api_addon_subtitles():
    try:
        return {"subtitles": await ctl.addon_subtitles()}
    except AddonError as exc:
        raise _addon_error(exc) from None


@app.post("/api/addons/subtitles")
async def api_addon_subtitle_add(body: RefBody):
    try:
        return await ctl.add_addon_subtitle(body.ref)
    except AddonError as exc:
        raise _addon_error(exc) from None
    except SubtitleError as exc:
        raise HTTPException(400, detail=f"bad_subtitle: {exc}") from None


class TranslateBody(BaseModel):
    source: str = Field(max_length=20)  # a subtitle's id
    lang: str = Field(max_length=10)


@app.post("/api/subtitles/translate", status_code=202)
async def api_translate(body: TranslateBody, request: Request):
    """Starts translating a subtitle of the open film; the room hears how it goes (status
    messages) and gets the new subtitle when it is ready."""
    if not cfg.ai_enabled:
        raise HTTPException(400, detail="ai_off")
    if not can_translate(request):
        raise HTTPException(403, detail="ai_trusted_only")
    lang = body.lang.strip().lower()
    if not re.fullmatch(r"[a-z]{2,3}(-[a-z]{2,4})?", lang):
        raise HTTPException(400, detail="bad_language")
    if ctl.session is None:
        raise HTTPException(409, detail="no_media")
    source = next((t for t in ctl.tracks() if t["id"] == body.source), None)
    if source is None:
        raise HTTPException(404, detail="unknown_subtitle")
    if source["lang"] == lang:
        raise HTTPException(400, detail="ai_same_language")
    done = ctl.ai_translation(source["id"], lang)
    if done is not None:
        return {"track": done["id"], "cached": True}
    film = ctl.session.source.media_key
    if film in ctl.translating:
        raise HTTPException(409, detail="ai_busy")
    ctl.translating[film] = lang  # before the task starts: a second click finds it busy
    task = asyncio.create_task(ctl.translate_subtitle(source, lang))
    ctl._relays.add(task)  # asyncio keeps only a weak reference to a task
    task.add_done_callback(ctl._relays.discard)
    return {"ok": True}


class AlignBody(BaseModel):
    reference: str = Field(max_length=20)  # the subtitle that fits the film, or "sound"


@app.post("/api/subtitles/{track_id}/align")
async def api_subtitle_align(track_id: str, body: AlignBody, request: Request):
    """Aligns a subtitle of the open film to another one, or to the film's sound ("sound"), and
    stores the result as a new subtitle for everyone (server/align.py). Who may: like starting a
    translation (can_translate)."""
    if not can_translate(request):
        raise HTTPException(403, detail="align_trusted_only")
    if ctl.session is None:
        raise HTTPException(409, detail="no_media")
    tracks = {t["id"]: t for t in ctl.tracks()}
    source, reference = tracks.get(track_id), tracks.get(body.reference)
    if source is None or (reference is None and body.reference != SOUND):
        raise HTTPException(404, detail="unknown_subtitle")
    if reference is None and not ctl.has_sound():
        raise HTTPException(400, detail="align_no_sound")
    if reference is not None and source["id"] == reference["id"]:
        raise HTTPException(400, detail="align_same")
    done = ctl.aligned_track(source["id"], body.reference)
    if done is not None:
        return {"track": done["id"], "cached": True, "alignment": done.get("alignment")}
    if ctl.aligning:
        raise HTTPException(409, detail="align_busy")
    try:
        track = await ctl.align_subtitle(source, reference)
    except align.AlignError as exc:
        raise HTTPException(422 if exc.code.startswith("align_unsure") else 400, detail=exc.code) from None
    return {"track": track["id"], "cached": False, "alignment": track["alignment"]}


@app.post("/api/media/close")
async def api_media_close(request: Request):
    require_media_control(request)
    await ctl.close_media()
    return {"ok": True}


@app.get("/api/subtitles")
async def api_subtitles():
    return {"tracks": ctl.tracks()}


def _cues_or_404(track_id: str):
    session = ctl._require_session()
    try:
        return ctl.store.cues(session.source.media_key, track_id)
    except SubtitleError:
        raise HTTPException(404, detail="unknown_track") from None


@app.get("/api/subtitles/{track_id}.json")
async def api_subtitle_json(track_id: str):
    return {"id": track_id, "cues": _cues_or_404(track_id)}


@app.get("/api/subtitles/{track_id}.vtt")
async def api_subtitle_vtt(track_id: str):
    return Response(to_vtt(_cues_or_404(track_id)), media_type="text/vtt; charset=utf-8")


@app.post("/api/subtitles/upload")
async def api_subtitle_upload(file: UploadFile = File(...), lang: str = Form(...), label: str = Form("")):
    lang = lang.strip().lower()
    if not LANG_RE.match(lang):
        raise HTTPException(400, detail="bad_language")
    data = await file.read(MAX_SUBTITLE_BYTES + 1)
    if len(data) > MAX_SUBTITLE_BYTES:
        raise HTTPException(413, detail="file_too_large")
    try:
        track = await ctl.add_uploaded_subtitle(data, file.filename or "subtitle", lang, label.strip()[:80])
    except SubtitleError as exc:
        raise HTTPException(400, detail=f"bad_subtitle: {exc}") from None
    return track


@app.post("/api/subtitles/search")
async def api_subtitle_search(body: SearchBody):
    try:
        return await ctl.search_subtitles(body.languages)
    except OpenSubtitlesError as exc:
        raise HTTPException(502, detail=exc.code) from None
    except SubtitleError as exc:
        raise HTTPException(502, detail=f"bad_subtitle: {exc}") from None


@app.delete("/api/subtitles/{track_id}")
async def api_subtitle_delete(track_id: str, request: Request):
    """Deletes it for everyone, for good: whoever may close the film may do this."""
    require_media_control(request)
    session = ctl._require_session()
    if not ctl.store.delete(session.source.media_key, track_id):
        raise HTTPException(404, detail="unknown_track")
    await ctl.broadcast_tracks()
    return {"ok": True}


# ---- WebSocket ---------------------------------------------------------------------------------
PAGE_CLOSED = {1000, 1001, 1005}  # how a browser ends the connection of a page that is closed or reloaded


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    if not authorized(ws):
        await ws.close(code=4401)
        return
    await ws.accept()
    client = ctl.room.add(ws, ws.cookies.get(VIEWER_COOKIE, ""), is_local(ws))
    client.on_dead = lambda: ctl.drop_dead(client)
    await client.send(ctl.welcome(client))
    await ctl.room.broadcast(ctl.room.members_msg())
    how = "lost"
    try:
        while True:
            raw = await ws.receive_text()
            if client.id not in ctl.room.clients:
                break  # removed by the host: nothing it sends counts any more
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if isinstance(msg, dict):
                await ctl.handle(client, msg)
    except WebSocketDisconnect as exc:
        how = "left" if exc.code in PAGE_CLOSED else "lost"
    except Exception:
        # A viewer that vanished (browser closed, network gone) often first fails a send to
        # it; the socket is then marked closed and receiving raises a RuntimeError, not
        # WebSocketDisconnect. That is a normal leave, not an error.
        if WebSocketState.DISCONNECTED not in (ws.client_state, ws.application_state):
            log.exception("websocket error")
    finally:
        with anyio.move_on_after(5, shield=True):
            await ctl.leave(client, how)
