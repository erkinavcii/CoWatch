"""Voice and camera, end to end, against a real server and ffmpeg (two_viewers.py covers sync,
subtitles, pointers, pokes and the pen).

The host opens the localhost link; the guest carries the header Tailscale Serve adds, so the
server sees it as a friend coming through HTTPS and keeps the local file field from it.
Chromium's fake camera stands in for the cameras, synthesised speech for the microphones.
Checks: voice, who is talking, the film getting quieter, a dropped connection, camera tiles,
fullscreen, Ctrl+E; then a third viewer joins from the preview with both on, and the tiles
are dragged, shrunk, and the connections rebuilt.

    .\\.venv\\Scripts\\python -m pip install -r requirements-dev.txt
    .\\.venv\\Scripts\\python -m playwright install chromium
    .\\.venv\\Scripts\\python tests\\e2e\\voice_camera.py            (--headed to watch)

Needs ffmpeg (with flite, as in the Gyan builds). Not part of pytest (no test_ prefix).
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
KEY = "e2e-key"
FAKE_MEDIA = ["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"]
SAMPLES = ROOT / "samples"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_video(work: Path) -> Path:
    """The README's test video: the second in big digits, H.264 with AC3 5.1 sound."""
    existing = SAMPLES / "test-video.mkv"
    if existing.is_file():
        return existing
    out = work / "test-video.mkv"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=24",
         "-f", "lavfi", "-i", "sine=frequency=440", "-t", "60", "-c:v", "libx264", "-g", "48",
         "-pix_fmt", "yuv420p", "-af", "volume=0.1", "-c:a", "ac3", "-ac", "6", str(out)],
        check=True,
    )
    return out


SPEECH = ("Hello, can you hear me? This scene is great. Wait, who is that man in the red coat? "
          "I think he was in the first part too. Let us watch the next one after this.")


def fake_voice(work: Path) -> Path:
    """Sound for the fake microphone (Chrome loops the file). Chrome's own fake microphone only
    beeps briefly, too short to count as talking, and a steady tone is removed by the noise
    suppressor within half a second; synthesised speech gets through like a real voice."""
    out = work / "voice.wav"
    text = work / "speech.txt"
    text.write_text(SPEECH, encoding="utf-8")
    # The filter graph wants a relative path with forward slashes, hence the working folder.
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "flite=textfile=speech.txt:voice=slt",
         "-ar", "48000", "-ac", "1", "-c:a", "pcm_s16le", out.name],
        check=True, cwd=work,
    )
    return out


def start_fake_releases() -> tuple[ThreadingHTTPServer, list[str]]:
    """GitHub's "latest release" answer, with a version far ahead of this one."""
    agents: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            agents.append(self.headers.get("User-Agent", ""))
            body = json.dumps({"tag_name": "v99.0.0", "draft": False, "prerelease": False}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, agents


def check_update_notice(host, guest, agents: list[str]) -> None:
    """The host's Share card says a new version is out, with the release page; the guest sees nothing."""
    host.wait_for_selector("#updateNote", state="visible", timeout=15000)
    text = host.locator("#updateNote").inner_text()
    assert "99.0.0" in text, text
    href = host.locator("#updateNote a").get_attribute("href")
    assert href == "https://github.com/erkinavcii/CoWatch/releases/tag/v99.0.0", href
    assert agents and all(a.startswith("Co-Watch/") for a in agents), agents
    guest.wait_for_timeout(3500)  # one status poll
    assert guest.locator("#updateNote").is_hidden(), "the guest sees the update notice"
    assert guest.evaluate("fetch('/api/status').then(r => r.json()).then(s => s.update)") is None
    ok("a newer release: a notice with its link for the host only")
    host.click("#settingsBtn")
    host.wait_for_selector("#settingsOverlay", state="visible", timeout=10000)
    assert host.locator('#settingsForm input[name="bufferWait"][value="wait"]').is_checked()
    assert host.locator('#settingsForm input[name="bufferWait"][value="skip"]').is_visible()
    footer = host.locator("#settingsVersion").inner_text()
    assert "0." in footer and "99.0.0" in footer, footer
    host.click("#settingsClose")
    host.wait_for_selector("#settingsOverlay", state="hidden", timeout=5000)
    ok("the settings page shows this version, the new one, and the buffer wait choice")


def start_server(port: int, data_dir: Path, library: Path, extra: dict | None = None) -> subprocess.Popen:
    env = dict(os.environ, DATA_DIR=str(data_dir), ACCESS_KEY=KEY, OPENSUBTITLES_API_KEY="", COWATCH_DOTENV="",
               ADDONS_BUILTIN="0", LIBRARY_DIRS=str(library), UPDATE_CHECK="0")
    env.update(extra or {})
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "server.main:app", "--host", "127.0.0.1", "--port", str(port),
         "--log-level", "warning"],
        cwd=ROOT, env=env, creationflags=flags,
    )
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/static/app.js", timeout=1)
            return proc
        except OSError:
            time.sleep(0.3)
    proc.kill()
    raise RuntimeError("server did not start")


def stop_server(proc: subprocess.Popen) -> None:
    # A gentle stop lets the server's shutdown end ffmpeg too.
    proc.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT)
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def ok(text: str) -> None:
    print(f"  ok  {text}")


SENDER_WARNINGS: list[str] = []


def watch_console(page: Page, name: str) -> None:
    """Collects the warnings of a rejected sender limit (setParameters) from every page."""
    def on_console(msg) -> None:
        if "setParameters" in msg.text:
            SENDER_WARNINGS.append(f"{name} console: {msg.text}")
    page.on("console", on_console)


def debug(page: Page) -> dict:
    return page.evaluate("cowatchDebug()")


def join(page: Page, base: str, name: str) -> None:
    page.goto(f"{base}/?k={KEY}")
    page.fill("#nameInput", name)
    page.click("#joinForm button[type=submit]")
    page.wait_for_function("cowatchDebug().members.some(m => m.name && m.name !== '?' && m.id === cowatchDebug().clientId)")


def in_sync(host: Page, guest: Page, label: str) -> None:
    a, b = debug(host), debug(guest)
    assert abs(a["drift"]) < 0.5 and abs(b["drift"]) < 0.5, f"{label}: drift {a['drift']:.2f} / {b['drift']:.2f}"
    assert abs(a["filmTime"] - b["filmTime"]) < 1.0, f"{label}: {a['filmTime']:.2f} vs {b['filmTime']:.2f}"
    ok(f"{label}: {a['filmTime']:.1f} s / {b['filmTime']:.1f} s")


def peers_connected(page: Page, count: int = 1) -> None:
    page.wait_for_function(
        f"(() => {{ const v = cowatchDebug().voice; return v.peers.length === {count}"
        " && v.peers.every(p => p.state === 'connected' && p.transceivers === 4); })()",
        timeout=20000)


def tile_plays(page: Page, member_id: str) -> None:
    page.wait_for_function(
        f"(() => {{ const v = document.querySelector('.cam.live[data-id=\"{member_id}\"] video');"
        " return !!v && v.videoWidth > 0 && v.currentTime > 0.5; })()", timeout=20000)


def hears(page: Page) -> None:
    """Sound is coming in from the other viewer."""
    page.wait_for_function("cowatchDebug().voice.peers.some(p => p.level > 0.001)", timeout=15000)


def toggle_trust(host: Page, guest_id: str) -> None:
    host.click(f".member.others[data-id='{guest_id}']")
    host.wait_for_selector("#peerGrant", state="visible", timeout=5000)
    host.click("#peerGrant")


def check_library(host: Page, guest: Page, video: Path) -> None:
    """The host trusts the guest with the film folder; the guest opens the film from it."""
    item = f"#libraryList button[title$='/{video.name}']"
    host.wait_for_selector(item, timeout=10000)
    assert guest.locator("#libraryBox").is_hidden(), "guest sees the film folder before the host trusts them"
    guest_id = debug(guest)["clientId"]
    toggle_trust(host, guest_id)
    guest.wait_for_function(f"cowatchDebug().members.some(m => m.id === '{guest_id}' && m.cohost)", timeout=5000)
    guest.wait_for_selector(item, timeout=10000)
    assert guest.locator("#pathForm").is_hidden(), "a trusted guest still must not type paths"
    host.wait_for_selector(f".member[data-id='{guest_id}'] .role", timeout=5000)
    ok("host trusts the guest: the film folder shows up for them, with a badge")
    guest.click(item)
    for page in (host, guest):
        page.wait_for_function("document.querySelector('#video').readyState >= 2", timeout=90000)
    ok("the guest opened the film from the host's folder; stream loaded in both")
    toggle_trust(host, guest_id)
    guest.wait_for_selector("#libraryBox", state="hidden", timeout=10000)
    ok("trust taken back: the film folder is gone for the guest")


def check_voice(host: Page, guest: Page) -> None:
    host_id = debug(host)["clientId"]
    peers_connected(host)
    peers_connected(guest)
    ok("voice connection up, four transceivers each side (sound, camera, screen picture and sound)")

    host.click("#micBtn")
    host.wait_for_function("cowatchDebug().voice.mic")
    guest.wait_for_function(f"cowatchDebug().members.some(m => m.id === '{host_id}' && m.mic)")
    hears(guest)
    ok("the host's microphone reaches the guest")

    guest.wait_for_function(f"cowatchDebug().voice.speaking.includes('{host_id}')", timeout=10000)
    guest.wait_for_function("cowatchDebug().voice.filmVolume < 0.9", timeout=5000)
    assert guest.locator(f".member[data-id='{host_id}']").evaluate("n => n.classList.contains('speaking')")
    ok("the guest sees the host talking and the film gets quieter")

    guest.evaluate("cowatchDebug.reconnect()")
    guest.wait_for_function(f"cowatchDebug().clientId && !cowatchDebug().members.some(m => m.id === '{debug(guest)['clientId']}')"
                            " && cowatchDebug().members.length === 2", timeout=15000)
    peers_connected(guest)
    peers_connected(host)
    hears(guest)
    ok("after the guest's connection drops, sound comes back")

    host.click("#micBtn")
    host.wait_for_function("!cowatchDebug().voice.mic")
    guest.wait_for_function(f"cowatchDebug().members.some(m => m.id === '{host_id}' && !m.mic)")
    guest.wait_for_function("cowatchDebug().voice.filmVolume > 0.99", timeout=5000)
    assert host.locator("#micBtn").evaluate("n => n.classList.contains('off')")
    ok("microphone off: shown to the guest, the film is back to full volume")


def check_camera(host: Page, guest: Page) -> None:
    guest_id = debug(guest)["clientId"]
    assert host.locator("#cams .cam").count() == 0, "tiles while every camera is off"

    guest.click("#camBtn")
    guest.wait_for_function("cowatchDebug().voice.camLive")
    tile_plays(host, guest_id)
    assert host.locator(".cam.me:not(.live) .cam-face").is_visible(), "the host's own tile should show the ball"
    guest.wait_for_selector(".cam.me.live", timeout=5000)
    ok("the guest's camera plays in the host's tile; the host's tile shows a ball")

    for page in (host, guest):  # the limits are set on both sides once connected, camera on or not
        peer = debug(page)["voice"]["peers"][0]
        assert peer["videoMaxBitrate"] == 500000 and peer["videoMaxFramerate"] == 24, peer
        assert peer["transceivers"] == 4, peer
    assert debug(guest)["voice"]["peers"][0]["sendingVideo"]
    ok("camera capped at 500 kbps and 24 frames a second, no new transceivers")

    tile = host.locator(f".cam.others[data-id='{guest_id}']")
    tile.click()
    host.wait_for_selector("#camBig", state="visible", timeout=3000)
    host.wait_for_function("(() => { const v = document.querySelector('#camBig video'); return v.videoWidth > 0 && !v.paused; })()",
                           timeout=5000)
    big, small = host.locator("#camBig").bounding_box(), tile.bounding_box()
    assert big["width"] > small["width"] * 2, (big, small)
    guest.wait_for_timeout(800)
    assert guest.locator(".ripple").count() == 0, "a click on a tile poked"

    # Its corner resizes it (the top left stays), a drag moves it; both are kept.
    big_box = host.locator("#camBig")
    b0 = big_box.bounding_box()
    big_box.hover()
    corner = host.locator("#camBigResize").bounding_box()
    host.mouse.move(corner["x"] + corner["width"] / 2, corner["y"] + corner["height"] / 2)
    host.mouse.down()
    host.mouse.move(corner["x"] - 240, corner["y"] - 135, steps=8)
    host.mouse.up()
    b1 = big_box.bounding_box()
    assert b1["width"] < b0["width"] - 150 and abs(b1["x"] - b0["x"]) < 3 and abs(b1["y"] - b0["y"]) < 3, (b0, b1)
    assert abs(b1["width"] / b1["height"] - b0["width"] / b0["height"]) < 0.05, (b0, b1)
    assert big_box.is_visible(), "the drag on its corner closed it"
    host.mouse.move(b1["x"] + b1["width"] / 2, b1["y"] + b1["height"] / 2)
    host.mouse.down()
    host.mouse.move(b1["x"] + b1["width"] / 2 - 100, b1["y"] + b1["height"] / 2 + 50, steps=8)
    host.mouse.up()
    b2 = big_box.bounding_box()
    assert abs(b2["x"] - (b1["x"] - 100)) < 4 and abs(b2["y"] - (b1["y"] + 50)) < 4, (b1, b2)
    assert big_box.is_visible(), "a drag closed it"
    stage = host.locator("#stage").bounding_box()
    host.mouse.move(b2["x"] + 20, b2["y"] + 20)
    host.mouse.down()
    host.mouse.move(stage["x"] - 400, stage["y"] - 400, steps=6)  # far out: it stays whole on the stage
    host.mouse.up()
    b3 = big_box.bounding_box()
    assert b3["x"] >= stage["x"] - 1 and b3["y"] >= stage["y"] - 1, (stage, b3)
    assert host.evaluate("JSON.parse(localStorage.getItem('cowatch.prefs.v1')).camBox.h") < 0.5
    host.locator("#camBigClose").click()
    host.wait_for_selector("#camBig", state="hidden", timeout=3000)
    tile.click()
    host.wait_for_selector("#camBig", state="visible", timeout=3000)
    b4 = big_box.bounding_box()
    assert abs(b4["x"] - b3["x"]) < 3 and abs(b4["width"] - b3["width"]) < 3, (b3, b4)
    host.click("#fsBtn")  # the same place, as shares of the bigger stage
    host.wait_for_function("document.fullscreenElement && document.fullscreenElement.id === 'stage'", timeout=5000)
    full = host.locator("#stage").bounding_box()
    b5 = big_box.bounding_box()
    assert abs(b5["height"] / full["height"] - b4["height"] / stage["height"]) < 0.02, (b4, b5)
    # Dragged into the bottom right corner in fullscreen it stops above the control bar, so its
    # own corner is not under the fullscreen button and still makes it smaller.
    host.mouse.move(b5["x"] + 20, b5["y"] + 20)
    host.mouse.down()
    host.mouse.move(full["x"] + full["width"] + 400, full["y"] + full["height"] + 400, steps=8)
    host.mouse.up()
    b6 = big_box.bounding_box()
    bar = host.locator("#controls").bounding_box()
    assert b6["y"] + b6["height"] <= bar["y"] + 1 and b6["x"] + b6["width"] >= full["x"] + full["width"] - 2, (b6, bar)
    big_box.hover()
    corner = host.locator("#camBigResize").bounding_box()
    cx, cy = corner["x"] + corner["width"] / 2, corner["y"] + corner["height"] / 2
    assert host.evaluate(f"document.elementFromPoint({cx}, {cy}).id") == "camBigResize"
    host.mouse.move(cx, cy)
    host.mouse.down()
    host.mouse.move(cx - 200, cy - 112, steps=8)
    host.mouse.up()
    b7 = big_box.bounding_box()
    assert b7["width"] < b6["width"] - 120, (b6, b7)
    assert host.evaluate("document.fullscreenElement && document.fullscreenElement.id") == "stage"
    host.evaluate("document.exitFullscreen()")
    host.wait_for_function("!document.fullscreenElement")
    guest.wait_for_timeout(500)
    assert guest.locator(".ripple").count() == 0, "moving the camera poked"
    ok("the large camera resizes by its corner and moves by a drag, kept on the stage and after closing; "
       "in fullscreen it stays above the control bar and its corner still makes it smaller")

    host.locator("#camBig").click()
    host.wait_for_selector("#camBig", state="hidden", timeout=3000)
    ok("a click on a camera shows it large, another click makes it small; no poke")
    tile.click(button="right")
    host.wait_for_selector("#peerPop", state="visible", timeout=3000)
    host.keyboard.press("Escape")
    ok("a right click on a tile opens the volume")

    host.click("#fsBtn")
    host.wait_for_function("document.fullscreenElement && document.fullscreenElement.id === 'stage'", timeout=5000)
    assert tile.is_visible(), "tile gone in fullscreen"
    box = tile.bounding_box()
    viewport = host.viewport_size
    assert box["x"] + box["width"] <= viewport["width"] + 1 and box["y"] >= 0, box
    host.evaluate("document.exitFullscreen()")
    host.wait_for_function("!document.fullscreenElement")
    ok("tiles stay on screen in fullscreen")

    guest.click("#camBtn")
    guest.wait_for_function("!cowatchDebug().voice.cam")
    host.wait_for_function("document.querySelectorAll('#cams .cam').length === 0", timeout=5000)
    ok("camera off: released, and the tiles go away")

    # Focus off any field, without a click on the picture (that would play or pause the film).
    guest.evaluate("document.activeElement && document.activeElement.blur()")
    guest.keyboard.press("Control+e")
    host.wait_for_function(f"cowatchDebug().members.some(m => m.id === '{guest_id}' && m.cam)", timeout=10000)
    guest.keyboard.press("Control+e")
    host.wait_for_function(f"cowatchDebug().members.some(m => m.id === '{guest_id}' && !m.cam)", timeout=10000)
    assert not debug(guest)["penMode"]
    ok("Ctrl+E turns the camera on and off")


def film_paused(page: Page, paused: bool) -> None:
    page.wait_for_function(f"document.querySelector('#video').paused === {'true' if paused else 'false'}", timeout=15000)


def check_screen(host: Page, guest: Page) -> None:
    """The guest asks to share their screen; the host declines, then allows; the film waits."""
    guest_id = debug(guest)["clientId"]
    ask = f".share-ask[data-from='{guest_id}']"
    guest.locator("#stage").hover()
    guest.click("#screenBtn")
    host.wait_for_selector(ask, timeout=10000)
    guest.wait_for_selector(".share-ask[data-mine] video", timeout=5000)
    assert debug(host)["screen"]["owner"] is None
    assert not any(p["sendingScreen"] for p in debug(guest)["voice"]["peers"]), "screen sent before the answer"
    host.click(f"{ask} button.ghost")
    guest.wait_for_function("!cowatchDebug().screen.mine", timeout=5000)
    assert debug(host)["screen"]["owner"] is None
    ok("a guest's request waits for the host, nothing is sent meanwhile; declined, the capture closes")

    host.locator("#stage").hover()
    host.click("#playBtn")
    for page in (host, guest):
        film_paused(page, False)
    guest.locator("#stage").hover()
    guest.click("#screenBtn")
    host.wait_for_selector(f"{ask} button.primary", timeout=10000)
    host.click(f"{ask} button.primary")
    for page in (host, guest):
        page.wait_for_function("cowatchDebug().screen.showing", timeout=20000)
        film_paused(page, True)
    assert all(p["sendingScreen"] for p in debug(guest)["voice"]["peers"])
    assert debug(host)["voice"]["peers"][0]["transceivers"] == 4
    assert host.locator("#screenTag").inner_text().startswith("Misafir")
    ok("allowed: the guest's screen covers the film in both windows, and the film waits")

    guest.wait_for_function("cowatchDebug().voice.peers.every(p => p.screenMaxBitrate === 4000000)", timeout=10000)
    guest.locator("#stage").hover()
    guest.click("#screenMenuBtn")
    guest.wait_for_selector("#screenMenu", state="visible", timeout=5000)
    guest.select_option("#screenQuality", "low")
    guest.wait_for_function("cowatchDebug().voice.peers.every(p => p.screenMaxBitrate === 1500000)", timeout=10000)
    low = debug(guest)["voice"]["peers"][0]
    assert low["screenDegradation"] in (None, "maintain-framerate"), low
    guest.select_option("#screenQuality", "high")
    guest.wait_for_function("cowatchDebug().voice.peers.every(p => p.screenMaxBitrate === 10000000 && p.screenDown === 1)",
                            timeout=10000)
    high = debug(guest)["voice"]["peers"][0]
    assert high["screenDegradation"] in (None, "maintain-resolution"), high
    guest.wait_for_function(r"/\d+×\d+/.test(document.querySelector('#screenStats').textContent)", timeout=10000)
    host.locator("#stage").hover()
    host.click("#screenMenuBtn")
    host.wait_for_function(r"/^Gelen: \d+×\d+/.test(document.querySelector('#screenStats').textContent)", timeout=10000)
    stats = host.locator("#screenStats").inner_text()
    for page in (host, guest):
        page.keyboard.press("Escape")
        page.wait_for_selector("#screenMenu", state="hidden", timeout=5000)
    ok(f"the sharer picks low and high quality, both see the live picture size ({stats.strip()})")

    host.click(f".member.others[data-id='{guest_id}']")
    host.wait_for_selector("#peerStopShare", state="visible", timeout=5000)
    host.click("#peerStopShare")
    for page in (host, guest):
        page.wait_for_function("!cowatchDebug().screen.owner && !cowatchDebug().screen.mine", timeout=10000)
        film_paused(page, False)
    assert host.locator("#screenVideo").is_hidden()
    ok("the host stops it: the screen goes and the film goes on")

    host.locator("#stage").hover()
    host.click("#screenBtn")  # the host shares without asking
    guest.wait_for_function(f"cowatchDebug().screen.owner === '{debug(host)['clientId']}' && cowatchDebug().screen.showing",
                            timeout=20000)
    host.locator("#stage").hover()
    host.click("#screenBtn")
    guest.wait_for_function("!cowatchDebug().screen.owner", timeout=10000)
    for page in (host, guest):
        film_paused(page, False)
    host.locator("#stage").hover()
    host.click("#playBtn")
    for page in (host, guest):
        film_paused(page, True)
    ok("the host shares at once and stops; the film is paused again for the next checks")


def check_third_viewer(browser, base: str, host: Page, guest: Page) -> None:
    """A third viewer turns the camera and microphone on in the preview before joining."""
    ctx = browser.new_context(viewport={"width": 1100, "height": 720}, locale="tr-TR",
                              extra_http_headers={"Tailscale-User-Login": "third@example.com"})
    third = ctx.new_page()
    watch_console(third, "third")
    third.goto(f"{base}/?k={KEY}")
    third.fill("#nameInput", "Üçüncü")
    third.click("#preCamBtn")
    third.click("#preMicBtn")
    third.wait_for_function("(() => { const v = document.querySelector('#previewVideo');"
                            " return document.querySelector('#preview').classList.contains('live') && v.videoWidth > 0; })()",
                            timeout=10000)
    third.wait_for_selector("#previewMeter i.on", state="attached", timeout=10000)
    ok("preview: camera picture and microphone meter before joining")

    third.click("#joinForm button[type=submit]")
    third_id = third.evaluate("cowatchDebug().clientId")
    for page in (host, guest):
        page.wait_for_function(f"cowatchDebug().members.some(m => m.id === '{third_id}' && m.joined && m.mic && m.cam)")
        tile_plays(page, third_id)
    for page in (host, guest, third):
        peers_connected(page, 2)
    hears(host)
    ok("joined with camera and microphone on; three viewers, each connected to the other two")

    # Drag the tiles to the bottom left of the host's picture.
    tile = host.locator(f".cam.others[data-id='{third_id}']")
    box = tile.bounding_box()
    stage = host.locator("#stage").bounding_box()
    host.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    host.mouse.down()
    host.mouse.move(stage["x"] + 80, stage["y"] + stage["height"] - 120, steps=10)
    host.mouse.up()
    host.wait_for_function("document.querySelector('#camsBox').parentNode.id === 'sideLeft'", timeout=3000)
    # The whole stack sits in the bottom left; with the chat column beside it the picture is short
    # enough that the top tile of three may reach above the middle.
    box = host.locator("#camsBox").bounding_box()
    assert box["x"] < stage["x"] + stage["width"] / 2 and box["y"] + box["height"] > stage["y"] + stage["height"] * 0.75, box
    assert host.locator("#peerPop").is_hidden(), "dropping the tiles opened the volume box"
    playing = host.evaluate("cowatchDebug().room.playing")
    host.wait_for_timeout(500)  # a click on the picture would play or pause after 250 ms
    assert host.evaluate("cowatchDebug().room.playing") == playing, "dropping the tiles played or paused the film"
    ok("tiles dragged to the bottom left corner, the film left alone")

    width = tile.bounding_box()["width"]
    tile.hover()
    host.click("#camsSizeBtn")
    host.wait_for_function(f"document.querySelector('.cam.others[data-id=\"{third_id}\"]').getBoundingClientRect().width < {width - 20}")
    host.click("#camsSizeBtn")
    host.wait_for_function(f"document.querySelector('.cam.others[data-id=\"{third_id}\"]').getBoundingClientRect().width > {width - 2}")
    ok("one button shrinks and restores the tiles")

    guest.evaluate("cowatchDebug.resetPeers()")
    peers_connected(guest, 2)
    peers_connected(host, 2)
    peers_connected(third, 2)
    tile_plays(guest, third_id)
    for page in (host, guest, third):
        page.wait_for_function("cowatchDebug().voice.peers.every(p => p.videoMaxBitrate === 500000 && p.videoMaxFramerate === 24)",
                               timeout=5000)
    ok("rebuilt connections come back, picture and camera limits included")

    ctx.close()
    for page in (host, guest):
        peers_connected(page, 1)
        page.wait_for_function("document.querySelector('#camsBox').hidden", timeout=5000)
    ok("the third viewer leaves: connection and tiles go")


def run(headed: bool) -> None:
    work = Path(tempfile.mkdtemp(prefix="cowatch-e2e-"))
    video = test_video(work)
    voice = fake_voice(work)
    port = free_port()
    base = f"http://localhost:{port}"
    releases, agents = start_fake_releases()
    server = start_server(port, work / "data", video.parent, {
        "UPDATE_CHECK": "1", "UPDATE_DELAY_S": "0",
        "UPDATE_URL": f"http://127.0.0.1:{releases.server_address[1]}/repos/erkinavcii/CoWatch/releases/latest"})
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                headless=not headed,
                args=FAKE_MEDIA + [f"--use-file-for-fake-audio-capture={voice}", "--autoplay-policy=no-user-gesture-required"])
            host_ctx = browser.new_context(viewport={"width": 1280, "height": 800}, locale="tr-TR")
            guest_ctx = browser.new_context(viewport={"width": 900, "height": 700}, locale="tr-TR",
                                            extra_http_headers={"Tailscale-User-Login": "friend@example.com"})
            host, guest = host_ctx.new_page(), guest_ctx.new_page()
            for name, page in (("host", host), ("guest", guest)):
                watch_console(page, name)
            try:
                join(host, base, "Host")
                join(guest, base, "Misafir")
                for page in (host, guest):
                    page.wait_for_function("cowatchDebug().members.length === 2")
                ok("both joined, two members each")

                host.wait_for_selector("#pathForm", state="visible", timeout=10000)
                guest.wait_for_timeout(3500)  # one status poll
                assert guest.locator("#pathForm").is_hidden(), "guest sees the local file field"
                ok("local file field: host only")
                check_update_notice(host, guest, agents)

                check_library(host, guest, video)

                # Subtitles, pointers, pokes and the pen are in two_viewers.py.
                host.click("#playBtn")
                for page in (host, guest):
                    page.wait_for_function("!document.querySelector('#video').paused && cowatchDebug().filmTime > 3",
                                           timeout=30000)
                in_sync(host, guest, "the guest plays along")

                host.locator("#stage").hover()  # the controls fade out while the film plays and the mouse is still
                host.click("#playBtn")
                for page in (host, guest):
                    page.wait_for_function("document.querySelector('#video').paused", timeout=10000)
                in_sync(host, guest, "paused")

                tracks = guest.evaluate(
                    "navigator.mediaDevices.getUserMedia({audio: true, video: true})"
                    ".then(s => { const n = s.getTracks().length; s.getTracks().forEach(t => t.stop()); return n; })")
                assert tracks == 2
                ok("fake camera and microphone available")

                check_voice(host, guest)
                check_camera(host, guest)
                check_screen(host, guest)
                check_third_viewer(browser, base, host, guest)

                host.click("#closeMedia")
                assert not SENDER_WARNINGS, "\n".join(SENDER_WARNINGS[:5])
                ok("no sender limit was rejected (setParameters) in any window")
                print("\nall good")
            except Exception:
                shots = Path(os.environ.get("E2E_SHOTS") or work)
                shots.mkdir(parents=True, exist_ok=True)
                for name, page in (("host", host), ("guest", guest)):
                    shot = shots / f"{name}.png"
                    page.screenshot(path=str(shot))
                    print(f"  screenshot: {shot}")
                    print("  screen menu:", page.evaluate("""() => { const m = document.querySelector('#screenMenu');
                      return [m.hidden, document.querySelector('#screenStats').textContent,
                              document.querySelector('#screenVideo').videoWidth]; }"""))
                    print("  page:", page.evaluate("JSON.stringify([cowatchDebug().screen, cowatchDebug().voice])"))
                raise
            finally:
                browser.close()
    finally:
        stop_server(server)
    shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    if not shutil.which("ffmpeg"):
        sys.exit("ffmpeg not found")
    run(headed="--headed" in sys.argv)
