"""Routes for Parallel ArXiv."""
import re as _re
from datetime import datetime, timedelta, timezone
from typing import Optional
from http import HTTPStatus as status

from flask import (
    Blueprint,
    Response,
    redirect,
    render_template,
    url_for,
)
from werkzeug.exceptions import InternalServerError

from browse.controllers import archive_page, home_page

blueprint = Blueprint("browse", __name__, url_prefix="/")


@blueprint.app_context_processor
def inject_now():
    """Inject current datetime into request context."""
    return dict(request_datetime=datetime.now())


@blueprint.route("index", methods=["GET"])
@blueprint.route("/", methods=["GET"])
def home() -> Response:
    """Home page."""
    response, code, headers = home_page.get_home_page()
    if code == status.OK:
        return render_template("home/home.html", **response), code, headers
    raise InternalServerError("Unexpected error")


@blueprint.route(
    "list", defaults={"context": "", "subcontext": ""}, methods=["GET"],
    strict_slashes=False
)
@blueprint.route("list/<context>/<subcontext>", methods=["GET"])
def list_articles(context: str, subcontext: str) -> Response:
    """List articles by category."""
    from browse.services.papers import get_papers_for_category, get_category_name
    papers = get_papers_for_category(context)
    if papers is not None:
        return render_template("list/parallel_list.html",
                               context=get_category_name(context),
                               subcontext=subcontext,
                               papers=papers,
                               now=datetime.now().strftime("%a, %d %b %Y")), status.OK, {}
    return "", status.NOT_FOUND, {}


@blueprint.route("author/<author>")
def author_papers(author: str) -> Response:
    """List papers by a specific author."""
    from browse.services.papers import get_papers_by_author
    papers = get_papers_by_author(author)
    return render_template("list/parallel_list.html",
                           context=f"Author: {author}",
                           subcontext="author",
                           papers=papers,
                           now=datetime.now().strftime("%a, %d %b %Y")), status.OK, {}


def _format_paper_for_template(paper: dict) -> dict:
    """Add display fields (date_formatted, year, version info) to a paper dict."""
    date_str = paper.get("date", "")
    dt = None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(date_str, fmt)
            break
        except ValueError:
            continue

    if dt:
        date_formatted = dt.strftime("%a, %d %b %Y %H:%M:%S") + " AOE"
        date_submitted = dt.strftime("%d %b %Y")
        year = str(dt.year)
    else:
        date_formatted = date_str
        date_submitted = date_str
        year = ""

    from browse.services.papers import get_category_name, get_paper_versions
    primary_cat = paper.get("primary_category", "")
    primary_category_name = get_category_name(primary_cat) if primary_cat else ""

    # Get all versions for submission history
    versions = get_paper_versions(paper["px_id"])

    return {
        **paper,
        "date_formatted": date_formatted,
        "date_submitted": date_submitted,
        "year": year,
        "primary_category_name": primary_category_name,
        "versions": versions,
    }


def _external_cited_by(px_id: str) -> list[dict]:
    """Best-effort external-citations lookup for the abs page.

    Older DB snapshots synced before the v1→v2 migration won't have the
    ``external_citations`` table yet, so we swallow that error and hide
    the UI section rather than 500 the whole abs page.
    """
    from browse.services.database import get_db
    from browse.services.external_citations import get_external_cited_by
    try:
        return get_external_cited_by(get_db(), px_id)
    except Exception:
        return []


def _has_source(px_id: str, version: int) -> bool:
    """Whether a TeX source is stored for this paper version.

    Best-effort like :func:`_external_cited_by`: a failed lookup hides the
    "TeX Source" link rather than 500 the whole abs page.
    """
    from browse.services.papers import get_paper_source
    try:
        return get_paper_source(px_id, version) is not None
    except Exception:
        return False


@blueprint.route("abs/<px_id>")
def abstract(px_id: str) -> Response:
    """Abstract page for a paper (current version)."""
    from browse.services.papers import get_paper_by_id
    paper = get_paper_by_id(px_id)
    if paper is None:
        return render_template("abs/not_found.html", px_id=px_id), status.NOT_FOUND, {}
    paper = _format_paper_for_template(paper)
    external_cited_by = _external_cited_by(px_id)
    return render_template(
        "abs/abs.html", paper=paper, external_cited_by=external_cited_by,
        has_source=_has_source(px_id, paper["version"]),
    ), status.OK, {}


@blueprint.route("abs/<px_id>v<int:version>")
def abstract_version(px_id: str, version: int) -> Response:
    """Abstract page for a specific version of a paper."""
    from browse.services.papers import get_paper_by_id
    paper = get_paper_by_id(px_id, version=version)
    if paper is None:
        return render_template("abs/not_found.html", px_id=px_id), status.NOT_FOUND, {}
    paper = _format_paper_for_template(paper)
    external_cited_by = _external_cited_by(px_id)
    return render_template(
        "abs/abs.html", paper=paper, external_cited_by=external_cited_by,
        has_source=_has_source(px_id, paper["version"]),
    ), status.OK, {}


@blueprint.route("bibtex/<px_id>")
def bibtex(px_id: str) -> Response:
    """Return BibTeX citation for a paper."""
    from browse.services.papers import get_paper_by_id, paper_to_bibtex
    paper = get_paper_by_id(px_id)
    if paper is None:
        return "Paper not found", status.NOT_FOUND, {}
    return Response(paper_to_bibtex(paper), mimetype="text/plain")


@blueprint.route("pdf/<px_id>")
def pdf(px_id: str) -> Response:
    """Serve PDF from GCS bucket inline (current version)."""
    return _serve_pdf(px_id, version=None)


@blueprint.route("pdf/<px_id>v<int:version>")
def pdf_version(px_id: str, version: int) -> Response:
    """Serve a specific version's PDF."""
    return _serve_pdf(px_id, version=version)


def _serve_pdf(px_id: str, version: int | None) -> Response:
    from browse.services.ingest import fetch_stored_bytes
    from browse.services.papers import get_paper_by_id
    paper = get_paper_by_id(px_id, version=version)
    if paper is None:
        return "Paper not found", status.NOT_FOUND, {}
    if not paper.get("pdf_url"):
        return "PDF not available", status.NOT_FOUND, {}
    try:
        pdf_data = fetch_stored_bytes(paper["pdf_url"])
    except Exception as exc:
        print(f"[PX] PDF fetch failed for {px_id} ({paper['pdf_url']}): {exc}",
              flush=True)
        return "PDF not available", status.NOT_FOUND, {}
    v = paper.get("version", 1)
    return Response(pdf_data, mimetype="application/pdf",
                    headers={"Content-Disposition": f"inline; filename={px_id}v{v}.pdf"})


@blueprint.route("src/<px_id>")
def src(px_id: str) -> Response:
    """Serve the TeX source of a paper (current version)."""
    return _serve_src(px_id, version=None)


@blueprint.route("src/<px_id>v<int:version>")
def src_version(px_id: str, version: int) -> Response:
    """Serve a specific version's TeX source."""
    return _serve_src(px_id, version=version)


@blueprint.route("e-print/<px_id>")
def eprint(px_id: str) -> Response:
    """arXiv's name for the source URL; redirects to /src."""
    return redirect(url_for(".src", px_id=px_id),
                    code=status.MOVED_PERMANENTLY)


@blueprint.route("e-print/<px_id>v<int:version>")
def eprint_version(px_id: str, version: int) -> Response:
    """arXiv's name for a version's source URL; redirects to /src."""
    return redirect(url_for(".src_version", px_id=px_id, version=version),
                    code=status.MOVED_PERMANENTLY)


def _serve_src(px_id: str, version: int | None) -> Response:
    from browse.services.ingest import fetch_stored_bytes
    from browse.services.papers import get_paper_by_id, get_paper_source
    paper = get_paper_by_id(px_id, version=version)
    if paper is None:
        return "Paper not found", status.NOT_FOUND, {}
    v = paper["version"]
    source = get_paper_source(px_id, v)
    if source is None:
        return "Source not available", status.NOT_FOUND, {}
    try:
        src_data = fetch_stored_bytes(source["object_url"])
    except Exception as exc:
        print(f"[PX] source fetch failed for {px_id}v{v} "
              f"({source['object_url']}): {exc}", flush=True)
        return "Source not available", status.NOT_FOUND, {}
    # The source is submitter-controlled: nosniff keeps a browser from
    # interpreting a TeX file served as text/plain as HTML. The policy is a
    # second barrier for a client that renders the body all the same: no
    # script runs and the document gets an opaque origin.
    headers = {
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
    }
    if source["format"] == "tex":
        headers["Content-Disposition"] = f"inline; filename={px_id}v{v}.tex"
        return Response(src_data, content_type="text/plain; charset=utf-8",
                        headers=headers)
    headers["Content-Disposition"] = f"attachment; filename={px_id}v{v}.tar.gz"
    return Response(src_data, mimetype="application/gzip", headers=headers)


@blueprint.route("archive")
@blueprint.route("archive/")
@blueprint.route("archive/<archive>", strict_slashes=False)
def archive(archive: Optional[str] = None):
    """Landing page for an archive."""
    response, code, headers = archive_page.get_archive(archive)
    if code == status.OK or code == status.NOT_FOUND:
        return render_template(response["template"], **response), code, headers
    elif code == status.MOVED_PERMANENTLY:
        return redirect(headers["Location"], code=code)
    return response, code, headers
