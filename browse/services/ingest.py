"""Single source of truth for turning parsed paper metadata + artifacts into
a durable DB row (and its citation graph).

Both the GitHub Pages webhook (via ``scraper.upsert_paper``) and the REST
API ``/api/v1/papers`` handler flow through ``ingest_one()`` for every paper
they submit. Upstream callers materialize bytes/text themselves — where
those bytes came from (a live HTTP fetch, an inline request body, or a
GitHub raw URL) is not this module's concern.

A source-only entry of the REST API does not go through ``ingest_one()``. It
submits no paper: it attaches a TeX source to a version that is already
published. Its handler calls ``find_published_version()``, which only reads,
and ``attach_source_to_version()``, which writes ``paper_sources`` and no
other table.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import urllib.parse
import urllib.request

from browse.services.id_registry import get_id_for_repo, get_or_assign_id

log = logging.getLogger(__name__)

# URL schemes that fetch_bytes downloads from.
FETCH_SCHEMES = ("http", "https")

# Largest value of an SQLite INTEGER, a 64-bit signed integer.
SQLITE_MAX_INTEGER = 2 ** 63 - 1


def _build_http_opener() -> urllib.request.OpenerDirector:
    """Return an opener that handles ``http`` and ``https`` and nothing else.

    ``urllib.request.build_opener`` always adds the ``file:``, ``ftp:`` and
    ``data:`` handlers, so the handlers are added to a bare
    ``OpenerDirector`` instead. Without a handler for another scheme, a
    redirect to one ends in an ``HTTPError``. ``HTTPErrorProcessor`` and
    ``HTTPDefaultErrorHandler`` make a 4xx or 5xx response raise, so that an
    error page is not returned as the body.
    """
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.HTTPHandler,
        urllib.request.HTTPSHandler,
        urllib.request.HTTPRedirectHandler,
        urllib.request.HTTPDefaultErrorHandler,
        urllib.request.HTTPErrorProcessor,
    ):
        opener.add_handler(handler())
    return opener


_HTTP_OPENER = _build_http_opener()


def fetch_bytes(
    url: str, timeout: int = 30, max_bytes: int | None = None
) -> bytes | None:
    """Download *url* into memory. Returns ``None`` on any error.

    Only ``http`` and ``https`` URLs are fetched: the URL can come from a
    submitter, and urllib's default opener would also read local files
    (``file:``), ``ftp:`` and ``data:`` URLs. With *max_bytes* set, at most
    ``max_bytes + 1`` bytes are read and a larger body gives ``None``.
    A body that ends before its announced length gives ``None`` as well.
    """
    try:
        scheme = urllib.parse.urlsplit(url).scheme.lower()
        if scheme not in FETCH_SCHEMES:
            raise ValueError(f"URL scheme {scheme!r} is not http or https")
        req = urllib.request.Request(url, headers={"User-Agent": "ParallelArxiv/1.0"})
        with _HTTP_OPENER.open(req, timeout=timeout) as resp:
            if max_bytes is None:
                return resp.read()
            data = resp.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise ValueError(f"body is larger than {max_bytes} bytes")
            # read(n) returns a body that ended before its Content-Length
            # without complaint; a further read() raises IncompleteRead for
            # one, and returns nothing for a complete body.
            resp.read()
        return data
    except Exception as exc:
        log.warning("fetch_bytes failed for %s: %s", url, exc)
        return None


def _compute_content_hash(
    *,
    title: str,
    authors: str,
    date: str,
    abstract: str,
    primary_category: str,
    secondary_categories: list[str],
) -> str:
    """SHA-256 of the fields that drive version bumps (same shape as the
    legacy ``scraper.compute_content_hash`` so existing rows stay stable)."""
    payload = json.dumps({
        "title": title,
        "author": authors,
        "date": date,
        "abstract": abstract,
        "primary_category": primary_category,
        "secondary_categories": sorted(secondary_categories),
    }, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


SOURCE_CONTENT_TYPES = {
    "tex": "text/plain; charset=utf-8",
    "tar.gz": "application/gzip",
}
"""Accepted source formats and the content type each is stored and served with."""

_GZIP_MAGIC = b"\x1f\x8b"


def classify_source(data: bytes) -> tuple[str, str]:
    """Tell which source format *data* is, from its content alone.

    Returns ``(format, "")`` for an accepted source and ``("", reason)``
    otherwise. Bytes that start with the gzip magic number are a ``'tar.gz'``
    archive; the archive is not opened. Anything else has to be a single TeX
    file, which means UTF-8 text without a NUL byte (``'tex'``).
    """
    if not data:
        return "", "empty source"
    if data[:2] == _GZIP_MAGIC:
        return "tar.gz", ""
    if b"\x00" in data:
        return "", "source is neither UTF-8 text nor a gzip archive"
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return "", "source is neither UTF-8 text nor a gzip archive"
    return "tex", ""


def _store_object(
    data: bytes,
    filename: str,
    content_type: str,
    local_dir: str | None = None,
    gcs_bucket: str | None = None,
) -> str:
    """Persist bytes as *filename* to local disk and/or GCS. Returns the GCS
    URL, or the local path when only a local dir is configured, or an empty
    string if nothing was stored."""
    if not data:
        return ""

    # Local dir is best-effort: Cloud Run containers don't have /rds mounted,
    # so treat any write error as "skip local storage, use GCS". This matches
    # the guard that used to live in webhook.py before the ingest refactor.
    if local_dir:
        try:
            os.makedirs(local_dir, exist_ok=True)
            with open(os.path.join(local_dir, filename), "wb") as f:
                f.write(data)
        except OSError as exc:
            log.info("skipping local storage of %s at %s: %s", filename, local_dir, exc)
            local_dir = None

    if gcs_bucket:
        try:
            from google.cloud import storage
            client = storage.Client()
            bucket = client.bucket(gcs_bucket)
            blob = bucket.blob(filename)
            blob.upload_from_string(data, content_type=content_type)
            return f"https://storage.googleapis.com/{gcs_bucket}/{filename}"
        except Exception as exc:
            log.error("GCS upload of %s failed: %s", filename, exc)
            return ""

    if local_dir:
        return os.path.join(local_dir, filename)
    return ""


class PdfStorageError(Exception):
    """The PDF of a new paper version could not be stored in a configured
    destination. Raised by :func:`ingest_one` before it writes anything for
    the version; only the PX ID assigned to the paper is kept."""


def _store_pdf(
    pdf_data: bytes,
    px_id: str,
    version: int,
    local_dir: str | None = None,
    gcs_bucket: str | None = None,
) -> str:
    """Persist PDF bytes to local disk and/or GCS. Returns a public URL, or
    an empty string if neither destination is configured or nothing could be
    stored."""
    return _store_object(
        pdf_data, f"{px_id}v{version}.pdf", "application/pdf",
        local_dir=local_dir, gcs_bucket=gcs_bucket,
    )


def _store_source(
    src_data: bytes,
    src_format: str,
    px_id: str,
    version: int,
    local_dir: str | None = None,
    gcs_bucket: str | None = None,
) -> str:
    """Persist source bytes next to the PDF of the same version, as
    ``<px_id>v<N>.tex`` or ``<px_id>v<N>.tar.gz``. Same return value as
    :func:`_store_pdf`."""
    return _store_object(
        src_data, f"{px_id}v{version}.{src_format}",
        SOURCE_CONTENT_TYPES[src_format],
        local_dir=local_dir, gcs_bucket=gcs_bucket,
    )


_GCS_HTTPS_PREFIXES = (
    "https://storage.googleapis.com/",
    "http://storage.googleapis.com/",
    "https://storage.cloud.google.com/",
)


def fetch_stored_bytes(object_url: str) -> bytes:
    """Fetch the bytes behind a stored ``papers.pdf_url`` or
    ``paper_sources.object_url``.

    Objects are read through the authenticated ``google-cloud-storage`` client
    rather than the public ``storage.googleapis.com`` URL that
    :func:`_store_object` records. Anonymous reads of these buckets stopped
    working on 2026-07-11 when org-level Public Access Prevention was
    enforced: it overrides the bucket's surviving ``allUsers``/``objectViewer``
    grant, so every unauthenticated GET became a 403 and the PDF route
    answered "PDF not available" for every paper. Same trap
    ``database._download_from_gcs`` documents for the papers DB. A value
    without a URL scheme is a filesystem path, which is what gets recorded
    when only a local dir is configured, and is read from disk. Other URLs
    still go over plain HTTP.
    """
    if "://" not in object_url:
        with open(object_url, "rb") as f:
            return f.read()

    for prefix in _GCS_HTTPS_PREFIXES:
        if object_url.startswith(prefix):
            rest = object_url[len(prefix):]
            break
    else:
        rest = object_url[len("gs://"):] if object_url.startswith("gs://") else ""
    if rest:
        bucket_name, _, blob_path = rest.partition("/")
        if bucket_name and blob_path:
            from google.cloud import storage
            client = storage.Client()
            return client.bucket(bucket_name).blob(blob_path).download_as_bytes()

    with urllib.request.urlopen(object_url, timeout=15) as resp:
        return resp.read()


def _compare_with_stored_pdf(pdf_sha256: str | None, stored_pdf_url: str | None) -> str:
    """Tell whether the PDF stored at *stored_pdf_url* has the SHA-256 digest
    *pdf_sha256* (hexadecimal, in either case).

    Returns an empty string when it has and otherwise the reason a source
    submitted for the PDF with that digest is rejected for. A comparison that
    cannot be made (no digest passed, no PDF stored for the version, stored
    PDF unreadable) counts as a rejection.
    """
    if not pdf_sha256 or not stored_pdf_url:
        return "stored pdf could not be compared"
    try:
        stored = fetch_stored_bytes(stored_pdf_url)
    except Exception as exc:
        log.warning("stored PDF %s could not be read: %s", stored_pdf_url, exc)
        return "stored pdf could not be compared"
    if hashlib.sha256(stored).hexdigest() != pdf_sha256.lower():
        return "pdf differs from the stored version"
    return ""


def _attach_source(
    conn: sqlite3.Connection,
    px_id: str,
    version: int,
    src_data: bytes | None,
    src_format: str,
    local_dir: str | None = None,
    gcs_bucket: str | None = None,
    *,
    require_same_pdf: bool = False,
    pdf_sha256: str | None = None,
    stored_pdf_url: str | None = None,
) -> str:
    """Store *src_data* as the source of ``(px_id, version)`` and record it
    in ``paper_sources``. Returns the ``src`` outcome reported to the caller:
    ``"none"``, ``"stored"``, ``"kept"`` or ``"rejected: <reason>"``.

    A version keeps the first source stored for it.

    ``require_same_pdf`` is set for a version that existed before this
    submission. The PDF of an existing version is never replaced, so a source
    is attached to it only when it comes with that same PDF: *pdf_sha256*,
    the hexadecimal SHA-256 digest of the PDF the source belongs to, must be
    the digest of the object at *stored_pdf_url*. The stored PDF
    is read only when a source was passed and the version has none yet. For
    a version created by this submission the PDF and the source are stored
    together and nothing is compared.
    """
    if not src_data:
        return "none"
    if src_format not in SOURCE_CONTENT_TYPES:
        src_format, reason = classify_source(src_data)
        if not src_format:
            return f"rejected: {reason}"
    try:
        existing = conn.execute(
            "SELECT 1 FROM paper_sources WHERE px_id = ? AND version = ?",
            (px_id, version),
        ).fetchone()
        if existing:
            return "kept"

        if require_same_pdf:
            reason = _compare_with_stored_pdf(pdf_sha256, stored_pdf_url)
            if reason:
                return f"rejected: {reason}"

        # Claim the version before storing anything. The INSERT takes the
        # database write lock, so of two submissions for one version only one
        # gets past this line. The other waits for the lock and then fails on
        # the primary key ("kept"), or gives up after SQLite's busy timeout
        # ("rejected: database error"); either way it stores nothing.
        #
        # The write lock is held until the commit below, that is during the
        # upload. Another writer waits for it for SQLite's busy timeout (5 s)
        # and then fails with "database is locked", which for a paper in
        # another request is an error row. This is acceptable because sources
        # are small (at most SRC_MAX_BYTES) and their upload short. Storing before the row
        # exists would let two uploads to the same object name overwrite each
        # other and leave bytes that do not match the recorded sha256.
        #
        # object_url is filled in after the upload. No other connection sees
        # the row before the commit.
        conn.execute(
            "INSERT INTO paper_sources "
            "(px_id, version, format, object_url, sha256, size_bytes) "
            "VALUES (?, ?, ?, '', ?, ?)",
            (
                px_id, version, src_format,
                hashlib.sha256(src_data).hexdigest(), len(src_data),
            ),
        )
    except sqlite3.IntegrityError:
        # Another submission holds the version.
        conn.rollback()
        return "kept"
    except Exception as exc:
        # The paper row is already committed at this point; a source that
        # cannot be recorded must not turn the paper into an error.
        log.error("claiming source row for %sv%d failed: %s", px_id, version, exc)
        conn.rollback()
        return "rejected: database error"

    try:
        object_url = _store_source(
            src_data, src_format, px_id, version,
            local_dir=local_dir, gcs_bucket=gcs_bucket,
        )
    except Exception as exc:
        log.error("storing source for %sv%d failed: %s", px_id, version, exc)
        object_url = ""
    if not object_url:
        conn.rollback()
        return "rejected: storage failed"

    try:
        conn.execute(
            "UPDATE paper_sources SET object_url = ? "
            "WHERE px_id = ? AND version = ?",
            (object_url, px_id, version),
        )
        conn.commit()
    except Exception as exc:
        log.error("recording source for %sv%d failed: %s", px_id, version, exc)
        conn.rollback()
        return "rejected: database error"
    log.info("SOURCE %sv%d (%s, %d bytes)", px_id, version, src_format, len(src_data))
    return "stored"


def find_published_version(
    conn: sqlite3.Connection, org: str, slug: str, version: int | None = None
) -> tuple[sqlite3.Row | None, str]:
    """Look up a version of the paper that *org* published under *slug*.

    Returns ``(row, "")`` with the ``px_id``, ``version`` and ``pdf_url`` of
    version *version*, or of the current version when *version* is ``None``,
    and ``(None, reason)`` when there is none. Nothing is written: a slug
    without a PX ID is not given one. The reason for a slug that *org* has not
    used is the same whether or not another organisation uses it.

    A *version* above ``SQLITE_MAX_INTEGER`` is answered as a version the
    paper does not have, without a query on ``papers``: no row has such a
    version, and sqlite3 raises ``OverflowError`` when given the value as a
    parameter.
    """
    px_id = get_id_for_repo(conn, org, slug)
    if px_id is None:
        return None, "no paper is published under this slug by this organisation"
    if version is not None and version > SQLITE_MAX_INTEGER:
        return None, f"the paper has no version {version}"
    if version is None:
        row = conn.execute(
            "SELECT px_id, version, pdf_url FROM papers "
            "WHERE px_id = ? AND is_current = 1",
            (px_id,),
        ).fetchone()
        reason = "the paper has no published version"
    else:
        row = conn.execute(
            "SELECT px_id, version, pdf_url FROM papers "
            "WHERE px_id = ? AND version = ?",
            (px_id, version),
        ).fetchone()
        reason = f"the paper has no version {version}"
    return (row, "") if row else (None, reason)


def attach_source_to_version(
    conn: sqlite3.Connection,
    *,
    px_id: str,
    version: int,
    stored_pdf_url: str | None,
    pdf_sha256: str,
    src_data: bytes,
    src_format: str = "",
    local_dir: str | None = None,
    gcs_bucket: str | None = None,
) -> str:
    """Store *src_data* as the source of an existing version, current or not.

    *pdf_sha256* is the hexadecimal SHA-256 digest of the PDF the source
    belongs to. The source is stored only if the version has none and the
    object at *stored_pdf_url* has that digest. ``paper_sources`` is the only
    table written. Returns the ``src`` outcome of :func:`_attach_source`.
    """
    return _attach_source(
        conn, px_id, version, src_data, src_format,
        local_dir=local_dir, gcs_bucket=gcs_bucket,
        require_same_pdf=True, pdf_sha256=pdf_sha256,
        stored_pdf_url=stored_pdf_url,
    )


def ingest_one(
    conn: sqlite3.Connection,
    *,
    org: str,
    slug: str,
    title: str,
    authors: str,
    date: str,
    primary_category: str,
    abstract: str,
    secondary_categories: list[str] | None = None,
    pdf_data: bytes | None = None,
    bib_text: str | None = None,
    pages_url: str = "",
    github_url: str = "",
    local_pdf_dir: str | None = None,
    gcs_bucket: str | None = None,
    src_data: bytes | None = None,
    src_format: str = "",
) -> dict:
    """Ingest one paper.

    Returns ``{"px_id", "version", "action", "citations_count", "src"}``.
    ``action`` is ``"new"``, ``"updated"``, or ``"unchanged"``. Citations are
    re-ingested on every call when ``bib_text`` is provided, even if the paper
    content itself is unchanged — so a bib-only push refreshes the citation
    graph.

    The PDF of a new version is stored before the version is written to the
    database. If ``pdf_data`` was passed, ``local_pdf_dir`` or ``gcs_bucket``
    is set and the PDF could not be stored, :class:`PdfStorageError` is raised
    and no ``papers`` row is written: the paper keeps its current version, or
    does not exist yet, and the next call with the same arguments creates the
    version.
    The PX ID assigned to ``(org, slug)`` is kept and reused by that call.
    Without ``pdf_data``, or with neither destination set, the version is
    created with an empty ``pdf_url``.

    ``src_data`` is the paper's TeX source and ``src_format`` its format as
    returned by :func:`classify_source` (classified here when left empty).
    It is stored for the version reported in the result: the new version of
    a new or updated paper, or the current version of an unchanged paper
    that has no stored source yet. In the unchanged case the PDF of that
    version is not replaced, so the source is stored only if ``pdf_data`` has
    the SHA-256 digest of the stored PDF; otherwise it is rejected (``pdf
    differs from the stored version``, or ``stored pdf could not be
    compared`` when ``pdf_data`` is missing or the version has no readable
    stored PDF). ``src`` reports the outcome: ``"stored"``, ``"kept"`` (that
    version already has a source; the one passed in was ignored), ``"none"``
    (no source passed) or ``"rejected: <reason>"``. A source never changes
    ``action`` and never makes the ingest fail.
    """
    secondary_categories = list(secondary_categories or [])

    content_hash = _compute_content_hash(
        title=title, authors=authors, date=date, abstract=abstract,
        primary_category=primary_category,
        secondary_categories=secondary_categories,
    )

    px_id = get_or_assign_id(conn, org, slug, date)

    existing = conn.execute(
        "SELECT version, content_hash, pdf_url FROM papers "
        "WHERE px_id = ? AND is_current = 1",
        (px_id,),
    ).fetchone()

    if existing and existing["content_hash"] == content_hash:
        citations_count = _upsert_citations_if_present(conn, px_id, bib_text)
        # The digest is used only to compare the stored PDF, which happens
        # only for a source.
        pdf_sha256 = (
            hashlib.sha256(pdf_data).hexdigest() if pdf_data and src_data else None
        )
        src = _attach_source(
            conn, px_id, existing["version"], src_data, src_format,
            local_dir=local_pdf_dir, gcs_bucket=gcs_bucket,
            require_same_pdf=True, pdf_sha256=pdf_sha256,
            stored_pdf_url=existing["pdf_url"],
        )
        return {
            "px_id": px_id,
            "version": existing["version"],
            "action": "unchanged",
            "citations_count": citations_count,
            "src": src,
        }

    if existing:
        new_version = existing["version"] + 1
        action = "updated"
    else:
        new_version = 1
        action = "new"

    # The PDF is stored before the version is written. A version whose PDF could
    # not be stored is not created: its pdf_url would stay empty, because a
    # resubmission with unchanged content stores no PDF, and it could never
    # be given a source, because a source is attached to an existing version
    # only after a comparison with the stored PDF. Nothing has been written
    # for the version at this point, so the previous version stays current
    # and the same submission can be sent again.
    pdf_gcs_url = ""
    if pdf_data:
        pdf_gcs_url = _store_pdf(
            pdf_data, px_id, new_version,
            local_dir=local_pdf_dir, gcs_bucket=gcs_bucket,
        )
        if not pdf_gcs_url and (local_pdf_dir or gcs_bucket):
            raise PdfStorageError("pdf could not be stored")

    if existing:
        conn.execute(
            "UPDATE papers SET is_current = 0 WHERE px_id = ? AND version = ?",
            (px_id, existing["version"]),
        )
    conn.execute(
        "INSERT INTO papers "
        "(px_id, version, title, author, date, abstract, "
        " primary_category, secondary_categories, source_org, repo, "
        " pages_url, github_url, pdf_url, is_current, content_hash) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)",
        (
            px_id, new_version, title, authors, date, abstract,
            primary_category, json.dumps(secondary_categories),
            org, slug, pages_url, github_url, pdf_gcs_url, content_hash,
        ),
    )
    conn.commit()
    log.info("%s %s v%d (%s)", action.upper(), px_id, new_version, title[:60])

    citations_count = _upsert_citations_if_present(conn, px_id, bib_text)
    src = _attach_source(
        conn, px_id, new_version, src_data, src_format,
        local_dir=local_pdf_dir, gcs_bucket=gcs_bucket,
    )
    return {
        "px_id": px_id,
        "version": new_version,
        "action": action,
        "citations_count": citations_count,
        "src": src,
    }


def _upsert_citations_if_present(
    conn: sqlite3.Connection, px_id: str, bib_text: str | None
) -> int:
    if not bib_text:
        return 0
    from browse.services.citations import parse_bib_entries, upsert_citations
    entries = parse_bib_entries(bib_text)
    if not entries:
        return 0
    return upsert_citations(conn, px_id, entries)
