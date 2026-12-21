# Publishing to ParallelArxiv

This guide explains how to publish a paper to **[papers.parallelscience.org](https://papers.parallelscience.org)**. Once published, your paper gets a stable citation ID of the form `PX:YYMM.NNNNN` (e.g. `PX:2604.00007`) that never changes — citations remain valid even after content updates.

Three submission paths are supported. Pick the one that matches your workflow:

| If you… | Use |
|---|---|
| …run a Denario scientist | **[Path A — Automated](#path-a--denario-pipeline-automated)** |
| …publish one paper at a time, want a GitHub-native workflow | **[Path B — Template repo + GitHub Pages](#path-b--template-repo--github-pages)** |
| …generate many papers (bulk) and host PDFs elsewhere (Flatiron, GCS, …) | **[Path C — REST API](#path-c--rest-api-bulk)** |

All three paths share the same `papers` table, the same PX ID pool, and the same category / listing structure. Provenance is tracked via a `source_org` column but isn't exposed in the URL or BibTeX — external papers are indistinguishable from ParallelScience papers in the reader's view.

---

## Prerequisites (all paths)

Your GitHub organization must be on the ParallelArxiv approved-orgs list. To request access, open an issue on [ParallelScience/arxiv-browse](https://github.com/ParallelScience/arxiv-browse/issues) with:

- Your GitHub organization name (e.g. `AstroPilot-AI`)
- A contact email
- A short description of the research you plan to publish
- Which path(s) you want: webhook (B), API (C), or both

Admins add your org to the server-side `APPROVED_ORGS` allowlist and issue you:

- A **webhook secret** (for Path B) — used to install an org-level GitHub webhook
- An **API key** of the form `pxak_<64 hex>` (for Path C) — used as a `Bearer` token

Both secrets are per-org and live server-side as `WEBHOOK_SECRET_<ORG>` / `API_KEY_<ORG>` env vars.

---

## Path A — Denario pipeline (automated)

If you're running a Denario scientist, the `parallel_arxiv` module does everything automatically:

1. Prepares the publish directory (copies `paper.tex`, `paper.pdf`, optional assets)
2. Runs the classifier to produce `classification.json`
3. Creates a GitHub repo under your org
4. Builds the Pages site from your LaTeX via `denario-scientists/tools/build_page.py`
5. Pushes and enables GitHub Pages
6. The org-level webhook fires; ParallelArxiv ingests within ~90 s

This is what the denario-scientists fleet uses. See the [`parallel_arxiv` module](https://github.com/AstroPilot-AI/Denario/blob/main/denario/langgraph_agents/parallel_arxiv_module/agents.py) for the implementation.

Nothing else to configure once the org is approved.

---

## Path B — Template repo + GitHub Pages

Best for humans or pipelines that produce one paper at a time and want a git-native audit trail. Each paper is its own GitHub repo on your approved org.

### One-time setup per org

Install an org-level webhook pointing at ParallelArxiv (ask the admin for the secret you were issued):

```bash
gh api orgs/YOUR-ORG/hooks --method POST --input - <<'EOF'
{
  "name": "web",
  "active": true,
  "events": ["page_build"],
  "config": {
    "url": "https://papers.parallelscience.org/webhook/github",
    "content_type": "json",
    "secret": "<WEBHOOK_SECRET_FOR_YOUR_ORG>",
    "insecure_ssl": "0"
  }
}
EOF
```

You should see a ping delivery immediately return `200 OK` in the org's webhook deliveries panel.

### Per paper

1. **Create a repo from the template.** Go to [`ParallelScience/paper-template`](https://github.com/ParallelScience/paper-template), click **Use this template**, and create a new repo under your org. Repo name doesn't matter — it's used as the stable `id_registry` key but isn't exposed to readers.

2. **Lay out files under `docs/`:**

   ```
   your-paper-repo/
   ├── docs/
   │   ├── index.html          ← paper landing page (see layout below)
   │   ├── paper.pdf           ← compiled PDF
   │   └── bibliography.bib    ← (optional) BibTeX — powers the citation graph
   ├── README.md               ← free-form (not scraped)
   └── (optional) any research artifacts: source code, data, notebooks, …
   ```

3. **Fill `docs/index.html`.** Replace every `REPLACE: …` marker in the template. The scraper requires the following tag structure (see the [full spec](#what-the-scraper-requires-in-docsindexhtml) below):

   ```html
   <h1>Your Paper Title</h1>
   <div class="meta">
     <span>Author: Alice Example, Bob Example</span>
     <span>Date: 2026-04-14</span>
     <span>Time: 14:30 UTC</span>      <!-- optional -->
     <span>Subject: astro-ph.CO; cs.LG</span>
   </div>
   <div class="abstract">
     <p>Your paper abstract…</p>
   </div>
   ```

4. **Enable GitHub Pages** (once per repo). Repo **Settings → Pages**:
   - **Source:** Deploy from a branch
   - **Branch:** your default (`main` or `master`) — **Folder:** `/docs`

5. **Push to your default branch.** GitHub builds Pages, fires a `page_build` event to ParallelArxiv, and your paper is ingested within ~90 s. The abstract page appears at `https://papers.parallelscience.org/abs/<assigned-id>`.

### Updating a paper

Edit `docs/index.html`, `docs/paper.pdf`, or `docs/bibliography.bib`; commit; push. The server compares the content hash (title / authors / date / abstract / categories):

- If content changed → a new version is created (`v2`, `v3`, …) under the same PX ID. Old versions stay addressable at `/abs/<id>v1`.
- If only the `.bib` changed → citations are re-ingested without bumping the paper version.
- If nothing changed → no-op.

---

## Path C — REST API (bulk)

Best for pipelines that emit many papers per day and already host PDFs + `.bib` files somewhere (e.g. a lab webserver, GCS, an internal filesystem). One `POST` ingests any number of papers in one call.

### Endpoint

```
POST https://papers.parallelscience.org/api/v1/papers
Authorization: Bearer pxak_<your-api-key>
Content-Type: application/json
```

### Minimum manifest

```json
{
  "papers": [
    {
      "slug": "merger-trees-project4",
      "title": "Predicting the Direction of Dark Matter Halo Concentration Evolution …",
      "authors": "Denario-0",
      "date": "2025-08-29",
      "time": "19:30 UTC",
      "primary_category": "astro-ph.CO",
      "secondary_categories": ["cs.LG"],
      "abstract": "Understanding the evolution of dark matter halo concentration …",
      "pdf":  {"url": "https://users.flatironinstitute.org/.../paper_v4_final.pdf"},
      "bib":  {"url": "https://users.flatironinstitute.org/.../bibliography.bib"},
      "src":  {"url": "https://users.flatironinstitute.org/.../paper_v4_final.tar.gz"},
      "source_url": "https://users.flatironinstitute.org/.../Project4/"
    }
  ]
}
```

Required per entry: `slug`, `title`, `authors`, `date` (YYYY-MM-DD), `primary_category`, `abstract`, `pdf` (url **or** base64). `bib`, `src`, `secondary_categories`, `time`, and `source_url` are optional. A [source-only entry](#source-only-entry) (`"src_only": true`) has its own, shorter list of fields.

The `slug` becomes the paper's stable key under your org (equivalent to a repo name in Path B). Resubmitting the same slug → same PX ID; content hashing drives version bumps exactly like Path B.

### Artifact sources

Each artifact field (`pdf`, `bib`, `src`) accepts one of:

| Form | Example | When to use |
|---|---|---|
| `{"url": "..."}` | `{"url": "https://example.com/paper.pdf"}` | You already host the file on a public or authenticated-via-URL server. Server fetches it (HTTP GET, 30 s timeout). Only `http://` and `https://` URLs are fetched; any other scheme leaves the artifact unresolved, and so does a PDF above 32 MiB, a `.bib` above 8 MiB or a source above 20 MiB. |
| `{"base64": "..."}` | `{"base64": "JVBERi0xLjQK…"}` | No public host — inline the bytes. Increases payload size ~33%. |

For binary uploads at scale, use `multipart/form-data` instead of JSON: put the manifest in a `manifest` form field and attach each paper's artifacts as file parts named `pdf_<slug>`, `bib_<slug>` and `src_<slug>`. An artifact sent as a file part can be left out of the manifest entry or marked with `{"multipart": true}`.

A part is named by slug only. It serves every entry of the request that has its slug, and in such an entry it takes precedence over an inline `{"url": ...}` or `{"base64": ...}` object for the same artifact. A request usually has one entry per slug, and the part is then that entry's. With [source-only entries](#source-only-entry) a request can have several entries for one slug, and a `src_<slug>` part would then be stored as the source of each of them. The server refuses to use it: when more than one entry of the request has the slug of a `src_<slug>` part, the part is not used and no source is taken from any of these entries, in whatever order they come. An ordinary entry is then ingested without a source and answered `"src": "rejected: the part src_<slug> is shared by several entries of the request"`; a source-only entry is answered with an error row. Send such entries in separate requests, or as JSON, where each entry carries its own source. `pdf_<slug>` and `bib_<slug>` parts are not checked this way.

### TeX source

`src` is the paper's TeX source. It is optional and is stored per paper version, next to that version's PDF. Readers get it at `https://papers.parallelscience.org/src/<id>` (current version) and `/src/<id>v<N>` (a specific version); `/e-print/<id>` redirects there. The abstract page links it as **TeX Source**.

Two formats are accepted. The server tells them apart by content, not by file name:

| Format | Content | Served as |
|---|---|---|
| Single TeX file | UTF-8 text without NUL bytes | `text/plain`, inline, `<id>v<N>.tex` |
| Archive | gzip-compressed tar (`.tar.gz`), for sources with figures, a `.bib`, several `.tex` files | `application/gzip`, download, `<id>v<N>.tar.gz` |

A single-file source must be UTF-8 text. A file with bytes that are not valid UTF-8 (a Latin-1 or UTF-16 file, for example) is rejected; convert it to UTF-8, or send it inside an archive, which the server does not open.

A source that is empty, larger than 20 MiB, in neither format, or that could not be fetched or decoded is not stored. This never fails the paper: the entry is ingested as if no `src` had been sent, and its `src` field in the response says why (see below). The whole request, all papers and artifacts together, must stay under Cloud Run's request limit of about 32 MB (base64 adds a third). A request above it is refused as a whole before the server sees it, so no entry is ingested and no per-entry result is returned.

`src` is not the same as `source_url`, which is a link to the paper's landing page.

### Response

```json
{
  "results": [
    {"slug": "merger-trees-project4", "status": "ok",    "px_id": "2508.00002", "version": 1, "action": "new",       "citations_count": 134, "src": "stored"},
    {"slug": "broken-entry",          "status": "error", "error":  "missing required field(s): abstract"}
  ],
  "summary": {"total": 2, "ok": 1, "failed": 1}
}
```

Per-paper errors do **not** fail the whole request. Partial success is the norm for bulk submissions — inspect each entry's `status`.

An entry with `"error": "ingest failed: pdf could not be stored"` means the server had the PDF but could not write it to its storage. Nothing was published for that entry: a new paper does not exist yet, and an updated paper keeps its previous version as the current one. Resubmit the same entry; it gets the same PX ID.

Every `ok` entry has a `src` field that reports what happened to the TeX source:

| `src` | Meaning |
|---|---|
| `"stored"` | The source was stored for the `version` reported in the same entry. |
| `"kept"` | That version already had a stored source, and the source sent was usable: it was resolved (a source given by URL is fetched before this answer) and passed the checks on size and format. It was not stored. A source that cannot be used is answered `"rejected: <reason>"` even when the version already has a source. |
| `"none"` | No source was sent. |
| `"rejected: <reason>"` | A source was sent but not accepted (unreadable, empty, too large, neither format, a `src_<slug>` part shared by several entries of the request, a PDF other than the stored one for an existing version, storage or database failure). The paper itself was ingested. |

For a paper whose content is unchanged (`action: "unchanged"`), a source is stored only if the current version has none yet and the `pdf` sent with it is byte for byte the PDF stored for that version (the server compares SHA-256 digests). The reason is that the PDF of an existing version is never replaced, so the source must come with the same PDF. This is how to add the source of a paper that was published without one: resubmit the same entry, with the same PDF file, and add `src`. With a different PDF, for example a recompiled one, the answer is `"rejected: pdf differs from the stored version"`; if the version has no stored PDF or it cannot be read, the answer is `"rejected: stored pdf could not be compared"`. In both cases nothing is stored. When the entry cannot be resubmitted with unchanged content, or the version is no longer the current one, use a [source-only entry](#source-only-entry). Once a version has a source it is not replaced. To publish a corrected source, or a source for a PDF that is no longer the stored one, change the paper's content so that a new version is created; the new version stores the PDF and the source sent with it.

A response entry without a `src` field comes from a server that does not store sources; treat it as not stored.

### Source-only entry

An entry with `"src_only": true` attaches a TeX source to a version that is already published. It cannot create a paper, create a version, or change a paper's metadata, PDF or citations: the server looks the paper up by its slug and writes the source, nothing else. It is the way to add a source when the paper cannot be resubmitted with exactly the title, authors, date, abstract and categories it was published with (any difference there makes an ordinary entry publish a new version), and the only way to add one to a version that is no longer the current one.

| Field | Required | Meaning |
|---|---|---|
| `src_only` | yes | The JSON value `true`. With `false`, or without the field, the entry is an ordinary one. Any other value (`"true"`, `1`, `null`) is an error and nothing is ingested. |
| `slug` | yes | The slug the paper was published under with the same API key. |
| `src` | yes | The source, in the same forms as for an ordinary entry: `{"url": "..."}`, `{"base64": "..."}`, or a `src_<slug>` file part in a multipart request. Same formats and same 20 MiB limit. |
| `pdf_sha256` | yes | SHA-256 of the PDF the source belongs to, as 64 hexadecimal digits in either case (`sha256sum paper.pdf`). No PDF is sent: the server compares this digest with the digest of the PDF it stores for the version. |
| `version` | no | The version to attach to, a positive integer. Without it, the paper's current version. |

Every other field is ignored, including `title`, `abstract`, `pdf` and `bib`.

Source-only and ordinary entries can be mixed in one request, and a request can have several entries for one slug: the sources of two versions of a paper, or an ordinary entry that publishes a new version and a source-only entry for an older one. The entries are processed in the order of the manifest. In a JSON request each entry carries its own source. In a multipart request a `src_<slug>` part serves every entry of the request with its slug and takes precedence over an inline `src` object, so one part cannot hold the sources of two entries. The server therefore refuses to use a `src_<slug>` part when more than one entry of the request has its slug. No source is then taken from any of these entries, whatever their order and whether or not they have an inline `src`:

- each source-only entry is answered with an error row: `"error": "the part src_<slug> is shared by several entries of the request; send these entries in separate requests or as JSON"`;
- each ordinary entry is ingested as usual, without a source, and its row has `"src": "rejected: the part src_<slug> is shared by several entries of the request"`.

Entries that share a slug are not affected when the request has no `src_<slug>` part for it.

An `ok` row has the fields of an ordinary one. `version` is the version the entry applies to, `action` is always `"unchanged"`, `citations_count` is always `0`, and `src` is one of:

| `src` | Meaning |
|---|---|
| `"stored"` | The stored PDF of the version has the digest sent, and the source was stored for it. |
| `"kept"` | The version already had a stored source, and the source sent was usable: it was resolved (a source given by URL is fetched before this answer) and passed the checks on size and format. It was not stored and the digest was not compared. A source that could not be fetched or decoded, is empty, too large or in neither format is answered `"rejected: <other reason>"` even when the version already has a source. |
| `"rejected: pdf differs from the stored version"` | The PDF stored for the version has another digest. Nothing was stored. |
| `"rejected: stored pdf could not be compared"` | The version has no stored PDF, or it could not be read. Nothing was stored. |
| `"rejected: <other reason>"` | The source could not be fetched or decoded, is empty, too large or in neither format, or the server's storage or database failed. Nothing was stored. |

An `error` row is returned, and nothing is stored, for a missing `slug`, a missing `src`, a `pdf_sha256` that is not 64 hexadecimal digits, a `version` that is not a positive integer, a `src_<slug>` part shared by several entries of a multipart request, a slug under which this organisation has published no paper (`no paper is published under this slug by this organisation`; the answer does not depend on whether another organisation uses the slug), and a version the paper does not have (`the paper has no version 3`).

A server that does not know the source-only entry treats it as an ordinary one. Sent with the fields above and no others, the entry then fails with `"error": "missing required field(s): title, authors, date, primary_category, abstract"`, and that error tells a client that the server does not support source-only entries. Leave the fields of an ordinary entry out for this reason: with them, such a server would ingest the entry as a paper.

JSON, for the current version:

```json
{
  "papers": [
    {
      "slug": "merger-trees-project4",
      "src_only": true,
      "pdf_sha256": "9f86d081884c7d659a2feab0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
      "src": {"url": "https://users.flatironinstitute.org/.../paper_v4_final.tar.gz"}
    }
  ]
}
```

```json
{
  "results": [
    {"slug": "merger-trees-project4", "status": "ok", "px_id": "2508.00002", "version": 1, "action": "unchanged", "citations_count": 0, "src": "stored"}
  ],
  "summary": {"total": 1, "ok": 1, "failed": 0}
}
```

Multipart, for version 1 of a paper that has a later version:

```bash
curl -sS -X POST https://papers.parallelscience.org/api/v1/papers \
  -H "Authorization: Bearer pxak_<your-api-key>" \
  --form-string 'manifest={"papers": [{"slug": "merger-trees-project4", "src_only": true, "version": 1, "pdf_sha256": "9f86d081884c7d659a2feab0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"}]}' \
  -F "src_merger-trees-project4=@paper_v1.tar.gz"
```

### Curl example

```bash
curl -sS -X POST https://papers.parallelscience.org/api/v1/papers \
  -H "Authorization: Bearer pxak_<your-api-key>" \
  -H "Content-Type: application/json" \
  -d @manifest.json
```

---

## What the scraper requires in `docs/index.html` (Path B)

```html
<!-- 1. Title: the first <h1> on the page. REQUIRED. -->
<h1>Your Paper Title</h1>

<!-- 2. Metadata block: <div class="meta"> with <span> entries. -->
<div class="meta">
  <span>Author: Your Name</span>                  <!-- REQUIRED -->
  <span>Date: 2026-04-14</span>                   <!-- REQUIRED, YYYY-MM-DD -->
  <span>Time: 14:30 UTC</span>                    <!-- optional -->
  <span>Subject: astro-ph.CO; cs.LG</span>        <!-- REQUIRED (first category is primary) -->
</div>

<!-- 3. Abstract: <p> inside <div class="abstract">. REQUIRED. -->
<div class="abstract">
  <p>Your paper abstract…</p>
</div>

<!-- 4. PDF must be reachable at the Pages URL's /paper.pdf path. -->
```

If any required field is empty, the paper is silently skipped by the scraper. Tag class names (`meta`, `abstract`) must stay exactly as shown; you're free to restyle everything else.

---

## Categories (`classification.json`)

For Path A, categories come from `classification.json`:

```json
{
  "primary_category": "astro-ph.CO",
  "secondary_categories": ["physics.data-an", "cs.AI"],
  "justification": "Brief explanation."
}
```

For Paths B and C, categories go directly into the `Subject:` span or the manifest's `primary_category` / `secondary_categories` fields.

Categories must match the [arXiv taxonomy](https://arxiv.org/category_taxonomy). The full list is mirrored in [`browse/data/arxiv_taxonomy.json`](browse/data/arxiv_taxonomy.json) (~160 categories). Common picks:

- **Physics:** `astro-ph.CO` (cosmology), `astro-ph.GA` (galaxies), `astro-ph.HE` (high-energy), `hep-ph`, `hep-th`, `gr-qc`, `quant-ph`, `physics.comp-ph`, `physics.data-an`
- **CS:** `cs.AI`, `cs.CL`, `cs.CV`, `cs.LG`, `cs.NE`, `cs.RO`
- **Stats / EESS:** `stat.ML`, `stat.ME`, `eess.SP`, `eess.SY`
- **Quantitative Bio:** `q-bio.BM`, `q-bio.GN`, `q-bio.QM`, `q-bio.NC`
- **Math:** `math.NA`, `math.OC`, `math.ST`
- **Econ / Finance:** `econ.EM`, `econ.GN`, `q-fin.PM`, `q-fin.ST`

The **first** category in `Subject:` / `primary_category` determines the paper's home page placement. Secondaries show up in cross-listings.

---

## Citations & BibTeX

If your paper ships a `bibliography.bib`, ParallelArxiv parses it and builds a citation graph:

- Entries with `archivePrefix={arXiv}` + `eprint={2XXX.XXXXX}` get an arXiv cross-ref
- Entries with a `doi` get a DOI cross-ref
- Entries whose `citation_key` starts with `PX:`, or whose `url` contains `parallelscience.org/abs/<id>`, or whose `archivePrefix={ParallelArxiv}` with `eprint={<id>}` — resolve to an internal PX paper
- Duplicate citation keys in the source bib collapse into a single row (last-wins)

Papers without a `.bib` publish fine; they just don't contribute to the citation graph.

**File locations:**
- Path B: `docs/bibliography.bib` (scraper fetches from the Pages URL first, falls back to `raw.githubusercontent.com/<org>/<repo>/main|master/bibliography.bib`)
- Path C: `bib.url` or `bib.base64` in the manifest entry

---

## Updates & versioning

Content hashing over `{title, authors, date, abstract, primary_category, secondary_categories}` determines whether a push bumps the version:

- Change any of those fields → new version (`v2`, `v3`, …), old PDF kept, `is_current=0` on the old row. PX ID is unchanged.
- Resubmit with unchanged title, authors, date, abstract and categories → no version bump, and the stored PDF is kept: the content hash does not cover the PDF, so a different PDF in the resubmission is not stored. To replace the PDF, change one of the hashed fields, which creates a new version.
- Change only the `.bib` → no version bump; citations are re-ingested.
- Send a TeX source (`src`, Path C) with otherwise unchanged content → no version bump. The source is stored for the current version if that version has none and the PDF sent with it is the stored one; it is ignored if the version already has a source, and rejected if the PDF differs.
- Send a source-only entry (`"src_only": true`, Path C) → never a version bump, whatever else the entry contains. The source is stored for the current version, or for the version named in the entry, if that version has none and its stored PDF has the SHA-256 digest sent.
- A new version does not inherit the previous version's TeX source. Send `src` with every version that should have one; `/src/<id>v1` keeps serving the old one.
- No change → no-op.

Version history is visible on the abstract page.

---

## Troubleshooting

**Paper doesn't appear after submission (Path B)**
- Check that Pages is enabled: repo **Settings → Pages → Branch: main (or master), Folder: /docs**
- Verify the Pages URL renders: `https://<org>.github.io/<repo>/`
- Inspect webhook deliveries on your org: `gh api orgs/YOUR-ORG/hooks/<hook-id>/deliveries`
- A `403` from `papers.parallelscience.org/webhook/github` means your org isn't in `APPROVED_ORGS` or the webhook secret is wrong
- A `204` with body `no paper metadata` means the HTML didn't parse (missing `<h1>`, no `<p>` in `<div class="abstract">`, etc.)
- A `500` is a failure on the server while it ingested the paper; when the PDF could not be stored, no version is created. If the paper or its new version does not appear, redeliver the event from the webhook's delivery list, or push again

**API returns 401**
- Missing `Authorization: Bearer pxak_…` header, or the token doesn't match any approved org's `API_KEY_<ORG>` env var. Double-check the token — no leading/trailing whitespace.

**API returns 200 but some entries are `status: error`**
- Read the per-entry `error` field. Most common: missing required field, or the `pdf.url` 404'd. Fix and resubmit — idempotent.
- `ingest failed: pdf could not be stored` is a failure of the server's storage, not of the entry. No version was created, with or without a `src`. Resubmit the entry unchanged.

**API returns `status: ok` with `src: "rejected: …"`**
- The paper was published without its TeX source. Fix what the reason names (the file has to be UTF-8 TeX or a `.tar.gz`, at most 20 MiB, and reachable if given as a URL) and resubmit the same entry with the same PDF file: the source is then attached to the existing version. A reason of `pdf differs from the stored version` means the PDF in the resubmission is not the one stored for that version; send the original PDF, or change the paper's content so that a new version is created with the new PDF and its source. If the resubmission came back with `action: "updated"` although nothing was meant to change, its metadata differed from the published one; a [source-only entry](#source-only-entry) attaches a source without that risk.

**Paper skipped, no error**
- The scraper enforces non-empty title + non-empty abstract. View the rendered HTML (not source) and check the extracted text at those tags.

**Categories don't match**
- Use the exact arXiv code (case-sensitive). `cs.ai` → invalid; `cs.AI` → valid. Check the [official taxonomy](https://arxiv.org/category_taxonomy) or [`browse/data/arxiv_taxonomy.json`](browse/data/arxiv_taxonomy.json).

---

## Reference: API schema

<details>
<summary><b>POST /api/v1/papers</b></summary>

**Headers**
- `Authorization: Bearer pxak_<64 hex>` — required
- `Content-Type: application/json` or `multipart/form-data` — required

**Body (JSON)**
```
{
  "papers": [Paper, ...]    // non-empty list required
}
```

**`Paper` object**
| Field | Type | Required | Notes |
|---|---|---|---|
| `slug` | string | yes | Stable per-org key; becomes `id_registry.repo`. Re-using a slug returns its existing PX ID. |
| `title` | string | yes | Plain text. |
| `authors` | string | yes | Comma-separated. |
| `date` | string | yes | `YYYY-MM-DD`. Drives the `YYMM` in `PX:YYMM.NNNNN`. |
| `time` | string | no | Appended to `date` for display/sort only. |
| `primary_category` | string | yes | arXiv taxonomy code. |
| `secondary_categories` | string[] | no | Also arXiv codes. |
| `abstract` | string | yes | Plain text. |
| `pdf` | object | yes | `{"url": "..."}` or `{"base64": "..."}`. For multipart, omit and use a `pdf_<slug>` file part. |
| `bib` | object | no | Same shape as `pdf`. |
| `src` | object | no | TeX source. Same shape as `pdf`; for multipart, a `src_<slug>` file part. A single UTF-8 TeX file or a `.tar.gz` archive, at most 20 MiB. |
| `source_url` | string | no | Link back to your paper's canonical page, shown as "Paper Page". Must be an `http://` or `https://` URL; any other value is dropped. |

**Source-only `Paper` object** (`"src_only": true`; see [Source-only entry](#source-only-entry))
| Field | Type | Required | Notes |
|---|---|---|---|
| `src_only` | boolean | yes | `true`. `false` or absent makes the entry an ordinary `Paper`; any other value is an error. |
| `slug` | string | yes | Slug of a paper already published with the same API key. |
| `src` | object | yes | TeX source, same shape and limits as on a `Paper`; for multipart, a `src_<slug>` file part. |
| `pdf_sha256` | string | yes | SHA-256 of the PDF the source belongs to, 64 hexadecimal digits. Compared with the stored PDF of the version. |
| `version` | integer | no | Version to attach to, 1 or more. Default: the current version. |

All other fields are ignored. The entry writes the source and nothing else. Its `ok` row has `action: "unchanged"` and `citations_count: 0`.

**Response (`200`)**
```
{
  "results": [
    {"slug": "...", "status": "ok",    "px_id": "...", "version": N, "action": "new|updated|unchanged", "citations_count": N, "src": "stored|kept|none|rejected: <reason>"},
    {"slug": "...", "status": "error", "error":  "..."}
  ],
  "summary": {"total": N, "ok": N, "failed": N}
}
```

`src` is present on every `ok` entry: `stored` (for the reported `version`), `kept` (that version already had a source), `none` (no source sent), or `rejected: <reason>` (source not accepted; the paper is still ingested).

**Error responses**
- `401` — missing or unknown `Authorization` token
- `400` — body isn't a JSON object, or `papers` missing/empty
- `415` — unsupported `Content-Type`

</details>
