"""The controller's rules that need no web server: a room, viewers without a connection, no film."""
import asyncio

from server import main


def _room(*names):
    ctl = main.Controller()
    clients = []
    for name in names:
        client = ctl.room.add(None, viewer=f"cookie-{name}")
        client.name, client.joined = name, True
        clients.append(client)
    return ctl, clients


def test_a_stall_moves_a_playing_room_back_but_never_a_paused_one():
    async def run():
        ctl, (_host, slow) = _room("Host", "Yavas")
        ctl.room.seek(60)
        ctl.room.play()
        await ctl.handle(slow, {"type": "buffering", "value": True, "position": 57.0})
        assert ctl.room.position == 57  # everyone waits where the slow one stopped
        await ctl.handle(slow, {"type": "buffering", "value": False})
        ctl.room.pause()
        ctl.room.seek(60)
        await ctl.handle(slow, {"type": "buffering", "value": True, "position": 57.0})
        assert ctl.room.position == 60 and ctl.room.waiting() == [slow.id]

    asyncio.run(run())


def test_a_stall_from_before_a_seek_does_not_undo_it():
    async def run():
        ctl, (_host, slow) = _room("Host", "Yavas")
        ctl.room.seek(110)  # +10 s from the host...
        ctl.jumped_to = 110.0
        ctl.room.play()
        await ctl.handle(slow, {"type": "buffering", "value": True, "position": 100.4})  # ...crossed this
        assert ctl.room.position >= 110

    asyncio.run(run())
