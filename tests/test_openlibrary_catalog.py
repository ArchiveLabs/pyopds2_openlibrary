"""Tests for OpenLibrary OPDS Catalog creation."""

import httpx
import pytest
from urllib.parse import parse_qs, urlparse
from unittest.mock import patch, MagicMock
from pyopds2 import Catalog, has_rel
import pyopds2_openlibrary as openlibrary

from pyopds2_openlibrary import (
    _REQUEST_TIMEOUT,
    OpenLibraryDataProvider,
    OpenLibraryDataRecord,
    _has_acquisition_options,
    _has_buyable_provider,
    _parse_price_amount,
    _resolve_preferred_edition,
    fetch_languages_map,
    ol_acquisition_to_opds_links,
    Subject,
)

build_facets = OpenLibraryDataProvider.build_facets
fetch_facet_counts = OpenLibraryDataProvider.fetch_facet_counts


def _reset_languages_map_cache() -> None:
    openlibrary._languages_map_cache = None
    openlibrary._languages_map_fetched_at = 0.0


class TestOpenLibraryCatalogCreation:
    """Test catalog creation using OpenLibraryDataProvider."""

    @patch('pyopds2_openlibrary.fetch_languages_map')
    @patch('pyopds2_openlibrary._get_http_client')
    def test_create_catalog_from_search(self, mock_get_client, mock_lang_map):
        """Test creating a catalog from search results."""
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        # Mock the language map
        mock_lang_map.return_value = {"eng": "en"}

        # Mock the search API response
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "numFound": 2,
            "docs": [
                {
                    "key": "/works/OL45804W",
                    "title": "Fantastic Mr Fox",
                    "author_name": ["Roald Dahl"],
                    "author_key": ["OL34184A"],
                    "cover_i": 8739161,
                    "language": ["eng"],
                    "editions": {
                        "numFound": 1,
                        "docs": [
                            {
                                "key": "/books/OL7353617M",
                                "title": "Fantastic Mr Fox",
                                "cover_i": 8739161,
                                "format": "epub",
                                "providers": [
                                    {
                                        "url": "https://openlibrary.org/books/OL7353617M",
                                        "format": "epub",
                                        "access": "open",
                                        "provider_name": "openlibrary"
                                    }
                                ]
                            }
                        ]
                    }
                },
                {
                    "key": "/works/OL45805W",
                    "title": "Charlie and the Chocolate Factory",
                    "author_name": ["Roald Dahl"],
                    "author_key": ["OL34184A"],
                }
            ]
        }
        mock_response.raise_for_status.return_value = None
        mock_client.get.return_value = mock_response

        # Create catalog from search
        catalog = Catalog.create(OpenLibraryDataProvider.search("roald dahl", limit=10))

        # Verify the catalog was created
        assert catalog is not None
        assert isinstance(catalog, Catalog)
        
        # Check metadata
        assert catalog.metadata is not None
        # Note: The catalog title may be set by pyopds2 based on provider
        
        # Check publications
        assert catalog.publications is not None
        assert len(catalog.publications) == 1
        
        # Verify first publication
        first_pub = catalog.publications[0]
        assert first_pub.metadata.title == "Fantastic Mr Fox"
        assert first_pub.metadata.author is not None
        assert len(first_pub.metadata.author) == 1
        assert first_pub.metadata.author[0].name == "Roald Dahl"
        
        # Verify links
        assert first_pub.links is not None
        assert len(first_pub.links) > 0

    @patch('pyopds2_openlibrary._get_http_client')
    def test_search_with_pagination(self, mock_get_client):
        """Test search with pagination parameters."""
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "numFound": 100,
            "docs": [
                {
                    "key": "/works/OL45804W",
                    "title": "Test Book",
                    "cover_i": 456,
                    "author_name": ["Test Author"],
                    "author_key": ["OL12345A"],
                    "editions": {
                        "docs": [
                            {
                                "key": "/books/OL123M",
                                "title": "Test Book",
                                "cover_i": 456,
                                "providers": [{"url": "https://example.org/read", "format": "epub"}],
                            }
                        ]
                    },
                }
            ]
        }
        mock_response.raise_for_status.return_value = None
        mock_client.get.return_value = mock_response

        # Perform search with pagination
        result = OpenLibraryDataProvider.search("test", limit=10, offset=20)

        # Verify search response
        assert result is not None
        assert result.total == 100
        assert result.query == "test"
        assert result.limit == 10
        assert result.offset == 20
        assert len(result.records) == 1

    @patch('pyopds2_openlibrary._get_http_client')
    def test_empty_search_results(self, mock_get_client):
        """Test catalog creation with empty search results."""
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "numFound": 0,
            "docs": []
        }
        mock_response.raise_for_status.return_value = None
        mock_client.get.return_value = mock_response

        # Create catalog with empty results
        catalog = Catalog.create(OpenLibraryDataProvider.search("nonexistent"))

        # Verify catalog is created even with no results
        assert catalog is not None
        assert catalog.publications is None or len(catalog.publications) == 0


class TestOpenLibraryDataRecord:
    """Test OpenLibraryDataRecord functionality."""

    @patch('pyopds2_openlibrary.fetch_languages_map')
    def test_record_metadata(self, mock_lang_map):
        """Test metadata extraction from a record."""
        # Mock the language map
        mock_lang_map.return_value = {"eng": "en"}
        
        record = OpenLibraryDataRecord(
            key="/works/OL45804W",
            title="Test Book",
            subtitle="A Test Subtitle",
            description="**A** test [description](https://example.org)",
            author_name=["Test Author"],
            author_key=["OL12345A"],
            language=["eng"],
            number_of_pages_median=200
        )

        metadata = record.metadata()

        assert metadata.title == "Test Book"
        assert metadata.subtitle == "A Test Subtitle"
        assert metadata.description == '<p><strong>A</strong> test <a href="https://example.org">description</a></p>'
        assert metadata.author is not None
        assert len(metadata.author) == 1
        assert metadata.author[0].name == "Test Author"
        assert metadata.numberOfPages == 200

    def test_subjects_filter_out_machine_tags(self):
        """Subjects containing machine tags (colon-separated) are filtered out."""
        record = OpenLibraryDataRecord(
            key="/works/OLSUB1W",
            title="Subject Test",
            subject=["Fiction", "content_warning:cover", "genre:fiction"]
        )

        metadata = record.metadata()

        assert metadata.subject is not None
        # Names should not contain machine-tag colons
        names = [s.name if isinstance(s, Subject) else s for s in metadata.subject]
        assert "Fiction" in names
        assert all(":" not in name for name in names)

    def test_record_links(self):
        """Test link generation from a record."""
        record = OpenLibraryDataRecord(
            key="/works/OL45804W",
            title="Test Book"
        )

        links = record.links()

        assert links is not None
        assert len(links) >= 3  # Should have self, alternate HTML, and alternate JSON
        
        # Check for self link
        self_links = [link for link in links if link.rel == "self"]
        assert len(self_links) == 1
        assert "opds" in self_links[0].href

    def test_record_metadata_falls_back_when_title_missing(self):
        """Metadata title should be resilient when edition or work title is missing."""
        record = OpenLibraryDataRecord(
            key="/works/OL45804W",
            title="Work Title",
            editions=OpenLibraryDataRecord.EditionsResultSet(
                docs=[
                    OpenLibraryDataRecord.EditionDoc(
                        key="/books/OL123M",
                        title=None,
                    )
                ]
            )
        )

        metadata = record.metadata()
        assert metadata.title == "Work Title"

        untitled_record = OpenLibraryDataRecord(
            key="/works/OL00000W",
            title=None,
        )

        untitled_metadata = untitled_record.metadata()
        assert untitled_metadata.title == "Untitled"

    def test_record_metadata_with_author_name_only(self):
        """Metadata should not fail when author_name exists without author_key."""
        record = OpenLibraryDataRecord(
            key="/works/OL45804W",
            title="Test Book",
            author_name=["Author Without Key"],
            author_key=None,
        )

        metadata = record.metadata()
        assert metadata.author is not None
        assert metadata.author[0].name == "Author Without Key"

    def test_record_metadata_with_author_key_adds_html_and_opds_links(self):
        """Author contributors should include both HTML and OPDS author links."""
        original = OpenLibraryDataProvider.OPDS_BASE_URL
        OpenLibraryDataProvider.OPDS_BASE_URL = "https://example.org/opds"
        try:
            record = OpenLibraryDataRecord(
                key="/works/OL45804W",
                title="Test Book",
                author_name=["Test Author"],
                author_key=["OL12345A"],
            )

            metadata = record.metadata()
            assert metadata.author is not None
            assert metadata.author[0].links is not None
            assert len(metadata.author[0].links) == 3
            assert metadata.author[0].links[0].href == "https://openlibrary.org/authors/OL12345A"
            assert metadata.author[0].links[1].href == "https://example.org/opds/authors/OL12345A"
            assert metadata.author[0].links[1].type == "application/opds+json"
            # The first two refer to the author, and the type tells them apart;
            # the third pictures them.
            assert [l.rel for l in metadata.author[0].links] == [
                "author",
                "author",
                "https://openlibrary.org/opds/rel/portrait",
            ]
        finally:
            OpenLibraryDataProvider.OPDS_BASE_URL = original

    def test_record_links_skips_provider_without_url(self):
        """Acquisition links should skip providers missing URL instead of failing."""
        record = OpenLibraryDataRecord(
            key="/works/OL45804W",
            title="Test Book",
            editions=OpenLibraryDataRecord.EditionsResultSet(
                docs=[
                    OpenLibraryDataRecord.EditionDoc(
                        key="/books/OL123M",
                        title="Test Book",
                        providers=[
                            OpenLibraryDataRecord.EditionProvider(
                                provider_name="ia",
                                access="borrow",
                                format="web",
                                url=None,
                            )
                        ],
                    )
                ]
            ),
        )

        links = record.links()
        acquisition_links = [link for link in links if '/acquisition/' in link.rel]
        assert len(acquisition_links) == 0

    def test_record_links_handles_malformed_price_and_missing_ia(self):
        """Acquisition mapping should tolerate malformed price and absent IA ids."""
        record = OpenLibraryDataRecord(
            key="/works/OL45804W",
            title="Test Book",
            editions=OpenLibraryDataRecord.EditionsResultSet(
                docs=[
                    OpenLibraryDataRecord.EditionDoc(
                        key="/books/OL123M",
                        title="Test Book",
                        ia=None,
                        providers=[
                            OpenLibraryDataRecord.EditionProvider(
                                provider_name="ia",
                                access="borrow",
                                format="web",
                                url="https://archive.org/details/example",
                                price="not-a-price",
                            )
                        ],
                    )
                ]
            ),
        )

        links = record.links()
        acquisition_links = [link for link in links if '/acquisition/' in link.rel]
        assert len(acquisition_links) == 0

    def test_record_images(self):
        """Test image link generation from a record."""
        # Record with cover
        record_with_cover = OpenLibraryDataRecord(
            key="/works/OL45804W",
            title="Test Book",
            cover_i=8739161
        )

        images = record_with_cover.images()
        assert images is not None
        # Where the archive keeps it, then the covers server's address.
        assert len(images) == 2
        assert images[0].href.startswith("https://archive.org/download/")
        assert images[1].href.startswith("https://covers.openlibrary.org/")
        assert all("8739161" in image.href for image in images)

        # Record without cover
        record_without_cover = OpenLibraryDataRecord(
            key="/works/OL45805W",
            title="Test Book No Cover"
        )

        images_none = record_without_cover.images()
        assert images_none is None

    def test_record_type(self):
        """Test the type property of a record."""
        record = OpenLibraryDataRecord(
            key="/works/OL45804W",
            title="Test Book"
        )

        assert record.type == "http://schema.org/Book"


class TestOpenLibraryDataProvider:
    """Test OpenLibraryDataProvider functionality."""

    def test_provider_constants(self):
        """Test provider class constants."""
        assert OpenLibraryDataProvider.BASE_URL == "https://openlibrary.org"
        assert OpenLibraryDataProvider.TITLE == "OpenLibrary.org OPDS Service"
        assert OpenLibraryDataProvider.SEARCH_URL == "/opds/search{?query}"

    @patch('pyopds2_openlibrary._get_http_client')
    def test_search_method(self, mock_get_client):
        """Test the search method directly."""
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "numFound": 1,
            "docs": [
                {
                    "key": "/works/OL45804W",
                    "title": "Test Book",
                    "cover_i": 789,
                    "editions": {
                        "docs": [
                            {
                                "key": "/books/OL123M",
                                "title": "Test Book",
                                "cover_i": 789,
                                "providers": [{"url": "https://example.org/read", "format": "epub"}],
                            }
                        ]
                    },
                }
            ]
        }
        mock_response.raise_for_status.return_value = None
        mock_client.get.return_value = mock_response

        result = OpenLibraryDataProvider.search("test query")

        assert result is not None
        assert result.provider == OpenLibraryDataProvider
        assert result.query == "test query"
        assert len(result.records) == 1

    @patch('pyopds2_openlibrary._get_http_client')
    def test_search_with_sort(self, mock_get_client):
        """Test search with sort parameter."""
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "numFound": 1,
            "docs": [{"key": "/works/OL45804W", "title": "Test"}]
        }
        mock_response.raise_for_status.return_value = None
        mock_client.get.return_value = mock_response

        result = OpenLibraryDataProvider.search("test", sort="rating")

        assert result.sort == "rating"
        # Verify sort was passed in the request
        mock_client.get.assert_called_once()
        call_args = mock_client.get.call_args
        assert call_args[1]['params']['sort'] == "rating"

    @patch('pyopds2_openlibrary.fetch_languages_map')
    @patch('pyopds2_openlibrary._get_http_client')
    def test_availability(self, mock_get_client, mock_lang_map):
        """Availability is computed correctly without making real API calls."""
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_lang_map.return_value = {"eng": "en"}

        def get_availability(ebook_access, availability_status):
            mock_response = MagicMock()
            mock_response.json.return_value = {
                "numFound": 1,
                "docs": [
                    {
                        "key": "/works/OL1W",
                        "title": "Test Book",
                        "cover_i": 321,
                        "ebook_access": ebook_access,
                        "editions": {
                            "docs": [
                                {
                                    "key": "/books/OL1M",
                                    "title": "Test Book",
                                    "cover_i": 321,
                                    "ebook_access": ebook_access,
                                    "availability": {"status": availability_status},
                                    "providers": [
                                        {
                                            "url": "https://example.org/read",
                                            "format": "epub",
                                            "access": "borrow",
                                            "provider_name": "standardebooks",
                                        }
                                    ],
                                }
                            ]
                        },
                    }
                ],
            }
            mock_response.raise_for_status.return_value = None
            mock_client.get.return_value = mock_response

            # Pass access="print_disabled" when testing print-disabled books
            search_access = "print_disabled" if ebook_access == "printdisabled" else None
            response = OpenLibraryDataProvider.search("any query", access=search_access)
            # The edition document keeps the acquisition link's own availability…
            edition = response.records[0].to_edition_publication()
            acquisition_link = next((link for link in edition.links if '/acquisition/' in link.rel), None)
            # …and the feed's publication is the work, whose one alternate says
            # the same thing in its hint.
            work = Catalog.create(response).publications[0]
            alternate = next(link for link in work.links if link.properties and "edition" in link.properties)
            return acquisition_link.properties['availability'], alternate.properties["edition"]["offer"]

        assert get_availability("public", "open") == (
            'available', {"rel": "http://opds-spec.org/acquisition/open-access"})
        assert get_availability("printdisabled", "borrow_available") == (
            'available', {"rel": "http://opds-spec.org/acquisition/borrow", "availability": {"state": "available"}})
        assert get_availability("printdisabled", "borrow_unavailable") == (
            'unavailable', {"rel": "http://opds-spec.org/acquisition/borrow", "availability": {"state": "unavailable"}})

    @patch('pyopds2_openlibrary.fetch_languages_map')
    @patch('pyopds2_openlibrary._get_http_client')
    def test_print_disabled_access_adds_those_books_to_the_rest(self, mock_get_client, mock_lang_map):
        """``access=print_disabled`` is for a reader entitled to those books:
        it keeps them beside every other book, it does not keep them alone."""
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_lang_map.return_value = {"eng": "en"}

        def doc(n, ebook_access):
            return {
                "key": f"/works/OL{n}W", "title": f"Book {n}", "cover_i": n,
                "ebook_access": ebook_access,
                "editions": {"docs": [{
                    "key": f"/books/OL{n}M", "title": f"Book {n}", "cover_i": n,
                    "ebook_access": ebook_access, "ia": [f"ia{n}"],
                    "availability": {"status": "borrow_available"},
                    "providers": [{
                        "url": f"https://example.org/read/{n}", "format": "epub",
                        "access": "borrow", "provider_name": "ia",
                    }],
                }]},
            }

        mock_response = MagicMock()
        mock_response.json.return_value = {"numFound": 3, "docs": [
            doc(1, "public"), doc(2, "printdisabled"), doc(3, "borrowable"),
        ]}
        mock_response.raise_for_status.return_value = None
        mock_client.get.return_value = mock_response

        with patch('pyopds2_openlibrary.list_editions'):
            general = OpenLibraryDataProvider.search("any query", require_cover=False)
            entitled = OpenLibraryDataProvider.search("any query", require_cover=False, access="print_disabled")

        assert [r.key for r in general.records] == ["/works/OL1W", "/works/OL3W"]
        assert [r.key for r in entitled.records] == ["/works/OL1W", "/works/OL2W", "/works/OL3W"]


def _record_with_providers(*providers: OpenLibraryDataRecord.EditionProvider) -> OpenLibraryDataRecord:
    edition = OpenLibraryDataRecord.EditionDoc(
        key="/books/OL1M",
        title="Edition",
        providers=list(providers),
    )
    return OpenLibraryDataRecord(
        key="/works/OL1W",
        title="Work",
        editions=OpenLibraryDataRecord.EditionsResultSet(docs=[edition]),
    )


class TestHasAcquisitionOptions:
    def test_returns_false_when_edition_providers_is_none(self):
        record = OpenLibraryDataRecord(
            key="/works/OL10W",
            title="No providers field",
            editions=OpenLibraryDataRecord.EditionsResultSet(
                docs=[OpenLibraryDataRecord.EditionDoc(key="/books/OL10M", title="Edition", providers=None)]
            ),
        )
        assert _has_acquisition_options(record) is False

    def test_returns_false_when_edition_providers_is_empty(self):
        record = OpenLibraryDataRecord(
            key="/works/OL11W",
            title="Empty providers",
            editions=OpenLibraryDataRecord.EditionsResultSet(
                docs=[OpenLibraryDataRecord.EditionDoc(key="/books/OL11M", title="Edition", providers=[])]
            ),
        )
        assert _has_acquisition_options(record) is False

    def test_returns_false_when_all_provider_urls_are_none(self):
        record = _record_with_providers(
            OpenLibraryDataRecord.EditionProvider(provider_name="a", url=None),
            OpenLibraryDataRecord.EditionProvider(provider_name="b", url=None),
        )
        assert _has_acquisition_options(record) is False

    def test_returns_false_when_multiple_providers_all_urls_none(self):
        record = _record_with_providers(
            OpenLibraryDataRecord.EditionProvider(provider_name="a", access="borrow", url=None),
            OpenLibraryDataRecord.EditionProvider(provider_name="b", access="open-access", url=None),
            OpenLibraryDataRecord.EditionProvider(provider_name="c", format="epub", url=None),
        )
        assert _has_acquisition_options(record) is False

    def test_returns_true_when_at_least_one_provider_has_url(self):
        record = _record_with_providers(
            OpenLibraryDataRecord.EditionProvider(provider_name="a", url="https://example.org/a", format="epub"),
        )
        assert _has_acquisition_options(record) is True

    def test_returns_true_when_mix_of_none_and_valid_urls(self):
        record = _record_with_providers(
            OpenLibraryDataRecord.EditionProvider(provider_name="a", url=None),
            OpenLibraryDataRecord.EditionProvider(provider_name="b", url="https://example.org/b", format="epub"),
        )
        assert _has_acquisition_options(record) is True

    def test_returns_false_when_record_has_no_editions(self):
        record = OpenLibraryDataRecord(key="/works/OL12W", title="No editions")
        assert _has_acquisition_options(record) is False

    def test_returns_false_for_librivox_only_audio_provider(self):
        """OL58393454M: the only provider is a LibriVox ``audio`` entry, which
        yields no acquisition link — just a ``rel=alternate`` catalog page."""
        record = _record_with_providers(
            OpenLibraryDataRecord.EditionProvider(
                provider_name="librivox",
                format="audio",
                access="open-access",
                url="https://librivox.org/21236",
            ),
        )
        record.id_librivox = ["21236"]
        assert _has_acquisition_options(record) is False

    def test_returns_false_for_librivox_work_whose_edition_has_no_providers(self):
        record = OpenLibraryDataRecord(
            key="/works/OL13W",
            title="Print edition of a LibriVox work",
            id_librivox=["12345"],
            editions=OpenLibraryDataRecord.EditionsResultSet(
                docs=[OpenLibraryDataRecord.EditionDoc(key="/books/OL13M", title="Edition")]
            ),
        )
        assert _has_acquisition_options(record) is False

    def test_returns_true_for_librivox_work_with_ia_provider(self):
        """The common LibriVox case: the edition is on IA, so it still gets a
        webpub link and must stay visible."""
        edition = OpenLibraryDataRecord.EditionDoc(
            key="/books/OL14M",
            title="Edition",
            ia=["aroomofonesown_1906_librivox"],
            providers=[
                OpenLibraryDataRecord.EditionProvider(
                    provider_name="ia", format="audio", url="https://archive.org/details/x"
                ),
            ],
        )
        record = OpenLibraryDataRecord(
            key="/works/OL14W",
            title="Work",
            id_librivox=["21236"],
            editions=OpenLibraryDataRecord.EditionsResultSet(docs=[edition]),
        )
        assert _has_acquisition_options(record) is True


_GUTENBERG_EPUB = "https://www.gutenberg.org/cache/epub/2554/pg2554-images-3.epub"


def _gutenberg_record(source: str = "harvested") -> OpenLibraryDataRecord:
    """OL62710925M as search.json answered it on 2026-11-06: ``providers``
    says only Gutenberg's web page; the EPUB is in ``opds_acquisitions``."""
    edition = OpenLibraryDataRecord.EditionDoc(
        key="/books/OL62710925M",
        title="Crime and Punishment",
        ebook_access="public",
        providers=[
            OpenLibraryDataRecord.EditionProvider(
                provider_name="gutenberg", format="web", access="open-access",
                url="https://www.gutenberg.org/ebooks/2554",
            ),
        ],
        opds_acquisitions=[
            OpenLibraryDataRecord.EditionAcquisition(
                rel="http://opds-spec.org/acquisition/open-access",
                href=_GUTENBERG_EPUB,
                type="application/epub+zip",
                provider_name="project_gutenberg",
                feed_name="Project Gutenberg",
                properties={"openlibrary_source": source},
            ),
        ],
    )
    return OpenLibraryDataRecord(
        key="/works/OL46164005W",
        title="Crime and Punishment",
        editions=OpenLibraryDataRecord.EditionsResultSet(docs=[edition]),
    )


class TestHarvestedDownloads:
    def test_a_harvested_epub_is_an_acquisition_option(self):
        assert _has_acquisition_options(_gutenberg_record()) is True

    def test_a_synthesized_row_is_not_read_again(self):
        assert _has_acquisition_options(_gutenberg_record(source="synthesized")) is False

    def test_the_epub_is_among_the_links(self):
        epubs = [link for link in _gutenberg_record().links() if link.href == _GUTENBERG_EPUB]
        assert len(epubs) == 1
        assert epubs[0].rel == "http://opds-spec.org/acquisition/open-access"
        assert epubs[0].type == "application/epub+zip"
        assert epubs[0].title == "Project Gutenberg"
        assert epubs[0].properties["availability"] == "available"

    def test_the_web_page_is_still_not_a_link(self):
        hrefs = [link.href for link in _gutenberg_record().links()]
        assert "https://www.gutenberg.org/ebooks/2554" not in hrefs

    def test_scoped_to_another_provider_it_is_left_out(self):
        hrefs = [link.href for link in _gutenberg_record().links(provider="ia")]
        assert _GUTENBERG_EPUB not in hrefs
        hrefs = [link.href for link in _gutenberg_record().links(provider="project_gutenberg")]
        assert _GUTENBERG_EPUB in hrefs


class TestAcquisitionLinkRelFallback:
    def test_access_none_uses_generic_acquisition_rel(self):
        edition = OpenLibraryDataRecord.EditionDoc(key="/books/OL20M", title="Edition")
        acq = OpenLibraryDataRecord.EditionProvider(url="https://example.org/generic", access=None, format="epub")

        link = ol_acquisition_to_opds_links(edition, acq)[0]
        assert link.rel == "http://opds-spec.org/acquisition"

    def test_access_borrow_uses_borrow_rel(self):
        edition = OpenLibraryDataRecord.EditionDoc(key="/books/OL21M", title="Edition")
        acq = OpenLibraryDataRecord.EditionProvider(url="https://example.org/borrow", access="borrow", format="epub")

        link = ol_acquisition_to_opds_links(edition, acq)[0]
        assert link.rel == "http://opds-spec.org/acquisition/borrow"

    def test_access_open_access_uses_open_access_rel(self):
        edition = OpenLibraryDataRecord.EditionDoc(key="/books/OL22M", title="Edition")
        acq = OpenLibraryDataRecord.EditionProvider(url="https://example.org/open", access="open-access", format="epub")

        link = ol_acquisition_to_opds_links(edition, acq)[0]
        assert link.rel == "http://opds-spec.org/acquisition/open-access"


class TestPriceAndBuyableHelpers:
    def test_parse_price_amount(self):
        assert _parse_price_amount("9.99 USD") == 9.99
        assert _parse_price_amount("0.00 USD") == 0.0
        assert _parse_price_amount("0.99 USD") == 0.99
        assert _parse_price_amount("") is None
        assert _parse_price_amount(None) is None
        assert _parse_price_amount("free") is None
        assert _parse_price_amount("15") == 15.0

    def test_has_buyable_provider_true_for_paid(self):
        record = _record_with_providers(OpenLibraryDataRecord.EditionProvider(price="9.99 USD"))
        assert _has_buyable_provider(record) is True

    def test_has_buyable_provider_false_for_zero_price(self):
        record = _record_with_providers(OpenLibraryDataRecord.EditionProvider(price="0.00 USD"))
        assert _has_buyable_provider(record) is False

    def test_has_buyable_provider_true_for_point_ninety_nine(self):
        # Guards against regressions from string checks like startswith("0").
        record = _record_with_providers(OpenLibraryDataRecord.EditionProvider(price="0.99 USD"))
        assert _has_buyable_provider(record) is True

    def test_has_buyable_provider_false_no_providers(self):
        record = OpenLibraryDataRecord(
            key="/works/OL2W",
            title="No Providers",
            editions=OpenLibraryDataRecord.EditionsResultSet(
                docs=[OpenLibraryDataRecord.EditionDoc(key="/books/OL2M", title="Edition", providers=[])]
            ),
        )
        assert _has_buyable_provider(record) is False

    def test_has_buyable_provider_false_no_editions(self):
        record = OpenLibraryDataRecord(key="/works/OL3W", title="No Editions")
        assert _has_buyable_provider(record) is False

    def test_has_buyable_provider_true_when_any_provider_paid(self):
        record = _record_with_providers(
            OpenLibraryDataRecord.EditionProvider(price="0.00 USD"),
            OpenLibraryDataRecord.EditionProvider(price="12.50 USD"),
        )
        assert _has_buyable_provider(record) is True

    def test_has_buyable_provider_false_when_price_none(self):
        record = _record_with_providers(OpenLibraryDataRecord.EditionProvider(price=None))
        assert _has_buyable_provider(record) is False


class TestFacetCountsAndBuilder:
    @patch("pyopds2_openlibrary._get_http_client")
    def test_count_for_mode_buyable_returns_none(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        assert OpenLibraryDataProvider._count_for_mode("cats", "buyable") is None
        mock_client.get.assert_not_called()

    @patch("pyopds2_openlibrary._get_http_client")
    def test_count_for_mode_everything_uses_unmodified_query(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_response = MagicMock()
        mock_response.json.return_value = {"numFound": 7}
        mock_response.raise_for_status.return_value = None
        mock_client.get.return_value = mock_response

        total = OpenLibraryDataProvider._count_for_mode("cats", "everything")
        assert total == 7
        q = mock_client.get.call_args[1]["params"]["q"]
        assert "cats" in q
        assert "ebook_access" in q

    @patch("pyopds2_openlibrary._get_http_client")
    def test_count_for_mode_ebooks_appends_filter(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_response = MagicMock()
        mock_response.json.return_value = {"numFound": 8}
        mock_response.raise_for_status.return_value = None
        mock_client.get.return_value = mock_response

        OpenLibraryDataProvider._count_for_mode("cats", "ebooks")
        q = mock_client.get.call_args[1]["params"]["q"]
        assert "printdisabled" in q

    @patch("pyopds2_openlibrary._get_http_client")
    def test_count_for_mode_open_access_appends_filter(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_response = MagicMock()
        mock_response.json.return_value = {"numFound": 9}
        mock_response.raise_for_status.return_value = None
        mock_client.get.return_value = mock_response

        OpenLibraryDataProvider._count_for_mode("cats", "open_access")
        q = mock_client.get.call_args[1]["params"]["q"]
        assert "public" in q

    @patch("pyopds2_openlibrary._get_http_client")
    def test_count_for_mode_does_not_append_if_ebook_access_already_present(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_response = MagicMock()
        mock_response.json.return_value = {"numFound": 10}
        mock_response.raise_for_status.return_value = None
        mock_client.get.return_value = mock_response

        existing = "cats ebook_access:public"
        OpenLibraryDataProvider._count_for_mode(existing, "ebooks")
        q = mock_client.get.call_args[1]["params"]["q"]
        assert "ebook_access" in q

    @patch("pyopds2_openlibrary.OpenLibraryDataProvider._count_for_mode")
    def test_fetch_facet_counts_shape_and_buyable_none(self, mock_count_for_mode):
        mock_count_for_mode.side_effect = lambda *args: None if args[1] == "buyable" else {
            "everything": 100,
            "ebooks": 50,
            "print_disabled": 35,
            "open_access": 25,
        }[args[1]]

        counts = fetch_facet_counts("cats")
        assert set(counts.keys()) == {"everything", "ebooks", "print_disabled", "open_access", "buyable"}
        assert counts["buyable"] is None

    @patch("pyopds2_openlibrary.OpenLibraryDataProvider._count_for_mode")
    def test_fetch_facet_counts_uses_known_mode_total_and_skips_call(self, mock_count_for_mode):
        mock_count_for_mode.return_value = 1

        counts = fetch_facet_counts("cats", known_mode="ebooks", known_total=42)

        assert counts["ebooks"] == 42
        called_modes = [call.args[1] for call in mock_count_for_mode.call_args_list]
        assert "ebooks" not in called_modes

    def test_build_facets_groups_and_links_and_rels(self):
        facets = build_facets(base_url="https://example.org/opds", query="fox", sort="new", mode="ebooks")

        # Opened in an order, so a Sort group last.
        assert len(facets) == 5
        assert facets[0]["metadata"]["title"] == "Access"
        assert facets[1]["metadata"]["title"] == "Language"
        assert facets[2]["metadata"]["title"] == "Format"
        assert facets[3]["metadata"]["title"] == "Accessibility"
        assert facets[4]["metadata"]["title"] == "Sort"

        availability_titles = [l["title"] for l in facets[0]["links"]]
        assert availability_titles == ["Everything", "Open Access", "Borrow", "Buy"]

        access_titles = [l["title"] for l in facets[3]["links"]]
        assert access_titles == ["General", "Print Disabled"]

        for link in facets[0]["links"]:
            assert link["type"] == "application/opds+json"
            assert "title" in link
            assert "href" in link

        active = next(l for l in facets[0]["links"] if l["title"] == "Borrow")
        assert has_rel(active, "self")

        everything = next(l for l in facets[0]["links"] if l["title"] == "Everything")
        parsed = parse_qs(urlparse(everything["href"]).query)
        assert parsed.get("query") == ["fox"]
        assert parsed.get("language") is None

        # Check Accessibility facet
        for link in facets[3]["links"]:
            assert link["type"] == "application/opds+json"
            assert "title" in link
            assert "href" in link

    def test_build_facets_media_type_links(self):
        facets = build_facets(
            base_url="https://example.org/opds",
            query="fox",
            sort="new",
            mode="everything",
            media_type="audiobook",
        )

        assert facets[2]["metadata"]["title"] == "Format"
        media_titles = [l["title"] for l in facets[2]["links"]]
        assert media_titles == ["All", "Books", "Audiobooks"]

        active = next(l for l in facets[2]["links"] if l["title"] == "Audiobooks")
        assert has_rel(active, "self")

        ebooks = next(l for l in facets[2]["links"] if l["title"] == "Books")
        parsed = parse_qs(urlparse(ebooks["href"]).query)
        assert parsed.get("media_type") == ["ebook"]

    def test_build_facets_number_of_items_and_none_behavior(self):
        counts = {
            "everything": 100,
            "ebooks": 80,
            "open_access": 30,
            "buyable": None,
        }
        facets = build_facets(
            base_url="https://example.org/opds",
            query="fox",
            sort="trending",
            mode="everything",
            total=123,
            availability_counts=counts,
        )

        for link in facets[0]["links"]:
            if "properties" in link:
                assert link["properties"]["numberOfItems"] in {100, 80, 30}

        availability_links = {l["title"]: l for l in facets[0]["links"]}
        assert availability_links["Everything"]["properties"]["numberOfItems"] == 100
        assert availability_links["Borrow"]["properties"]["numberOfItems"] == 80
        assert availability_links["Open Access"]["properties"]["numberOfItems"] == 30
        assert "properties" not in availability_links["Buy"]

    def test_build_facets_href_mode_and_sort_params(self):
        facets = build_facets(base_url="https://example.org/opds", query="my query", sort="", mode="everything")
        all_link = next(l for l in facets[0]["links"] if l["title"] == "Everything")
        parsed_all = parse_qs(urlparse(all_link["href"]).query)
        assert "mode" not in parsed_all
        assert parsed_all.get("language") is None
        assert parsed_all.get("query") == ["my query"]

        buyable_link = next(l for l in facets[0]["links"] if l["title"] == "Buy")
        parsed_buyable = parse_qs(urlparse(buyable_link["href"]).query)
        assert parsed_buyable.get("mode") == ["buyable"]

    def test_build_facets_keeps_the_query_in_every_link(self):
        # search() strips a baked-in ebook_access clause itself ("mode wins"),
        # so Everything need not rewrite the query to return everything.
        facets = build_facets(
            base_url="https://example.org/opds",
            query="cats ebook_access:[borrowable TO *]",
            mode="everything",
            sort="trending",
            title="Cats",
        )
        for group in facets:
            for link in group["links"]:
                assert parse_qs(urlparse(link["href"]).query)["query"] == ["cats ebook_access:[borrowable TO *]"]

    def test_each_facet_group_varies_one_parameter(self):
        facets = build_facets(
            base_url="https://example.org/opds",
            query="cats ebook_access:[borrowable TO *]",
            mode="ebooks",
            sort="trending",
            title="Cats",
        )
        for group in facets:
            params = [parse_qs(urlparse(l["href"]).query) for l in group["links"]]
            names = set().union(*params)
            varying = {n for n in names if len({tuple(p.get(n, [])) for p in params}) > 1}
            assert len(varying) == 1, (group["metadata"]["title"], varying)


class TestSearchModeHandling:
    @staticmethod
    def _solr_doc(
        key: str,
        title: str,
        ebook_access: str,
        availability_status: str,
        providers: list[dict],
    ) -> dict:
        return {
            "key": key,
            "title": title,
            "cover_i": 123,
            "ebook_access": ebook_access,
            "editions": {
                "docs": [
                    {
                        "key": key.replace("/works", "/books").replace("W", "M"),
                        "title": title,
                        "cover_i": 123,
                        "ebook_access": ebook_access,
                        "availability": {"status": availability_status},
                        "providers": providers,
                    }
                ]
            },
        }

    def _mock_search_response(self, mock_client):
        docs = [
            self._solr_doc(
                key="/works/OLP1W",
                title="Paid Available",
                ebook_access="borrowable",
                availability_status="borrow_available",
                providers=[{"price": "9.99 USD", "access": "borrow", "format": "epub", "url": "https://x/1"}],
            ),
            self._solr_doc(
                key="/works/OLF1W",
                title="Free Unavailable",
                ebook_access="borrowable",
                availability_status="borrow_unavailable",
                providers=[{"price": "0.00 USD", "access": "borrow", "format": "epub", "url": "https://x/2"}],
            ),
            self._solr_doc(
                key="/works/OLN1W",
                title="No Providers",
                ebook_access="borrowable",
                availability_status="borrow_available",
                providers=[],
            ),
        ]
        mock_response = MagicMock()
        mock_response.json.return_value = {"numFound": 99, "docs": docs}
        mock_response.raise_for_status.return_value = None
        mock_client.get.return_value = mock_response

    @patch("pyopds2_openlibrary._get_http_client")
    def test_search_default_query_unmodified(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        self._mock_search_response(mock_client)

        OpenLibraryDataProvider.search("cats")
        q = mock_client.get.call_args[1]["params"]["q"]
        assert "cats" in q
        assert "ebook_access" in q

    @patch("pyopds2_openlibrary._get_http_client")
    def test_search_everything_query_unmodified(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        self._mock_search_response(mock_client)

        OpenLibraryDataProvider.search("cats", facets={"mode": "everything"})
        q = mock_client.get.call_args[1]["params"]["q"]
        assert "cats" in q
        assert "ebook_access" in q

    @patch("pyopds2_openlibrary._get_http_client")
    def test_search_ebooks_appends_filter(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        self._mock_search_response(mock_client)

        OpenLibraryDataProvider.search("cats", facets={"mode": "ebooks"})
        q = mock_client.get.call_args[1]["params"]["q"]
        assert "printdisabled" in q

    @patch("pyopds2_openlibrary._get_http_client")
    def test_search_open_access_appends_filter(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        self._mock_search_response(mock_client)

        OpenLibraryDataProvider.search("cats", facets={"mode": "open_access"})
        q = mock_client.get.call_args[1]["params"]["q"]
        assert "public" in q

    @patch("pyopds2_openlibrary._get_http_client")
    def test_search_buyable_appends_ebooks_filter_with_guard(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        self._mock_search_response(mock_client)

        OpenLibraryDataProvider.search("cats", facets={"mode": "buyable"})
        q = mock_client.get.call_args[1]["params"]["q"]
        assert "printdisabled" in q

    @patch("pyopds2_openlibrary._get_http_client")
    def test_search_buyable_does_not_duplicate_existing_ebook_access_clause(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        self._mock_search_response(mock_client)
        query = "cats ebook_access:[printdisabled TO *]"

        OpenLibraryDataProvider.search(query, facets={"mode": "buyable"})
        q = mock_client.get.call_args[1]["params"]["q"]
        assert "ebook_access" in q

    @patch("pyopds2_openlibrary._get_http_client")
    def test_search_buyable_filters_records_and_total(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        self._mock_search_response(mock_client)

        result = OpenLibraryDataProvider.search("cats", facets={"mode": "buyable"})
        assert result.total == 1
        assert len(result.records) == 1
        assert all(_has_buyable_provider(r) for r in result.records)

    @patch("pyopds2_openlibrary._get_http_client")
    def test_search_ebooks_removes_records_without_acquisition_options(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        self._mock_search_response(mock_client)

        result = OpenLibraryDataProvider.search("cats", facets={"mode": "ebooks"})
        assert len(result.records) == 2
        assert all(r.editions and r.editions.docs and r.editions.docs[0].providers for r in result.records)

    @patch("pyopds2_openlibrary._get_http_client")
    def test_filtered_modes_sort_available_before_unavailable(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        self._mock_search_response(mock_client)

        result = OpenLibraryDataProvider.search("cats", facets={"mode": "ebooks"})
        assert result.records[0].title == "Paid Available"
        assert result.records[1].title == "Free Unavailable"


class TestSearchAcquisitionFilterAllModes:
    @staticmethod
    def _doc_with_providers(
        key: str,
        title: str,
        providers: list[dict] | None,
        description: str | None = None,
    ) -> dict:
        return {
            "key": key,
            "title": title,
            "cover_i": 123,
            "description": description,
            "ebook_access": "public",
            "editions": {
                "docs": [
                    {
                        "key": key.replace("/works", "/books").replace("W", "M"),
                        "title": title,
                        "cover_i": 123,
                        "providers": providers,
                    }
                ]
            },
        }

    def _mock_response_with_mixed_acquisition(self, mock_client):
        docs = [
            self._doc_with_providers(
                key="/works/OL31W",
                title="No providers",
                providers=[],
            ),
            self._doc_with_providers(
                key="/works/OL32W",
                title="Null urls only",
                providers=[{"url": None}, {"url": None}],
            ),
            self._doc_with_providers(
                key="/works/OL33W",
                title="Valid provider",
                providers=[{"url": "https://example.org/read", "access": "borrow", "format": "epub"}],
            ),
            self._doc_with_providers(
                key="/works/OL34W",
                title="Has description only",
                providers=[],
                description="Should still be filtered",
            ),
        ]
        mock_response = MagicMock()
        mock_response.json.return_value = {"numFound": 44, "docs": docs}
        mock_response.raise_for_status.return_value = None
        mock_client.get.return_value = mock_response

    @patch("pyopds2_openlibrary._get_http_client")
    def test_mode_everything_excludes_record_with_empty_providers(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        self._mock_response_with_mixed_acquisition(mock_client)

        result = OpenLibraryDataProvider.search("cats", facets={"mode": "everything"})
        titles = [r.title for r in result.records]
        assert "No providers" not in titles

    @patch("pyopds2_openlibrary._get_http_client")
    def test_mode_everything_excludes_record_with_all_null_provider_urls(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        self._mock_response_with_mixed_acquisition(mock_client)

        result = OpenLibraryDataProvider.search("cats", facets={"mode": "everything"})
        titles = [r.title for r in result.records]
        assert "Null urls only" not in titles

    @patch("pyopds2_openlibrary._get_http_client")
    def test_mode_everything_keeps_record_with_valid_provider_url(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        self._mock_response_with_mixed_acquisition(mock_client)

        result = OpenLibraryDataProvider.search("cats", facets={"mode": "everything"})
        titles = [r.title for r in result.records]
        assert "Valid provider" in titles

    @patch("pyopds2_openlibrary._get_http_client")
    def test_mode_everything_excludes_described_record_without_providers(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        self._mock_response_with_mixed_acquisition(mock_client)

        result = OpenLibraryDataProvider.search("cats", facets={"mode": "everything"})
        titles = [r.title for r in result.records]
        assert "Has description only" not in titles

    @patch("pyopds2_openlibrary._get_http_client")
    def test_mode_ebooks_excludes_record_without_providers(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        self._mock_response_with_mixed_acquisition(mock_client)

        result = OpenLibraryDataProvider.search("cats", facets={"mode": "ebooks"})
        titles = [r.title for r in result.records]
        assert "No providers" not in titles

    @patch("pyopds2_openlibrary._get_http_client")
    def test_mode_open_access_excludes_record_without_providers(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        self._mock_response_with_mixed_acquisition(mock_client)

        result = OpenLibraryDataProvider.search("cats", facets={"mode": "open_access"})
        titles = [r.title for r in result.records]
        assert "No providers" not in titles


class TestRequestTimeoutUsage:
    @patch("pyopds2_openlibrary._get_http_client")
    def test_fetch_languages_map_passes_timeout(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        _reset_languages_map_cache()
        mock_response = MagicMock()
        mock_response.json.return_value = []
        mock_response.raise_for_status.return_value = None
        mock_client.get.return_value = mock_response

        fetch_languages_map()

        expected = httpx.Timeout(connect=5.0, read=_REQUEST_TIMEOUT, write=5.0, pool=2.0)
        assert mock_client.get.call_args[1]["timeout"] == expected

    @patch("pyopds2_openlibrary._get_http_client")
    def test_resolve_preferred_edition_editions_request_passes_timeout(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        first_response = MagicMock()
        first_response.raise_for_status.return_value = None
        first_response.json.return_value = {
            "entries": [
                {
                    "key": "/books/OL40M",
                    "languages": [{"key": "/languages/eng"}],
                }
            ]
        }

        second_response = MagicMock()
        second_response.raise_for_status.return_value = None
        second_response.json.return_value = {
            "docs": [
                {
                    "editions": {
                        "docs": [
                            {
                                "key": "/books/OL40M",
                                "title": "Preferred",
                                "providers": [{"url": "https://example.org/book"}],
                            }
                        ]
                    }
                }
            ]
        }
        mock_client.get.side_effect = [first_response, second_response]

        _resolve_preferred_edition("/works/OL40W", "eng", ["key", "title", "providers"])

        expected = httpx.Timeout(connect=5.0, read=_REQUEST_TIMEOUT, write=5.0, pool=2.0)
        assert mock_client.get.call_args_list[0].kwargs["timeout"] == expected

    @patch("pyopds2_openlibrary._get_http_client")
    def test_resolve_preferred_edition_search_request_passes_timeout(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        first_response = MagicMock()
        first_response.raise_for_status.return_value = None
        first_response.json.return_value = {
            "entries": [
                {
                    "key": "/books/OL41M",
                    "languages": [{"key": "/languages/eng"}],
                }
            ]
        }

        second_response = MagicMock()
        second_response.raise_for_status.return_value = None
        second_response.json.return_value = {
            "docs": [
                {
                    "editions": {
                        "docs": [
                            {
                                "key": "/books/OL41M",
                                "title": "Preferred",
                                "providers": [{"url": "https://example.org/book"}],
                            }
                        ]
                    }
                }
            ]
        }
        mock_client.get.side_effect = [first_response, second_response]

        _resolve_preferred_edition("/works/OL41W", "eng", ["key", "title", "providers"])

        expected = httpx.Timeout(connect=5.0, read=_REQUEST_TIMEOUT, write=5.0, pool=2.0)
        assert mock_client.get.call_args_list[1].kwargs["timeout"] == expected

    @patch("pyopds2_openlibrary._get_http_client")
    def test_count_for_mode_passes_timeout(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_response = MagicMock()
        mock_response.json.return_value = {"numFound": 1}
        mock_response.raise_for_status.return_value = None
        mock_client.get.return_value = mock_response

        OpenLibraryDataProvider._count_for_mode("cats", "everything")

        expected = httpx.Timeout(connect=5.0, read=_REQUEST_TIMEOUT, write=5.0, pool=2.0)
        assert mock_client.get.call_args[1]["timeout"] == expected

    @patch("pyopds2_openlibrary._get_http_client")
    def test_search_passes_timeout(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "numFound": 1,
            "docs": [
                {
                    "key": "/works/OL42W",
                    "title": "Book",
                    "cover_i": 123,
                    "editions": {
                        "docs": [
                            {
                                "key": "/books/OL42M",
                                "title": "Book",
                                "cover_i": 123,
                                "providers": [{"url": "https://example.org/book"}],
                            }
                        ]
                    },
                }
            ],
        }
        mock_response.raise_for_status.return_value = None
        mock_client.get.return_value = mock_response

        OpenLibraryDataProvider.search("cats", facets={"mode": "everything"})

        expected = httpx.Timeout(connect=5.0, read=_REQUEST_TIMEOUT, write=5.0, pool=2.0)
        assert mock_client.get.call_args[1]["timeout"] == expected


class TestSearchTotalsByMode:
    @staticmethod
    def _mock_docs_with_buyable_and_non_buyable():
        return [
            {
                "key": "/works/OL51W",
                "title": "Paid",
                "cover_i": 123,
                "ebook_access": "public",
                "editions": {
                    "docs": [
                        {
                            "key": "/books/OL51M",
                            "title": "Paid",
                            "cover_i": 123,
                            "availability": {"status": "borrow_available"},
                            "providers": [{"url": "https://example.org/paid", "format": "epub", "price": "5.00 USD"}],
                        }
                    ]
                },
            },
            {
                "key": "/works/OL52W",
                "title": "Free",
                "cover_i": 123,
                "ebook_access": "public",
                "editions": {
                    "docs": [
                        {
                            "key": "/books/OL52M",
                            "title": "Free",
                            "cover_i": 123,
                            "availability": {"status": "borrow_available"},
                            "providers": [{"url": "https://example.org/free", "format": "epub", "price": "0.00 USD"}],
                        }
                    ]
                },
            },
        ]

    @patch("pyopds2_openlibrary._get_http_client")
    def test_mode_buyable_total_is_filtered_len(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_response = MagicMock()
        mock_response.json.return_value = {"numFound": 99, "docs": self._mock_docs_with_buyable_and_non_buyable()}
        mock_response.raise_for_status.return_value = None
        mock_client.get.return_value = mock_response

        result = OpenLibraryDataProvider.search("cats", facets={"mode": "buyable"})
        assert result.total == 1

    @patch("pyopds2_openlibrary._get_http_client")
    def test_mode_ebooks_total_uses_openlibrary_numfound(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_response = MagicMock()
        mock_response.json.return_value = {"numFound": 77, "docs": self._mock_docs_with_buyable_and_non_buyable()}
        mock_response.raise_for_status.return_value = None
        mock_client.get.return_value = mock_response

        result = OpenLibraryDataProvider.search("cats", facets={"mode": "ebooks"})
        assert result.total == 77

    @patch("pyopds2_openlibrary._get_http_client")
    def test_mode_everything_total_uses_openlibrary_numfound(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_response = MagicMock()
        mock_response.json.return_value = {"numFound": 66, "docs": self._mock_docs_with_buyable_and_non_buyable()}
        mock_response.raise_for_status.return_value = None
        mock_client.get.return_value = mock_response

        result = OpenLibraryDataProvider.search("cats", facets={"mode": "everything"})
        assert result.total == 66


class TestHttpClientSingleton:
    def test_same_client_returned(self):
        import pyopds2_openlibrary
        # Reset singleton for clean test
        pyopds2_openlibrary._http_client = None
        c1 = pyopds2_openlibrary._get_http_client()
        c2 = pyopds2_openlibrary._get_http_client()
        assert c1 is c2  # singleton
        # Cleanup
        pyopds2_openlibrary._http_client = None

    def test_client_keeps_connections_warm(self):
        import pyopds2_openlibrary
        pyopds2_openlibrary._http_client = None
        with patch("pyopds2_openlibrary.httpx.Client") as client_cls:
            pyopds2_openlibrary._get_http_client()
        pyopds2_openlibrary._http_client = None
        kwargs = client_cls.call_args.kwargs
        assert kwargs["http2"] is True
        # Under Open Library's idle timeout of about 62 s.
        assert kwargs["limits"].keepalive_expiry == 55.0

    def test_get_uses_client_not_httpx_get(self):
        from unittest.mock import patch, MagicMock
        import pyopds2_openlibrary
        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.raise_for_status.return_value = None
        mock_client.get.return_value = mock_response
        with patch('pyopds2_openlibrary._get_http_client', return_value=mock_client):
            pyopds2_openlibrary._get("https://openlibrary.org/search.json")
            mock_client.get.assert_called_once()


class TestGetRetries:
    @pytest.mark.parametrize("exc_type", [httpx.PoolTimeout, httpx.ReadTimeout, httpx.ConnectTimeout])
    @patch("pyopds2_openlibrary._time.sleep")
    @patch("pyopds2_openlibrary._get_http_client")
    def test_a_timeout_is_not_retried(self, mock_get_client, _sleep, exc_type):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_client.get.side_effect = exc_type("")

        with pytest.raises(exc_type):
            openlibrary._get("https://openlibrary.org/search.json")
        mock_client.get.assert_called_once()

    @patch("pyopds2_openlibrary._time.sleep")
    @patch("pyopds2_openlibrary._get_http_client")
    def test_a_dropped_connection_is_retried(self, mock_get_client, _sleep):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        ok = MagicMock(status_code=200)
        ok.raise_for_status.return_value = None
        mock_client.get.side_effect = [httpx.RemoteProtocolError("closed"), ok]

        assert openlibrary._get("https://openlibrary.org/search.json") is ok
        assert mock_client.get.call_count == 2
