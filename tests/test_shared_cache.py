"""The cache a service shares between its processes
(``OpenLibraryDataProvider.CACHE``): the editions of each work and the Latin
names of authors are kept there, and only what it does not have is asked of
Open Library."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

import pyopds2_openlibrary as openlibrary
from pyopds2_openlibrary import OpenLibraryDataProvider, OpenLibraryDataRecord


class FakeCache:
    """A dict with the TTL each key was kept for."""

    def __init__(self) -> None:
        self.values: dict[str, dict] = {}
        self.ttls: dict[str, int] = {}
        self.reads = 0

    def get_many(self, keys: list[str]) -> dict[str, dict]:
        self.reads += 1
        return {k: self.values[k] for k in keys if k in self.values}

    def set_many(self, values: dict[str, dict], ttl: int) -> None:
        for key, value in values.items():
            self.values[key] = value
            self.ttls[key] = ttl


class BrokenCache:
    def get_many(self, keys):
        raise ConnectionError("memcached is down")

    def set_many(self, values, ttl):
        raise ConnectionError("memcached is down")


@pytest.fixture
def cache():
    fake = FakeCache()
    with patch.object(OpenLibraryDataProvider, "CACHE", fake):
        yield fake


FREE = {"key": "/books/OL1freeM", "ebook_access": "public", "ia": ["f"]}
LOAN = {"key": "/books/OL1loanM", "ebook_access": "borrowable", "ia": ["l"]}
LOAN2 = {"key": "/books/OL2loanM", "ebook_access": "borrowable", "ia": ["m"]}


def _answer(asked: list[tuple[str, int]]):
    """Open Library's search: OL1W has a free and a lent edition, OL2W a
    lent one. Records the ``(q, limit)`` of each call in *asked*."""

    def answer(url, *, params=None, **_):
        q = params["q"]
        asked.append((q, params["limit"]))
        docs = []
        if "public" in q and "OL1W" in q:
            docs.append({"key": "/works/OL1W", "editions": {"docs": [FREE]}})
        if "borrowable" in q:
            if "OL1W" in q:
                docs.append({"key": "/works/OL1W", "editions": {"docs": [LOAN]}})
            if "OL2W" in q:
                docs.append({"key": "/works/OL2W", "editions": {"docs": [LOAN2]}})
        response = type("R", (), {})()
        response.json = lambda: {"docs": docs}
        return response

    return answer


def _keys(listed):
    return {olid: [e.key for e in eds] for olid, eds in listed.items()}


EXPECTED = {"OL1W": ["/books/OL1freeM", "/books/OL1loanM"], "OL2W": ["/books/OL2loanM"]}


class TestEditionsOfWorks:
    def test_a_miss_asks_open_library_and_keeps_each_work_under_each_pair(self, cache):
        asked: list = []
        with patch.object(openlibrary, "_get", side_effect=_answer(asked)):
            listed = openlibrary.editions_of_works(["OL1W", "OL2W"], None, None)
        assert _keys(listed) == EXPECTED
        assert len(asked) == 2
        # Two works under two pairs, "no edition" too.
        assert len(cache.values) == 4
        assert sum(1 for v in cache.values.values() if v["edition"] is None) == 1

    def test_a_lent_edition_is_kept_as_long_as_a_loan_state_others_an_hour(self, cache):
        with patch.object(openlibrary, "_get", side_effect=_answer([])):
            openlibrary.editions_of_works(["OL1W", "OL2W"], None, None)
        ttl = {
            (v["edition"] or {}).get("key"): cache.ttls[k] for k, v in cache.values.items()
        }
        assert ttl == {
            "/books/OL1freeM": openlibrary._EDITIONS_TTL,
            "/books/OL1loanM": openlibrary._LENT_EDITIONS_TTL,
            "/books/OL2loanM": openlibrary._LENT_EDITIONS_TTL,
            None: openlibrary._EDITIONS_TTL,
        }
        assert openlibrary._EDITIONS_TTL == 3600
        assert openlibrary._LENT_EDITIONS_TTL == 90

    def test_a_page_of_known_works_asks_nothing(self, cache):
        with patch.object(openlibrary, "_get", side_effect=_answer([])):
            openlibrary.editions_of_works(["OL1W", "OL2W"], None, None)
        with patch.object(openlibrary, "_get") as mock_get:
            listed = openlibrary.editions_of_works(["OL2W", "OL1W"], None, None)
        mock_get.assert_not_called()
        assert _keys(listed) == {"OL2W": EXPECTED["OL2W"], "OL1W": EXPECTED["OL1W"]}

    def test_only_the_works_not_kept_are_asked_for(self, cache):
        with patch.object(openlibrary, "_get", side_effect=_answer([])):
            openlibrary.editions_of_works(["OL1W"], None, None)
        asked: list = []
        with patch.object(openlibrary, "_get", side_effect=_answer(asked)):
            listed = openlibrary.editions_of_works(["OL1W", "OL2W"], None, None)
        assert _keys(listed) == EXPECTED
        assert sorted(asked) == [
            ("key:/works/OL2W edition.ebook_access:borrowable", 1),
            ("key:/works/OL2W edition.ebook_access:public", 1),
        ]

    def test_another_language_or_access_is_another_entry(self, cache):
        with patch.object(openlibrary, "_get", side_effect=_answer([])):
            openlibrary.editions_of_works(["OL1W"], None, None)
        asked: list = []
        with patch.object(openlibrary, "_get", side_effect=_answer(asked)):
            openlibrary.editions_of_works(["OL1W"], None, "print_disabled")
        # The public and borrowable pairs are the same; printdisabled is new.
        assert asked == [("key:/works/OL1W edition.ebook_access:printdisabled", 1)]

    def test_an_entry_that_cannot_be_read_is_asked_again(self, cache):
        with patch.object(openlibrary, "_get", side_effect=_answer([])):
            openlibrary.editions_of_works(["OL1W"], None, None)
        for key in cache.values:
            cache.values[key] = {"something": "else"}
        asked: list = []
        with patch.object(openlibrary, "_get", side_effect=_answer(asked)):
            listed = openlibrary.editions_of_works(["OL1W"], None, None)
        assert len(asked) == 2
        assert _keys(listed) == {"OL1W": EXPECTED["OL1W"]}

    def test_a_failed_call_keeps_nothing_and_raises(self, cache):
        with patch.object(openlibrary, "_get", side_effect=RuntimeError("503")):
            with pytest.raises(RuntimeError):
                openlibrary.editions_of_works(["OL1W"], None, None)
        assert cache.values == {}

    def test_a_cache_that_fails_is_skipped(self):
        asked: list = []
        with patch.object(OpenLibraryDataProvider, "CACHE", BrokenCache()), \
                patch.object(openlibrary, "_get", side_effect=_answer(asked)):
            listed = openlibrary.editions_of_works(["OL1W", "OL2W"], None, None)
        assert _keys(listed) == EXPECTED
        assert len(asked) == 2

    def test_without_a_cache_every_call_is_made(self):
        assert OpenLibraryDataProvider.CACHE is None
        asked: list = []
        with patch.object(openlibrary, "_get", side_effect=_answer(asked)):
            openlibrary.editions_of_works(["OL1W", "OL2W"], None, None)
            openlibrary.editions_of_works(["OL1W", "OL2W"], None, None)
        assert len(asked) == 4


def _record(names, keys) -> OpenLibraryDataRecord:
    return OpenLibraryDataRecord.model_validate(
        {"key": "/works/OL1W", "title": "A book", "author_name": names, "author_key": keys}
    )


class TestLatinAuthorNames:
    @pytest.fixture(autouse=True)
    def _clean(self):
        openlibrary._latin_author_cache.clear()
        yield
        openlibrary._latin_author_cache.clear()

    def test_a_kept_name_is_not_fetched(self, cache):
        cache.values["ol:latin_author:v1:OL1A"] = {"name": "Anton Chekhov"}
        record = _record(["Антон Чехов"], ["OL1A"])
        with patch.object(openlibrary, "_get") as mock_get:
            openlibrary._resolve_latin_author_names([record])
        mock_get.assert_not_called()
        assert record.author_name == ["Anton Chekhov"]

    def test_a_fetched_name_is_kept_for_a_day(self, cache):
        response = MagicMock()
        response.json.return_value = {"personal_name": "Anton Chekhov"}
        record = _record(["Антон Чехов", "Лев Толстой"], ["OL1A", "OL2A"])
        cache.values["ol:latin_author:v1:OL2A"] = {"name": None}
        with patch.object(openlibrary, "_get", return_value=response) as mock_get:
            openlibrary._resolve_latin_author_names([record])
        mock_get.assert_called_once_with("https://openlibrary.org/authors/OL1A.json")
        assert record.author_name == ["Anton Chekhov", "Лев Толстой"]
        assert cache.values["ol:latin_author:v1:OL1A"] == {"name": "Anton Chekhov"}
        assert cache.ttls["ol:latin_author:v1:OL1A"] == 24 * 60 * 60

    def test_a_failed_fetch_is_not_shared(self, cache):
        record = _record(["Антон Чехов"], ["OL1A"])
        with patch.object(openlibrary, "_get", side_effect=RuntimeError("503")):
            openlibrary._resolve_latin_author_names([record])
        assert record.author_name == ["Антон Чехов"]
        assert cache.values == {}
        # This process does not ask again, as before.
        assert openlibrary._latin_author_cache == {"OL1A": None}
