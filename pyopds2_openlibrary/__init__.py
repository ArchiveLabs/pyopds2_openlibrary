import atexit as _atexit
import hashlib as _hashlib
import functools as _functools
import logging as _logging
import re as _re
import threading as _threading
import time as _time
import typing
import unicodedata as _unicodedata
from html.parser import HTMLParser as _HTMLParser
from typing import List, Optional, TypedDict, Union, cast
from typing_extensions import Literal
from urllib.parse import urlencode

import httpx
from markdown_it import MarkdownIt as _MarkdownIt
from pydantic import BaseModel, Field

_logger = _logging.getLogger(__name__)

from pyopds2_openlibrary.browsing import (
    BROWSE_CATEGORIES,
    READING_INTERESTS,
    category as browse_category,
    reading_interest,
    work_interest,
    subcategory as browse_subcategory,
)
from pyopds2 import (
    Catalog,
    DataProvider,
    DataProviderRecord,
    Contributor,
    Metadata,
    Navigation,
    Link,
    Publication,
)


# Force JSON-LD aliases (e.g. ``@type``) when serializing pyopds2 models.
# Upstream models declare ``alias="@type"`` on Metadata.type but do not default
# ``by_alias=True`` in ``model_dump``, so JSON output uses ``"type"`` instead
# of the spec-required ``"@type"``. Patch the base classes here so every
# caller — including app routes that construct ``Catalog`` directly — gets
# spec-compliant output.
def _patch_by_alias(cls):
    original = cls.model_dump

    def model_dump(self, **kwargs):
        kwargs.setdefault("by_alias", True)
        return original(self, **kwargs)

    cls.model_dump = model_dump


_patch_by_alias(Publication)
_patch_by_alias(Catalog)


class Subject(BaseModel):
    """An OPDS 2.0 subject object: a display name plus a browse link.

    Open Library subjects are free-text, not drawn from a controlled
    vocabulary (e.g. Thema), so a subject is a ``name`` and its ``links``.
    The one exception is a work's genre, which is drawn from the catalogue's
    own list, its browsing categories (``FEATURED_SUBJECTS``): it carries
    ``scheme`` (``SCHEME_GENRE``) and ``code``, the category's code, so a
    client can find it among the rest. So does the reading interest the
    work counts for (``SCHEME_INTEREST``, the interest's code).
    """
    name: str
    scheme: Optional[str] = None
    code: Optional[str] = None
    links: Optional[List[Link]] = None


# pyopds2 declares ``Metadata.subject`` as ``List[str]``, which rejects the
# richer object form OPDS 2.0 also permits. Widen it to accept Subject objects
# while keeping plain strings valid, then rebuild the model so the new
# annotation takes effect.
class GenreNavigation(Navigation):
    """A front-page navigation link, which OPDS 2.0 lets carry ``properties``
    as any link may; a genre's say which of the client's icons draws it
    (``{"icon": "crime"}``). pyopds2's ``Navigation`` declares none, so
    ``Catalog.navigation`` is widened below to emit them."""
    properties: Optional[dict] = None


Metadata.model_fields['subject'].annotation = Optional[List[Union[Subject, str]]]
Metadata.model_rebuild(force=True)
# Models that embed Metadata compiled their nested serializer against the old
# ``List[str]`` schema; rebuild them too so they emit Subject objects without
# Pydantic serialization warnings.
Publication.model_rebuild(force=True)
Catalog.model_fields['navigation'].annotation = Optional[List[Union[GenreNavigation, Navigation]]]
Catalog.model_rebuild(force=True)
Catalog.model_rebuild(force=True)


# Matches a single ``ebook_access:`` clause in a Solr query string —
# either a bare value (``ebook_access:public``), a range
# (``ebook_access:[printdisabled TO *]``) or a group
# (``ebook_access:(borrowable OR public)``). Used to strip a baked-in
# ebook_access clause before re-applying the user-selected availability mode.
# A bare value stops at a bracket: in ``(publisher:"X" ebook_access:public)``
# the ``)`` closes the query's own group, and without it Solr fails.
_EBOOK_ACCESS_CLAUSE_RE = _re.compile(r'\s*ebook_access:(?:\[[^\]]*\]|\([^)]*\)|[^\s()]+)')

# A query's own ``ebook_access:public``: not a negated one, and not the
# ``edition.`` one that only picks the edition a work leads with.
_PUBLIC_DOMAIN_CLAUSE_RE = _re.compile(r'(?<![\w.:-])ebook_access:public(?![\w])')


def public_domain_only(query: Optional[str]) -> bool:
    """Whether *query* asks for public domain books alone
    (``ebook_access:public``, as Standard Ebooks' shelves do).

    Such a query keeps its clause whatever the availability mode ("mode
    wins" does not apply to it): its books are the public domain books, in
    every mode that admits them, and none in a mode that does not. Its
    facets offer no Borrow and no Buy, and its answer changes slowly."""
    return bool(query) and _PUBLIC_DOMAIN_CLAUSE_RE.search(query) is not None


def _public_domain_mode(mode: str) -> Optional[str]:
    """The mode a public domain query is searched in: ``open_access`` when
    *mode* admits public domain books (everything, or a list with
    open_access), else ``None``: the mode admits none of its books."""
    modes = parse_modes(mode)
    return "open_access" if not modes or "open_access" in modes else None


def _availability_query(query: str, mode: str) -> tuple[str, str]:
    """*query* with the availability of *mode*, and the mode it is searched
    in (``_mode_ebook_access_clause``, ``_edition_scope_clause`` and the
    post-filter ``_passes_mode`` read it).

    Mode wins: any ebook_access clause baked into the query (a genre's
    ``[borrowable TO *]``) gives way to the mode's own, so that "Available
    to Borrow" on a genre filters on the borrow range alone. A public
    domain query (``public_domain_only``) is the exception: its books are
    the public domain ones in every mode, so it is searched in open_access,
    and in a mode that admits no public domain book it finds none.
    """
    stripped = _EBOOK_ACCESS_CLAUSE_RE.sub('', query).strip()
    if public_domain_only(query):
        searched = _public_domain_mode(mode)
        if searched is None:
            # Both clauses: no book is both.
            return f"{stripped} {_mode_ebook_access_clause(mode, public=False)} ebook_access:public".strip(), mode
        mode = searched
    return f"{stripped} {_mode_ebook_access_clause(mode)}".strip(), mode


# The availability options a public domain query's facets leave out: no
# public domain book is lent or sold.
_NOT_PUBLIC_DOMAIN_MODES = frozenset({"ebooks", "buyable"})

# A read that has not answered in this long is not going to make the page in
# time, and while it waits it holds one of the pool's connections; at 30 s a
# slow Open Library filled the pool and every other request failed waiting.
_REQUEST_TIMEOUT: float = 10.0

# Connections the shared client may hold to Open Library at once, per process.
# The app serves each page from a thread pool of 40 and a home page fans out
# to every carousel at once, so at 20 the pool, not the thread pool, was the
# narrowest point: a slow spell upstream filled it and unrelated single-request
# pages failed waiting for a slot. 64 covers the thread pool with fan-out room.
_MAX_CONNECTIONS: int = 64
_MAX_KEEPALIVE_CONNECTIONS: int = 32

# How long an idle connection stays in the pool. Open Library closes an idle
# connection after 62 to 65 s (measured 2026-12-04), so 55 s keeps it
# open across a short quiet spell without sending on a closed socket.
# At 30 s each request after 30 s of quiet paid for a new TLS handshake.
_KEEPALIVE_EXPIRY: float = 55.0

# HTTP status codes that indicate a transient server-side failure worth retrying.
_RETRY_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})
# Default delays between attempts (seconds): 3 total attempts — immediate, +0.25 s,
# +0.5 s. These requests are on the critical path of user-facing pages, so the
# total backoff budget is kept under ~1 s — a transient blip should cost a beat,
# not seconds. A 429 Retry-After header overrides the per-attempt delay when
# present (capped below to stay within the same budget).
_RETRY_DELAYS: tuple[float, ...] = (0.0, 0.25, 0.5)
# Cap on Retry-After so a server asking us to wait can't blow the ~1 s budget.
_RETRY_AFTER_MAX: float = 0.5
# Default User-Agent. OpenLibrary's edge blocks the default httpx UA with 403,
# so every outbound request must identify itself. Consumers should override
# via ``OpenLibraryDataProvider.USER_AGENT`` to include contact info.
DEFAULT_USER_AGENT: str = "pyopds2_openlibrary/1.0 (+https://github.com/ArchiveLabs/pyopds2_openlibrary)"


def _user_agent() -> str:
    """Return the active User-Agent string.

    Reads ``OpenLibraryDataProvider.USER_AGENT`` lazily so consumers can
    override it at runtime; falls back to ``DEFAULT_USER_AGENT`` before the
    class is defined or if the attribute is unset.
    """
    cls = globals().get("OpenLibraryDataProvider")
    ua = getattr(cls, "USER_AGENT", None) if cls is not None else None
    return ua or DEFAULT_USER_AGENT


_http_client: Optional[httpx.Client] = None
_http_client_lock = _threading.Lock()


def _get_http_client() -> httpx.Client:
    """Return the shared httpx.Client singleton (thread-safe, lazy init)."""
    global _http_client
    if _http_client is None:
        with _http_client_lock:
            if _http_client is None:
                # HTTP/2 sends the parallel calls of a page (a search, a
                # front page's carousels) over one connection, so they share
                # one handshake and the warm connection, not one each.
                _http_client = httpx.Client(
                    http2=True,
                    limits=httpx.Limits(
                        max_keepalive_connections=_MAX_KEEPALIVE_CONNECTIONS,
                        max_connections=_MAX_CONNECTIONS,
                        keepalive_expiry=_KEEPALIVE_EXPIRY,
                    ),
                    timeout=httpx.Timeout(
                        connect=5.0,
                        read=_REQUEST_TIMEOUT,
                        write=5.0,
                        pool=2.0,
                    ),
                )
                _atexit.register(_http_client.close)
    return _http_client


def _get(url: str, *, params=None, timeout: float = _REQUEST_TIMEOUT) -> httpx.Response:
    """``httpx.get`` with automatic retry on transient HTTP/network errors.

    Retries up to ``len(_RETRY_DELAYS) - 1`` times (default: 2 retries) for
    status codes in ``_RETRY_STATUS_CODES`` or for transport-level errors.
    Non-retryable HTTP errors (e.g. 404) are raised immediately.

    Respects the ``Retry-After`` response header on 429 replies, capped at
    ``_RETRY_AFTER_MAX`` seconds to avoid holding thread-pool threads too long.

    Timeouts are not retried. A pool timeout means every connection is busy,
    so another wait only queues behind them; a read timeout means Open
    Library is slow, so another attempt holds a connection for as long again.
    """
    delays = list(_RETRY_DELAYS)  # mutable copy so Retry-After can adjust future delays
    for i, delay in enumerate(delays):
        if delay:
            _time.sleep(delay)
        try:
            r = _get_http_client().get(
                url,
                params=params,
                timeout=httpx.Timeout(connect=5.0, read=timeout, write=5.0, pool=2.0),
                headers={"User-Agent": _user_agent()},
            )
            is_last = i == len(delays) - 1
            if r.status_code in _RETRY_STATUS_CODES and not is_last:
                # Honour Retry-After on 429; overwrite the *next* scheduled delay.
                if r.status_code == 429:
                    try:
                        delays[i + 1] = min(float(r.headers.get("Retry-After", "")), _RETRY_AFTER_MAX)
                    except (ValueError, IndexError):
                        pass
                continue
            r.raise_for_status()
            return r
        except httpx.TimeoutException:
            raise
        except httpx.TransportError:
            if i == len(delays) - 1:
                raise
    # All retries exhausted — raise_for_status surfaces the last response error.
    r.raise_for_status()
    return r  # unreachable; satisfies type checker


# ---------------------------------------------------------------------------
# A cache that the processes of a service share
# ---------------------------------------------------------------------------
#
# A service that runs more than one process (or restarts) can give the
# library a shared cache (memcached) on ``OpenLibraryDataProvider.CACHE``.
# The library keeps there what each search asks for again and again: the
# editions of each work (``editions_of_works``) and the Latin names of
# authors (``_resolve_latin_author_names``). Without a cache, the library
# asks Open Library each time, as before. A cache that fails is logged and
# skipped.

class SharedCache(typing.Protocol):
    """What the library needs of a shared cache. Each value is a dict that
    JSON can hold; a key that is not there is left out of ``get_many``."""

    def get_many(self, keys: list[str]) -> dict[str, dict]: ...

    def set_many(self, values: dict[str, dict], ttl: int) -> None: ...


# What a cache key may hold of a work or an author: an OLID, and nothing
# memcached refuses in a key.
_CACHE_KEY_PART = _re.compile(r"[A-Za-z0-9_-]{1,64}")


def _shared_cache() -> Optional[SharedCache]:
    cls = globals().get("OpenLibraryDataProvider")
    return getattr(cls, "CACHE", None) if cls is not None else None


def _cache_get(keys: list[str]) -> dict[str, dict]:
    """The entries of *keys* in the shared cache; none without a cache or
    when it fails."""
    cache = _shared_cache()
    if cache is None or not keys:
        return {}
    try:
        return cache.get_many(keys) or {}
    except Exception:
        _logger.warning("the shared cache failed to answer %d keys", len(keys), exc_info=True)
        return {}


def _cache_set(values: dict[str, dict], ttl: int) -> None:
    """Keeps *values* in the shared cache for *ttl* seconds, if there is one."""
    cache = _shared_cache()
    if cache is None or not values:
        return
    try:
        cache.set_many(values, ttl)
    except Exception:
        _logger.warning("the shared cache failed to keep %d keys", len(values), exc_info=True)



# Bounding box the covers server scales its ``-L`` rendition into. Mirrors
# ``image_sizes["L"]`` in openlibrary/coverstore/config.py.
_COVER_L_BOX = (500, 500)


def _fit_cover_size(
    width: Optional[int],
    height: Optional[int],
    box: tuple[int, int] = _COVER_L_BOX,
) -> Optional[tuple[int, int]]:
    """Pixel size the covers server serves for an original of *width* x
    *height* scaled into *box*, or ``None`` when the original size is unknown.
    """
    if not width or not height or width < 0 or height < 0:
        return None
    x, y = width, height
    if x > box[0]:
        y = max(y * box[0] // x, 1)
        x = box[0]
    if y > box[1]:
        x = max(x * box[1] // y, 1)
        y = box[1]
    return x, y


# The covers the Internet Archive keeps in zips of ten thousand, which
# ``covers.openlibrary.org`` answers with a redirect to
# ``archive.org/download/<item>/<zip>/<file>``: ``l_covers_0012`` holds
# ``l_covers_0012_62.zip``, which holds ``0012622149-L.jpg``. The address is
# the cover's id and nothing else, so a feed can name it and spare the
# reader's device that redirect.
#
# Only where the layout is this regular: the covers before 8,000,000 are in
# older items named otherwise, and those from ``_ARCHIVED_COVERS_END`` on were
# still on the covers server on 2026-12-07 (move it up as the archive takes
# more; one left behind only costs the redirect again).
_ARCHIVED_COVERS_START = 8_000_000
_ARCHIVED_COVERS_END = 15_360_000


def archived_cover_href(cover_id: int, size: str = "L") -> Optional[str]:
    """Where the Internet Archive keeps a cover, or ``None`` for one whose
    address its id does not say.

    A few covers inside the range were never put in their zip (those around
    14,625,000 answered 503 there on 2026-12-07), so this is never a
    publication's only cover: ``cover_links`` lists the covers server's
    address behind it.
    """
    if not _ARCHIVED_COVERS_START <= cover_id < _ARCHIVED_COVERS_END:
        return None
    item = f"{size.lower()}_covers_{cover_id // 1_000_000:04d}"
    batch = f"{item}_{cover_id // 10_000 % 100:02d}"
    return f"https://archive.org/download/{item}/{batch}.zip/{cover_id:010d}-{size}.jpg"


def cover_links(cover_id: int, width: Optional[int], height: Optional[int]) -> List[Link]:
    """A book's cover as a publication's ``images``: the ``-L`` rendition
    where the Internet Archive keeps it, when the id says where, and then at
    the covers server, which a client asks when the first does not answer.

    OPDS 2.0 §2.3: ``width``/``height`` describe the linked resource, so they
    are the size of the ``-L`` rendition, not of the Solr original.
    """
    size = _fit_cover_size(width, height)
    dimensions = {"width": size[0], "height": size[1]} if size else {}
    hrefs = [archived_cover_href(cover_id), f"https://covers.openlibrary.org/b/id/{cover_id}-L.jpg"]
    return [
        Link(href=href, type="image/jpeg", rel="cover", **dimensions)
        for href in hrefs if href
    ]


class BookSharedDoc(BaseModel):
    """Fields shared between OpenLibrary works and editions."""
    key: Optional[str] = None
    title: Optional[str] = None
    subtitle: Optional[str] = None
    description: Optional[str] = None
    cover_i: Optional[int] = None
    # Pixel size of the *original* upload behind ``cover_i``. The served
    # ``-L`` rendition is smaller; ``images()`` derives its size via
    # ``_fit_cover_size``.
    cover_width: Optional[int] = None
    cover_height: Optional[int] = None
    ebook_access: Optional[str] = None
    language: Optional[list[str]] = None
    ia: Optional[list[str]] = None
    # Aggregate rating is a work-level signal in OL's Solr index; editions
    # carry no ratings. Populated only on the work record.
    ratings_average: Optional[float] = None
    ratings_count: Optional[int] = None
    # Subjects are work-level display names; editions carry none.
    subject: Optional[list[str]] = None


class OpenLibraryDataRecord(BookSharedDoc, DataProviderRecord):

    class EditionAvailability(BaseModel):
        status: Literal["borrow_available", "borrow_unavailable",  "open", "private", "error"]

    class EditionProvider(BaseModel):
        """Basically the acquisition info for an edition."""
        access: Optional[str] = None
        # Any string: Open Library also says ``daisy``, ``djvu``, ``mobi`` and
        # ``txt``, and a Literal of four rejected the whole edition for one.
        format: Optional[str] = None
        price: Optional[str] = None
        """Book price, eg '0.00 USD'"""
        url: Optional[str] = None
        provider_name: Optional[str] = None
        # The provider's own OPDS publication for this printing (its feed's
        # ``rel="self"``), recorded by Open Library at harvest; and the
        # provider's name for readers. Both absent on synthesized rows.
        source_url: Optional[str] = None
        feed_name: Optional[str] = None

    class EditionAcquisition(BaseModel):
        """One row of Open Library's ``opds_acquisitions``: an OPDS 2.0
        acquisition link as the catalogue states it, synthesized for the
        Internet Archive or harvested from a provider's own feed (then it
        may carry ``properties.price``)."""
        rel: str
        href: str
        type: Optional[str] = None
        provider_name: Optional[str] = None
        properties: Optional[dict] = None
        # As on ``EditionProvider``: the harvested feed's ``rel="self"`` for
        # the publication this row came from, and the feed's display name.
        source_url: Optional[str] = None
        feed_name: Optional[str] = None

        model_config = {"extra": "allow"}

    class EditionDoc(BookSharedDoc):
        """Open Library edition document."""
        availability: Optional["OpenLibraryDataRecord.EditionAvailability"] = None
        providers: Optional[list["OpenLibraryDataRecord.EditionProvider"]] = None
        publish_year: Optional[list[int]] = None
        opds_acquisitions: Optional[list["OpenLibraryDataRecord.EditionAcquisition"]] = None
        # The Archive collections the printing's ``ia`` items sit in: the
        # only sign Open Library gives that an Archive copy is a recording
        # when no acquisition row says audio (``archive_copy_is_audio``).
        ia_collection: Optional[list[str]] = None

    class EditionsResultSet(BaseModel):
        numFound: Optional[int] = None
        start: Optional[int] = None
        numFoundExact: Optional[bool] = None
        docs: Optional[list["OpenLibraryDataRecord.EditionDoc"]] = None

    author_key: Optional[list[str]] = Field(
        None, description="List of author keys"
    )
    author_name: Optional[list[str]] = Field(
        None, description="List of author names"
    )
    editions: Optional["OpenLibraryDataRecord.EditionsResultSet"] = Field(
        None, description="Editions information (nested structure)"
    )
    number_of_pages_median: Optional[int] = None
    id_librivox: Optional[list[str]] = None
    # The ``language`` the search that found this record was made with, so a
    # work's self link can echo it: the editions a work lists depend on it.
    # Not a Solr field, never serialised.
    request_language: Optional[str] = Field(None, exclude=True)
    # Likewise the ``media_type``: under ``audiobook`` a work lists its
    # recordings alone. Not a Solr field, never serialised.
    request_media_type: Optional[str] = Field(None, exclude=True)
    # Likewise the ``prefer_provider``: that provider's offers lead the
    # card's alternates. Not echoed in the self link, which names the
    # edition the card leads with, and that is enough to lead with it again.
    # Not a Solr field, never serialised.
    request_provider: Optional[str] = Field(None, exclude=True)
    # The editions the work's own document lists for the same reader, when a
    # feed composed them (``list_editions``), so a card carries the same
    # alternates as the page it opens. Not a Solr field, never serialised.
    listed_editions: Optional[list["OpenLibraryDataRecord.EditionDoc"]] = Field(None, exclude=True)
    # Whether the feed tried to compose them and failed (``list_editions``):
    # the card then says so on its self link (``EDITIONS_SURFACED``), since
    # its one alternate would otherwise read as a work with one edition.
    # Not a Solr field, never serialised.
    editions_surfaced: bool = Field(False, exclude=True)
    # Where the search found this record among its results, before the ones
    # that can be had now were put first (``put_available_first``): the order
    # to go back to when the loans' states are read again. Not a Solr field,
    # never serialised.
    request_position: Optional[int] = Field(None, exclude=True)

    @property
    def type(self) -> str:
        # Prefer the surfaced edition's own provider formats over the work-level
        # ``id_librivox`` flag: a work can have a LibriVox recording on one
        # edition while the edition we are returning is an ebook (epub/pdf).
        edition = self.editions.docs[0] if self.editions and self.editions.docs else None
        if edition and archive_copy_is_audio(edition):
            return "http://schema.org/Audiobook"
        if edition and edition.providers:
            has_audio = any(p.format == "audio" for p in edition.providers)
            has_ebook = any(p.format in _DOWNLOADABLE_FORMATS for p in edition.providers)
            if has_ebook and not has_audio:
                return "http://schema.org/Book"
            if has_audio:
                return "http://schema.org/Audiobook"
        if self.id_librivox:
            return "http://schema.org/Audiobook"
        return "http://schema.org/Book"

    def links(self, provider: Optional[str] = None) -> List[Link]:
        """The surfaced edition's links; with *provider*, only that
        provider's acquisitions (``/books/OL…M?provider=``, the address a
        work gives the second of two offers that would share this one)."""
        edition = self.editions.docs[0] if self.editions and self.editions.docs else None
        book = edition or self
        opds_base = OpenLibraryDataProvider.OPDS_BASE_URL or f"{OpenLibraryDataProvider.BASE_URL}/opds"
        scope = f"?{urlencode({'provider': provider})}" if provider else ""

        links: list[Link] = [
            Link(
                rel="self",
                href=f"{opds_base}{book.key}{scope}",
                type="application/opds-publication+json",
            ),
            Link(
                rel="alternate",
                href=f"{OpenLibraryDataProvider.BASE_URL}{book.key}",
                type="text/html",
            ),
            Link(
                rel="alternate",
                href=f"{OpenLibraryDataProvider.BASE_URL}{book.key}.json",
                type="application/json",
            ),
        ]

        seen: set[tuple[str, str | None]] = set()
        if edition and edition.providers:
            for acquisition in edition.providers:
                if not acquisition.url:
                    continue
                if provider and acquisition.provider_name != provider:
                    continue
                for link in ol_acquisition_to_opds_links(edition, acquisition):
                    key = (link.href, link.type)
                    if key not in seen:
                        seen.add(key)
                        links.append(link)
        if edition:
            for link in harvested_download_links(edition, provider):
                key = (link.href, link.type)
                if key not in seen:
                    seen.add(key)
                    links.append(link)

        # When no audio link was produced by the edition providers but the work
        # has a LibriVox recording, add the LibriVox catalog page as a fallback.
        # Skip the fallback when the surfaced edition is clearly an ebook
        # (has epub/pdf providers): a work-level LibriVox recording belongs on
        # a different edition and would be misleading on an ebook entry.
        has_audio = any(
            lnk.type in ("audio/mpeg", "application/audiobook+json")
            or lnk.href.startswith("https://librivox.org")
            for lnk in links
        )
        edition_has_ebook = bool(
            edition
            and edition.providers
            and any(p.format in _DOWNLOADABLE_FORMATS for p in edition.providers)
        )
        if self.id_librivox and not has_audio and not edition_has_ebook and not provider:
            links.append(Link(
                rel="alternate",
                href=f"https://librivox.org/{self.id_librivox[0]}",
                type="text/html",
                title="LibriVox",
            ))

        return links

    def images(self) -> Optional[List[Link]]:
        edition = self.editions.docs[0] if self.editions and self.editions.docs else None
        book = edition or self
        if not book.cover_i:
            return None
        return cover_links(book.cover_i, book.cover_width, book.cover_height)

    def _authors(self, language: Optional[str] = None) -> Optional[List[Contributor]]:
        """The work's authors, each linked to their Open Library page and
        their OPDS page. The OPDS page carries *language* (by default the
        one the search was made with), so a reader who follows it from a
        card sees the author's books in the languages they asked for."""
        if language is None:
            language = self.request_language
        query = f"?{urlencode({'language': language})}" if language else ""
        if self.author_name and self.author_key:
            opds_base = OpenLibraryDataProvider.OPDS_BASE_URL or OpenLibraryDataProvider.BASE_URL
            return [
                Contributor(
                    name=name,
                    links=[
                        Link(
                            href=f"{OpenLibraryDataProvider.BASE_URL}/authors/{key}",
                            type="text/html",
                            rel="author",
                        ),
                        Link(
                            href=f"{opds_base}/authors/{key}{query}",
                            type="application/opds+json",
                            rel="author",
                        ),
                        author_portrait_link(key),
                    ],
                )
                for name, key in zip(self.author_name, self.author_key)
            ]
        if self.author_name:
            return [Contributor(name=name) for name in self.author_name]
        return None

    def _aggregate_rating(self) -> Optional[dict]:
        # Ratings are work-level in OL — read from ``self`` (the work), never
        # the surfaced edition. Omit entirely for unrated works so consumers
        # don't see a meaningless ``ratingValue: 0``. schema.org/AggregateRating
        # (OL uses a 1–5 scale).
        if self.ratings_count and self.ratings_average:
            return {
                "@type": "AggregateRating",
                "ratingValue": round(self.ratings_average, 2),
                "ratingCount": self.ratings_count,
                "bestRating": 5,
                "worstRating": 1,
            }
        return None

    def _subjects(self, language: Optional[str] = None) -> Optional[List[Subject]]:
        # Subjects are work-level. Emit at most 10 as navigable OPDS subject
        # objects whose link browses the app's /search by subject name. Embedded
        # double-quotes are stripped so the Solr quoted clause can't break; the
        # name keeps its original text. Omit entirely for works with no subjects.
        # Colon-separated subjects (e.g. ``content_warning:cover``) are machine
        # tags, not human-readable, so they are filtered out before slicing.
        if not self.subject:
            return None
        opds_base = OpenLibraryDataProvider.OPDS_BASE_URL or f"{OpenLibraryDataProvider.BASE_URL}/opds"
        subjects = []
        # The genre first, marked by its scheme, and linked to the same feed
        # as the work's Popular in shelf (related_links).
        genre = work_genre(self.subject)
        if genre is not None:
            subjects.append(Subject(
                name=genre["presentable_name"],
                scheme=SCHEME_GENRE,
                code=genre_code(genre),
                links=[Link(
                    type="application/opds+json",
                    href=genre_href(
                        f"{opds_base}/search", genre,
                        language=language if language is not None else self.request_language,
                    ),
                )],
            ))
        # Then the reading interest it counts for, the most specific one,
        # marked by its own scheme and linked to the interest's books: what a
        # client counts a reader's library by.
        interest = work_interest(self.subject)
        if interest is not None:
            subjects.append(Subject(
                name=interest["presentable_name"],
                scheme=SCHEME_INTEREST,
                code=interest["code"],
                links=[Link(
                    type="application/opds+json",
                    href=genre_href(
                        f"{opds_base}/search", interest,
                        language=language if language is not None else self.request_language,
                    ),
                )],
            ))
        human_readable = [name for name in self.subject if ":" not in name]
        for name in human_readable[:10]:
            query = f'subject:"{name.replace(chr(34), "")}"'
            href = f"{opds_base}/search?" + urlencode({"query": query, "title": name})
            subjects.append(Subject(name=name, links=[Link(type="application/opds+json", href=href)]))
        return subjects or None

    def metadata(self) -> Metadata:
        """This record as the metadata of its surfaced edition."""
        edition = self.editions.docs[0] if self.editions and self.editions.docs else None
        book = edition or self

        desc = book.description
        if not desc and self.description:
            langs = book.language or self.language or []
            if "eng" in langs:
                desc = self.description

        return Metadata(
            type=self.type,
            title=book.title or self.title or "Untitled",
            subtitle=book.subtitle,
            author=self._authors(),
            description=(markdown_to_html(desc) or None) if desc else None,
            language=[lang for marc_lang in (book.language or []) if (lang := marc_language_to_iso_639_1(marc_lang))],
            published=edition_published(edition) if edition else None,
            # TODO: Use the edition-specific pagecount
            numberOfPages=self.number_of_pages_median,
            aggregateRating=self._aggregate_rating(),
            subject=self._subjects(),
        )

    # -- The work, and the editions it lists ---------------------------------

    def to_edition_publication(self, provider: Optional[str] = None) -> Publication:
        """The surfaced edition as a publication of its own: the document at
        ``/books/OL…M``, terminal — its own metadata, cover and acquisition
        links, and the Archive's document as its one alternate when the
        Archive holds it. With *provider*, that provider's links alone."""
        return Publication(metadata=self.metadata(), links=self.links(provider), images=self.images())

    def to_publication(self) -> Publication:
        """A record in a feed is a work (see ``to_work_publication``)."""
        return self.to_work_publication()

    def work_olid(self) -> str:
        return (self.key or "").split("/")[-1]

    def work_self_href(
        self,
        language: Optional[str] = None,
        edition: Optional[str] = None,
        media_type: Optional[str] = None,
    ) -> str:
        """``…/opds/works/OL…W``, with the request's ``language`` and
        ``media_type`` echoed (the editions listed depend on both) and the
        ``edition`` the document leads with, so that following the link again
        shows the same printing however the ranking has moved since."""
        opds_base = OpenLibraryDataProvider.OPDS_BASE_URL or f"{OpenLibraryDataProvider.BASE_URL}/opds"
        href = f"{opds_base}/works/{self.work_olid()}"
        params = [f"language={language}"] if language else []
        if lists_recordings(media_type):
            params.append("media_type=audiobook")
        if edition:
            params.append(f"edition={edition}")
        return f"{href}?{'&'.join(params)}" if params else href

    def work_metadata(
        self, editions: list["OpenLibraryDataRecord.EditionDoc"], language: Optional[str] = None
    ) -> Metadata:
        """The work's own words, with what a card needs from its editions:
        the first edition's type, and the languages of the editions listed."""
        languages: list[str] = []
        for edition in editions:
            for marc in edition.language or []:
                iso = marc_language_to_iso_639_1(marc)
                if iso and iso not in languages:
                    languages.append(iso)
        if not languages:
            languages = [iso for marc in (self.language or []) if (iso := marc_language_to_iso_639_1(marc))]

        # The first edition's description if it has one, else the work's —
        # under the same guard as an edition: only when English is among the
        # languages on the page, so a French edition is not described in English.
        desc = editions[0].description if editions else None
        if not desc and self.description and (not languages or "en" in languages):
            desc = self.description

        # The title is the printing's: the document names the edition it
        # leads with (``work_self_href``), and a translation or a new edition
        # can be titled otherwise than the work.
        first = editions[0] if editions else None
        title = (first.title if first else None) or self.title
        subtitle = first.subtitle if first and first.title else self.subtitle
        return Metadata(
            type=edition_type(first) if first else self.type,
            title=title or "Untitled",
            subtitle=subtitle,
            author=self._authors(language),
            description=(markdown_to_html(desc) or None) if desc else None,
            language=languages or None,
            numberOfPages=self.number_of_pages_median,
            aggregateRating=self._aggregate_rating(),
            subject=self._subjects(language),
        )

    def to_work_publication(
        self,
        editions: Optional[list["OpenLibraryDataRecord.EditionDoc"]] = None,
        language: Optional[str] = None,
        pinned: bool = False,
        media_type: Optional[str] = None,
    ) -> Publication:
        """This work as an OPDS publication whose ``rel=alternate`` links of
        the publication type are its editions, best offer first.

        *editions* defaults to the ones Solr surfaced on this record (a feed's
        one), ranked; the work route passes the composed list. *language*
        defaults to the one the search was made with. The first edition is
        the one the document leads with, and its self link names it. With
        *pinned* the first edition leads although another ranks better: it
        was asked for by name.
        """
        surfaced = editions is None and self.listed_editions is None and self.editions_surfaced
        if editions is None:
            editions = self.listed_editions or (
                rank_editions(list(self.editions.docs)) if self.editions and self.editions.docs else []
            )
        if language is None:
            language = self.request_language
        if media_type is None:
            media_type = self.request_media_type
        lead = edition_olid(editions[0]) if editions else None
        links: list[Link] = [
            Link(
                rel="self", href=self.work_self_href(language, lead, media_type), type=PUBLICATION_TYPE,
                **({"properties": {"editions": EDITIONS_SURFACED}} if surfaced else {}),
            ),
            Link(rel="alternate", href=f"{OpenLibraryDataProvider.BASE_URL}{self.key}", type="text/html"),
            Link(rel="alternate", href=f"{OpenLibraryDataProvider.BASE_URL}{self.key}.json", type="application/json"),
        ]
        links.extend(edition_alternate_links(
            editions, self.author_name, editions[0].key if pinned and editions else None, self.request_provider,
        ))
        links.extend(source_links(editions))
        links.extend(related_links(self.author_name, self.author_key, self.subject, language))
        if editions and self.key and self.key.startswith("/works/"):
            links.append(Link(
                rel=REL_EDITIONS,
                href=work_editions_href(self.work_olid(), language, media_type),
                type="application/opds+json",
                title="All editions",
            ))
        return Publication(
            metadata=self.work_metadata(editions, language),
            links=links,
            images=self._work_images(editions),
        )

    def _work_images(self, editions: list["OpenLibraryDataRecord.EditionDoc"]) -> Optional[List[Link]]:
        """The cover of the first edition that has one, else the work's."""
        for book in [*editions, self]:
            if book.cover_i:
                return cover_links(book.cover_i, book.cover_width, book.cover_height)
        return None


class OpenLibraryLanguageStub(TypedDict):
    key: str
    name: Optional[str]
    identifiers: dict[str, list[str]] | None


# Non-IA provider formats that produce acquisition links.
# epub and pdf are direct downloads.  "web" is normally a plain website link
# and is excluded — except when access="buy", which indicates a purchase link
# to a bookstore (e.g. Better World Books).  "audio" is omitted because
# audio providers (e.g. Librivox) are already surfaced via the IA webpub link.
_DOWNLOADABLE_FORMATS: frozenset[str] = frozenset({"epub", "pdf"})



def _build_ia_alternate_link(edition: OpenLibraryDataRecord.EditionDoc) -> Link:
    """Build an alternate link for an Internet Archive provider.

    Produces a ``rel=alternate`` link to the IA webpub manifest endpoint.
    An ``authenticate`` property tells the client where to obtain credentials.

    Link schema: https://github.com/readium/webpub-manifest/blob/master/schema/link.schema.json
    """
    if not edition.ia:
        raise ValueError("edition.ia must be non-empty to build an IA alternate link")
    return Link(
        title="Internet Archive",
        href=_ia_webpub_href(edition.ia[0]),
        rel="alternate",
        type=PUBLICATION_TYPE,
        properties={"authenticate": dict(_IA_AUTHENTICATE)},
    )


def _ia_webpub_href(identifier: str) -> str:
    return f"https://archive.org/services/loans/loan/?action=webpub&identifier={identifier}&opds=1"


_IA_AUTHENTICATE = {
    "href": "https://archive.org/services/loans/loan/?action=authentication_document",
    "type": "application/opds-authentication+json",
}


def _build_external_acquisition_link(
    edition: OpenLibraryDataRecord.EditionDoc,
    acq: OpenLibraryDataRecord.EditionProvider,
) -> Link:
    """Build an acquisition link for a non-IA provider (e.g. Standard Ebooks).

    ``availability`` is only set for borrow/loan links — purchase links
    (``access="buy"``) are independent of the edition's loan state.

    ``indirectAcquisition`` is only set for downloadable formats (epub, pdf)
    where the link leads to a file rather than a web page.  Setting it on
    web purchase links is circular (``text/html`` → ``text/html``) and
    confuses OPDS clients.
    """
    rel = f'http://opds-spec.org/acquisition/{acq.access}' if acq.access else 'http://opds-spec.org/acquisition'
    if edition.ebook_access == "public":
        rel = "http://opds-spec.org/acquisition/open-access"

    link = Link(
        href=acq.url,
        rel=rel,
        type=map_ol_format_to_mime(acq.format) if acq.format else None,
        properties={}
    )

    # availability reflects loan/access state — not meaningful for purchase links.
    if acq.access != "buy":
        if edition.ebook_access:
            link.properties["availability"] = "unavailable"
            if edition.ebook_access == "public":
                link.properties["availability"] = "available"
        # availability.status represents loan state (checked in/out) — only applies to
        # borrowable books. Public/open-access books are always available regardless of
        # loan state, so we skip this block for them to avoid overriding the correct value.
        if edition.availability and edition.ebook_access != "public":
            status = edition.availability.status
            if status == "open" or status == "borrow_available":
                link.properties["availability"] = "available"
            elif status in ("private", "error", "borrow_unavailable"):
                link.properties["availability"] = "unavailable"

    if acq.provider_name:
        link.title = acq.provider_name
        # indirectAcquisition describes a DRM acquisition chain (e.g. ACSM → epub).
        # Only set it for downloadable formats — not for web purchase pages where
        # the type would be text/html → text/html (circular and meaningless).
        if acq.format in _DOWNLOADABLE_FORMATS:
            link.properties["indirectAcquisition"] = [
                {
                    "type": link.type,
                    "title": acq.provider_name,
                }
            ]

    if acq.price:
        amount = _parse_price_amount(acq.price)
        price_parts = acq.price.split(maxsplit=1)
        currency = price_parts[1] if len(price_parts) > 1 else None
        if amount is not None and currency:
            link.properties["price"] = {
                "value": amount,
                "currency": currency,
            }

    return link


def ol_acquisition_to_opds_links(
    edition: OpenLibraryDataRecord.EditionDoc,
    acq: OpenLibraryDataRecord.EditionProvider,
) -> List[Link]:
    """Convert an OL provider into zero or more OPDS links.

    IA providers → webpub alternate link (consistent reader UX).
    epub / pdf → acquisition download link.
    web + access="buy" → purchase link to an external bookstore.
    other web / audio → omitted (generic website links or Librivox audio
        already covered by the IA webpub alternate).
    """
    if not acq.url:
        raise ValueError("Provider URL is required for acquisition links")

    if acq.provider_name == "ia" and edition.ia:
        # All IA providers for the same edition share the same webpub URL.
        # Deduplication in links() (keyed on href+type) keeps only one copy.
        return [_build_ia_alternate_link(edition)]

    # Include web-format links only when they are explicit purchase links
    # (access="buy").  Generic web links (read online, browse) are excluded.
    if acq.format == "web" and acq.access != "buy":
        return []

    if acq.format not in _DOWNLOADABLE_FORMATS and acq.format != "web":
        return []

    return [_build_external_acquisition_link(edition, acq)]


def map_ol_format_to_mime(ol_format: Literal['web', 'pdf', 'epub', 'audio', 'daisy', 'djvu', 'mobi', 'txt'] | str) -> Optional[str]:
    """Map Open Library format strings to MIME types."""
    mapping = {
        'web': 'text/html',
        'pdf': 'application/pdf',
        'epub': 'application/epub+zip',
        'audio': 'audio/mpeg',
        'daisy': 'application/daisy+zip',
        'djvu': 'image/vnd.djvu',
        'mobi': 'application/x-mobipocket-ebook',
        'txt': 'text/plain',
    }
    return mapping.get(ol_format, 'application/octet-stream')


# ---------------------------------------------------------------------------
# The editions of a work
# ---------------------------------------------------------------------------
#
# A work is an OPDS publication whose ``rel="alternate"`` links of type
# ``application/opds-publication+json`` are its editions, one per edition,
# best offer first. Each points straight at the document that serves the
# edition — the Internet Archive's webpub for a printing the Archive holds,
# the edition document here otherwise — and carries a hint of what it points
# at under ``properties.edition``, so a client draws the list without
# fetching any of them. The hint is a summary; the document is the truth.
#
# Open Library's search answers one edition per work per call, so a work's
# list is composed: one call per (language, access tier), each asking for
# the best edition under that pair. The tier clause in ``q``, scoped to
# editions, is what keeps an edition with no usable offer out of the list;
# there is no post-filter.

_OPDS_ACQUISITION = "http://opds-spec.org/acquisition"
REL_OPEN_ACCESS = f"{_OPDS_ACQUISITION}/open-access"
REL_BORROW = f"{_OPDS_ACQUISITION}/borrow"
REL_BUY = f"{_OPDS_ACQUISITION}/buy"
PUBLICATION_TYPE = "application/opds-publication+json"
_AUDIOBOOK_TYPES = ("application/audiobook+json",)

# The box the covers server scales its ``-M`` rendition into
# (``image_sizes["M"]`` in openlibrary/coverstore/config.py).
_COVER_M_BOX = (180, 360)

# How a provider is named to a reader. Anything not listed is its
# ``provider_name`` with the underscores as spaces, capitalised.
_DISTRIBUTOR_NAMES = {
    "ia": "Internet Archive",
    "standard_ebooks": "Standard Ebooks",
    "gutenberg": "Project Gutenberg",
    "project_gutenberg": "Project Gutenberg",
    "librivox": "LibriVox",
    "bwb": "Better World Books",
    "better_world_books": "Better World Books",
    # How Open Library's harvested ``opds_acquisitions`` spell it.
    "betterworldbooks": "Better World Books",
}

# A provider's own catalogue, for the providers that publish one a client
# can open: the ``rel="collection"`` link a work carries for each source
# among its editions. A provider not listed has none (Standard Ebooks'
# asks for a patron, LibriVox has no feed), and what it offers is listed
# here and nowhere else.
_SOURCE_FEEDS = {
    "ia": "https://archive.org/services/opds",
    "bwb": "https://www.betterworldbooks.com/opds",
    "better_world_books": "https://www.betterworldbooks.com/opds",
    "betterworldbooks": "https://www.betterworldbooks.com/opds",
    "gutenberg": "https://opds-test.pglaf.org/opds/",
    "project_gutenberg": "https://opds-test.pglaf.org/opds/",
}

# The access tiers an edition is asked for, best first. Print-disabled
# printings are added, last, only under ``access=print_disabled``: the
# reader who may borrow them still gets every other printing too.
_EDITION_TIERS = ("public", "borrowable")
_PRINT_DISABLED_TIERS = (*_EDITION_TIERS, "printdisabled")

# A provider a search may ask to be listed first (``prefer_provider``), as
# Open Library names it in ``ebook_provider`` and ``provider_name``.
_PROVIDER_NAME = _re.compile(r"[a-z][a-z0-9_]*")


def canonical_provider(provider: Optional[str]) -> Optional[str]:
    """*provider* when it is a provider's name, else None (no preference)."""
    provider = (provider or "").strip().lower()
    return provider if _PROVIDER_NAME.fullmatch(provider) else None


def _provider_edition_clause(provider: str) -> str:
    """The ``edition.``-scoped clause for the printings *provider* offers.
    Not ``edition.ebook_provider:``, which Open Library leaves out of the
    edition query altogether (it is not among the fields it carries over to
    editions), so the work kept leading with an Archive printing; an
    edition's identifier at the provider (``id_standard_ebooks``) is carried
    over, and only that provider's printings have one. The Archive's is
    ``ia``."""
    return "edition.ia:*" if provider == "ia" else f"edition.id_{provider}:*"


class EditionOffer(typing.NamedTuple):
    """The one offer an edition is listed for: its relation, who makes it,
    its price if it has one, the loan state if it is a loan, and the
    provider's own publication of it and name for itself when Open Library
    recorded them from the provider's feed."""
    rel: str
    provider_name: Optional[str]
    price: Optional[dict]
    availability: Optional[str]
    source_url: Optional[str] = None
    feed_name: Optional[str] = None


def distributor_name(provider_name: Optional[str], feed_name: Optional[str] = None) -> Optional[str]:
    """The feed's own name when Open Library recorded one, else ours for the
    provider."""
    if feed_name:
        return feed_name
    if not provider_name:
        return None
    return _DISTRIBUTOR_NAMES.get(provider_name) or provider_name.replace("_", " ").title()


def _source_url(url: Optional[str]) -> Optional[str]:
    """A recorded source publication, if it is one a client can follow."""
    return url if isinstance(url, str) and url.startswith("https://") else None


# FALLBACK, to be reviewed on 2027-01-06: keep it or remove it?
#
# Open Library records each harvested row's ``source_url`` (the feed's
# ``rel="self"``) since internetarchive/openlibrary#14054, deployed
# 2026-11-04, but only for rows harvested after that. Until Better World
# Books is re-harvested its rows have none, so this works the publication's
# address out of the purchase href as was done before. Remove it once
# search.json shows ``source_url`` on Better World Books rows; it applies
# only to a row without one.
_LEGACY_PROVIDER_PUBLICATIONS: dict[str, tuple["_re.Pattern[str]", str]] = {
    "betterworldbooks": (
        _re.compile(r"^https://www\.betterworldbooks\.com/purchase/(\d{13})/?$"),
        "https://www.betterworldbooks.com/opds/publication/{0}",
    ),
}


def _row_source(row: "OpenLibraryDataRecord.EditionAcquisition") -> Optional[str]:
    """The provider's own publication for a row: the ``source_url`` Open
    Library recorded, else the legacy fallback above."""
    recorded = _source_url(row.source_url)
    if recorded:
        return recorded
    legacy = _LEGACY_PROVIDER_PUBLICATIONS.get(row.provider_name or "")
    if legacy is not None and (match := legacy[0].match(row.href)):
        return legacy[1].format(*match.groups())
    return None


def _availability_state(edition: OpenLibraryDataRecord.EditionDoc) -> Optional[str]:
    status = edition.availability.status if edition.availability else None
    if status in ("open", "borrow_available"):
        return "available"
    if status in ("borrow_unavailable", "private", "error"):
        return "unavailable"
    return None


def _price_in(properties: Optional[dict]) -> Optional[dict]:
    price = (properties or {}).get("price")
    if isinstance(price, dict) and isinstance(price.get("value"), (int, float)) and price.get("currency"):
        return {"value": price["value"], "currency": price["currency"]}
    return None


def offer_rank(rel: str, availability: Optional[str], price: Optional[dict]) -> tuple[int, float]:
    """Where an offer sorts: free, then a loan that can be taken now, then a
    loan whose state is unknown, then one that is checked out, then for sale
    cheapest first, then anything else."""
    if rel == REL_OPEN_ACCESS:
        return (0, 0.0)
    if rel == REL_BORROW:
        return ({"available": 1, None: 2, "unavailable": 3}[availability], 0.0)
    if rel == REL_BUY:
        return (4, float(price["value"]) if price else float("inf"))
    return (5, 0.0)


def edition_offers(edition: OpenLibraryDataRecord.EditionDoc) -> list[EditionOffer]:
    """The best offer of each provider an edition has, best first; empty
    when it has none to list. A printing the Archive lends and a bookstore
    sells is two offers, and a work lists it twice.

    Open Library's own ``opds_acquisitions`` first; a printing the Archive
    holds that came without them is still an Archive offer; and an older
    record with only ``providers`` is read through the same converter the
    edition document uses.
    """
    state = _availability_state(edition)
    candidates: list[EditionOffer] = []
    for row in edition.opds_acquisitions or []:
        if row.rel in (REL_OPEN_ACCESS, REL_BORROW, REL_BUY) and _row_is_served(edition, row):
            candidates.append(EditionOffer(
                row.rel, row.provider_name, _price_in(row.properties),
                state if row.rel == REL_BORROW else None,
                _row_source(row), row.feed_name or None,
            ))
    if not candidates and edition.ia and edition.ebook_access in ("public", "borrowable", "printdisabled"):
        rel = REL_OPEN_ACCESS if edition.ebook_access == "public" else REL_BORROW
        candidates.append(EditionOffer(rel, "ia", None, state if rel == REL_BORROW else None))
    if not candidates:
        for provider in edition.providers or []:
            if not provider.url:
                continue
            for link in ol_acquisition_to_opds_links(edition, provider):
                if link.rel in (REL_OPEN_ACCESS, REL_BORROW, REL_BUY):
                    candidates.append(EditionOffer(
                        cast(str, link.rel), provider.provider_name, _price_in(link.properties),
                        state if link.rel == REL_BORROW else None,
                        _source_url(provider.source_url), provider.feed_name or None,
                    ))
    best: dict[Optional[str], EditionOffer] = {}
    for offer in sorted(candidates, key=lambda o: offer_rank(o.rel, o.availability, o.price)):
        best.setdefault(offer.provider_name, offer)
    return list(best.values())


def _row_is_served(
    edition: OpenLibraryDataRecord.EditionDoc,
    row: OpenLibraryDataRecord.EditionAcquisition,
) -> bool:
    """Whether the document an offer made of *row* would point at carries
    it. The Archive's document carries the Archive's rows and a provider's own
    document its own; anything else points at the edition document here,
    which draws its links through ``ol_acquisition_to_opds_links`` and leaves
    out audio and web pages that are not a sale. Listing such a row made an
    edition whose page offers nothing: LibriVox's catalogue page, which Open
    Library synthesizes as an ``audio/*`` open-access row beside the
    recording the Archive serves (OL33206228M, 2026-10-14). A row that says
    no type is kept: nothing here knows it is not served. A row that names
    its provider's own publication (``source_url``) points there, which
    carries it."""
    if row.provider_name == "ia" and edition.ia:
        return True
    if _row_source(row):
        return True
    media_type = (row.type or "").split(";", 1)[0].strip()
    if media_type.startswith("audio/") or media_type in _AUDIOBOOK_TYPES:
        return False
    if media_type == "text/html" and row.rel != REL_BUY:
        return False
    return True


_DOWNLOADABLE_MEDIA_TYPES = frozenset({"application/epub+zip", "application/pdf"})


def harvested_download_links(
    edition: OpenLibraryDataRecord.EditionDoc,
    provider: Optional[str] = None,
) -> list[Link]:
    """The EPUB and PDF files a provider's own feed offers for *edition*, as
    Open Library harvested them into ``opds_acquisitions``; with *provider*,
    only that provider's.

    ``providers`` cannot say these. Open Library builds it from an
    identifier, and for Project Gutenberg that is always the book's web page
    (``format="web"``), which is not an acquisition. The harvested row is
    Gutenberg's feed naming the file itself. Without it an edition that came
    from such a feed had no link at all, and search left it out
    (OL62710925M, Crime and Punishment, 2026-11-06).

    Harvested rows only: the rows Open Library synthesizes repeat
    ``providers``, which ``links()`` already reads in its own way (the
    Archive's as its webpub).
    """
    links: list[Link] = []
    for row in edition.opds_acquisitions or []:
        if (row.properties or {}).get("openlibrary_source") != "harvested":
            continue
        if provider and row.provider_name != provider:
            continue
        media_type = (row.type or "").split(";", 1)[0].strip()
        if media_type not in _DOWNLOADABLE_MEDIA_TYPES:
            continue
        if row.rel not in (REL_OPEN_ACCESS, REL_BORROW, REL_BUY):
            continue
        properties: dict = {}
        if row.rel == REL_OPEN_ACCESS:
            properties["availability"] = "available"
        if price := _price_in(row.properties):
            properties["price"] = price
        links.append(Link(
            href=row.href,
            rel=row.rel,
            type=media_type,
            title=row.feed_name or row.provider_name,
            properties=properties or None,
        ))
    return links


def edition_offer(edition: OpenLibraryDataRecord.EditionDoc) -> Optional[EditionOffer]:
    """The best offer an edition has, or None when it has none to list."""
    offers = edition_offers(edition)
    return offers[0] if offers else None


def archive_copy_is_audio(edition: OpenLibraryDataRecord.EditionDoc) -> bool:
    """Whether the printing's Archive copy is a recording: one of its items
    sits in an audio collection (``audio_foreign``, ``librivoxaudio``,
    ``internetarchiveaudiobooks``). Open Library records some recordings
    with no audio acquisition row and no provider, only the ``ia`` item, and
    the Archive's document for it is an audiobook (``Le-Coeur-revelateur``,
    OL33016994M). A scan of an audio CD's box sits in the book collections,
    so its ``format`` ("Audio CD") does not decide it."""
    return bool(edition.ia) and any("audio" in c.lower() for c in edition.ia_collection or [])


def edition_type(edition: OpenLibraryDataRecord.EditionDoc) -> str:
    """schema.org Audiobook when any of the edition's offers is audio, or its
    Archive copy is a recording, else Book."""
    if archive_copy_is_audio(edition):
        return "http://schema.org/Audiobook"
    for row in edition.opds_acquisitions or []:
        if row.type and (row.type.startswith("audio/") or row.type in _AUDIOBOOK_TYPES):
            return "http://schema.org/Audiobook"
    if any(p.format == "audio" for p in edition.providers or []):
        return "http://schema.org/Audiobook"
    return "http://schema.org/Book"


def edition_published(edition: OpenLibraryDataRecord.EditionDoc) -> Optional[str]:
    """The earliest year the printing says, as an ISO date: ``2010-01-01``."""
    years = [y for y in (edition.publish_year or []) if isinstance(y, int) and y > 0]
    return f"{min(years):04d}-01-01" if years else None


def _edition_cover(edition: OpenLibraryDataRecord.EditionDoc) -> Optional[dict]:
    if not edition.cover_i:
        return None
    cover: dict = {"href": f"https://covers.openlibrary.org/b/id/{edition.cover_i}-M.jpg", "type": "image/jpeg"}
    size = _fit_cover_size(edition.cover_width, edition.cover_height, _COVER_M_BOX)
    if size:
        cover["width"], cover["height"] = size
    return cover


def edition_hint(
    edition: OpenLibraryDataRecord.EditionDoc,
    author_names: Optional[list[str]],
    offer: EditionOffer,
) -> dict:
    """What a client needs to draw the edition's row without fetching it."""
    hint: dict = {
        "key": (edition.key or "").split("/")[-1] or None,
        "@type": edition_type(edition),
        "author": list(author_names) if author_names else None,
        "published": edition_published(edition),
        "language": [iso for marc in (edition.language or []) if (iso := marc_language_to_iso_639_1(marc))] or None,
        "cover": _edition_cover(edition),
        "distributor": distributor_name(offer.provider_name, offer.feed_name),
        "offer": {
            "rel": offer.rel,
            **({"price": offer.price} if offer.price else {}),
            **({"availability": {"state": offer.availability}} if offer.availability else {}),
        },
    }
    return {k: v for k, v in hint.items() if v is not None}


def edition_target(edition: OpenLibraryDataRecord.EditionDoc, offer: EditionOffer) -> str:
    """Where an offer's alternate points: the Archive's document for a
    printing the Archive serves, the provider's own publication when Open
    Library recorded it from the provider's feed (its ``rel="self"``), else
    the edition document here.

    The provider's document is the one Open Library says, never one worked
    out from the acquisition href: an offer of theirs points there, so the
    action is planned from what the provider says, and if the document does
    not answer the app names the provider as the problem."""
    if edition.ia and offer.provider_name == "ia":
        return _ia_webpub_href(edition.ia[0])
    if offer.source_url:
        return offer.source_url
    opds_base = OpenLibraryDataProvider.OPDS_BASE_URL or f"{OpenLibraryDataProvider.BASE_URL}/opds"
    return f"{opds_base}{edition.key}"


def edition_alternate_link(
    edition: OpenLibraryDataRecord.EditionDoc,
    author_names: Optional[list[str]] = None,
    offer: Optional[EditionOffer] = None,
    href: Optional[str] = None,
) -> Optional[Link]:
    """One offer of the edition as a ``rel=alternate`` link on its work (its
    best offer unless given), or None when it has no offer to list (nothing
    to point at)."""
    offer = offer or edition_offer(edition)
    if offer is None or not edition.key:
        return None
    href = href or edition_target(edition, offer)
    properties: dict = {}
    if href.startswith("https://archive.org/"):
        properties["authenticate"] = dict(_IA_AUTHENTICATE)
    properties["edition"] = edition_hint(edition, author_names, offer)
    return Link(rel="alternate", type=PUBLICATION_TYPE, href=href, title=edition.title, properties=properties)


# A work links the shelves a reader might go on to as ``rel="related"``
# feeds, each titled with the shelf's heading: more by its author, and the
# popular books of its genre. Both are built from what the record already
# carries, so they cost no call and ride on every work publication, a
# search result's included.

# The author page's Popular Books order (``POPULAR_SORT`` in the service).
AUTHOR_POPULAR_SORT = "rating"

def _words(text: str) -> list[str]:
    return _re.findall(r"[^\W\d_]+", text.lower())


def _names_phrase(words: list[str], phrase: list[str]) -> bool:
    n = len(phrase)
    return any(words[i:i + n] == phrase for i in range(len(words) - n + 1))


def genre_keys(subject: dict) -> list[str]:
    """The subject keys that alone put a book in a genre, bare
    (``science_fiction``): its ``keys``, or the one ``key``
    (``/subjects/art``) an override may give. None for a genre given by
    ``query`` alone."""
    if subject.get("keys"):
        return list(subject["keys"])
    if subject.get("key"):
        return [subject["key"].split("/")[-1]]
    return []


def genre_code(subject: dict) -> str:
    """The genre's own name: its ``code``, else its first subject key."""
    return subject.get("code") or genre_keys(subject)[0]


def genre_query(subject: dict) -> str:
    """The Solr query of a genre's books: its source clauses (``sources``,
    a category's, a subcategory's or a reading interest's) any one of them
    enough, else its subject keys; no cover-warned books, and only books
    that can be had. Or the ``query`` it is given."""
    sources = subject.get("sources")
    if sources:
        clause = sources[0] if len(sources) == 1 else f'({" OR ".join(sources)})'
    else:
        keys = genre_keys(subject)
        clause = "subject_key:" + (keys[0] if len(keys) == 1 else f'({" OR ".join(keys)})')
    return subject.get("query") or (
        f'{clause}'
        f' -subject:"content_warning:cover"'
        f' ebook_access:[borrowable TO *]'
    )


def genre_href(
    search_url: str,
    subject: dict[str, str],
    mode: str = "everything",
    language: Optional[str] = None,
    media_type: Optional[str] = None,
) -> str:
    """A genre's feed, the trending books of one ``FEATURED_SUBJECTS``
    entry: what the front page's navigation links, and a work's Popular in
    shelf with it. A browsing category, a subcategory and a reading interest
    are addressed by their codes (``address``: ``category`` and
    ``subcategory``, or ``interest``), and the search makes their query; any other genre
    carries its title and query."""
    params: dict[str, str] = {"sort": "trending"}
    if subject.get("address"):
        params.update(subject["address"])
    else:
        params["title"] = subject["presentable_name"]
        params["query"] = genre_query(subject)
    if mode != "everything":
        params["mode"] = mode
    if language:
        params["language"] = language
    if media_type:
        params["media_type"] = media_type
    return f"{search_url}?{urlencode(params)}"


def genre_navigation(
    search_url: str,
    subject: dict,
    mode: str = "everything",
    language: Optional[str] = None,
    media_type: Optional[str] = None,
) -> "GenreNavigation":
    """A genre's link on the front page: its feed, titled with its name, and
    in ``properties`` its ``code`` and the ``icon`` the client draws it with.
    A genre given by ``query`` alone has no code and says none."""
    keys = genre_keys(subject)
    code = subject.get("code") or (keys[0] if keys else None)
    properties = {
        **({"code": code} if code else {}),
        **({"icon": subject["icon"]} if subject.get("icon") else {}),
    }
    return GenreNavigation(
        type="application/opds+json",
        title=subject["presentable_name"],
        href=genre_href(search_url, subject, mode, language, media_type),
        properties=properties or None,
    )


def interest_navigation(
    search_url: str,
    interest: dict,
    mode: str = "everything",
    language: Optional[str] = None,
    media_type: Optional[str] = None,
) -> "GenreNavigation":
    """A reading interest on the front page: a navigation entry marked
    ``REL_READING_INTEREST``, to its books, titled with its name, and in
    ``properties`` its ``code`` and the ``icon`` the client draws it with."""
    return GenreNavigation(
        type="application/opds+json",
        rel=REL_READING_INTEREST,
        title=interest["presentable_name"],
        href=genre_href(search_url, interest, mode, language, media_type),
        properties={"code": interest["code"], "icon": interest["icon"]},
    )


def work_genre(subjects: Optional[list[str]]) -> Optional[dict[str, str]]:
    """The catalogue genre a work is shelved under (``_work_genre``),
    remembered by the subjects: a feed asks it twice for each card, and it
    was four fifths of the time a page of twenty took to render."""
    return _work_genre(tuple(subjects or ()), id(OpenLibraryDataProvider.FEATURED_SUBJECTS))


@_functools.lru_cache(maxsize=16384)
def _work_genre(subjects: tuple[str, ...], _genres_id: int) -> Optional[dict[str, str]]:
    """The catalogue genre a work is shelved under: the one of
    ``FEATURED_SUBJECTS`` the most of its subjects name, ties to the
    catalogue's order. A subject names a genre when the genre's words run
    through it ("Fiction, romance, general" names Romance), and names only
    the longest genre it does ("Science fiction" is not also Science).

    Not the first exact match: a work's subjects come in no order of
    relevance, and an exact "History" sat 92nd of Moby-Dick's 97 while three
    of them said fiction, historical. Only genres with a ``key`` qualify;
    Standard Ebooks is a publisher, not a subject. A key that counts only
    with another (``biography`` and ``history``) names no genre alone.

    ``_genres_id`` names the list of genres the answer was worked out for,
    so that another list (a test's) is not answered from this one's."""
    genres = [s for s in OpenLibraryDataProvider.FEATURED_SUBJECTS if genre_keys(s)]
    # Every subject key is a phrase of its genre's: "recipes" and "cooking"
    # both name Food and lifestyle.
    phrases = [
        (g, _words(key.replace("_", " ")))
        for g, s in enumerate(genres)
        for key in genre_keys(s)
    ]
    counts = [0] * len(genres)
    for name in subjects:
        words = _words(name)
        named = [p for p, (_, phrase) in enumerate(phrases) if _names_phrase(words, phrase)]
        hit = set()
        for i in named:
            longer = any(j != i and len(phrases[j][1]) > len(phrases[i][1]) and _names_phrase(phrases[j][1], phrases[i][1]) for j in named)
            if not longer:
                hit.add(phrases[i][0])
        for g in hit:
            counts[g] += 1
    best = max(range(len(genres)), key=lambda i: (counts[i], -i), default=None)
    return genres[best] if best is not None and counts[best] > 0 else None


def related_links(
    author_name: Optional[list[str]],
    author_key: Optional[list[str]],
    subjects: Optional[list[str]],
    language: Optional[str] = None,
) -> list[Link]:
    """A work's ``rel="related"`` feeds: More by its first keyed author, and
    Popular in its genre. Either is left out when the work cannot say it."""
    opds_base = OpenLibraryDataProvider.OPDS_BASE_URL or f"{OpenLibraryDataProvider.BASE_URL}/opds"
    links: list[Link] = []
    author = next(
        ((name, key) for name, key in zip(author_name or [], author_key or []) if name and key),
        None,
    )
    if author is not None:
        name, key = author
        params = {"mode": "ebooks", **({"language": language} if language else {}), "sort": AUTHOR_POPULAR_SORT}
        links.append(Link(
            rel="related",
            type="application/opds+json",
            title=f"More by {name}",
            href=f"{opds_base}/authors/{key}/books?{urlencode(params)}",
        ))
    genre = work_genre(subjects)
    if genre is not None:
        links.append(Link(
            rel="related",
            type="application/opds+json",
            title=f"Popular in {genre['presentable_name']}",
            href=genre_href(f"{opds_base}/search", genre, language=language),
        ))
    return links


def edition_olid(edition: OpenLibraryDataRecord.EditionDoc) -> Optional[str]:
    """``OL…M`` from the edition's key, or None for an edition with none."""
    return (edition.key or "").split("/")[-1] or None


def edition_alternate_links(
    editions: list[OpenLibraryDataRecord.EditionDoc],
    author_names: Optional[list[str]] = None,
    pinned_key: Optional[str] = None,
    preferred_provider: Optional[str] = None,
) -> list[Link]:
    """A work's editions as its alternates: one per offer of each edition,
    best offer first, the given order kept within a rank. The offers of the
    edition keyed *pinned_key* come before all of them, and after those the
    offers of *preferred_provider* before any other's.

    Two offers of one printing that would point at the same document here
    (neither provider publishes its own) get distinct addresses, the second
    scoped with ``?provider=``, which serves that provider's links alone: a
    client tells editions apart by href.
    """
    seen: set[tuple[str, Optional[str]]] = set()
    pairs: list[tuple[OpenLibraryDataRecord.EditionDoc, EditionOffer]] = []
    for edition in editions:
        if not edition.key:
            continue
        for offer in edition_offers(edition):
            if (edition.key, offer.provider_name) in seen:
                continue
            seen.add((edition.key, offer.provider_name))
            pairs.append((edition, offer))
    pairs.sort(key=lambda pair: (
        0 if pinned_key and pair[0].key == pinned_key else 1,
        0 if preferred_provider and pair[1].provider_name == preferred_provider else 1,
        offer_rank(pair[1].rel, pair[1].availability, pair[1].price),
    ))
    links: list[Link] = []
    hrefs: set[str] = set()
    for edition, offer in pairs:
        href = edition_target(edition, offer)
        if href in hrefs and offer.provider_name:
            href = f"{href}?{urlencode({'provider': offer.provider_name})}"
        if href in hrefs:
            continue
        link = edition_alternate_link(edition, author_names, offer, href)
        if link is not None:
            hrefs.add(href)
            links.append(link)
    return links


def source_links(editions: list[OpenLibraryDataRecord.EditionDoc]) -> list[Link]:
    """A work's ``rel="collection"`` feeds: the catalogue of each source
    among its editions' offers that publishes one, once each, in the order
    the offers come. The title is the name the edition's hint gives as its
    ``distributor``, which is how a client tells whose catalogue it is."""
    links: list[Link] = []
    titles: set[str] = set()
    for edition in editions:
        if not edition.key:
            continue
        for offer in edition_offers(edition):
            href = _SOURCE_FEEDS.get(offer.provider_name or "")
            title = distributor_name(offer.provider_name, offer.feed_name)
            if not href or not title or title in titles:
                continue
            titles.add(title)
            links.append(Link(rel="collection", type="application/opds+json", title=title, href=href))
    return links


def rank_editions(
    editions: list[OpenLibraryDataRecord.EditionDoc],
) -> list[OpenLibraryDataRecord.EditionDoc]:
    """One of each edition, best offer first (``offer_rank``), the given
    order kept within a rank; an edition with nothing to offer is left out
    because there is no link to make for it."""
    seen: set[str] = set()
    ranked: list[tuple[OpenLibraryDataRecord.EditionDoc, EditionOffer]] = []
    for edition in editions:
        if not edition.key or edition.key in seen:
            continue
        seen.add(edition.key)
        offer = edition_offer(edition)
        if offer is not None:
            ranked.append((edition, offer))
    ranked.sort(key=lambda pair: offer_rank(pair[1].rel, pair[1].availability, pair[1].price))
    return [edition for edition, _ in ranked]


def _works_clause(work_olids: list[str]) -> str:
    keys = [f"/works/{olid}" for olid in work_olids]
    return f"key:{keys[0]}" if len(keys) == 1 else f"key:({' OR '.join(keys)})"


def _edition_queries(
    work_olids: str | list[str],
    language: Optional[str],
    access: Optional[str],
    media_type: Optional[str] = None,
    prefer_provider: Optional[str] = None,
) -> list[tuple[str, Optional[str]]]:
    """The ``(q, lang)`` of each call, tiers outer, the reader's languages
    inner, so the composed list is already in rank order within a tier. One
    call answers every work asked for, with its best edition under the pair.
    Under ``media_type=audiobook`` every call asks for a recording: the
    search matched the work on one (``id_librivox``), and a work listing its
    printings first would be an ebook on an audiobook shelf.

    With *prefer_provider* the calls start with one per language for that
    provider's printings, in any tier."""
    works = _works_clause([work_olids] if isinstance(work_olids, str) else work_olids)
    return [
        (f"{works} {scope}", iso)
        for scope, iso in _edition_scopes(language, access, media_type, prefer_provider)
    ]


def _edition_scopes(
    language: Optional[str],
    access: Optional[str],
    media_type: Optional[str] = None,
    prefer_provider: Optional[str] = None,
) -> list[tuple[str, Optional[str]]]:
    """The ``(q, lang)`` of each call of ``_edition_queries`` without the
    works it asks for: what the edition of a work is picked under."""
    tiers = _PRINT_DISABLED_TIERS if access == "print_disabled" else _EDITION_TIERS
    pairs = [(iso, iso_639_1_to_marc(iso)) for iso in parse_languages(canonical_language(language))]
    pairs = [(iso, marc) for iso, marc in pairs if marc] or [(None, None)]
    # ``edition.``-scoped: a bare ``ebook_access:`` or ``language:`` clause
    # also filters the *work*, whose ``ebook_access`` is its best edition's, so
    # asking a public-domain work for its loans matched nothing at all.
    audio = lists_recordings(media_type)
    scopes = [f"edition.ebook_access:{tier}" for tier in tiers]
    if prefer_provider:
        scopes.insert(0, _provider_edition_clause(prefer_provider))
    queries: list[tuple[str, Optional[str]]] = []
    for scope in scopes:
        for iso, marc in pairs:
            q = scope
            if marc:
                q = f"{q} edition.language:{marc}"
            if audio:
                q = f"{q} edition.id_librivox:*"
            queries.append((q, iso))
    return queries


def _editions_for_query(
    q: str, iso_lang: Optional[str], count: int,
) -> dict[str, OpenLibraryDataRecord.EditionDoc]:
    """Each matching work's best edition under one query, by work OLID."""
    return {
        olid: OpenLibraryDataRecord.EditionDoc.model_validate(doc)
        for olid, doc in _edition_docs_for_query(q, iso_lang, count).items()
    }


def _edition_docs_for_query(q: str, iso_lang: Optional[str], count: int) -> dict[str, dict]:
    """``_editions_for_query`` as Open Library answers it, the edition
    documents not read yet: what the shared cache keeps."""
    r = _get(
        f"{OpenLibraryDataProvider.BASE_URL}/search.json",
        params={
            "q": q,
            "editions": "true",
            "limit": count,
            "fields": "key,editions," + ",".join(_EDITION_RESOLVE_FIELDS),
            **({"lang": iso_lang} if iso_lang else {}),
        },
    )
    found: dict[str, dict] = {}
    for doc in r.json().get("docs", []):
        edition_docs = (doc.get("editions") or {}).get("docs") or []
        if doc.get("key") and edition_docs:
            found[doc["key"].split("/")[-1]] = edition_docs[0]
    return found


# How long the shared cache keeps the edition a work lists under one scope
# (``_edition_scopes``). Which edition Solr picks, and its free copies and
# sales, change slowly: an hour. A loan's state changes by the minute, so an
# edition that the Archive lends is kept as long as a service keeps a loan's
# state. "No edition" does not depend on a loan, so it is kept an hour.
_EDITIONS_TTL = 60 * 60
_LENT_EDITIONS_TTL = 90


def _editions_cache_key(olid: str, scope: str, iso_lang: Optional[str]) -> str:
    digest = _hashlib.sha1(f"{scope}|{iso_lang or ''}".encode()).hexdigest()[:16]
    return f"ol:editions:v1:{olid}:{digest}"


def _editions_ttl(edition: Optional[OpenLibraryDataRecord.EditionDoc]) -> int:
    if edition is not None and any(o.rel == REL_BORROW for o in edition_offers(edition)):
        return _LENT_EDITIONS_TTL
    return _EDITIONS_TTL


def _kept_edition(entry: object) -> tuple[bool, Optional[OpenLibraryDataRecord.EditionDoc]]:
    """``(True, edition)`` from a shared cache entry, the edition None for
    "no edition"; ``(False, None)`` for an entry that cannot be read."""
    if not isinstance(entry, dict) or "edition" not in entry:
        return False, None
    if entry["edition"] is None:
        return True, None
    try:
        return True, OpenLibraryDataRecord.EditionDoc.model_validate(entry["edition"])
    except Exception:
        return False, None


def editions_of_works(
    work_olids: list[str],
    language: Optional[str] = None,
    access: Optional[str] = None,
    media_type: Optional[str] = None,
    prefer_provider: Optional[str] = None,
) -> dict[str, list[OpenLibraryDataRecord.EditionDoc]]:
    """The editions each work lists for a reader, by work OLID: the best
    edition under each (language, access tier), ranked. One call per pair
    answers every work, so a feed page costs what one work does. With
    *prefer_provider* that provider's printings come first, ahead of any
    that ranks better (``_edition_queries``).

    A call that fails raises; a list silently shorter would read as the
    catalogue's answer.

    With a shared cache (``OpenLibraryDataProvider.CACHE``) the edition of
    each work under each pair is kept (``_EDITIONS_TTL``), and the calls ask
    only for the works the cache does not have. A page of works that were
    listed a short time before makes no call.
    """
    from concurrent.futures import ThreadPoolExecutor

    olids = list(dict.fromkeys(work_olids))
    if not olids:
        return {}
    scopes = _edition_scopes(language, access, media_type, prefer_provider)
    answers: list[dict[str, OpenLibraryDataRecord.EditionDoc]] = [{} for _ in scopes]
    keys = {
        (i, olid): _editions_cache_key(olid, scope, iso)
        for i, (scope, iso) in enumerate(scopes)
        for olid in olids if _CACHE_KEY_PART.fullmatch(olid)
    }
    kept = _cache_get(list(keys.values()))
    missing: list[list[str]] = [[] for _ in scopes]
    for i in range(len(scopes)):
        for olid in olids:
            known, edition = _kept_edition(kept.get(keys.get((i, olid), "")))
            if not known:
                missing[i].append(olid)
            elif edition is not None:
                answers[i][olid] = edition

    calls = [(i, asked) for i, asked in enumerate(missing) if asked]
    if calls:
        def call(pair: tuple[int, list[str]]) -> dict[str, dict]:
            i, asked = pair
            scope, iso = scopes[i]
            return _edition_docs_for_query(f"{_works_clause(asked)} {scope}", iso, len(asked))

        with ThreadPoolExecutor(max_workers=min(len(calls), 6)) as pool:
            fetched = list(pool.map(call, calls))
        to_keep: dict[int, dict[str, dict]] = {}
        for (i, asked), docs in zip(calls, fetched):
            for olid in asked:
                doc = docs.get(olid)
                edition = OpenLibraryDataRecord.EditionDoc.model_validate(doc) if doc is not None else None
                if edition is not None:
                    answers[i][olid] = edition
                if (i, olid) in keys:
                    to_keep.setdefault(_editions_ttl(edition), {})[keys[(i, olid)]] = {"edition": doc}
        for ttl, values in to_keep.items():
            _cache_set(values, ttl)

    preferred_calls = len(scopes) - len(_edition_scopes(language, access, media_type))
    preferred, rest = answers[:preferred_calls], answers[preferred_calls:]

    def listed(olid: str) -> list[OpenLibraryDataRecord.EditionDoc]:
        first = rank_editions([found[olid] for found in preferred if olid in found])
        keys = {e.key for e in first}
        return first + [
            e for e in rank_editions([found[olid] for found in rest if olid in found])
            if e.key not in keys
        ]

    return {olid: listed(olid) for olid in olids}


def editions_of_work(
    work_olid: str,
    language: Optional[str] = None,
    access: Optional[str] = None,
    media_type: Optional[str] = None,
) -> list[OpenLibraryDataRecord.EditionDoc]:
    """The editions a work lists for a reader (``editions_of_works``)."""
    return editions_of_works([work_olid], language, access, media_type)[work_olid]


def pinned_edition(
    work_olid: str,
    edition: str,
    editions: list[OpenLibraryDataRecord.EditionDoc],
) -> Optional[OpenLibraryDataRecord.EditionDoc]:
    """The edition named, from the list when it is there, else fetched on its
    own: the list is the best edition under each tier and language, and a
    printing a reader opened can fall out of it (a loan taken, a cheaper sale
    listed). None when the work has no such edition, or it offers nothing."""
    key = f"/books/{edition}"
    for listed in editions:
        if listed.key == key:
            return listed
    found = _editions_for_query(f"key:/works/{work_olid} edition_key:{edition}", None, 1).get(work_olid)
    if found is None or found.key != key or edition_offer(found) is None:
        return None
    return found


def list_editions(
    records: list[OpenLibraryDataRecord],
    language: Optional[str],
    access: Optional[str],
    media_type: Optional[str] = None,
    prefer_provider: Optional[str] = None,
) -> None:
    """Gives each work on a feed page the editions its own document lists,
    so its card carries the same alternates and a client knows from the card
    how many editions the page will show.

    A failure leaves the cards with the edition the search surfaced, and is
    logged: the feed is still worth serving, only its cards say less. Each
    such card says so on its self link (``EDITIONS_SURFACED``), so a client
    asks the work's own document for its editions and does not take the one
    alternate for the whole list.
    """
    olids = [r.work_olid() for r in records if (r.key or "").startswith("/works/")]
    try:
        listed = editions_of_works(olids, language, access, media_type, prefer_provider)
    except Exception:
        _logger.warning("composing the editions of a feed's works failed; cards keep their surfaced edition", exc_info=True)
        for record in records:
            record.editions_surfaced = True
        return
    for record in records:
        editions = listed.get(record.work_olid())
        if editions:
            record.listed_editions = editions


# ---------------------------------------------------------------------------
# A work's editions as a feed
# ---------------------------------------------------------------------------
#
# A work lists a few editions, the best under each language and access tier
# (``editions_of_works``), and links all of them as a feed of their own
# (``REL_EDITIONS``). Open Library's ``/search/editions.json`` answers the
# editions of a work with their loan states (``availability``) and their
# offers with prices (``acquisitions``), read live, so the feed costs one call
# to it for each hundred editions, the most it answers at a time with them.

_WORK_EDITIONS_FIELDS = (
    "key", "title", "subtitle", "cover_i", "cover_width", "cover_height",
    "ebook_access", "language", "ia", "ia_collection", "publish_year",
    "author_name", "author_key", "id_librivox", "availability", "acquisitions",
)

# The most editions the feed lists; no work has more listed.
_WORK_EDITIONS_MAX = 1000

# The most editions one call answers when it reads loan states and prices.
_WORK_EDITIONS_PAGE = 100

# The relation of an offer, by Open Library's ``access`` of an acquisition.
_ACCESS_RELS = {"open-access": REL_OPEN_ACCESS, "borrow": REL_BORROW, "buy": REL_BUY}

# How many identifiers one availability call asks for.
_AVAILABILITY_BATCH = 200


def work_editions_href(
    work_olid: str,
    language: Optional[str] = None,
    media_type: Optional[str] = None,
) -> str:
    """``…/opds/works/OL…W/editions``, with ``language`` and ``media_type``
    echoed as the work's own self link echoes them."""
    opds_base = OpenLibraryDataProvider.OPDS_BASE_URL or f"{OpenLibraryDataProvider.BASE_URL}/opds"
    params = [f"language={language}"] if language else []
    if lists_recordings(media_type):
        params.append("media_type=audiobook")
    href = f"{opds_base}/works/{work_olid}/editions"
    return f"{href}?{'&'.join(params)}" if params else href


def _work_editions_query(
    work_olid: str,
    language: Optional[str],
    access: Optional[str],
    media_type: Optional[str],
) -> str:
    """The ``/search/editions.json`` query for the editions of a work a
    reader can have: in the reader's languages, free or lent (print-disabled
    printings too under ``access=print_disabled``), and only recordings for
    ``audiobook`` alone."""
    parts = [f"work_key:{work_olid}"]
    if clause := _language_solr_clause(language):
        parts.append(clause)
    floor = "printdisabled" if access == "print_disabled" else "borrowable"
    parts.append(f"ebook_access:[{floor} TO *]")
    if lists_recordings(media_type):
        parts.append("id_librivox:*")
    return " AND ".join(parts)


def _loan_states(identifiers: list[str]) -> dict[str, str]:
    """Open Library's ``availability.status`` of each Archive item, by
    identifier. A call that fails is logged and its items are left out: their
    loans are listed with an unknown state, after the ones that can be taken."""
    states: dict[str, str] = {}
    for start in range(0, len(identifiers), _AVAILABILITY_BATCH):
        batch = identifiers[start:start + _AVAILABILITY_BATCH]
        try:
            r = _get_http_client().post(
                f"{OpenLibraryDataProvider.BASE_URL}/availability/v2",
                params={"type": "identifier"},
                json={"ids": batch},
                headers={"User-Agent": _user_agent()},
            )
            r.raise_for_status()
            answer = r.json()
        except Exception:
            _logger.warning("the loan states of %d items failed; their loans are listed as unknown", len(batch), exc_info=True)
            continue
        for identifier, entry in (answer or {}).items():
            status = entry.get("status") if isinstance(entry, dict) else None
            if isinstance(status, str):
                states[identifier] = status
    return states


# ---------------------------------------------------------------------------
# A search's answer kept, and its loans' states read again
# ---------------------------------------------------------------------------
#
# What a search answers changes slowly, except whether a copy is out on loan.
# A service can keep the answer for hours (``search_response_data``, and
# ``search_response_of`` to read it back) and ask only the loans' states when
# it serves it (``loan_items``, ``loan_states``, ``apply_loan_states``): the
# cards are then rendered from the kept answer with the states of now. An
# answer just fetched says the states itself (``loan_states_of``).

def loan_states(identifiers: list[str]) -> dict[str, str]:
    """Open Library's ``availability.status`` of each Archive item, by
    identifier, 200 to a call. An item the call did not answer is left out."""
    return _loan_states(identifiers)


def _lent_editions(record: OpenLibraryDataRecord) -> list[OpenLibraryDataRecord.EditionDoc]:
    """The editions on a record that the Archive lends: the ones a loan's
    state is said of. The item is the edition's first, as its link's is."""
    editions = list(record.editions.docs or []) if record.editions else []
    editions += record.listed_editions or []
    return [e for e in editions if e.ia and e.ebook_access in ("borrowable", "printdisabled")]


def loan_items(records: list[OpenLibraryDataRecord]) -> list[str]:
    """The Archive items whose loan state the cards of *records* show, each
    once, in the order the records list them."""
    return list(dict.fromkeys(e.ia[0] for r in records for e in _lent_editions(r)))


def loan_states_of(records: list[OpenLibraryDataRecord]) -> dict[str, str]:
    """The state each loan on *records* has, by item: what the search that
    answered them read, for a service to remember beside the states it asks
    for itself. A loan with no state is left out."""
    return {
        e.ia[0]: e.availability.status
        for r in records for e in _lent_editions(r)
        if e.availability is not None
    }


def put_available_first(records: list[OpenLibraryDataRecord]) -> None:
    """Sorts *records* in place: the books that can be had now before the
    ones checked out, each group in the order the search found them."""
    records.sort(key=lambda r: (
        0 if _is_currently_available(r) else 1,
        r.request_position if r.request_position is not None else 0,
    ))


def apply_loan_states(response: DataProvider.SearchResponse, states: dict[str, Optional[str]]) -> None:
    """Gives each loan on *response*'s records the state *states* says of
    its item, and orders by it what a search orders by it: a work's listed
    editions (``rank_editions``, the preferred provider's still first) and,
    under a mode, the records themselves (``put_available_first``).

    An item *states* does not name keeps the state it has. One it names
    with None has no known state: its loan is listed after the ones that can
    be taken, as a loan is when the call for its state fails.
    """
    for record in response.records:
        for edition in _lent_editions(record):
            item = edition.ia[0]
            if item not in states:
                continue
            status = states[item]
            try:
                edition.availability = (
                    OpenLibraryDataRecord.EditionAvailability(status=status) if status else None
                )
            except ValueError:
                edition.availability = None
        if record.listed_editions:
            preferred = record.request_provider
            first = [
                e for e in record.listed_editions
                if preferred and any(o.provider_name == preferred for o in edition_offers(e))
            ]
            keys = {e.key for e in first}
            record.listed_editions = rank_editions(first) + rank_editions(
                [e for e in record.listed_editions if e.key not in keys]
            )
    if getattr(response, "available_first", False):
        put_available_first(response.records)


def search_response_data(response: DataProvider.SearchResponse) -> dict:
    """*response* as plain data a cache can keep: what ``search`` answered,
    with the fields of each record that are not Solr's (the request it was
    found for, the editions its card lists or whether they could not be
    composed, where the search found it)."""
    return {
        "query": response.query,
        "limit": response.limit,
        "offset": response.offset,
        "sort": response.sort,
        "total": response.total,
        "title": getattr(response, "title", None),
        "params": dict(response.params),
        "available_first": bool(getattr(response, "available_first", False)),
        "records": [
            {
                "doc": record.model_dump(exclude_none=True),
                "language": record.request_language,
                "media_type": record.request_media_type,
                "provider": record.request_provider,
                "position": record.request_position,
                "listed": (
                    [e.model_dump(exclude_none=True) for e in record.listed_editions]
                    if record.listed_editions is not None else None
                ),
                # Read back, a card that lost it would list the one edition
                # its search surfaced as all its work has.
                "surfaced": record.editions_surfaced,
            }
            for record in response.records
        ],
    }


def search_response_of(data: dict) -> DataProvider.SearchResponse:
    """The response ``search_response_data`` made *data* of."""
    records = []
    for kept in data["records"]:
        record = OpenLibraryDataRecord.model_validate(kept["doc"])
        record.request_language = kept.get("language")
        record.request_media_type = kept.get("media_type")
        record.request_provider = kept.get("provider")
        record.request_position = kept.get("position")
        record.editions_surfaced = bool(kept.get("surfaced"))
        if kept.get("listed") is not None:
            record.listed_editions = [
                OpenLibraryDataRecord.EditionDoc.model_validate(e) for e in kept["listed"]
            ]
        records.append(record)
    kwargs = {
        "provider": OpenLibraryDataProvider,
        "records": records,
        "total": data["total"],
        "query": data["query"],
        "limit": data["limit"],
        "offset": data["offset"],
        "sort": data.get("sort"),
    }
    title = data.get("title")
    has_title = "title" in getattr(DataProvider.SearchResponse, "__dataclass_fields__", {})
    if title is not None and has_title:
        kwargs["title"] = title
    response = DataProvider.SearchResponse(**kwargs)
    if title is not None and not has_title:
        response.title = title
    response.params = dict(data.get("params") or {})
    response.available_first = bool(data.get("available_first"))
    return response


def _price_of(text: Optional[str]) -> Optional[dict]:
    """``{value, currency}`` of a price as Open Library writes it, ``1.1 USD``."""
    amount = _parse_price_amount(text) if text else None
    parts = (text or "").split(maxsplit=1)
    return {"value": amount, "currency": parts[1]} if amount is not None and len(parts) > 1 else None


def _listed_offers(
    edition: OpenLibraryDataRecord.EditionDoc,
    acquisitions: list[OpenLibraryDataRecord.EditionProvider],
) -> list[EditionOffer]:
    """The best offer of each provider of an edition, as Open Library's
    ``acquisitions`` tell them: a loan with the edition's loan state, a sale
    with its price. LibriVox's row is its catalogue page, left out: the
    Archive serves the recording. A printing the Archive holds that came
    without a row of its own is still an Archive offer."""
    state = _availability_state(edition)
    candidates: list[EditionOffer] = []
    for row in acquisitions:
        rel = _ACCESS_RELS.get(row.access or "")
        provider = (row.provider_name or "").strip().lower().replace(" ", "_")
        if rel is None or not provider or provider == "librivox":
            continue
        candidates.append(EditionOffer(
            rel, provider, _price_of(row.price) if rel == REL_BUY else None,
            state if rel == REL_BORROW else None,
            _source_url(row.source_url), row.feed_name or None,
        ))
    if (
        edition.ia and edition.ebook_access in ("public", "borrowable", "printdisabled")
        and not any(o.provider_name == "ia" for o in candidates)
    ):
        rel = REL_OPEN_ACCESS if edition.ebook_access == "public" else REL_BORROW
        candidates.append(EditionOffer(rel, "ia", None, state if rel == REL_BORROW else None))
    best: dict[str, EditionOffer] = {}
    for offer in sorted(candidates, key=lambda o: offer_rank(o.rel, o.availability, o.price)):
        best.setdefault(cast(str, offer.provider_name), offer)
    return list(best.values())


def _listed_rank(offers: list[EditionOffer]) -> tuple[int, float]:
    """Where an edition of the feed sorts, by its best offer: free, then a
    loan that can be taken now, then for sale (cheapest first), then a loan
    whose state is unknown, then one that is checked out."""
    def rank(offer: EditionOffer) -> tuple[int, float]:
        if offer.rel == REL_OPEN_ACCESS:
            return (0, 0.0)
        if offer.rel == REL_BUY:
            return (2, float(offer.price["value"]) if offer.price else float("inf"))
        return ({"available": 1, None: 3, "unavailable": 4}[offer.availability], 0.0)
    return min(rank(o) for o in offers)


def _listed_publication(
    work_olid: str,
    doc: dict,
    edition: OpenLibraryDataRecord.EditionDoc,
    offers: list[EditionOffer],
    language: Optional[str],
    media_type: Optional[str],
) -> Publication:
    """One edition of the feed: the work leading with it, as a card in any
    feed is. Its self link names the edition, so it opens the work's page on
    that printing, and its alternates are the edition's offers."""
    record = OpenLibraryDataRecord(
        key=f"/works/{work_olid}",
        title=edition.title,
        author_name=doc.get("author_name"),
        author_key=doc.get("author_key"),
    )
    record.request_language = language
    record.request_media_type = media_type
    links: list[Link] = [
        Link(rel="self", href=record.work_self_href(language, edition_olid(edition), media_type), type=PUBLICATION_TYPE),
        Link(rel="alternate", href=f"{OpenLibraryDataProvider.BASE_URL}{edition.key}", type="text/html"),
    ]
    # As a work's alternates: two offers that would point at one document
    # here get distinct addresses (``edition_alternate_links``).
    hrefs: set[str] = set()
    for offer in sorted(offers, key=lambda o: offer_rank(o.rel, o.availability, o.price)):
        href = edition_target(edition, offer)
        if href in hrefs:
            href = f"{href}?{urlencode({'provider': offer.provider_name})}"
        link = edition_alternate_link(edition, record.author_name, offer, href)
        if link is not None:
            hrefs.add(href)
            links.append(link)
    return Publication(
        metadata=record.work_metadata([edition], language),
        links=links,
        images=record._work_images([edition]),
    )


def work_editions(
    work_olid: str,
    language: Optional[str] = None,
    access: Optional[str] = None,
    media_type: Optional[str] = None,
) -> list[Publication]:
    """Every edition of a work a reader of *language* can have, as the
    publications of a feed, best first: free, then a loan that can be taken
    now, then for sale, then a loan that is checked out. Within each, the
    reader's preferred language first, then the cheapest sale, then Open
    Library's order. Empty when the work has none (or there is no such
    work).

    A failed editions search raises; an edition Open Library gives no loan
    state for is listed with an unknown one."""
    from concurrent.futures import ThreadPoolExecutor

    language = canonical_language(language)
    media_type = canonical_media_type(media_type)
    params = {
        "q": _work_editions_query(work_olid, language, access, media_type),
        "limit": _WORK_EDITIONS_PAGE,
        "fields": ",".join(_WORK_EDITIONS_FIELDS),
    }
    url = f"{OpenLibraryDataProvider.BASE_URL}/search/editions.json"

    def page(offset: int) -> dict:
        return _get(url, params={**params, **({"offset": offset} if offset else {})}).json()

    first = page(0)
    answers = [first]
    offsets = range(_WORK_EDITIONS_PAGE, min(first.get("numFound") or 0, _WORK_EDITIONS_MAX), _WORK_EDITIONS_PAGE)
    if offsets:
        with ThreadPoolExecutor(max_workers=min(len(offsets), 4)) as pool:
            answers += list(pool.map(page, offsets))
    docs = [d for a in answers for d in a.get("docs") or [] if isinstance(d, dict) and d.get("key")]

    marcs = [m for code in parse_languages(language) if (m := iso_639_1_to_marc(code))]

    def preference(edition: OpenLibraryDataRecord.EditionDoc) -> int:
        found = [marcs.index(m) for m in edition.language or [] if m in marcs]
        return min(found) if found else len(marcs)

    listed: list[tuple[tuple, Publication]] = []
    for doc in docs:
        availability = doc.get("availability")
        status = availability.get("status") if isinstance(availability, dict) else None
        edition = OpenLibraryDataRecord.EditionDoc.model_validate({
            **{k: v for k, v in doc.items() if k in (
                "key", "title", "subtitle", "cover_i", "cover_width", "cover_height",
                "ebook_access", "language", "ia", "ia_collection", "publish_year",
            )},
            **({"availability": {"status": status}} if status in _AVAILABILITY_STATUSES else {}),
            # A recording says so as Open Library's providers do, so that the
            # edition is typed an audiobook.
            **({"providers": [{"provider_name": "librivox", "format": "audio"}]} if doc.get("id_librivox") else {}),
        })
        acquisitions = [
            OpenLibraryDataRecord.EditionProvider.model_validate(row)
            for row in doc.get("acquisitions") or [] if isinstance(row, dict)
        ]
        offers = _listed_offers(edition, acquisitions)
        if not offers:
            continue
        publication = _listed_publication(work_olid, doc, edition, offers, language, media_type)
        rank, price = _listed_rank(offers)
        listed.append(((rank, preference(edition), price), publication))
    listed.sort(key=lambda pair: pair[0])
    return [publication for _, publication in listed]


_AVAILABILITY_STATUSES = frozenset({"borrow_available", "borrow_unavailable", "open", "private", "error"})


class _HTMLStripper(_HTMLParser):
    def __init__(self):
        super().__init__()
        self._parts: list[str] = []

    def handle_data(self, data: str):
        self._parts.append(data)

    def get_text(self) -> str:
        return "".join(self._parts)


_md = _MarkdownIt()


def strip_markdown(text: str) -> str:
    """Convert Markdown/HTML to plain text using markdown-it-py.

    OpenLibrary descriptions may contain Markdown links, horizontal rules,
    emphasis, headings, and occasional inline HTML.  This function strips
    all of that to produce clean readable text suitable for OPDS 2.0
    ``description`` fields.
    """
    html = _md.render(text)
    stripper = _HTMLStripper()
    stripper.feed(html)
    result = stripper.get_text()
    result = result.replace('\r\n', '\n')
    result = _re.sub(r'\n{3,}', '\n\n', result)
    return result.strip()


# The tags whose text is not text: dropped with what they hold.
_HIDDEN_TAGS = frozenset({"script", "style", "template", "noscript", "iframe", "object", "svg", "math"})
# The tags that end a paragraph in a block of raw HTML.
_BLOCK_TAGS = frozenset({
    "p", "div", "section", "article", "blockquote", "li", "ul", "ol", "dl", "dt", "dd",
    "h1", "h2", "h3", "h4", "h5", "h6", "hr", "pre", "table", "tr", "center",
})
_BREAK = "\x00"
_PARAGRAPH = "\x01"


class _RawHTMLText(_HTMLParser):
    """The text of raw HTML, with a mark where a line or a paragraph ends."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._hidden = 0

    def handle_starttag(self, tag, attrs):
        self._tag(tag, closing=False)

    def handle_startendtag(self, tag, attrs):
        if tag in _HIDDEN_TAGS:
            return
        self._tag(tag, closing=False)

    def handle_endtag(self, tag):
        self._tag(tag, closing=True)

    def _tag(self, tag: str, closing: bool):
        if tag in _HIDDEN_TAGS:
            self._hidden = max(0, self._hidden + (-1 if closing else 1))
        elif self._hidden:
            return
        elif tag == "br":
            self._parts.append(_BREAK)
        elif tag in _BLOCK_TAGS:
            self._parts.append(_PARAGRAPH)

    def handle_data(self, data: str):
        if not self._hidden:
            self._parts.append(data)

    def paragraphs(self) -> list[list[str]]:
        """The paragraphs, each a list of its lines, white space as HTML has it."""
        out = []
        for paragraph in "".join(self._parts).split(_PARAGRAPH):
            lines = [" ".join(line.split()) for line in paragraph.split(_BREAK)]
            while lines and not lines[0]:
                lines.pop(0)
            while lines and not lines[-1]:
                lines.pop()
            if lines:
                out.append(lines)
        return out


def _raw_block_html(content: str) -> str:
    """A block of raw HTML as paragraphs of its text alone."""
    parser = _RawHTMLText()
    parser.feed(content)
    parser.close()
    return "".join(
        "<p>" + "<br />\n".join(_escape_html(line) for line in lines) + "</p>\n"
        for lines in parser.paragraphs()
    )


def _tag_name(html: str) -> tuple[str, bool]:
    """The name of the raw HTML tag *html* (lower case), and whether it closes."""
    match = _re.match(r"<\s*(/?)\s*([a-zA-Z][a-zA-Z0-9-]*)", html)
    if not match:
        return "", False
    return match.group(2).lower(), bool(match.group(1))


def _drop_inline_html(children: list) -> list:
    """An inline run without its raw HTML: a tag goes and its text stays, a
    <br> is a line break, and what a script or a style holds goes with it."""
    kept = []
    hidden = 0
    for token in children:
        if token.type == "html_inline":
            name, closing = _tag_name(token.content)
            if name in _HIDDEN_TAGS and not token.content.rstrip().endswith("/>"):
                hidden = max(0, hidden + (-1 if closing else 1))
            elif name == "br" and not hidden:
                token.type, token.tag, token.content = "hardbreak", "br", ""
                kept.append(token)
            continue
        if not hidden:
            kept.append(token)
    return kept


def _escape_html(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _image_as_text(self, tokens, idx, options, env):
    # A picture in a description is its words: the feed's HTML carries no
    # images, which a reader would have to fetch from anywhere.
    return _escape_html(self.renderInlineAsText(tokens[idx].children or [], options, env))


_md_html = _MarkdownIt("commonmark")
_md_html.add_render_rule("image", _image_as_text)


def markdown_to_html(text: str) -> str:
    """Open Library's Markdown as HTML, with its raw HTML dropped.

    Open Library renders a description's Markdown to HTML and sanitizes
    the result. Here the Markdown is rendered (paragraphs, lists, links,
    emphasis, headings, quotes and rules) and every raw HTML tag in the
    source is dropped, so the only tags in the answer are the ones
    markdown-it writes. A tag's text stays; a ``<br>`` stays a line break;
    a raw block's paragraphs stay paragraphs; a script or a style goes
    with all it holds. markdown-it refuses ``javascript:``, ``vbscript:``,
    ``file:`` and ``data:`` links, and an image is its alternative text.
    """
    tokens = _md_html.parse(text.replace("\r\n", "\n"))
    for token in tokens:
        if token.type == "html_block":
            token.content = _raw_block_html(token.content)
        elif token.type == "inline" and token.children:
            token.children = _drop_inline_html(token.children)
    # A paragraph that held raw HTML alone is empty now.
    html = _md_html.renderer.render(tokens, _md_html.options, {})
    html = _re.sub(r"<p>\s*</p>\n?", "", html)
    return html.strip()


def _is_latin_name(text: str) -> bool:
    """Return True if every alphabetic character in *text* is Latin-script.

    Uses Unicode character names (e.g. "LATIN SMALL LETTER A") rather than
    a codepoint range so that IPA extensions and all Latin Extended blocks
    are handled correctly, and non-Latin scripts (Cyrillic, Arabic, CJK, …)
    are reliably detected regardless of their codepoint position.
    """
    return all(
        _unicodedata.name(c, "").startswith("LATIN") or not c.isalpha()
        for c in text
    )


# olid -> Latin personal_name, or None when no Latin alternative was found.
_latin_author_cache: dict[str, Optional[str]] = {}


def _latin_name_for_author(olid: str, current_name: str) -> str:
    """Return a Latin-script display name for *olid*.

    When *current_name* is already Latin it is returned unchanged.
    Otherwise the author record is fetched (once, then cached) and
    ``personal_name`` is returned if it is Latin.  Falls back to
    *current_name* if no Latin alternative can be found.
    """
    if _is_latin_name(current_name):
        return current_name
    if olid in _latin_author_cache:
        return _latin_author_cache[olid] or current_name
    try:
        personal = _fetch_latin_personal_name(olid)
    except Exception:
        personal = None
    _latin_author_cache[olid] = personal
    return personal or current_name


def _fetch_latin_personal_name(olid: str) -> Optional[str]:
    """The author's ``personal_name`` if it is Latin, else None. Raises when
    the author record cannot be fetched."""
    data = _get(f"{OpenLibraryDataProvider.BASE_URL}/authors/{olid}.json").json()
    personal = data.get("personal_name")
    return personal if personal and _is_latin_name(personal) else None


# How long the shared cache keeps an author's Latin name (or that there is
# none): an author record changes rarely.
_LATIN_AUTHOR_TTL = 24 * 60 * 60


def _latin_author_key(olid: str) -> Optional[str]:
    return f"ol:latin_author:v1:{olid}" if _CACHE_KEY_PART.fullmatch(olid) else None


class AuthorInfo(typing.NamedTuple):
    """What the author page needs from ``/authors/<olid>.json``.

    ``photo_width``/``photo_height`` are the pixel size of the ``-L``
    rendition at ``https://covers.openlibrary.org/a/id/<photo_id>-L.jpg``,
    or ``None`` when unknown.
    """
    name: Optional[str]
    bio: Optional[str]
    photo_id: Optional[int]
    photo_width: Optional[int]
    photo_height: Optional[int]


_NO_AUTHOR_INFO = AuthorInfo(None, None, None, None, None)


def _first_photo_id(photos: object) -> Optional[int]:
    """First usable id in an author record's ``photos``; ``-1`` means none."""
    if not isinstance(photos, list):
        return None
    return next((p for p in photos if isinstance(p, int) and p > 0), None)


def _fetch_photo_size(photo_id: int) -> Optional[tuple[int, int]]:
    """Pixel size of the ``-L`` rendition of author photo *photo_id*.

    The covers server reports the original's size; the ``-L`` file is that
    scaled into the same box as book covers, so ``_fit_cover_size`` gives
    the exact size of the linked file. ``None`` when the size is unknown.
    """
    data = _get(f"https://covers.openlibrary.org/a/id/{photo_id}.json").json()
    return _fit_cover_size(data.get("width"), data.get("height"))


def fetch_author_info(olid: str) -> AuthorInfo:
    """Fetch name, bio and photo of an author from the OpenLibrary author API.

    The bio is HTML, from its Markdown (``markdown_to_html``). A failure to size the photo
    only drops the size; any other failure returns an all-``None``
    ``AuthorInfo``. Never raises.
    """
    try:
        r = _get(f"{OpenLibraryDataProvider.BASE_URL}/authors/{olid}.json")
        data = r.json()
        name: Optional[str] = data.get("name") or data.get("personal_name")
        # Prefer a Latin-script name when the OL primary name is in another script.
        if name and not _is_latin_name(name):
            personal = data.get("personal_name")
            if personal and _is_latin_name(personal):
                _latin_author_cache[olid] = personal
                name = personal
            else:
                _latin_author_cache[olid] = None
        raw_bio = data.get("bio")
        if isinstance(raw_bio, dict):
            raw_bio = raw_bio.get("value")
        bio: Optional[str] = (markdown_to_html(raw_bio) or None) if raw_bio else None
        photo_id = _first_photo_id(data.get("photos"))
    except Exception:
        return _NO_AUTHOR_INFO
    size: Optional[tuple[int, int]] = None
    if photo_id:
        try:
            size = _fetch_photo_size(photo_id)
        except Exception:
            size = None
    width, height = size if size else (None, None)
    return AuthorInfo(name, bio, photo_id, width, height)


def fetch_author_bio(olid: str) -> tuple[Optional[str], Optional[str]]:
    """Fetch author name and bio from the OpenLibrary author API.

    Returns ``(name, bio)`` where bio is HTML, from its Markdown.
    Returns ``(None, None)`` on any failure — never raises.
    """
    info = fetch_author_info(olid)
    return info.name, info.bio


def author_portrait_link(olid: str) -> Link:
    """The author's portrait, addressed by their id rather than by photo id.

    Spelled from the key a search result already carries, so it costs no
    request: the covers server answers ``/a/olid/<olid>`` with the photo the
    author record keeps. ``default=false`` makes it answer 404 for an author
    with no photo, rather than a blank image a client would show as one; a
    client falls back on the 404 as it would for any portrait that fails.
    No size: it is not known without asking, and a client draws a portrait
    into a shape of its own (a circle) whatever it measures.

    The author page keeps ``author_photo_links``, which costs a request for
    the record and one for the size, because there the size is worth having.
    """
    return Link(
        href=f"https://covers.openlibrary.org/a/olid/{olid}-L.jpg?default=false",
        type="image/jpeg",
        rel=REL_PORTRAIT,
    )


class GenreAuthor(typing.NamedTuple):
    """An author a genre's readers read: their key (``OL23919A``), their
    name, and how much of the genre's reading is theirs (``readers``, the
    reading-log entries summed over their works in it; ``works``, how many
    of those works there were)."""
    key: str
    name: str
    readers: int
    works: int


# How many of a genre's most-read works its authors are drawn from, and how
# many works an author needs among them to be drawn before an author with
# one: one book shelved in a genre is not a writer of it (Orwell's Animal
# Farm in fantasy). A thousand works name some four hundred authors in
# fantasy (2026-11-10: 2.7 s, against 2.2 s for 200 and their 104), deep
# enough for a client to scroll on through pages of them.
GENRE_AUTHOR_WINDOW = 1000
GENRE_AUTHOR_MIN_WORKS = 2


def genre_author_query(subject: dict, language: Optional[str] = None) -> str:
    """The Solr query of a genre's books as its feed asks for them
    (``genre_query``), in the reader's languages when they are given."""
    q = genre_query(subject)
    lang = _language_solr_clause(language)
    return f"{q} {lang}" if lang else q


def rank_genre_authors(docs: list[dict]) -> list[GenreAuthor]:
    """A genre's authors, most read first, from its most-read works
    (search.json docs with ``author_key``, ``author_name`` and
    ``readinglog_count``).

    A work counts for its first author only: the others are illustrators,
    translators and editors as often as co-writers. Authors with
    ``GENRE_AUTHOR_MIN_WORKS`` works among them come before those with
    fewer, each run ordered by readers summed over their works, ties to the
    first seen.

    Measured against the alternatives on 2026-11-10: author search by
    ``top_subjects`` and ``/subjects/*.json``'s authors both rank by how
    many works an author has, and lead fantasy with Daisy Meadows and Lexy
    Timms; this leads it with Rowling, Riordan, Martin and Tolkien."""
    found: dict[str, list] = {}
    for doc in docs:
        keys = doc.get("author_key") or []
        names = doc.get("author_name") or []
        if not keys or not names:
            continue
        key = keys[0]
        entry = found.setdefault(key, [names[0], 0, 0])
        entry[1] += int(doc.get("readinglog_count") or 0)
        entry[2] += 1
    authors = [GenreAuthor(k, n, r, w) for k, (n, r, w) in found.items()]
    order = {a.key: i for i, a in enumerate(authors)}
    return sorted(
        authors,
        key=lambda a: (a.works < GENRE_AUTHOR_MIN_WORKS, -a.readers, order[a.key]),
    )


def fetch_genre_authors(subject: dict, language: Optional[str] = None) -> list[GenreAuthor]:
    """One genre's authors, most read first (``rank_genre_authors``): one
    search.json for the genre's ``GENRE_AUTHOR_WINDOW`` most-read works.
    Raises on an upstream failure, as ``_get`` does."""
    r = _get(
        f"{OpenLibraryDataProvider.BASE_URL}/search.json",
        params={
            "q": genre_author_query(subject, canonical_language(language)),
            "sort": "readinglog",
            "fields": "author_key,author_name,readinglog_count",
            "limit": GENRE_AUTHOR_WINDOW,
        },
    )
    return rank_genre_authors(r.json().get("docs", []))


def interleave_genre_authors(lists: list[list[GenreAuthor]], limit: Optional[int] = None) -> list[GenreAuthor]:
    """Several genres' authors as one list: each genre's next in turn, so a
    big genre does not crowd a small one out, an author already listed
    skipped, cut at ``limit`` (none: all of them)."""
    limit = limit if limit is not None else sum(len(l) for l in lists)
    out: list[GenreAuthor] = []
    seen: set[str] = set()
    depth = max((len(l) for l in lists), default=0)
    for i in range(depth):
        for authors in lists:
            if len(out) >= limit:
                return out
            if i < len(authors) and authors[i].key not in seen:
                seen.add(authors[i].key)
                out.append(authors[i])
    return out


def featured_genre(code: str) -> Optional[dict]:
    """What ``code`` names for ``/genres/authors``: a reading interest, else
    a ``FEATURED_SUBJECTS`` entry (a browsing category), else None."""
    return reading_interest(code) or next(
        (s for s in OpenLibraryDataProvider.FEATURED_SUBJECTS if s.get("code") == code), None,
    )


def browse_target(category_code: str, subcategory_code: Optional[str] = None) -> Optional[dict]:
    """What a search's ``category`` and ``subcategory`` name: the browsing
    category, or its subcategory, or None for a code it does not have."""
    if subcategory_code:
        return browse_subcategory(category_code, subcategory_code)
    return browse_category(category_code)


def category_navigation(
    search_url: str,
    category_code: str,
    subcategory_code: Optional[str] = None,
    sort: Optional[str] = None,
    mode: str = "everything",
    language: Optional[str] = None,
    media_type: Optional[str] = None,
    access: Optional[str] = None,
) -> list[Navigation]:
    """A category's page's ``navigation``: All, the whole category, then its
    subcategories, the one shown marked ``self``. All carries ``REL_ALL``,
    so a client can leave it out and still find where a subcategory
    unchosen leads. Each keeps the page's order, filter and languages, so a
    reader moves between them and keeps what they chose. None for a
    category with no subcategories (Classics), and for a code it does not
    have."""
    found = browse_category(category_code)
    if found is None or not found["subcategories"]:
        return []

    def href(sub: Optional[str]) -> str:
        params: dict[str, str] = {}
        if sort:
            params["sort"] = sort
        params["category"] = category_code
        if sub:
            params["subcategory"] = sub
        if mode and mode != "everything":
            params["mode"] = mode
        if language:
            params["language"] = language
        if media_type:
            params["media_type"] = media_type
        if access and access != "general":
            params["access"] = access
        return f"{search_url}?{urlencode(params)}"

    def rel(code: Optional[str]) -> Optional[Union[str, List[str]]]:
        rels = [
            *(["self"] if code == (subcategory_code or None) else []),
            *([REL_ALL] if code is None else []),
        ]
        return rels[0] if len(rels) == 1 else (rels or None)

    entries = [(None, "All"), *((s["code"], s["presentable_name"]) for s in found["subcategories"])]
    return [
        Navigation(
            type="application/opds+json",
            title=title,
            href=href(code),
            **({"rel": r} if (r := rel(code)) is not None else {}),
        )
        for code, title in entries
    ]


def author_photo_links(info: AuthorInfo) -> Optional[List[Link]]:
    """The author page's ``images`` collection: the ``-L`` photo, carrying
    ``REL_PORTRAIT`` and, when known, the size of that exact file. ``None``
    when the author has no photo.
    """
    if not info.photo_id:
        return None
    dimensions = (
        {"width": info.photo_width, "height": info.photo_height}
        if info.photo_width and info.photo_height else {}
    )
    return [
        Link(
            href=f"https://covers.openlibrary.org/a/id/{info.photo_id}-L.jpg",
            type="image/jpeg",
            rel=REL_PORTRAIT,
            **dimensions,
        ),
    ]


def marc_language_to_iso_639_1(marc_code: str) -> Optional[str]:
    """Convert a MARC language code to an ISO 639-1 code using the cached languages map.

    Returns ``None`` (rather than raising) if the languages map cannot be fetched,
    so that book metadata is still returned without a language field on OL API errors.
    """
    try:
        return fetch_languages_map().get(marc_code)
    except Exception:
        return None


_languages_map_cache: Optional[dict[str, str]] = None
_languages_names_cache: dict[str, str] = {}  # iso_639_1 -> display name
_languages_map_fetched_at: float = 0.0
_LANGUAGES_MAP_TTL: float = 7 * 24 * 60 * 60  # 7 days — MARC↔ISO mappings essentially never change.


def fetch_languages_map() -> dict[str, str]:
    """Return a map of MARC language codes to ISO 639-1 codes.

    Also populates ``_languages_names_cache`` (iso_639_1 → display name) as a
    side-effect so ``fetch_language_options`` can build the full language list
    without a second API call.

    Results are cached for ``_LANGUAGES_MAP_TTL`` seconds.  Unlike
    ``@functools.cache``, a failure to fetch does **not** poison the cache —
    the next request will retry the OL API rather than returning stale ``{}``.
    """
    global _languages_map_cache, _languages_names_cache, _languages_map_fetched_at
    now = _time.monotonic()
    if _languages_map_cache is not None and (now - _languages_map_fetched_at) < _LANGUAGES_MAP_TTL:
        return _languages_map_cache
    try:
        r = _get("https://openlibrary.org/query.json?type=/type/language&key&name&identifiers&limit=1000")
    except Exception:
        if _languages_map_cache is not None:
            return _languages_map_cache
        raise
    data = cast(List[OpenLibraryLanguageStub], r.json())
    languages: dict[str, str] = {}
    names: dict[str, str] = {}
    for lang in data:
        marc_code = lang["key"].split("/")[-1]
        identifiers = lang.get("identifiers")
        if not identifiers:
            continue
        iso_codes = identifiers.get("iso_639_1", [])
        if iso_codes:
            iso = iso_codes[0]
            languages[marc_code] = iso
            name = lang.get("name")
            if name:
                names[iso] = name
    _languages_map_cache = languages
    _languages_names_cache = names
    _languages_map_fetched_at = now
    return languages


_FALLBACK_LANGUAGE_OPTIONS: list[tuple[Optional[str], str]] = [
    (None, "All"),
    ("en", "English"),
    ("es", "Spanish"),
    ("fr", "French"),
    ("hi", "Hindi"),
]


def fetch_language_options() -> list[tuple[Optional[str], str]]:
    """Return all available language options sorted alphabetically by display name.

    Each entry is ``(iso_639_1_code, display_name)``.  The first entry is
    always ``(None, "All")`` meaning no language filter.  Falls back to a
    small hardcoded list if the OL API is unavailable and no cached data exists.
    """
    try:
        fetch_languages_map()
    except Exception:
        pass
    if not _languages_names_cache:
        return list(_FALLBACK_LANGUAGE_OPTIONS)
    options: list[tuple[Optional[str], str]] = [(None, "All")]
    options.extend(sorted(_languages_names_cache.items(), key=lambda x: x[1]))
    return options


_iso_to_marc_cache: dict[str, str] = {}


def iso_639_1_to_marc(iso_code: str) -> Optional[str]:
    """Convert an ISO 639-1 code (e.g. 'en') to a MARC language code (e.g. 'eng').

    Uses a reverse-lookup cache built from ``fetch_languages_map()`` to avoid
    a linear scan on every call.  Returns ``None`` if no mapping is found.
    """
    lang_map = fetch_languages_map()  # MARC → ISO
    if iso_code in lang_map:
        return iso_code
    if iso_code in _iso_to_marc_cache:
        return _iso_to_marc_cache[iso_code]
    # Rebuild reverse cache from the latest map.
    _iso_to_marc_cache.clear()
    for marc, iso in lang_map.items():
        _iso_to_marc_cache[iso] = marc
    return _iso_to_marc_cache.get(iso_code)


def parse_languages(raw: Optional[str]) -> list[str]:
    """Split a ``language`` parameter into its codes.

    ``language`` is a comma-separated list of ISO 639-1 codes, the reader's
    primary language first: ``"en,fr"``.  Codes are lowercased and stripped,
    empties dropped, duplicates removed with the first occurrence kept, so
    ``" EN, fr,,en"`` reads as ``["en", "fr"]``.
    """
    if not raw:
        return []
    seen: list[str] = []
    for part in raw.split(","):
        code = part.strip().lower()
        if code and code not in seen:
            seen.append(code)
    return seen


def canonical_language(raw: Optional[str]) -> Optional[str]:
    """The one spelling of a ``language`` parameter: ``"en,fr"`` or ``None``.

    Idempotent.  Every entry point canonicalises first, so the hrefs a feed
    emits and the keys a cache is filed under are the same for ``"EN, fr"``
    and ``"en,fr"``.
    """
    codes = parse_languages(raw)
    return ",".join(codes) if codes else None


# The values a ``mode`` list may name, in their canonical order. ``everything``
# is not one of them: it is what an empty list means.
_MODE_VALUES: tuple[str, ...] = ("open_access", "ebooks", "buyable", "print_disabled")

# The values a ``media_type`` list may name, in their canonical order.
_MEDIA_TYPE_VALUES: tuple[str, ...] = ("ebook", "audiobook")


def _parse_listed(raw: Optional[str], allowed: tuple[str, ...]) -> list[str]:
    """Split a comma-separated parameter into the allowed values it names.

    Values are lowercased and stripped; unknown ones and duplicates are
    dropped.  The result is in ``allowed``'s order rather than the caller's,
    since the values of these lists (unlike languages) carry no priority —
    so ``"buyable,ebooks"`` and ``"ebooks, buyable"`` read the same.
    """
    if not raw:
        return []
    named = {part.strip().lower() for part in raw.split(",")}
    return [value for value in allowed if value in named]


def parse_modes(raw: Optional[str]) -> list[str]:
    """The availability modes a ``mode`` parameter names: ``"ebooks,buyable"``
    is ``["ebooks", "buyable"]``; ``"everything"``, empty and unknown values
    name none, which is everything."""
    return _parse_listed(raw, _MODE_VALUES)


def canonical_mode(raw: Optional[str]) -> str:
    """The one spelling of a ``mode`` parameter: ``"ebooks,buyable"``, or
    ``"everything"`` for none.  Idempotent, like ``canonical_language``."""
    modes = parse_modes(raw)
    return ",".join(modes) if modes else "everything"


def parse_media_types(raw: Optional[str]) -> list[str]:
    """The media types a ``media_type`` parameter names, in canonical order."""
    return _parse_listed(raw, _MEDIA_TYPE_VALUES)


def lists_recordings(media_type: Optional[str]) -> bool:
    """Whether a work under this ``media_type`` lists its recordings alone:
    under ``audiobook`` by itself. Any other value lists every edition."""
    return parse_media_types(media_type) == ["audiobook"]


def canonical_media_type(raw: Optional[str]) -> Optional[str]:
    """The one spelling of a ``media_type`` parameter, or ``None`` for all."""
    types = parse_media_types(raw)
    return ",".join(types) if types else None


def _language_solr_clause(raw: Optional[str]) -> Optional[str]:
    """The Solr clause that keeps works in any of the given languages.

    Each ISO code is mapped to its MARC code; one that maps to nothing is
    ignored.  None mapped is no clause; one is ``language:eng``; several are
    ``language:(eng OR fre)``.
    """
    marcs: list[str] = []
    for code in parse_languages(raw):
        marc = iso_639_1_to_marc(code)
        if marc and marc not in marcs:
            marcs.append(marc)
    if not marcs:
        return None
    if len(marcs) == 1:
        return f"language:{marcs[0]}"
    return f"language:({' OR '.join(marcs)})"


def _is_english_or_all(language: Optional[str]) -> bool:
    """Whether the front page keeps its English rules for this selection."""
    languages = parse_languages(language)
    return not languages or "en" in languages


def _has_acquisition_options(record: OpenLibraryDataRecord) -> bool:
    """Check if a record's edition would produce at least one usable OPDS link.

    Mirrors the filtering logic in ``ol_acquisition_to_opds_links`` so that
    books with no actionable link are hidden from results.

    A work-level ``id_librivox`` is deliberately *not* enough on its own: the
    LibriVox fallback in ``links()`` is a plain ``rel=alternate`` catalog page,
    which no OPDS client can acquire or open.  Such an entry must come from the
    edition's own providers (IA webpub, epub/pdf download, or a purchase link)
    to be servable. A file the provider's own feed offers
    (``harvested_download_links``) is one too.
    """
    edition = record.editions.docs[0] if record.editions and record.editions.docs else None
    if not edition:
        return False
    if harvested_download_links(edition):
        return True
    for p in edition.providers or []:
        if not p.url:
            continue
        # Any IA provider produces a webpub alternate link.
        if p.provider_name == "ia" and edition.ia:
            return True
        # epub/pdf → download link.
        if p.format in _DOWNLOADABLE_FORMATS:
            return True
        # web + access="buy" → purchase link to an external bookstore.
        if p.format == "web" and p.access == "buy":
            return True
    return False


def _resolve_latin_author_names(records: list[OpenLibraryDataRecord]) -> None:
    """Resolve non-Latin author names (e.g. Cyrillic) to their Latin personal_name.

    OL's search index stores author_name from the author record's `name` field,
    which for authors like Chekhov is in their native script. We fetch the author
    record once (cached) and use personal_name when it is Latin-script.
    """
    olid_to_nonlatin: dict[str, str] = {}  # olid -> first non-Latin name seen
    for r in records:
        if r.author_name and r.author_key:
            for name, key in zip(r.author_name, r.author_key):
                if not _is_latin_name(name) and key not in _latin_author_cache and key not in olid_to_nonlatin:
                    olid_to_nonlatin[key] = name
    # The shared cache first: another process (or this one before a restart)
    # may have fetched them.
    keys = {olid: key for olid in olid_to_nonlatin if (key := _latin_author_key(olid))}
    kept = _cache_get(list(keys.values()))
    for olid, key in keys.items():
        entry = kept.get(key)
        if isinstance(entry, dict) and "name" in entry:
            _latin_author_cache[olid] = entry["name"]
            del olid_to_nonlatin[olid]
    if olid_to_nonlatin:
        from concurrent.futures import ThreadPoolExecutor
        shared: dict[str, dict] = {}

        def resolve(olid: str) -> None:
            try:
                personal = _fetch_latin_personal_name(olid)
            except Exception:
                # Not shared: another process may fetch it.
                _latin_author_cache[olid] = None
                return
            _latin_author_cache[olid] = personal
            if olid in keys:
                shared[keys[olid]] = {"name": personal}

        with ThreadPoolExecutor(max_workers=min(len(olid_to_nonlatin), 4)) as pool:
            list(pool.map(resolve, olid_to_nonlatin))
        _cache_set(shared, _LATIN_AUTHOR_TTL)
    for record in records:
        if record.author_name and record.author_key:
            resolved = [
                (_latin_author_cache.get(key) or name) if not _is_latin_name(name) else name
                for name, key in zip(record.author_name, record.author_key)
            ]
            # Preserve any trailing names that have no corresponding author_key entry.
            resolved.extend(record.author_name[len(resolved):])
            record.author_name = resolved


def _has_cover(record: OpenLibraryDataRecord) -> bool:
    """Check if a record has a cover image at the edition or work level."""
    edition = record.editions.docs[0] if record.editions and record.editions.docs else None
    if edition and edition.cover_i:
        return True
    return bool(record.cover_i)


def _is_currently_available(record: OpenLibraryDataRecord) -> bool:
    """Check if a record's edition is currently available (not checked out)."""
    edition = record.editions.docs[0] if record.editions and record.editions.docs else None
    if not edition:
        return False
    if edition.ebook_access == "public":
        return True
    if edition.availability and edition.availability.status == "borrow_unavailable":
        return False
    return True


def _parse_price_amount(price: str) -> Optional[float]:
    """Parse the leading numeric portion of a price string (e.g. '0.99 USD') into a float.

    Returns None if parsing fails.
    """
    if not price:
        return None
    numeric_part = price.split(maxsplit=1)[0]
    try:
        return float(numeric_part)
    except ValueError:
        return None


def _has_buyable_provider(record: OpenLibraryDataRecord) -> bool:
    """Whether the record's edition is for sale at a price above nothing:
    a provider with a price, or a sale among the offers its card lists
    (``edition_offers``), which is where a harvested price is. Vanishing
    Culture's $1.01 at Better World Books is a harvested row only, and Buy
    missed it while its card showed the price."""
    edition = record.editions.docs[0] if record.editions and record.editions.docs else None
    if not edition:
        return False
    for p in edition.providers or []:
        if not p.price:
            continue
        amount = _parse_price_amount(p.price)
        if amount is not None and amount > 0:
            return True
    return any(
        offer.rel == REL_BUY and offer.price is not None and offer.price["value"] > 0
        for offer in edition_offers(edition)
    )


def _get_edition_ebook_access(record: OpenLibraryDataRecord) -> Optional[str]:
    """Return the edition-level ebook_access, falling back to the work-level value.

    Used by the availability post-filter to enforce mode boundaries after
    language-based edition resolution may have swapped in a different edition.
    """
    edition = record.editions.docs[0] if record.editions and record.editions.docs else None
    if edition and edition.ebook_access:
        return edition.ebook_access
    return record.ebook_access


# Strict allowlist of edition-level ebook_access values per availability mode.
# The Solr query for 'ebooks' uses a range that includes 'public'; this post-filter
# enforces the correct boundary after all edition resolution is complete.
# 'buyable' is intentionally excluded: it is filtered client-side via
# _has_buyable_provider, and an open-access book with a priced provider is a valid result.
_EBOOK_MODE_ALLOWED: dict[str, frozenset[str]] = {
    "ebooks":          frozenset({"borrowable", "printdisabled"}),
    "open_access":     frozenset({"public"}),
    "print_disabled":  frozenset({"printdisabled"}),
}


# The edition-level ebook_access values each availability mode's Solr clause
# admits. 'buyable' admits every servable value: a book the Archive gives
# away may be sold too (Vanishing Culture, free at the Archive and $1.01 at
# Better World Books), and its real test is client-side.
_MODE_ACCESS_VALUES: dict[str, tuple[str, ...]] = {
    "ebooks":         ("borrowable", "printdisabled"),
    "print_disabled": ("printdisabled",),
    "open_access":    ("public",),
    "buyable":        ("borrowable", "printdisabled", "public"),
}


def _mode_ebook_access_clause(mode: str, public: bool = True) -> str:
    """Return the Solr ``ebook_access`` clause for an availability *mode*.

    *mode* may be a list (``"ebooks,open_access"``): the clause admits what
    any of the listed modes admits, an OR of their values.

    Single source of truth shared by ``search`` and ``_count_for_mode`` so the
    displayed results and the per-mode facet counts can never drift apart.

    Values are enumerated rather than using a Solr range: lexicographic order is
    ``borrowable < no_ebook < printdisabled < public``, so a range like
    ``[borrowable TO *]`` would sweep in ``no_ebook`` (print-only, unservable
    over OPDS) and ``[printdisabled TO *]`` would sweep in ``public``.

    ``everything`` floors to the three *servable* values (anything with an
    actual ebook). Without this, an unfiltered query returns ``no_ebook``
    print-only works that ``_has_acquisition_options`` then silently drops,
    leaving an empty feed with an inflated ``numFound`` total.

    Without *public* the clause leaves ``public`` out: a public domain query
    in a mode that admits none of its books (``_availability_query``), where
    Buy must still find none, though it admits public books elsewhere.
    """
    modes = parse_modes(mode)
    if not modes:
        # everything
        return "ebook_access:(borrowable OR printdisabled OR public)"
    values: list[str] = []
    for m in modes:
        for value in _MODE_ACCESS_VALUES[m]:
            if value not in values and (public or value != "public"):
                values.append(value)
    # The servable values in the order the single-mode clauses always spelled
    # them, so a list's clause and a single mode's never differ in spelling.
    values.sort(key=["borrowable", "printdisabled", "public"].index)
    if len(values) == 1:
        return f"ebook_access:{values[0]}"
    return f"ebook_access:({' OR '.join(values)})"


# The edition-level ebook_access values a general-access search asks Open
# Library to surface, per availability mode: what the reader can have, so
# never print-disabled. 'buyable' is tested client-side on the edition's
# providers, so it asks for any edition with an ebook.
_MODE_EDITION_ACCESS_VALUES: dict[str, tuple[str, ...]] = {
    "ebooks":         ("borrowable",),
    "print_disabled": (),
    "open_access":    ("public",),
    "buyable":        ("borrowable", "public"),
}


def _edition_scope_clause(
    mode: str, language: Optional[str], access: Optional[str],
) -> Optional[str]:
    """The ``edition.``-scoped Solr clauses that make Open Library give each
    work an edition the reader can have, or ``None`` for no clause.

    Search returns one edition per work. Without these clauses that edition
    is often a print-disabled printing, and the general-access post-filter
    then drops the whole work, even when the work has a borrowable edition.
    ``edition.ebook_access:`` picks an edition the mode admits, without
    print-disabled ones; ``edition.language:`` picks one in the reader's
    languages. Under ``access=print_disabled`` there is no clause: every
    edition is the reader's to have.
    """
    if access == "print_disabled":
        return None
    modes = parse_modes(mode)
    values: list[str] = []
    for m in modes or ["buyable"]:  # everything admits what buyable does
        for value in _MODE_EDITION_ACCESS_VALUES[m]:
            if value not in values:
                values.append(value)
    if not values:
        return None
    values.sort(key=["borrowable", "public"].index)
    access_values = values[0] if len(values) == 1 else f"({' OR '.join(values)})"
    clause = f"edition.ebook_access:{access_values}"
    language_clause = _language_solr_clause(language)
    if language_clause:
        clause = f"{clause} edition.{language_clause}"
    return clause


def _passes_mode(record: "OpenLibraryDataRecord", mode: str) -> bool:
    """Whether a record belongs under one availability mode, after edition
    resolution — the post-filter ``search`` applies, per listed mode.

    ``open_access`` keeps the work-level fallback: a public-domain work whose
    language-preferred edition is borrowable is still genuinely open.  The
    others use the displayed edition only — the work-level fallback leaked
    open-access editions into "Borrow".  ``buyable`` is a test of providers;
    Solr has no field for it.
    """
    if mode == "buyable":
        return _has_buyable_provider(record)
    allowed = _EBOOK_MODE_ALLOWED[mode]
    if mode == "open_access":
        return _get_edition_ebook_access(record) in allowed or record.ebook_access in allowed
    return _get_edition_ebook_access(record) in allowed

_EBOOK_ACCESS_RANK = {
    "public": 3,
    "borrowable": 2,
    "printdisabled": 1,
    "no_ebook": 0,
}


def _ebook_access_rank(ebook_access: Optional[str]) -> int:
    """Return a numeric rank for an ebook_access value (higher = more accessible)."""
    return _EBOOK_ACCESS_RANK.get(ebook_access or "no_ebook", 0)


class _ResolvedEdition(typing.NamedTuple):
    """Result of _resolve_preferred_edition."""
    edition: "OpenLibraryDataRecord.EditionDoc"
    author_name: Optional[list[str]]
    author_key: Optional[list[str]]


def _resolve_preferred_edition(
    work_key: str,
    marc_language: str,
    edition_fields: list[str],
) -> Optional["_ResolvedEdition"]:
    """Find a full EditionDoc for *work_key* in the preferred MARC language code.

    Uses a single search call with ``language:<marc>`` + ``lang=<iso>`` so
    OL returns the work with the preferred-language edition directly.

    Falls back to the two-request approach (editions endpoint → search by
    edition key) if the single-call result doesn't match, ensuring backward
    compatibility with older OL API behaviour.

    Returns a ``_ResolvedEdition`` namedtuple (edition + author data) or
    ``None`` if no matching edition is found or any request fails.
    """
    # work_key is like "/works/OL123W" — extract the OLID for a key: query.
    work_olid = work_key.split("/")[-1]
    iso_lang = fetch_languages_map().get(marc_language)
    search_fields = "editions,author_name,author_key," + ",".join(edition_fields)

    try:
        # Single-call approach: search by work key with language filter.
        r = _get(
            f"{OpenLibraryDataProvider.BASE_URL}/search.json",
            params={
                "q": f"key:/works/{work_olid} language:{marc_language}",
                "editions": "true",
                **({'lang': iso_lang} if iso_lang else {}),
                "fields": search_fields,
                "limit": 1,
            },
        )
        docs = r.json().get("docs", [])
        if docs:
            edition_docs = docs[0].get("editions", {}).get("docs", [])
            if edition_docs:
                ed = OpenLibraryDataRecord.EditionDoc.model_validate(edition_docs[0])
                # Verify the returned edition actually matches the language.
                # OpenLibrary search results may surface edition.language as either
                # MARC ("eng") or ISO ("en") depending on the endpoint/path.
                if ed.language and (marc_language in ed.language or (iso_lang and iso_lang in ed.language)):
                    return _ResolvedEdition(
                        edition=ed,
                        author_name=docs[0].get("author_name") or None,
                        author_key=docs[0].get("author_key") or None,
                    )

        # Fallback: editions endpoint → search by edition key (2 requests).
        # Handles cases where the single-call approach returns a mismatched
        # edition or OL's lang param doesn't produce the expected result.
        r2 = _get(
            f"{OpenLibraryDataProvider.BASE_URL}{work_key}/editions.json",
            params={"limit": 50, "fields": "key,languages"},
        )
        preferred_olid: Optional[str] = None
        for entry in r2.json().get("entries", []):
            langs = [lang["key"].split("/")[-1] for lang in entry.get("languages", [])]
            if marc_language in langs:
                preferred_olid = entry["key"].split("/")[-1]
                break

        if not preferred_olid:
            return None

        r3 = _get(
            f"{OpenLibraryDataProvider.BASE_URL}/search.json",
            params={
                "q": f"edition_key:{preferred_olid}",
                "editions": "true",
                "fields": search_fields,
                "limit": 1,
            },
        )
        docs = r3.json().get("docs", [])
        if not docs:
            return None
        edition_docs = docs[0].get("editions", {}).get("docs", [])
        if not edition_docs:
            return None
        edition = OpenLibraryDataRecord.EditionDoc.model_validate(edition_docs[0])
        return _ResolvedEdition(
            edition=edition,
            author_name=docs[0].get("author_name") or None,
            author_key=docs[0].get("author_key") or None,
        )
    except Exception:
        return None


_EDITION_RESOLVE_FIELDS = [
    "key", "title", "subtitle", "description", "cover_i", "cover_width", "cover_height",
    "ebook_access", "language", "ia", "availability", "providers", "publish_year",
    "editions.opds_acquisitions", "ia_collection",
]


def _align_editions_to_language(
    records: list[OpenLibraryDataRecord],
    language: str,
    resolve_mismatched: bool = False,
) -> list[OpenLibraryDataRecord]:
    """Reorder or resolve editions so the first one matches *language* (ISO 639-1).

    - Multiple editions: move language-matching ones to the front (free).
    - Single mismatched edition: when *resolve_mismatched* is ``True``,
      call ``_resolve_preferred_edition`` (2 HTTP requests per record).
      This is expensive and should only be used for targeted queries
      (e.g. ``edition_key:``).  For general searches the Solr
      ``language:`` filter + ``lang`` param already ensure the right
      edition in almost all cases.
    """
    # ``language`` is ISO 639-1 (e.g. "en"), but edition ``language`` fields
    # store MARC codes (e.g. "eng"). Convert once so all comparisons match.
    marc_lang: Optional[str] = iso_639_1_to_marc(language)
    for record in records:
        if not (record.editions and record.editions.docs):
            continue
        if len(record.editions.docs) > 1:
            matched = [d for d in record.editions.docs if d.language and marc_lang and marc_lang in d.language]
            others = [d for d in record.editions.docs if not (d.language and marc_lang and marc_lang in d.language)]
            if matched:
                record.editions.docs = matched + others
        elif resolve_mismatched:
            ed = record.editions.docs[0]
            if not ed.language or not marc_lang or marc_lang not in ed.language:
                if marc_lang and record.key:
                    preferred = _resolve_preferred_edition(
                        record.key, marc_lang, _EDITION_RESOLVE_FIELDS
                    )
                    if preferred:
                        record.editions.docs[0] = preferred.edition
                        if preferred.author_name:
                            record.author_name = preferred.author_name
                        if preferred.author_key:
                            record.author_key = preferred.author_key
    return records


# ---------------------------------------------------------------------------
# Shared availability-facet primitives
# ---------------------------------------------------------------------------

# Link relations the feed emits beyond the registered ones (``self``, ``next``,
# ``search``, …). ``REL_SORT_POPULAR`` is OPDS's own; the facet relations are
# extension relations (RFC 8288), so each is a URL under a host we control that
# resolves to the page documenting it, served by opds.openlibrary.org's ``/rel/``
# route. They are fixed strings, not built from the deployment's base URL: a
# relation names a kind of link, the same on every host.
#
# Every option link of a facet group carries that group's relation, so a client
# can find the Availability picker by relation whatever its title says, and the
# applied option carries ``["self", <group relation>]``.
REL_FACET_AVAILABILITY: str = "https://openlibrary.org/opds/rel/facet/availability"
REL_FACET_LANGUAGE: str = "https://openlibrary.org/opds/rel/facet/language"
REL_FACET_MEDIA_TYPE: str = "https://openlibrary.org/opds/rel/facet/media-type"
REL_FACET_ACCESS: str = "https://openlibrary.org/opds/rel/facet/access"
REL_FACET_SORT: str = "https://openlibrary.org/opds/rel/facet/sort"
# The trending carousel's self link also carries this registered relation,
# as does the Popular Books carousel on an author page.
REL_SORT_POPULAR: str = "http://opds-spec.org/sort/popular"
# OPDS's relation for the newest first: the Sort group's Recent option.
REL_SORT_NEW: str = "http://opds-spec.org/sort/new"
# A feed-level ``images`` entry that pictures the person the feed is about:
# the author's photo on ``/authors/<olid>``. Also a link on each author of a
# publication (``metadata.author[].links``), so a client can picture an author
# it has not opened: the search results' author.
REL_PORTRAIT: str = "https://openlibrary.org/opds/rel/portrait"
# Not a relation but a subject scheme (RWPM subject object, ``scheme``),
# documented on the same page: the subject that is the work's genre, the one
# of the catalogue's genres its Popular in shelf is drawn from.
SCHEME_GENRE: str = "https://openlibrary.org/opds/rel/genre"
# A subject scheme too: the subject that is the reading interest the work
# counts for, the most specific of them it matches (``work_interest``), so
# a client can tell what a reader's books are about in the words of the
# interests it asks them to pick.
SCHEME_INTEREST: str = "https://openlibrary.org/opds/rel/interest"
# The front page's templated link to the authors the readers of the genres
# named by ``genre`` (their codes, comma-separated) read: the authors a
# client offers a new reader to follow.
REL_GENRE_AUTHORS: str = "https://openlibrary.org/opds/rel/genre/authors"
# The front page's templated link to the books of the authors named by
# ``author`` (their keys, comma-separated), the most read of late first:
# what a client shows from the authors a reader follows.
REL_AUTHORS_BOOKS: str = "https://openlibrary.org/opds/rel/authors/books"
# A navigation entry that is a reading interest: one of what a client asks a
# new reader to pick, in the front page's Reading interests group. It leads
# to the interest's books, its category's or its subcategory's.
REL_READING_INTEREST: str = "https://openlibrary.org/opds/rel/reading-interest"
# The navigation entry that is the whole of what the others narrow: a
# category's All, beside its subcategories. A client may draw the others as
# choices with none chosen, and lead here when the chosen one is unchosen.
REL_ALL: str = "https://openlibrary.org/opds/rel/all"
# A work's link to every edition of it a reader can have, as a feed of its
# own (``work_editions``): the work lists only the best few.
REL_EDITIONS: str = "https://openlibrary.org/opds/rel/editions"
# ``properties.editions`` on a card's self link when the feed could not
# compose the work's editions: its alternates are only the edition the search
# surfaced, and the work's own document lists the rest.
EDITIONS_SURFACED: str = "surfaced"


def _set_facet_rel(link: dict, rel: str, active: bool) -> None:
    """Give a facet option link its group's relation, plus ``self`` when it is
    the applied option (OPDS 2.0 §2.4), as a list of the two."""
    link["rel"] = ["self", rel] if active else rel


# Single canonical label per mode — used by both build_facets and build_home_facets.
# In the order the design lists Access: everything, then free, borrow, buy.
_AVAILABILITY_MODES: list[tuple[str, str]] = [
    ("everything",     "Everything"),
    ("open_access",    "Open Access"),
    ("ebooks",         "Borrow"),
    ("buyable",        "Buy"),
]

# All homepage groups are always attempted regardless of language corpus size;
# the empty-publications filter at the end of ``build_home_feed`` is what drops
# carousels that came back zero. Pruning by corpus size was too aggressive and
# hid groups that would have filled fine for mid-tier languages.

# Media type options for the Format facet group (OPDS 2.0 §2.4).
# ``None`` means "no media type filter" (All).
_MEDIA_TYPE_OPTIONS: list[tuple[Optional[str], str]] = [
    (None, "All"),
    ("ebook", "Books"),
    ("audiobook", "Audiobooks"),
]


def _build_availability_links(
    mode: str,
    href_fn: typing.Callable[[str], str],
    labels: Optional[dict[str, str]] = None,
    counts: Optional[dict[str, Optional[int]]] = None,
    exclude: Optional[set[str]] = None,
) -> list[dict]:
    """Build the list of availability facet link dicts (single implementation).

    Each caller supplies its own ``href_fn`` (Open/Closed) so this function
    never needs to change when a new page type needs availability facets.

    Each option's link narrows to that one mode; with a list applied, every
    listed mode's link is marked ``rel: "self"``, and "Everything" only when
    none is. Every link carries ``REL_FACET_AVAILABILITY`` as well.

    Args:
        mode: Currently active mode value (e.g. ``"ebooks"``), or a list of
            them (``"ebooks,buyable"``).
        href_fn: Converts a mode value string to a full URL.
        labels: ``{mode_value: display_label}`` overrides.  Unspecified modes
            fall back to the search-page label in ``_AVAILABILITY_MODES``.
        counts: ``{mode_value: item_count}`` for ``numberOfItems`` (OPDS 2.0 §2.4).
        exclude: Mode values to omit from the facet list.
    """
    default_labels = {val: label for val, label in _AVAILABILITY_MODES}
    resolved = {**default_labels, **(labels or {})}
    counts = counts or {}
    exclude = exclude or set()
    selected = parse_modes(mode)
    links = []
    for val, _ in _AVAILABILITY_MODES:
        if val in exclude:
            continue
        link: dict = {
            "title": resolved[val],
            "href": href_fn(val),
            "type": "application/opds+json",
        }
        active = (val == "everything" and not selected) or val in selected
        _set_facet_rel(link, REL_FACET_AVAILABILITY, active)
        if active:
            link.setdefault("properties", {})["active"] = True
        count = counts.get(val)
        if count is not None:
            link.setdefault("properties", {})["numberOfItems"] = count
        links.append(link)
    return links


def _build_language_links(
    language: Optional[str],
    href_fn: typing.Callable[[Optional[str]], str],
    counts: Optional[dict[str, int]] = None,
) -> list[dict]:
    """Build the list of language facet link dicts per OPDS 2.0 §2.4.

    Uses ``fetch_language_options()`` to return all languages available in OL,
    sorted alphabetically.  Falls back to a small hardcoded list if OL is down.

    The currently active language is indicated by ``rel: "self"`` on its link,
    as required by the OPDS 2.0 specification, and every link carries
    ``REL_FACET_LANGUAGE``.  ``language=None`` means
    "All Languages" (no filter); that entry is always first in the list.

    The links stay single-select, as OPDS facets are: each narrows to one
    language and "All" clears.  A selection of several languages (``"en,fr"``)
    marks no entry active — it is not any one of them — but keeps every
    selected language listed whatever its count.

    Args:
        language: Active ISO 639-1 code (e.g. ``"en"``), a comma-separated
            list of them, or ``None`` for the "All Languages" (unfiltered)
            selection.
        href_fn: Converts a language code (or ``None``) to a full URL.
        counts: Optional ``{iso_639_1: numFound}`` map. When supplied, only
            languages with ``count > 0`` are emitted (the active language is
            kept regardless so the UI can still show it as selected) and the
            count is exposed via ``properties.numberOfItems``. When ``None``
            the full language list is emitted unfiltered — used as the
            fallback path when the count request fails.
    """
    selected = parse_languages(language)
    links = []
    for lang_code, label in fetch_language_options():
        if counts is not None and lang_code is not None and lang_code not in selected:
            if counts.get(lang_code, 0) <= 0:
                continue
        link: dict = {
            "title": label,
            "href": href_fn(lang_code),
            "type": "application/opds+json",
        }
        if counts is not None and lang_code is not None:
            n = counts.get(lang_code)
            if n is not None and n > 0:
                link.setdefault("properties", {})["numberOfItems"] = n
        is_active = (lang_code is None and not selected) or (lang_code is not None and selected == [lang_code])
        _set_facet_rel(link, REL_FACET_LANGUAGE, is_active)
        if is_active:
            link.setdefault("properties", {})["active"] = True
        links.append(link)
    return links

def _apply_media_type_filter(query: str, media_type: Optional[str]) -> str:
    """Return *query* with a Solr clause for the requested media type.

    - ``media_type="audiobook"`` appends ``id_librivox:*`` to restrict to
      works that have a LibriVox audio recording on the Internet Archive.
    - ``media_type="ebook"`` appends ``ebook_access:[printdisabled TO *]``
      when that filter is not already present.
    - ``media_type=None`` returns the query unchanged, and so does the list
      of both: every servable work is one or the other.
    """
    types = parse_media_types(media_type)
    if types == ["audiobook"]:
        return f"{query} id_librivox:*".strip()
    if types == ["ebook"] and "ebook_access:" not in query:
        return f"{query} ebook_access:[printdisabled TO *]".strip()
    return query


def _build_media_type_links(
    media_type: Optional[str],
    href_fn: typing.Callable[[Optional[str]], str],
) -> list[dict]:
    """Build the list of media type facet link dicts per OPDS 2.0 §2.4.

    As with availability: each link narrows to one type, and with a list
    applied every listed type is marked ``rel: "self"``. Every link carries
    ``REL_FACET_MEDIA_TYPE``.
    """
    selected = parse_media_types(media_type)
    links = []
    for mt_code, label in _MEDIA_TYPE_OPTIONS:
        link: dict = {
            "title": label,
            "href": href_fn(mt_code),
            "type": "application/opds+json",
        }
        active = (mt_code is None and not selected) or mt_code in selected
        _set_facet_rel(link, REL_FACET_MEDIA_TYPE, active)
        if active:
            link.setdefault("properties", {})["active"] = True
        links.append(link)
    return links


# Access options for the Accessibility facet group (OPDS 2.0 §2.4).
# "general" (default) hides print-disabled content; "print_disabled" shows only that content.
_ACCESS_OPTIONS: list[tuple[str, str]] = [
    ("general",        "General"),
    ("print_disabled", "Print Disabled"),
]


def _build_access_links(
    access: Optional[str],
    href_fn: typing.Callable[[str], str],
) -> list[dict]:
    """Build the list of access facet link dicts per OPDS 2.0 §2.4.

    Two options: 'General' (default, excludes print-disabled) and 'Print Disabled'
    (includes print-disabled content beside the rest). Print-disabled is hidden by default.
    Every link carries ``REL_FACET_ACCESS``.
    """
    active = access or "general"
    links = []
    for ac_code, label in _ACCESS_OPTIONS:
        link: dict = {
            "title": label,
            "href": href_fn(ac_code),
            "type": "application/opds+json",
        }
        _set_facet_rel(link, REL_FACET_ACCESS, ac_code == active)
        if ac_code == active:
            link.setdefault("properties", {})["active"] = True
        links.append(link)
    return links


# The orders the Sort facet group offers (OPDS 2.0 §2.4): the ``sort`` value,
# the title, and OPDS's own relation for that order where it has one. Only
# what Open Library's search can sort by; it has no order by author.
_SORT_OPTIONS: list[tuple[str, str, Optional[str]]] = [
    ("trending", "Trending", REL_SORT_POPULAR),
    ("new", "Recent", REL_SORT_NEW),
    ("title", "Title", None),
]


def _build_sort_links(
    sort: Optional[str],
    href_fn: typing.Callable[[str], str],
) -> list[dict]:
    """Build the list of sort facet link dicts per OPDS 2.0 §2.4.

    Each option links to the same results in its order. The applied one is
    the order ``sort`` leads with, so a genre's ``trending,trending_score_hourly_sum``
    applies Trending. Every link carries ``REL_FACET_SORT``, and an order
    OPDS names carries its relation too (``sort/popular``, ``sort/new``).
    """
    applied = (sort or "").split(",")[0].strip()
    links = []
    for value, label, order_rel in _SORT_OPTIONS:
        active = value == applied
        rels = [REL_FACET_SORT, *([order_rel] if order_rel else [])]
        links.append({
            "title": label,
            "href": href_fn(value),
            "type": "application/opds+json",
            "rel": ["self", *rels] if active else (rels if len(rels) > 1 else rels[0]),
            **({"properties": {"active": True}} if active else {}),
        })
    return links


def offers_sort(sort: Optional[str], title: Optional[str]) -> bool:
    """Whether a search page offers the Sort group: one that is a shelf or a
    genre, which is opened in an order (``sort``), and is not the Trending
    shelf, whose order is what it is. A search for words has no ``sort`` and
    is in order of relevance, which no option would lead back to."""
    if not sort:
        return False
    return _GROUP_RELS.get(title or "") != REL_SORT_POPULAR


# ---------------------------------------------------------------------------
# Homepage carousel group helpers
# ---------------------------------------------------------------------------

_CLASSIC_BOOKS_GROUP: tuple[str, str, str] = (
    "Classic Books",
    'ddc:8* first_publish_year:[* TO 1950] publish_year:[2000 TO *] NOT public_scan_b:false -subject:"content_warning:cover"',
    "trending",
)

_STANDARD_EBOOKS_GROUP: tuple[str, str, str] = (
    "Standard Ebooks",
    'publisher:"Standard Ebooks" ebook_access:public',
    "random.hourly",
)

_KIDS_SUBJECT_FILTER: str = (
    '(subject_key:(juvenile_audience OR children\'s_fiction OR juvenile_nonfiction OR juvenile_encyclopedias OR '
    'juvenile_riddles OR juvenile_poetry OR juvenile_wit_and_humor OR juvenile_limericks OR juvenile_dictionaries OR '
    'juvenile_non-fiction) OR subject:("Juvenile literature" OR "Juvenile fiction" OR "pour la jeunesse" OR "pour enfants"))'
)


def _subject_group(
    title: str,
    subject_filter: str,
    ea: str,
    sort: str = "trending",
    extra: str = "",
    require_trending: bool = True,
) -> tuple[str, str, str]:
    """Build a subject-genre carousel group tuple.

    When *require_trending* is False, the ``trending_score_hourly_sum:[1 TO *]``
    filter is omitted — useful for non-English languages whose books rarely
    have non-zero trending scores in OL's English-biased ranking signals.
    """
    parts = [subject_filter, ea, '-subject:"content_warning:cover"']
    if require_trending:
        parts.insert(2, 'trending_score_hourly_sum:[1 TO *]')
    if extra:
        parts.append(extra)
    return (title, " ".join(parts), sort)


def _kids_group(ea: str, require_trending: bool = True) -> tuple[str, str, str]:
    """Build the Kids carousel group tuple for a given ebook_access filter."""
    trending = 'trending_score_hourly_sum:[1 TO *] ' if require_trending else ''
    return ("Kids", f'{ea} {trending}{_KIDS_SUBJECT_FILTER} -subject:"content_warning:cover"', "random.hourly")


_GROUP_DESCRIPTIONS: dict[str, str] = {
    "Standard Ebooks": (
        "Standard Ebooks is a volunteer-run project that produces free, carefully "
        "typeset public-domain ebooks formatted to a consistent standard for modern "
        "e-readers."
    ),
    "Classic Books": (
        "Beloved works from before 1950 that have been digitized and made "
        "available to the public as ebooks."
    ),
    "Kids": (
        "Stories, picture books, and non-fiction for young readers, available on "
        "Open Library."
    ),
}


# Relations a carousel's self link carries besides ``self``, keyed by the
# group's title like ``_GROUP_DESCRIPTIONS``. Only the trending carousel has
# one for now: a client finds it by relation rather than by title.
_GROUP_RELS: dict[str, str] = {
    "Trending Books": REL_SORT_POPULAR,
}


# What every search asks Solr for, work and edition alike.
_SEARCH_FIELDS = [
    "key", "title", "editions", "description", "providers", "author_name", "ia",
    "cover_i", "cover_width", "cover_height", "availability", "ebook_access",
    "author_key", "subtitle", "language", "number_of_pages_median", "id_librivox",
    "ratings_average", "ratings_count", "subject", "publish_year",
    # Dotted on purpose: a price belongs to a printing, and OL serves the
    # field for editions only.
    "editions.opds_acquisitions",
    # Undotted: beside ``editions.opds_acquisitions`` a second dotted field
    # makes ``search.json`` answer 500 (measured 2026-12-06). Only the
    # edition's is read; the work's is every printing's.
    "ia_collection",
]


class OpenLibraryDataProvider(DataProvider):
    """Data provider for Open Library records."""
    BASE_URL: str = "https://openlibrary.org"
    OPDS_BASE_URL: Optional[str] = None
    TITLE: str = "OpenLibrary.org OPDS Service"
    SEARCH_URL: str = "/opds/search{?query}"
    USER_AGENT: str = DEFAULT_USER_AGENT
    # A cache the service's processes share (``SharedCache``), or None.
    CACHE: Optional[SharedCache] = None

    @classmethod
    def bookshelf_link(cls, host="https://archive.org"):
        return Link(
            rel="http://opds-spec.org/shelf",
            href=f"{host}/services/loans/loan/?action=user_bookshelf",
            type="application/opds+json",
        )

    @classmethod
    def profile_link(cls, host="https://archive.org"):
        return Link(
            rel="profile",
            href=f"{host}/services/loans/loan/?action=user_profile",
            type="application/opds-profile+json",
        )

    @staticmethod
    def _count_for_mode(query: str, mode: str, language: Optional[str] = None) -> Optional[int]:
        """Run a lightweight ``limit=0`` search to get the total count for a mode.

        Returns ``None`` for modes that require client-side filtering (like
        ``buyable``) since Solr cannot provide an accurate count.

        When *language* is set the count is scoped with ``language:<marc>`` to
        mirror ``search`` — otherwise non-active mode counts would be global
        (all languages) while the active mode's count is language-filtered,
        letting a subset mode report a larger count than the superset.
        """
        if 'buyable' in parse_modes(mode):
            # Buyable is filtered client-side (_has_buyable_provider); Solr
            # has no field for it so we cannot produce an accurate count.
            return None

        # The mode's clause in place of the query's, as search() asks.
        internal_query, mode = _availability_query(query, mode)

        # Scope the count to the active languages, matching search().
        if language and 'language:' not in internal_query:
            clause = _language_solr_clause(language)
            if clause:
                internal_query = f"{internal_query} {clause}"

        # Count the works that have an edition the reader can have, as
        # search() asks for them under general access.
        if "edition_key:" not in query and "edition." not in internal_query:
            edition_clause = _edition_scope_clause(mode, language, None)
            if edition_clause:
                internal_query = f"{internal_query} {edition_clause}"

        r = _get(
            f"{OpenLibraryDataProvider.BASE_URL}/search.json",
            params={"q": internal_query, "limit": 0, "fields": "key"},
        )
        return r.json().get("numFound", 0)

    @staticmethod
    def fetch_facet_counts(
        query: str,
        known_mode: Optional[str] = None,
        known_total: Optional[int] = None,
        media_type: Optional[str] = None,
        language: Optional[str] = None,
    ) -> dict[str, Optional[int]]:
        """Fetch ``numberOfItems`` counts for every availability mode.

        If *known_mode* and *known_total* are provided the count request for
        that mode is skipped (we already have it from the main search).

        Modes that cannot be counted server-side (e.g. ``buyable``) will have
        a ``None`` value unless supplied via *known_mode*/*known_total*.

        Count requests run in parallel using a thread pool for speed.
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed

        # Apply media_type filter to base query before per-mode count requests.
        base_query = _apply_media_type_filter(query, media_type)

        modes = ["everything", "ebooks", "print_disabled", "open_access", "buyable"]
        counts: dict[str, Optional[int]] = {}
        to_fetch: list[str] = []
        for m in modes:
            if known_mode and m == known_mode and known_total is not None:
                counts[m] = known_total
            elif m == "buyable":
                counts[m] = None
            else:
                to_fetch.append(m)

        if to_fetch:
            with ThreadPoolExecutor(max_workers=len(to_fetch)) as pool:
                futures = {pool.submit(OpenLibraryDataProvider._count_for_mode, base_query, m, language): m for m in to_fetch}
                for future in as_completed(futures):
                    counts[futures[future]] = future.result()

        return counts

    @staticmethod
    def fetch_language_counts(
        query: str = "",
        mode: str = "everything",
        media_type: Optional[str] = None,
        access: Optional[str] = None,
    ) -> Optional[dict[str, int]]:
        """Return ``{iso_639_1: ebook_edition_count}`` for languages with ebooks.

        Hits ``https://openlibrary.org/languages.json?limit=500`` which is the
        only OL endpoint that returns per-language counts. The OL search API
        strips facet parameters, so a per-query Solr facet is not possible.

        Counts are global (not narrowed by the current query/mode/media_type/
        access context) — this is intentional: the goal is to hide languages
        that have **no ebooks in OL at all**, not to compute exact per-search
        counts. The args are accepted for forward-compatibility but ignored.

        Returns ``None`` on any failure so callers can fall back to the
        unfiltered language list rather than 500ing the page.
        """
        try:
            # ``languages.json`` is hard-capped at ~480 records server-side and
            # silently ignores ``offset``, so a single ``limit=1000`` call
            # returns every language that has at least one ebook. No
            # pagination loop needed.
            r = _get(
                f"{OpenLibraryDataProvider.BASE_URL}/languages.json",
                params={"limit": 1000},
            )
            data = r.json()
        except Exception:
            return None
        if not isinstance(data, list):
            return None
        try:
            marc_to_iso = fetch_languages_map()
        except Exception:
            return None
        iso_counts: dict[str, int] = {}
        for entry in data:
            if not isinstance(entry, dict):
                continue
            marc = entry.get("marc_code")
            ebook_count = entry.get("ebook_edition_count") or 0
            if not isinstance(marc, str) or not isinstance(ebook_count, int):
                continue
            if ebook_count <= 0:
                continue
            iso = marc_to_iso.get(marc)
            if iso:
                iso_counts[iso] = iso_counts.get(iso, 0) + ebook_count
        return iso_counts

    @staticmethod
    def build_facets(
        base_url: str,
        query: str,
        sort: Optional[str] = None,
        mode: str = "everything",
        language: Optional[str] = None,
        title: Optional[str] = None,
        total: Optional[int] = None,
        availability_counts: Optional[dict[str, int]] = None,
        media_type: Optional[str] = None,
        access: Optional[str] = None,
        language_counts: Optional[dict[str, int]] = None,
        address: Optional[dict[str, str]] = None,
    ) -> list[dict]:
        """Build OPDS 2.0 facets for availability and language filtering.

        Returns two facet groups per OPDS 2.0 §2.4:
        - **Availability** – links to ``/search`` with the appropriate mode.
        - **Language** – links to ``/search`` with the appropriate language code.

        Each active facet link is marked with ``rel: "self"`` as required by
        the specification.  Availability links point to ``/search``; for
        homepage facets use ``build_home_facets``.

        A shelf or a genre (a page opened with ``sort``) also gets a Sort
        group, last; see ``offers_sort``.

        Args:
            language: Comma-separated ISO 639-1 codes for the active selection
                (e.g. ``"en"`` or ``"en,fr"``), or ``None`` for "All
                Languages" (no filter). This value is preserved in every facet
                href so that switching availability mode keeps the current
                language selection, and vice-versa.
            title: Display title for the search results page (e.g. ``"Art"``).
                Preserved in every facet href so switching facets keeps the
                page title instead of falling back to "Search Results".
            total: Unused; kept for callers that pass it.
            availability_counts: ``{mode_value: item_count}`` per OPDS 2.0 §2.4.
            address: A browsing category's page's ``category`` and
                ``subcategory``, or a reading interest's ``interest``, in every href in place of the query and
                the title, which the search makes from them.
        """
        language = canonical_language(language)
        mode = canonical_mode(mode)
        media_type = canonical_media_type(media_type)

        def search_href(
            sort_val: Optional[str] = sort,
            mode_val: str = mode,
            lang_val: Optional[str] = language,
            mt_val: Optional[str] = media_type,
            ac_val: Optional[str] = access,
        ) -> str:
            # The query as the page was asked for, in every link: search()
            # strips any ebook_access clause from it and applies the mode's
            # own ("mode wins", but for a public domain query: see
            # _availability_query), so Everything returns everything whatever
            # the query bakes in. Rewriting it here as well made the Access
            # links vary two parameters, query and mode, where every other
            # group varies one, and a client reading a group as the one
            # parameter its links set could not read Access at all.
            params: dict[str, str] = dict(address) if address else {"query": query}
            if sort_val:
                params["sort"] = sort_val
            if mode_val and mode_val != "everything":
                params["mode"] = mode_val
            if lang_val:
                params["language"] = lang_val
            if mt_val:
                params["media_type"] = mt_val
            if ac_val and ac_val != "general":
                params["access"] = ac_val
            if title and not address:
                params["title"] = title
            return f"{base_url}/search?{urlencode(params)}"

        sort_groups = [
            {
                "metadata": {"title": "Sort"},
                "links": _build_sort_links(sort, lambda sv: search_href(sort_val=sv)),
            },
        ] if offers_sort(sort, title) else []

        return [
            {
                "metadata": {"title": "Access"},
                "links": _build_availability_links(
                    mode=mode,
                    href_fn=lambda val: search_href(mode_val=val),
                    counts=availability_counts,
                    # Public domain books alone: none is lent or sold.
                    exclude=set(_NOT_PUBLIC_DOMAIN_MODES) if public_domain_only(query) else None,
                ),
            },
            {
                "metadata": {"title": "Language"},
                "links": _build_language_links(
                    language=language,
                    href_fn=lambda lang: search_href(lang_val=lang),
                    counts=language_counts,
                ),
            },
            {
                "metadata": {"title": "Format"},
                "links": _build_media_type_links(
                    media_type=media_type,
                    href_fn=lambda mt: search_href(mt_val=mt),
                ),
            },
            {
                "metadata": {"title": "Accessibility"},
                "links": _build_access_links(
                    access=access,
                    href_fn=lambda ac: search_href(ac_val=ac),
                ),
            },
            *sort_groups,
        ]

    @staticmethod
    def build_home_facets(
        base_url: str,
        mode: str = "everything",
        language: Optional[str] = None,
        media_type: Optional[str] = None,
        access: Optional[str] = None,
        language_counts: Optional[dict[str, int]] = None,
    ) -> list[dict]:
        """Build Availability, Language, and Format facet groups for the OPDS homepage.

        Uses the same canonical labels as ``build_facets``.
        Links point to ``<base_url>/?mode=<value>`` / ``<base_url>/?language=<code>``.
        Each active facet link is marked with ``rel: "self"`` per OPDS 2.0 §2.4.

        Args:
            base_url: Base URL of the OPDS service (no trailing slash).
            mode: Currently active availability mode.
            language: Comma-separated ISO 639-1 codes (e.g. ``"en"`` or
                ``"en,fr"``), or ``None`` for "All Languages" (no filter).
            media_type: Active media type (e.g. ``"ebook"`` or ``"audiobook"``),
                or ``None`` for all media types.
        """
        language = canonical_language(language)
        mode = canonical_mode(mode)
        media_type = canonical_media_type(media_type)

        def home_href(val: str) -> str:
            params: dict[str, str] = {}
            if val != "everything":
                params["mode"] = val
            if language:
                params["language"] = language
            if media_type:
                params["media_type"] = media_type
            if access and access != "general":
                params["access"] = access
            return f"{base_url}/?{urlencode(params)}" if params else f"{base_url}/"

        def lang_href(lang: Optional[str]) -> str:
            params: dict[str, str] = {}
            if mode != "everything":
                params["mode"] = mode
            if lang:
                params["language"] = lang
            if media_type:
                params["media_type"] = media_type
            if access and access != "general":
                params["access"] = access
            return f"{base_url}/?{urlencode(params)}" if params else f"{base_url}/"

        def mt_href(mt: Optional[str]) -> str:
            params: dict[str, str] = {}
            if mode != "everything":
                params["mode"] = mode
            if language:
                params["language"] = language
            if mt:
                params["media_type"] = mt
            if access and access != "general":
                params["access"] = access
            return f"{base_url}/?{urlencode(params)}" if params else f"{base_url}/"

        def ac_href(ac: str) -> str:
            params: dict[str, str] = {}
            if mode != "everything":
                params["mode"] = mode
            if language:
                params["language"] = language
            if media_type:
                params["media_type"] = media_type
            if ac != "general":
                params["access"] = ac
            return f"{base_url}/?{urlencode(params)}" if params else f"{base_url}/"

        return [
            {
                "metadata": {"title": "Access"},
                "links": _build_availability_links(
                    mode=mode,
                    href_fn=home_href,
                    exclude={"buyable"},
                ),
            },
            {
                "metadata": {"title": "Language"},
                "links": _build_language_links(
                    language=language,
                    href_fn=lang_href,
                    counts=language_counts,
                ),
            },
            {
                "metadata": {"title": "Format"},
                "links": _build_media_type_links(
                    media_type=media_type,
                    href_fn=mt_href,
                ),
            },
            {
                "metadata": {"title": "Accessibility"},
                "links": _build_access_links(
                    access=access,
                    href_fn=ac_href,
                ),
            },
        ]

    @staticmethod
    def build_author_facets(
        base_url: str,
        olid: str,
        mode: str = "everything",
        language: Optional[str] = None,
        media_type: Optional[str] = None,
        page: int = 1,
        limit: int = 25,
        access: Optional[str] = None,
        sort: Optional[str] = None,
        path: Optional[str] = None,
    ) -> list[dict]:
        """Build Availability, Language, and Format facet groups for an author catalog page.

        Links point to ``<base_url><path>?mode=<value>&...``, preserving the
        current page, limit, language, media_type and sort selections when
        switching between facets. *path* is the feed's path under
        *base_url*, ``/authors/<olid>`` unless given (a service that lists an
        author's books at ``/authors/<olid>/books`` passes that).
        """
        language = canonical_language(language)
        mode = canonical_mode(mode)
        media_type = canonical_media_type(media_type)
        if path is None:
            path = f"/authors/{olid}"

        def author_href(
            mode_val: str = mode,
            lang_val: Optional[str] = language,
            mt_val: Optional[str] = media_type,
            ac_val: Optional[str] = access,
        ) -> str:
            params: dict[str, str] = {}
            if page > 1:
                params["page"] = str(page)
            if limit != 25:
                params["limit"] = str(limit)
            if mode_val != "everything":
                params["mode"] = mode_val
            if lang_val:
                params["language"] = lang_val
            if mt_val:
                params["media_type"] = mt_val
            if ac_val and ac_val != "general":
                params["access"] = ac_val
            if sort:
                params["sort"] = sort
            return f"{base_url}{path}?{urlencode(params)}" if params else f"{base_url}{path}"

        return [
            {
                "metadata": {"title": "Access"},
                "links": _build_availability_links(
                    mode=mode,
                    href_fn=lambda val: author_href(mode_val=val),
                    exclude={"buyable"},
                ),
            },
            {
                "metadata": {"title": "Language"},
                "links": _build_language_links(
                    language=language,
                    href_fn=lambda lang: author_href(lang_val=lang),
                ),
            },
            {
                "metadata": {"title": "Format"},
                "links": _build_media_type_links(
                    media_type=media_type,
                    href_fn=lambda mt: author_href(mt_val=mt),
                ),
            },
            {
                "metadata": {"title": "Accessibility"},
                "links": _build_access_links(
                    access=access,
                    href_fn=lambda ac: author_href(ac_val=ac),
                ),
            },
        ]

    # -- Homepage group definitions & pagination ---------------------------

    GROUPS_PER_PAGE: int = 3

    OPDS_MEDIA_TYPE: str = "application/opds+json"

    # The genres, in the order the front page lists them: the design's
    # seventeen browsing categories (``browsing.py``). Each searches its source
    # clauses, offers its subcategories on its page, and says which of the
    # client's icons it is drawn with (``icon``, on its navigation link).
    # ``code`` is the category's own name, a work's genre subject's
    # ``code``, and is said on the navigation link too, so a client names a
    # category by it rather than by its picture.
    FEATURED_SUBJECTS: list[dict] = BROWSE_CATEGORIES

    # What a client asks a new reader to pick: the design's 26 reading
    # interests, each a category or one of its subcategories.
    READING_INTERESTS: list[dict] = READING_INTERESTS

    @staticmethod
    def _home_groups_config(
        mode: str = "everything",
        language: Optional[str] = None,
        language_counts: Optional[dict[str, int]] = None,
    ) -> list[tuple[str, str, str]]:
        """Return the full list of homepage group definitions.

        Each entry is ``(title, solr_query, sort)``.  The *mode* parameter
        controls the ``ebook_access`` filter baked into each query.

        Language handling:
        - ``_STANDARD_EBOOKS_GROUP`` is omitted under a mode that admits no
          public domain book (Borrow, Buy).
        - ``_STANDARD_EBOOKS_GROUP`` is omitted for non-English languages —
          Standard Ebooks only publishes English public-domain books.
        - The ``trending_score_hourly_sum:[1 TO *]`` and ``readinglog_count``
          filters are dropped for non-English languages because OL's trending
          and reading-log signals are heavily English-biased; keeping them
          would cause most genre groups to return 0 results.
        - A list of languages counts as English when English is in it: with
          ``en`` in the OR clause the English corpus fills every group, and
          without it the pool is still a minority-language one.
        """
        is_english_or_all = _is_english_or_all(language)
        include_standard_ebooks = is_english_or_all
        # Non-English: drop trending_score / readinglog gates so groups have content.
        require_trending = is_english_or_all
        trending_filter = 'trending_score_hourly_sum:[1 TO *] ' if require_trending else ''
        readinglog_filter = ' readinglog_count:[4 TO *]' if require_trending else ''
        # Non-English: drop English-biased year windows so Romance / Textbooks
        # don't silently empty out. The corresponding pre-1930 translations
        # and older textbooks dominate the non-English ebook corpus on OL.
        romance_subject = "subject:romance" + (" first_publish_year:[1930 TO *]" if require_trending else "")
        textbooks_subject = "subject_key:textbooks" + (" publish_year:[1990 TO *]" if require_trending else "")

        if mode == "open_access":
            # Public-domain-friendly groups ordered by reliability.
            # Romance, Thrillers, and Textbooks are excluded because post-1928
            # books in those genres are mostly still under copyright.
            # Trending drops readinglog_count so older public-domain classics
            # (which accumulate fewer logs) still surface.
            oa = "ebook_access:public"
            groups: list[tuple[str, str, str]] = [
                _CLASSIC_BOOKS_GROUP,
            ]
            if include_standard_ebooks:
                groups.append(_STANDARD_EBOOKS_GROUP)
            groups += [
                ("Trending Books", f'{trending_filter}-subject:"content_warning:cover" {oa}'.strip(), "trending"),
                _kids_group(oa, require_trending=require_trending),
                _subject_group("Science", "subject_key:science", oa, require_trending=require_trending),
                _subject_group("History", "subject_key:history", oa, require_trending=require_trending),
                _subject_group("Philosophy", "subject_key:philosophy", oa, require_trending=require_trending),
            ]
            return groups

        if mode == "print_disabled":
            # Print-disabled groups ordered by density of printdisabled books.
            # Standard Ebooks is excluded (ebook_access:public, filtered out by post-filter).
            # Trending drops readinglog_count because print-disabled titles
            # accumulate fewer reading logs than borrowable books.
            pd = "ebook_access:printdisabled"
            return [
                _CLASSIC_BOOKS_GROUP,
                _kids_group(pd, require_trending=require_trending),
                ("Textbooks", f'{textbooks_subject} {pd}', "trending"),
                ("Trending Books", f'{trending_filter}-subject:"content_warning:cover" {pd}'.strip(), "trending"),
                _subject_group("Romance", romance_subject, pd, sort="trending,trending_score_hourly_sum", require_trending=require_trending),
                _subject_group("Thrillers", "subject:thrillers", pd, sort="trending,trending_score_hourly_sum", require_trending=require_trending),
                _subject_group("Science", "subject_key:science", pd, require_trending=require_trending),
            ]

        ea = "ebook_access:[borrowable TO *]"
        groups = [
            ("Trending Books", f'{trending_filter}-subject:"content_warning:cover" {ea}{readinglog_filter}'.strip(), "trending"),
            _CLASSIC_BOOKS_GROUP,
            _subject_group("Romance", romance_subject, ea, sort="trending,trending_score_hourly_sum", require_trending=require_trending),
            _kids_group(ea, require_trending=require_trending),
            _subject_group("Thrillers", "subject:thrillers", ea, sort="trending,trending_score_hourly_sum", require_trending=require_trending),
            ("Textbooks", f'{textbooks_subject} {ea}', "trending"),
        ]
        # Not under Borrow or Buy alone: its books are public domain books
        # (public_domain_only), and those modes admit none.
        if include_standard_ebooks and _public_domain_mode(mode) is not None:
            groups.append(_STANDARD_EBOOKS_GROUP)
        return groups

    @staticmethod
    def _home_page_href(
        base: str, mode: str, language: Optional[str], page: int,
        media_type: Optional[str] = None,
        access: Optional[str] = None,
    ) -> str:
        """Build a homepage href with pagination."""
        params: dict[str, str] = {}
        if mode != "everything":
            params["mode"] = mode
        if language:
            params["language"] = language
        if media_type:
            params["media_type"] = media_type
        if access and access != "general":
            params["access"] = access
        if page > 1:
            params["page"] = str(page)
        return f"{base}/?{urlencode(params)}" if params else f"{base}/"

    @classmethod
    def build_home_feed(
        cls,
        base: str,
        mode: str = "everything",
        language: Optional[str] = None,
        page: int = 1,
        featured_subjects: Optional[list[dict[str, str]]] = None,
        media_type: Optional[str] = None,
        access: Optional[str] = None,
        language_counts: Optional[dict[str, int]] = None,
        limit: int = 0,
    ) -> dict:
        """Build a complete OPDS 2.0 homepage catalog dict.

        Fetches the current page's batch of groups from Open Library,
        builds navigation (page 1 only), facets (page 1 only), and
        pagination links (``next`` / ``previous``).

        Args:
            base: OPDS base URL (no trailing slash).
            mode: Availability filter (``everything``, ``ebooks``,
                ``open_access``, ``buyable``).
            language: Comma-separated ISO 639-1 codes, the preferred one
                first, or ``None`` for all.
            page: 1-based page number for group pagination.
            featured_subjects: Override the default ``FEATURED_SUBJECTS``
                list.  Each entry needs ``presentable_name`` and either
                ``key`` or ``query``.
            media_type: Media type filter (``"ebook"``, ``"audiobook"``,
                or ``None`` for all).

        Returns:
            A dict ready to be serialised as JSON (via ``Catalog.model_dump``).
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed

        language = canonical_language(language)
        mode = canonical_mode(mode)
        media_type = canonical_media_type(media_type)
        subjects = featured_subjects if featured_subjects is not None else cls.FEATURED_SUBJECTS
        media = cls.OPDS_MEDIA_TYPE
        search_url = cls.SEARCH_URL
        all_groups = cls._home_groups_config(mode, language, language_counts=language_counts)

        # Fetch every configured group, then paginate only the non-empty ones.
        # Pagination must come *after* the empty-group filter: slicing first and
        # dropping empties afterwards (the old order) let a page whose slice
        # happened to contain empty carousels render with fewer than
        # GROUPS_PER_PAGE groups — minority-language homepages routinely
        # collapsed to just "Trending Books" this way.
        per_page = cls.GROUPS_PER_PAGE

        # Fetch groups in parallel.
        # Non-English: drop the cover requirement and widen the Solr pool so
        # carousels still fill. International books often lack ``cover_i``
        # metadata, and a smaller intersection with ``language:<MARC>`` would
        # otherwise empty most subject groups. Empty carousels are dropped
        # entirely by the publications-check below, so a placeholder cover
        # is a better UX than a missing carousel.
        is_english_or_all = _is_english_or_all(language)
        # Caller-provided limit (> 0) overrides the language-default cap; lets
        # a client tune per-carousel size via ``?limit=N`` on the home route.
        default_limit = 25 if is_english_or_all else 50
        group_limit = limit if limit > 0 else default_limit
        group_require_cover = is_english_or_all

        def fetch_one(title: str, query: str, sort: str) -> Optional[Catalog]:
            try:
                resp = cls.search(
                    query=query, sort=sort, limit=group_limit,
                    language=language, facets={"mode": mode}, title=title,
                    media_type=media_type, access=access,
                    require_cover=group_require_cover,
                )
                desc = _GROUP_DESCRIPTIONS.get(title)
                group = Catalog.create(metadata=Metadata(title=title, description=desc), response=resp)
            except Exception:
                return None
            # Outside the try: a slip here is a bug to surface, not a fetch
            # failure to drop the carousel for.
            rel = _GROUP_RELS.get(title)
            if rel:
                for link in group.links:
                    if link.rel == "self":
                        link.rel = ["self", rel]
            return group

        non_empty: list[Catalog] = []
        if all_groups:
            with ThreadPoolExecutor(max_workers=len(all_groups)) as pool:
                futures = {
                    pool.submit(fetch_one, t, q, s): i
                    for i, (t, q, s) in enumerate(all_groups)
                }
                results: list[Optional[Catalog]] = [None] * len(all_groups)
                for future in as_completed(futures):
                    results[futures[future]] = future.result()

            non_empty = [
                g for g in results
                if g is not None and g.publications
            ]

        # Paginate the surviving (non-empty) groups.
        start = (page - 1) * per_page
        loaded_groups = non_empty[start : start + per_page]
        has_next = start + per_page < len(non_empty)

        # Navigation — only on page 1 when groups loaded
        navigation: list[Navigation] = []
        if page == 1 and loaded_groups:
            for subject in subjects:
                navigation.append(genre_navigation(search_url, subject, mode, language, media_type))
            # The reading interests lead the page's groups, as a group of
            # navigation: what a client asks a new reader to pick.
            loaded_groups = [
                Catalog(
                    metadata=Metadata(title="Reading interests"),
                    navigation=[
                        interest_navigation(search_url, interest, mode, language, media_type)
                        for interest in cls.READING_INTERESTS
                    ],
                ),
                *loaded_groups,
            ]

        # Links
        links = [
            Link(rel="self", href=cls._home_page_href(base, mode, language, page, media_type, access), type=media),
            Link(rel="start", href=f"{base}/", type=media),
            Link(rel="search", href=f"{base}/search{{?query,language,mode,media_type,limit}}", type=media, templated=True),
            Link(rel=REL_GENRE_AUTHORS, href=f"{base}/genres/authors{{?genre,language}}", type=media, templated=True),
            Link(rel=REL_AUTHORS_BOOKS, href=f"{base}/authors/books{{?author,language,limit,title}}", type=media, templated=True),
            cls.bookshelf_link(),
            cls.profile_link(),
        ]
        if has_next:
            links.append(Link(rel="next", href=cls._home_page_href(base, mode, language, page + 1, media_type, access), type=media))
        if page > 1:
            links.append(Link(rel="previous", href=cls._home_page_href(base, mode, language, page - 1, media_type, access), type=media))

        catalog = Catalog(
            metadata=Metadata(title="Open Library"),
            publications=[],
            navigation=navigation,
            groups=loaded_groups,
            facets=cls.build_home_facets(base, mode, language, media_type, access=access, language_counts=language_counts),
            links=links,
        )
        return catalog.model_dump()

    @typing.override
    @staticmethod
    def fetch_work(work_olid: str, language: Optional[str] = None) -> Optional[OpenLibraryDataRecord]:
        """The work record itself, unfiltered: ``search()`` keeps only records
        whose surfaced edition has an offer, and a work whose best edition in
        the reader's first language has none may still list one in another."""
        language = canonical_language(language)
        languages = parse_languages(language)
        r = _get(
            f"{OpenLibraryDataProvider.BASE_URL}/search.json",
            params={
                "q": f"key:/works/{work_olid}",
                "editions": "true",
                "limit": 1,
                "fields": ",".join(_SEARCH_FIELDS),
                **({"lang": languages[0]} if languages else {}),
            },
        )
        docs = r.json().get("docs", [])
        if not docs:
            return None
        doc = dict(docs[0])
        if "editions" in doc and isinstance(doc["editions"], dict):
            doc["editions"] = OpenLibraryDataRecord.EditionsResultSet.model_validate(doc["editions"])
        record = OpenLibraryDataRecord.model_validate(doc)
        record.request_language = language
        _resolve_latin_author_names([record])
        return record

    @staticmethod
    def work(
        work_olid: str,
        language: Optional[str] = None,
        access: Optional[str] = None,
        edition: Optional[str] = None,
        media_type: Optional[str] = None,
    ) -> Optional[Publication]:
        """The work as an OPDS publication listing its editions for a reader
        of *language*, or None when there is no such work or nothing to list.

        With *edition* (``OL…M``) that printing leads, ahead of any that
        ranks better: a link names the edition it showed, and following it
        again shows the same one. An edition the work does not have, or that
        offers nothing, is ignored and the best leads. With *media_type*
        ``audiobook`` only its recordings are listed."""
        from concurrent.futures import ThreadPoolExecutor

        media_type = canonical_media_type(media_type)
        # Both need only the OLID, so they go out together: the work's own
        # record and its editions were two round trips one after the other.
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending_record = pool.submit(OpenLibraryDataProvider.fetch_work, work_olid, language)
            pending_editions = pool.submit(editions_of_work, work_olid, language, access, media_type)
            record = pending_record.result()
            if record is None:
                return None
            editions = pending_editions.result()
        lead = pinned_edition(work_olid, edition, editions) if edition else None
        if lead is not None:
            editions = [lead, *(e for e in editions if e.key != lead.key)]
        if not editions:
            return None
        return record.to_work_publication(
            editions, canonical_language(language), pinned=lead is not None, media_type=media_type,
        )

    @staticmethod
    def work_editions(
        work_olid: str,
        language: Optional[str] = None,
        access: Optional[str] = None,
        media_type: Optional[str] = None,
    ) -> list[Publication]:
        """Every edition of the work a reader can have, best first: the
        publications of the feed a work links as ``REL_EDITIONS``
        (``work_editions``)."""
        return work_editions(work_olid, language, access, media_type)

    @staticmethod
    def search(
        query: str,
        limit: int = 50,
        offset: int = 0,
        sort: Optional[str] = None,
        facets: Optional[dict[str, str]] = None,
        language: Optional[str] = None,
        title: Optional[str] = None,
        require_cover: bool = True,
        media_type: Optional[str] = None,
        access: Optional[str] = None,
        prefer_provider: Optional[str] = None,
    ) -> DataProvider.SearchResponse:
        """
        Search Open Library.

        Args:
            query: The search query string.
            limit: Maximum number of results to return.
            offset: Number of results to skip.
            sort: Sort order for results.
            facets: Optional facets to apply. Supported facets:
                - 'mode':
                    * 'everything' (default): return all matching results
                      with no ebook filter.
                    * 'ebooks': filter to records with any ebook access
                      (``ebook_access:[printdisabled TO *]``), then hide
                      records without acquisition options.
                    * 'open_access': filter to open-access/public ebooks
                      (``ebook_access:public``), then hide records without
                      acquisition options.
                    * 'buyable': filter to records with any ebook access,
                      public included, then hide records without
                      acquisition options and keep only those whose edition
                      is for sale at a price (``_has_buyable_provider``).
            language: Comma-separated ISO 639-1 codes, the preferred one
                first (e.g. ``"en"`` or ``"en,fr"``), or ``None`` to return
                results in all languages without any language filter.  When
                set, works in any of the languages are kept, OL is asked to
                surface editions in the first and, for ``edition_key:``
                queries, the preferred edition is resolved via the work's
                editions endpoint.
            prefer_provider: A provider's name as Open Library spells it
                (``standard_ebooks``): each card lists that provider's
                printing of its work first, where it has one, and leads with
                it. The search itself is not narrowed; ask for the
                provider's books in *query* (``ebook_provider:…``).
        """
        language = canonical_language(language)
        languages = parse_languages(language)
        primary_language = languages[0] if languages else None
        media_type = canonical_media_type(media_type)
        prefer_provider = canonical_provider(prefer_provider)

        fields = _SEARCH_FIELDS

        internal_query = query
        # ``mode`` may be a list: a record is kept if it belongs under any of
        # the listed modes.
        mode = canonical_mode(facets.get('mode') if facets else None)
        # The mode's ebook_access clause in place of the query's (shared with
        # _count_for_mode so results and facet counts stay in lockstep); a
        # public domain query is searched in open_access.
        internal_query, mode = _availability_query(internal_query, mode)
        modes = parse_modes(mode)

        # Apply media_type filter (audiobook/ebook) on top of the mode filter.
        internal_query = _apply_media_type_filter(internal_query, media_type)

        # When a language filter is active, add language:<MARC> (or an OR of
        # them) to the Solr query so non-matching works are excluded (the
        # `lang` param only influences edition preference / ranking, it does
        # not filter).
        if language and 'language:' not in internal_query:
            clause = _language_solr_clause(language)
            if clause:
                internal_query = f"{internal_query} {clause}"

        # Ask for an edition the reader can have, so that a work whose first
        # edition is print-disabled is not dropped by the access filter below.
        # Not for an edition lookup, which serves the edition it names.
        if "edition_key:" not in query and "edition." not in internal_query:
            edition_clause = _edition_scope_clause(mode, language, access)
            if edition_clause:
                internal_query = f"{internal_query} {edition_clause}"

        params = {
            "editions": "true",
            "q": internal_query,
            "page": (offset // limit) + 1 if limit else 1,
            "limit": limit,
            **({'sort': sort} if sort else {}),
            "fields": ",".join(fields),
            # Also pass lang to prefer editions in the reader's first language.
            **({'lang': primary_language} if primary_language else {}),
        }
        r = _get(f"{OpenLibraryDataProvider.BASE_URL}/search.json", params=params)
        data = r.json()
        docs = data.get("docs", [])
        records = []
        for doc in docs:
            # Unpack editions field if present
            if "editions" in doc and isinstance(doc["editions"], dict):
                doc = dict(doc)
                doc["editions"] = OpenLibraryDataRecord.EditionsResultSet.model_validate(doc["editions"])
            record = OpenLibraryDataRecord.model_validate(doc)
            record.request_language = language
            record.request_media_type = media_type
            record.request_provider = prefer_provider
            record.request_position = len(records)
            records.append(record)

        total = data.get("numFound", 0)

        # Ensure the displayed edition matches the selected language.
        # - Multiple editions: reorder so language-matching ones come first.
        # - Single mismatched edition: resolve the preferred edition from OL.
        # This also handles edition_key: queries where OL ignores the lang param.
        if primary_language:
            records = _align_editions_to_language(
                records, primary_language,
                resolve_mismatched="edition_key:" in query,
            )

        # Always filter out records with no usable OPDS links.
        # When require_cover is True (homepage groups, navigation), also
        # filter out records without a cover image or description to avoid
        # broken "Cover Unavailable" cards.  Search results keep these so
        # users can find all available books.
        if require_cover:
            records = [r for r in records if _has_acquisition_options(r) and _has_cover(r)]
        else:
            records = [r for r in records if _has_acquisition_options(r)]

        # When the user explicitly filters by ebook media type, exclude audiobook
        # records (works whose primary content is a LibriVox audio recording).
        # LibriVox works have ebook_access:public so they survive mode filters,
        # but they belong in the audiobook facet, not the ebook facet.
        if media_type == "ebook":  # canonical: "ebook" alone, not with audiobook
            records = [r for r in records if not r.id_librivox]

        # Access filter: control print-disabled visibility.
        # "general" (default) hides print-disabled books; "print_disabled"
        # keeps them beside every other book, for a reader entitled to them.
        if access != "print_disabled":
            records = [r for r in records
                       if _get_edition_ebook_access(r) != "printdisabled"
                       and r.ebook_access != "printdisabled"]

        # Strict post-filter: enforce each listed mode's boundary after all
        # edition resolution (see _passes_mode), keeping a record that belongs
        # under any of them. Open-access books must never appear under
        # borrow-only filters, and 'buyable' is only testable here.
        if modes:
            records = [r for r in records if any(_passes_mode(r, m) for m in modes)]
            put_available_first(records)

        # Set total for buyable after ALL filters — client-side filtering means Solr
        # cannot produce an accurate count; use the final post-filter record count.
        if 'buyable' in modes:
            total = len(records)

        _resolve_latin_author_names(records)

        # A card lists what its work's page lists. Not for an edition lookup
        # (``/books/OL…M``), which serves the edition and no alternates of it.
        if "edition_key:" not in query:
            list_editions(records, language, access, media_type, prefer_provider)

        response_kwargs = {
            "provider": OpenLibraryDataProvider,
            "records": records,
            "total": total,
            "query": query,
            "limit": limit,
            "offset": offset,
            "sort": sort,
        }
        # Some pyopds2 versions include title in SearchResponse, some do not.
        if title is not None and "title" in getattr(DataProvider.SearchResponse, "__dataclass_fields__", {}):
            response_kwargs["title"] = title

        resp = DataProvider.SearchResponse(**response_kwargs)
        # Whether the records were put in the order of their loans' states,
        # for ``apply_loan_states`` to put them so again.
        resp.available_first = bool(modes)

        # Backward-compatible fallback for pyopds2 versions that lack title.
        if title is not None and "title" not in getattr(DataProvider.SearchResponse, "__dataclass_fields__", {}):
            resp.title = title
        # The pagination links carry every parameter the search was made with,
        # with the same omit-when-default rules as the facet hrefs so the two
        # agree: pyopds2's own params know only query, limit, page and sort,
        # and following ``next`` used to drop the language, the mode, the
        # media type and the access filter. ``params`` is a
        # functools.cached_property; setting it on the instance before first
        # access caches our version.
        base_params = {
            **({"query": query} if query else {}),
            **({"limit": str(limit)} if limit else {}),
            **({"sort": sort} if sort else {}),
        }
        if resp.page > 1:
            base_params["page"] = str(resp.page)
        if mode and mode != "everything":
            base_params["mode"] = mode
        if language:
            base_params["language"] = language
        if media_type:
            base_params["media_type"] = media_type
        if access and access != "general":
            base_params["access"] = access
        if title:
            base_params["title"] = title
        if prefer_provider:
            base_params["prefer_provider"] = prefer_provider
        resp.params = base_params
        return resp
