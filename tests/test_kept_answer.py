"""A search's answer kept and its loans' states read again: the answer as
plain data and back, the items whose state a card shows, the states applied
(and what they order)."""
from __future__ import annotations

from unittest.mock import patch

import pytest

import pyopds2_openlibrary as openlibrary
from pyopds2 import Catalog, Metadata
from pyopds2_openlibrary import OpenLibraryDataProvider, OpenLibraryDataRecord

BORROW = "http://opds-spec.org/acquisition/borrow"


@pytest.fixture(autouse=True)
def _languages():
    with patch.object(openlibrary, "fetch_languages_map", return_value={"eng": "en", "fre": "fr"}):
        yield


@pytest.fixture(autouse=True)
def _base_urls():
    before = OpenLibraryDataProvider.OPDS_BASE_URL
    OpenLibraryDataProvider.OPDS_BASE_URL = "https://openlibrary.org/opds"
    yield
    OpenLibraryDataProvider.OPDS_BASE_URL = before


def _loan(key: str, item: str, status: str = "borrow_available") -> dict:
    return {
        "key": f"/books/{key}", "title": key, "language": ["eng"], "ia": [item],
        "ebook_access": "borrowable", "availability": {"status": status},
        "providers": [{"provider_name": "ia", "url": f"https://archive.org/details/{item}",
                       "format": "web", "access": "borrow"}],
    }


def _doc(work: str, *editions: dict, **overrides) -> dict:
    return {
        "key": f"/works/{work}", "title": work, "author_name": ["An Author"], "author_key": ["OL1A"],
        "ebook_access": "borrowable", "subject": ["Whaling", "Sea stories"],
        "editions": {"numFound": len(editions), "docs": list(editions)},
        **overrides,
    }


def _search(docs: list[dict], **kwargs):
    with patch.object(openlibrary, "_get") as mock_get:
        mock_get.return_value.json.return_value = {"docs": docs, "numFound": len(docs)}
        return OpenLibraryDataProvider.search(query="x", require_cover=False, **kwargs)


def _feed(response) -> dict:
    return Catalog.create(metadata=Metadata(title="t"), response=response).model_dump()


def _states(publication: dict) -> list[str]:
    """The loan state of each edition the card lists, in the card's order."""
    return [
        link["properties"]["edition"]["offer"]["availability"]["state"]
        for link in publication["links"]
        if (link.get("properties") or {}).get("edition", {}).get("offer", {}).get("availability")
    ]


class TestKeptAsData:
    def test_the_answer_read_back_renders_the_same_feed(self):
        response = _search(
            [_doc("OL1W", _loan("OL1M", "one")), _doc("OL2W", _loan("OL2M", "two", "borrow_unavailable"))],
            language="en", title="A shelf", facets={"mode": "ebooks"},
        )
        response.records[0].listed_editions = [
            OpenLibraryDataRecord.EditionDoc.model_validate(_loan("OL1M", "one")),
            OpenLibraryDataRecord.EditionDoc.model_validate(_loan("OL9M", "nine")),
        ]
        data = openlibrary.search_response_data(response)
        back = openlibrary.search_response_of(data)
        assert _feed(back) == _feed(response)

    def test_the_data_is_json(self):
        import json
        response = _search([_doc("OL1W", _loan("OL1M", "one"))], language="en")
        data = openlibrary.search_response_data(response)
        assert json.loads(json.dumps(data)) == data

    def test_a_record_keeps_what_is_not_solrs(self):
        response = _search([_doc("OL1W", _loan("OL1M", "one"))], language="en", prefer_provider="standard_ebooks")
        back = openlibrary.search_response_of(openlibrary.search_response_data(response))
        record = back.records[0]
        assert record.request_language == "en"
        assert record.request_provider == "standard_ebooks"
        assert record.request_position == 0

    def test_a_card_whose_editions_failed_still_says_so(self):
        response = _search([_doc("OL1W", _loan("OL1M", "one"))], language="en")
        response.records[0].listed_editions = None
        response.records[0].editions_surfaced = True
        back = openlibrary.search_response_of(openlibrary.search_response_data(response))
        assert back.records[0].editions_surfaced
        assert _feed(back) == _feed(response)
        self_link = next(
            link for link in _feed(back)["publications"][0]["links"] if link["rel"] == "self"
        )
        assert self_link["properties"] == {"editions": openlibrary.EDITIONS_SURFACED}

    def test_an_entry_kept_before_the_mark_reads_as_composed(self):
        response = _search([_doc("OL1W", _loan("OL1M", "one"))], language="en")
        data = openlibrary.search_response_data(response)
        for record in data["records"]:
            del record["surfaced"]
        assert not openlibrary.search_response_of(data).records[0].editions_surfaced

    def test_the_pagination_keeps_every_parameter(self):
        response = _search([_doc("OL1W", _loan("OL1M", "one"))], language="en", title="A shelf")
        back = openlibrary.search_response_of(openlibrary.search_response_data(response))
        assert back.params == response.params
        assert back.params["language"] == "en"


class TestLoanItems:
    def test_the_items_of_the_loans_each_once(self):
        response = _search([
            _doc("OL1W", _loan("OL1M", "one")),
            _doc("OL2W", _loan("OL2M", "two")),
        ])
        response.records[0].listed_editions = [
            OpenLibraryDataRecord.EditionDoc.model_validate(_loan("OL1M", "one")),
            OpenLibraryDataRecord.EditionDoc.model_validate(_loan("OL9M", "nine")),
        ]
        assert openlibrary.loan_items(response.records) == ["one", "nine", "two"]

    def test_a_free_book_has_no_loan_to_ask_of(self):
        free = {**_loan("OL1M", "one"), "ebook_access": "public"}
        response = _search([_doc("OL1W", free, ebook_access="public")])
        assert openlibrary.loan_items(response.records) == []


class TestLoanStatesOfAnAnswer:
    def test_the_states_the_search_read_by_item(self):
        response = _search([
            _doc("OL1W", _loan("OL1M", "one")),
            _doc("OL2W", _loan("OL2M", "two", "borrow_unavailable")),
        ])
        assert openlibrary.loan_states_of(response.records) == {
            "one": "borrow_available", "two": "borrow_unavailable",
        }

    def test_a_loan_with_no_state_is_left_out(self):
        loan = _loan("OL1M", "one")
        del loan["availability"]
        response = _search([_doc("OL1W", loan)])
        assert openlibrary.loan_states_of(response.records) == {}


class TestApplyLoanStates:
    def test_a_loan_takes_the_state_of_its_item(self):
        response = _search([_doc("OL1W", _loan("OL1M", "one"))])
        openlibrary.apply_loan_states(response, {"one": "borrow_unavailable"})
        assert _states(_feed(response)["publications"][0]) == ["unavailable"]

    def test_an_item_not_named_keeps_its_state(self):
        response = _search([_doc("OL1W", _loan("OL1M", "one", "borrow_unavailable"))])
        openlibrary.apply_loan_states(response, {"other": "borrow_available"})
        assert _states(_feed(response)["publications"][0]) == ["unavailable"]

    def test_an_item_named_with_none_has_no_known_state(self):
        response = _search([_doc("OL1W", _loan("OL1M", "one", "borrow_unavailable"))])
        openlibrary.apply_loan_states(response, {"one": None})
        assert response.records[0].editions.docs[0].availability is None
        assert _states(_feed(response)["publications"][0]) == []

    def test_a_state_open_library_does_not_know_is_no_state(self):
        response = _search([_doc("OL1W", _loan("OL1M", "one"))])
        openlibrary.apply_loan_states(response, {"one": "something_new"})
        assert response.records[0].editions.docs[0].availability is None

    def test_the_listed_editions_lead_with_the_copy_that_can_be_taken(self):
        response = _search([_doc("OL1W", _loan("OL1M", "one"))])
        response.records[0].listed_editions = [
            OpenLibraryDataRecord.EditionDoc.model_validate(_loan("OL1M", "one")),
            OpenLibraryDataRecord.EditionDoc.model_validate(_loan("OL9M", "nine", "borrow_unavailable")),
        ]
        openlibrary.apply_loan_states(response, {"one": "borrow_unavailable", "nine": "borrow_available"})
        assert [e.key for e in response.records[0].listed_editions] == ["/books/OL9M", "/books/OL1M"]
        publication = _feed(response)["publications"][0]
        assert _states(publication) == ["available", "unavailable"]
        assert "edition=OL9M" in next(l["href"] for l in publication["links"] if l["rel"] == "self")

    def test_under_a_mode_the_books_that_can_be_had_come_first_in_the_searchs_order(self):
        response = _search(
            [
                _doc("OL1W", _loan("OL1M", "one")),
                _doc("OL2W", _loan("OL2M", "two", "borrow_unavailable")),
                _doc("OL3W", _loan("OL3M", "three")),
            ],
            facets={"mode": "ebooks"},
        )
        assert [r.work_olid() for r in response.records] == ["OL1W", "OL3W", "OL2W"]
        openlibrary.apply_loan_states(response, {"one": "borrow_unavailable", "two": "borrow_available"})
        assert [r.work_olid() for r in response.records] == ["OL2W", "OL3W", "OL1W"]

    def test_without_a_mode_the_records_keep_their_order(self):
        response = _search([
            _doc("OL1W", _loan("OL1M", "one")),
            _doc("OL2W", _loan("OL2M", "two")),
        ])
        openlibrary.apply_loan_states(response, {"one": "borrow_unavailable"})
        assert [r.work_olid() for r in response.records] == ["OL1W", "OL2W"]

    def test_the_order_survives_being_kept_as_data(self):
        response = _search(
            [
                _doc("OL1W", _loan("OL1M", "one")),
                _doc("OL2W", _loan("OL2M", "two", "borrow_unavailable")),
            ],
            facets={"mode": "ebooks"},
        )
        back = openlibrary.search_response_of(openlibrary.search_response_data(response))
        openlibrary.apply_loan_states(back, {"one": "borrow_unavailable", "two": "borrow_available"})
        assert [r.work_olid() for r in back.records] == ["OL2W", "OL1W"]


class TestLoanStates:
    def test_asks_open_library_for_the_items(self):
        with patch.object(openlibrary, "_get_http_client") as client:
            client.return_value.post.return_value.json.return_value = {
                "one": {"status": "borrow_available"}, "two": {"status": "borrow_unavailable"},
            }
            states = openlibrary.loan_states(["one", "two", "three"])
        assert states == {"one": "borrow_available", "two": "borrow_unavailable"}
        assert client.return_value.post.call_args.kwargs["json"] == {"ids": ["one", "two", "three"]}

