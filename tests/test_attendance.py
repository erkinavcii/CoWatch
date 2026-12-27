"""Who came, went and was cut off (server/attendance.py and main.Controller around it)."""
import asyncio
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
    assert [g.name for g in room.due()] == ["Masha"] and room.due() == []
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
        await ctl.handle(ctl.room.add(Page(), "early"), {"type": "hello", "name": "Erken"})
        assert ctl._relays == set()  # everyone comes back at once after a restart: no news
        ctl.attendance.since -= attendance.SETTLE_S
        await ctl.handle(host, {"type": "hello", "name": "Erkin"})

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
