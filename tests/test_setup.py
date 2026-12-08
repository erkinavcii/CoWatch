"""The first-run setup wizard's API (onboarding.py) and finding Tailscale by hand."""

import dataclasses
import json
import sys

import pytest
from fastapi.testclient import TestClient

from server import config, main, onboarding, tailscale
from server.config import load_saved
from server.main import app

KEY = "test-key"
HOST = {"base_url": "http://localhost:8000", "cookies": {"cw_key": KEY}, "client": ("127.0.0.1", 5)}
FRIEND = {"base_url": "http://pc.tail1234.ts.net", "cookies": {"cw_key": KEY}, "client": ("127.0.0.1", 5),
          "headers": {"Tailscale-User-Login": "friend@example.com"}}


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "cfg", dataclasses.replace(main.cfg, data_dir=tmp_path, access_key=KEY))
    monkeypatch.setattr(main.tailscale, "status", lambda _exe=None: {"state": "missing", "downloadUrl": "x"})
    for name in config.ENV_NAMES["connection"] + config.ENV_NAMES["osApiKey"] + ("TAILSCALE_EXE",):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


class FakeLauncher:
    friend_link = None

    def __init__(self):
        self.restarts = 0

    def share_state(self):
        return {"state": "off"}

    def restart(self):
        self.restarts += 1


def test_the_wizard_opens_by_itself_once_on_a_fresh_install(tmp_path):
    assert onboarding.should_open(tmp_path, launched=True)
    assert not onboarding.should_open(tmp_path, launched=False)  # bare uvicorn: the tests
    onboarding.save_state(tmp_path, done=False)  # a step saved, the browser closed
    (tmp_path / "settings.json").write_text("{}", encoding="utf-8")
    assert onboarding.should_open(tmp_path, launched=True)
    onboarding.save_state(tmp_path, done=True)
    assert not onboarding.should_open(tmp_path, launched=True)


def test_an_install_from_before_the_wizard_does_not_get_it(tmp_path):
    (tmp_path / "settings.json").write_text("{}", encoding="utf-8")
    assert onboarding.is_done(tmp_path)
    assert not onboarding.should_open(tmp_path, launched=True)


def test_the_wizard_is_for_the_host_only(data):
    with TestClient(app, **FRIEND) as friend:
        assert friend.get("/api/setup").status_code == 403
        assert friend.post("/api/setup", json={"done": True}).status_code == 403
        assert friend.post("/api/setup/pick-tailscale", json={}).status_code == 403


def test_the_wizard_saves_its_steps_and_keeps_the_rest(data, monkeypatch):
    launcher = FakeLauncher()
    monkeypatch.setattr(main, "launcher", launcher)
    config.save_saved(data, {**config.DEFAULTS, "port": 8100, "libraryDirs": ["D:\\Films"]})
    with TestClient(app, **HOST) as host:
        state = host.get("/api/setup").json()
        assert state["tailscale"]["state"] == "missing" and state["canRestart"]
        assert [a["id"] for a in state["addons"]] == ["opensubtitles"] and not state["addons"][0]["installed"]
        answer = host.post("/api/setup", json={"connection": "funnel", "osApiKey": "abc"}).json()
        assert answer == {"saved": ["connection", "osApiKey"], "restart": True}
        saved = load_saved(data)
        assert saved["connection"] == "funnel" and saved["osApiKey"] == "abc"
        assert saved["port"] == 8100 and saved["libraryDirs"] == ["D:\\Films"]
        assert json.loads((data / "setup.json").read_text()) == {"done": False}
        # nothing changed: no restart; done alone marks it done
        assert host.post("/api/setup", json={"connection": "funnel", "done": True}).json() == {"saved": [], "restart": False}
        assert onboarding.is_done(data)
        # the settings page does not know the wizard's Tailscale path, and keeps it
        config.save_saved(data, {**load_saved(data), "tailscaleExe": "C:\\Apps\\Tailscale\\tailscale.exe"})
        form = {key: value for key, value in config.DEFAULTS.items() if key not in ("osPassword", "tailscaleExe")}
        assert host.post("/api/settings", json=form).status_code == 200
        assert load_saved(data)["tailscaleExe"] == "C:\\Apps\\Tailscale\\tailscale.exe"
    assert state["localLink"] == f"http://localhost:{main.cfg.port}/?k={KEY}"
    assert launcher.restarts == 0  # later, from the event loop (restart_soon)


def test_a_locked_setting_is_not_saved(data, monkeypatch):
    monkeypatch.setattr(main, "launcher", FakeLauncher())
    monkeypatch.setenv("TAILSCALE_SERVE", "0")
    with TestClient(app, **HOST) as host:
        assert host.post("/api/setup", json={"connection": "funnel"}).json() == {"saved": [], "restart": False}
    assert load_saved(data)["connection"] == config.DEFAULTS["connection"]


def test_a_program_that_is_not_tailscale_is_refused(data, tmp_path):
    other = tmp_path / "notepad.exe"
    other.write_bytes(b"")
    with TestClient(app, **HOST) as host:
        answer = host.post("/api/setup", json={"tailscaleExe": str(other)})
        assert answer.status_code == 400 and answer.json()["detail"] == "tailscale_exe_invalid"
        # empty: find it by itself again
        assert host.post("/api/setup", json={"tailscaleExe": ""}).status_code == 200


def test_a_picked_tailscale_wins_over_the_usual_places(tmp_path, monkeypatch):
    picked = tmp_path / "tailscale.exe"
    picked.write_bytes(b"")
    monkeypatch.setattr(tailscale.shutil, "which", lambda _name: None)
    monkeypatch.setattr(tailscale, "candidates", lambda: [])
    assert tailscale.exe(str(picked)) == str(picked)
    assert tailscale.exe(str(tmp_path / "gone.exe")) is None
    assert tailscale.exe() is None


def test_a_real_tailscale_answers_version(tmp_path):
    fake = tmp_path / ("tailscale.exe" if sys.platform == "win32" else "tailscale")
    fake.write_text("")
    assert not tailscale.valid_exe(str(fake))  # not a program
    assert not tailscale.valid_exe(str(tmp_path / "missing.exe"))


def test_the_download_page_is_for_this_system():
    url = tailscale.download_url()
    assert url.startswith("https://tailscale.com/download/")
    assert url.endswith({"win32": "windows", "darwin": "mac"}.get(sys.platform, "linux"))
