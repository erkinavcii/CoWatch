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


def test_a_seek_while_the_last_restart_is_told_is_not_lost():
    """The end of a restart is told to everyone; to a viewer on a slow link that takes a while. A
    seek in that moment left its target to the restart that was ending: the room went to the new
    place and the film never came there."""
    async def run():
        ctl, (_host, slow) = _room("Host", "Yavas")
        started, telling, go_on = [], asyncio.Event(), asyncio.Event()

        class Session:
            duration, stream, source = 3600.0, object(), type("Source", (), {"media_key": "f", "kind": "file"})()
            lock = asyncio.Lock()

            def set_viewers_hevc(self, _viewers):
                return False

            def set_remote(self, _count):
                return False

            def can_serve(self, target, slack=8):
                return bool(started) and started[-1] <= target < started[-1] + 30

            async def start_at(self, target):
                started.append(target)

        class SlowLink:
            async def send_json(self, msg):
                if msg["type"] == "state" and not msg["loading"] and started:
                    telling.set()
                    await go_on.wait()

        slow.ws = SlowLink()
        ctl.session = Session()
        ctl.broadcast_media = lambda: asyncio.sleep(0)
        first = asyncio.create_task(ctl.seek(100.0))
        await asyncio.wait_for(telling.wait(), 5)  # the restart is over, the slow viewer is hearing it...
        second = asyncio.create_task(ctl.seek(900.0))  # ...and someone seeks far away
        await asyncio.sleep(0)
        go_on.set()
        await asyncio.gather(first, second)
        await asyncio.wait_for(ctl.restart_task, 5)
        assert started == [100.0, 900.0] and not ctl.room.loading and ctl.restart_target is None

    asyncio.run(run())
