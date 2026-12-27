"""Missing subtitles found by themselves, one source after the other (server/autosubs.py)."""
import asyncio
import dataclasses
import json
import random

import pytest

from server import main
from server.addons import AddonError
from server.media import MediaSession, MediaSource, ProbeInfo
from server.subtitles import OpenSubtitlesError, SubtitleStore


def dialogue(seed: int, n: int = 400) -> list[tuple[float, float, str]]:
    rng, at, out = random.Random(seed), 20.0, []
    for i in range(n):
        at += rng.choice((0.3, 0.8, 1.5, 4.0, 12.0)) * rng.uniform(0.7, 1.4)
        end = at + rng.uniform(0.9, 4.0)
        out.append((round(at, 3), round(end, 3), f"line {i}"))
        at = end
    return out


def shifted(cues, by):
    return [(a + by, b + by, text) for a, b, text in cues]


def srt(cues) -> bytes:
    def at(s):
        ms = round(s * 1000)
        return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"
    return "\n\n".join(f"{i}\n{at(a)} --> {at(b)}\n{text}" for i, (a, b, text) in enumerate(cues, 1)).encode()


FILM, OTHER = dialogue(1), dialogue(2)


class Page:
    def __init__(self):
        self.got = []

    async def send_json(self, msg):
        self.got.append(json.loads(json.dumps(msg)))

    def heard(self):
        return [(m["key"], m["params"]) for m in self.got if m["type"] == "status" and m["key"].startswith("auto_subs")]


class FakeOS:
    """results: how it was searched for ("moviehash", "imdb_id", "query") and language -> cues, or an error."""
    enabled = True

    def __init__(self, **results):
        self.results, self.files, self.searches, self.downloads = results, {}, [], 0

    async def search(self, langs, **how):
        kind, = how
        self.searches.append((kind, langs[0]))
        found = self.results.get(kind, {})
        if isinstance(found, Exception):
            raise found
        if langs[0] not in found:
            return []
        file_id = len(self.files) + 1
        self.files[file_id] = found[langs[0]]
        return [{"attributes": {"language": langs[0], "files": [{"file_id": file_id}], "release": f"{kind} {langs[0]}",
                                "moviehash_match": kind == "moviehash"}}]

    async def download(self, file_id):
        self.downloads += 1
        if isinstance(self.files[file_id], Exception):
            raise self.files[file_id]
        return srt(self.files[file_id]), {"remaining": 9}


@pytest.fixture
def room(tmp_path, monkeypatch):
    """room(os=..., addons=...) -> the Controller with a film open, and `join`, `search`."""
    def make(os=None, addons=(), kind="file", spoken="eng", inside=()):
        ctl = main.Controller()
        ctl.store = SubtitleStore(tmp_path / f"subs{random.random()}")
        ctl.os = os or type("Off", (), {"enabled": False})()
        offers = {f"r{i}": item for i, item in enumerate(addons)}

        class Addons:
            asked = 0

            async def subtitles(self, *_args):
                self.asked += 1
                return [{"ref": ref, "lang": lang, "addon": "A", "label": f"A {ref}", "key": ref} for ref, (lang, _) in offers.items()]

            def lookup(self, ref):
                return {"kind": "subtitle", "url": f"https://a.example/{ref}", "lang": offers[ref][0], "addon": "A", "label": f"A {ref}"}

            async def download(self, url, _limit):
                cues = offers[url.rsplit("/", 1)[1]][1]
                if isinstance(cues, Exception):
                    raise cues
                return srt(cues)
        ctl.addons = Addons()
        info = ProbeInfo(duration=3000, size=1, start_time=0, format_name="matroska", bitrate_kbps=2000,
                         video={"codec_name": "h264", "index": 0}, subtitles=list(inside),
                         audio=[{"index": 1, "codec_name": "aac", "channels": 2, "tags": {"language": spoken}}])

        def film(key="film1"):
            source = MediaSource(kind=kind, url="x", title="The.Film.2019.1080p.mkv", size=1, media_key=key, moviehash="h" * 16,
                                 content_type="movie", content_id="tt0012349")
            ctl.session = MediaSession(main.cfg, source, info)
        film()

        async def join(name, *langs, guessed=False):
            page = Page()
            client = ctl.room.add(page, name)
            client.joined, client.langs, client.langs_guessed = True, list(langs), guessed
            return page

        async def search(mode="find", opened=False):
            ctl.autosubs.soon(mode, opened)
            await asyncio.wait_for(ctl.autosubs.task, 20)
            await asyncio.gather(*ctl._relays)
            return [(t["lang"], t["source"], t["label"]) for t in ctl.store.list(ctl.session.source.media_key)]
        return ctl, join, search, film
    return make


def run(coroutine):
    return asyncio.run(coroutine)


def test_the_one_for_this_very_file_ends_the_search(room):
    async def go():
        os = FakeOS(moviehash={"tr": FILM}, query={"tr": OTHER})
        ctl, join, search, _ = room(os, addons=[("tr", OTHER)])
        erkin, masha = await join("erkin", "tr"), await join("masha", "en")
        os.results["moviehash"]["en"] = FILM
        assert await search() == [("tr", "opensubtitles", "moviehash tr"), ("en", "opensubtitles", "moviehash en")]
        assert os.searches == [("moviehash", "tr"), ("moviehash", "en")] and ctl.addons.asked == 0
        (key, params), = erkin.heard()  # each hears of their own language only
        assert key == "auto_subs_found" and params["lang"] == "tr" and not params["unsure"]
        assert [p["lang"] for _, p in masha.heard()] == ["en"]
        assert [m for m in erkin.got if m["type"] == "subtitles"]
        await search()  # nothing is asked for twice
        assert len(os.searches) == 2 and os.downloads == 2
    run(go())


def test_one_that_is_shifted_is_put_in_place_and_one_for_another_film_is_skipped(room):
    async def go():
        os = FakeOS(imdb_id={"tr": OTHER}, query={"tr": shifted(FILM, 7.5)})
        ctl, join, search, _ = room(os)
        ctl.store.add("film1", "ru", "in the file", "embedded", FILM, extra={"hashMatch": True})
        await join("erkin", "tr")
        tracks = await search()
        assert tracks == [("ru", "embedded", "in the file"), ("tr", "opensubtitles", "query tr"), ("tr", "aligned", "query tr")]
        aligned = ctl.store.find("film1", source="aligned")
        cues = ctl.store.cues("film1", aligned["id"])
        assert max(abs(a[0] - b[0]) for a, b in zip(cues, FILM)) < 0.1
        assert os.searches == [("moviehash", "tr"), ("imdb_id", "tr"), ("query", "tr")]
    run(go())


def test_one_that_fits_already_stays_as_it_is(room):
    async def go():
        ctl, join, search, _ = room(FakeOS(query={"tr": shifted(FILM, 0.05)}))
        ctl.store.add("film1", "ru", "in the file", "embedded", FILM, extra={"hashMatch": True})
        await join("erkin", "tr")
        assert [t[1] for t in await search()] == ["embedded", "opensubtitles"]
    run(go())


def test_the_add_ons_are_next_and_when_nothing_fits_the_first_one_stays(room):
    async def go():
        ctl, join, search, _ = room(FakeOS(), addons=[("en", FILM), ("tr", AddonError("gone", "addon_unreachable")), ("tr", OTHER), ("tr", FILM)])
        ctl.store.add("film1", "ru", "in the file", "embedded", FILM, extra={"hashMatch": True})
        await join("erkin", "tr")
        assert (await search())[1:] == [("tr", "addon", "A r3")]

        ctl, join, search, _ = room(FakeOS(query={"tr": OTHER}), addons=[("tr", dialogue(3))])
        ctl.store.add("film1", "ru", "in the file", "embedded", FILM, extra={"hashMatch": True})
        page = await join("erkin", "tr")
        assert (await search())[1:] == [("tr", "opensubtitles", "query tr")]
        assert page.heard()[-1][1]["unsure"] is True
    run(go())


def test_what_was_tried_is_said_when_there_is_none(room):
    async def go():
        os = FakeOS(moviehash={"tr": OpenSubtitlesError("quota", "os_quota")}, query={"tr": FILM})
        _, join, search, _ = room(os)
        page = await join("erkin", "tr")
        assert await search() == []
        assert page.heard() == [("auto_subs_none", {"lang": "tr", "tried": ["os_quota", "addons"]})]
        assert os.searches == [("moviehash", "tr")]  # the next ones would end the same way

        ctl, join, search, _ = room(None)
        ctl.session.source.content_id = None
        page = await join("erkin", "tr")
        await search()
        assert page.heard() == [("auto_subs_none", {"lang": "tr", "tried": []})]

        inside = [{"index": 3, "tags": {"language": "tur"}, "disposition": {}}]
        _, join, search, _ = room(FakeOS(), kind="torrent", inside=inside)
        page = await join("erkin", "tr")
        await search("translate")
        assert page.heard() == [("auto_subs_inside", {"lang": "tr"})]
    run(go())


def test_whose_languages_are_looked_for(room):
    async def go():
        os = FakeOS()
        ctl, join, search, _ = room(os, spoken="eng")
        await join("guest", "en", guessed=True)  # the film speaks it: a guess is not enough
        await join("new", "de", guessed=True)
        await join("masha", "ru", "tr")
        await join("erkin", "tr")
        assert ctl.autosubs.wanted() == ["tr", "ru", "de"]
        await search()
        assert [lang for how, lang in os.searches if how == "query"] == ["tr", "ru", "de"]
        # A forced track has only the signs: it does not count as having the language.
        ctl, join, search, _ = room(FakeOS(moviehash={"tr": FILM}))
        ctl.store.add("film1", "tr", "signs", "embedded", FILM[:9], extra={"hashMatch": True, "forced": True})
        await join("erkin", "tr")
        assert [t[2] for t in await search()] == ["signs", "moviehash tr"]
        # A page cannot ask for more than it can show, nor for things that are no languages.
        client = next(iter(ctl.room.clients.values()))
        ctl._set_langs(client, {"langs": ["tr", "tr", "../x", 5, "ru", "de"], "langsGuessed": "yes"})
        assert client.langs == ["tr", "ru"] and client.langs_guessed is False
        ctl._set_langs(client, {"langs": "tr"})
        assert client.langs == []
    run(go())


def test_off_until_chosen_and_again_when_the_film_is_opened_again(room):
    async def go():
        os = FakeOS()
        ctl, join, search, film = room(os)
        await join("erkin", "tr")
        ctl.autosubs.soon("off")
        assert ctl.autosubs.task is None and os.searches == []
        await search()
        await search()
        assert len(os.searches) == 3
        await search(opened=True)
        assert len(os.searches) == 6

        # Another film opens during the search: the old one's result is not taken for it.
        slow = asyncio.Event()

        async def download(_file_id):
            await slow.wait()
            return srt(FILM), {}
        os.results["moviehash"] = {"tr": FILM}
        os.download = download
        ctl.autosubs.soon("find", True)
        await asyncio.sleep(0.05)
        film("film2")
        ctl.autosubs.soon("find", True)
        slow.set()
        await asyncio.wait_for(ctl.autosubs.task, 10)
        assert [t["label"] for t in ctl.store.list("film2")] == ["moviehash tr"]
    run(go())


def test_the_last_resort_is_a_translation(room, monkeypatch):
    async def go():
        monkeypatch.setattr(main, "cfg", dataclasses.replace(main.cfg, ai_api_key="key", ai_base_url="http://localhost:1", ai_model="m"))
        assert main.cfg.ai_enabled
        made = []

        def fake(ctl):
            async def translate_subtitle(source, lang):
                made.append((source["lang"], source["source"], lang))
                ctl.store.add("film1", lang, "AI", "ai", FILM)
                ctl.translating.pop("film1", None)
            ctl.translate_subtitle = translate_subtitle

        ctl, join, search, _ = room(FakeOS(moviehash={"en": FILM}))
        fake(ctl)
        await join("erkin", "tr")
        await search("find")
        assert made == []  # not without that choice
        await search("translate", opened=True)  # nothing to translate from: the English one is found first
        assert made == [("en", "opensubtitles", "tr")]
        await join("masha", "ru")
        await join("ivan", "de")
        await search("translate")
        assert [m[2] for m in made] == ["tr", "ru"]  # two for a film, whoever comes

        ctl, join, search, _ = room(FakeOS())
        fake(ctl)
        ctl.store.add("film1", "fr", "a", "upload", FILM)
        ctl.store.add("film1", "ru", "in the file", "embedded", FILM, extra={"hashMatch": True})
        page = await join("new", "tr", guessed=True)
        await search("translate")
        assert len(made) == 2 and page.heard()[-1][0] == "auto_subs_none"  # a guess spends no money
        await join("erkin", "tr")
        await search("translate", opened=True)
        assert made[-1] == ("ru", "embedded", "tr")  # from the one that fits
    run(go())
