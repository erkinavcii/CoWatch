"""An evening with two viewers, in two browsers: a late join, the subtitles inside the file, a
reload, a cut connection, someone who leaves and comes back, the host leaving, everyone leaving;
then the page on small screens.

Setup and usage as for two_viewers.py; about two minutes. `E2E_SHOTS=<folder>` keeps pictures.
"""

from __future__ import annotations

import argparse
import array
import json
import math
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

from playwright.sync_api import sync_playwright

from two_viewers import DBG, KEY, RESULTS, blur, check, film_time, free_port, start_server

FILM_S = 300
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
  // `__noWaiting`: the browser's `waiting` events never reach the page.
  window.addEventListener('waiting', (e) => { if (window.__noWaiting) e.stopImmediatePropagation(); }, true);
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


def dialogue() -> list[tuple[float, float]]:
    """When someone speaks in the film: (start, end), never regular, as in a real one."""
    rnd, at, lines = random.Random(5), 2.0, []
    while at < FILM_S - 5:
        end = at + rnd.choice([1.5, 2.0, 2.5, 3.0])
        lines.append((round(at, 1), round(end, 1)))
        at = end + rnd.choice([0.8, 1.2, 1.7, 2.4, 3.5])
    return lines


LINES = dialogue()


def srt(text: str, late: float = 0.0) -> str:
    """A subtitle of the film: `text` and the line's number for each moment someone speaks."""
    def at(s: float) -> str:
        return f"00:{int(s) // 60:02d}:{int(s) % 60:02d},{round(s % 1 * 1000):03d}"
    return "\n".join(f"{i + 1}\n{at(s + late)} --> {at(e + late)}\n{text} [{i + 1}]\n" for i, (s, e) in enumerate(LINES))


def expected(text: str, at: float) -> str | None:
    """What a subtitle of the film shows at this moment; None close to a line's start or end."""
    if any(abs(at - edge) < 0.35 for line in LINES for edge in line):
        return None
    return next((f"{text} [{i + 1}]" for i, (s, e) in enumerate(LINES) if s <= at < e), "")


def make_sound(path: Path) -> None:
    """A tone in the voice band where someone speaks, a quiet hum elsewhere."""
    rate = 16000
    def block(loud: float) -> bytes:  # 0.1 s
        return array.array("h", (int(loud * math.sin(2 * math.pi * 800 * i / rate)) for i in range(rate // 10))).tobytes()
    quiet, speech = block(150), block(8000)
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(b"".join(speech if any(s <= i / 10 < e for s, e in LINES) else quiet for i in range(FILM_S * 10)))


def make_film(tmp: Path) -> Path:
    """The Turkish track with only the signs comes first in the file, as it often does."""
    tracks = [("signs", "tur", "TABELA"), ("full", "tur", TR), ("ru", "rus", RU)]
    for name, _, text in tracks:
        (tmp / f"{name}.srt").write_text(srt(text), encoding="utf-8")
    make_sound(tmp / "sound.wav")
    path = tmp / "Film Gecesi.mkv"
    subs = [arg for name, _, _ in tracks for arg in ("-i", str(tmp / f"{name}.srt"))]
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=24",
        "-i", str(tmp / "sound.wav"), *subs,
        "-map", "0:v", "-map", "1:a", "-map", "2", "-map", "3", "-map", "4",
        "-metadata:s:s:0", "language=tur", "-metadata:s:s:1", "language=tur", "-metadata:s:s:2", "language=rus",
        "-disposition:s:0", "forced", "-c:s", "srt",
        "-t", str(FILM_S), "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30", "-g", "48", "-pix_fmt", "yuv420p",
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
            for _ in range(24):
                for page, node, text in ((a, "#subPrimary", TR), (b, "#subPrimary", RU), (b, "#subSecondary", TR)):
                    at, shown = page.evaluate(f"(q) => {{ const n = document.querySelector(q); return [{DBG}.filmTime, n.hidden ? '' : n.textContent]; }}", node)
                    want = expected(text, at)
                    if want is None:
                        continue  # just coming or going
                    seen += 1
                    if shown != want:
                        wrong.append(f"{at:.2f}: {shown!r}")
                time.sleep(0.25)
            check("the lines are on time and whole, Turkish and Cyrillic letters included", seen > 30 and not wrong,
                  f"{seen} looks; {wrong[:3]}")
            b.screenshot(path=str(shots / "masha-two-subtitles.png"))
            a.screenshot(path=str(shots / "erkin-desktop.png"))

            # ---- a subtitle of another release, 7 s late, and none in its language that fits: aligned
            # to the film's own sound
            late = tmp / "başka sürüm.srt"
            late.write_text(srt("ANDERE FASSUNG", late=7.0), encoding="utf-8")
            a.evaluate("() => { document.querySelector('.add-subs').open = true; }")
            a.set_input_files("#subFile", str(late))
            a.fill("#subLang", "de")
            a.evaluate("() => document.querySelector('#uploadForm button').click()")
            a.wait_for_function(f"() => {DBG}.tracks.some(t => t.lang === 'de')", timeout=10000)
            de = a.evaluate(f"() => {DBG}.tracks.find(t => t.lang === 'de').id")
            a.select_option("#primarySel", de)
            a.evaluate("""() => { const li = [...document.querySelectorAll('#trackList li')].find((n) => n.textContent.includes('başka sürüm'));
              li.querySelector('.align-btn').click(); }""")
            a.select_option(".align-ref", "sound")
            with a.expect_response(lambda r: "/api/subtitles/" in r.url and r.url.endswith(".json"), timeout=60000):
                a.evaluate("() => document.querySelector('.align-go').click()")
            a.wait_for_function(f"() => {DBG}.tracks.some(t => t.source === 'aligned' && t.id === {DBG}.primary)", timeout=60000)
            time.sleep(0.3)  # its lines have just arrived
            wrong, seen = [], 0
            for _ in range(24):
                at, shown = a.evaluate(f"() => {{ const n = document.querySelector('#subPrimary'); return [{DBG}.filmTime, n.hidden ? '' : n.textContent]; }}")
                want = expected("ANDERE FASSUNG", at)
                if want is not None:
                    seen += 1
                    if shown != want:
                        wrong.append(f"{at:.2f}: {shown!r}, not {want!r}")
                time.sleep(0.25)
            check("a subtitle of another release is put in place by the film's sound", seen > 5 and not wrong,
                  f"{seen} looks; {wrong[:3]}; {heard(a)[-2:]}")
            a.select_option("#primarySel", a.evaluate(f"() => {DBG}.tracks.find(t => t.label === '#2').id"))
            a.evaluate("() => window.scrollTo(0, 0)")
            blur(a)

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

            # ---- out of film without a `waiting` event (it came while the room stood still): the room
            # still waits, so that nobody is left behind, and goes on when the film is there again
            missing = []
            b.evaluate("() => { window.__noWaiting = true; }")
            b.route("**/hls/**/seg_*", lambda route: (missing.append(1), route.abort()))
            errors_before = len(errors)
            a.evaluate("() => { const bar = document.querySelector('#seekBar'); bar.value = '190'; bar.dispatchEvent(new Event('input')); bar.dispatchEvent(new Event('change')); }")
            a.wait_for_function(f"() => {DBG}.expected > 185", timeout=5000)
            me = b.evaluate(f"() => {DBG}.clientId")
            a.wait_for_function(f"(id) => {DBG}.room.waiting.includes(id)", arg=me, timeout=10000)
            check("a player that ran dry unnoticed says so by itself: the room waits for it", len(missing) > 0)
            b.unroute("**/hls/**/seg_*")
            b.evaluate("() => { window.__noWaiting = false; }")
            a.wait_for_function(f"() => !{DBG}.room.waiting.length", timeout=30000)
            check("and goes on together when its film is there", playing_together(a, b), f"{film_time(a):.2f} vs {film_time(b):.2f}")
            errors[errors_before:] = [e for e in errors[errors_before:] if "Failed to load resource" not in e]
            a.evaluate("() => { const bar = document.querySelector('#seekBar'); bar.value = '60'; bar.dispatchEvent(new Event('input')); bar.dispatchEvent(new Event('change')); }")
            playing_together(a, b)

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

            # ---- small screens: the join button is there at once, nothing runs off the side, the
            # subtitles stay on the picture. Friends come through Tailscale; the last one is the
            # host with a narrow window on this computer (the share card is only theirs).
            friend = {"has_touch": True, "is_mobile": True, "device_scale_factor": 2,
                      "extra_http_headers": {"Tailscale-User-Login": "friend@example.com"}}
            for name, size, more in (("small-phone", (360, 560), friend), ("phone", (390, 844), friend),
                                     ("phone-landscape", (844, 340), friend), ("tablet", (820, 1180), friend),
                                     ("narrow-host", (420, 700), {})):
                ctx = person(browser, name, {"primaryLang": "ru", "secondaryLang": "tr"}, size, **more)
                page = ctx.new_page()
                page.on("pageerror", lambda exc, n=name: errors.append(f"{n} pageerror: {exc}"))
                page.goto(f"{base}/?k={KEY}")
                page.screenshot(path=str(shots / f"{name}-join.png"))
                door = page.evaluate("""() => {
                  const over = document.querySelector('#joinOverlay');
                  const r = document.querySelector('#joinForm button[type=submit]').getBoundingClientRect();
                  over.scrollTop = 0;
                  const top = document.querySelector('.join-card h1').getBoundingClientRect().top;
                  return { left: r.left, right: r.right, bottom: r.bottom, title: top, w: innerWidth, h: innerHeight };
                }""")
                check(f"{name} {size[0]}×{size[1]}: the join button is there without scrolling, and so is the top of the card",
                      door["w"] == size[0] and door["left"] >= 0 and door["right"] <= size[0] and door["bottom"] <= size[1] and door["title"] >= 0,
                      str(door))
                join(page)
                page.wait_for_function("() => document.querySelector('#video').readyState >= 2", timeout=30000)
                page.wait_for_selector("#subPrimary:not([hidden])", timeout=5000)
                time.sleep(1.2)
                fits = page.evaluate("""(width) => {
                  const box = (q) => { const r = document.querySelector(q).getBoundingClientRect(); return { l: r.left, r: r.right, t: r.top, b: r.bottom }; };
                  const seen = (n) => { // not cut off by a box of its own that scrolls or hides
                    for (let p = n.parentElement; p && p !== document.body; p = p.parentElement) {
                      if (getComputedStyle(p).overflowX !== 'visible' || getComputedStyle(p).position === 'fixed') return false;
                    }
                    return true;
                  };
                  const wide = [...document.querySelectorAll('body *')].filter((n) => {
                    const r = n.getBoundingClientRect();
                    return r.width && r.right > width + 1 && getComputedStyle(n).position !== 'fixed' && seen(n);
                  }).map((n) => `${n.tagName}#${n.id}.${n.className} ${Math.round(n.getBoundingClientRect().right)}`);
                  const stage = box('#stage');
                  const subs = ['#subPrimary', '#subSecondary'].map(box);
                  return { scroll: document.documentElement.scrollWidth, wide: wide.slice(0, 12), stage, subs,
                    inside: subs.every((s) => s.r > s.l && s.l >= stage.l - 1 && s.r <= stage.r + 1 && s.t >= stage.t - 1 && s.b <= stage.b + 1) };
                }""", size[0])
                check(f"{name}: nothing runs off the side, both subtitles are on the picture",
                      fits["scroll"] <= size[0] and not fits["wide"] and fits["inside"], str(fits))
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
