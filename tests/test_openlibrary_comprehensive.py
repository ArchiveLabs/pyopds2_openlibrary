from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from pyopds2 import DataProvider, has_rel

import pyopds2_openlibrary as openlibrary

from pyopds2_openlibrary import (
    REL_FACET_AVAILABILITY,
    OpenLibraryDataProvider,
    OpenLibraryDataRecord,
    _build_availability_links,
    _build_external_acquisition_link,
    _build_ia_alternate_link,
    _ebook_access_rank,
    _has_acquisition_options,
    _has_buyable_provider,
    _is_currently_available,
    _is_latin_name,
    _latin_name_for_author,
    _parse_price_amount,
    _resolve_preferred_edition,
    fetch_author_bio,
    fetch_languages_map,
    iso_639_1_to_marc,
    map_ol_format_to_mime,
    marc_language_to_iso_639_1,
    ol_acquisition_to_opds_links,
    strip_markdown,
)

build_facets = OpenLibraryDataProvider.build_facets
fetch_facet_counts = OpenLibraryDataProvider.fetch_facet_counts


def _provider(**kwargs) -> OpenLibraryDataRecord.EditionProvider:
    return OpenLibraryDataRecord.EditionProvider.model_validate(kwargs)


def _edition(**kwargs) -> OpenLibraryDataRecord.EditionDoc:
    return OpenLibraryDataRecord.EditionDoc.model_validate(kwargs)


def _record(**kwargs) -> OpenLibraryDataRecord:
    return OpenLibraryDataRecord.model_validate(kwargs)


def _record_with_edition_providers(*providers: OpenLibraryDataRecord.EditionProvider) -> OpenLibraryDataRecord:
    return _record(
        key="/works/OL1W",
        title="Work",
        editions={
            "docs": [
                {
                    "key": "/books/OL1M",
                    "title": "Edition",
                    "providers": [p.model_dump(exclude_none=True) for p in providers],
                }
            ]
        },
    )


def _reset_languages_map_cache() -> None:
    openlibrary._languages_map_cache = None
    openlibrary._languages_map_fetched_at = 0.0


class TestModels:
    def test_openlibrary_data_record_parses_full_doc(self):
        doc = {
            "key": "/works/OL45804W",
            "title": "Fantastic Mr Fox",
            "subtitle": "A Story",
            "description": "A fox story",
            "cover_i": 8739161,
            "ebook_access": "printdisabled",
            "language": ["eng"],
            "ia": ["fantasticmrfox00dahl"],
            "author_name": ["Roald Dahl"],
            "author_key": ["OL34184A"],
            "number_of_pages_median": 200,
            "editions": {
                "numFound": 1,
                "docs": [
                    {
                        "key": "/books/OL7353617M",
                        "title": "Fantastic Mr Fox",
                        "cover_i": 8739161,
                        "ia": ["fantasticmrfox00dahl"],
                        "providers": [
                            {
                                "provider_name": "ia",
                                "url": "https://archive.org/details/fantasticmrfox00dahl",
                                "access": "borrow",
                                "format": "web",
                                "price": "0.00 USD",
                            }
                        ],
                    }
                ],
            },
        }
        record = OpenLibraryDataRecord.model_validate(doc)
        assert record.key == "/works/OL45804W"
        assert record.editions is not None
        assert record.editions.docs is not None
        assert record.editions.docs[0].providers[0].provider_name == "ia"

    def test_openlibrary_data_record_parses_minimal_doc(self):
        record = OpenLibraryDataRecord.model_validate({"key": "/works/OL1W", "title": "Minimal"})
        assert record.key == "/works/OL1W"
        assert record.title == "Minimal"
        assert record.editions is None

    def test_openlibrary_data_record_uses_audiobook_type_when_librivox_present(self):
        record = OpenLibraryDataRecord.model_validate(
            {"key": "/works/OL1W", "title": "Audio", "id_librivox": ["lv123"]}
        )
        assert record.type == "http://schema.org/Audiobook"

    @pytest.mark.parametrize("status", ["borrow_available", "borrow_unavailable", "open", "private", "error"])
    def test_edition_availability_valid_statuses(self, status: str):
        availability = OpenLibraryDataRecord.EditionAvailability.model_validate({"status": status})
        assert availability.status == status

    def test_edition_provider_parsing_full_and_optional_missing(self):
        full = OpenLibraryDataRecord.EditionProvider.model_validate(
            {
                "access": "borrow",
                "format": "epub",
                "price": "9.99 USD",
                "url": "https://example.org/book.epub",
                "provider_name": "Standard Ebooks",
            }
        )
        assert full.access == "borrow"
        assert full.format == "epub"
        assert full.provider_name == "Standard Ebooks"

        minimal = OpenLibraryDataRecord.EditionProvider.model_validate({"url": "https://example.org"})
        assert minimal.url == "https://example.org"
        assert minimal.access is None
        assert minimal.format is None
        assert minimal.price is None
        assert minimal.provider_name is None

    def test_editions_result_set_parsing_docs_and_null_docs(self):
        with_docs = OpenLibraryDataRecord.EditionsResultSet.model_validate(
            {"numFound": 1, "docs": [{"key": "/books/OL1M", "title": "Edition"}]}
        )
        assert with_docs.docs is not None
        assert len(with_docs.docs) == 1

        null_docs = OpenLibraryDataRecord.EditionsResultSet.model_validate({"numFound": 0, "docs": None})
        assert null_docs.docs is None


class TestLinks:
    def test_base_links_always_present(self):
        links = _record(key="/works/OL1W", title="Book").links()
        assert len(links) == 3
        assert any(l.rel == "self" for l in links)
        assert any(l.rel == "alternate" and l.type == "text/html" for l in links)
        assert any(l.rel == "alternate" and l.type == "application/json" for l in links)

    def test_no_providers_only_base_links(self):
        record = _record(
            key="/works/OL2W",
            title="Book",
            editions={"docs": [{"key": "/books/OL2M", "title": "Edition", "providers": []}]},
        )
        assert len(record.links()) == 3

    def test_ia_provider_with_ia_builds_alternate_webpub_link(self):
        record = _record(
            key="/works/OL3W",
            title="Book",
            editions={
                "docs": [
                    {
                        "key": "/books/OL3M",
                        "title": "Edition",
                        "ia": ["fooid"],
                        "providers": [{"provider_name": "ia", "url": "https://archive.org/details/fooid", "access": "borrow", "format": "web"}],
                    }
                ]
            },
        )
        links = record.links()
        alt = next(l for l in links if l.rel == "alternate" and l.type == "application/opds-publication+json")
        assert "identifier=fooid" in alt.href
        assert alt.properties["authenticate"]["type"] == "application/opds-authentication+json"

    def test_ia_provider_without_edition_ia_falls_back_to_external_acquisition(self):
        record = _record(
            key="/works/OL4W",
            title="Book",
            editions={
                "docs": [
                    {
                        "key": "/books/OL4M",
                        "title": "Edition",
                        "providers": [{"provider_name": "ia", "url": "https://archive.org/details/fooid", "access": "borrow", "format": "web"}],
                    }
                ]
            },
        )
        links = record.links()
        acq = [l for l in links if "/acquisition" in l.rel]
        assert len(acq) == 0

    def test_non_ia_provider_yields_acquisition_link(self):
        record = _record(
            key="/works/OL5W",
            title="Book",
            editions={
                "docs": [
                    {
                        "key": "/books/OL5M",
                        "title": "Edition",
                        "providers": [{"provider_name": "standardebooks", "url": "https://standardebooks.org", "access": "borrow", "format": "epub"}],
                    }
                ]
            },
        )
        acq = [l for l in record.links() if "/acquisition" in l.rel]
        assert len(acq) == 1
        assert acq[0].rel == "http://opds-spec.org/acquisition/borrow"

    def test_multiple_providers_mix_ia_and_non_ia(self):
        record = _record(
            key="/works/OL6W",
            title="Book",
            editions={
                "docs": [
                    {
                        "key": "/books/OL6M",
                        "title": "Edition",
                        "ia": ["ia-id"],
                        "providers": [
                            {"provider_name": "ia", "url": "https://archive.org/details/ia-id", "access": "borrow", "format": "web"},
                            {"provider_name": "standardebooks", "url": "https://standardebooks.org/book.epub", "access": "borrow", "format": "epub"},
                        ],
                    }
                ]
            },
        )
        links = record.links()
        assert any(l.rel == "alternate" and l.type == "application/opds-publication+json" for l in links)
        assert any("/acquisition" in l.rel for l in links)

    def test_provider_without_url_is_skipped(self):
        record = _record(
            key="/works/OL7W",
            title="Book",
            editions={
                "docs": [
                    {
                        "key": "/books/OL7M",
                        "title": "Edition",
                        "providers": [{"provider_name": "ia", "access": "borrow", "format": "web", "url": None}],
                    }
                ]
            },
        )
        assert len(record.links()) == 3

    def test_librivox_record_adds_fallback_audio_link_when_no_audio_links_exist(self):
        record = _record(
            key="/works/OL8W",
            title="Book",
            id_librivox=["12345"],
            editions={"docs": [{"key": "/books/OL8M", "title": "Edition", "providers": []}]},
        )

        links = record.links()
        fallback = next(l for l in links if l.title == "LibriVox")
        assert fallback.href == "https://librivox.org/12345"
        assert fallback.type == "text/html"

    def test_self_link_uses_opds_base_url_when_set(self):
        original = OpenLibraryDataProvider.OPDS_BASE_URL
        OpenLibraryDataProvider.OPDS_BASE_URL = "https://opds.example.org"
        try:
            links = _record(key="/works/OL8W", title="Book").links()
            self_link = next(l for l in links if l.rel == "self")
            assert self_link.href == "https://opds.example.org/works/OL8W"
        finally:
            OpenLibraryDataProvider.OPDS_BASE_URL = original

    def test_self_link_falls_back_to_base_url_opds(self):
        original = OpenLibraryDataProvider.OPDS_BASE_URL
        OpenLibraryDataProvider.OPDS_BASE_URL = None
        try:
            links = _record(key="/works/OL9W", title="Book").links()
            self_link = next(l for l in links if l.rel == "self")
            assert self_link.href == "https://openlibrary.org/opds/works/OL9W"
        finally:
            OpenLibraryDataProvider.OPDS_BASE_URL = original


class TestIaAlternateBuilder:
    def test_ia_alternate_href_format(self):
        link = _build_ia_alternate_link(_edition(key="/books/OL1M", ia=["abc123"]))
        assert link.href == "https://archive.org/services/loans/loan/?action=webpub&identifier=abc123&opds=1"

    def test_ia_alternate_rel(self):
        link = _build_ia_alternate_link(_edition(key="/books/OL1M", ia=["abc123"]))
        assert link.rel == "alternate"

    def test_ia_alternate_type(self):
        link = _build_ia_alternate_link(_edition(key="/books/OL1M", ia=["abc123"]))
        assert link.type == "application/opds-publication+json"

    def test_ia_alternate_title(self):
        link = _build_ia_alternate_link(_edition(key="/books/OL1M", ia=["abc123"]))
        assert link.title == "Internet Archive"

    def test_ia_alternate_authenticate_property(self):
        link = _build_ia_alternate_link(_edition(key="/books/OL1M", ia=["abc123"]))
        auth = link.properties["authenticate"]
        assert auth["href"] == "https://archive.org/services/loans/loan/?action=authentication_document"
        assert auth["type"] == "application/opds-authentication+json"


class TestExternalAcquisitionBuilder:
    def test_rel_uses_access(self):
        link = _build_external_acquisition_link(
            _edition(key="/books/OL1M"),
            _provider(url="https://example.org", access="borrow"),
        )
        assert link.rel == "http://opds-spec.org/acquisition/borrow"

    def test_rel_fallback_when_access_missing(self):
        link = _build_external_acquisition_link(
            _edition(key="/books/OL1M"),
            _provider(url="https://example.org"),
        )
        assert link.rel == "http://opds-spec.org/acquisition"

    @pytest.mark.parametrize(
        "ol_format,mime",
        [
            ("web", "text/html"),
            ("pdf", "application/pdf"),
            ("epub", "application/epub+zip"),
            ("audio", "audio/mpeg"),
        ],
    )
    def test_type_mapped_from_format(self, ol_format: str, mime: str):
        link = _build_external_acquisition_link(
            _edition(key="/books/OL1M"),
            _provider(url="https://example.org", format=ol_format),
        )
        assert link.type == mime

    def test_type_none_when_no_format(self):
        link = _build_external_acquisition_link(_edition(key="/books/OL1M"), _provider(url="https://example.org"))
        assert link.type is None

    def test_availability_from_ebook_access(self):
        available = _build_external_acquisition_link(
            _edition(key="/books/OL1M", ebook_access="public"),
            _provider(url="https://example.org"),
        )
        unavailable = _build_external_acquisition_link(
            _edition(key="/books/OL2M", ebook_access="printdisabled"),
            _provider(url="https://example.org"),
        )
        assert available.properties["availability"] == "available"
        assert unavailable.properties["availability"] == "unavailable"

    @pytest.mark.parametrize(
        "status,expected",
        [
            ("borrow_available", "available"),
            ("open", "available"),
            ("borrow_unavailable", "unavailable"),
            ("private", "unavailable"),
            ("error", "unavailable"),
        ],
    )
    def test_availability_from_status(self, status: str, expected: str):
        link = _build_external_acquisition_link(
            _edition(key="/books/OL1M", availability={"status": status}),
            _provider(url="https://example.org"),
        )
        assert link.properties["availability"] == expected

    def test_status_overrides_ebook_access(self):
        link = _build_external_acquisition_link(
            _edition(key="/books/OL1M", ebook_access="public", availability={"status": "borrow_unavailable"}),
            _provider(url="https://example.org"),
        )
        assert link.properties["availability"] == "available"

    def test_provider_name_set_as_title(self):
        link = _build_external_acquisition_link(
            _edition(key="/books/OL1M"),
            _provider(url="https://example.org", provider_name="Standard Ebooks"),
        )
        assert link.title == "Standard Ebooks"

    def test_price_parsing_valid(self):
        link = _build_external_acquisition_link(
            _edition(key="/books/OL1M"),
            _provider(url="https://example.org", price="9.99 USD"),
        )
        assert link.properties["price"] == {"value": 9.99, "currency": "USD"}

    def test_price_without_currency_ignored(self):
        link = _build_external_acquisition_link(
            _edition(key="/books/OL1M"),
            _provider(url="https://example.org", price="9.99"),
        )
        assert "price" not in link.properties

    def test_price_invalid_amount_ignored(self):
        link = _build_external_acquisition_link(
            _edition(key="/books/OL1M"),
            _provider(url="https://example.org", price="free USD"),
        )
        assert "price" not in link.properties

    def test_no_price_no_price_property(self):
        link = _build_external_acquisition_link(_edition(key="/books/OL1M"), _provider(url="https://example.org"))
        assert "price" not in link.properties

    def test_web_buy_link_omits_availability_and_indirect_acquisition(self):
        link = _build_external_acquisition_link(
            _edition(key="/books/OL1M", ebook_access="public", availability={"status": "borrow_unavailable"}),
            _provider(
                url="https://bookstore.example.org/item",
                access="buy",
                format="web",
                provider_name="Bookstore",
            ),
        )
        assert link.rel == "http://opds-spec.org/acquisition/open-access"
        assert "availability" not in link.properties
        assert "indirectAcquisition" not in link.properties


class TestAcquisitionDispatch:
    def test_raises_value_error_when_url_missing(self):
        with pytest.raises(ValueError):
            ol_acquisition_to_opds_links(_edition(key="/books/OL1M"), _provider(url=None))

    @patch("pyopds2_openlibrary._build_ia_alternate_link")
    def test_ia_provider_dispatches_to_ia_builder(self, mock_builder):
        expected = MagicMock()
        mock_builder.return_value = expected
        links = ol_acquisition_to_opds_links(
            _edition(key="/books/OL1M", ia=["ia-id"]),
            _provider(url="https://archive.org/details/ia-id", provider_name="ia"),
        )
        mock_builder.assert_called_once()
        assert links == [expected]

    @patch("pyopds2_openlibrary._build_external_acquisition_link")
    def test_non_ia_provider_dispatches_external_builder(self, mock_builder):
        expected = MagicMock()
        mock_builder.return_value = expected
        links = ol_acquisition_to_opds_links(
            _edition(key="/books/OL1M", ia=["ia-id"]),
            _provider(url="https://example.org", provider_name="standardebooks", format="epub"),
        )
        mock_builder.assert_called_once()
        assert links == [expected]

    @patch("pyopds2_openlibrary._build_external_acquisition_link")
    def test_web_buy_dispatches_external_builder(self, mock_builder):
        expected = MagicMock()
        mock_builder.return_value = expected
        links = ol_acquisition_to_opds_links(
            _edition(key="/books/OL1M"),
            _provider(url="https://bookstore.example.org/item", format="web", access="buy"),
        )
        mock_builder.assert_called_once()
        assert links == [expected]

    @patch("pyopds2_openlibrary._build_external_acquisition_link")
    def test_web_non_buy_is_filtered_out(self, mock_builder):
        links = ol_acquisition_to_opds_links(
            _edition(key="/books/OL1M"),
            _provider(url="https://example.org/read", format="web", access="borrow"),
        )
        mock_builder.assert_not_called()
        assert links == []


class TestImages:
    def test_cover_image_link_present(self):
        links = _record(key="/works/OL1W", title="Book", cover_i=123).images()
        assert links is not None
        assert links[0].href == "https://covers.openlibrary.org/b/id/123-L.jpg"

    def test_no_cover_returns_none(self):
        assert _record(key="/works/OL1W", title="Book").images() is None

    def test_a_cover_the_archive_keeps_leads_with_its_address_there(self):
        links = _record(
            key="/works/OL1W", title="Book", cover_i=12622149, cover_width=1000, cover_height=1500,
        ).images()
        assert [link.href for link in links] == [
            "https://archive.org/download/l_covers_0012/l_covers_0012_62.zip/0012622149-L.jpg",
            "https://covers.openlibrary.org/b/id/12622149-L.jpg",
        ]
        assert [(link.rel, link.width, link.height) for link in links] == [("cover", 333, 500)] * 2

    def test_the_archive_address_is_the_id_in_its_million_and_its_ten_thousand(self):
        from pyopds2_openlibrary import archived_cover_href
        assert archived_cover_href(8000000) == (
            "https://archive.org/download/l_covers_0008/l_covers_0008_00.zip/0008000000-L.jpg"
        )
        assert archived_cover_href(8231856, "M") == (
            "https://archive.org/download/m_covers_0008/m_covers_0008_23.zip/0008231856-M.jpg"
        )

    def test_a_cover_outside_the_regular_zips_has_the_covers_server_alone(self):
        from pyopds2_openlibrary import _ARCHIVED_COVERS_END, archived_cover_href
        for cover_id in (123, 7999999, _ARCHIVED_COVERS_END, 20000000):
            assert archived_cover_href(cover_id) is None
            links = _record(key="/works/OL1W", title="Book", cover_i=cover_id).images()
            assert [link.href for link in links] == [f"https://covers.openlibrary.org/b/id/{cover_id}-L.jpg"]

    def test_edition_cover_preferred_over_work_cover(self):
        links = _record(
            key="/works/OL1W",
            title="Book",
            cover_i=111,
            editions={"docs": [{"key": "/books/OL1M", "title": "Edition", "cover_i": 222}]},
        ).images()
        assert links[0].href.endswith("/222-L.jpg")

    def test_dimensions_are_those_of_the_large_rendition(self):
        # Solr reports the 443x685 original; covers.openlibrary.org serves
        # the -L rendition scaled to fit 500x500, i.e. 323x500.
        link = _record(
            key="/works/OL1W", title="Book", cover_i=10580435, cover_width=443, cover_height=685,
        ).images()[0]
        assert (link.width, link.height) == (323, 500)
        dumped = link.model_dump(exclude_none=True)
        assert dumped["width"] == 323 and dumped["height"] == 500

    def test_dimensions_reach_the_serialized_publication(self):
        pub = _record(
            key="/works/OL1W", title="Book", cover_i=1, cover_width=2676, cover_height=4358,
        ).to_publication().model_dump(exclude_none=True)
        assert pub["images"][0]["width"] == 307
        assert pub["images"][0]["height"] == 500

    def test_small_original_is_not_upscaled(self):
        link = _record(key="/works/OL1W", title="Book", cover_i=1, cover_width=300, cover_height=450).images()[0]
        assert (link.width, link.height) == (300, 450)

    def test_landscape_original_is_bounded_by_width(self):
        link = _record(key="/works/OL1W", title="Book", cover_i=1, cover_width=1000, cover_height=400).images()[0]
        assert (link.width, link.height) == (500, 200)

    @pytest.mark.parametrize(
        "dims",
        [
            {},
            {"cover_width": 443},
            {"cover_height": 685},
            {"cover_width": 0, "cover_height": 685},
            {"cover_width": -1, "cover_height": 685},
        ],
    )
    def test_unknown_dimensions_are_omitted(self, dims):
        link = _record(key="/works/OL1W", title="Book", cover_i=1, **dims).images()[0]
        dumped = link.model_dump(exclude_none=True)
        assert "width" not in dumped and "height" not in dumped

    def test_edition_dimensions_used_with_edition_cover(self):
        link = _record(
            key="/works/OL1W",
            title="Book",
            cover_i=111,
            cover_width=443,
            cover_height=685,
            editions={"docs": [{
                "key": "/books/OL1M", "title": "Edition",
                "cover_i": 222, "cover_width": 1033, "cover_height": 1500,
            }]},
        ).images()[0]
        assert link.href.endswith("/222-L.jpg")
        assert (link.width, link.height) == (344, 500)


class TestFitCoverSize:
    """Mirror of coverlib.resize_image, checked against sizes actually served."""

    @pytest.mark.parametrize(
        "original, box, expected",
        [
            ((443, 685), (500, 500), (323, 500)),
            ((434, 685), (500, 500), (316, 500)),
            ((443, 685), (180, 360), (180, 278)),
            ((434, 685), (180, 360), (180, 284)),
            ((434, 685), (116, 58), (36, 58)),
            ((500, 500), (500, 500), (500, 500)),
            ((1, 100000), (500, 500), (1, 500)),
        ],
    )
    def test_matches_covers_server(self, original, box, expected):
        assert openlibrary._fit_cover_size(*original, box) == expected

    def test_unknown_returns_none(self):
        assert openlibrary._fit_cover_size(None, 685) is None
        assert openlibrary._fit_cover_size(443, None) is None
        assert openlibrary._fit_cover_size(0, 0) is None


class TestMetadata:
    def test_title_prefers_edition(self):
        metadata = _record(
            key="/works/OL1W",
            title="Work",
            editions={"docs": [{"key": "/books/OL1M", "title": "Edition"}]},
        ).metadata()
        assert metadata.title == "Edition"

    def test_title_falls_back_to_work(self):
        metadata = _record(key="/works/OL1W", title="Work").metadata()
        assert metadata.title == "Work"

    def test_title_falls_back_to_untitled(self):
        metadata = _record(key="/works/OL1W", title=None).metadata()
        assert metadata.title == "Untitled"

    def test_authors_with_keys_include_author_link(self):
        metadata = _record(
            key="/works/OL1W",
            title="Book",
            author_name=["Author"],
            author_key=["OL123A"],
        ).metadata()
        assert metadata.author is not None
        assert metadata.author[0].links[0].href == "https://openlibrary.org/authors/OL123A"

    def test_authors_with_keys_include_opds_author_link(self):
        original = OpenLibraryDataProvider.OPDS_BASE_URL
        OpenLibraryDataProvider.OPDS_BASE_URL = "https://example.org/opds"
        try:
            metadata = _record(
                key="/works/OL1W",
                title="Book",
                author_name=["Author"],
                author_key=["OL123A"],
            ).metadata()
            assert metadata.author is not None
            assert metadata.author[0].links is not None
            assert len(metadata.author[0].links) == 3
            assert metadata.author[0].links[1].href == "https://example.org/opds/authors/OL123A"
            assert metadata.author[0].links[1].type == "application/opds+json"
        finally:
            OpenLibraryDataProvider.OPDS_BASE_URL = original

    def test_authors_with_keys_include_a_portrait_link_by_author_id(self):
        # Spelled from the author key, so a search result pictures its
        # authors without a request per author; default=false makes a missing
        # photo a 404 rather than a blank image.
        metadata = _record(
            key="/works/OL1W",
            title="Book",
            author_name=["Author", "Other"],
            author_key=["OL123A", "OL456A"],
        ).metadata()
        assert metadata.author is not None
        portraits = [
            [l for l in a.links if l.rel == "https://openlibrary.org/opds/rel/portrait"]
            for a in metadata.author
        ]
        assert [[l.href for l in p] for p in portraits] == [
            ["https://covers.openlibrary.org/a/olid/OL123A-L.jpg?default=false"],
            ["https://covers.openlibrary.org/a/olid/OL456A-L.jpg?default=false"],
        ]
        assert all(p[0].type == "image/jpeg" for p in portraits)

    def test_authors_without_keys_name_only(self):
        metadata = _record(key="/works/OL1W", title="Book", author_name=["Author"], author_key=None).metadata()
        assert metadata.author is not None
        assert metadata.author[0].name == "Author"
        assert metadata.author[0].links is None

    def test_no_authors_returns_none(self):
        metadata = _record(key="/works/OL1W", title="Book", author_name=None, author_key=None).metadata()
        assert metadata.author is None

    @patch("pyopds2_openlibrary.fetch_languages_map", return_value={"eng": "en"})
    def test_language_conversion(self, _):
        metadata = _record(key="/works/OL1W", title="Book", language=["eng"]).metadata()
        assert metadata.language == ["en"]

    def test_number_of_pages_from_number_of_pages_median(self):
        metadata = _record(key="/works/OL1W", title="Book", number_of_pages_median=321).metadata()
        assert metadata.numberOfPages == 321

    def test_description_fallback_edition_then_work(self):
        from_edition = _record(
            key="/works/OL1W",
            title="Book",
            description="Work desc",
            editions={"docs": [{"key": "/books/OL1M", "title": "Edition", "description": "Edition desc"}]},
        ).metadata()
        from_work = _record(key="/works/OL1W", title="Book", description="Work desc").metadata()
        assert from_edition.description == "<p>Edition desc</p>"
        assert from_work.description == "<p>Work desc</p>"

    def test_description_does_not_fallback_to_work_when_edition_missing_description(self):
        metadata = _record(
            key="/works/OL1W",
            title="Book",
            description="Work desc",
            editions={"docs": [{"key": "/books/OL1M", "title": "Edition", "description": None}]},
        ).metadata()
        assert metadata.description is None


class TestFormatAndLanguageHelpers:
    @pytest.mark.parametrize(
        "ol_format,mime",
        [
            ("epub", "application/epub+zip"),
            ("pdf", "application/pdf"),
            ("daisy", "application/daisy+zip"),
            ("djvu", "image/vnd.djvu"),
            ("mobi", "application/x-mobipocket-ebook"),
            ("txt", "text/plain"),
            ("web", "text/html"),
            ("audio", "audio/mpeg"),
        ],
    )
    def test_each_format_mapped(self, ol_format: str, mime: str):
        assert map_ol_format_to_mime(ol_format) == mime

    def test_unknown_format_returns_octet_stream(self):
        assert map_ol_format_to_mime("unknown") == "application/octet-stream"


class TestGetRetryLogic:
    @staticmethod
    def _response(status_code: int, headers: dict[str, str] | None = None) -> httpx.Response:
        return httpx.Response(status_code=status_code, headers=headers or {}, request=httpx.Request("GET", "https://example.org"))

    @patch("pyopds2_openlibrary._get_http_client")
    def test_returns_response_on_first_successful_request(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        response = self._response(200)
        mock_get.get.return_value = response

        result = openlibrary._get("https://example.org")

        assert result is response
        mock_get.get.assert_called_once()

    @pytest.mark.parametrize("status_code", [500, 502, 503, 504])
    @patch("pyopds2_openlibrary._get_http_client")
    def test_retries_transient_http_errors_and_eventually_succeeds(self, mock_get_client, status_code: int):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        mock_get.get.side_effect = [self._response(status_code), self._response(200)]

        result = openlibrary._get("https://example.org")

        assert result.status_code == 200
        assert mock_get.get.call_count == 2

    @patch("pyopds2_openlibrary._time.sleep")
    @patch("pyopds2_openlibrary._get_http_client")
    def test_retry_after_is_capped(self, mock_get_client, mock_sleep):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        mock_get.get.side_effect = [
            self._response(429, {"Retry-After": "1000"}),
            self._response(200),
        ]

        result = openlibrary._get("https://example.org")

        assert result.status_code == 200
        # A large Retry-After must be clamped to the cap, not honored literally.
        mock_sleep.assert_any_call(openlibrary._RETRY_AFTER_MAX)

    @patch("pyopds2_openlibrary._get_http_client")
    def test_persistent_5xx_raises_after_retries_exhausted(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        mock_get.get.side_effect = [self._response(500), self._response(502), self._response(503)]

        with pytest.raises(httpx.HTTPStatusError):
            openlibrary._get("https://example.org")

        assert mock_get.get.call_count == 3

    @patch("pyopds2_openlibrary._get_http_client")
    def test_404_raises_without_retry(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        mock_get.get.return_value = self._response(404)

        with pytest.raises(httpx.HTTPStatusError):
            openlibrary._get("https://example.org")

        mock_get.get.assert_called_once()

    @patch("pyopds2_openlibrary._get_http_client")
    def test_transport_error_retries_then_raises(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        mock_get.get.side_effect = [httpx.TransportError("boom"), httpx.TransportError("boom"), httpx.TransportError("boom")]

        with pytest.raises(httpx.TransportError):
            openlibrary._get("https://example.org")

        assert mock_get.get.call_count == 3

    @patch("pyopds2_openlibrary._get_http_client")
    def test_transport_error_still_retries_until_last_attempt(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        mock_get.get.side_effect = [httpx.TransportError("boom"), httpx.TransportError("boom"), self._response(200)]

        result = openlibrary._get("https://example.org")

        assert result.status_code == 200
        assert mock_get.get.call_count == 3

    @patch("pyopds2_openlibrary._get_http_client")
    def test_known_marc_code_to_iso_code(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        _reset_languages_map_cache()
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = [
            {"key": "/languages/eng", "identifiers": {"iso_639_1": ["en"]}},
        ]
        mock_get.get.return_value = resp
        assert marc_language_to_iso_639_1("eng") == "en"

    @patch("pyopds2_openlibrary._get_http_client")
    def test_unknown_marc_code_returns_none(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        _reset_languages_map_cache()
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = [
            {"key": "/languages/eng", "identifiers": {"iso_639_1": ["en"]}},
        ]
        mock_get.get.return_value = resp
        assert marc_language_to_iso_639_1("fra") is None

    @patch("pyopds2_openlibrary._get_http_client")
    def test_iso_639_1_to_marc_reverse_lookup(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        _reset_languages_map_cache()
        openlibrary._iso_to_marc_cache.clear()
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = [
            {"key": "/languages/eng", "identifiers": {"iso_639_1": ["en"]}},
            {"key": "/languages/fre", "identifiers": {"iso_639_1": ["fr"]}},
        ]
        mock_get.get.return_value = resp
        assert iso_639_1_to_marc("en") == "eng"
        assert iso_639_1_to_marc("fr") == "fre"
        assert iso_639_1_to_marc("eng") == "eng"
        assert iso_639_1_to_marc("zz") is None

    @patch("pyopds2_openlibrary._get_http_client")
    def test_languages_without_iso_639_1_skipped(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        _reset_languages_map_cache()
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = [
            {"key": "/languages/eng", "identifiers": {"iso_639_1": ["en"]}},
            {"key": "/languages/fra", "identifiers": {}},
            {"key": "/languages/deu", "identifiers": None},
        ]
        mock_get.get.return_value = resp
        mapping = fetch_languages_map()
        assert mapping == {"eng": "en"}

    @patch("pyopds2_openlibrary._get_http_client")
    def test_fetch_languages_map_cache_prevents_second_http_call(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        _reset_languages_map_cache()
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = [{"key": "/languages/eng", "identifiers": {"iso_639_1": ["en"]}}]
        mock_get.get.return_value = resp
        first = fetch_languages_map()
        second = fetch_languages_map()
        assert first == second == {"eng": "en"}
        assert mock_get.get.call_count == 1

    @patch("pyopds2_openlibrary._get_http_client")
    def test_fetch_languages_map_failure_returns_previous_cache(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        _reset_languages_map_cache()
        cached = {"eng": "en"}
        openlibrary._languages_map_cache = cached
        openlibrary._languages_map_fetched_at = 0.0

        mock_get.get.side_effect = httpx.TransportError("boom")

        with patch("pyopds2_openlibrary._time.monotonic", return_value=openlibrary._LANGUAGES_MAP_TTL + 1):
            mapping = fetch_languages_map()

        assert mapping is cached
        assert mock_get.get.call_count == 3


class TestPriceParsing:
    def test_valid_price(self):
        assert _parse_price_amount("9.99 USD") == 9.99

    def test_zero_price(self):
        assert _parse_price_amount("0.00 USD") == 0.0

    def test_invalid_price(self):
        assert _parse_price_amount("free") is None

    def test_empty_string(self):
        assert _parse_price_amount("") is None

    def test_none(self):
        assert _parse_price_amount(None) is None


class TestFilterHelpers:
    def test_has_acquisition_options_true_with_providers_with_urls(self):
        record = _record_with_edition_providers(_provider(url="https://example.org/book", format="epub"))
        assert _has_acquisition_options(record) is True

    def test_has_acquisition_options_no_edition_false(self):
        assert _has_acquisition_options(_record(key="/works/OL1W", title="Book")) is False

    def test_has_acquisition_options_providers_no_urls_false(self):
        record = _record_with_edition_providers(_provider(url=None), _provider(url=None))
        assert _has_acquisition_options(record) is False

    def test_is_currently_available_public_true(self):
        record = _record(
            key="/works/OL1W",
            title="Book",
            editions={"docs": [{"key": "/books/OL1M", "title": "Ed", "cover_i": 123, "ebook_access": "public", "providers": [{"url": "https://x", "format": "epub"}]}]},
        )
        assert _is_currently_available(record) is True

    def test_is_currently_available_status_borrow_unavailable_false(self):
        record = _record(
            key="/works/OL1W",
            title="Book",
            editions={"docs": [{"key": "/books/OL1M", "title": "Ed", "cover_i": 123, "availability": {"status": "borrow_unavailable"}, "providers": [{"url": "https://x", "format": "epub"}]}]},
        )
        assert _is_currently_available(record) is False

    def test_is_currently_available_status_borrow_available_true(self):
        record = _record(
            key="/works/OL1W",
            title="Book",
            editions={"docs": [{"key": "/books/OL1M", "title": "Ed", "cover_i": 123, "availability": {"status": "borrow_available"}, "providers": [{"url": "https://x", "format": "epub"}]}]},
        )
        assert _is_currently_available(record) is True

    def test_is_currently_available_no_edition_false(self):
        assert _is_currently_available(_record(key="/works/OL1W", title="Book")) is False

    def test_has_buyable_provider_paid_true(self):
        assert _has_buyable_provider(_record_with_edition_providers(_provider(price="9.99 USD"))) is True

    def test_has_buyable_provider_zero_false(self):
        assert _has_buyable_provider(_record_with_edition_providers(_provider(price="0.00 USD"))) is False

    def test_has_buyable_provider_no_providers_false(self):
        record = _record(
            key="/works/OL1W",
            title="Book",
            editions={"docs": [{"key": "/books/OL1M", "title": "Ed", "providers": []}]},
        )
        assert _has_buyable_provider(record) is False

    @staticmethod
    def _record_with_acquisitions(*rows: dict) -> OpenLibraryDataRecord:
        return _record(
            key="/works/OL1W",
            title="Book",
            editions={"docs": [{
                "key": "/books/OL1M", "title": "Ed", "ia": ["book-2026"], "ebook_access": "public",
                "providers": [], "opds_acquisitions": list(rows),
            }]},
        )

    _IA_ROW = {
        "rel": "http://opds-spec.org/acquisition/open-access",
        "href": "https://archive.org/download/book-2026/book-2026.epub",
        "type": "application/epub+zip", "provider_name": "ia",
    }

    @staticmethod
    def _sale_row(value: float) -> dict:
        return {
            "rel": "http://opds-spec.org/acquisition/buy",
            "href": "https://www.betterworldbooks.com/purchase/9798995425007",
            "type": "text/html", "provider_name": "betterworldbooks",
            "properties": {"price": {"value": value, "currency": "USD"}},
        }

    def test_has_buyable_provider_reads_a_harvested_sale(self):
        # Vanishing Culture: free at the Archive, $1.01 at Better World
        # Books, and the price only in ``opds_acquisitions``.
        record = self._record_with_acquisitions(self._IA_ROW, self._sale_row(1.01))
        assert _has_buyable_provider(record) is True

    def test_has_buyable_provider_harvested_sale_at_nothing_false(self):
        assert _has_buyable_provider(self._record_with_acquisitions(self._IA_ROW, self._sale_row(0))) is False

    def test_has_buyable_provider_free_alone_false(self):
        assert _has_buyable_provider(self._record_with_acquisitions(self._IA_ROW)) is False

    @pytest.mark.parametrize(
        "value,rank",
        [
            ("public", 3),
            ("borrowable", 2),
            ("printdisabled", 1),
            ("no_ebook", 0),
            ("unknown", 0),
        ],
    )
    def test_ebook_access_rank_values(self, value: str, rank: int):
        assert _ebook_access_rank(value) == rank


class TestResolvePreferredEdition:
    @patch("pyopds2_openlibrary.fetch_languages_map", return_value={"eng": "en", "fre": "fr"})
    @patch("pyopds2_openlibrary._get_http_client")
    def test_returns_matching_edition(self, mock_get_client, _):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        single = MagicMock()
        single.raise_for_status.return_value = None
        single.json.return_value = {
            "docs": [
                {
                    "author_name": ["Preferred Author"],
                    "author_key": ["OLPA"],
                    "editions": {
                        "docs": [
                            {
                                "key": "/books/OL999M",
                                "title": "Preferred",
                                "language": ["en"],
                                "providers": [{"url": "https://example.org/book"}],
                            }
                        ]
                    },
                }
            ]
        }
        mock_get.get.return_value = single
        resolved = _resolve_preferred_edition("/works/OL1W", "eng", ["key", "title", "providers"])
        assert resolved is not None
        assert resolved.edition.key == "/books/OL999M"

    @patch("pyopds2_openlibrary.fetch_languages_map", return_value={"eng": "en", "fre": "fr"})
    @patch("pyopds2_openlibrary._get_http_client")
    def test_returns_none_when_no_language_match(self, mock_get_client, _):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        first = MagicMock()
        first.raise_for_status.return_value = None
        first.json.return_value = {"docs": []}
        second = MagicMock()
        second.raise_for_status.return_value = None
        second.json.return_value = {
            "entries": [
                {"key": "/books/OL999M", "languages": [{"key": "/languages/fra"}]},
            ]
        }
        mock_get.get.side_effect = [first, second]
        assert _resolve_preferred_edition("/works/OL1W", "eng", ["key"]) is None

    @patch("pyopds2_openlibrary._get_http_client")
    def test_returns_none_on_http_failure(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        mock_get.get.side_effect = Exception("boom")
        assert _resolve_preferred_edition("/works/OL1W", "eng", ["key"]) is None

    @patch("pyopds2_openlibrary.fetch_languages_map", return_value={"eng": "en", "fre": "fr"})
    @patch("pyopds2_openlibrary._get_http_client")
    def test_author_data_populated_from_preferred_edition_search(self, mock_get_client, _):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        single = MagicMock()
        single.raise_for_status.return_value = None
        single.json.return_value = {
            "docs": [
                {
                    "author_name": ["Localized Name"],
                    "author_key": ["OLLOCAL"],
                    "editions": {"docs": [{"key": "/books/OL111M", "title": "Localized", "cover_i": 123, "language": ["en"], "providers": [{"url": "https://x", "format": "epub"}]}]},
                }
            ]
        }
        mock_get.get.return_value = single
        resolved = _resolve_preferred_edition("/works/OL1W", "eng", ["key", "title", "providers"])
        assert resolved.author_name == ["Localized Name"]
        assert resolved.author_key == ["OLLOCAL"]

    @patch("pyopds2_openlibrary.fetch_languages_map", return_value={"eng": "en", "fre": "fr"})
    @patch("pyopds2_openlibrary._get_http_client")
    def test_falls_back_to_two_call_strategy_when_single_call_mismatches(self, mock_get_client, _):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        first = MagicMock()
        first.raise_for_status.return_value = None
        first.json.return_value = {
            "docs": [
                {
                    "editions": {
                        "docs": [
                            {
                                "key": "/books/OLFRA",
                                "title": "French",
                                "language": ["fr"],
                                "ebook_access": "public",
                            }
                        ]
                    },
                }
            ]
        }
        second = MagicMock()
        second.raise_for_status.return_value = None
        second.json.return_value = {"entries": [{"key": "/books/OLENG", "languages": [{"key": "/languages/eng"}]}]}
        third = MagicMock()
        third.raise_for_status.return_value = None
        third.json.return_value = {
            "docs": [
                {
                    "author_name": ["Fallback Author"],
                    "author_key": ["OLFALL"],
                    "editions": {
                        "docs": [
                            {
                                "key": "/books/OLENG",
                                "title": "English",
                                "language": ["en"],
                                "providers": [{"url": "https://en.example", "format": "epub"}],
                            }
                        ]
                    },
                }
            ]
        }
        mock_get.get.side_effect = [first, second, third]
        resolved = _resolve_preferred_edition("/works/OL1W", "eng", ["key", "title", "providers"])
        assert resolved is not None
        assert resolved.edition.key == "/books/OLENG"


class TestAvailabilityFacetPrimitive:
    def test_all_modes_included_by_default(self):
        links = _build_availability_links(mode="everything", href_fn=lambda m: f"/search?mode={m}")
        assert [l["title"] for l in links] == ["Everything", "Open Access", "Borrow", "Buy"]

    def test_active_mode_gets_self_rel(self):
        links = _build_availability_links(mode="ebooks", href_fn=lambda m: f"/search?mode={m}")
        ebooks = next(l for l in links if l["title"] == "Borrow")
        assert has_rel(ebooks, "self")

    def test_inactive_modes_carry_only_the_group_rel(self):
        links = _build_availability_links(mode="ebooks", href_fn=lambda m: f"/search?mode={m}")
        non_active = [l for l in links if l["title"] != "Borrow"]
        assert all(l["rel"] == REL_FACET_AVAILABILITY for l in non_active)

    def test_custom_labels_applied(self):
        links = _build_availability_links(
            mode="everything",
            href_fn=lambda m: f"/search?mode={m}",
            labels={"everything": "Everything", "ebooks": "Borrowable"},
        )
        assert links[0]["title"] == "Everything"
        assert links[2]["title"] == "Borrowable"

    def test_counts_added_as_number_of_items(self):
        links = _build_availability_links(
            mode="everything",
            href_fn=lambda m: f"/search?mode={m}",
            counts={"everything": 10, "ebooks": 4},
        )
        assert links[0]["properties"]["numberOfItems"] == 10
        assert links[2]["properties"]["numberOfItems"] == 4

    def test_exclude_removes_modes(self):
        links = _build_availability_links(
            mode="everything",
            href_fn=lambda m: f"/search?mode={m}",
            exclude={"buyable"},
        )
        assert len(links) == 3
        assert all(l["title"] != "Buy" for l in links)


class TestFacetBuilders:
    def test_build_facets_returns_availability_group(self):
        facets = build_facets(base_url="https://example.org/opds", query="cats")
        assert len(facets) == 4
        assert facets[0]["metadata"]["title"] == "Access"
        assert facets[1]["metadata"]["title"] == "Language"
        assert facets[2]["metadata"]["title"] == "Format"
        assert facets[3]["metadata"]["title"] == "Accessibility"

    def test_build_facets_availability_links_titles(self):
        facets = build_facets(base_url="https://example.org/opds", query="cats")
        titles = [l["title"] for l in facets[0]["links"]]
        assert titles == ["Everything", "Open Access", "Borrow", "Buy"]
        
        # Check Access facet exists and has correct links
        access_titles = [l["title"] for l in facets[3]["links"]]
        assert access_titles == ["General", "Print Disabled"]

    def test_build_facets_media_type_links_titles(self):
        facets = build_facets(base_url="https://example.org/opds", query="cats", media_type="ebook")
        titles = [l["title"] for l in facets[2]["links"]]
        assert titles == ["All", "Books", "Audiobooks"]
        active = next(l for l in facets[2]["links"] if l["title"] == "Books")
        assert has_rel(active, "self")

    def test_build_facets_active_availability_has_self_rel(self):
        facets = build_facets(base_url="https://example.org/opds", query="cats", mode="open_access")
        active = next(l for l in facets[0]["links"] if l["title"] == "Open Access")
        assert has_rel(active, "self")

    def test_build_facets_number_of_items_and_language_param(self):
        counts = {"everything": 100, "ebooks": 80, "open_access": 30, "buyable": None}
        facets = build_facets(
            base_url="https://example.org/opds",
            query="cats",
            sort="new",
            mode="everything",
            title="Curated",
            total=123,
            availability_counts=counts,
        )
        availability_links = {l["title"]: l for l in facets[0]["links"]}
        assert availability_links["Everything"]["properties"]["numberOfItems"] == 100
        assert availability_links["Borrow"]["properties"]["numberOfItems"] == 80
        assert availability_links["Open Access"]["properties"]["numberOfItems"] == 30
        assert "properties" not in availability_links["Buy"]
        for link in facets[0]["links"]:
            parsed = parse_qs(urlparse(link["href"]).query)
            assert parsed.get("language") is None
            assert parsed.get("query") == ["cats"]
            assert parsed.get("title") == ["Curated"]

    def test_build_facets_availability_links_point_to_search(self):
        facets = build_facets(base_url="https://example.org/opds", query="cats")
        assert all("/search?" in l["href"] for l in facets[0]["links"])

    def test_build_home_facets_returns_availability_only(self):
        facets = OpenLibraryDataProvider.build_home_facets(base_url="https://example.org/opds", mode="everything")
        assert len(facets) == 4
        assert facets[0]["metadata"]["title"] == "Access"
        assert facets[1]["metadata"]["title"] == "Language"
        assert facets[2]["metadata"]["title"] == "Format"
        assert facets[3]["metadata"]["title"] == "Accessibility"

    def test_build_home_facets_uses_home_labels(self):
        facets = OpenLibraryDataProvider.build_home_facets(base_url="https://example.org/opds", mode="everything")
        assert [l["title"] for l in facets[0]["links"]] == ["Everything", "Open Access", "Borrow"]

    def test_build_home_facets_excludes_buyable(self):
        facets = OpenLibraryDataProvider.build_home_facets(base_url="https://example.org/opds", mode="everything")
        assert len(facets[0]["links"]) == 3

    def test_build_home_facets_links_point_to_root_mode(self):
        facets = OpenLibraryDataProvider.build_home_facets(base_url="https://example.org/opds", mode="ebooks")
        assert all("/search" not in l["href"] for l in facets[0]["links"])
        everything = next(l for l in facets[0]["links"] if l["title"] == "Everything")
        assert everything["href"] == "https://example.org/opds/"


class TestHomeFeed:
    def test_home_page_href_builds_expected_params(self):
        assert OpenLibraryDataProvider._home_page_href("https://example.org/opds", "everything", None, 1) == "https://example.org/opds/"
        assert OpenLibraryDataProvider._home_page_href("https://example.org/opds", "open_access", "en", 3) == (
            "https://example.org/opds/?mode=open_access&language=en&page=3"
        )

    def test_home_groups_config_uses_mode_filter(self):
        everything_groups = OpenLibraryDataProvider._home_groups_config("everything")
        open_access_groups = OpenLibraryDataProvider._home_groups_config("open_access")
        assert any("ebook_access:[borrowable TO *]" in query for _, query, _ in everything_groups)
        assert any("ebook_access:public" in query for _, query, _ in open_access_groups)

    def test_home_groups_config_excludes_standard_ebooks_for_non_english(self):
        titles = lambda groups: [t for t, _, _ in groups]

        # English (or no filter) — Standard Ebooks should be present
        assert "Standard Ebooks" in titles(OpenLibraryDataProvider._home_groups_config("everything"))
        assert "Standard Ebooks" in titles(OpenLibraryDataProvider._home_groups_config("everything", language="en"))
        assert "Standard Ebooks" in titles(OpenLibraryDataProvider._home_groups_config("open_access"))
        assert "Standard Ebooks" in titles(OpenLibraryDataProvider._home_groups_config("open_access", language="en"))

        # Non-English — Standard Ebooks must be absent (it only publishes English)
        for lang in ("es", "fr", "hi", "de", "zh"):
            assert "Standard Ebooks" not in titles(
                OpenLibraryDataProvider._home_groups_config("everything", language=lang)
            ), f"Standard Ebooks should be excluded for language={lang!r}"
            assert "Standard Ebooks" not in titles(
                OpenLibraryDataProvider._home_groups_config("open_access", language=lang)
            ), f"Standard Ebooks should be excluded (open_access) for language={lang!r}"

        # print_disabled mode never includes Standard Ebooks regardless of language
        assert "Standard Ebooks" not in titles(OpenLibraryDataProvider._home_groups_config("print_disabled"))
        assert "Standard Ebooks" not in titles(OpenLibraryDataProvider._home_groups_config("print_disabled", language="en"))

    @patch("pyopds2_openlibrary.OpenLibraryDataProvider.search")
    @patch("pyopds2_openlibrary.Catalog")
    def test_build_home_feed_page_one_has_navigation_facets_and_next(self, mock_catalog_cls, mock_search):
        class _FakeCatalog:
            def __init__(self, **kwargs):
                self.kwargs = kwargs
                self.publications = kwargs.get("publications", [])
                self.links = kwargs.get("links", [])

            @staticmethod
            def create(*args, **kwargs):
                return _FakeCatalog(metadata={"title": "Group"}, publications=[{"metadata": {"title": "Book"}}])

            def model_dump(self):
                return self.kwargs

        mock_catalog_cls.side_effect = lambda **kwargs: _FakeCatalog(**kwargs)
        mock_catalog_cls.create.side_effect = _FakeCatalog.create
        mock_search.return_value = object()

        featured_subjects = [
            {"presentable_name": "Art", "key": "/subjects/art"},
            {"presentable_name": "Custom", "query": 'publisher:"Custom" ebook_access:public'},
        ]

        feed = OpenLibraryDataProvider.build_home_feed(
            base="https://example.org/opds",
            mode="everything",
            language="en",
            page=1,
            featured_subjects=featured_subjects,
        )

        links_by_rel = {link.rel: link for link in feed["links"]}
        assert links_by_rel["self"].href == "https://example.org/opds/?language=en"
        assert links_by_rel["start"].href == "https://example.org/opds/"
        assert links_by_rel["next"].href == "https://example.org/opds/?language=en&page=2"
        assert "previous" not in links_by_rel

        # The reading interests lead page one's groups, then the carousels.
        assert len(feed["groups"]) == OpenLibraryDataProvider.GROUPS_PER_PAGE + 1
        assert feed["groups"][0].kwargs["metadata"].title == "Reading interests"
        assert len(feed["groups"][0].kwargs["navigation"]) == 26
        assert len(feed["facets"]) == 4
        assert len(feed["navigation"]) == 2

        first_nav_qs = parse_qs(urlparse(feed["navigation"][0].href).query)
        assert first_nav_qs["title"] == ["Art"]
        assert first_nav_qs["language"] == ["en"]
        assert first_nav_qs["query"] == ['subject_key:art -subject:"content_warning:cover" ebook_access:[borrowable TO *]']

        second_nav_qs = parse_qs(urlparse(feed["navigation"][1].href).query)
        assert second_nav_qs["query"] == ['publisher:"Custom" ebook_access:public']

        called_titles = {call.kwargs["title"] for call in mock_search.call_args_list}
        expected_titles = {
            title for title, _, _ in OpenLibraryDataProvider._home_groups_config("everything", language="en")
        }
        assert called_titles == expected_titles

    @patch("pyopds2_openlibrary.OpenLibraryDataProvider.search")
    @patch("pyopds2_openlibrary.Catalog")
    def test_build_home_feed_non_first_page_has_previous_no_navigation_or_facets(self, mock_catalog_cls, mock_search):
        class _FakeCatalog:
            def __init__(self, **kwargs):
                self.kwargs = kwargs
                self.publications = kwargs.get("publications", [])
                self.links = kwargs.get("links", [])

            @staticmethod
            def create(*args, **kwargs):
                return _FakeCatalog(metadata={"title": "Group"}, publications=[{"metadata": {"title": "Book"}}])

            def model_dump(self):
                return self.kwargs

        mock_catalog_cls.side_effect = lambda **kwargs: _FakeCatalog(**kwargs)
        mock_catalog_cls.create.side_effect = _FakeCatalog.create
        mock_search.return_value = object()

        feed = OpenLibraryDataProvider.build_home_feed(
            base="https://example.org/opds",
            mode="everything",
            language=None,
            page=2,
        )

        links_by_rel = {link.rel: link for link in feed["links"]}
        assert links_by_rel["self"].href == "https://example.org/opds/?page=2"
        assert links_by_rel["next"].href == "https://example.org/opds/?page=3"
        assert links_by_rel["previous"].href == "https://example.org/opds/"
        assert feed["navigation"] == []
        assert len(feed["facets"]) == 4

    @patch("pyopds2_openlibrary.OpenLibraryDataProvider.search")
    @patch("pyopds2_openlibrary.Catalog")
    def test_build_home_feed_skips_failed_group_fetches(self, mock_catalog_cls, mock_search):
        class _FakeCatalog:
            def __init__(self, **kwargs):
                self.kwargs = kwargs
                self.publications = kwargs.get("publications", [])
                self.links = kwargs.get("links", [])

            @staticmethod
            def create(*args, **kwargs):
                return _FakeCatalog(metadata={"title": "Group"}, publications=[{"metadata": {"title": "Book"}}])

            def model_dump(self):
                return self.kwargs

        mock_catalog_cls.side_effect = lambda **kwargs: _FakeCatalog(**kwargs)
        mock_catalog_cls.create.side_effect = _FakeCatalog.create
        mock_search.side_effect = [object(), Exception("boom"), object()]

        feed = OpenLibraryDataProvider.build_home_feed(
            base="https://example.org/opds",
            mode="everything",
            page=1,
        )

        # The reading interests, and the two carousels that came.
        assert len(feed["groups"]) == 3


class TestFacetCounts:
    @patch("pyopds2_openlibrary._get_http_client")
    def test_count_fetch_returns_all_modes(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        def _side_effect(*args, **kwargs):
            response = MagicMock()
            response.raise_for_status.return_value = None
            q = kwargs["params"]["q"]
            if "ebook_access:public" in q:
                response.json.return_value = {"numFound": 11}
            elif "ebook_access:[printdisabled TO *]" in q:
                response.json.return_value = {"numFound": 22}
            else:
                response.json.return_value = {"numFound": 33}
            return response

        mock_get.get.side_effect = _side_effect
        counts = fetch_facet_counts("cats")
        assert set(counts.keys()) == {"everything", "ebooks", "print_disabled", "open_access", "buyable"}

    def test_count_for_buyable_is_none(self):
        assert OpenLibraryDataProvider._count_for_mode("cats", "buyable") is None

    @patch("pyopds2_openlibrary.OpenLibraryDataProvider._count_for_mode")
    def test_known_mode_known_total_skips_request(self, mock_count):
        mock_count.return_value = 1
        counts = fetch_facet_counts("cats", known_mode="ebooks", known_total=77)
        assert counts["ebooks"] == 77
        called_modes = [call.args[1] for call in mock_count.call_args_list]
        assert "ebooks" not in called_modes

    @patch("pyopds2_openlibrary._get_http_client")
    def test_ebooks_mode_appends_ebook_access_filter(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"numFound": 5}
        mock_get.get.return_value = resp
        OpenLibraryDataProvider._count_for_mode("cats", "ebooks")
        q = mock_get.get.call_args.kwargs["params"]["q"]
        assert "printdisabled" in q

    @patch("pyopds2_openlibrary._get_http_client")
    def test_open_access_mode_appends_public_filter(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"numFound": 5}
        mock_get.get.return_value = resp
        OpenLibraryDataProvider._count_for_mode("cats", "open_access")
        q = mock_get.get.call_args.kwargs["params"]["q"]
        assert "public" in q


class TestSearch:
    @staticmethod
    def _search_doc(
        work_key: str,
        title: str,
        price: str | None,
        status: str,
        ebook_access: str = "public",
        providers: list[dict] | None = None,
        editions_docs: list[dict] | None = None,
    ) -> dict:
        if editions_docs is not None:
            editions = {"docs": editions_docs}
        else:
            editions = {
                "docs": [
                    {
                        "key": work_key.replace("/works", "/books").replace("W", "M"),
                        "title": title,
                        "cover_i": 123,
                        "ebook_access": ebook_access,
                        "availability": {"status": status},
                        "providers": providers if providers is not None else [{"url": "https://example.org/read", "access": "borrow", "format": "epub", "price": price}],
                    }
                ]
            }
        return {
            "key": work_key,
            "title": title,
            "cover_i": 123,
            "ebook_access": ebook_access,
            "editions": editions,
        }

    @patch("pyopds2_openlibrary._get_http_client")
    def test_basic_search_returns_search_response(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "numFound": 1,
            "docs": [self._search_doc("/works/OL1W", "Book", "9.99 USD", "borrow_available")],
        }
        mock_get.get.return_value = response
        result = OpenLibraryDataProvider.search("cats", facets={"mode": "everything"})
        assert isinstance(result, DataProvider.SearchResponse)

    @patch("pyopds2_openlibrary._get_http_client")
    def test_mode_everything_strips_existing_ebook_access_filter(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"numFound": 0, "docs": []}
        mock_get.get.return_value = response
        OpenLibraryDataProvider.search("cats ebook_access:public", facets={"mode": "everything"})
        q = mock_get.get.call_args.kwargs["params"]["q"]
        assert "cats" in q
        assert "ebook_access" in q

    @patch("pyopds2_openlibrary._get_http_client")
    def test_stripping_the_ebook_access_filter_keeps_the_brackets(self, mock_get_client):
        # An interest narrowed by Standard Ebooks' query, as a client's
        # Classic shelf asks for it: the clause ends at the group's ")", and
        # the query is searched in open_access, its clause over the whole.
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"numFound": 0, "docs": []}
        mock_get.get.return_value = response
        OpenLibraryDataProvider.search(
            '(subject_key:"fantasy") AND (publisher:"Standard Ebooks" ebook_access:public)',
            facets={"mode": "everything"},
        )
        q = mock_get.get.call_args.kwargs["params"]["q"]
        assert '(subject_key:"fantasy") AND (publisher:"Standard Ebooks") ebook_access:public' in q
        assert "borrowable" not in q
        assert q.count("(") == q.count(")")

    def test_the_ebook_access_clause_pattern(self):
        from pyopds2_openlibrary import _EBOOK_ACCESS_CLAUSE_RE as clause
        assert clause.sub("", "cats ebook_access:public") == "cats"
        assert clause.sub("", "(a ebook_access:public)") == "(a)"
        assert clause.sub("", "a ebook_access:[printdisabled TO *] b") == "a b"
        assert clause.sub("", "(a ebook_access:(borrowable OR public))") == "(a)"

    @patch("pyopds2_openlibrary._get_http_client")
    def test_mode_ebooks_appends_filter(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"numFound": 0, "docs": []}
        mock_get.get.return_value = response
        OpenLibraryDataProvider.search("cats", facets={"mode": "ebooks"})
        q = mock_get.get.call_args.kwargs["params"]["q"]
        assert "printdisabled" in q

    @patch("pyopds2_openlibrary._get_http_client")
    def test_mode_open_access_appends_filter(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"numFound": 0, "docs": []}
        mock_get.get.return_value = response
        OpenLibraryDataProvider.search("cats", facets={"mode": "open_access"})
        q = mock_get.get.call_args.kwargs["params"]["q"]
        assert "public" in q

    @patch("pyopds2_openlibrary._get_http_client")
    def test_mode_print_disabled_appends_filter(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"numFound": 0, "docs": []}
        mock_get.get.return_value = response
        OpenLibraryDataProvider.search("cats", facets={"mode": "print_disabled"})
        q = mock_get.get.call_args.kwargs["params"]["q"]
        assert "printdisabled" in q

    @patch("pyopds2_openlibrary._get_http_client")
    def test_media_type_audiobook_adds_subject_filter(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"numFound": 0, "docs": []}
        mock_get.get.return_value = response
        OpenLibraryDataProvider.search("cats", media_type="audiobook")
        q = mock_get.get.call_args.kwargs["params"]["q"]
        assert "id_librivox:*" in q
        assert "ebook_access" in q

    @patch("pyopds2_openlibrary._get_http_client")
    def test_media_type_ebook_adds_filter_when_missing(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"numFound": 0, "docs": []}
        mock_get.get.return_value = response
        OpenLibraryDataProvider.search("cats", media_type="ebook")
        q = mock_get.get.call_args.kwargs["params"]["q"]
        assert "ebook_access" in q
        assert "printdisabled" in q

    @patch("pyopds2_openlibrary._get_http_client")
    def test_media_type_ebook_filters_out_librivox_records(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "numFound": 2,
            "docs": [
                {
                    "key": "/works/OL1W",
                    "title": "Audio",
                    "cover_i": 123,
                    "ebook_access": "public",
                    "id_librivox": ["lv123"],
                    "editions": {"docs": [{"key": "/books/OL1M", "title": "Audio", "providers": []}]},
                },
                {
                    "key": "/works/OL2W",
                    "title": "Ebook",
                    "cover_i": 123,
                    "ebook_access": "public",
                    "editions": {
                        "docs": [
                            {
                                "key": "/books/OL2M",
                                "title": "Ebook",
                                "providers": [{"url": "https://example.org/read", "format": "epub"}],
                            }
                        ]
                    },
                },
            ],
        }
        mock_get.get.return_value = response
        result = OpenLibraryDataProvider.search("cats", media_type="ebook")
        assert [r.title for r in result.records] == ["Ebook"]

    @patch("pyopds2_openlibrary._get_http_client")
    def test_mode_buyable_filters_to_non_free_providers(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "numFound": 2,
            "docs": [
                self._search_doc("/works/OL1W", "Paid", "9.99 USD", "borrow_available"),
                self._search_doc("/works/OL2W", "Free", "0.00 USD", "borrow_available"),
            ],
        }
        mock_get.get.return_value = response
        result = OpenLibraryDataProvider.search("cats", facets={"mode": "buyable"})
        assert [r.title for r in result.records] == ["Paid"]

    @patch("pyopds2_openlibrary._get_http_client")
    def test_mode_buyable_total_equals_filtered_len(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "numFound": 99,
            "docs": [
                self._search_doc("/works/OL1W", "Paid", "9.99 USD", "borrow_available"),
                self._search_doc("/works/OL2W", "Free", "0.00 USD", "borrow_available"),
            ],
        }
        mock_get.get.return_value = response
        result = OpenLibraryDataProvider.search("cats", facets={"mode": "buyable"})
        assert result.total == len(result.records) == 1

    @patch("pyopds2_openlibrary._get_http_client")
    def test_mode_buyable_asks_for_public_books_too(self, mock_get_client):
        # A book the Archive gives away may be sold too; the sale is the test.
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        mock_get.get.return_value.json.return_value = {"numFound": 0, "docs": []}
        OpenLibraryDataProvider.search("cats", facets={"mode": "buyable"})
        q = mock_get.get.call_args.kwargs["params"]["q"]
        assert "ebook_access:(borrowable OR printdisabled OR public)" in q

    @patch("pyopds2_openlibrary._get_http_client")
    def test_mode_everything_no_ebook_filter(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"numFound": 0, "docs": []}
        mock_get.get.return_value = response
        OpenLibraryDataProvider.search("cats", facets={"mode": "everything"})
        q = mock_get.get.call_args.kwargs["params"]["q"]
        assert "cats" in q
        assert "ebook_access" in q

    @patch("pyopds2_openlibrary._get_http_client")
    def test_records_without_acquisition_options_are_filtered(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "numFound": 2,
            "docs": [
                self._search_doc(
                    "/works/OL1W",
                    "No providers",
                    None,
                    "borrow_available",
                    providers=[],
                ),
                self._search_doc(
                    "/works/OL2W",
                    "Has provider",
                    "0.00 USD",
                    "borrow_available",
                    providers=[{"url": "https://example.org/read", "access": "borrow", "format": "epub"}],
                ),
            ],
        }
        mock_get.get.return_value = response
        result = OpenLibraryDataProvider.search("cats", facets={"mode": "everything"})
        assert [r.title for r in result.records] == ["Has provider"]

    @pytest.mark.parametrize("mode", ["ebooks", "buyable"])
    @patch("pyopds2_openlibrary._get_http_client")
    def test_available_books_sorted_before_unavailable(self, mock_get_client, mode: str):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        # Use "public" ebook_access for ebooks/buyable modes (these are about filtering availability, not print-disabled)
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "numFound": 2,
            "docs": [
                self._search_doc("/works/OL1W", "Unavailable", "9.99 USD", "borrow_unavailable", ebook_access="borrowable"),
                self._search_doc("/works/OL2W", "Available", "9.99 USD", "borrow_available", ebook_access="borrowable"),
            ],
        }
        mock_get.get.return_value = response
        result = OpenLibraryDataProvider.search("cats", facets={"mode": mode})
        assert [r.title for r in result.records][:2] == ["Available", "Unavailable"]

    @patch("pyopds2_openlibrary.fetch_languages_map", return_value={"eng": "en", "fre": "fr"})
    @patch("pyopds2_openlibrary._get_http_client")
    def test_language_matched_editions_moved_first(self, mock_get_client, _):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "numFound": 1,
            "docs": [
                self._search_doc(
                    "/works/OL1W",
                    "Book",
                    "9.99 USD",
                    "borrow_available",
                    editions_docs=[
                        {
                            "key": "/books/OLFRA",
                            "title": "French",
                            "cover_i": 123,
                            "language": ["fre"],
                            "providers": [{"url": "https://example.org/fr", "format": "epub"}],
                        },
                        {
                            "key": "/books/OLENG",
                            "title": "English",
                            "cover_i": 123,
                            "language": ["eng"],
                            "providers": [{"url": "https://example.org/en", "format": "epub"}],
                        },
                    ],
                )
            ],
        }
        mock_get.get.return_value = response
        result = OpenLibraryDataProvider.search("cats", language="eng")
        assert result.records[0].editions.docs[0].key == "/books/OLENG"

    @patch("pyopds2_openlibrary.fetch_languages_map", return_value={"eng": "en", "fre": "fr"})
    @patch("pyopds2_openlibrary._resolve_preferred_edition")
    @patch("pyopds2_openlibrary._get_http_client")
    def test_edition_key_query_substitutes_foreign_language_edition(self, mock_get_client, mock_resolve, _):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "numFound": 1,
            "docs": [
                self._search_doc(
                    "/works/OL1W",
                    "Book",
                    "9.99 USD",
                    "borrow_available",
                    editions_docs=[
                        {
                            "key": "/books/OLFRA",
                            "title": "French",
                            "cover_i": 123,
                            "language": ["fr"],
                            "providers": [{"url": "https://example.org/fr", "format": "epub"}],
                        }
                    ],
                )
            ],
        }
        mock_get.get.return_value = response
        mock_resolve.return_value = SimpleNamespace(
            edition=OpenLibraryDataRecord.EditionDoc.model_validate(
                {
                    "key": "/books/OLENG",
                    "title": "English",
                    "cover_i": 123,
                    "language": ["en"],
                    "providers": [{"url": "https://example.org/en", "format": "epub"}],
                }
            ),
            author_name=["Localized Author"],
            author_key=["OLAUTH"],
        )

        result = OpenLibraryDataProvider.search("edition_key:OLFRA", language="en")
        assert result.records[0].editions.docs[0].key == "/books/OLENG"
        assert result.records[0].author_name == ["Localized Author"]

    @patch("pyopds2_openlibrary._get_http_client")
    def test_require_cover_false_keeps_results_without_cover(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        no_cover_doc = self._search_doc(
            "/works/OLNOCOVER",
            "No Cover",
            "9.99 USD",
            "borrow_available",
            editions_docs=[
                {
                    "key": "/books/OLNOCOVERM",
                    "title": "No Cover",
                    "cover_i": None,
                    "providers": [{"url": "https://example.org/en", "format": "epub"}],
                }
            ],
        )
        no_cover_doc["cover_i"] = None
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "numFound": 1,
            "docs": [no_cover_doc],
        }
        mock_get.get.return_value = response
        result = OpenLibraryDataProvider.search("cats", require_cover=False)
        assert len(result.records) == 1

    @patch("pyopds2_openlibrary._get_http_client")
    def test_title_parameter_propagates_to_response_title(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "numFound": 1,
            "docs": [self._search_doc("/works/OL1W", "Book", "9.99 USD", "borrow_available")],
        }
        mock_get.get.return_value = response
        result = OpenLibraryDataProvider.search("cats", title="Curated")
        assert result.title == "Curated"

    @patch("pyopds2_openlibrary._get_http_client")
    def test_title_injected_into_pagination_params(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "numFound": 1,
            "docs": [self._search_doc("/works/OL1W", "Book", "9.99 USD", "borrow_available")],
        }
        mock_get.get.return_value = response
        result = OpenLibraryDataProvider.search("cats", limit=10, offset=20, title="Curated")
        assert result.params["title"] == "Curated"

    @patch("pyopds2_openlibrary._get_http_client")
    def test_no_title_leaves_params_unchanged(self, mock_get_client):
        mock_get = MagicMock()
        mock_get_client.return_value = mock_get
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "numFound": 1,
            "docs": [self._search_doc("/works/OL1W", "Book", "9.99 USD", "borrow_available")],
        }
        mock_get.get.return_value = response
        result = OpenLibraryDataProvider.search("cats", limit=10, offset=20)
        assert "title" not in result.params
