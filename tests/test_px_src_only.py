"""Tests for the source-only entry of ``POST /api/v1/papers``: an entry with
``"src_only": true`` that attaches a TeX source to a version that is already
published and can neither create nor change a paper.

Hermetic in the style of ``test_px_src.py``: a minimal Flask app with a fresh
PX database in a temp directory, GCS disabled, files stored in a local dir.
Two organisations have an API key.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import sqlite3
import tarfile
from pathlib import Path

import pytest
from arxiv.base import Base
from flask import Flask
from werkzeug.datastructures import MultiDict

from browse.routes import api_papers
from browse.routes.api_papers import blueprint as api_bp
from browse.routes.ui import blueprint as ui_bp
from browse.services import database as db_service
from browse.services import id_registry
from browse.services import ingest


TOKEN = "pxak_" + "a" * 64
OTHER_TOKEN = "pxak_" + "b" * 64
ORG = "AstroPilot-AI"
OTHER_ORG = "DenarioVM"

PDF = b"%PDF-1.5\n%tiny test pdf\n"
PDF_OTHER = b"%PDF-1.5\n%the same paper compiled again\n"
TEX_A = "\\documentclass{article}\n\\begin{document}\nSource A: $x^2$ \u2014 caf\u00e9\n\\end{document}\n".encode("utf-8")
TEX_B = b"\\documentclass{article}\n\\begin{document}\nSource B\n\\end{document}\n"
BIB = b"""
@misc{wang2020,
  title={Concentrations of Dark Haloes Emerge from Their Merger Histories},
  author={Wang, Kuan},
  year={2020},
  eprint={2004.13732},
  archivePrefix={arXiv},
}
"""
BIB_OTHER = b"""
@misc{okoli2017,
  title={Dark matter halo concentrations},
  author={Okoli, Chiamaka},
  year={2017},
  eprint={1711.05277},
  archivePrefix={arXiv},
}
"""

NO_PAPER = "no paper is published under this slug by this organisation"
PDF_DIFFERS = "rejected: pdf differs from the stored version"
PDF_NOT_COMPARED = "rejected: stored pdf could not be compared"
# Tables that a source-only entry must leave as they are.
PAPER_TABLES = ("papers", "id_registry", "id_sequence", "citations")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _tar_gz(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@pytest.fixture
def app(tmp_path: Path, monkeypatch):
    """Minimal app: API and UI blueprints over a fresh PX database, with an
    API key for each of two organisations."""
    db_path = tmp_path / "papers.db"
    monkeypatch.setattr(db_service, "_DB_PATH", "")
    monkeypatch.setattr(db_service, "_GCS_DB_URI", "")
    db_service.init_standalone(str(db_path))

    app = Flask("browse")
    app.config["APPROVED_ORGS"] = [ORG, OTHER_ORG]
    app.config["PX_DATABASE_PATH"] = str(db_path)
    app.config["GCS_BUCKET"] = ""  # disable GCS upload in tests
    app.config["PDF_LOCAL_DIR"] = str(tmp_path / "pdfs")
    Base(app)
    app.register_blueprint(ui_bp)
    app.register_blueprint(api_bp)

    db_service._DB_PATH = str(db_path)
    app.teardown_appcontext(db_service.close_db)

    monkeypatch.setenv("API_KEY_ASTROPILOT_AI", TOKEN)
    monkeypatch.setenv("API_KEY_DENARIOVM", OTHER_TOKEN)
    return app


@pytest.fixture
def client(app):
    return app.test_client()


def _b64(data: bytes) -> dict:
    return {"base64": base64.b64encode(data).decode()}


def _paper(slug="tex-paper", **overrides) -> dict:
    """An ordinary entry."""
    p = {
        "slug": slug,
        "title": "A GNN Study of Dark Matter Halo Concentration",
        "authors": "Denario-0",
        "date": "2025-08-29",
        "primary_category": "astro-ph.CO",
        "secondary_categories": ["cs.LG"],
        "abstract": "We apply GNNs to predict the direction of dark matter halo concentration evolution.",
        "pdf": _b64(PDF),
    }
    p.update(overrides)
    return p


def _src_only(slug="tex-paper", **overrides) -> dict:
    """A source-only entry for the paper of ``_paper``."""
    e = {
        "slug": slug,
        "src_only": True,
        "src": _b64(TEX_A),
        "pdf_sha256": _sha(PDF),
    }
    e.update(overrides)
    return e


def _without(entry: dict, *keys: str) -> dict:
    return {k: v for k, v in entry.items() if k not in keys}


def _post_json(client, body: dict, token: str = TOKEN):
    return client.post(
        "/api/v1/papers",
        data=json.dumps(body),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
    )


def _post_multipart(client, manifest: dict, parts, token: str = TOKEN):
    """*parts* maps part names to bytes, or is a list of ``(name, bytes)``
    pairs, in which a name can occur more than once."""
    data = MultiDict([("manifest", json.dumps(manifest))])
    for name, content in (parts.items() if isinstance(parts, dict) else parts):
        data.add(name, (io.BytesIO(content), name, "application/octet-stream"))
    return client.post(
        "/api/v1/papers",
        data=data,
        content_type="multipart/form-data",
        headers={"Authorization": f"Bearer {token}"},
    )


def _send(client, entry: dict, token: str = TOKEN) -> dict:
    """Post one entry as JSON and return its response row."""
    resp = _post_json(client, {"papers": [entry]}, token=token)
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["summary"]["total"] == 1
    return data["results"][0]


def _publish(client, slug="tex-paper", token: str = TOKEN, **overrides) -> dict:
    """Publish an ordinary paper without a source and return its row."""
    row = _send(client, _paper(slug=slug, **overrides), token=token)
    assert row["status"] == "ok"
    return row


def _source_rows(app, px_id: str | None = None) -> list[sqlite3.Row]:
    with app.app_context():
        conn = db_service.get_db()
        if px_id is None:
            return conn.execute("SELECT * FROM paper_sources").fetchall()
        return conn.execute(
            "SELECT * FROM paper_sources WHERE px_id = ? ORDER BY version", (px_id,),
        ).fetchall()


def _paper_tables(app) -> dict[str, list[tuple]]:
    """Every row of the tables in ``PAPER_TABLES``."""
    with app.app_context():
        conn = db_service.get_db()
        return {
            table: [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
            for table in PAPER_TABLES
        }


def _count_stored_pdf_reads(monkeypatch) -> list:
    reads: list = []
    real_fetch = ingest.fetch_stored_bytes

    def counting_fetch(object_url):
        reads.append(object_url)
        return real_fetch(object_url)

    monkeypatch.setattr(ingest, "fetch_stored_bytes", counting_fetch)
    return reads


def _count_db_uploads(monkeypatch) -> list:
    calls: list = []
    monkeypatch.setattr(db_service, "sync_to_gcs", lambda: calls.append(1) or True)
    return calls


# ---------------------------------------------------------------------------
# Attaching a source
# ---------------------------------------------------------------------------

def test_json_entry_attaches_the_source(app, client, tmp_path):
    px_id = _publish(client)["px_id"]
    before = _paper_tables(app)

    row = _send(client, _src_only())
    # The keys of an ordinary ok row.
    assert row == {
        "slug": "tex-paper",
        "status": "ok",
        "px_id": px_id,
        "version": 1,
        "action": "unchanged",
        "citations_count": 0,
        "src": "stored",
    }
    assert _paper_tables(app) == before

    rows = _source_rows(app, px_id)
    assert len(rows) == 1
    assert rows[0]["version"] == 1
    assert rows[0]["format"] == "tex"
    assert rows[0]["sha256"] == _sha(TEX_A)
    assert rows[0]["size_bytes"] == len(TEX_A)
    stored = tmp_path / "pdfs" / f"{px_id}v1.tex"
    assert rows[0]["object_url"] == str(stored)
    assert stored.read_bytes() == TEX_A

    for url in (f"/src/{px_id}", f"/src/{px_id}v1"):
        served = client.get(url)
        assert served.status_code == 200
        assert served.data == TEX_A
        assert served.headers["Content-Type"] == "text/plain; charset=utf-8"
    page = client.get(f"/abs/{px_id}")
    assert page.status_code == 200
    assert f'<li><a href="/src/{px_id}v1">TeX Source</a></li>' in page.get_data(as_text=True)
    assert client.get(f"/pdf/{px_id}").data == PDF


def test_abs_page_has_no_source_link_before_the_entry(client):
    px_id = _publish(client)["px_id"]
    assert "TeX Source" not in client.get(f"/abs/{px_id}").get_data(as_text=True)
    assert _send(client, _src_only())["src"] == "stored"
    assert "TeX Source" in client.get(f"/abs/{px_id}").get_data(as_text=True)


@pytest.mark.parametrize("hint", [None, {"multipart": True}])
def test_multipart_entry_attaches_the_source(app, client, hint):
    """The source comes as the part ``src_<slug>``, with or without the hint
    in the manifest."""
    px_id = _publish(client, slug="mp-paper")["px_id"]
    before = _paper_tables(app)

    entry = _without(_src_only(slug="mp-paper"), "src")
    if hint is not None:
        entry["src"] = hint
    archive = _tar_gz({"main.tex": TEX_A, "refs.bib": BIB})
    resp = _post_multipart(client, {"papers": [entry]}, {"src_mp-paper": archive})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["summary"] == {"total": 1, "ok": 1, "failed": 0}
    assert data["results"][0] == {
        "slug": "mp-paper", "status": "ok", "px_id": px_id, "version": 1,
        "action": "unchanged", "citations_count": 0, "src": "stored",
    }
    assert _paper_tables(app) == before
    assert _source_rows(app, px_id)[0]["format"] == "tar.gz"

    served = client.get(f"/src/{px_id}")
    assert served.data == archive
    assert served.headers["Content-Type"] == "application/gzip"


def test_url_source_is_fetched_up_to_the_cap(client, monkeypatch):
    fetched = []

    def fake_fetch(url, timeout=30, max_bytes=None):
        fetched.append((url, max_bytes))
        return TEX_A

    px_id = _publish(client)["px_id"]
    monkeypatch.setattr(api_papers, "fetch_bytes", fake_fetch)
    row = _send(client, _src_only(src={"url": "https://example.org/paper.tex"}))
    assert fetched == [
        ("https://example.org/paper.tex", api_papers.SRC_MAX_BYTES_DEFAULT)
    ]
    assert row["src"] == "stored"
    assert client.get(f"/src/{px_id}").data == TEX_A


def test_digest_is_accepted_in_upper_case(client):
    px_id = _publish(client)["px_id"]
    row = _send(client, _src_only(pdf_sha256=_sha(PDF).upper()))
    assert row["src"] == "stored"
    assert client.get(f"/src/{px_id}").data == TEX_A


def test_entry_does_not_go_through_ingest_one_or_assign_an_id(app, client, monkeypatch):
    px_id = _publish(client)["px_id"]

    def forbidden(*args, **kwargs):
        raise AssertionError("not to be called for a source-only entry")

    monkeypatch.setattr(api_papers, "ingest_one", forbidden)
    monkeypatch.setattr(ingest, "ingest_one", forbidden)
    monkeypatch.setattr(ingest, "get_or_assign_id", forbidden)
    monkeypatch.setattr(id_registry, "get_or_assign_id", forbidden)

    assert _send(client, _src_only())["src"] == "stored"
    # Unknown slug: no ID is assigned to it.
    assert _send(client, _src_only(slug="never-published"))["status"] == "error"
    assert client.get(f"/src/{px_id}").data == TEX_A


def test_different_metadata_creates_no_version(app, client):
    """Fields of an ordinary entry are ignored: metadata, PDF and bib that
    differ from the published ones change nothing."""
    first = _publish(client, bib=_b64(BIB))
    assert first["citations_count"] == 1
    px_id = first["px_id"]
    before = _paper_tables(app)
    assert len(before["papers"]) == 1
    assert len(before["id_registry"]) == 1
    assert len(before["citations"]) == 1

    entry = _paper(
        title="Another title",
        authors="Somebody Else",
        date="2026-01-15",
        primary_category="cs.AI",
        secondary_categories=["stat.ML"],
        abstract="Another abstract.",
        pdf=_b64(PDF_OTHER),
        bib=_b64(BIB_OTHER),
        source_url="https://example.org/elsewhere/",
        src_only=True,
        src=_b64(TEX_A),
        pdf_sha256=_sha(PDF),
    )
    row = _send(client, entry)
    assert row == {
        "slug": "tex-paper", "status": "ok", "px_id": px_id, "version": 1,
        "action": "unchanged", "citations_count": 0, "src": "stored",
    }

    after = _paper_tables(app)
    assert after == before
    assert len(after["papers"]) == 1
    assert client.get(f"/pdf/{px_id}").data == PDF
    html = client.get(f"/abs/{px_id}").get_data(as_text=True)
    assert "A GNN Study of Dark Matter Halo Concentration" in html
    assert "Another title" not in html
    assert client.get(f"/src/{px_id}").data == TEX_A

    # The same fields without "src_only" are an ordinary entry: a new version.
    updated = _send(client, _without(entry, "src_only", "pdf_sha256", "src"))
    assert (updated["action"], updated["version"]) == ("updated", 2)


def test_source_goes_through_the_bucket_when_one_is_configured(app, client, monkeypatch):
    """With a GCS bucket the stored PDF is read and the source uploaded
    through the storage client, here an in-memory stand-in."""
    from google.cloud import storage

    objects: dict = {}

    class FakeBlob:
        def __init__(self, key):
            self._key = key

        def upload_from_string(self, data, content_type=None):
            objects[self._key] = (data, content_type)

        def download_as_bytes(self):
            return objects[self._key][0]

    class FakeBucket:
        def __init__(self, name):
            self._name = name

        def blob(self, name):
            return FakeBlob((self._name, name))

    class FakeClient:
        def bucket(self, name):
            return FakeBucket(name)

    monkeypatch.setattr(storage, "Client", FakeClient)
    app.config["GCS_BUCKET"] = "test-bucket"
    app.config["PDF_LOCAL_DIR"] = ""

    px_id = _publish(client)["px_id"]
    assert set(objects) == {("test-bucket", f"{px_id}v1.pdf")}

    assert _send(client, _src_only(pdf_sha256=_sha(PDF_OTHER)))["src"] == PDF_DIFFERS
    assert set(objects) == {("test-bucket", f"{px_id}v1.pdf")}

    assert _send(client, _src_only())["src"] == "stored"
    assert objects[("test-bucket", f"{px_id}v1.tex")] == (TEX_A, "text/plain; charset=utf-8")
    assert objects[("test-bucket", f"{px_id}v1.pdf")] == (PDF, "application/pdf")
    row = _source_rows(app, px_id)[0]
    assert row["object_url"] == f"https://storage.googleapis.com/test-bucket/{px_id}v1.tex"
    assert client.get(f"/src/{px_id}").data == TEX_A


# ---------------------------------------------------------------------------
# Selection of the path: "src_only"
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("entry", [
    _paper(src_only=False),
    _paper(src_only=False, pdf_sha256="not a digest", version="ignored"),
    _paper(pdf_sha256=_sha(PDF_OTHER), version=7),
])
def test_false_or_absent_src_only_is_an_ordinary_entry(app, client, entry):
    """The fields of a source-only entry mean nothing on the ordinary path."""
    row = _send(client, entry)
    assert (row["status"], row["action"], row["version"], row["src"]) == ("ok", "new", 1, "none")

    # The unchanged resubmission compares the PDF that is sent, not the field.
    again = _send(client, {**entry, "src": _b64(TEX_A)})
    assert (again["action"], again["version"], again["src"]) == ("unchanged", 1, "stored")
    assert len(_paper_tables(app)["papers"]) == 1


@pytest.mark.parametrize("value", ["true", "false", "yes", 1, 0, 1.0, None, [], [True], {}])
def test_other_src_only_values_are_an_error(app, client, value):
    """A complete ordinary entry is not ingested when "src_only" is neither
    true nor false."""
    row = _send(client, _paper(src_only=value, src=_b64(TEX_A), pdf_sha256=_sha(PDF)))
    assert row == {
        "slug": "tex-paper", "status": "error",
        "error": "'src_only' must be true or false",
    }
    assert _paper_tables(app) == {table: [] for table in PAPER_TABLES}
    assert _source_rows(app) == []


def test_bad_src_only_without_slug_carries_the_index(client):
    resp = _post_json(client, {"papers": [
        _paper(slug="ok-paper"),
        _without(_paper(src_only="true"), "slug"),
    ]})
    results = resp.get_json()["results"]
    assert results[0]["status"] == "ok"
    assert results[1] == {
        "index": 1, "slug": None, "status": "error",
        "error": "'src_only' must be true or false",
    }


@pytest.mark.parametrize("multipart", [False, True])
def test_entries_that_are_not_objects_are_error_rows(app, client, multipart):
    """A string, a number, null and a list in ``papers`` each get a row with
    their index, and the paper after them is ingested."""
    manifest = {"papers": ["x", 7, None, [], _paper()]}
    if multipart:
        resp = _post_multipart(client, manifest, {"src_tex-paper": TEX_A})
    else:
        resp = _post_json(client, manifest)
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["summary"] == {"total": 5, "ok": 1, "failed": 4}
    assert data["results"][:4] == [
        {"index": i, "slug": None, "status": "error", "error": "missing or empty 'slug'"}
        for i in range(4)
    ]
    valid = data["results"][4]
    assert (valid["slug"], valid["status"], valid["action"], valid["version"]) == (
        "tex-paper", "ok", "new", 1)
    assert valid["src"] == ("stored" if multipart else "none")
    assert len(_paper_tables(app)["papers"]) == 1
    assert client.get(f"/pdf/{valid['px_id']}").data == PDF


# ---------------------------------------------------------------------------
# Required fields
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("slug", [None, "", 7])
def test_missing_or_empty_slug_is_an_error(app, client, slug):
    _publish(client)
    entry = _src_only(slug=slug) if slug is not None else _without(_src_only(), "slug")
    resp = _post_json(client, {"papers": [_paper(), entry]})
    results = resp.get_json()["results"]
    assert results[1] == {
        "index": 1, "slug": None, "status": "error",
        "error": "missing or empty 'slug'",
    }
    assert _source_rows(app) == []


@pytest.mark.parametrize("change", [
    lambda e: _without(e, "src"),
    lambda e: {**e, "src": None},
    lambda e: {**e, "src": {}},
    lambda e: {**e, "src": ""},
    lambda e: _without(e, "pdf_sha256"),
    lambda e: {**e, "pdf_sha256": None},
    lambda e: {**e, "pdf_sha256": ""},
    lambda e: {**e, "pdf_sha256": _sha(PDF)[:63]},
    lambda e: {**e, "pdf_sha256": _sha(PDF) + "0"},
    lambda e: {**e, "pdf_sha256": _sha(PDF) + "\n"},
    lambda e: {**e, "pdf_sha256": "g" + _sha(PDF)[1:]},
    lambda e: {**e, "pdf_sha256": "sha256:" + _sha(PDF)[7:]},
    lambda e: {**e, "pdf_sha256": int(_sha(PDF), 16)},
    lambda e: {**e, "pdf_sha256": [_sha(PDF)]},
    lambda e: {**e, "version": 0},
    lambda e: {**e, "version": -1},
    lambda e: {**e, "version": "1"},
    lambda e: {**e, "version": 1.0},
    lambda e: {**e, "version": True},
    lambda e: {**e, "version": None},
    lambda e: {**e, "version": [1]},
])
def test_invalid_field_is_an_error_and_attaches_nothing(app, client, monkeypatch, change):
    px_id = _publish(client)["px_id"]
    before = _paper_tables(app)
    reads = _count_stored_pdf_reads(monkeypatch)
    db_uploads = _count_db_uploads(monkeypatch)

    resp = _post_json(client, {"papers": [change(_src_only())]})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["summary"] == {"total": 1, "ok": 0, "failed": 1}
    row = data["results"][0]
    assert set(row) == {"slug", "status", "error"}
    assert (row["slug"], row["status"]) == ("tex-paper", "error")
    # Not the answer of a server without the source-only entry.
    assert not row["error"].startswith("missing required field(s)")

    assert _source_rows(app) == []
    assert _paper_tables(app) == before
    assert reads == []
    assert db_uploads == []
    assert client.get(f"/src/{px_id}").status_code == 404


def test_each_required_field_has_its_own_error(client):
    _publish(client)
    errors = [
        _send(client, _without(_src_only(), "src"))["error"],
        _send(client, _without(_src_only(), "pdf_sha256"))["error"],
        _send(client, _src_only(version=0))["error"],
    ]
    assert "'src'" in errors[0]
    assert "'pdf_sha256'" in errors[1]
    assert "'version'" in errors[2]
    assert len(set(errors)) == 3
    # The fields are checked in this order.
    assert _send(client, _without(_src_only(version=0), "src", "pdf_sha256"))["error"] == errors[0]
    assert _send(client, _without(_src_only(version=0), "pdf_sha256"))["error"] == errors[1]


def test_multipart_entry_without_a_source_part_is_an_error(app, client):
    _publish(client, slug="mp-paper")
    entry = _without(_src_only(slug="mp-paper"), "src")
    # A part for another slug, and a PDF part, do not stand for the source.
    resp = _post_multipart(client, {"papers": [entry]}, {
        "src_another-paper": TEX_A,
        "pdf_mp-paper": PDF,
    })
    row = resp.get_json()["results"][0]
    assert row["status"] == "error"
    assert "'src'" in row["error"]
    assert _source_rows(app) == []


def test_ordinary_required_fields_are_not_required(client):
    """Slug, source and digest are the whole entry."""
    _publish(client)
    row = _send(client, {
        "slug": "tex-paper", "src_only": True,
        "src": _b64(TEX_A), "pdf_sha256": _sha(PDF),
    })
    assert (row["status"], row["src"]) == ("ok", "stored")


def test_ordinary_path_answers_the_entry_with_missing_fields(app):
    """What a server without the source-only path answers: it handles the
    entry as an ordinary one. Clients tell such a server by this error."""
    entry = {
        "slug": "tex-paper", "src_only": True,
        "src": _b64(TEX_A), "pdf_sha256": _sha(PDF),
    }
    with app.test_request_context():
        row = api_papers._ingest_entry(db_service.get_db(), ORG, entry, 0, {})
    assert row == {
        "slug": "tex-paper", "status": "error",
        "error": "missing required field(s): title, authors, date, primary_category, abstract",
    }


# ---------------------------------------------------------------------------
# Lookup of the paper and its version
# ---------------------------------------------------------------------------

def test_unknown_slug_is_an_error_and_fetches_nothing(app, client, monkeypatch):
    _publish(client)
    before = _paper_tables(app)
    fetched = []
    monkeypatch.setattr(
        api_papers, "fetch_bytes",
        lambda url, timeout=30, max_bytes=None: fetched.append(url) or TEX_A,
    )
    reads = _count_stored_pdf_reads(monkeypatch)

    row = _send(client, _src_only(
        slug="never-published", src={"url": "https://example.org/paper.tex"},
    ))
    assert row == {"slug": "never-published", "status": "error", "error": NO_PAPER}
    # The paper is looked up before the source is resolved.
    assert fetched == []
    assert reads == []
    # No PX ID is assigned to the slug.
    assert _paper_tables(app) == before
    assert _source_rows(app) == []


def test_slug_with_an_id_and_no_version_is_an_error(app, client):
    """A slug keeps its PX ID when the PDF of its first version could not be
    stored; there is then no version to attach to."""
    with app.app_context():
        id_registry.get_or_assign_id(db_service.get_db(), ORG, "id-only", "2025-08-29")
    before = _paper_tables(app)

    row = _send(client, _src_only(slug="id-only"))
    assert row["status"] == "error"
    assert row["error"] == "the paper has no published version"
    row = _send(client, _src_only(slug="id-only", version=1))
    assert row["status"] == "error"
    assert row["error"] == "the paper has no version 1"
    assert _paper_tables(app) == before
    assert _source_rows(app) == []


def test_version_that_does_not_exist_is_an_error(app, client):
    px_id = _publish(client)["px_id"]
    row = _send(client, _src_only(version=2))
    assert row == {
        "slug": "tex-paper", "status": "error",
        "error": "the paper has no version 2",
    }
    assert _source_rows(app) == []
    assert client.get(f"/src/{px_id}").status_code == 404


def test_source_for_an_older_version(app, client):
    """The entry can name a superseded version, which a resubmission of the
    paper can no longer reach."""
    px_id = _publish(client)["px_id"]
    v2 = _publish(client, abstract="A revised abstract after review.", pdf=_b64(PDF_OTHER))
    assert (v2["px_id"], v2["action"], v2["version"]) == (px_id, "updated", 2)
    before = _paper_tables(app)

    # Without "version" the entry is for the current version, whose PDF is
    # PDF_OTHER.
    assert _send(client, _src_only())["src"] == PDF_DIFFERS
    # Version 1 has PDF, not PDF_OTHER.
    row = _send(client, _src_only(version=1, pdf_sha256=_sha(PDF_OTHER)))
    assert (row["version"], row["src"]) == (1, PDF_DIFFERS)
    assert _source_rows(app, px_id) == []

    row = _send(client, _src_only(version=1))
    assert row == {
        "slug": "tex-paper", "status": "ok", "px_id": px_id, "version": 1,
        "action": "unchanged", "citations_count": 0, "src": "stored",
    }
    assert [r["version"] for r in _source_rows(app, px_id)] == [1]
    assert client.get(f"/src/{px_id}v1").data == TEX_A
    # The current version has no source, and stays the current one.
    assert client.get(f"/src/{px_id}").status_code == 404
    assert client.get(f"/src/{px_id}v2").status_code == 404
    assert f'<a href="/src/{px_id}v1">TeX Source</a>' in client.get(
        f"/abs/{px_id}v1").get_data(as_text=True)
    assert "TeX Source" not in client.get(f"/abs/{px_id}").get_data(as_text=True)
    assert _paper_tables(app) == before

    # The current version, named or not.
    row = _send(client, _src_only(version=2, src=_b64(TEX_B), pdf_sha256=_sha(PDF_OTHER)))
    assert (row["version"], row["src"]) == (2, "stored")
    row = _send(client, _src_only(src=_b64(TEX_B), pdf_sha256=_sha(PDF_OTHER)))
    assert (row["version"], row["src"]) == (2, "kept")
    assert client.get(f"/src/{px_id}").data == TEX_B
    assert client.get(f"/src/{px_id}v1").data == TEX_A
    assert _paper_tables(app) == before


@pytest.mark.parametrize("second_token, second_slug", [
    (TOKEN, "second"),         # two papers of one organisation
    (OTHER_TOKEN, "first"),    # two organisations, one slug
    (OTHER_TOKEN, "second"),   # two organisations, two slugs
])
def test_version_is_looked_up_inside_the_paper(app, client, second_token, second_slug):
    """Both papers have a version 1 with the same PDF. The entry names
    version 1 of the paper published second and reaches that paper only."""
    first = _publish(client, slug="first", token=TOKEN)["px_id"]
    second = _publish(
        client, slug=second_slug, token=second_token, title="The second paper",
    )["px_id"]
    assert first != second
    before = _paper_tables(app)

    row = _send(client, _src_only(slug=second_slug, version=1), token=second_token)
    assert row == {
        "slug": second_slug, "status": "ok", "px_id": second, "version": 1,
        "action": "unchanged", "citations_count": 0, "src": "stored",
    }
    assert [(r["px_id"], r["version"]) for r in _source_rows(app)] == [(second, 1)]
    assert client.get(f"/src/{second}v1").data == TEX_A
    assert client.get(f"/src/{first}").status_code == 404
    assert client.get(f"/src/{first}v1").status_code == 404
    assert _paper_tables(app) == before


@pytest.mark.parametrize("version", [2 ** 63, 2 ** 63 + 1, 2 ** 70, 10 ** 40])
def test_version_above_the_database_integer_range_is_no_version(
    app, client, monkeypatch, version,
):
    """SQLite integers end at 2**63 - 1. A larger version is answered as a
    version the paper does not have, after the lookup of the paper's id and
    without a statement on the papers table."""
    px_id = _publish(client)["px_id"]
    before = _paper_tables(app)
    statements: list = []

    class RecordingConnection(sqlite3.Connection):
        def execute(self, sql, *args):
            statements.append(sql)
            return super().execute(sql, *args)

    def connect():
        conn = sqlite3.connect(db_service._DB_PATH, factory=RecordingConnection)
        conn.row_factory = sqlite3.Row
        return conn

    with monkeypatch.context() as patch:
        patch.setattr(db_service, "_connect", connect)
        row = _send(client, _src_only(version=version))
        assert row == {
            "slug": "tex-paper", "status": "error",
            "error": f"the paper has no version {version}",
        }
        assert len(statements) == 1 and "id_registry" in statements[0]

        # An unknown slug is answered as such whatever the version is.
        statements.clear()
        row = _send(client, _src_only(slug="never-published", version=version))
        assert row == {
            "slug": "never-published", "status": "error",
            "error": "no paper is published under this slug by this organisation",
        }
        statements.clear()

        # The largest version that is looked up in the database.
        row = _send(client, _src_only(version=2 ** 63 - 1))
        assert row == {
            "slug": "tex-paper", "status": "error",
            "error": f"the paper has no version {2 ** 63 - 1}",
        }
        assert len(statements) == 2

    assert _source_rows(app) == []
    assert _paper_tables(app) == before
    assert client.get(f"/src/{px_id}").status_code == 404


# ---------------------------------------------------------------------------
# Organisations
# ---------------------------------------------------------------------------

def test_slug_of_another_organisation_is_no_paper(app, client, monkeypatch):
    px_id = _publish(client, slug="theirs", token=TOKEN)["px_id"]
    before = _paper_tables(app)
    reads = _count_stored_pdf_reads(monkeypatch)

    row = _send(client, _src_only(slug="theirs"), token=OTHER_TOKEN)
    assert row == {"slug": "theirs", "status": "error", "error": NO_PAPER}
    # The answer for a slug that no organisation uses is the same.
    unused = _send(client, _src_only(slug="unused"), token=OTHER_TOKEN)
    assert _without(unused, "slug") == _without(row, "slug")

    assert reads == []
    assert _source_rows(app) == []
    assert _paper_tables(app) == before
    assert client.get(f"/src/{px_id}").status_code == 404

    # The organisation that published it can attach the source.
    assert _send(client, _src_only(slug="theirs"), token=TOKEN)["src"] == "stored"


def test_same_slug_in_two_organisations_attaches_to_the_callers_paper(app, client):
    mine = _publish(client, slug="shared", token=TOKEN)["px_id"]
    theirs = _publish(client, slug="shared", token=OTHER_TOKEN, pdf=_b64(PDF_OTHER))["px_id"]
    assert mine != theirs

    # The digest of the other organisation's PDF does not reach its paper.
    row = _send(client, _src_only(slug="shared", pdf_sha256=_sha(PDF_OTHER)), token=TOKEN)
    assert (row["px_id"], row["src"]) == (mine, PDF_DIFFERS)
    assert _source_rows(app) == []

    row = _send(client, _src_only(slug="shared", src=_b64(TEX_B), pdf_sha256=_sha(PDF_OTHER)),
                token=OTHER_TOKEN)
    assert (row["px_id"], row["src"]) == (theirs, "stored")
    assert [r["px_id"] for r in _source_rows(app)] == [theirs]
    assert client.get(f"/src/{theirs}").data == TEX_B
    assert client.get(f"/src/{mine}").status_code == 404


# ---------------------------------------------------------------------------
# Rejected sources
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("spec", [
    {"base64": "abc"},                         # incorrect padding
    {"url": "https://example.org/gone.tex"},   # fetch fails
    {"url": "file:///etc/hosts"},              # not fetched
    {"multipart": True},                       # announced, no part sent
    "not-an-object",
    _b64(b"caf\xe9 in Latin-1"),
    _b64(b"\\documentclass{article}\x00"),
    _b64(PDF + b"\xe2\xe3\xcf\xd3\n"),         # a PDF sent as source
])
def test_unusable_source_is_rejected_in_an_ok_row(app, client, monkeypatch, spec):
    px_id = _publish(client)["px_id"]
    before = _paper_tables(app)
    reads = _count_stored_pdf_reads(monkeypatch)
    db_uploads = _count_db_uploads(monkeypatch)
    if isinstance(spec, dict) and spec.get("url", "").startswith("https:"):
        monkeypatch.setattr(
            api_papers, "fetch_bytes", lambda url, timeout=30, max_bytes=None: None
        )

    resp = _post_json(client, {"papers": [_src_only(src=spec)]})
    data = resp.get_json()
    assert data["summary"] == {"total": 1, "ok": 1, "failed": 0}
    row = data["results"][0]
    assert _without(row, "src") == {
        "slug": "tex-paper", "status": "ok", "px_id": px_id, "version": 1,
        "action": "unchanged", "citations_count": 0,
    }
    assert row["src"].startswith("rejected: ")
    assert _source_rows(app) == []
    assert _paper_tables(app) == before
    assert reads == []
    assert db_uploads == []


def test_oversized_source_is_rejected(app, client):
    _publish(client)
    app.config["SRC_MAX_BYTES"] = 32
    row = _send(client, _src_only(src=_b64(b"%" * 33)))
    assert row["status"] == "ok"
    assert row["src"].startswith("rejected: ")
    assert "32" in row["src"]
    assert _source_rows(app) == []
    assert _send(client, _src_only(src=_b64(b"%" * 32)))["src"] == "stored"


def test_empty_multipart_source_part_is_rejected(app, client):
    _publish(client, slug="mp-paper")
    entry = _without(_src_only(slug="mp-paper"), "src")
    resp = _post_multipart(client, {"papers": [entry]}, {"src_mp-paper": b""})
    row = resp.get_json()["results"][0]
    assert row["status"] == "ok"
    assert row["src"].startswith("rejected: ")
    assert _source_rows(app) == []


# ---------------------------------------------------------------------------
# A version that already has a source
# ---------------------------------------------------------------------------

def test_second_identical_request_is_kept_and_reads_no_stored_pdf(app, client, monkeypatch):
    px_id = _publish(client)["px_id"]
    reads = _count_stored_pdf_reads(monkeypatch)

    first = _post_json(client, {"papers": [_src_only()]}).get_json()
    assert first["results"][0]["src"] == "stored"
    assert len(reads) == 1

    second = _post_json(client, {"papers": [_src_only()]}).get_json()
    assert second["results"][0] == {**first["results"][0], "src": "kept"}
    assert second["summary"] == {"total": 1, "ok": 1, "failed": 0}
    assert len(reads) == 1

    rows = _source_rows(app, px_id)
    assert len(rows) == 1
    assert client.get(f"/src/{px_id}").data == TEX_A


def test_stored_source_is_not_replaced(app, client, monkeypatch):
    px_id = _publish(client, src=_b64(TEX_A))["px_id"]
    reads = _count_stored_pdf_reads(monkeypatch)

    # Another source, another format, and a digest that is not the stored
    # PDF's: the version has a source, so nothing is compared.
    assert _send(client, _src_only(src=_b64(TEX_B)))["src"] == "kept"
    assert _send(client, _src_only(src=_b64(_tar_gz({"main.tex": TEX_B}))))["src"] == "kept"
    assert _send(client, _src_only(pdf_sha256=_sha(PDF_OTHER)))["src"] == "kept"
    assert reads == []

    rows = _source_rows(app, px_id)
    assert [(r["format"], r["sha256"]) for r in rows] == [("tex", _sha(TEX_A))]
    assert client.get(f"/src/{px_id}").data == TEX_A


# ---------------------------------------------------------------------------
# Comparison with the stored PDF
# ---------------------------------------------------------------------------

def test_digest_of_another_pdf_is_rejected(app, client, tmp_path):
    px_id = _publish(client)["px_id"]
    before = _paper_tables(app)

    row = _send(client, _src_only(pdf_sha256=_sha(PDF_OTHER)))
    assert row == {
        "slug": "tex-paper", "status": "ok", "px_id": px_id, "version": 1,
        "action": "unchanged", "citations_count": 0, "src": PDF_DIFFERS,
    }
    assert _source_rows(app) == []
    assert sorted(p.name for p in (tmp_path / "pdfs").iterdir()) == [f"{px_id}v1.pdf"]
    assert client.get(f"/src/{px_id}").status_code == 404
    assert "TeX Source" not in client.get(f"/abs/{px_id}").get_data(as_text=True)
    assert _paper_tables(app) == before

    # The rejection leaves the version open for the source of the stored PDF.
    assert _send(client, _src_only())["src"] == "stored"
    assert client.get(f"/src/{px_id}").data == TEX_A


@pytest.mark.parametrize("position", [0, 31, 63])
def test_digest_that_differs_in_one_digit_is_rejected(app, client, position):
    """The 64 digits are all compared: the first, one in the middle, the last."""
    px_id = _publish(client)["px_id"]
    digest = _sha(PDF)
    changed = "0" if digest[position] != "0" else "1"
    digest = digest[:position] + changed + digest[position + 1:]
    assert len(digest) == 64 and digest != _sha(PDF)

    row = _send(client, _src_only(pdf_sha256=digest))
    assert (row["status"], row["version"], row["src"]) == ("ok", 1, PDF_DIFFERS)
    assert _source_rows(app) == []
    assert client.get(f"/src/{px_id}").status_code == 404


def test_stored_pdf_that_is_gone_cannot_be_compared(app, client, tmp_path):
    px_id = _publish(client)["px_id"]
    (tmp_path / "pdfs" / f"{px_id}v1.pdf").unlink()

    row = _send(client, _src_only())
    assert (row["status"], row["version"], row["src"]) == ("ok", 1, PDF_NOT_COMPARED)
    assert _source_rows(app) == []
    assert list((tmp_path / "pdfs").iterdir()) == []


def test_version_without_stored_pdf_cannot_be_compared(app, client, monkeypatch):
    app.config["PDF_LOCAL_DIR"] = ""  # no destination: the version has no pdf_url
    assert _publish(client)["action"] == "new"
    app.config["PDF_LOCAL_DIR"] = str(Path(app.config["PX_DATABASE_PATH"]).parent / "pdfs")
    reads = _count_stored_pdf_reads(monkeypatch)

    row = _send(client, _src_only())
    assert (row["status"], row["src"]) == ("ok", PDF_NOT_COMPARED)
    assert reads == []
    assert _source_rows(app) == []


# ---------------------------------------------------------------------------
# Storage and database failures
# ---------------------------------------------------------------------------

def test_storage_failure_is_reported_and_leaves_no_row(app, client, monkeypatch):
    px_id = _publish(client)["px_id"]
    db_uploads = _count_db_uploads(monkeypatch)
    with monkeypatch.context() as patch:
        patch.setattr(ingest, "_store_object", lambda *args, **kwargs: "")
        row = _send(client, _src_only())
    assert row["status"] == "ok"
    assert row["src"] == "rejected: storage failed"
    assert _source_rows(app) == []
    assert db_uploads == []
    assert client.get(f"/src/{px_id}").status_code == 404

    # No claim is left on the version.
    assert _send(client, _src_only())["src"] == "stored"
    assert db_uploads == [1]


@pytest.mark.parametrize("statement", [
    "INSERT INTO paper_sources",   # the claim of the row, before the upload
    "UPDATE paper_sources",        # the write of object_url, after the upload
])
def test_database_failure_is_reported_and_leaves_no_row(
    app, client, tmp_path, monkeypatch, statement,
):
    px_id = _publish(client)["px_id"]
    before = _paper_tables(app)

    class FailingConnection(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql.startswith(statement):
                raise sqlite3.OperationalError("disk I/O error")
            return super().execute(sql, *args)

    def connect():
        conn = sqlite3.connect(db_service._DB_PATH, factory=FailingConnection)
        conn.row_factory = sqlite3.Row
        return conn

    with monkeypatch.context() as patch:
        patch.setattr(db_service, "_connect", connect)
        row = _send(client, _src_only())
    assert row["status"] == "ok"
    assert row["src"] == "rejected: database error"
    assert _source_rows(app) == []
    assert _paper_tables(app) == before
    if statement.startswith("INSERT"):
        # Nothing is uploaded for a version that could not be claimed.
        assert not (tmp_path / "pdfs" / f"{px_id}v1.tex").exists()
    assert client.get(f"/src/{px_id}").status_code == 404


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

def test_exception_is_an_error_row_and_is_rolled_back(app, client, monkeypatch):
    """A statement the failed entry left uncommitted is not committed by the
    next entry of the request."""
    px_id = _publish(client)["px_id"]

    def claim_then_fail(conn, *, px_id, version, **kwargs):
        conn.execute(
            "INSERT INTO paper_sources "
            "(px_id, version, format, object_url, sha256, size_bytes) "
            "VALUES (?, ?, 'tex', '', '', 0)",
            (px_id, version),
        )
        assert conn.in_transaction
        raise RuntimeError("boom")

    monkeypatch.setattr(api_papers, "attach_source_to_version", claim_then_fail)
    resp = _post_json(client, {"papers": [
        _src_only(),
        _paper(slug="next-paper", title="The next paper"),
    ]})
    data = resp.get_json()
    assert data["summary"] == {"total": 2, "ok": 1, "failed": 1}
    assert data["results"][0] == {
        "slug": "tex-paper", "status": "error",
        "error": "attaching the source failed: boom",
    }
    assert data["results"][1]["status"] == "ok"
    assert data["results"][1]["action"] == "new"

    assert _source_rows(app) == []
    assert client.get(f"/src/{px_id}").status_code == 404


def test_exception_while_resolving_the_source_is_an_error_row(app, client, monkeypatch):
    """The source of the entry is resolved inside the same guard as the
    storage: an exception there is an error row and the next entry, an
    ordinary one, is ingested."""
    px_id = _publish(client)["px_id"]
    before = _paper_tables(app)
    real_resolve = api_papers._resolve_source

    def resolve(spec, slug, files_by_slug):
        if slug == "tex-paper":
            raise RuntimeError("boom")
        return real_resolve(spec, slug, files_by_slug)

    monkeypatch.setattr(api_papers, "_resolve_source", resolve)
    resp = _post_json(client, {"papers": [
        _src_only(),
        _paper(slug="next-paper", title="The next paper", src=_b64(TEX_B)),
    ]})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["summary"] == {"total": 2, "ok": 1, "failed": 1}
    assert data["results"][0] == {
        "slug": "tex-paper", "status": "error",
        "error": "attaching the source failed: boom",
    }
    following = data["results"][1]
    assert (following["status"], following["action"], following["src"]) == (
        "ok", "new", "stored")

    tables = _paper_tables(app)
    assert tables["papers"][:1] == before["papers"]
    assert len(tables["papers"]) == 2
    assert [r["px_id"] for r in _source_rows(app)] == [following["px_id"]]
    assert client.get(f"/src/{px_id}").status_code == 404
    assert client.get(f"/src/{following['px_id']}").data == TEX_B


def test_version_too_large_for_the_database_is_an_error_row(app, client):
    _publish(client)
    resp = _post_json(client, {"papers": [
        _src_only(version=2 ** 70),
        _src_only(),
    ]})
    results = resp.get_json()["results"]
    assert results[0] == {
        "slug": "tex-paper", "status": "error",
        "error": f"the paper has no version {2 ** 70}",
    }
    assert results[1]["src"] == "stored"


# ---------------------------------------------------------------------------
# Mixed requests
# ---------------------------------------------------------------------------

def test_json_request_mixes_ordinary_and_source_only_entries(app, client, monkeypatch):
    px_id = _publish(client, slug="published")["px_id"]
    db_uploads = _count_db_uploads(monkeypatch)

    resp = _post_json(client, {"papers": [
        _paper(slug="before", title="The paper before", src=_b64(TEX_B)),
        _src_only(slug="published"),
        _paper(slug="after", title="The paper after"),
        _src_only(slug="never-published"),
        # A paper created earlier in the same request.
        _src_only(slug="after", src=_b64(TEX_B)),
    ]})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["summary"] == {"total": 5, "ok": 4, "failed": 1}
    before, attached, after, unknown, same_request = data["results"]

    assert (before["slug"], before["action"], before["version"], before["src"]) == (
        "before", "new", 1, "stored")
    assert attached == {
        "slug": "published", "status": "ok", "px_id": px_id, "version": 1,
        "action": "unchanged", "citations_count": 0, "src": "stored",
    }
    assert (after["slug"], after["action"], after["version"], after["src"]) == (
        "after", "new", 1, "none")
    assert unknown == {"slug": "never-published", "status": "error", "error": NO_PAPER}
    assert (same_request["px_id"], same_request["action"], same_request["src"]) == (
        after["px_id"], "unchanged", "stored")
    assert len({before["px_id"], px_id, after["px_id"]}) == 3

    tables = _paper_tables(app)
    assert len(tables["papers"]) == 3
    assert len(tables["id_registry"]) == 3
    assert client.get(f"/src/{before['px_id']}").data == TEX_B
    assert client.get(f"/src/{px_id}").data == TEX_A
    assert client.get(f"/src/{after['px_id']}").data == TEX_B
    assert db_uploads == [1]


def test_multipart_request_mixes_ordinary_and_source_only_entries(app, client):
    px_id = _publish(client, slug="published")["px_id"]

    manifest = {"papers": [
        _without(_paper(slug="before", title="The paper before"), "pdf"),
        _without(_src_only(slug="published"), "src"),
        _without(_paper(slug="after", title="The paper after"), "pdf"),
    ]}
    resp = _post_multipart(client, manifest, {
        "pdf_before": PDF,
        "src_before": TEX_B,
        "src_published": TEX_A,
        # A PDF part for the source-only entry is ignored.
        "pdf_published": PDF_OTHER,
        "pdf_after": PDF_OTHER,
    })
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["summary"] == {"total": 3, "ok": 3, "failed": 0}
    before, attached, after = data["results"]
    assert (before["action"], before["src"]) == ("new", "stored")
    assert attached == {
        "slug": "published", "status": "ok", "px_id": px_id, "version": 1,
        "action": "unchanged", "citations_count": 0, "src": "stored",
    }
    assert (after["action"], after["src"]) == ("new", "none")

    assert len(_paper_tables(app)["papers"]) == 3
    assert client.get(f"/src/{px_id}").data == TEX_A
    assert client.get(f"/pdf/{px_id}").data == PDF
    assert client.get(f"/src/{before['px_id']}").data == TEX_B
    assert client.get(f"/pdf/{after['px_id']}").data == PDF_OTHER


# ---------------------------------------------------------------------------
# A multipart src part and several entries with its slug
# ---------------------------------------------------------------------------
#
# A part is named by slug only. When several entries of a request have the
# slug of a part src_<slug>, the server cannot tell which entry the part is
# for, and takes no source from any of them.

SHARED = "sh-paper"
SHARED_PART = f"the part src_{SHARED} is shared by several entries of the request"
SHARED_PART_ERROR = {
    "slug": SHARED, "status": "error",
    "error": f"{SHARED_PART}; send these entries in separate requests or as JSON",
}
TEX_C = b"\\documentclass{article}\n\\begin{document}\nSource C\n\\end{document}\n"
REVISED = "A revised abstract after review."


def _publish_two_versions(client, slug: str = SHARED) -> str:
    """Version 1 with PDF and version 2, the current one, with PDF_OTHER.
    Neither has a source."""
    px_id = _publish(client, slug=slug)["px_id"]
    v2 = _publish(client, slug=slug, abstract=REVISED, pdf=_b64(PDF_OTHER))
    assert (v2["px_id"], v2["action"], v2["version"]) == (px_id, "updated", 2)
    return px_id


def _for_v1(slug: str = SHARED) -> dict:
    """Source-only entry: TEX_A for version 1."""
    return _src_only(slug=slug, version=1)


def _for_v2(slug: str = SHARED) -> dict:
    """Source-only entry: TEX_B for version 2."""
    return _src_only(slug=slug, version=2, src=_b64(TEX_B), pdf_sha256=_sha(PDF_OTHER))


def _assert_no_source(app, client, tmp_path, px_id: str, versions: int) -> None:
    assert _source_rows(app) == []
    assert client.get(f"/src/{px_id}").status_code == 404
    for version in range(1, versions + 1):
        assert client.get(f"/src/{px_id}v{version}").status_code == 404
    assert sorted(p.name for p in (tmp_path / "pdfs").iterdir()) == [
        f"{px_id}v{version}.pdf" for version in range(1, versions + 1)
    ]


# Entries for versions 1 and 2, and the parts sent with them.
TWO_SOURCE_ONLY_ENTRIES = {
    "one part, the other entry has an inline src": (
        [_without(_for_v1(), "src"), _for_v2()],
        [(f"src_{SHARED}", TEX_A)],
    ),
    "one part, no inline src": (
        [_without(_for_v1(), "src"), _without(_for_v2(), "src")],
        [(f"src_{SHARED}", TEX_A)],
    ),
    "one part, both entries have an inline src": (
        [_for_v1(), _for_v2()],
        [(f"src_{SHARED}", TEX_C)],
    ),
    "two parts with one name": (
        [_without(_for_v1(), "src"), _without(_for_v2(), "src")],
        [(f"src_{SHARED}", TEX_A), (f"src_{SHARED}", TEX_B)],
    ),
    "two parts with one name, announced in the manifest": (
        [{**_for_v1(), "src": {"multipart": True}}, {**_for_v2(), "src": {"multipart": True}}],
        [(f"src_{SHARED}", TEX_A), (f"src_{SHARED}", TEX_B)],
    ),
}


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("shape", list(TWO_SOURCE_ONLY_ENTRIES))
def test_src_part_shared_by_two_source_only_entries_is_not_used(
    app, client, tmp_path, monkeypatch, shape, reverse,
):
    px_id = _publish_two_versions(client)
    before = _paper_tables(app)
    entries, parts = TWO_SOURCE_ONLY_ENTRIES[shape]
    json_entries = [_for_v1(), _for_v2()]
    if reverse:
        entries, parts, json_entries = entries[::-1], parts[::-1], json_entries[::-1]

    with monkeypatch.context() as patch:
        reads = _count_stored_pdf_reads(patch)
        db_uploads = _count_db_uploads(patch)
        resp = _post_multipart(client, {"papers": entries}, parts)
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["summary"] == {"total": 2, "ok": 0, "failed": 2}
        assert data["results"] == [SHARED_PART_ERROR, SHARED_PART_ERROR]
        assert reads == []
        assert db_uploads == []
    _assert_no_source(app, client, tmp_path, px_id, versions=2)
    assert _paper_tables(app) == before

    # The same two entries as JSON, each with its own source.
    resp = _post_json(client, {"papers": json_entries})
    assert [(r["status"], r["src"]) for r in resp.get_json()["results"]] == [
        ("ok", "stored"), ("ok", "stored"),
    ]
    assert client.get(f"/src/{px_id}v1").data == TEX_A
    assert client.get(f"/src/{px_id}v2").data == TEX_B
    assert client.get(f"/src/{px_id}").data == TEX_B
    assert _paper_tables(app) == before


def _new_version(**overrides) -> dict:
    """Ordinary entry that publishes version 2 of the paper of ``_publish``
    under SHARED; its PDF comes as the part ``pdf_<slug>``."""
    return _without(_paper(slug=SHARED, abstract=REVISED, **overrides), "pdf")


# An ordinary entry that creates version 2, a source-only entry for version 1
# and the source part sent with them.
ORDINARY_AND_SOURCE_ONLY_ENTRIES = {
    "no inline src": (
        _new_version(), _without(_for_v1(), "src"), TEX_A,
    ),
    "the source-only entry has an inline src": (
        _new_version(), _for_v1(), TEX_B,
    ),
    "the ordinary entry has an inline src": (
        _new_version(src=_b64(TEX_B)), _without(_for_v1(), "src"), TEX_A,
    ),
    "both entries have an inline src": (
        _new_version(src=_b64(TEX_B)), _for_v1(), TEX_C,
    ),
    "both entries announce the part": (
        _new_version(src={"multipart": True}),
        {**_for_v1(), "src": {"multipart": True}},
        TEX_A,
    ),
}


@pytest.mark.parametrize("source_only_first", [False, True])
@pytest.mark.parametrize("shape", list(ORDINARY_AND_SOURCE_ONLY_ENTRIES))
def test_src_part_shared_by_an_ordinary_and_a_source_only_entry_is_not_used(
    app, client, tmp_path, shape, source_only_first,
):
    """The ordinary entry is ingested without a source, with the PDF and the
    bib of its parts; the source-only entry is an error row."""
    px_id = _publish(client, slug=SHARED)["px_id"]
    ordinary, source_only, part = ORDINARY_AND_SOURCE_ONLY_ENTRIES[shape]
    entries = [source_only, ordinary] if source_only_first else [ordinary, source_only]

    resp = _post_multipart(client, {"papers": entries}, {
        f"pdf_{SHARED}": PDF_OTHER,
        f"bib_{SHARED}": BIB,
        f"src_{SHARED}": part,
    })
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["summary"] == {"total": 2, "ok": 1, "failed": 1}
    rows = data["results"][::-1] if source_only_first else data["results"]
    assert rows[0] == {
        "slug": SHARED, "status": "ok", "px_id": px_id, "version": 2,
        "action": "updated", "citations_count": 1,
        "src": f"rejected: {SHARED_PART}",
    }
    assert rows[1] == SHARED_PART_ERROR

    _assert_no_source(app, client, tmp_path, px_id, versions=2)
    assert client.get(f"/pdf/{px_id}v1").data == PDF
    assert client.get(f"/pdf/{px_id}v2").data == PDF_OTHER
    tables = _paper_tables(app)
    assert len(tables["papers"]) == 2
    assert len(tables["id_registry"]) == 1

    # Both versions are still open for their sources: sent as JSON, the
    # source-only entry and the resubmitted ordinary one store their own.
    resp = _post_json(client, {"papers": [
        _for_v1(),
        _paper(slug=SHARED, abstract=REVISED, pdf=_b64(PDF_OTHER), src=_b64(TEX_B)),
    ]})
    assert [(r["version"], r["action"], r["src"]) for r in resp.get_json()["results"]] == [
        (1, "unchanged", "stored"), (2, "unchanged", "stored"),
    ]
    assert client.get(f"/src/{px_id}v1").data == TEX_A
    assert client.get(f"/src/{px_id}v2").data == TEX_B
    assert _paper_tables(app)["papers"] == tables["papers"]


@pytest.mark.parametrize("source_only_first", [False, True])
def test_json_request_with_an_ordinary_and_a_source_only_entry_for_one_slug(
    app, client, source_only_first,
):
    """In JSON each entry carries its own source: the new version gets the
    ordinary entry's, version 1 the source-only entry's."""
    px_id = _publish(client, slug=SHARED)["px_id"]
    ordinary = _paper(slug=SHARED, abstract=REVISED, pdf=_b64(PDF_OTHER), src=_b64(TEX_B))
    entries = [_for_v1(), ordinary] if source_only_first else [ordinary, _for_v1()]

    resp = _post_json(client, {"papers": entries})
    data = resp.get_json()
    assert data["summary"] == {"total": 2, "ok": 2, "failed": 0}
    rows = data["results"][::-1] if source_only_first else data["results"]
    assert (rows[0]["version"], rows[0]["action"], rows[0]["src"]) == (2, "updated", "stored")
    assert (rows[1]["version"], rows[1]["action"], rows[1]["src"]) == (1, "unchanged", "stored")

    assert [(r["version"], r["sha256"]) for r in _source_rows(app, px_id)] == [
        (1, _sha(TEX_A)), (2, _sha(TEX_B)),
    ]
    assert client.get(f"/src/{px_id}v1").data == TEX_A
    assert client.get(f"/src/{px_id}v2").data == TEX_B
    assert client.get(f"/src/{px_id}").data == TEX_B


def test_src_part_of_a_slug_with_one_entry_is_used_next_to_a_shared_one(app, client, tmp_path):
    """Only the entries with the slug of the shared part are refused."""
    shared = _publish_two_versions(client)
    single = _publish(client, slug="single", title="A paper with one entry")["px_id"]

    resp = _post_multipart(client, {"papers": [
        _without(_for_v1(), "src"),
        _without(_src_only(slug="single"), "src"),
        _without(_for_v2(), "src"),
    ]}, {f"src_{SHARED}": TEX_A, "src_single": TEX_C})
    data = resp.get_json()
    assert data["summary"] == {"total": 3, "ok": 1, "failed": 2}
    assert data["results"][0] == SHARED_PART_ERROR
    assert (data["results"][1]["px_id"], data["results"][1]["src"]) == (single, "stored")
    assert data["results"][2] == SHARED_PART_ERROR

    assert [r["px_id"] for r in _source_rows(app)] == [single]
    assert client.get(f"/src/{single}").data == TEX_C
    assert client.get(f"/src/{shared}v1").status_code == 404
    assert client.get(f"/src/{shared}v2").status_code == 404


def test_entries_with_one_slug_and_no_src_part_use_their_inline_sources(app, client):
    """Without a part src_<slug>, entries that share a slug are handled as in
    a JSON request, whatever other parts the request has."""
    px_id = _publish_two_versions(client)

    resp = _post_multipart(client, {"papers": [_for_v2(), _for_v1()]}, {
        "src_another-paper": TEX_C,
        f"pdf_{SHARED}": PDF,
        f"bib_{SHARED}": BIB,
    })
    data = resp.get_json()
    assert data["summary"] == {"total": 2, "ok": 2, "failed": 0}
    assert [(r["version"], r["src"]) for r in data["results"]] == [
        (2, "stored"), (1, "stored"),
    ]
    assert client.get(f"/src/{px_id}v1").data == TEX_A
    assert client.get(f"/src/{px_id}v2").data == TEX_B


def test_slug_that_is_not_a_string_does_not_share_a_part(app, client):
    """Entries without a usable slug are not counted for a part: the one
    entry with the slug of the part gets it."""
    px_id = _publish(client, slug=SHARED)["px_id"]

    resp = _post_multipart(client, {"papers": [
        {"slug": [SHARED], "src_only": True},
        {"slug": {SHARED: 1}},
        SHARED,
        None,
        _without(_src_only(slug=SHARED), "src"),
    ]}, {f"src_{SHARED}": TEX_A})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["summary"] == {"total": 5, "ok": 1, "failed": 4}
    assert data["results"][:4] == [
        {"index": i, "slug": None, "status": "error", "error": "missing or empty 'slug'"}
        for i in range(4)
    ]
    assert data["results"][4]["src"] == "stored"
    assert client.get(f"/src/{px_id}").data == TEX_A


def test_part_takes_precedence_over_an_inline_object(app, client):
    """One entry with both a part and an inline object for the same artifact:
    the part is used, for the source of a source-only entry as for the PDF,
    the bib and the source of an ordinary one."""
    published = _publish(client, slug="published")["px_id"]

    resp = _post_multipart(client, {"papers": [
        _src_only(slug="published", src=_b64(TEX_B)),
        _paper(
            slug="new-paper", title="A new paper",
            pdf=_b64(PDF), bib=_b64(BIB), src=_b64(TEX_B),
        ),
    ]}, {
        "src_published": TEX_A,
        "pdf_new-paper": PDF_OTHER,
        "bib_new-paper": BIB_OTHER,
        "src_new-paper": TEX_C,
    })
    data = resp.get_json()
    assert data["summary"] == {"total": 2, "ok": 2, "failed": 0}
    attached, new = data["results"]
    assert (attached["px_id"], attached["src"]) == (published, "stored")
    assert (new["action"], new["citations_count"], new["src"]) == ("new", 1, "stored")

    assert client.get(f"/src/{published}").data == TEX_A
    assert client.get(f"/src/{new['px_id']}").data == TEX_C
    assert client.get(f"/pdf/{new['px_id']}").data == PDF_OTHER
    with app.app_context():
        cited = db_service.get_db().execute(
            "SELECT arxiv_id FROM citations WHERE citing_px_id = ?", (new["px_id"],),
        ).fetchall()
    assert [r["arxiv_id"] for r in cited] == ["1711.05277"]


# ---------------------------------------------------------------------------
# DB upload to GCS
# ---------------------------------------------------------------------------

def test_database_is_uploaded_only_when_a_source_is_stored(app, client, monkeypatch):
    _publish(client, slug="one", title="Paper one")
    _publish(client, slug="two", title="Paper two", src=_b64(TEX_B))
    db_uploads = _count_db_uploads(monkeypatch)

    # Rejected source, rejected digest, kept, unknown paper, invalid entry.
    resp = _post_json(client, {"papers": [
        _src_only(slug="one", src=_b64(b"\x00")),
        _src_only(slug="one", pdf_sha256=_sha(PDF_OTHER)),
        _src_only(slug="two"),
        _src_only(slug="never-published"),
        _src_only(slug="one", version=0),
    ]})
    data = resp.get_json()
    assert data["summary"] == {"total": 5, "ok": 3, "failed": 2}
    assert [r.get("src") for r in data["results"]] == [
        "rejected: source is neither UTF-8 text nor a gzip archive",
        PDF_DIFFERS, "kept", None, None,
    ]
    assert db_uploads == []

    # One stored source among entries that store nothing.
    resp = _post_json(client, {"papers": [
        _src_only(slug="two"),
        _src_only(slug="one"),
    ]})
    assert [r["src"] for r in resp.get_json()["results"]] == ["kept", "stored"]
    assert db_uploads == [1]

    assert _send(client, _src_only(slug="one"))["src"] == "kept"
    assert db_uploads == [1]


# ---------------------------------------------------------------------------
# Lookups that must stay inside the caller's paper, in both directions
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("second_token, second_slug", [
    (TOKEN, "second"), (OTHER_TOKEN, "first"), (OTHER_TOKEN, "second"),
])
def test_version_of_the_paper_published_first(app, client, second_token, second_slug):
    """Version 1 of the paper published first, with a second paper (of the
    same or of another organisation) that also has a version 1."""
    first = _publish(client, slug="first", token=TOKEN)["px_id"]
    second = _publish(
        client, slug=second_slug, token=second_token, title="The second paper",
    )["px_id"]
    before = _paper_tables(app)
    row = _send(client, _src_only(slug="first", version=1), token=TOKEN)
    assert (row["status"], row.get("px_id"), row.get("src")) == ("ok", first, "stored")
    assert [(r["px_id"], r["version"]) for r in _source_rows(app)] == [(first, 1)]
    assert client.get(f"/src/{second}v1").status_code == 404
    assert _paper_tables(app) == before


@pytest.mark.parametrize("reverse", [False, True])
def test_entry_that_is_an_error_for_another_reason_counts_for_the_part(
    app, client, reverse,
):
    """An entry counts toward a shared src part by its slug alone, also when
    it is an error row for another reason."""
    px_id = _publish(client)["px_id"]
    entries = [_without(_src_only(), "src"), {"slug": "tex-paper", "src_only": "yes"}]
    resp = _post_multipart(
        client, {"papers": entries[::-1] if reverse else entries},
        {"src_tex-paper": TEX_A},
    )
    rows = resp.get_json()["results"]
    assert [r["status"] for r in rows] == ["error", "error"]
    assert _source_rows(app) == []
    assert client.get(f"/src/{px_id}").status_code == 404
