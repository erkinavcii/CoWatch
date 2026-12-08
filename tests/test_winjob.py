"""The children of run.py end with it, even when it is killed (the console window closed)."""

import subprocess
import sys
import time
from pathlib import Path

import pytest

from server import winjob

ROOT = str(Path(__file__).resolve().parent.parent)
PYTHON = getattr(sys, "_base_executable", sys.executable)  # the venv's python.exe only starts this one

PARENT = r"""
import subprocess, sys, time
sys.path.insert(0, sys.argv[1])
from server import winjob
job = winjob.Job()
child = subprocess.Popen([sys.argv[2], "-c", "import time; time.sleep(120)"])
print(child.pid, job.bind(child), flush=True)
time.sleep(120)
"""


def _alive(pid: int) -> bool:
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
    return str(pid) in out


@pytest.mark.skipif(sys.platform != "win32", reason="job objects are Windows only")
def test_a_child_dies_when_its_parent_is_killed():
    parent = subprocess.Popen([PYTHON, "-c", PARENT, ROOT, PYTHON], stdout=subprocess.PIPE, text=True)
    try:
        pid, bound = parent.stdout.readline().split()
        assert bound == "True" and _alive(int(pid))
        parent.kill()  # as hard as a closed window: no clean-up runs
        parent.wait(timeout=10)
        deadline = time.monotonic() + 10
        while _alive(int(pid)) and time.monotonic() < deadline:
            time.sleep(0.2)
        assert not _alive(int(pid))
    finally:
        if parent.poll() is None:
            parent.kill()


def test_nothing_to_bind_is_not_an_error():
    job = winjob.Job()
    assert job.bind(None) is False
    done = subprocess.Popen([sys.executable, "-c", "pass"])
    done.wait(timeout=30)
    assert job.bind(done) is False
