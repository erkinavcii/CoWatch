"""Finds the room's subtitles by itself (AUTO_SUBS): for each language someone in the room reads and
the film does not have yet, one source after the other is tried until a subtitle is there:

1. what the room has already: uploaded, kept from last time, or inside the film's file
2. OpenSubtitles, for exactly this file (its hash)
3. OpenSubtitles, by the film's id or title
4. the add-ons, in their own order
5. only with AUTO_SUBS=translate: a translation of the best subtitle there is

One made for another release is checked against a subtitle known to fit the film, when there is one
(in any language): shifted, it is put in place; if it does not fit at all, the next one is tried."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from contextlib import aclosing
from typing import AsyncIterator, Optional

import httpx

from . import align
from .addons import AddonError, subtitle_lang
from .media import clean_title
from .subtitles import OpenSubtitlesError, SubtitleError, pick_best

log = logging.getLogger("cowatch.autosubs")

LANGS_PER_VIEWER = 2  # the two subtitles a page can show
LANGS_PER_FILM = 4  # each search may take a download from the host's daily OpenSubtitles quota
TRANSLATIONS_PER_FILM = 2  # each costs the host money
ADDON_TRIES = 3
EMBEDDED_WAIT_S = 90.0
FITS_S = 0.15  # shifted by less than this: it fits as it is
SURE = ("embedded", "opensubtitles")  # with hashMatch: made for this very file
ERRORS = (OpenSubtitlesError, AddonError, SubtitleError, httpx.HTTPError)


def usable(track: dict) -> bool:
    """A forced track has only the signs and the foreign lines."""
    return not track.get("forced")


def reference(tracks: list[dict]) -> Optional[dict]:
    """A subtitle known to fit the film, to check the others against."""
    sure = [t for t in tracks if usable(t) and t.get("hashMatch") and t["source"] in SURE]
    return min(sure, key=lambda t: SURE.index(t["source"])) if sure else None


def translation_source(tracks: list[dict], lang: str) -> Optional[dict]:
    """What to translate from: a subtitle that fits, made by people, English first among equals."""
    def rank(track: dict) -> tuple:
        fits = track.get("hashMatch") or track["source"] == "aligned"
        return (0 if fits else 1, 0 if track["lang"] == "en" else 1)
    fit = [t for t in tracks if usable(t) and t["source"] != "ai" and t["lang"] != lang]
    return min(fit, key=rank) if fit else None


class AutoSubs:
    """One search at a time, for the film that is open; `ctl` is the room's Controller."""

    def __init__(self, ctl):
        self.ctl = ctl
        self.tried: set[tuple[str, str]] = set()  # (film, language): once per run
        self.translated: Counter = Counter()  # film -> translations started here
        self.task: Optional[asyncio.Task] = None

    # ---- what is wanted ----------------------------------------------------------------
    def wanted(self) -> list[str]:
        """The languages of those in the room, the most wanted first. A page that never chose one
        sends its own language as a guess: that counts last, and not when the film speaks it."""
        chosen, guessed = Counter(), Counter()
        for client in self.ctl.room.clients.values():
            if client.joined:
                (guessed if client.langs_guessed else chosen).update(client.langs)
        spoken = self._spoken()
        return ([lang for lang, _ in chosen.most_common()]
                + [lang for lang, _ in guessed.most_common() if lang not in chosen and lang != spoken])

    def _spoken(self) -> Optional[str]:
        session = self.ctl.session
        tags = ((session.audio or {}).get("tags") or {}) if session is not None else {}
        return subtitle_lang(tags.get("language")) if tags.get("language") else None

    def _have(self, session, lang: str) -> bool:
        return any(t["lang"] == lang and usable(t) for t in self.ctl.store.list(session.source.media_key))

    def _next(self, session) -> Optional[str]:
        key = session.source.media_key
        if sum(1 for film, _ in self.tried if film == key) >= LANGS_PER_FILM:
            return None
        return next((lang for lang in self.wanted() if (key, lang) not in self.tried and not self._have(session, lang)), None)

    # ---- the search ----------------------------------------------------------------------
    def soon(self, mode: str, opened: bool = False) -> None:
        """A film opened, someone came, or someone chose another language."""
        if mode == "off" or self.ctl.session is None:
            return
        if opened:  # a film opened again is searched for again
            film = self.ctl.session.source.media_key
            self.tried = {pair for pair in self.tried if pair[0] != film}
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._run(mode))

    def stop(self) -> None:
        if self.task is not None:
            self.task.cancel()

    async def _run(self, mode: str) -> None:
        """Every language is looked for first; a translation takes minutes, so those come last."""
        film, missing = None, []  # missing: (language, what was tried)
        while (session := self.ctl.session) is not None:
            if session is not film:
                film, missing = session, []
                await self._embedded_first(session)
                continue
            key = session.source.media_key
            lang = self._next(session)
            if lang is not None:
                self.tried.add((key, lang))
                try:
                    tried = await self._find(session, lang)
                except Exception:  # one language that fails must not end the search for the others
                    log.exception("subtitle search for %s", lang)
                    continue
                if tried is not None:
                    missing.append((lang, tried))
            elif not missing:
                return
            elif mode == "translate" and key in self.ctl.translating:  # one at a time for a film
                await asyncio.sleep(1)
            else:
                lang, tried = missing.pop(0)
                if mode == "translate" and await self._translate(session, lang):
                    continue  # it tells everyone how it goes itself
                if session is self.ctl.session:
                    log.info("no %s subtitle; tried: %s", lang, ", ".join(tried) or "nothing")
                    await self._tell(lang, "auto_subs_none", tried=tried)

    async def _embedded_first(self, session) -> None:
        """Those inside a file on this computer are out in a few seconds: they come first."""
        task = self.ctl.embedded_task
        if session.source.kind == "file" and task is not None and not task.done():
            await asyncio.wait([task], timeout=EMBEDDED_WAIT_S)

    async def _find(self, session, lang: str) -> Optional[list[str]]:
        """None when that is settled; otherwise what was tried without success."""
        tried: list[str] = []
        track = await self._from_sources(session, lang, tried)
        if session is not self.ctl.session:
            return None
        if track is not None:
            log.info("%s subtitle found: %s", lang, track["label"])
            await self.ctl.broadcast_tracks()
            await self._tell(lang, "auto_subs_found", track=track["id"], label=track["label"],
                             unsure=bool(track.get("unsure")))
            return None
        if self._comes_with_the_film(session, lang):
            await self._tell(lang, "auto_subs_inside")
            return None
        return tried

    async def _tell(self, lang: str, key: str, **params) -> None:
        await self.ctl.tell_readers(lang, {"type": "status", "key": key, "level": "info", "params": {"lang": lang, **params}})

    def _comes_with_the_film(self, session, lang: str) -> bool:
        """A torrent's own subtitles can be read only once all of it is here."""
        return session.source.kind == "torrent" and any(
            subtitle_lang((s.get("tags") or {}).get("language")) == lang and not (s.get("disposition") or {}).get("forced")
            for s in session.info.subtitles)

    async def _from_sources(self, session, lang: str, tried: list[str]) -> Optional[dict]:
        """The first subtitle that fits the film (or cannot be checked). When none fits, the first
        one found, marked `unsure`: a subtitle that needs shifting by hand is better than none."""
        key, store = session.source.media_key, self.ctl.store
        misfits: list[dict] = []
        async with aclosing(self._candidates(session, lang, tried)) as candidates:
            async for track in candidates:
                if session is not self.ctl.session:
                    return None
                fitted = await self._fit(session, track)
                if fitted is not None:
                    for misfit in misfits:
                        store.delete(key, misfit["id"])
                    return fitted
                log.info("%s (%s) does not fit this film: next", track["label"], track["source"])
                misfits.append(track)
        for misfit in misfits[1:]:
            store.delete(key, misfit["id"])
        return {**misfits[0], "unsure": True} if misfits else None

    async def _candidates(self, session, lang: str, tried: list[str]) -> AsyncIterator[dict]:
        ctl, src = self.ctl, session.source
        if ctl.os.enabled:
            tried.append("opensubtitles")
            searches = []
            if src.moviehash:
                searches.append({"moviehash": src.moviehash})
            if (src.content_id or "").startswith("tt"):
                searches.append({"imdb_id": src.content_id})
            searches.append({"query": clean_title(src.title)})
            seen: set[int] = set()
            for search in searches:
                try:
                    best = pick_best(await ctl.os.search([lang], **search), lang)
                    if best is None or best["attributes"]["files"][0]["file_id"] in seen:
                        continue
                    seen.add(best["attributes"]["files"][0]["file_id"])
                    yield await ctl.take_opensubtitle(session, best, lang)
                except ERRORS as exc:
                    log.info("OpenSubtitles (%s): %r", ", ".join(search), exc)
                    if getattr(exc, "code", "") in ("os_quota", "os_bad_key", "os_login_failed", "os_rate_limited"):
                        tried[-1] = exc.code
                        break  # the next search would end the same way
        try:
            offers = [s for s in await ctl.addon_subtitles(session) if s["lang"] == lang]
        except ERRORS as exc:
            log.info("add-on subtitles: %r", exc)
            offers = []
        if src.content_id:
            tried.append("addons")
        for offer in offers[:ADDON_TRIES]:
            try:
                yield await ctl.take_addon_subtitle(session, offer["ref"])
            except ERRORS as exc:
                log.info("%s: %r", offer["label"], exc)

    async def _fit(self, session, track: dict) -> Optional[dict]:
        """The subtitle as it fits the film: itself, or put in place as a new one. None: it was made
        for something else. Without a subtitle to check against it is taken as it is."""
        if track.get("hashMatch"):
            return track
        key, store = session.source.media_key, self.ctl.store
        sure = reference(store.list(key))
        if sure is None:
            return track
        cues = store.cues(key, track["id"])
        try:
            result = await asyncio.to_thread(align.align, store.cues(key, sure["id"]), cues)
        except align.AlignError:
            return track
        if result.score < align.MIN_SCORE:
            return None
        moved = [abs(result.scale * at + result.offset - at) for at in (cues[0][0], cues[-1][1])]
        if len(result.segments) == 1 and max(moved) < FITS_S:
            return track
        return store.add(key, track["lang"], track["label"], "aligned", result.apply(cues),
                         extra={"fromTrack": track["id"], "reference": sure["id"], "alignment": result.summary()})

    # ---- the last resort --------------------------------------------------------------------
    async def _translate(self, session, lang: str) -> bool:
        """Starts a translation into a language someone chose. False: it cannot be done."""
        ctl, key = self.ctl, session.source.media_key
        if self._have(session, lang):
            return True  # someone added one by hand meanwhile
        if not ctl.can_auto_translate(lang) or self.translated[key] >= TRANSLATIONS_PER_FILM:
            return False
        source = translation_source(ctl.store.list(key), lang)
        if source is None and lang != "en":  # nothing in the room to translate from: English is found most often
            source = await self._from_sources(session, "en", [])
            if source is not None and session is ctl.session:
                await ctl.broadcast_tracks()
        if source is None or session is not ctl.session or key in ctl.translating:
            return False
        self.translated[key] += 1
        ctl.translating[key] = lang
        task = asyncio.create_task(ctl.translate_subtitle(source, lang))
        ctl._relays.add(task)  # it goes on when the room opens another film
        task.add_done_callback(ctl._relays.discard)
        return True
