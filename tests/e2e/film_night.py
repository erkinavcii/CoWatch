"""An evening with two viewers, in two browsers: a late join, the subtitles inside the file, a
reload, a cut connection, someone who leaves and comes back, the host leaving, everyone leaving;
then the page on small screens.

Setup and usage as for two_viewers.py; about two minutes. `E2E_SHOTS=<folder>` keeps pictures.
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

from two_viewers import DBG, KEY, RESULTS, blur, check, film_time, free_port, start_server

FILM_S = 240
PREFS = "cowatch.prefs.v1"
TR = "Işığı söndür, çöpü üşenmeden götür: ĞÜŞİÖÇ ğüşıöç"
RU = "Съешь ещё этих мягких булок, Ёжик"

# Every notice the page shows, and `__cwCut(true)`: the room's connection breaks and cannot be made
# again until `__cwCut(false)`. The film itself still comes, as on a link that hiccups.
HOOKS = """(() => {
  window.__toasts = [];
  new MutationObserver((list) => {
    for (const m of list) for (const n of m.addedNodes) {
      if (n.classList && n.classList.contains('toast')) window.__toasts.push(n.textContent);
    }
  }).observe(document, { childList: true, subtree: true });
  const Real = window.WebSocket;
  let cut = false;
  const open = new Set();
  function Fake (url) {
    if (cut) {
      const dead = { readyState: 3, send () {}, close () {} };
      setTimeout(() => dead.onclose && dead.onclose({ code: 1006 }), 50);
      return dead;
    }
    const ws = new Real(url);
    open.add(ws);
    return ws;
  }
  Object.assign(Fake, { CONNECTING: 0, OPEN: 1, CLOSING: 2, CLOSED: 3 });
  window.WebSocket = Fake;
  window.__cwCut = (value) => { cut = value; if (cut) for (const ws of open) ws.close(4000); open.clear(); };
})();"""


def srt(text: str, every: int = 4) -> str:
    """A line every four seconds, there for three: `text`, then the second it starts at."""
    def at(s: float) -> str:
        return f"00:{int(s) // 60:02d}:{int(s) % 60:02d},{int(s % 1 * 1000):03d}"
    return "\n".join(f"{i + 1}\n{at(s)} --> {at(s + 3)}\n{text} [{s}]\n"
                     for i, s in enumerate(range(0, FILM_S, every)))


def make_film(tmp: Path) -> Path:
    """The Turkish track with only the signs comes first in the file, as it often does."""
    tracks = [("signs", "tur", "TABELA"), ("full", "tur", TR), ("ru", "rus", RU)]
    for name, _, text in tracks:
        (tmp / f"{name}.srt").write_text(srt(text), encoding="utf-8")
    path = tmp / "Film Gecesi.mkv"
    subs = [arg for name, _, _ in tracks for arg in ("-i", str(tmp / f"{name}.srt"))]
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=24",
        "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=48000", *subs,
        "-map", "0:v", "-map", "1:a", "-map", "2", "-map", "3", "-map", "4",
        "-metadata:s:s:0", "language=tur", "-metadata:s:s:1", "language=tur", "-metadata:s:s:2", "language=rus",
        "-disposition:s:0", "forced", "-c:s", "srt",
        "-t", str(FILM_S), "-c:v", "libx264", "-preset", "ultrafast", "-g", "48", "-pix_fmt", "yuv420p",
        "-c:a", "aac", str(path),
    ], check=True)
    return path


def run(headed: bool) -> None:
    tmp = Path(tempfile.mkdtemp(prefix="cowatch-e2e-"))
    shots = Path(os.environ.get("E2E_SHOTS") or tmp / "shots")
    shots.mkdir(parents=True, exist_ok=True)
    film = make_film(tmp)
    port = free_port()
    server = start_server(port, tmp / "data")
    base = f"http://127.0.0.1:{port}"
    errors: list[str] = []

    def person(browser, name: str, prefs: dict, size=(1280, 800), **more):
        """A browser of their own: the cookies and the settings stay when the page is closed."""
        ctx = browser.new_context(viewport={"width": size[0], "height": size[1]}, locale="tr-TR", **more)
        ctx.add_init_script(HOOKS)
        ctx.add_init_script(f"if (!localStorage.getItem('{PREFS}')) localStorage.setItem('{PREFS}', "
                            f"JSON.stringify({json.dumps({'name': name, 'uiLang': 'tr', **prefs})}));")
        return ctx

    def enter(ctx, name: str):
        page = ctx.new_page()
        page.on("pageerror", lambda exc: errors.append(f"{name} pageerror: {exc}"))
        page.on("console", lambda msg: errors.append(f"{name} console: {msg.text}")
                if msg.type == "error" and "favicon" not in msg.text else None)
        page.goto(f"{base}/?k={KEY}")
        join(page)
        return page

    def join(page) -> None:
        page.click("#joinForm button[type=submit]")
        page.wait_for_function(f"() => {DBG}.members.some(m => m.id === {DBG}.clientId && m.color)")

    def playing_together(*pages) -> bool:
        for page in pages:
            page.wait_for_function("() => { const v = document.querySelector('#video'); return v.readyState >= 3 && !v.paused; }",
                                   timeout=20000)
        time.sleep(2)
        times = [film_time(page) for page in pages]
        return max(times) - min(times) < 0.4

    def heard(page) -> list[str]:
        return page.evaluate("() => window.__toasts")

    def label(page, slot: str) -> str:
        return page.evaluate(f"() => {{ const d = {DBG}; const t = d.tracks.find(x => x.id === d.{slot}); return t ? `${{t.lang}} ${{t.label}}` : ''; }}")

    def card(page) -> str:
        return page.evaluate("() => { const n = document.querySelector('#shareAsks [data-returned]'); return n ? n.textContent : ''; }")

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=not headed, args=["--autoplay-policy=no-user-gesture-required"])
            erkin_ctx = person(browser, "Erkin", {"primaryLang": "tr"})
            masha_ctx = person(browser, "Masha", {"primaryLang": "ru", "secondaryLang": "tr"}, (900, 760))
            a = enter(erkin_ctx, "Erkin")
            a.wait_for_selector("#pathForm:not([hidden])")
            a.fill("#pathInput", str(film))
            a.press("#pathInput", "Enter")
            a.wait_for_function(f"() => {DBG}.media && document.querySelector('#video').readyState >= 2", timeout=60000)
            a.wait_for_function(f"() => {DBG}.tracks.length === 3", timeout=20000)
            a.evaluate("() => window.scrollTo(0, 0)")
            blur(a)
            a.keyboard.press("Space")
            a.wait_for_function(f"() => {DBG}.room.playing")
            time.sleep(5)

            # ---- a late join, and the subtitles inside the file, each in their own language
            b = enter(masha_ctx, "Masha")
            check("a late joiner lands where the room is", playing_together(a, b), f"{film_time(a):.2f} vs {film_time(b):.2f}")
            check("the others hear who came", "Masha odaya katıldı" in heard(a) and not any("Masha" in x for x in heard(b)),
                  str(heard(a)))
            check("the full subtitle comes by itself, not the one with only the signs, though that is first in the file",
                  label(a, "primary") == "tr #2" and label(b, "primary") == "ru #3" and label(b, "secondary") == "tr #2",
                  f"{label(a, 'primary')} | {label(b, 'primary')} + {label(b, 'secondary')}")
            wrong, seen = [], 0
            for _ in range(24):  # every line is there from second 4n to 4n + 3
                for page, node, text in ((a, "#subPrimary", TR), (b, "#subPrimary", RU), (b, "#subSecondary", TR)):
                    at, shown = page.evaluate(f"(q) => {{ const n = document.querySelector(q); return [{DBG}.filmTime, n.hidden ? '' : n.textContent]; }}", node)
                    phase = at % 4
                    if min(phase, abs(phase - 3), 4 - phase) < 0.35:
                        continue  # just coming or going
                    want = f"{text} [{int(at // 4) * 4}]" if phase < 3 else ""
                    seen += 1
                    if shown != want:
                        wrong.append(f"{at:.2f}: {shown!r}")
                time.sleep(0.25)
            check("the lines are on time and whole, Turkish and Cyrillic letters included", seen > 30 and not wrong,
                  f"{seen} looks; {wrong[:3]}")
            b.screenshot(path=str(shots / "masha-two-subtitles.png"))
            a.screenshot(path=str(shots / "erkin-desktop.png"))

            # ---- a reload: the same subtitles, the same moment, and nobody is told
            signs = b.evaluate(f"() => {DBG}.tracks.find(t => t.forced).id")
            b.select_option("#secondarySel", signs)
            before = len(heard(a))
            b.reload()
            join(b)
            b.wait_for_function(f"() => {DBG}.secondary", timeout=10000)
            check("after a reload the subtitles chosen for this film are back",
                  label(b, "primary") == "ru #3" and "forced" in label(b, "secondary"),
                  f"{label(b, 'primary')} + {label(b, 'secondary')}")
            check("and so is the moment", playing_together(a, b), f"{film_time(a):.2f} vs {film_time(b):.2f}")
            time.sleep(6)
            check("a reload is no news for the others", len(heard(a)) == before and not card(a), str(heard(a)[before:]))

            # ---- the connection to the room breaks for a while; the film was in hand
            b.evaluate("() => window.__cwCut(true)")
            a.wait_for_function("() => window.__toasts.includes('Masha: bağlantısı koptu')", timeout=12000)
            time.sleep(6)
            b.evaluate("() => window.__cwCut(false)")
            a.wait_for_function("() => window.__toasts.includes('Masha geri geldi')", timeout=10000)
            check("the others hear that someone was cut off and is back", True)
            check("who had enough film in hand missed nothing: together, and no question", playing_together(a, b) and not card(a) and not card(b),
                  f"{film_time(a):.2f} vs {film_time(b):.2f}; {card(a)}")

            # ---- she closes the page and is back after 15 s: the film can go back to where she was
            left_at = film_time(b)
            b.close()
            a.wait_for_function("() => window.__toasts.includes('Masha odadan ayrıldı')", timeout=12000)
            time.sleep(8)
            b = enter(masha_ctx, "Masha")
            for page in (a, b):
                page.wait_for_selector("#shareAsks [data-returned]", timeout=10000)
            check("both are asked whether to go back to what she missed",
                  "Masha geri geldi" in card(a) and "Sen yokken" in card(b), f"{card(a)} | {card(b)}")
            a.screenshot(path=str(shots / "erkin-missed-card.png"))
            a.click("#shareAsks [data-returned] button.primary")
            a.wait_for_function(f"() => {DBG}.expected < {left_at + 6}", timeout=10000)
            for page in (a, b):
                page.wait_for_selector("#shareAsks [data-returned]", state="detached", timeout=5000)
            at = film_time(a)
            check("one press takes everyone back there, and the question goes on both pages",
                  left_at - 4 < at < left_at + 6 and playing_together(a, b), f"left at {left_at:.1f}, now {at:.1f}")

            # ---- the host leaves: the film goes on and the others can still steer it
            a.close()
            b.wait_for_function("() => window.__toasts.includes('Erkin odadan ayrıldı')", timeout=12000)
            blur(b)
            going = b.evaluate(f"() => {DBG}.room.playing")
            b.keyboard.press("Space")
            b.wait_for_function(f"() => !{DBG}.room.playing", timeout=5000)
            b.keyboard.press("Space")
            b.wait_for_function(f"() => {DBG}.room.playing", timeout=5000)
            check("without the host the film goes on, and pause and play still work", going)

            # ---- nobody is left: the film stops where the last one left it
            left_at = film_time(b)
            b.close()
            time.sleep(14)
            a = enter(erkin_ctx, "Erkin")
            a.wait_for_function("() => document.querySelector('#video').readyState >= 2", timeout=30000)
            time.sleep(1)
            room = a.evaluate(f"() => {DBG}.room")
            check("an empty room stops, and the film waits where the last one left it",
                  not room["playing"] and abs(film_time(a) - left_at) < 2, f"left at {left_at:.1f}; {room}")

            # ---- small screens: nothing runs off the side, the subtitles stay on the picture
            for name, size in (("small-phone", (360, 640)), ("phone", (390, 844)), ("phone-landscape", (844, 390)), ("tablet", (820, 1180))):
                ctx = person(browser, name, {"primaryLang": "ru", "secondaryLang": "tr"}, size, has_touch=True, is_mobile=True,
                             device_scale_factor=2)
                page = ctx.new_page()
                page.on("pageerror", lambda exc, n=name: errors.append(f"{n} pageerror: {exc}"))
                page.goto(f"{base}/?k={KEY}")
                page.screenshot(path=str(shots / f"{name}-join.png"))
                button = page.evaluate("() => { const r = document.querySelector('#joinForm button[type=submit]').getBoundingClientRect(); return [r.left, r.right, r.top, r.bottom, document.querySelector('#joinOverlay').scrollHeight]; }")
                join(page)
                page.wait_for_function("() => document.querySelector('#video').readyState >= 2", timeout=30000)
                time.sleep(1.2)
                fits = page.evaluate("""() => {
                  const box = (q) => { const r = document.querySelector(q).getBoundingClientRect(); return { l: r.left, r: r.right, t: r.top, b: r.bottom }; };
                  const stage = box('#stage'); const wide = [];
                  for (const n of document.querySelectorAll('body *')) {
                    const r = n.getBoundingClientRect();
                    if (r.width && r.right > innerWidth + 1 && getComputedStyle(n).position !== 'fixed' && !n.closest('[hidden]')) wide.push(n.id || n.className || n.tagName);
                  }
                  const subs = ['#subPrimary', '#subSecondary'].filter((q) => !document.querySelector(q).hidden).map(box);
                  return { scroll: document.documentElement.scrollWidth, inner: innerWidth, wide: wide.slice(0, 5), stage, subs,
                    inside: subs.every((s) => s.l >= stage.l - 1 && s.r <= stage.r + 1 && s.t >= stage.t - 1 && s.b <= stage.b + 1) };
                }""")
                check(f"{name} {size[0]}×{size[1]}: nothing runs off the side, the join button is in reach, the subtitles are on the picture",
                      fits["scroll"] <= fits["inner"] and button[0] >= 0 and button[1] <= size[0] and fits["inside"] and len(fits["subs"]) > 0,
                      f"{fits}; join button {button}")
                page.screenshot(path=str(shots / f"{name}.png"))
                page.screenshot(path=str(shots / f"{name}-full.png"), full_page=True)
                ctx.close()

            check("no errors in any window", not errors, " || ".join(errors))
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
