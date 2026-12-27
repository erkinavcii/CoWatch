"""Browser test: the two choices that are off until the host turns them on in Settings. The film
waits for a viewer whose connection was cut and goes on by itself when they are back (or when
someone presses play); at the end of an episode the next one opens and starts by itself after a
countdown that anyone may stop. Three short episodes in one folder, a host and a friend.

    python tests/e2e/room_options.py [--headed]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from film_night import HOOKS  # noqa: E402
from two_viewers import DBG, KEY, RESULTS, blur, check, film_time, free_port, start_server  # noqa: E402

LENGTH = 90  # s: too short for a resume point, so every episode starts at its beginning


def make_episodes(folder: Path) -> list[Path]:
    paths = []
    for number, (source, tone) in enumerate((("testsrc2", 330), ("smptebars", 440), ("testsrc", 550)), 1):
        path = folder / f"Show.S01E0{number}.720p.mkv"
        subprocess.run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"{source}=size=320x180:rate=10",
            "-f", "lavfi", "-i", f"sine=frequency={tone}:sample_rate=48000",
            "-t", str(LENGTH), "-c:v", "libx264", "-preset", "ultrafast", "-g", "20", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "48k", str(path),
        ], check=True)
        paths.append(path)
    return paths


def seek(page, target: float) -> None:
    page.evaluate(f"""() => {{ const s = document.querySelector('#seekBar'); s.max = '{LENGTH}'; s.value = '{target}';
      s.dispatchEvent(new Event('change')); }}""")


def run(headed: bool) -> None:
    tmp = Path(tempfile.mkdtemp(prefix="cowatch-e2e-options-"))
    shots = Path(os.environ.get("E2E_SHOTS") or tmp / "shots")
    shots.mkdir(parents=True, exist_ok=True)
    films = tmp / "films"
    films.mkdir()
    first = make_episodes(films)[0]
    data = tmp / "data"
    data.mkdir()
    # What Settings → Save writes.
    (data / "settings.json").write_text(json.dumps({"dropWait": "wait", "nextEpisode": "auto"}), encoding="utf-8")
    port = free_port()
    server = start_server(port, data, {"HELPER_PORT": str(free_port())})
    errors: list[str] = []
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=not headed, args=["--autoplay-policy=no-user-gesture-required"])
            pages = []
            for name, headers in (("Erkin", None), ("Masha", {"Tailscale-User-Login": "friend@example.com"})):
                ctx = browser.new_context(viewport={"width": 1280, "height": 860}, locale="tr-TR", extra_http_headers=headers)
                ctx.add_init_script(HOOKS)
                page = ctx.new_page()
                page.on("pageerror", lambda exc, n=name: errors.append(f"{n} pageerror: {exc}"))
                # 503: Settings asks for the torrents' size, and this test runs no torrent helper.
                page.on("console", lambda msg, n=name: errors.append(f"{n} console: {msg.text}")
                        if msg.type == "error" and "favicon" not in msg.text and "503" not in msg.text else None)
                page.goto(f"http://127.0.0.1:{port}/?k={KEY}")
                page.fill("#nameInput", name)
                page.click("#joinForm button[type=submit]")
                pages.append(page)
            a, b = pages

            def loaded(episode: str) -> None:
                for page in pages:
                    page.wait_for_function(f"""() => {{ const v = document.querySelector('#video'); const m = {DBG}.media;
                      return m && m.title.includes('{episode}') && v.readyState >= 2; }}""", timeout=60000)

            def together() -> bool:
                for page in pages:
                    page.wait_for_function("() => { const v = document.querySelector('#video'); return v.readyState >= 3 && !v.paused; }",
                                           timeout=20000)
                time.sleep(2)
                return abs(film_time(a) - film_time(b)) < 0.5

            def center(page) -> str:
                return page.evaluate("() => { const n = document.querySelector('#centerMsg'); return n.hidden ? '' : n.textContent; }")

            def playing(value: bool, timeout: int = 15000) -> None:
                a.wait_for_function(f"(value) => {DBG}.room.playing === value", arg=value, timeout=timeout)

            # ---- the choices as Settings shows them
            a.click("#settingsBtn")
            a.wait_for_selector("#settingsOverlay", state="visible", timeout=10000)
            chosen = a.evaluate("""() => ['dropWait', 'nextEpisode', 'bufferWait'].map((name) =>
              document.querySelector(`#settingsForm input[name=${name}]:checked`).value)""")
            check("Settings shows both choices as they were saved", chosen == ["wait", "auto", "wait"], str(chosen))
            a.locator('#settingsForm fieldset[data-key="nextEpisode"]').scroll_into_view_if_needed()
            a.screenshot(path=str(shots / "settings.png"))
            a.click("#settingsClose")

            a.wait_for_selector("#pathForm:not([hidden])")
            a.fill("#pathInput", str(first))
            a.press("#pathInput", "Enter")
            loaded("S01E01")
            a.evaluate("() => window.scrollTo(0, 0)")
            blur(a)
            a.keyboard.press("Space")
            playing(True)
            check("both watch the first episode", together())

            # ---- the friend's connection is cut: the film stands still where they were, and goes on by itself
            cut_at = film_time(a)
            b.evaluate("() => window.__cwCut(true)")
            playing(False)
            stood = film_time(a)
            text = center(a)
            check("the film waits for whoever was cut off, and says for whom",
                  "Masha bekleniyor" in text and abs(a.evaluate(f"() => {DBG}.room.position") - cut_at) < 2,
                  f"cut at {cut_at:.1f}, waits at {stood:.1f}: {text!r}")
            a.screenshot(path=str(shots / "waiting-for-the-lost.png"))
            time.sleep(4)
            check("it stays there meanwhile", abs(film_time(a) - cut_at) < 2, f"{film_time(a):.1f}")
            b.evaluate("() => window.__cwCut(false)")
            playing(True)
            check("back again: it goes on by itself, together, with no question",
                  together() and center(a) == "" and a.query_selector("#shareAsks [data-returned]") is None,
                  f"{film_time(a):.2f} vs {film_time(b):.2f} {center(a)!r}")
            check("and the others hear it", "Masha geri geldi" in a.evaluate("() => window.__toasts"))

            # ---- cut off once more: play goes on without them
            b.evaluate("() => window.__cwCut(true)")
            playing(False)
            a.keyboard.press("Space")
            playing(True)
            time.sleep(3)
            check("whoever does not want to wait presses play", a.evaluate(f"() => {DBG}.room.playing") and center(a) == "", center(a))
            b.evaluate("() => window.__cwCut(false)")
            b.wait_for_function(f"() => {DBG}.connected !== false && {DBG}.room.playing", timeout=15000)
            together()

            # ---- the end of the episode: a countdown for both, and either may stop it
            seek(a, LENGTH - 6)
            for page in pages:
                page.wait_for_selector("#shareAsks [data-soon]", timeout=20000)
            cards = [page.inner_text("#shareAsks [data-soon]") for page in pages]
            buttons = [page.locator("#shareAsks [data-soon] button").count() for page in pages]
            check("at the end both see the countdown to the next episode; only the host may open it at once",
                  all("sn sonra başlıyor: S01E02" in card for card in cards) and buttons == [2, 1], f"{cards} {buttons}")
            a.screenshot(path=str(shots / "countdown.png"))
            b.click("#shareAsks [data-soon] button")
            for page in pages:
                page.wait_for_selector("#shareAsks [data-soon]", state="detached", timeout=5000)
            time.sleep(11)
            check("the friend stopped it: the film stays", all("S01E01" in p.evaluate(f"() => {DBG}.media.title") for p in pages))

            # ---- opened by hand it starts by itself, too; and at its end the last one does with no press at all
            a.click("#shareAsks [data-next] button.primary")
            loaded("S01E02")
            playing(True)
            check("opened from the card, the next episode starts by itself", together() and film_time(a) < 12, f"{film_time(a):.1f}")
            seek(a, LENGTH - 6)
            b.wait_for_selector("#shareAsks [data-soon]", timeout=20000)
            loaded("S01E03")
            playing(True)
            check("nobody pressed anything: the next one opened and plays for both, from its beginning",
                  together() and film_time(b) < 12, f"{film_time(a):.2f} vs {film_time(b):.2f}")
            check("the countdown is gone", all(p.query_selector("#shareAsks [data-soon]") is None for p in pages))
            seek(a, LENGTH - 4)
            playing(False, 20000)
            time.sleep(3)
            check("after the last episode nothing opens", a.query_selector("#shareAsks [data-soon]") is None
                  and "S01E03" in a.evaluate(f"() => {DBG}.media.title"))

            check("no errors in the browser console", not errors, "\n".join(errors[:5]))
            browser.close()
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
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
