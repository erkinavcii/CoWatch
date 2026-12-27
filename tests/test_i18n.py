"""The page's texts (web/i18n.js): the same keys in the three languages, and words for every error
the server answers with (the page shows a bare code otherwise)."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KEY = re.compile(r"^    ([a-z0-9_]+):", re.M | re.I)


def languages() -> dict[str, set[str]]:
    text = (ROOT / "web" / "i18n.js").read_text(encoding="utf-8")
    parts = re.split(r"^  (tr|en|ru): \{", text, flags=re.M)
    return {lang: set(KEY.findall(body)) for lang, body in zip(parts[1::2], parts[2::2])}


def test_the_three_languages_have_the_same_texts():
    texts = languages()
    assert set(texts) == {"tr", "en", "ru"} and len(texts["tr"]) > 500
    assert texts["tr"] == texts["en"] == texts["ru"]


def test_every_error_the_server_answers_with_has_words():
    codes = set()
    for path in (ROOT / "server").glob("*.py"):
        codes |= set(re.findall(r'detail="([a-z_]+)"', path.read_text(encoding="utf-8")))
    codes -= {"unauthorized"}  # answered to pages without the key, which show their own text
    assert len(codes) > 30
    known = languages()["tr"]
    assert sorted(c for c in codes if f"err_{c}" not in known) == []
