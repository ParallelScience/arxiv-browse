"""Tests for the TeX source of a paper: intake through ``POST /api/v1/papers``
(artifact kind ``src``), storage per paper version, and serving at ``/src``.

Hermetic in the style of ``test_api_papers.py``: a minimal Flask app with a
fresh PX database in a temp directory, GCS disabled, files stored in a local
dir. The app is named ``browse`` and carries arxiv-base's ``Base`` so that the
real abstract-page template renders.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import sqlite3
import tarfile
import threading
from pathlib import Path

import pytest
from arxiv.base import Base
from flask import Flask

from browse.routes import api_papers
from browse.routes.api_papers import blueprint as api_bp
from browse.routes.ui import blueprint as ui_bp
from browse.services import database as db_service
from browse.services import ingest
from browse.services.ingest import classify_source, ingest_one


VALID_TOKEN = "pxak_" + "a" * 64
ORG = "AstroPilot-AI"

PDF = b"%PDF-1.5\n%tiny test pdf\n"
PDF_OTHER = b"%PDF-1.5\n%the same paper compiled again\n"
CSP = "default-src 'none'; sandbox"
TEX_A = "\\documentclass{article}\n\\begin{document}\nSource A: $x^2$ \u2014 caf\u00e9\n\\end{document}\n".encode("utf-8")
TEX_B = b"\\documentclass{article}\n\\begin{document}\nSource B\n\\end{document}\n"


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
    """Minimal app: API and UI blueprints over a fresh PX database."""
    db_path = tmp_path / "papers.db"
    monkeypatch.setattr(db_service, "_DB_PATH", "")
    monkeypatch.setattr(db_service, "_GCS_DB_URI", "")
    db_service.init_standalone(str(db_path))

    app = Flask("browse")
    app.config["APPROVED_ORGS"] = [ORG]
    app.config["PX_DATABASE_PATH"] = str(db_path)
    app.config["GCS_BUCKET"] = ""  # disable GCS upload in tests
    app.config["PDF_LOCAL_DIR"] = str(tmp_path / "pdfs")
    Base(app)
    app.register_blueprint(ui_bp)
    app.register_blueprint(api_bp)

    db_service._DB_PATH = str(db_path)
    app.teardown_appcontext(db_service.close_db)

    monkeypatch.setenv("API_KEY_ASTROPILOT_AI", VALID_TOKEN)
    return app


@pytest.fixture
def client(app):
    return app.test_client()


def _b64(data: bytes) -> dict:
    return {"base64": base64.b64encode(data).decode()}


def _paper(slug="tex-paper", **overrides) -> dict:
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


def _post_json(client, body: dict):
    return client.post(
        "/api/v1/papers",
        data=json.dumps(body),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {VALID_TOKEN}",
        },
    )


def _post_multipart(client, manifest: dict, parts: dict[str, bytes]):
    data = {"manifest": json.dumps(manifest)}
    for name, content in parts.items():
        data[name] = (io.BytesIO(content), name, "application/octet-stream")
    return client.post(
        "/api/v1/papers",
        data=data,
        content_type="multipart/form-data",
        headers={"Authorization": f"Bearer {VALID_TOKEN}"},
    )


def _submit(client, **overrides) -> dict:
    """Post one paper as JSON and return its response row."""
    resp = _post_json(client, {"papers": [_paper(**overrides)]})
    assert resp.status_code == 200
    return resp.get_json()["results"][0]


def _source_rows(app, px_id: str) -> list[sqlite3.Row]:
    with app.app_context():
        return db_service.get_db().execute(
            "SELECT * FROM paper_sources WHERE px_id = ? ORDER BY version", (px_id,),
        ).fetchall()


# ---------------------------------------------------------------------------
# classify_source
# ---------------------------------------------------------------------------

def test_classify_source_formats():
    assert classify_source(TEX_A) == ("tex", "")
    assert classify_source(_tar_gz({"main.tex": TEX_A})) == ("tar.gz", "")
    # The format comes from the content: gzip magic wins whatever follows.
    assert classify_source(b"\x1f\x8b\x08rest") == ("tar.gz", "")


@pytest.mark.parametrize("data", [
    b"",
    b"\\documentclass{article}\x00",   # NUL byte
    b"\xff\xfe\\\x00d\x00",            # UTF-16
    b"caf\xe9",                        # Latin-1
    b"%PDF-1.5\n\xe2\xe3\xcf\xd3\n",   # a PDF sent as source
])
def test_classify_source_rejects(data):
    fmt, reason = classify_source(data)
    assert fmt == ""
    assert reason


# ---------------------------------------------------------------------------
# Intake and serving
# ---------------------------------------------------------------------------

def test_multipart_tex_is_stored_and_served(app, client, tmp_path):
    manifest = {"papers": [
        {**{k: v for k, v in _paper(slug="mp-paper").items() if k != "pdf"},
         "src": {"multipart": True}},
    ]}
    resp = _post_multipart(client, manifest, {
        "pdf_mp-paper": PDF,
        "src_mp-paper": TEX_A,
    })
    assert resp.status_code == 200
    result = resp.get_json()["results"][0]
    assert result["status"] == "ok"
    assert result["action"] == "new"
    assert result["version"] == 1
    assert result["src"] == "stored"
    px_id = result["px_id"]

    rows = _source_rows(app, px_id)
    assert len(rows) == 1
    assert rows[0]["version"] == 1
    assert rows[0]["format"] == "tex"
    assert rows[0]["sha256"] == hashlib.sha256(TEX_A).hexdigest()
    assert rows[0]["size_bytes"] == len(TEX_A)
    assert rows[0]["created_at"]
    # Stored next to the PDF of the same version.
    stored = tmp_path / "pdfs" / f"{px_id}v1.tex"
    assert rows[0]["object_url"] == str(stored)
    assert stored.read_bytes() == TEX_A
    assert (tmp_path / "pdfs" / f"{px_id}v1.pdf").read_bytes() == PDF

    for url in (f"/src/{px_id}", f"/src/{px_id}v1"):
        served = client.get(url)
        assert served.status_code == 200
        assert served.data == TEX_A
        assert served.headers["Content-Type"] == "text/plain; charset=utf-8"
        assert served.headers["Content-Disposition"] == f"inline; filename={px_id}v1.tex"
        assert served.headers["X-Content-Type-Options"] == "nosniff"
        assert served.headers["Content-Security-Policy"] == CSP


def test_multipart_part_without_manifest_hint(client):
    """The ``src_<slug>`` part is enough; the manifest hint is optional."""
    manifest = {"papers": [
        {k: v for k, v in _paper(slug="mp-nohint").items() if k != "pdf"},
    ]}
    resp = _post_multipart(client, manifest, {
        "pdf_mp-nohint": PDF,
        "src_mp-nohint": TEX_A,
    })
    result = resp.get_json()["results"][0]
    assert result["src"] == "stored"
    assert client.get(f"/src/{result['px_id']}").data == TEX_A


def test_json_base64_tex_is_stored_and_served(client):
    result = _submit(client, src=_b64(TEX_A))
    assert result["status"] == "ok"
    assert result["src"] == "stored"
    served = client.get(f"/src/{result['px_id']}")
    assert served.status_code == 200
    assert served.data == TEX_A


def test_json_url_source_is_fetched(client, monkeypatch):
    fetched = []

    def fake_fetch(url, timeout=30, max_bytes=None):
        fetched.append((url, max_bytes))
        return TEX_A

    monkeypatch.setattr(api_papers, "fetch_bytes", fake_fetch)
    result = _submit(client, src={"url": "https://example.org/paper.tex"})
    # The fetch is bounded by the source cap, not left unbounded.
    assert fetched == [
        ("https://example.org/paper.tex", api_papers.SRC_MAX_BYTES_DEFAULT)
    ]
    assert result["src"] == "stored"
    assert client.get(f"/src/{result['px_id']}").data == TEX_A


def test_tar_gz_is_detected_and_served_as_attachment(app, client, tmp_path):
    archive = _tar_gz({"main.tex": TEX_A, "refs.bib": b"@misc{a, title={A}}\n"})
    result = _submit(client, src=_b64(archive))
    assert result["src"] == "stored"
    px_id = result["px_id"]

    rows = _source_rows(app, px_id)
    assert rows[0]["format"] == "tar.gz"
    assert (tmp_path / "pdfs" / f"{px_id}v1.tar.gz").read_bytes() == archive

    served = client.get(f"/src/{px_id}")
    assert served.status_code == 200
    assert served.data == archive
    assert served.headers["Content-Type"] == "application/gzip"
    assert served.headers["Content-Disposition"] == f"attachment; filename={px_id}v1.tar.gz"
    assert served.headers["X-Content-Type-Options"] == "nosniff"
    assert served.headers["Content-Security-Policy"] == CSP
    assert "Content-Encoding" not in served.headers
    with tarfile.open(fileobj=io.BytesIO(served.data), mode="r:gz") as tar:
        assert sorted(tar.getnames()) == ["main.tex", "refs.bib"]


def test_format_is_told_by_content_not_by_file_name(app, client):
    """A gzip archive uploaded under a .tex file name is stored as tar.gz."""
    archive = _tar_gz({"main.tex": TEX_A})
    manifest = {"papers": [
        {k: v for k, v in _paper(slug="misnamed").items() if k != "pdf"},
    ]}
    data = {
        "manifest": json.dumps(manifest),
        "pdf_misnamed": (io.BytesIO(PDF), "paper.pdf", "application/pdf"),
        "src_misnamed": (io.BytesIO(archive), "paper.tex", "text/x-tex"),
    }
    resp = client.post(
        "/api/v1/papers", data=data, content_type="multipart/form-data",
        headers={"Authorization": f"Bearer {VALID_TOKEN}"},
    )
    result = resp.get_json()["results"][0]
    assert result["src"] == "stored"
    assert _source_rows(app, result["px_id"])[0]["format"] == "tar.gz"


# ---------------------------------------------------------------------------
# Rejected sources: the paper is still ingested
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad", [
    b"caf\xe9 in Latin-1",
    b"\\documentclass{article}\x00",
])
def test_non_text_source_is_rejected_and_paper_ingested(app, client, bad):
    result = _submit(client, src=_b64(bad))
    assert result["status"] == "ok"
    assert result["action"] == "new"
    assert result["version"] == 1
    assert result["src"].startswith("rejected: ")
    px_id = result["px_id"]

    assert _source_rows(app, px_id) == []
    served = client.get(f"/src/{px_id}")
    assert served.status_code == 404
    assert served.get_data(as_text=True) == "Source not available"
    # The paper itself is in the database.
    with app.app_context():
        row = db_service.get_db().execute(
            "SELECT is_current FROM papers WHERE px_id = ?", (px_id,),
        ).fetchone()
    assert row["is_current"] == 1


def test_oversized_source_is_rejected(app, client):
    app.config["SRC_MAX_BYTES"] = 32
    result = _submit(client, src=_b64(b"%" * 33))
    assert result["status"] == "ok"
    assert result["action"] == "new"
    assert result["src"].startswith("rejected: ")
    assert "32" in result["src"]
    assert _source_rows(app, result["px_id"]) == []

    # At the cap the source is accepted.
    result = _submit(client, slug="at-the-cap", src=_b64(b"%" * 32))
    assert result["src"] == "stored"


def test_empty_source_part_is_rejected(client):
    manifest = {"papers": [
        {k: v for k, v in _paper(slug="empty-src").items() if k != "pdf"},
    ]}
    resp = _post_multipart(client, manifest, {
        "pdf_empty-src": PDF,
        "src_empty-src": b"",
    })
    result = resp.get_json()["results"][0]
    assert result["status"] == "ok"
    assert result["src"].startswith("rejected: ")


@pytest.mark.parametrize("spec", [
    {"base64": "abc"},                         # incorrect padding
    {"url": "https://example.org/gone.tex"},   # fetch fails
    {"multipart": True},                       # announced, no part sent
    "not-an-object",
])
def test_unresolvable_source_is_rejected_not_an_error(client, monkeypatch, spec):
    monkeypatch.setattr(
        api_papers, "fetch_bytes", lambda url, timeout=30, max_bytes=None: None
    )
    resp = _post_json(client, {"papers": [_paper(src=spec)]})
    data = resp.get_json()
    assert data["summary"] == {"total": 1, "ok": 1, "failed": 0}
    result = data["results"][0]
    assert result["status"] == "ok"
    assert result["action"] == "new"
    assert result["src"].startswith("rejected: ")


def test_storage_failure_is_reported_and_leaves_no_row(app, client, monkeypatch):
    real_store = ingest._store_object

    def failing_for_source(data, filename, content_type, **kwargs):
        if filename.endswith(".pdf"):
            return real_store(data, filename, content_type, **kwargs)
        return ""

    monkeypatch.setattr(ingest, "_store_object", failing_for_source)
    result = _submit(client, src=_b64(TEX_A))
    assert result["status"] == "ok"
    assert result["action"] == "new"
    assert result["src"] == "rejected: storage failed"
    assert _source_rows(app, result["px_id"]) == []
    assert client.get(f"/src/{result['px_id']}").status_code == 404


@pytest.mark.parametrize("statement", [
    "INSERT INTO paper_sources",   # the claim of the row, before the upload
    "UPDATE paper_sources",        # the write of object_url, after the upload
])
def test_database_failure_on_the_source_leaves_the_paper_ingested(
    app, client, tmp_path, monkeypatch, statement,
):
    class FailingConnection(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql.startswith(statement):
                raise sqlite3.OperationalError("disk I/O error")
            return super().execute(sql, *args)

    def connect():
        conn = sqlite3.connect(db_service._DB_PATH, factory=FailingConnection)
        conn.row_factory = sqlite3.Row
        return conn

    monkeypatch.setattr(db_service, "_connect", connect)
    result = _submit(client, src=_b64(TEX_A))
    assert result["status"] == "ok"
    assert result["action"] == "new"
    assert result["version"] == 1
    assert result["src"] == "rejected: database error"
    px_id = result["px_id"]

    assert _source_rows(app, px_id) == []
    served = client.get(f"/src/{px_id}")
    assert served.status_code == 404
    assert served.get_data(as_text=True) == "Source not available"
    if statement.startswith("INSERT"):
        # Nothing is uploaded for a version that could not be claimed.
        assert not (tmp_path / "pdfs" / f"{px_id}v1.tex").exists()
    with app.app_context():
        row = db_service.get_db().execute(
            "SELECT is_current FROM papers WHERE px_id = ?", (px_id,),
        ).fetchone()
    assert row["is_current"] == 1
    assert client.get(f"/abs/{px_id}").status_code == 200


class _FakeBlob:
    def __init__(self, objects: dict, bucket: str, name: str):
        self._objects, self._key = objects, (bucket, name)

    def upload_from_string(self, data, content_type=None):
        self._objects[self._key] = (data, content_type)

    def download_as_bytes(self):
        return self._objects[self._key][0]


class _FakeBucket:
    def __init__(self, objects: dict, name: str):
        self._objects, self._name = objects, name

    def blob(self, name: str) -> _FakeBlob:
        return _FakeBlob(self._objects, self._name, name)


def _use_fake_bucket(app, monkeypatch) -> dict:
    """Store in an in-memory stand-in for the GCS bucket ``test-bucket`` and
    return its objects, keyed by ``(bucket, name)``."""
    from google.cloud import storage

    objects: dict = {}

    class FakeClient:
        def bucket(self, name: str) -> _FakeBucket:
            return _FakeBucket(objects, name)

    monkeypatch.setattr(storage, "Client", FakeClient)
    app.config["GCS_BUCKET"] = "test-bucket"
    app.config["PDF_LOCAL_DIR"] = ""
    return objects


def test_source_goes_through_the_bucket_when_one_is_configured(app, client, monkeypatch):
    """With a GCS bucket the source is uploaded next to the PDF and read back
    through the storage client. The client is replaced by an in-memory fake."""
    objects = _use_fake_bucket(app, monkeypatch)

    archive = _tar_gz({"main.tex": TEX_A})
    tex = _submit(client, slug="gcs-tex", src=_b64(TEX_A))
    gz = _submit(client, slug="gcs-gz", title="Another paper", src=_b64(archive))
    assert tex["src"] == "stored"
    assert gz["src"] == "stored"

    assert objects[("test-bucket", f"{tex['px_id']}v1.tex")] == (TEX_A, "text/plain; charset=utf-8")
    assert objects[("test-bucket", f"{gz['px_id']}v1.tar.gz")] == (archive, "application/gzip")
    assert objects[("test-bucket", f"{tex['px_id']}v1.pdf")] == (PDF, "application/pdf")
    row = _source_rows(app, tex["px_id"])[0]
    assert row["object_url"] == f"https://storage.googleapis.com/test-bucket/{tex['px_id']}v1.tex"

    assert client.get(f"/src/{tex['px_id']}").data == TEX_A
    assert client.get(f"/src/{gz['px_id']}v1").data == archive
    assert client.get(f"/pdf/{tex['px_id']}").data == PDF


def test_pdf_of_an_existing_version_is_compared_through_the_bucket(app, client, monkeypatch):
    objects = _use_fake_bucket(app, monkeypatch)
    px_id = _submit(client)["px_id"]

    other = _submit(client, pdf=_b64(PDF_OTHER), src=_b64(TEX_A))
    assert other["action"] == "unchanged"
    assert other["src"] == "rejected: pdf differs from the stored version"
    assert set(objects) == {("test-bucket", f"{px_id}v1.pdf")}

    same = _submit(client, src=_b64(TEX_A))
    assert same["action"] == "unchanged"
    assert same["src"] == "stored"
    assert objects[("test-bucket", f"{px_id}v1.tex")][0] == TEX_A
    assert objects[("test-bucket", f"{px_id}v1.pdf")][0] == PDF


def test_src_is_404_when_the_stored_object_is_gone(app, client, tmp_path):
    px_id = _submit(client, src=_b64(TEX_A))["px_id"]
    (tmp_path / "pdfs" / f"{px_id}v1.tex").unlink()

    for url in (f"/src/{px_id}", f"/src/{px_id}v1"):
        served = client.get(url)
        assert served.status_code == 404
        assert served.get_data(as_text=True) == "Source not available"
    assert len(_source_rows(app, px_id)) == 1


def test_no_source_reports_none_and_src_is_404(app, client):
    result = _submit(client)
    assert result["src"] == "none"
    px_id = result["px_id"]
    assert _source_rows(app, px_id) == []

    for url in (f"/src/{px_id}", f"/src/{px_id}v1"):
        served = client.get(url)
        assert served.status_code == 404
        assert served.get_data(as_text=True) == "Source not available"


def test_null_src_in_manifest_reports_none(client):
    assert _submit(client, src=None)["src"] == "none"


def test_unknown_paper_is_404(client):
    for url in ("/src/2508.99999", "/src/2508.99999v1"):
        served = client.get(url)
        assert served.status_code == 404
        assert served.get_data(as_text=True) == "Paper not found"


def test_unknown_version_is_404(client):
    result = _submit(client, src=_b64(TEX_A))
    served = client.get(f"/src/{result['px_id']}v2")
    assert served.status_code == 404
    assert served.get_data(as_text=True) == "Paper not found"


def test_error_row_has_no_src_field(client):
    """Only ok rows carry ``src``; a failed paper stores nothing."""
    resp = _post_json(client, {"papers": [_paper(abstract="", src=_b64(TEX_A))]})
    result = resp.get_json()["results"][0]
    assert result["status"] == "error"
    assert "src" not in result


# ---------------------------------------------------------------------------
# Unchanged papers and new versions
# ---------------------------------------------------------------------------

def test_unchanged_resubmission_attaches_then_keeps_source(app, client):
    first = _submit(client)
    assert first["action"] == "new"
    assert first["src"] == "none"
    px_id = first["px_id"]

    # Same content and same PDF, now with a source: attached to the existing
    # version.
    second = _submit(client, src=_b64(TEX_A))
    assert second["px_id"] == px_id
    assert second["action"] == "unchanged"
    assert second["version"] == 1
    assert second["src"] == "stored"
    assert client.get(f"/src/{px_id}").data == TEX_A

    # A different source for the same version is ignored.
    third = _submit(client, src=_b64(TEX_B))
    assert third["action"] == "unchanged"
    assert third["version"] == 1
    assert third["src"] == "kept"
    assert client.get(f"/src/{px_id}").data == TEX_A
    assert client.get(f"/src/{px_id}v1").data == TEX_A

    rows = _source_rows(app, px_id)
    assert len(rows) == 1
    assert rows[0]["sha256"] == hashlib.sha256(TEX_A).hexdigest()

    # A different format does not replace it either.
    fourth = _submit(client, src=_b64(_tar_gz({"main.tex": TEX_B})))
    assert fourth["src"] == "kept"
    assert _source_rows(app, px_id)[0]["format"] == "tex"

    # Without a source the row reports "none"; the stored source stays.
    fifth = _submit(client)
    assert fifth["action"] == "unchanged"
    assert fifth["src"] == "none"
    assert client.get(f"/src/{px_id}").data == TEX_A


def test_unchanged_resubmission_with_another_pdf_stores_no_source(app, client, tmp_path):
    """The PDF of an existing version is not replaced, so a source that comes
    with another PDF is not attached to it."""
    px_id = _submit(client)["px_id"]

    second = _submit(client, pdf=_b64(PDF_OTHER), src=_b64(TEX_A))
    assert second["status"] == "ok"
    assert second["action"] == "unchanged"
    assert second["version"] == 1
    assert second["src"] == "rejected: pdf differs from the stored version"

    assert _source_rows(app, px_id) == []
    assert sorted(p.name for p in (tmp_path / "pdfs").iterdir()) == [f"{px_id}v1.pdf"]
    served = client.get(f"/src/{px_id}")
    assert served.status_code == 404
    assert served.get_data(as_text=True) == "Source not available"
    assert client.get(f"/pdf/{px_id}").data == PDF
    assert "TeX Source" not in client.get(f"/abs/{px_id}").get_data(as_text=True)

    # The rejection leaves the version open for the source of the stored PDF.
    third = _submit(client, src=_b64(TEX_A))
    assert third["action"] == "unchanged"
    assert third["src"] == "stored"
    assert client.get(f"/src/{px_id}").data == TEX_A


def test_unchanged_resubmission_is_rejected_when_the_stored_pdf_is_gone(app, client, tmp_path):
    px_id = _submit(client)["px_id"]
    (tmp_path / "pdfs" / f"{px_id}v1.pdf").unlink()

    second = _submit(client, src=_b64(TEX_A))
    assert second["action"] == "unchanged"
    assert second["src"] == "rejected: stored pdf could not be compared"
    assert _source_rows(app, px_id) == []
    assert list((tmp_path / "pdfs").iterdir()) == []
    assert client.get(f"/src/{px_id}").status_code == 404


def test_source_for_an_existing_version_needs_a_pdf_on_both_sides(app, tmp_path):
    local = str(tmp_path / "pdfs")
    with app.app_context():
        conn = db_service.get_db()
        kwargs = dict(
            org=ORG, authors="A", date="2025-08-29",
            primary_category="astro-ph.CO", abstract="An abstract.",
            local_pdf_dir=local,
        )

        # A version ingested without a PDF has nothing to compare with.
        no_pdf = dict(kwargs, slug="no-stored-pdf", title="T1")
        assert ingest_one(conn, **no_pdf)["action"] == "new"
        again = ingest_one(conn, **no_pdf, pdf_data=PDF, src_data=TEX_A)
        assert again["action"] == "unchanged"
        assert again["src"] == "rejected: stored pdf could not be compared"

        # A version with a stored PDF, and a source passed without a PDF.
        with_pdf = dict(kwargs, slug="stored-pdf", title="T2")
        assert ingest_one(conn, **with_pdf, pdf_data=PDF)["action"] == "new"
        again = ingest_one(conn, **with_pdf, src_data=TEX_A)
        assert again["action"] == "unchanged"
        assert again["src"] == "rejected: stored pdf could not be compared"

        assert conn.execute("SELECT count(*) FROM paper_sources").fetchone()[0] == 0
    assert not list((tmp_path / "pdfs").glob("*.tex"))


def test_stored_pdf_is_read_only_when_a_source_could_be_attached(client, monkeypatch):
    """The comparison downloads the stored PDF, so it runs only for a source
    sent to an existing version that has none."""
    reads = []
    real_fetch = ingest.fetch_stored_bytes

    def counting_fetch(object_url):
        reads.append(object_url)
        return real_fetch(object_url)

    monkeypatch.setattr(ingest, "fetch_stored_bytes", counting_fetch)
    revised = "A revised abstract after review."

    # New paper and new version: the PDF and the source are stored together.
    assert _submit(client, src=_b64(TEX_A))["src"] == "stored"
    v2 = _submit(client, abstract=revised, src=_b64(TEX_B))
    assert (v2["action"], v2["src"]) == ("updated", "stored")
    # The version already has a source, no source is sent, the source is not
    # in an accepted format.
    assert _submit(client, abstract=revised, src=_b64(TEX_A))["src"] == "kept"
    assert _submit(client, abstract=revised)["src"] == "none"
    assert _submit(client, abstract=revised, src=_b64(b"\x00"))["src"].startswith("rejected: ")
    assert reads == []

    assert _submit(client, slug="no-src-yet", title="Another paper")["src"] == "none"
    assert reads == []
    attached = _submit(client, slug="no-src-yet", title="Another paper", src=_b64(TEX_A))
    assert (attached["action"], attached["src"]) == ("unchanged", "stored")
    assert len(reads) == 1


def test_two_submissions_racing_for_one_version_store_one_source(app, client, tmp_path, monkeypatch):
    """Two connections attach different sources to the same version. The
    second one passes the existing-row check while the first holds its
    uncommitted claim, then loses on the primary key: it answers "kept" and
    stores nothing, and the row describes the bytes that are stored."""
    px_id = _submit(client)["px_id"]
    local = str(tmp_path / "pdfs")

    claimed, release = threading.Event(), threading.Event()
    real_store = ingest._store_source
    stores = []

    def store_while_the_other_arrives(src_data, *args, **kwargs):
        stores.append(src_data)
        claimed.set()
        # Hold the claim until the other connection has reached its INSERT.
        release.wait(timeout=10)
        return real_store(src_data, *args, **kwargs)

    monkeypatch.setattr(ingest, "_store_source", store_while_the_other_arrives)
    outcomes = {}

    def first():
        conn = db_service.get_db_standalone()
        try:
            outcomes["first"] = ingest._attach_source(
                conn, px_id, 1, TEX_A, "tex", local_dir=local)
        finally:
            conn.close()

    thread = threading.Thread(target=first)
    thread.start()
    try:
        assert claimed.wait(timeout=10)
        second = db_service.get_db_standalone()
        second.set_trace_callback(
            lambda sql: release.set() if sql.startswith("INSERT INTO paper_sources") else None
        )
        try:
            outcomes["second"] = ingest._attach_source(
                second, px_id, 1, TEX_B, "tex", local_dir=local)
        finally:
            second.close()
    finally:
        release.set()
        thread.join(timeout=10)
    assert not thread.is_alive()

    assert outcomes == {"first": "stored", "second": "kept"}
    assert stores == [TEX_A]
    rows = _source_rows(app, px_id)
    assert len(rows) == 1
    stored = (tmp_path / "pdfs" / f"{px_id}v1.tex").read_bytes()
    assert stored == TEX_A
    assert rows[0]["sha256"] == hashlib.sha256(stored).hexdigest()
    assert rows[0]["size_bytes"] == len(stored)
    assert rows[0]["object_url"] == str(tmp_path / "pdfs" / f"{px_id}v1.tex")
    assert client.get(f"/src/{px_id}").data == TEX_A


def test_failed_entry_does_not_unpublish_its_paper(app, client):
    """An entry that fails inside ingest_one after the UPDATE that clears
    is_current is rolled back, so the commit of a later entry of the same
    request does not leave the paper without a current version."""
    one = _submit(client, slug="one", title="Paper one")
    _submit(client, slug="two", title="Paper two")

    resp = _post_json(client, {"papers": [
        # The list changes the content hash and cannot be bound to the INSERT.
        _paper(slug="one", title=["not", "a", "string"]),
        _paper(slug="two", title="Paper two", src=_b64(TEX_A)),
    ]})
    results = resp.get_json()["results"]
    assert results[0]["status"] == "error"
    assert results[0]["error"].startswith("ingest failed: ")
    assert results[1]["status"] == "ok"
    assert results[1]["action"] == "unchanged"
    assert results[1]["src"] == "stored"

    with app.app_context():
        rows = db_service.get_db().execute(
            "SELECT version, is_current FROM papers WHERE px_id = ?", (one["px_id"],),
        ).fetchall()
    assert [(r["version"], r["is_current"]) for r in rows] == [(1, 1)]
    assert client.get(f"/abs/{one['px_id']}").status_code == 200
    again = _submit(client, slug="one", title="Paper one")
    assert (again["action"], again["version"]) == ("unchanged", 1)


def test_new_version_stores_its_own_source(app, client):
    v1 = _submit(client, src=_b64(TEX_A))
    px_id = v1["px_id"]
    v2 = _submit(client, abstract="A revised abstract after review.", src=_b64(TEX_B))
    assert v2["px_id"] == px_id
    assert v2["action"] == "updated"
    assert v2["version"] == 2
    assert v2["src"] == "stored"

    assert client.get(f"/src/{px_id}").data == TEX_B
    assert client.get(f"/src/{px_id}v2").data == TEX_B
    old = client.get(f"/src/{px_id}v1")
    assert old.status_code == 200
    assert old.data == TEX_A
    assert old.headers["Content-Disposition"] == f"inline; filename={px_id}v1.tex"

    assert [r["version"] for r in _source_rows(app, px_id)] == [1, 2]


def test_new_version_without_source_has_none(client):
    """A source belongs to one version; it is not carried to the next."""
    v1 = _submit(client, src=_b64(TEX_A))
    px_id = v1["px_id"]
    v2 = _submit(client, abstract="A revised abstract after review.")
    assert v2["version"] == 2
    assert v2["src"] == "none"

    current = client.get(f"/src/{px_id}")
    assert current.status_code == 404
    assert current.get_data(as_text=True) == "Source not available"
    assert client.get(f"/src/{px_id}v1").data == TEX_A


def test_ingest_one_without_source_reports_none(app):
    """Callers that pass no source, like the Pages scraper, get "none"."""
    with app.app_context():
        conn = db_service.get_db()
        kwargs = dict(
            org=ORG, slug="scraped", title="T", authors="A", date="2025-08-29",
            primary_category="astro-ph.CO", abstract="An abstract.",
        )
        first = ingest_one(conn, **kwargs)
        assert first["action"] == "new"
        assert first["src"] == "none"
        assert ingest_one(conn, **kwargs)["src"] == "none"
        assert conn.execute("SELECT count(*) FROM paper_sources").fetchone()[0] == 0


def test_ingest_one_classifies_a_source_passed_without_format(app, tmp_path):
    with app.app_context():
        conn = db_service.get_db()
        kwargs = dict(
            org=ORG, authors="A", date="2025-08-29",
            primary_category="astro-ph.CO", abstract="An abstract.",
            pdf_data=PDF, local_pdf_dir=str(tmp_path / "pdfs"),
        )
        tex = ingest_one(conn, slug="direct-tex", title="T1", src_data=TEX_A, **kwargs)
        gz = ingest_one(
            conn, slug="direct-gz", title="T2",
            src_data=_tar_gz({"main.tex": TEX_A}), **kwargs,
        )
        bad = ingest_one(
            conn, slug="direct-nul", title="T3",
            src_data=b"\\documentclass{article}\x00", **kwargs,
        )
        assert tex["src"] == "stored"
        assert gz["src"] == "stored"
        assert bad["action"] == "new"
        assert bad["src"].startswith("rejected: ")

        formats = {
            r["px_id"]: r["format"]
            for r in conn.execute("SELECT px_id, format FROM paper_sources")
        }
        assert formats == {tex["px_id"]: "tex", gz["px_id"]: "tar.gz"}
    assert (tmp_path / "pdfs" / f"{tex['px_id']}v1.tex").read_bytes() == TEX_A
    assert not (tmp_path / "pdfs" / f"{bad['px_id']}v1.tex").exists()


# ---------------------------------------------------------------------------
# /e-print
# ---------------------------------------------------------------------------

def test_eprint_redirects_to_src(client):
    result = _submit(client, src=_b64(TEX_A))
    px_id = result["px_id"]

    resp = client.get(f"/e-print/{px_id}")
    assert resp.status_code == 301
    assert resp.headers["Location"] == f"/src/{px_id}"

    resp = client.get(f"/e-print/{px_id}v1")
    assert resp.status_code == 301
    assert resp.headers["Location"] == f"/src/{px_id}v1"

    followed = client.get(f"/e-print/{px_id}v1", follow_redirects=True)
    assert followed.status_code == 200
    assert followed.data == TEX_A


# ---------------------------------------------------------------------------
# Abstract page
# ---------------------------------------------------------------------------

def test_abs_page_links_source_only_when_stored(client):
    with_src = _submit(client, slug="with-src", src=_b64(TEX_A))
    without = _submit(client, slug="without-src", title="Another paper")

    page = client.get(f"/abs/{with_src['px_id']}")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert f'<li><a href="/src/{with_src["px_id"]}v1">TeX Source</a></li>' in html
    # Directly after the PDF item of the "Access Paper" list.
    assert html.index(">PDF</a>") < html.index(">TeX Source</a>")

    page = client.get(f"/abs/{without['px_id']}")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "TeX Source" not in html
    assert "/src/" not in html


def test_abs_page_of_each_version_links_that_versions_source(client):
    v1 = _submit(client, src=_b64(TEX_A))
    px_id = v1["px_id"]
    _submit(client, abstract="A revised abstract after review.")  # v2, no source

    old = client.get(f"/abs/{px_id}v1").get_data(as_text=True)
    assert f'<a href="/src/{px_id}v1">TeX Source</a>' in old

    current = client.get(f"/abs/{px_id}").get_data(as_text=True)
    assert "TeX Source" not in current

    # Attaching a source to v2 makes its link appear, with the explicit version.
    attached = _submit(client, abstract="A revised abstract after review.", src=_b64(TEX_B))
    assert attached["action"] == "unchanged"
    assert attached["src"] == "stored"
    current = client.get(f"/abs/{px_id}").get_data(as_text=True)
    assert f'<a href="/src/{px_id}v2">TeX Source</a>' in current


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

_PAPER_SOURCES_COLUMNS = [
    "px_id", "version", "format", "object_url", "sha256", "size_bytes", "created_at",
]


def _paper_sources_columns(conn) -> list[str]:
    return [r[1] for r in conn.execute("PRAGMA table_info(paper_sources)")]


def test_fresh_db_has_paper_sources(tmp_path, monkeypatch):
    assert db_service.CURRENT_SCHEMA_VERSION == 3
    monkeypatch.setattr(db_service, "_DB_PATH", "")
    db_service.init_standalone(str(tmp_path / "fresh.db"))
    conn = db_service.get_db_standalone()
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
        assert _paper_sources_columns(conn) == _PAPER_SOURCES_COLUMNS
    finally:
        conn.close()


def test_v2_db_gains_paper_sources(tmp_path, monkeypatch):
    """A database at schema version 2 gets the table on startup and keeps
    its rows; the papers table is not altered."""
    db_path = tmp_path / "v2.db"
    monkeypatch.setattr(db_service, "_DB_PATH", "")
    db_service.init_standalone(str(db_path))

    # Version 2 is the current schema without paper_sources.
    conn = db_service.get_db_standalone()
    try:
        ingest_one(
            conn, org=ORG, slug="old-paper", title="Old", authors="A",
            date="2025-08-29", primary_category="astro-ph.CO", abstract="Old abstract.",
        )
        conn.execute("DROP TABLE paper_sources")
        conn.execute("PRAGMA user_version = 2")
        conn.commit()
        papers_columns = [r[1] for r in conn.execute("PRAGMA table_info(papers)")]
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert "paper_sources" not in tables
    finally:
        conn.close()

    db_service.init_standalone(str(db_path))
    conn = db_service.get_db_standalone()
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
        assert _paper_sources_columns(conn) == _PAPER_SOURCES_COLUMNS
        assert conn.execute("SELECT count(*) FROM paper_sources").fetchone()[0] == 0
        assert [r[1] for r in conn.execute("PRAGMA table_info(papers)")] == papers_columns
        rows = conn.execute("SELECT repo, version FROM papers").fetchall()
        assert [(r["repo"], r["version"]) for r in rows] == [("old-paper", 1)]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# DB upload to GCS
# ---------------------------------------------------------------------------

def test_source_attached_to_unchanged_paper_triggers_gcs_sync(client, monkeypatch):
    calls = []
    monkeypatch.setattr(db_service, "sync_to_gcs", lambda: calls.append(1) or True)

    assert _submit(client)["action"] == "new"
    assert len(calls) == 1

    # Nothing changed and nothing attached: no upload.
    assert _submit(client)["action"] == "unchanged"
    assert len(calls) == 1

    # A source attached to the unchanged paper has to be uploaded.
    attached = _submit(client, src=_b64(TEX_A))
    assert attached["action"] == "unchanged"
    assert attached["src"] == "stored"
    assert len(calls) == 2

    # A source that is ignored or rejected writes nothing: no upload.
    assert _submit(client, src=_b64(TEX_B))["src"] == "kept"
    assert _submit(client, src=_b64(b"\x00"))["src"].startswith("rejected: ")
    assert len(calls) == 2
