"""Aligning a subtitle to the film's own sound (server/speech.py, align.align_to_sound)."""
import array
import asyncio
import math
import random
import shutil
import wave
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from server import align, main, speech
from server.align import AlignError
from server.config import get_settings
from server.subtitles import SubtitleStore

KEY = "test-key"


def dialogue(seed: int, minutes: float) -> list[tuple[float, float]]:
    rnd, at, lines = random.Random(seed), 5.0, []
    while at < minutes * 60 - 10:
        length = rnd.uniform(0.7, 4)
        lines.append((at, at + length))
        at += length + rnd.choice([0.2, 0.5, 1, 2, 4, 9])
    return lines


def loudness(lines, minutes: float, seed: int) -> list[float]:
    """What ffmpeg would measure: words well above the background two times in three, music and
    bangs above it now and then, and a background that changes from scene to scene."""
    rnd = random.Random(seed)
    levels = [-60 + 12 * ((i // 1200) % 3) + rnd.gauss(0, 3) + (14 if rnd.random() < 0.12 else 0)
              for i in range(int(minutes * 60 / speech.STEP_S))]
    for start, end in lines:
        for i in range(int(start / speech.STEP_S), int(end / speech.STEP_S)):
            if rnd.random() < 0.66:
                levels[i] += 15
    return levels


def subtitle(lines, seed: int, moved):
    """Lines as a subtitle has them: a little early or late, on the screen after the words, some missing."""
    rnd = random.Random(seed)
    return sorted((moved(s + rnd.gauss(0, 0.1)), moved(e + rnd.uniform(0.1, 1)), "x")
                  for s, e in lines if rnd.random() > 0.08)


@pytest.mark.parametrize("name,moved", [
    ("late", lambda t: t - 3.4), ("far", lambda t: t + 80), ("25 fps", lambda t: t * 23.976 / 25 + 5)])
def test_a_subtitle_lands_on_the_speech(name, moved):
    lines = dialogue(1, 30)
    sound = speech.loud_spans(loudness(lines, 30, 2))
    result = align.align_to_sound(sound, subtitle(lines, 3, moved))
    for start, _ in lines[10::40]:
        t = moved(start)
        assert abs(result.segment_for(t).map(t) - start) < 0.2, name
    assert result.summary()["segments"] == 1 and result.score > 0.5


def test_a_cut_scene_gives_two_parts():
    lines = dialogue(4, 40)
    result = align.align_to_sound(speech.loud_spans(loudness(lines, 40, 5)),
                                  subtitle(lines, 6, lambda t: t - 2 if t < 1200 else t - 30))
    assert len(result.segments) == 2
    assert abs(result.segments[0].offset - 2) < 0.2 and abs(result.segments[1].offset - 30) < 0.2


def test_the_wrong_film_and_a_few_lines_are_refused():
    sound = speech.loud_spans(loudness(dialogue(7, 30), 30, 8))
    for seed in (9, 10, 11):
        with pytest.raises(AlignError) as info:
            align.align_to_sound(sound, subtitle(dialogue(seed, 30), seed, lambda t: t))
        assert info.value.code == "align_unsure_sound"
    with pytest.raises(AlignError) as info:
        align.align_to_sound(sound, subtitle(dialogue(7, 1.5), 1, lambda t: t))
    assert info.value.code == "align_few_lines"


def test_levels_are_read_with_silence_and_holes():
    text = "".join(f"frame:{i} pts:{i} pts_time:{t}\nlavfi.astats.Overall.RMS_level={v}\n"
                   for i, (t, v) in enumerate([("0.5", "-20.5"), ("0.55", "-inf"), ("0.6", "nan"), ("0.8", "-30")]))
    first, levels = speech.parse_levels(text)
    assert first == 0.5
    assert levels == [-20.5, speech.SILENCE_DB, speech.SILENCE_DB, speech.SILENCE_DB, speech.SILENCE_DB,
                      speech.SILENCE_DB, -30.0]
    assert speech.parse_levels("nonsense") == (0.0, []) and speech.loud_spans([]) == []


def test_the_dialogue_channel_of_a_surround_track():
    cfg = SimpleNamespace(ffmpeg="ffmpeg")
    assert "0.8*FC" in " ".join(speech.command(cfg, "f.mkv", {"index": 2, "channels": 6, "channel_layout": "5.1(side)"}))
    stereo = speech.command(cfg, "f.mkv", {"index": 1, "channels": 2})
    assert "FC" not in " ".join(stereo) and "0:1" in stereo


@pytest.fixture
def film(tmp_path):
    """A sound track of tones in the voice band where someone "speaks", ten minutes over a quiet hum."""
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg is not installed")
    lines, rate = dialogue(12, 10), 8000
    block = round(rate * speech.STEP_S)

    def tone(loud: float) -> bytes:
        return array.array("h", (int(loud * math.sin(2 * math.pi * 800 * i / rate)) for i in range(block))).tobytes()

    blocks = [tone(150)] * round(600 / speech.STEP_S)
    for start, end in lines:
        for i in range(round(start / speech.STEP_S), round(end / speech.STEP_S)):
            blocks[i] = tone(9000) if i % 7 else blocks[i]
    path = tmp_path / "film.wav"
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(b"".join(blocks))
    return path, lines


def test_the_room_aligns_to_the_sound(film, tmp_path, monkeypatch):
    path, lines = film
    monkeypatch.setattr(main, "cfg", get_settings())
    monkeypatch.setattr(main.ctl, "store", SubtitleStore(tmp_path / "subs"))
    monkeypatch.setattr(main.ctl, "sound", ((), []))
    monkeypatch.setattr(main.ctl, "aligning", None)
    source = SimpleNamespace(kind="file", url=str(path), media_key="k", title="Film", info_hash="h", file_index=0)
    session = SimpleNamespace(source=source, stream=None, audio={"index": 0, "channels": 1}, stop=lambda: None)
    monkeypatch.setattr(main.ctl, "session", session)
    late = main.ctl.store.add("k", "tr", "başka sürüm", "upload", subtitle(lines, 1, lambda t: t + 7.5))
    url = f"/api/subtitles/{late['id']}/align"
    host = {"cookie": f"cw_key={KEY}; cw_viewer=h"}
    friend = {"cookie": f"cw_key={KEY}; cw_viewer=f", "x-forwarded-for": "100.64.0.7"}
    with TestClient(main.app, base_url="http://localhost:8000", client=("127.0.0.1", 5)) as client:
        def ask(headers=host):
            return client.post(url, json={"reference": "sound"}, headers=headers)

        assert client.get("/api/status", headers=host).json()["canAlignSound"] is True
        assert client.get("/api/status", headers=friend).json()["canAlignSound"] is False
        assert ask(friend).json()["detail"] == "align_trusted_only"

        async def not_here(_session):
            return False

        source.kind = "url"  # someone else's server: not the whole film once more
        assert ask().json()["detail"] == "align_no_sound"
        source.kind = "torrent"
        monkeypatch.setattr(main.ctl, "_torrent_complete", not_here)
        assert ask().json()["detail"] == "align_not_ready"
        source.kind = "file"

        made = ask().json()
        assert made["cached"] is False and abs(made["alignment"]["shift"] + 7.5) < 0.2
        track = main.ctl.store.find("k", source="aligned")
        assert track["reference"] == "sound" and track["fromTrack"] == late["id"] and track["lang"] == "tr"
        assert ask().json() == {"track": made["track"], "cached": True, "alignment": made["alignment"]}

        # The film is listened to once: another subtitle of it needs no ffmpeg.
        async def never(*_args):
            raise AssertionError("listened again")

        monkeypatch.setattr(speech, "listen", never)
        other = main.ctl.store.add("k", "ru", "другая", "upload", subtitle(lines, 2, lambda t: t - 1.5))
        res = client.post(f"/api/subtitles/{other['id']}/align", json={"reference": "sound"}, headers=host)
        assert abs(res.json()["alignment"]["shift"] - 1.5) < 0.2


def test_listening_stops_when_the_film_is_closed(film):
    path, _ = film
    with pytest.raises(AlignError) as info:
        asyncio.run(speech.listen(get_settings(), str(path), {"index": 0, "channels": 1}, lambda: False))
    assert info.value.code == "no_media"
