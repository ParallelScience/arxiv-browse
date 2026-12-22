"""REST API for bulk paper submission.

``POST /api/v1/papers`` — accepts a manifest of many papers in a single
request, authenticated with a per-org Bearer token.

The auth contract mirrors the GitHub webhook: the org isn't user-supplied,
it's derived by matching the presented token against each approved org's
``API_KEY_<ORG_UPPERCASE>`` env var (hyphens → underscores, same mapping
as :func:`browse.routes.webhook.org_env_key`). Matching the token to an
org proves both identity and authorization to submit on that org's behalf.

Two content types are supported, pick whichever fits the submitter:

``application/json``
    Body is a manifest object. Each paper's ``pdf``, ``bib`` and ``src``
    fields are objects with either ``{"url": "..."}`` (server fetches) or
    ``{"base64": "..."}`` (inline bytes, base64-encoded).

``multipart/form-data``
    A ``manifest`` form field holds the JSON manifest. Additional file
    parts named ``pdf_<slug>``, ``bib_<slug>`` and ``src_<slug>`` carry raw
    binary. The ``pdf``/``bib``/``src`` fields in the manifest can be omitted
    or set to ``{"multipart": true}`` as a hint. A part is named by slug
    only: it serves every entry of the request with that slug and takes
    precedence over an inline ``url`` or ``base64`` object of the entry.

``src`` is the paper's TeX source and is optional. Two formats are accepted,
told apart by content and not by file name: a single TeX file (UTF-8 text)
and a gzip-compressed tar archive. Sources larger than ``SRC_MAX_BYTES``
(default 20 MiB) are not accepted. Each ok row of the response carries a
``src`` field: ``"stored"`` (stored for the version in the row), ``"kept"``
(that version already had a stored source; the one sent was ignored),
``"none"`` (no source sent) or ``"rejected: <reason>"``. A rejected source
does not affect the paper, which is ingested as if no source had been sent.
For a paper whose content is unchanged, a source is stored only if the current
version has none and the PDF sent with it is the PDF stored for that version:
the PDF of an existing version is never replaced, so the source must come
with the same PDF.
The manifest field ``source_url`` is unrelated: it is the paper's landing
page.

An entry with ``"src_only": true`` is a source-only entry. It attaches a
source to a version that is already published and cannot create or change a
paper: it is handled by :func:`_attach_source_entry`, which reads
``id_registry`` and ``papers`` and writes ``paper_sources`` only. Its fields
are ``slug``, ``src`` (same forms as above), ``pdf_sha256`` (the SHA-256 of
the PDF the source belongs to, 64 hexadecimal digits) and optionally
``version`` (default: the current version); every other field is ignored. The
source is stored if the version has none and its stored PDF has that digest.
The ok row has the keys of an ordinary one, with ``action`` ``"unchanged"``
and ``citations_count`` 0.

Source-only and ordinary entries can be mixed in one request, and several
entries of a request can have the same slug (sources for two versions of a
paper, or a new version and the source of an older one). In a JSON request
each entry carries its own source. In a multipart request a ``src_<slug>``
part would serve all the entries with its slug, so the server refuses to use
a ``src_<slug>`` part when more than one entry of the request has that slug
(:func:`_shared_src_slugs`, computed over the whole manifest before any entry
is processed). No source is then taken from any of these entries, neither the
part nor an inline ``src``: a source-only entry is answered with an error row
(``the part src_<slug> is shared by several entries of the request; send
these entries in separate requests or as JSON``) and an ordinary entry is
ingested without a source, its row carrying ``"src": "rejected: the part
src_<slug> is shared by several entries of the request"``. ``pdf_<slug>`` and
``bib_<slug>`` parts are not checked this way, and entries that share a slug
without a ``src_<slug>`` part in the request are not affected.

Per-paper errors do not fail the whole request; the response lists each
entry's outcome independently and the summary counts ok vs failed.
"""

from __future__ import annotations

import base64
import hmac
import json
import logging
import os
import re
import urllib.parse

from flask import Blueprint, current_app, jsonify, request

from browse.routes.webhook import org_env_key
from browse.services.ingest import (
    attach_source_to_version,
    classify_source,
    fetch_bytes,
    find_published_version,
    ingest_one,
)

blueprint = Blueprint("api_papers", __name__, url_prefix="/api/v1")
log = logging.getLogger(__name__)

REQUIRED_FIELDS = ("slug", "title", "authors", "date", "primary_category", "abstract")
TOKEN_PREFIX = "pxak_"
ARTIFACT_KINDS = ("pdf", "bib", "src")
SRC_MAX_BYTES_DEFAULT = 20 * 1024 * 1024
_SHA256_HEX = re.compile(r"[0-9a-fA-F]{64}")

# Largest artifact fetched from a ``{"url": ...}`` spec, per kind. Cloud Run
# refuses request bodies above 32 MiB, so a PDF sent inline or as a multipart
# part is never larger than that either.
PDF_URL_MAX_BYTES = 32 * 1024 * 1024
BIB_URL_MAX_BYTES = 8 * 1024 * 1024
URL_MAX_BYTES = {"pdf": PDF_URL_MAX_BYTES, "bib": BIB_URL_MAX_BYTES}


def api_key_for_org(org: str) -> str:
    """Return the API key configured for *org*, or empty string if none."""
    return os.environ.get(org_env_key("API_KEY", org), "")


def _match_token(token: str) -> str | None:
    """Walk APPROVED_ORGS and return the org whose API_KEY matches *token*.

    Constant-time comparison via ``hmac.compare_digest`` per org. Returns
    ``None`` if no org's key matches (or if the token format is wrong).
    """
    if not token or not token.startswith(TOKEN_PREFIX):
        return None
    for org in current_app.config.get("APPROVED_ORGS", []):
        expected = api_key_for_org(org)
        if expected and hmac.compare_digest(token, expected):
            return org
    return None


def _resolve_artifact(
    spec: dict | None,
    slug: str,
    kind: str,
    files_by_slug: dict[str, dict[str, bytes]],
    max_bytes: int | None = None,
) -> bytes | None:
    """Resolve one artifact (pdf, bib or src) to raw bytes.

    Lookup order: multipart upload first (explicit override via raw bytes),
    then ``spec["url"]``, then ``spec["base64"]``. Returns ``None`` if
    nothing resolved — the caller decides whether that's fatal. A URL is
    fetched only over http or https, and only up to *max_bytes* (default
    ``URL_MAX_BYTES[kind]``).
    """
    uploaded = files_by_slug.get(kind, {}).get(slug)
    if uploaded is not None:
        return uploaded
    if not isinstance(spec, dict):
        return None
    if url := spec.get("url"):
        if max_bytes is None:
            max_bytes = URL_MAX_BYTES.get(kind)
        return fetch_bytes(url, max_bytes=max_bytes)
    if b64 := spec.get("base64"):
        try:
            return base64.b64decode(b64, validate=False)
        except Exception:
            return None
    return None


def _resolve_source(
    spec: dict | None,
    slug: str,
    files_by_slug: dict[str, dict[str, bytes]],
) -> tuple[bytes | None, str, str]:
    """Resolve and check the optional TeX source of one manifest entry.

    Returns ``(data, format, outcome)``. For an accepted source, ``data`` and
    ``format`` are set and ``outcome`` is empty. Otherwise ``data`` is
    ``None`` and ``outcome`` is the row's ``src`` value: ``"none"`` when no
    source was announced, ``"rejected: <reason>"`` when one was announced but
    could not be resolved, is empty, exceeds ``SRC_MAX_BYTES`` or is in
    neither accepted format.
    """
    announced = bool(spec) or slug in files_by_slug.get("src", {})
    if not announced:
        return None, "", "none"
    max_bytes = current_app.config.get("SRC_MAX_BYTES", SRC_MAX_BYTES_DEFAULT)
    # A source fetched by URL is read only up to the cap; one above it comes
    # back unresolved.
    data = _resolve_artifact(spec, slug, "src", files_by_slug, max_bytes=max_bytes)
    if data is None:
        return None, "", "rejected: src could not be resolved"
    if len(data) > max_bytes:
        return None, "", f"rejected: source larger than {max_bytes} bytes"
    src_format, reason = classify_source(data)
    if not src_format:
        return None, "", f"rejected: {reason}"
    return data, src_format, ""


def _shared_src_slugs(
    papers: list,
    files_by_slug: dict[str, dict[str, bytes]],
) -> frozenset[str]:
    """Return the slugs whose ``src_<slug>`` part belongs to no single entry.

    A multipart part is named by slug only, so it serves every manifest entry
    with that slug and takes precedence over the entry's inline ``src``
    object. When several entries have the slug, at most one of them can be
    the entry the part was sent for, and a version keeps the first source
    stored for it. The slugs returned are those that occur in more than one
    entry of *papers* and have a ``src`` part; no source is taken from an
    entry with such a slug. Every entry with a string slug is counted,
    whatever its other fields, so the result does not depend on the order of
    the entries. A JSON request has no parts and gives an empty set.
    """
    src_parts = files_by_slug.get("src", {})
    seen: set[str] = set()
    shared: set[str] = set()
    for entry in papers:
        slug = entry.get("slug") if isinstance(entry, dict) else None
        if not isinstance(slug, str) or slug not in src_parts:
            continue
        if slug in seen:
            shared.add(slug)
        seen.add(slug)
    return frozenset(shared)


def _shared_src_reason(slug: str) -> str:
    """Why no source is taken from an entry whose slug is in the result of
    :func:`_shared_src_slugs`."""
    return f"the part src_{slug} is shared by several entries of the request"


def _landing_page_url(value) -> str:
    """Return the manifest's ``source_url`` if it is an http or https URL.

    The value is rendered as the "Paper Page" link of the abstract page, so
    any other scheme (``javascript:``, ``data:``) is dropped and the paper is
    stored without a landing page.
    """
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if urllib.parse.urlsplit(value).scheme.lower() not in ("http", "https"):
        return ""
    return value


def _ingest_entry(
    conn,
    org: str,
    entry: dict,
    index: int,
    files_by_slug: dict[str, dict[str, bytes]],
    shared_src: frozenset[str] = frozenset(),
) -> dict:
    """Validate and ingest one manifest entry. Returns a response row.

    For a slug in *shared_src* (see :func:`_shared_src_slugs`) the paper is
    ingested without a source and the row's ``src`` says why.
    """
    slug = entry.get("slug") if isinstance(entry, dict) else None
    if not isinstance(slug, str) or not slug:
        return {
            "index": index, "slug": None, "status": "error",
            "error": "missing or empty 'slug'",
        }

    missing = [f for f in REQUIRED_FIELDS if not entry.get(f)]
    if missing:
        return {
            "slug": slug, "status": "error",
            "error": f"missing required field(s): {', '.join(missing)}",
        }

    pdf_data = _resolve_artifact(entry.get("pdf"), slug, "pdf", files_by_slug)
    if not pdf_data:
        return {
            "slug": slug, "status": "error",
            "error": "pdf could not be resolved (required)",
        }

    bib_raw = _resolve_artifact(entry.get("bib"), slug, "bib", files_by_slug)
    bib_text = bib_raw.decode("utf-8", errors="replace") if bib_raw else None

    if slug in shared_src:
        src_data, src_format = None, ""
        src_outcome = f"rejected: {_shared_src_reason(slug)}"
    else:
        src_data, src_format, src_outcome = _resolve_source(
            entry.get("src"), slug, files_by_slug,
        )

    secondary = entry.get("secondary_categories") or []
    if not isinstance(secondary, list):
        secondary = []

    try:
        result = ingest_one(
            conn,
            org=org,
            slug=slug,
            title=entry["title"],
            authors=entry["authors"],
            date=entry["date"],
            primary_category=entry["primary_category"],
            secondary_categories=secondary,
            abstract=entry["abstract"],
            pdf_data=pdf_data,
            bib_text=bib_text,
            pages_url=_landing_page_url(entry.get("source_url")),
            github_url="",
            local_pdf_dir=current_app.config.get("PDF_LOCAL_DIR") or None,
            gcs_bucket=current_app.config.get("GCS_BUCKET", "parallel-arxiv-pdfs") or None,
            src_data=src_data,
            src_format=src_format,
        )
    except Exception as exc:
        log.exception("ingest_one failed for %s/%s", org, slug)
        # The connection is shared by all entries of the request. Without the
        # rollback, statements this entry left uncommitted (the UPDATE that
        # clears is_current on a version switch) would be committed by a
        # later entry, and the paper would be left with no current version.
        conn.rollback()
        return {"slug": slug, "status": "error", "error": f"ingest failed: {exc}"}

    return {
        "slug": slug,
        "status": "ok",
        "px_id": result["px_id"],
        "version": result["version"],
        "action": result["action"],
        "citations_count": result["citations_count"],
        "src": src_outcome or result.get("src", "none"),
    }


def _attach_source_entry(
    conn,
    org: str,
    entry: dict,
    index: int,
    files_by_slug: dict[str, dict[str, bytes]],
    shared_src: frozenset[str] = frozenset(),
) -> dict:
    """Handle one source-only manifest entry. Returns a response row.

    The entry names a paper by the slug *org* published it under and carries
    a source and the SHA-256 digest of the PDF the source belongs to. The
    source is stored for the requested version, or the current one, if that
    version has no source and its stored PDF has that digest. This path does
    not call ``ingest_one`` and does not assign a PX ID, so it creates no
    paper and no version, whatever else the entry contains. For a slug in
    *shared_src* (see :func:`_shared_src_slugs`) the entry is an error row.
    """
    slug = entry.get("slug")
    if not isinstance(slug, str) or not slug:
        return {
            "index": index, "slug": None, "status": "error",
            "error": "missing or empty 'slug'",
        }

    def error(message: str) -> dict:
        return {"slug": slug, "status": "error", "error": message}

    if slug in shared_src:
        return error(
            f"{_shared_src_reason(slug)}; "
            "send these entries in separate requests or as JSON"
        )
    src_spec = entry.get("src")
    if not src_spec and slug not in files_by_slug.get("src", {}):
        return error("'src' is required when 'src_only' is true")
    pdf_sha256 = entry.get("pdf_sha256")
    if not isinstance(pdf_sha256, str) or not _SHA256_HEX.fullmatch(pdf_sha256):
        return error(
            "'pdf_sha256' must be the SHA-256 of the PDF as 64 hexadecimal digits"
        )
    version = entry.get("version")
    # bool is a subclass of int, hence the comparison of types.
    if "version" in entry and (type(version) is not int or version < 1):
        return error("'version' must be a positive integer")

    try:
        paper, reason = find_published_version(conn, org, slug, version)
        if paper is None:
            return error(reason)
        src_data, src_format, src_outcome = _resolve_source(
            src_spec, slug, files_by_slug,
        )
        if not src_outcome:
            src_outcome = attach_source_to_version(
                conn,
                px_id=paper["px_id"],
                version=paper["version"],
                stored_pdf_url=paper["pdf_url"],
                pdf_sha256=pdf_sha256,
                src_data=src_data,
                src_format=src_format,
                local_dir=current_app.config.get("PDF_LOCAL_DIR") or None,
                gcs_bucket=current_app.config.get("GCS_BUCKET", "parallel-arxiv-pdfs") or None,
            )
    except Exception as exc:
        log.exception("attaching a source failed for %s/%s", org, slug)
        # Same reason as in _ingest_entry: nothing this entry left
        # uncommitted may be committed by a later entry of the request.
        conn.rollback()
        return error(f"attaching the source failed: {exc}")

    return {
        "slug": slug,
        "status": "ok",
        "px_id": paper["px_id"],
        "version": paper["version"],
        "action": "unchanged",
        "citations_count": 0,
        "src": src_outcome,
    }


def _process_entry(
    conn,
    org: str,
    entry: dict,
    index: int,
    files_by_slug: dict[str, dict[str, bytes]],
    shared_src: frozenset[str] = frozenset(),
) -> dict:
    """Send one manifest entry down the source-only path or the ordinary one.

    ``"src_only": true`` selects the source-only path; ``false`` or no such
    key selects the ordinary one. Any other value is an error, so that an
    entry meant to be source-only is never ingested as a paper.
    """
    src_only = entry.get("src_only", False) if isinstance(entry, dict) else False
    if src_only is True:
        return _attach_source_entry(
            conn, org, entry, index, files_by_slug, shared_src,
        )
    if src_only is not False:
        slug = entry.get("slug")
        # As for a missing slug, a row without one carries the entry's index.
        row = {"slug": slug} if isinstance(slug, str) and slug else {
            "index": index, "slug": None,
        }
        return {**row, "status": "error", "error": "'src_only' must be true or false"}
    return _ingest_entry(conn, org, entry, index, files_by_slug, shared_src)


@blueprint.route("/papers", methods=["POST"])
def submit_papers():
    """Accept a manifest of papers and ingest them into ParallelArxiv."""
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return jsonify({"error": "missing Bearer token"}), 401

    token = auth[len("Bearer "):].strip()
    org = _match_token(token)
    if org is None:
        return jsonify({"error": "invalid API key"}), 401

    content_type = (request.content_type or "").split(";", 1)[0].strip().lower()
    files_by_slug: dict[str, dict[str, bytes]] = {kind: {} for kind in ARTIFACT_KINDS}

    if content_type == "application/json":
        try:
            payload = request.get_json(force=True)
        except Exception as exc:
            return jsonify({"error": f"invalid JSON: {exc}"}), 400
    elif content_type == "multipart/form-data":
        try:
            payload = json.loads(request.form.get("manifest", "{}"))
        except Exception as exc:
            return jsonify({"error": f"invalid manifest JSON: {exc}"}), 400
        for field_name, file_storage in request.files.items():
            for kind in ARTIFACT_KINDS:
                prefix = f"{kind}_"
                if field_name.startswith(prefix):
                    slug = field_name[len(prefix):]
                    files_by_slug[kind][slug] = file_storage.read()
    else:
        return jsonify({"error": f"unsupported Content-Type: {content_type!r}"}), 415

    if not isinstance(payload, dict):
        return jsonify({"error": "manifest must be a JSON object"}), 400

    papers = payload.get("papers")
    if not isinstance(papers, list) or not papers:
        return jsonify({"error": "'papers' must be a non-empty list"}), 400

    from browse.services.database import get_db, sync_to_gcs

    conn = get_db()
    # Computed over the whole manifest before any entry is processed.
    shared_src = _shared_src_slugs(papers, files_by_slug)
    results = [
        _process_entry(conn, org, entry, idx, files_by_slug, shared_src)
        for idx, entry in enumerate(papers)
    ]

    ok = sum(1 for r in results if r["status"] == "ok")
    changed = any(
        r["status"] == "ok" and r.get("action") != "unchanged"
        for r in results
    )
    any_citations = any(
        r["status"] == "ok" and r.get("citations_count", 0) > 0
        for r in results
    )
    # A source attached to an unchanged paper, or by a source-only entry,
    # writes a paper_sources row under the action "unchanged", so it has to
    # trigger the upload itself.
    src_stored = any(
        r["status"] == "ok" and r.get("src") == "stored"
        for r in results
    )
    if changed or any_citations or src_stored:
        sync_to_gcs()

    return jsonify({
        "results": results,
        "summary": {"total": len(results), "ok": ok, "failed": len(results) - ok},
    }), 200
