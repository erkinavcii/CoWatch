"""The host's computer stays awake while the room watches (server/awake.py)."""
import os

import pytest

from server import awake


def test_awake_while_someone_watches_and_a_while_after_a_pause(monkeypatch):
    now, calls = [100.0], []
    monkeypatch.setattr(awake.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(awake, "_set_state", lambda flags: calls.append(flags) or True)
    keep = awake.KeepAwake()
    keep.watch(playing=False, someone=True)
    assert calls == []  # an open page alone keeps nothing awake
    for _ in range(3):
        keep.watch(playing=True, someone=True)
        now[0] += 1
    assert calls == [awake.ES_CONTINUOUS | awake.ES_SYSTEM_REQUIRED]
    now[0] += 60
    keep.watch(playing=False, someone=True)  # a break
    assert len(calls) == 1
    now[0] += awake.AFTER_PAUSE_S
    keep.watch(playing=False, someone=True)
    assert calls[1:] == [awake.ES_CONTINUOUS]
    keep.watch(playing=True, someone=True)
    keep.watch(playing=True, someone=False)  # everyone has gone
    assert calls[2:] == [awake.ES_CONTINUOUS | awake.ES_SYSTEM_REQUIRED, awake.ES_CONTINUOUS]


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_windows_takes_it():
    assert awake._set_state(awake.ES_CONTINUOUS | awake.ES_SYSTEM_REQUIRED)
    assert awake._set_state(awake.ES_CONTINUOUS)
