"""The first-run setup wizard, end to end, with a pretend Tailscale: the steps and the progress
bar, the language, waiting for the login and going on by itself once Tailscale runs, the
subtitle account saved, the suggested add-ons, the tour after joining, and a phone-wide window.

Not part of `pytest`. Tailscale is a small script (TAILSCALE_EXE) that prints the JSON of
`tailscale status --json` from a file the test rewrites; the real one on this computer is not
asked. The server runs without run.py, so the link step can only say "restart".

    .\\.venv\\Scripts\\python tests\\e2e\\setup_wizard.py            # headless
    .\\.venv\\Scripts\\python tests\\e2e\\setup_wizard.py --headed   # watch it
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
KEY = "e2e-key"
RESULTS: list[bool] = []

LOGIN = {"BackendState": "NeedsLogin", "AuthURL": "https://login.tailscale.com/a/e2e-test"}
RUNNING = {"BackendState": "Running", "Self": {"DNSName": "pc.tail1234.ts.net."}}


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f" :: {detail}" if detail else ""), flush=True)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def fake_tailscale(folder: Path) -> tuple[Path, Path]:
    """A "tailscale" that answers `status --json` with whatever is in state.json."""
    folder.mkdir(parents=True, exist_ok=True)
    state = folder / "state.json"
    if os.name == "nt":
        exe = folder / "tailscale.bat"
        exe.write_text('@type "%~dp0state.json"\r\n', encoding="ascii")
    else:
        exe = folder / "tailscale"
        exe.write_text('#!/bin/sh\ncat "$(dirname "$0")/state.json"\n', encoding="ascii")
        exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return exe, state


def start_server(port: int, data_dir: Path, exe: Path) -> subprocess.Popen:
    env = dict(os.environ, ACCESS_KEY=KEY, DATA_DIR=str(data_dir), COWATCH_DOTENV="", ADDONS_BUILTIN="0",
               UPDATE_CHECK="0", TAILSCALE_EXE=str(exe))
    for name in ("TAILSCALE_SERVE", "TAILSCALE_FUNNEL", "OPENSUBTITLES_API_KEY", "OPENSUBTITLES_USERNAME",
                 "OPENSUBTITLES_PASSWORD"):
        env.pop(name, None)
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "server.main:app", "--host", "127.0.0.1", "--port", str(port),
         "--log-level", "warning"], cwd=ROOT, env=env)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/static/app.js", timeout=2):
                return proc
        except OSError:
            if proc.poll() is not None:
                raise RuntimeError("the server exited during startup") from None
            time.sleep(0.3)
    proc.terminate()
    raise RuntimeError("the server did not start within 30 s")


def step_now(page) -> str:
    return page.evaluate("document.querySelector('#setupSteps li.now span').textContent")


def run(headed: bool) -> None:
    sys.stdout.reconfigure(errors="replace")  # a Windows console without the tick mark
    tmp = Path(tempfile.mkdtemp(prefix="cowatch-e2e-setup-"))
    exe, state = fake_tailscale(tmp / "ts")
    state.write_text(json.dumps(LOGIN), encoding="utf-8")
    data = tmp / "data"
    port = free_port()
    server = start_server(port, data, exe)
    # localhost, not 127.0.0.1: the wizard is the host's, like the settings
    base = f"http://localhost:{port}"
    errors: list[str] = []
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=not headed)
            ctx = browser.new_context(viewport={"width": 1280, "height": 860}, locale="tr-TR")
            page = ctx.new_page()
            page.on("pageerror", lambda exc: errors.append(f"pageerror: {exc}"))
            page.on("console", lambda msg: msg.type == "error" and "favicon" not in msg.text
                    and errors.append(f"console: {msg.text}"))
            page.goto(f"{base}/?k={KEY}#setup")

            page.wait_for_selector("#setupOverlay:not([hidden])", timeout=15000)
            page.wait_for_selector("#setupBody h3")
            check("#setup opens the wizard over the join screen, seven steps, Turkish first",
                  page.locator("#setupSteps li").count() == 7 and page.inner_text("#setupTitle") == "Co-Watch kurulumu"
                  and page.evaluate("location.hash") == "", page.inner_text("#setupTitle"))
            page.select_option("#setupBody select", "en")
            page.wait_for_function("document.querySelector('#setupTitle').textContent === 'Co-Watch setup'")
            check("the language chosen on the first step changes the whole page",
                  page.inner_text("#setupBtn") == "Setup" and page.inner_text("#setupNext") == "Let's start")

            page.click("#setupNext")
            page.wait_for_selector("#setupBody input[name=setupConn]")
            checked = page.evaluate("document.querySelector('#setupBody input[name=setupConn]:checked').value")
            bar = page.evaluate("parseFloat(document.querySelector('#setupBar').style.width)")
            check("connection step: the saved choice is picked, Funnel is the recommended one, the bar moved",
                  checked == "serve" and page.locator("#setupBody .tag").count() == 1 and 10 < bar < 20, f"{checked} {bar}")

            page.click("#setupNext")
            page.wait_for_selector("#setupBody a[href='https://login.tailscale.com/a/e2e-test']", timeout=10000)
            check("Tailscale step: not logged in, the login link and a waiting bar; Next waits for it",
                  page.locator("#setupBody .setup-wait .stripe").count() == 1 and page.is_disabled("#setupNext")
                  and page.is_visible("#setupSkip") and step_now(page) == "Tailscale")
            state.write_text(json.dumps(RUNNING), encoding="utf-8")
            page.wait_for_selector("#setupBody .setup-check.ok", timeout=10000)
            check("logged in: the wizard sees it by itself", "pc.tail1234.ts.net" in page.inner_text("#setupBody"),
                  page.inner_text("#setupBody"))
            page.wait_for_function("document.querySelector('#setupSteps li.now span').textContent === \"Friends' link\"",
                                   timeout=6000)
            check("and goes on to the link step by itself; the Tailscale step is ticked",
                  page.locator("#setupSteps li.done").count() == 3)
            check("without run.py the link step asks for a restart", "reopen Co-Watch" in page.inner_text("#setupBody"),
                  page.inner_text("#setupBody"))

            page.click("#setupSkip")
            page.wait_for_selector("#setupBody a[href='https://www.opensubtitles.com/consumers']")
            page.fill("#setupBody .field input", "e2e-api-key")
            page.click("#setupNext")
            page.wait_for_function("document.querySelector('#setupSteps li.now span').textContent === 'Add-ons'")
            saved = json.loads((data / "settings.json").read_text(encoding="utf-8"))
            setup = json.loads((data / "setup.json").read_text(encoding="utf-8"))
            check("the subtitle key is saved with the rest of the settings untouched; the wizard is not done yet",
                  saved["osApiKey"] == "e2e-api-key" and saved["connection"] == "serve" and setup == {"done": False},
                  f"{saved.get('osApiKey')} {setup}")

            rows = page.locator("#setupBody .setup-addon")
            check("add-ons: the suggested subtitle add-on with an Add button, a note on legal add-ons",
                  rows.count() == 1 and "OpenSubtitles v3" in rows.first.inner_text()
                  and rows.first.locator("button").count() == 1 and "responsible" in page.inner_text("#setupBody"))

            page.click("#setupNext")
            page.wait_for_selector("#setupBody .setup-summary")
            summary = page.locator("#setupBody .setup-summary li")
            check("the last step sums it up, the bar is full",
                  summary.count() == 4 and page.evaluate("document.querySelector('#setupBar').style.width") == "100%"
                  and page.locator("#setupBody .setup-summary li.no").count() == 2,  # no link without run.py, no add-on
                  " | ".join(page.inner_text("#setupBody .setup-summary").splitlines())
                  + " " + page.evaluate("document.querySelector('#setupBar').style.width"))
            page.click("#setupNext")
            page.wait_for_selector("#setupOverlay", state="hidden")
            deadline = time.monotonic() + 5  # the page closes the wizard first and tells the server after
            done = None
            while done != {"done": True} and time.monotonic() < deadline:
                time.sleep(0.1)
                try:
                    done = json.loads((data / "setup.json").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    pass
            check("finishing marks it done", done == {"done": True}, str(done))

            # the tour waits for the join screen, then goes over the page
            page.fill("#nameInput", "Host")
            page.click("#joinForm button[type=submit]")
            page.wait_for_selector("#tour:not([hidden])", timeout=5000)
            page.wait_for_selector(".tour-hl", timeout=5000)
            first = page.inner_text("#tourText")
            cursor = page.evaluate("[parseFloat(tourCursor.style.left), parseFloat(tourCursor.style.top)]")
            hl = page.evaluate("document.querySelector('.tour-hl').id")
            check("after joining, a cursor goes to the first place and says what it is",
                  bool(first) and hl == "setupBtn" and cursor != [640, 430], f"{hl} {first} {cursor}")
            stops = int(page.inner_text("#tourCount").split("/")[1])
            for _ in range(stops - 1):
                before = page.inner_text("#tourText")
                page.click("#tourNext")
                page.wait_for_function(f"document.querySelector('#tourText').textContent !== {json.dumps(before)}")
            check("each stop has its own note; the last one ends the tour",
                  page.inner_text("#tourNext") == "OK" and stops >= 5, str(stops))
            page.click("#tourNext")
            page.wait_for_selector("#tour", state="hidden")
            check("no highlight is left behind", page.locator(".tour-hl").count() == 0)

            page.click("#setupBtn")
            page.wait_for_selector("#setupOverlay:not([hidden])")
            page.keyboard.press("Escape")
            page.wait_for_selector("#setupOverlay", state="hidden")
            check("the Setup button opens it again, Esc closes it", True)

            phone = browser.new_context(viewport={"width": 390, "height": 844}, locale="tr-TR",
                                        is_mobile=True, has_touch=True).new_page()
            phone.on("pageerror", lambda exc: errors.append(f"phone pageerror: {exc}"))
            phone.goto(f"{base}/?k={KEY}#setup")
            phone.wait_for_selector("#setupBody h3", timeout=15000)
            card = phone.locator("#setupCard").bounding_box()
            check("phone width: the card fits", card["x"] >= 0 and card["x"] + card["width"] <= 391, str(card))

            page.screenshot(path=str(tmp / "host.png"))
            check("no console errors", not errors, "; ".join(errors[:5]))
            browser.close()
    finally:
        server.terminate()
        try:
            server.wait(10)
        except subprocess.TimeoutExpired:
            server.kill()
    failed = RESULTS.count(False)
    print(f"\n{len(RESULTS) - failed}/{len(RESULTS)} passed")
    if not failed:
        shutil.rmtree(tmp, ignore_errors=True)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    run(headed="--headed" in sys.argv)
