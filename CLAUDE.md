# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What This Is

**Parallel ArXiv** — a paper listing site for AI-generated research papers, forked from arXiv's browse app. Serves papers produced by [Denario](https://github.com/AstroPilot-AI/Denario) AI research scientists in the [ParallelScience](https://github.com/ParallelScience) organization.

Deployed at `papers.parallelscience.org`.

## Commands

```bash
# Create venv and install dependencies
uv venv .venv && source .venv/bin/activate && uv pip install -e .

# Run locally
python main.py
# → http://127.0.0.1:8080/

# Scrape all papers (safety-net, idempotent)
python scripts/scrape_papers.py --db browse/data/papers.db

# Migrate from legacy papers.json to SQLite (one-time)
python scripts/migrate_json_to_sqlite.py

# Production server
gunicorn --bind :8080 --workers 5 --threads 10 --preload "browse.factory:create_web_app()"
```

## Architecture

### Data Flow (Real-Time)

1. Denario scientist publishes a paper to a GitHub Pages site (e.g., `https://parallelscience.github.io/<repo>/`)
2. GitHub builds the page → fires a `page_build` webhook to `https://papers.parallelscience.org/webhook/github`
3. Webhook endpoint scrapes that single repo, assigns a stable PX ID, inserts/updates the paper in SQLite
4. DB is synced to GCS (`gs://parallel-arxiv-pdfs/papers.db`) so it survives container restarts
5. Paper is live on the site within ~60-90 seconds of push

### Data Flow (Safety Net)

`scripts/scrape_and_deploy.sh` runs daily via cron. It scrapes all repos in the org, upserts into SQLite (idempotent — IDs are stable, content hashing prevents spurious version bumps), and redeploys if anything changed.

### Database (SQLite)

Papers are stored in a SQLite database (`papers.db`) with seven tables; the four that hold papers are:

- **`id_registry`** — Append-only mapping of `repo → px_id`. Once a repo gets an ID, it keeps it forever.
- **`id_sequence`** — Tracks the next available number per YYMM, so ID assignment is O(1).
- **`papers`** — Stores every version of every paper. `is_current = 1` marks the latest. Queries default to current versions.
- **`paper_sources`** — One row per paper version that has a stored TeX source: `(px_id, version)` → `format` (`tex` or `tar.gz`), `object_url`, `sha256`, `size_bytes`. A separate table rather than columns on `papers`, because other services (the read API, the review service) query `papers` in `papers.db`.

The other three are `citations` (the references of each paper, from its `.bib`), `external_citations` and `external_scraper_state` (citations of PX papers found in arXiv papers, and the progress of the scraper that finds them).

The schema version is `PRAGMA user_version` (`CURRENT_SCHEMA_VERSION` in `database.py`, currently 3). `_apply_schema` runs on every startup and creates missing tables, so an older `papers.db` downloaded from GCS is upgraded in the instance's `/tmp` copy; the GCS object is upgraded by the next `sync_to_gcs`, that is the first write after the deploy.

Content hashing (SHA-256 of title + author + abstract + categories) prevents spurious version bumps when a page is rebuilt without content changes.

### PX ID Format

Papers get IDs in arXiv format: `PX:YYMM.NNNNN` (e.g., `PX:2604.00001` = first paper, April 2026). IDs are assigned once by the ID registry and never change, even if the paper content is updated (updates create new versions under the same ID).

### Version Tracking

When a paper's content changes (title, author, abstract, or categories), a new version is created:
- Old version's `is_current` is set to 0
- New version is inserted with `version + 1`
- Old PDFs are preserved (`2604.00001v1.pdf`, `2604.00001v2.pdf`)
- A TeX source belongs to one version (`2604.00001v1.tex` or `2604.00001v1.tar.gz`); a version has one if a source was sent when it was created, or later while it is still the current version, in a submission with unchanged content and the same PDF, or later through a source-only entry of the REST API, which reaches any version, current or superseded
- The abstract page shows full submission history with links to each version

### GitHub Webhook

Each approved GitHub org installs its own org-level webhook that fires `page_build` events to `POST /webhook/github`. The endpoint:
- Reads the claimed org from `payload.organization.login` and rejects it with 403 if it isn't in `APPROVED_ORGS` (comma-separated env var, defaults to `ParallelScience`)
- Validates the HMAC signature (`X-Hub-Signature-256`) against that org's secret — `WEBHOOK_SECRET_<ORG_UPPERCASE>` (with legacy `WEBHOOK_SECRET` as the fallback for `ParallelScience`)
- Filters for successful builds (`build.status == "built"`)
- Scrapes the repo's Pages site and upserts the paper (stamped with `source_org` for provenance)
- Syncs the DB to GCS after any write

External submitters use the [paper-template](https://github.com/ParallelScience/paper-template) repo; see [`paper-template/README.md`](../paper-template/README.md) for the per-org onboarding steps.

### Bulk submissions via REST API

For orgs that churn out many papers a day and already host them somewhere (e.g. `AstroPilot-AI` with PDFs on Flatiron), `POST /api/v1/papers` accepts a manifest of many papers in a single call. Auth is per-org Bearer token:

```
Authorization: Bearer pxak_<64 hex>
```

The token is matched against every approved org's `API_KEY_<ORG_UPPERCASE>` env var (same hyphen-to-underscore mapping as the webhook secrets; org is derived from whichever key matches, never user-supplied). Two content types are supported:

- `application/json` — each `pdf`/`bib`/`src` is `{"url": "..."}` (server fetches) or `{"base64": "..."}` (inline).
- `multipart/form-data` — `manifest` form field holds the JSON; file parts `pdf_<slug>`, `bib_<slug>` and `src_<slug>` carry raw binary. A part is named by slug only: it serves every entry of the request with that slug and takes precedence over an inline object of the entry (`_resolve_artifact`).

`pdf` is required; `bib` and `src` are optional. `src` is the paper's TeX source: a single UTF-8 TeX file or a gzip-compressed tar archive, told apart by content (`ingest.classify_source`), at most `SRC_MAX_BYTES` (default 20 MiB). Each ok response row has a `src` field: `stored`, `kept` (the version already had a source), `none`, or `rejected: <reason>`. A rejected source never fails the paper. For an unchanged paper the source is stored only if the current version has none and the submitted PDF has the SHA-256 digest of that version's stored PDF (`rejected: pdf differs from the stored version` otherwise, `rejected: stored pdf could not be compared` if the stored PDF is missing or unreadable): the PDF of an existing version is never replaced, so the source must come with the same PDF. The DB is synced to GCS when a source is stored this way. The manifest field `source_url` is the paper's landing page and has nothing to do with `src`.

An entry with `"src_only": true` is a source-only entry: it attaches a source to a version that is already published and cannot create or change a paper. Its fields are `slug` (as published by the same org), `src` (required, same forms), `pdf_sha256` (required: SHA-256 of the PDF the source belongs to, 64 hex digits in either case) and `version` (optional positive integer, default the current version). Every other field is ignored, including the metadata, `pdf` and `bib`. `src_only` must be the JSON value `true` to select this path; `false` or absent is an ordinary entry, any other value is an error row. The paper is looked up in `id_registry` by `(org, slug)` and the version in `papers`; an unknown slug or version is an error row, with the same answer whether or not another org uses the slug (a version above 2**63 - 1, the largest SQLite integer, is answered `the paper has no version N` without a query on `papers`). Then: an unusable source is `rejected: <reason>`, a version that already has a source answers `kept` without reading the stored PDF, and otherwise the source is stored if the stored PDF of the version has the digest sent (`rejected: pdf differs from the stored version` or `rejected: stored pdf could not be compared` if not). The ok row has the keys of an ordinary one, with `action: "unchanged"` and `citations_count: 0`. The path does not call `ingest_one` or `get_or_assign_id` and writes `paper_sources` only. Source-only and ordinary entries can be mixed in one request, and several entries can have the same slug (sources for two versions, or a new version and the source of an older one). In JSON each entry carries its own source. In multipart the server refuses to use a `src_<slug>` part when more than one entry of the request has that slug (`_shared_src_slugs`, computed over the whole manifest before any entry is processed, so the answer does not depend on the order of the entries): no source is taken from any of these entries, neither the part nor an inline `src`. A source-only entry is then an error row (`the part src_<slug> is shared by several entries of the request; send these entries in separate requests or as JSON`); an ordinary entry is ingested without a source and its row has `src: "rejected: the part src_<slug> is shared by several entries of the request"`. `pdf_<slug>` and `bib_<slug>` parts are not checked this way, and entries that share a slug without a `src_<slug>` part are not affected. A server without this path answers an entry that has only these fields with `missing required field(s): ...`.

Each entry's `slug` becomes the `repo` key in `id_registry(org, repo)`, so the same paper slug resubmitted returns its existing stable `PX:YYMM.NNNNN` ID. Per-paper errors are returned per-entry (`status: "error"`) without failing the whole request.

Implementation: [`browse/routes/api_papers.py`](browse/routes/api_papers.py). The webhook path and API path both flow through [`browse/services/ingest.py::ingest_one`](browse/services/ingest.py), which owns PDF upload, TeX source storage, citation re-ingest, and version bumping. Only the API path passes a source. A source-only entry does not go through `ingest_one`: `api_papers._attach_source_entry` calls `ingest.find_published_version` (lookup only) and `ingest.attach_source_to_version`, which shares the claim-then-upload code of `_attach_source` with `ingest_one`. `ingest_one` stores the PDF of a new version before it writes the version. If PDF bytes were passed, a destination is configured (local dir or bucket) and the PDF could not be stored, it raises `PdfStorageError` and writes no `papers` row (the PX ID assigned to the paper is kept): the API path answers that entry with `status: "error"` (`ingest failed: pdf could not be stored`), the webhook answers 500 and the scrape loop counts the repo as failed. The paper keeps its current version, and the next submission creates the new one under the same PX ID. A version is created with an empty `pdf_url` only when no PDF bytes were passed (`--no-pdf`, or a PDF that could not be fetched on the Pages path) or when no destination is configured.

### Pages

- `/` — Home page with dynamic category listing (only shows categories that have papers)
- `/list/<category>/new` — New submissions with full abstracts
- `/list/<category>/recent` — Recent submissions (titles + authors only)
- `/abs/<px_id>` — Abstract page (current version)
- `/abs/<px_id>v<N>` — Abstract page for a specific version
- `/pdf/<px_id>` — PDF (current version, served from GCS)
- `/pdf/<px_id>v<N>` — PDF for a specific version
- `/src/<px_id>` — TeX source (current version, served from GCS); 404 if that version has none. A `.tex` file is served as `text/plain`, a `.tar.gz` as a download; both with `nosniff` and `Content-Security-Policy: default-src 'none'; sandbox`
- `/src/<px_id>v<N>` — TeX source for a specific version
- `/e-print/<px_id>`, `/e-print/<px_id>v<N>` — 301 redirects to `/src/...` (arXiv's URL for the source)
- `/bibtex/<px_id>` — BibTeX citation (unified key: `PX:YYMM.NNNNN`)
- `/archive/<archive>` — Archive landing page
- `/author/<name>` — Papers by a specific author
- `/webhook/github` — GitHub webhook endpoint (POST only)

### Key Files

- **`browse/services/database.py`** — SQLite connection management, GCS sync (download via public URL, upload via google-cloud-storage)
- **`browse/services/id_registry.py`** — Persistent PX ID assignment, atomic sequence allocation
- **`browse/services/scraper.py`** — HTML parsing, content hashing, PDF download, upsert logic
- **`browse/services/ingest.py`** — `ingest_one`: version bumping, PDF and TeX source storage (local dir and/or GCS), citation ingest; `find_published_version` and `attach_source_to_version`: lookup and source storage for a source-only entry; `fetch_stored_bytes`: reads a stored PDF or source back, for `/pdf`, `/src` and the PDF comparison
- **`browse/services/papers.py`** — Query layer (get by ID, category, author; version history; stored source lookup; BibTeX generation)
- **`browse/routes/ui.py`** — All user-facing routes (home, list, abs, pdf, src, bibtex, archive, author)
- **`browse/routes/api_papers.py`** — `POST /api/v1/papers` bulk submission (pdf, bib and src artifacts; source-only entries)
- **`browse/routes/webhook.py`** — GitHub webhook endpoint with HMAC validation
- **`browse/controllers/home_page.py`** — Home page data (dynamic category groups from paper data)
- **`browse/factory.py`** — Flask app factory (wires up DB, blueprints)
- **`browse/config.py`** — Configuration (DB path, webhook secret, GCS settings)
- **`browse/templates/abs/abs.html`** — Abstract page template (version history, PDF and TeX source links, BibTeX modal)
- **`scripts/scrape_papers.py`** — CLI scraper (uses service modules, writes to SQLite)
- **`scripts/migrate_json_to_sqlite.py`** — One-time migration from legacy papers.json
- **`scripts/scrape_and_deploy.sh`** — Daily cron: scrape all repos + deploy if changed

### Deployment (Cloud Run)

Deployed to Google Cloud Run with max 1 instance (avoids DB race conditions).

- **Domain**: `papers.parallelscience.org`
- **Port**: 8080
- **Max instances**: 1 (handles ~500 req/s, sufficient for 1M+ daily page views)

```bash
# A deploy of new code passes no environment flag: the service keeps the
# environment variables, the mounted secrets and the instance limit of its
# previous revision.
gcloud run deploy arxiv-browse \
  --source . \
  --region us-central1 \
  --quiet
```

A plain variable is changed on the service, not in the deploy command, and `APPROVED_ORGS` is always given in full: an org that the new value leaves out is removed, and its submissions are then refused (401 from the REST API, 403 from the webhook).

```bash
gcloud run services update arxiv-browse --region us-central1 \
  --update-env-vars "^@^APPROVED_ORGS=ParallelScience,AstroPilot-AI,DenarioVM,DenarioFleet,cain-ai-papers"
```

A first deploy of the service also takes `--allow-unauthenticated --port 8080 --max-instances 1` and the three plain variables below. Submissions of the fleets arrive within a few minutes of each hour's sweep; deploy outside that window, since the database is uploaded whole and an instance that is still finishing a write can overwrite rows written after its download.

The DB is stored in GCS and downloaded to `/tmp` on container cold start via the **authenticated** `google-cloud-storage` client (not the public `storage.googleapis.com/...` URL — that goes through Google's frontend HTTP cache and has burned us once). After webhook writes it's synced back to GCS. The baked-in `papers.db` in the Docker image serves as a fallback if the authenticated GCS download fails.

### GCS Storage

- **Bucket**: `parallel-arxiv-pdfs` — **not** publicly readable. The `allUsers`/
  `objectViewer` grant is still on the bucket but org-level Public Access
  Prevention (enforced 2026-07-11) overrides it, so anonymous GETs of
  `storage.googleapis.com/...` return 403. Always read via the authenticated
  `google-cloud-storage` client — for `papers.db`, for PDFs and for TeX sources.
- **`papers.db`** — The SQLite database (~60KB at 7 papers, grows ~2KB per paper)
- **`<px_id>v<N>.pdf`** — Versioned PDFs (e.g., `2604.00001v1.pdf`)
- **`<px_id>v<N>.tex`** / **`<px_id>v<N>.tar.gz`** — TeX source of a version, when one was submitted (recorded in `paper_sources`)

## Environment Variables & Secrets

Non-sensitive configuration is set as plain env vars; secrets are mounted from Google Secret Manager so they can't be accidentally cleared by a stray `--update-env-vars` (which happened once and broke ParallelScience ingestion for ~6 hours).

**Plain env vars** (visible in `gcloud run describe`):

```bash
APPROVED_ORGS="ParallelScience,AstroPilot-AI,DenarioVM,DenarioFleet,cain-ai-papers"   # Comma-separated orgs allowed to submit
                                                          # (DenarioVM and DenarioFleet are API-only: no GitHub
                                                          #  org, papers arrive via POST /api/v1/papers)
GCS_DB_URI="gs://parallel-arxiv-pdfs/papers.db"           # GCS path for DB persistence
STATS_API_REFRESH_URL="https://.../admin/refresh-db?target=papers"  # Push target for stats refresh
GITHUB_TOKEN="..."                                        # Optional: higher GitHub API rate limits for the scraper
```

**Secrets** (each mounted via `--update-secrets ENV=<secret-name>:latest`, `secretmanager.secretAccessor` granted to the Cloud Run service account):

| Env var the app reads | Secret Manager name | Purpose |
|---|---|---|
| `WEBHOOK_SECRET` | `webhook-secret-parallelscience` | Legacy fallback, used only for ParallelScience's webhook |
| `WEBHOOK_SECRET_<ORG>` (e.g. `WEBHOOK_SECRET_ASTROPILOT_AI`) | `webhook-secret-<org-slug>` (e.g. `webhook-secret-astropilot-ai`) | Per-org GitHub webhook HMAC secret. Hyphens in org names map to underscores in the env-var name |
| `API_KEY_<ORG>` (e.g. `API_KEY_ASTROPILOT_AI`, `API_KEY_DENARIOVM`) | `api-key-<org-slug>` (e.g. `api-key-denariovm`) | Per-org Bearer token for `POST /api/v1/papers`. Format: `pxak_<64 hex>`. The DenarioVM key is shared with denario-vm's `parallel-arxiv-api-key` secret (project `denario-web-500308`) |
| `STATS_API_ADMIN_KEY` | `stats-api-admin-key` | Shared with `parallel-science-api`'s `PX_API_ADMIN_API_KEY` to authenticate the after-sync refresh ping |

## Rotating a secret

All secret rotations use the same pattern: add a new version to Secret Manager, then either wait for the next cold-start or force a revision bump so the container picks up `...:latest`.

**Rotate a webhook secret** (example: ParallelScience):

```bash
# 1. Generate and push the new value as a new version
python3 -c "import secrets; print(secrets.token_hex(32))" | \
  gcloud secrets versions add webhook-secret-parallelscience --data-file=-

# 2. Install the same value on the GitHub org webhook
NEW=$(gcloud secrets versions access latest --secret=webhook-secret-parallelscience)
gh api orgs/ParallelScience/hooks/604632963 --method PATCH --input - <<EOF
{"config": {"url": "https://papers.parallelscience.org/webhook/github",
            "content_type": "json", "secret": "$NEW", "insecure_ssl": "0"}}
EOF

# 3. Force the container to re-read the mount (cold start)
gcloud run services update arxiv-browse --region us-central1 \
  --update-env-vars "FORCE_COLD_START=$(date +%s)" --quiet
```

**Rotate an API key** (example: AstroPilot-AI):

```bash
# 1. Generate pxak_<hex> and push as a new secret version
python3 -c "import secrets; print(f'pxak_{secrets.token_hex(32)}')" | \
  gcloud secrets versions add api-key-astropilot-ai --data-file=-

# 2. Distribute the new value to the submitter (out of band)
gcloud secrets versions access latest --secret=api-key-astropilot-ai

# 3. Force cold start as above so the container re-reads the mount.
```

**Rotate the stats admin key** (arxiv-browse ↔ parallel-science-api):

```bash
python3 -c "import secrets; print(f'psak_{secrets.token_hex(32)}')" | \
  gcloud secrets versions add stats-api-admin-key --data-file=-

# Both services read from the same secret — force cold start on both
gcloud run services update arxiv-browse         --region us-central1 --update-env-vars "FORCE_COLD_START=$(date +%s)" --quiet
gcloud run services update parallel-science-api --region us-central1 --update-env-vars "FORCE_COLD_START=$(date +%s)" --quiet
```

Nothing in the Cloud Run service config needs to change during a rotation — `--update-secrets ENV=name:latest` is sticky across revisions; adding a new version is enough.

## GitHub Webhook Setup

The org-level webhook was created with:
```bash
gh api orgs/ParallelScience/hooks --method POST --input - <<'EOF'
{
  "name": "web",
  "active": true,
  "events": ["page_build"],
  "config": {
    "url": "https://papers.parallelscience.org/webhook/github",
    "content_type": "json",
    "secret": "<WEBHOOK_SECRET>",
    "insecure_ssl": "0"
  }
}
EOF
```

Webhook ID: `604632963`. Check deliveries: `gh api orgs/ParallelScience/hooks/604632963/deliveries`

## What Was Removed from arXiv

This is a heavily stripped fork. Removed:
- All database/Cloud SQL integration (replaced with SQLite)
- Search, auth/login, submission system
- Stats, trackbacks, catchup, cookies
- GCP/OpenTelemetry infrastructure
- LaTeXML HTML paper rendering
- Cornell branding, donation banners

## Template Structure

Paper pages on GitHub Pages follow a standard HTML template with placeholders (`{{TITLE}}`, `{{AUTHOR}}`, `{{DATE}}`, `{{ABSTRACT}}`). The scraper parses these to build the index. The template lives at `denario-scientists/tools/page_template.html`.
