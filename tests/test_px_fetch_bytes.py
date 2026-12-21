"""Tests for ``browse.services.ingest.fetch_bytes``.

``fetch_bytes`` downloads artifacts from URLs that a submitter supplies to
``POST /api/v1/papers``, so it must fetch over http and https only and never
read a local file. Hermetic, in the style of ``test_api_papers.py``: the only
network peer is an ``http.server`` bound to 127.0.0.1 in a thread.
"""

from __future__ import annotations

import base64
import http.server
import json
import socket
import threading
import urllib.request
from pathlib import Path

import pytest
from flask import Flask

from browse.routes import api_papers
from browse.routes.api_papers import blueprint as api_bp
from browse.services import database as db_service
from browse.services.ingest import fetch_bytes


VALID_TOKEN = "pxak_" + "a" * 64
ORG = "AstroPilot-AI"

SECRET = b"API_KEY_OTHER_ORG=local-file-content-that-must-not-leak\n"
BODY = b"%PDF-1.5\n%served over http\n"
BIG_BODY = b"x" * 4096


class _Handler(http.server.BaseHTTPRequestHandler):
    """Serves fixed bodies, and redirects to the URLs in ``server.redirects``."""

    def log_message(self, *args):
        pass

    def _send(self, status: int, body: bytes = b"", location: str = "") -> None:
        self.send_response(status)
        if location:
            self.send_header("Location", location)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.server.requests.append(self.path)
        if self.path == "/paper.pdf":
            self._send(200, BODY)
        elif self.path == "/big":
            self._send(200, BIG_BODY)
        elif self.path == "/truncated":
            # Announces the whole body and closes after a quarter of it.
            self.send_response(200)
            self.send_header("Content-Length", str(len(BIG_BODY)))
            self.end_headers()
            self.wfile.write(BIG_BODY[: len(BIG_BODY) // 4])
            self.close_connection = True
        elif self.path in self.server.redirects:
            self._send(302, location=self.server.redirects[self.path])
        else:
            self._send(404, b"not here")


@pytest.fixture
def http_server():
    """A local HTTP server; yields it with its base URL in ``.base``."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.requests = []
    server.redirects = {"/to-pdf": "/paper.pdf"}
    server.base = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


@pytest.fixture
def secret_file(tmp_path: Path) -> Path:
    path = tmp_path / "secret.env"
    path.write_bytes(SECRET)
    return path


@pytest.fixture
def opened(monkeypatch):
    """Record every URL handed to a urllib opener, without blocking it."""
    urls = []
    real_open = urllib.request.OpenerDirector.open

    def recording_open(self, fullurl, *args, **kwargs):
        urls.append(getattr(fullurl, "full_url", fullurl))
        return real_open(self, fullurl, *args, **kwargs)

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", recording_open)
    return urls


# ---------------------------------------------------------------------------
# Schemes other than http and https
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("template", [
    "file://{path}",
    "FILE://{path}",
    "File://{path}",
    "file:{path}",
    "file://localhost{path}",
    " file://{path}",
])
def test_file_url_is_not_read(secret_file, opened, template):
    url = template.format(path=secret_file)
    assert fetch_bytes(url) is None
    assert opened == []


def test_ftp_url_is_not_opened(opened):
    assert fetch_bytes("ftp://127.0.0.1:1/paper.pdf", timeout=2) is None
    assert opened == []


def test_data_url_is_not_decoded(opened):
    url = "data:application/octet-stream;base64," + base64.b64encode(SECRET).decode()
    assert fetch_bytes(url) is None
    assert opened == []


@pytest.mark.parametrize("url", ["", "/etc/hosts", "gopher://127.0.0.1/", None, 7])
def test_url_without_http_scheme_returns_none(opened, url):
    assert fetch_bytes(url) is None
    assert opened == []


# ---------------------------------------------------------------------------
# http
# ---------------------------------------------------------------------------

def test_http_url_returns_the_body(http_server):
    assert fetch_bytes(http_server.base + "/paper.pdf") == BODY


def test_uppercase_http_scheme_is_fetched(http_server):
    url = "HTTP" + http_server.base[len("http"):] + "/paper.pdf"
    assert fetch_bytes(url) == BODY


def test_http_redirect_is_followed(http_server):
    assert fetch_bytes(http_server.base + "/to-pdf") == BODY
    assert http_server.requests == ["/to-pdf", "/paper.pdf"]


def test_404_returns_none(http_server):
    assert fetch_bytes(http_server.base + "/missing") is None
    assert http_server.requests == ["/missing"]


def test_redirect_to_file_url_is_refused(http_server, secret_file):
    http_server.redirects["/to-file"] = f"file://{secret_file}"
    assert fetch_bytes(http_server.base + "/to-file") is None
    assert http_server.requests == ["/to-file"]


def test_redirect_to_data_url_is_refused(http_server):
    http_server.redirects["/to-data"] = (
        "data:application/octet-stream;base64," + base64.b64encode(SECRET).decode()
    )
    assert fetch_bytes(http_server.base + "/to-data") is None


def test_redirect_to_ftp_url_opens_no_connection(http_server):
    # A listening socket stands in for an FTP server: a client that followed
    # the redirect would connect to it.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        http_server.redirects["/to-ftp"] = f"ftp://127.0.0.1:{port}/paper.pdf"

        assert fetch_bytes(http_server.base + "/to-ftp", timeout=2) is None

        listener.settimeout(0.2)
        with pytest.raises(socket.timeout):
            listener.accept()


# ---------------------------------------------------------------------------
# max_bytes
# ---------------------------------------------------------------------------

def test_body_larger_than_max_bytes_returns_none(http_server):
    assert fetch_bytes(http_server.base + "/big", max_bytes=len(BIG_BODY) - 1) is None


def test_body_of_exactly_max_bytes_is_returned(http_server):
    assert fetch_bytes(http_server.base + "/big", max_bytes=len(BIG_BODY)) == BIG_BODY


def test_no_max_bytes_reads_the_whole_body(http_server):
    assert fetch_bytes(http_server.base + "/big") == BIG_BODY


def test_truncated_body_returns_none_with_and_without_max_bytes(http_server):
    url = http_server.base + "/truncated"
    assert fetch_bytes(url) is None
    assert fetch_bytes(url, max_bytes=len(BIG_BODY)) is None


def test_at_most_max_bytes_plus_one_are_read(monkeypatch):
    sizes = []

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, amt=None):
            sizes.append(amt)
            return b"x" * (amt if amt is not None else 1_000_000)

    monkeypatch.setattr(
        urllib.request.OpenerDirector, "open", lambda self, *a, **k: _Response()
    )
    assert fetch_bytes("http://example.invalid/big", max_bytes=10) is None
    # The body is over the cap, so nothing is read after the first 11 bytes.
    assert sizes == [11]


# ---------------------------------------------------------------------------
# Through POST /api/v1/papers
# ---------------------------------------------------------------------------

@pytest.fixture
def app(tmp_path: Path, monkeypatch):
    """Minimal Flask app with a fresh PX database and the API blueprint."""
    db_path = tmp_path / "papers.db"
    monkeypatch.setattr(db_service, "_DB_PATH", "")
    db_service.init_standalone(str(db_path))

    app = Flask(__name__)
    app.config["APPROVED_ORGS"] = [ORG]
    app.config["PX_DATABASE_PATH"] = str(db_path)
    app.config["GCS_BUCKET"] = ""  # disable GCS upload in tests
    app.config["PDF_LOCAL_DIR"] = str(tmp_path / "pdfs")
    app.register_blueprint(api_bp)

    db_service._DB_PATH = str(db_path)
    app.teardown_appcontext(db_service.close_db)

    monkeypatch.setenv("API_KEY_ASTROPILOT_AI", VALID_TOKEN)

    return app


@pytest.fixture
def client(app):
    return app.test_client()


def _paper(slug="merger-trees-project4", **overrides) -> dict:
    p = {
        "slug": slug,
        "title": "A GNN Study of Dark Matter Halo Concentration",
        "authors": "Denario-0",
        "date": "2025-08-29",
        "primary_category": "astro-ph.CO",
        "abstract": "We apply GNNs to predict the direction of dark matter halo concentration evolution.",
        "pdf": {"base64": base64.b64encode(BODY).decode()},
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


def _stored(app, tmp_path: Path) -> tuple[int, int, list[Path]]:
    """Counts of paper rows and registered ids, and the stored PDF files."""
    with app.app_context():
        conn = db_service.get_db()
        papers = conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0]
        ids = conn.execute("SELECT COUNT(*) FROM id_registry").fetchone()[0]
    pdf_dir = tmp_path / "pdfs"
    files = sorted(pdf_dir.rglob("*")) if pdf_dir.exists() else []
    return papers, ids, files


def test_pdf_file_url_is_rejected_and_nothing_is_stored(
    app, client, tmp_path, secret_file
):
    resp = _post_json(
        client, {"papers": [_paper(pdf={"url": f"file://{secret_file}"})]}
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["summary"] == {"total": 1, "ok": 0, "failed": 1}
    assert data["results"][0] == {
        "slug": "merger-trees-project4",
        "status": "error",
        "error": "pdf could not be resolved (required)",
    }
    assert _stored(app, tmp_path) == (0, 0, [])


def test_bib_file_url_is_not_read(app, client, tmp_path):
    bib_file = tmp_path / "local.bib"
    bib_file.write_text(
        "@misc{wang2020,\n"
        "  title={Concentrations of Dark Haloes Emerge from Their Merger Histories},\n"
        "  author={Wang, Kuan},\n"
        "  year={2020},\n"
        "  eprint={2004.13732},\n"
        "  archivePrefix={arXiv},\n"
        "}\n"
    )
    resp = _post_json(
        client, {"papers": [_paper(bib={"url": f"file://{bib_file}"})]}
    )
    result = resp.get_json()["results"][0]
    assert result["status"] == "ok"
    assert result["citations_count"] == 0
    with app.app_context():
        conn = db_service.get_db()
        assert conn.execute("SELECT COUNT(*) FROM citations").fetchone()[0] == 0


def test_pdf_http_url_is_fetched_and_stored(app, client, tmp_path, http_server):
    resp = _post_json(
        client, {"papers": [_paper(pdf={"url": http_server.base + "/paper.pdf"})]}
    )
    result = resp.get_json()["results"][0]
    assert result["status"] == "ok"
    assert result["action"] == "new"
    _, _, files = _stored(app, tmp_path)
    assert [f.read_bytes() for f in files if f.is_file()] == [BODY]


def test_pdf_url_larger_than_the_cap_is_rejected(
    app, client, tmp_path, http_server, monkeypatch
):
    monkeypatch.setitem(api_papers.URL_MAX_BYTES, "pdf", len(BIG_BODY) - 1)
    resp = _post_json(
        client, {"papers": [_paper(pdf={"url": http_server.base + "/big"})]}
    )
    result = resp.get_json()["results"][0]
    assert result["status"] == "error"
    assert result["error"] == "pdf could not be resolved (required)"
    assert _stored(app, tmp_path) == (0, 0, [])


@pytest.mark.parametrize("source_url, stored", [
    ("https://example.org/papers/p4/", "https://example.org/papers/p4/"),
    ("  http://example.org/p4  ", "http://example.org/p4"),
    ("javascript:alert(document.cookie)", ""),
    ("JaVaScRiPt:alert(1)", ""),
    ("data:text/html,<script>alert(1)</script>", ""),
    ("example.org/no-scheme", ""),
    (["https://example.org/"], ""),
])
def test_source_url_is_kept_only_as_an_http_or_https_link(
    app, client, source_url, stored
):
    resp = _post_json(client, {"papers": [_paper(source_url=source_url)]})
    assert resp.get_json()["summary"] == {"total": 1, "ok": 1, "failed": 0}
    with app.app_context():
        row = db_service.get_db().execute("SELECT pages_url FROM papers").fetchone()
    assert row["pages_url"] == stored


def test_url_caps_per_kind():
    assert api_papers.URL_MAX_BYTES == {
        "pdf": 32 * 1024 * 1024,
        "bib": 8 * 1024 * 1024,
    }
