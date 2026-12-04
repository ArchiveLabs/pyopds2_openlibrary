"""A query of public domain books alone (ebook_access:public, as Standard
Ebooks' shelves ask for them) keeps its clause in every mode: its books are
the public domain ones, its facets offer no Borrow and no Buy."""

from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import pytest

from pyopds2_openlibrary import OpenLibraryDataProvider, public_domain_only

STANDARD_EBOOKS = 'publisher:"Standard Ebooks" ebook_access:public'


def _searched_query(mock_get_client, query, mode):
    mock_get = MagicMock()
    mock_get_client.return_value = mock_get
    response = MagicMock()
    response.raise_for_status.return_value = None
    response.json.return_value = {"numFound": 0, "docs": []}
    mock_get.get.return_value = response
    OpenLibraryDataProvider.search(query, facets={"mode": mode})
    return mock_get.get.call_args.kwargs["params"]["q"]


class TestPublicDomainOnly:
    @pytest.mark.parametrize("query", [
        STANDARD_EBOOKS,
        "ebook_access:public",
        f"(subject_key:fantasy) AND ({STANDARD_EBOOKS})",
    ])
    def test_a_query_with_the_clause_is(self, query):
        assert public_domain_only(query)

    @pytest.mark.parametrize("query", [
        None,
        "",
        "cats",
        "cats -ebook_access:public",
        "cats edition.ebook_access:public",
        "cats ebook_access:[borrowable TO *]",
        "cats ebook_access:(borrowable OR public)",
    ])
    def test_another_query_is_not(self, query):
        assert not public_domain_only(query)


class TestSearch:
    @pytest.mark.parametrize("mode", ["everything", "open_access", "open_access,ebooks"])
    @patch("pyopds2_openlibrary._get_http_client")
    def test_a_mode_with_public_domain_books_searches_them_alone(self, mock_get_client, mode):
        q = _searched_query(mock_get_client, STANDARD_EBOOKS, mode)
        assert q.startswith('publisher:"Standard Ebooks" ebook_access:public')
        assert "borrowable" not in q and "printdisabled" not in q
        # The edition each work leads with is a public domain one too.
        assert "edition.ebook_access:public" in q

    @pytest.mark.parametrize("mode", ["ebooks", "buyable"])
    @patch("pyopds2_openlibrary._get_http_client")
    def test_a_mode_with_none_finds_none(self, mock_get_client, mode):
        q = _searched_query(mock_get_client, STANDARD_EBOOKS, mode)
        assert "ebook_access:(borrowable OR printdisabled)" in q
        assert " ebook_access:public" in q

    @patch("pyopds2_openlibrary._get_http_client")
    def test_another_query_still_gives_way_to_the_mode(self, mock_get_client):
        q = _searched_query(mock_get_client, "cats ebook_access:[borrowable TO *]", "everything")
        assert q.startswith("cats ebook_access:(borrowable OR printdisabled OR public)")

    @patch("pyopds2_openlibrary._get_http_client")
    def test_the_count_keeps_the_clause(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        mock_get.get.return_value.json.return_value = {"numFound": 0}
        OpenLibraryDataProvider._count_for_mode(STANDARD_EBOOKS, "ebooks")
        q = mock_get.get.call_args.kwargs["params"]["q"]
        assert "ebook_access:(borrowable OR printdisabled)" in q
        assert " ebook_access:public" in q


class TestFacets:
    def _access(self, query, mode="everything"):
        facets = OpenLibraryDataProvider.build_facets(
            base_url="https://example.org/opds", query=query, mode=mode, sort="readinglog,editions",
        )
        [group] = [g for g in facets if g["metadata"]["title"] == "Access"]
        return group["links"]

    def test_borrow_and_buy_are_left_out(self):
        links = self._access(STANDARD_EBOOKS)
        assert [link["title"] for link in links] == ["Everything", "Open Access"]
        assert links[0]["properties"]["active"] is True
        modes = [parse_qs(urlparse(link["href"]).query).get("mode") for link in links]
        assert modes == [None, ["open_access"]]

    def test_another_query_keeps_them(self):
        titles = [link["title"] for link in self._access("cats")]
        assert titles == ["Everything", "Open Access", "Borrow", "Buy"]


class TestHome:
    def _titles(self, mode):
        return [t for t, _, _ in OpenLibraryDataProvider._home_groups_config(mode)]

    @pytest.mark.parametrize("mode", ["everything", "open_access", "ebooks,open_access"])
    def test_standard_ebooks_is_a_group_where_the_mode_admits_its_books(self, mode):
        assert "Standard Ebooks" in self._titles(mode)

    @pytest.mark.parametrize("mode", ["ebooks", "buyable", "print_disabled"])
    def test_it_is_not_under_borrow_or_buy(self, mode):
        assert "Standard Ebooks" not in self._titles(mode)
