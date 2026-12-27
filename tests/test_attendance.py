"""Who came, went and was cut off (server/attendance.py and main.Controller around it)."""
import asyncio
import dataclasses
import json

import pytest
from fastapi.testclient import TestClient

from server import attendance, main
from server.attendance import Attendance, Gone
from server.main import app

HOST = {"base_url": "http://localhost:8000", "cookies": {"cw_key": "test-key"}, "client": ("127.0.0.1", 5)}


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(attendance.time, "monotonic", lambda: now[0])

    def advance(seconds):
        now[0] += seconds
    return advance


def test_a_reload_is_not_told_and_a_longer_absence_once(clock):
    room = Attendance()
    room.left("masha", Gone("Masha", "film1", 60.0, lost=True, since=1000.0))
    clock(3)
    assert room.due() == []
    back = room.back("masha", "film1", 63.0)
    assert (back.announce, back.missed_from) == (False, None)
    room.left("masha", Gone("Masha", "film1", 63.0, lost=True, since=1003.0))
    clock(7)
    assert [(v, g.name) for v, g in room.due()] == [("masha", "Masha")] and room.due() == []
    assert room.back("masha", "film1", 70.0).announce
    assert room.back("masha", "film1", 70.0) is None  # a stranger again: nothing is kept twice


def test_what_was_missed_counts_from_where_the_page_stopped():
    room = Attendance()

    def back(position, seen=None, film="film1"):
        room.left("m", Gone("M", "film1", 60.0, lost=True))
        return room.back("m", film, position, seen).missed_from

    assert back(100.0) == 60.0
    assert back(65.0) is None and back(20.0) is None  # hardly anything, or the room went back
    assert back(100.0, {"at": 95.0, "mediaKey": "film1"}) is None  # the player had enough in hand
    assert back(100.0, {"at": 30.0, "mediaKey": "film1"}) == 30.0  # noticed only half a minute later
    assert back(100.0, {"at": 30.0, "mediaKey": "other"}) == 60.0
    for bad in ("30", {"at": "30", "mediaKey": "film1"}, {"at": 5000, "mediaKey": "film1"},
                {"at": float("nan"), "mediaKey": "film1"}, {"at": True, "mediaKey": "film1"}):
        assert back(100.0, bad) == 60.0
    assert back(100.0, film="film2") is None and back(100.0, film=None) is None


class Page:
    """A viewer's socket that keeps what it is sent."""

    def __init__(self):
        self.got = []

    async def send_json(self, msg):
        self.got.append(json.loads(json.dumps(msg)))

    def heard(self, *keys):
        return [(m["key"], m["params"]["name"]) for m in self.got if m["type"] == "status" and m["key"] in keys]


def test_the_others_hear_who_comes_goes_and_returns(monkeypatch):
    async def run():
        ctl = main.Controller()
        source = type("Source", (), {"media_key": "film1"})()
        ctl.session = type("Session", (), {"source": source, "stream": None})()

        async def nothing(*_args, **_kwargs):
            pass
        for name in ("check_remote", "check_codecs"):
            monkeypatch.setattr(ctl, name, nothing)
        keys = ("viewer_joined", "viewer_left", "viewer_lost", "viewer_back")
        host_page = Page()
        host = ctl.room.add(host_page, "host", True)
        await ctl.handle(host, {"type": "hello", "name": "Erkin"})
        await ctl.handle(ctl.room.add(Page(), "third"), {"type": "hello", "name": "Üçüncü", "again": True})

        def masha():
            page = Page()
            return page, ctl.room.add(page, "masha")

        async def settle():
            await asyncio.gather(*ctl._relays)

        page, client = masha()
        await ctl.handle(client, {"type": "hello", "name": "Masha"})
        await ctl.handle(client, {"type": "hello", "name": "Masha"})  # said again: not a new one
        await settle()
        assert host_page.heard(*keys) == [("viewer_joined", "Masha")] and page.heard(*keys) == []

        ctl.room.seek(60)
        ctl.room.play()
        await ctl.leave(client, "lost")
        await ctl._watch_room()
        await settle()
        assert len(host_page.heard(*keys)) == 1  # not yet: it may be a reload
        ctl.attendance.gone["masha"].since -= 7
        await ctl._watch_room()
        await settle()
        assert host_page.heard(*keys)[-1] == ("viewer_lost", "Masha")

        ctl.room.seek(95)
        page, client = masha()
        await ctl.handle(client, {"type": "hello", "name": "Masha", "seen": {"at": 71.5, "mediaKey": "film1"}})
        await settle()
        cards = [[m for m in p.got if m["type"] == "returned"] for p in (host_page, page)]
        assert [len(c) for c in cards] == [1, 1]  # both may take the film back
        assert cards[0][0]["at"] == 71.5 and cards[0][0]["name"] == "Masha" and cards[0][0]["id"] == client.id
        assert len(host_page.heard(*keys)) == 2  # the card says it

        # A second tab of the same viewer neither comes nor goes; the host's removal is not told.
        _tab, second = masha()
        await ctl.handle(second, {"type": "hello", "name": "Masha"})
        await ctl.leave(client, "left")
        assert ctl.attendance.gone == {}
        await ctl.leave(second, "removed")
        assert ctl.attendance.gone == {}
        await settle()
        assert len(host_page.heard(*keys)) == 2
        ctl.session = None

    asyncio.run(run())


def hold_room(monkeypatch, drop_wait="wait"):
    """A playing room at 60 s with Erkin in it, and `join`, `lose` and `tick` for the others."""
    monkeypatch.setattr(main, "cfg", dataclasses.replace(main.cfg, drop_wait=drop_wait))
    ctl = main.Controller()
    source = type("Source", (), {"media_key": "film1"})()
    stream = type("Stream", (), {"id": "s"})()
    ctl.session = type("Session", (), {
        "source": source, "stream": stream, "duration": 3000.0, "set_viewers_hevc": lambda *_: False,
        "can_serve": lambda *_a, **_k: True})()

    async def nothing(*_args, **_kwargs):
        pass
    for name in ("check_remote", "check_codecs"):
        monkeypatch.setattr(ctl, name, nothing)

    async def join(name, **more):
        page = Page()
        client = ctl.room.add(page, name.lower())
        await ctl.handle(client, {"type": "hello", "name": name, **more})
        return page, client

    async def lose(client, how="lost", tell=True):
        await ctl.leave(client, how)
        if tell:
            ctl.attendance.gone[client.viewer].since -= attendance.TELL_AFTER_S
            await ctl._watch_room()
        await asyncio.gather(*ctl._relays)
    ctl.room.seek(60)
    return ctl, join, lose


def test_the_film_waits_for_a_lost_viewer_when_that_is_chosen(monkeypatch):
    async def run():
        ctl, join, lose = hold_room(monkeypatch)
        room = ctl.room
        erkin_page, erkin = await join("Erkin")
        _, masha = await join("Masha")
        room.play()
        await lose(masha, tell=False)
        await ctl._watch_room()
        assert room.playing  # it may be a reload: not yet
        ctl.attendance.gone["masha"].since -= attendance.TELL_AFTER_S
        room.position += 7  # what the others saw meanwhile
        await ctl._watch_room()
        state = [m for m in erkin_page.got if m["type"] == "state"][-1]
        assert not state["playing"] and state["awaited"] == ["Masha"] and state["position"] == pytest.approx(60, abs=0.5)

        # Back: it goes on by itself, from where her page had stopped when that was well before.
        page, masha = await join("Masha", seen={"at": 41.0, "mediaKey": "film1"})
        await asyncio.gather(*ctl._relays)
        assert room.playing and room.held == {} and room.current_position() == pytest.approx(41, abs=0.5)
        assert [m for m in page.got + erkin_page.got if m["type"] == "returned"] == []  # nothing missed
        assert erkin_page.heard("viewer_back") == [("viewer_back", "Masha")]

        # Two are cut off: it goes on when both are here. Moved meanwhile, it stays where it was moved.
        _, ivan = await join("Ivan")
        await lose(masha)
        await lose(ivan)
        assert room.state_msg()["awaited"] == ["Masha", "Ivan"]
        await ctl.handle(erkin, {"type": "seek", "position": 500})
        assert not room.playing and room.held
        _, masha = await join("Masha", seen={"at": 41.0, "mediaKey": "film1"})
        assert not room.playing and room.state_msg()["awaited"] == ["Ivan"]
        _, ivan = await join("Ivan")
        assert room.playing and room.current_position() == pytest.approx(500, abs=0.5)

        # Whoever does not want to wait presses play; then the return is as without the setting.
        await lose(masha)
        assert not room.playing
        await ctl.handle(erkin, {"type": "play"})
        assert room.playing and room.held == {} and room.state_msg()["awaited"] == []
        _, masha = await join("Masha")
        assert room.playing

        # A closed page is no cut, a paused film stays paused, another film waits for nobody.
        await lose(masha, how="left")
        assert room.playing and room.held == {}
        _, masha = await join("Masha")
        room.pause()
        await lose(masha)
        assert room.held == {}
        _, masha = await join("Masha")
        assert not room.playing
        room.play()
        await lose(masha)
        assert room.held
        room.reset()
        assert room.held == {} and room.state_msg()["awaited"] == []
        ctl.session = None

    asyncio.run(run())


def test_nobody_waits_without_the_setting_or_in_an_empty_room(monkeypatch):
    async def run():
        ctl, join, lose = hold_room(monkeypatch, drop_wait="go")
        await join("Erkin")
        _, masha = await join("Masha")
        ctl.room.play()
        await lose(masha)
        assert ctl.room.playing and ctl.room.held == {}

        ctl, join, lose = hold_room(monkeypatch)
        _, erkin = await join("Erkin")
        _, masha = await join("Masha")
        ctl.room.play()
        await lose(erkin, tell=False)  # the host's own network: everyone is cut off at once
        await lose(masha)
        assert ctl.room.held == {}

        # Those who waited went home: the film does not start for the one who comes back alone.
        ctl, join, lose = hold_room(monkeypatch)
        _, erkin = await join("Erkin")
        _, masha = await join("Masha")
        ctl.room.play()
        await lose(masha)
        assert ctl.room.held
        await lose(erkin, how="left")
        await join("Masha")
        assert not ctl.room.playing and ctl.room.held == {}

    asyncio.run(run())


def test_a_closed_page_left_and_a_cut_one_was_lost(monkeypatch):
    monkeypatch.setattr(main.ctl, "attendance", Attendance())
    with TestClient(app, **HOST) as client:
        for code, lost in ((1001, False), (4000, True)):
            with client.websocket_connect("/ws") as ws:
                ws.send_json({"type": "hello", "name": "A"})
                while ws.receive_json()["type"] != "members":
                    pass
                ws.send_json({"type": "ping", "t0": 1})
                while ws.receive_json()["type"] != "pong":
                    pass
                ws.close(code)
            client.get("/api/status")
            (gone,) = main.ctl.attendance.gone.values()
            assert (gone.name, gone.lost) == ("A", lost)
            main.ctl.attendance.gone.clear()
