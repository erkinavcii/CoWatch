"""Browser test: missing subtitles found by themselves (AUTO_SUBS=translate, a choice that is off
until the host turns it on). The film has only an English subtitle inside. The host never chose a
language, so the page's (Turkish) is looked for: a made-up OpenSubtitles has none for this file and
one by the film's name that is 6 s late; it is put in place and comes up by itself. The friend
reads Russian, which nobody has: it is translated from the English one.

    python tests/e2e/auto_subs.py [--headed]
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from two_viewers import DBG, KEY, RESULTS, blur, check, film_time, free_port, start_fake_ai, start_server  # noqa: E402

LENGTH = 300
LATE = 6.0


def dialogue() -> list[tuple[float, float]]:
    rng, at, out = random.Random(5), 3.0, []
    while True:
        at += rng.choice((0.3, 0.8, 1.5, 3.0, 8.0)) * rng.uniform(0.7, 1.4)
        end = at + rng.uniform(1.0, 3.5)
        if end > LENGTH - 12:
            return out
        out.append((at, end))
        at = end


LINES = dialogue()


def srt(text: str, late: float = 0.0) -> str:
    def at(s: float) -> str:
        ms = round(s * 1000)
        return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"
    return "".join(f"{i}\n{at(a + late)} --> {at(b + late)}\n{text} {i}\n\n" for i, (a, b) in enumerate(LINES, 1))


def expected(at: float) -> int | None:
    """The number of the line spoken now; None near its edges."""
    for i, (a, b) in enumerate(LINES, 1):
        if a + 0.4 < at < b - 0.4:
            return i
    return None


def start_fake_opensubtitles() -> tuple[ThreadingHTTPServer, list[str]]:
    asked: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, body: bytes) -> None:
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            url = urlparse(self.path)
            if url.path == "/file":
                self._send(srt("Satır", LATE).encode())
                return
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            how = "hash" if "moviehash" in query else "name"
            asked.append(f"{query['languages']} {how}")
            found = query["languages"] == "tr" and how == "name"
            self._send(json.dumps({"data": [{"attributes": {
                "language": "tr", "release": "Film.Another.Release", "files": [{"file_id": 7}]}}] if found else []}).encode())

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self._send(json.dumps({"link": f"http://127.0.0.1:{self.server.server_address[1]}/file", "remaining": 4}).encode())

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, asked


def run(headed: bool) -> None:
    tmp = Path(tempfile.mkdtemp(prefix="cowatch-e2e-subs-"))
    shots = Path(os.environ.get("E2E_SHOTS") or tmp / "shots")
    shots.mkdir(parents=True, exist_ok=True)
    (tmp / "en.srt").write_text(srt("Line"), encoding="utf-8")
    film = tmp / "Film Night 2019.mkv"
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=10", "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=48000",
        "-i", str(tmp / "en.srt"), "-map", "0", "-map", "1", "-map", "2", "-t", str(LENGTH),
        "-c:v", "libx264", "-preset", "ultrafast", "-g", "20", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "48k", "-c:s", "srt",
        "-metadata:s:a:0", "language=eng", "-metadata:s:s:0", "language=eng", "-metadata:s:s:0", "title=English", str(film),
    ], check=True)
    fake_os, asked = start_fake_opensubtitles()
    fake_ai, ai_port = start_fake_ai()
    # The server's OpenSubtitles address is fixed; Python runs this module first when it starts.
    hook = tmp / "hook"
    hook.mkdir()
    (hook / "sitecustomize.py").write_text(
        "import sys\nsys.path.insert(0, %r)\nfrom server.subtitles import OpenSubtitlesClient\n"
        "OpenSubtitlesClient.DEFAULT_BASE = 'http://127.0.0.1:%d'\n"
        % (str(Path(__file__).resolve().parents[2]), fake_os.server_address[1]), encoding="utf-8")
    port = free_port()
    server = start_server(port, tmp / "data", {
        "HELPER_PORT": str(free_port()), "AUTO_SUBS": "translate", "OPENSUBTITLES_API_KEY": "test", "PYTHONPATH": str(hook),
        "AI_PROVIDER": "custom", "AI_PROTOCOL": "openai", "AI_MODEL": "fake-model",
        "AI_BASE_URL": f"http://127.0.0.1:{ai_port}/v1", "AI_API_KEY": "test"})
    errors: list[str] = []
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=not headed, args=["--autoplay-policy=no-user-gesture-required"])
            pages = []
            for name, prefs in (("Erkin", {}), ("Masha", {"primaryLang": "ru"})):
                ctx = browser.new_context(viewport={"width": 1280, "height": 860}, locale="tr-TR")
                ctx.add_init_script("if (!localStorage.getItem('cowatch.prefs.v1')) localStorage.setItem('cowatch.prefs.v1', "
                                    f"JSON.stringify({json.dumps({'name': name, 'uiLang': 'tr', **prefs})}));")
                page = ctx.new_page()
                page.on("pageerror", lambda exc, n=name: errors.append(f"{n} pageerror: {exc}"))
                page.on("console", lambda msg, n=name: errors.append(f"{n} console: {msg.text}")
                        if msg.type == "error" and "favicon" not in msg.text else None)
                page.goto(f"http://127.0.0.1:{port}/?k={KEY}")
                page.click("#joinForm button[type=submit]")
                page.wait_for_function(f"() => {DBG}.members.some(m => m.id === {DBG}.clientId && m.color)")
                pages.append(page)
            a, b = pages
            a.fill("#pathInput", str(film))
            a.press("#pathInput", "Enter")
            for page in pages:
                page.wait_for_function(f"() => {DBG}.media && document.querySelector('#video').readyState >= 2", timeout=60000)

            def chosen(page) -> dict | None:
                return page.evaluate(f"() => {{ const d = {DBG}; return d.tracks.find(t => t.id === d.primary) || null; }}")

            a.wait_for_function(f"() => {{ const d = {DBG}; const t = d.tracks.find(x => x.id === d.primary); return t && t.lang === 'tr'; }}",
                                timeout=30000)
            track = chosen(a)
            check("the host never chose a subtitle: one in the page's language is found and comes up",
                  track["source"] == "aligned" and track["label"] == "Film.Another.Release", str(track))
            check("first the one for this very file is asked for, then the film's name, once for each language",
                  sorted(asked) == ["ru hash", "ru name", "tr hash", "tr name"] and asked.index("tr hash") < asked.index("tr name"), str(asked))

            b.wait_for_function(f"() => {{ const d = {DBG}; const t = d.tracks.find(x => x.id === d.primary); return t && t.lang === 'ru'; }}",
                                timeout=60000)
            track = chosen(b)
            check("the friend's language is nowhere: it is translated and comes up for them", track["source"] == "ai", str(track))
            check("nobody's subtitle changed the other's", chosen(a)["lang"] == "tr")

            a.evaluate("() => window.scrollTo(0, 0)")
            blur(a)
            a.keyboard.press("Space")
            a.wait_for_function(f"() => {DBG}.room.playing")
            seen, wrong = 0, []
            end = time.monotonic() + 25
            while time.monotonic() < end:
                for page, start in ((a, "Satır"), (b, "[de] Line")):
                    at = film_time(page)
                    line = expected(at)
                    if line is None:
                        continue
                    text = page.inner_text("#subPrimary") if page.is_visible("#subPrimary") else ""
                    if expected(film_time(page)) != line:
                        continue
                    seen += 1
                    if text.strip() != f"{start} {line}":
                        wrong.append(f"{at:.1f}: {text!r}, not {start} {line}")
                time.sleep(0.15)
            check("both read the right line at the right moment, though the found one was 6 s late", seen > 40 and not wrong,
                  f"{seen} looks; {wrong[:3]}")
            a.screenshot(path=str(shots / "found-by-itself.png"))

            before = len(asked)
            b.reload()
            b.click("#joinForm button[type=submit]")
            b.wait_for_function(f"() => {{ const d = {DBG}; const t = d.tracks.find(x => x.id === d.primary); return t && t.lang === 'ru'; }}",
                                timeout=15000)
            time.sleep(2)
            check("who comes back has it at once and nothing is searched for again", len(asked) == before, str(asked[before:]))

            a.click("#settingsBtn")
            a.wait_for_selector("#settingsOverlay", state="visible", timeout=10000)
            a.locator('#settingsForm fieldset[data-key="autoSubs"]').scroll_into_view_if_needed()
            check("Settings shows the choice", a.evaluate("() => document.querySelector('#settingsForm input[name=autoSubs]:checked').value") == "translate")
            a.screenshot(path=str(shots / "settings-auto-subs.png"))
            check("no errors in the browser console", not [e for e in errors if "503" not in e], "\n".join(errors[:5]))
            browser.close()
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
        fake_ai.shutdown()
        fake_os.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--headed", action="store_true", help="show the browser windows")
    args = parser.parse_args()
    if not shutil.which("ffmpeg"):
        print("ffmpeg is not on PATH")
        return 2
    run(args.headed)
    passed = sum(RESULTS)
    print(f"\n{passed}/{len(RESULTS)} passed")
    return 0 if RESULTS and passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
