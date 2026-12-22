# Phase 4 publishing backend: MediaWiki vs. microfeed vs. static SSG

Status: **Decided — Zensical (static, content-repo per city, Cloudflare Workers
Static Assets).** The 2026-10 design discussion chose MkDocs; the tool was refined
to **Zensical** (the Material for MkDocs team's SSG successor) on 2026-10-22 — see
the *Update (2026-12-10)* section below. The hosting target was locked to
**Cloudflare Workers Static Assets** on 2026-12-10 (Decision 5 / TRA-161). The
architecture (static SSG → per-city content repo → Cloudflare) is unchanged.

## Context

The pipeline scrapes a city's meetings and publishes to YouTube (video), Google
Drive (transcripts/docs), and a **wiki** (per-meeting + per-year pages linking the
assets). Today the wiki is MediaWiki, written via `pywikibot` in
`src/processors/update_wiki.py`.

**Phase 4 generalizes the pipeline to any CA city.** One MediaWiki instance per
city is heavy: each is a server + DB to host, patch, spam-guard, and upgrade. We
want a lighter per-city publishing target. Phase 3 already makes disk the
**canonical** store and publishing **pluggable/optional** behind the `Publisher`
abstraction (`src/publishers/`, grouped by `destination`), so the wiki is just one
swappable target — the source of truth stays on disk/in the pipeline.

## Options considered

### 1. MediaWiki (today)
- **For:** real wiki — arbitrary hyperlinked pages, categories, full-text search,
  revision history, in-browser collaborative editing. Battle-tested, portable.
- **Against:** per-city server + DB + ops (patching, spam, upgrades). Scales
  poorly to many cities. Overkill for a pipeline-authored, read-mostly site.

### 2. microfeed on Cloudflare (D1/R2/Workers CMS)
- **For:** serverless, cheap on the existing Workers paid plan; a meeting maps
  cleanly onto a feed *item*; built-in RSS/JSON feeds + reader; scales per-city.
- **Against:** it's a **feed/CMS, not a wiki** — no arbitrary pages, no
  hierarchical cross-linked navigation, weak search, no page history. Smaller OSS
  project with a Cloudflare-specific, less-proven write API. Ruled out because it
  drops the wiki-style structure we want to keep.

### 3. Static site generator (MkDocs → Zensical) — **chosen**
- **For:**
  - **Python-native** → low integration friction; reuses the page-rendering logic
    already in `update_wiki.py` (emit Markdown instead of calling `pywikibot`).
  - **Wiki-style structure restored:** hierarchical nav (year → meeting pages),
    static pages (About/How-to), Markdown cross-links with **build-time broken-link
    validation**; `mkdocs-material` ships strong client-side search.
  - **Deterministic render of canonical data** → a static site is a pure function
    of pipeline output, so idempotency is trivial (regenerate) and most of the
    wiki-destination stale-link auditing in `reconcile` goes away.
  - **Git is the audit trail** — generated Markdown lives in a repo, so
    history/diffs/blame replace MediaWiki page history (better provenance for a
    transparency project).
  - Cheap static hosting on Cloudflare; scales per-city like microfeed but **with**
    wiki structure. Can still emit RSS via `mkdocs-rss-plugin`.
- **Against:** no in-browser editing (edit Markdown + rebuild); a build/deploy
  step instead of instant API writes (fine for a scheduled batch pipeline); build
  time / search-index size grows with content (mitigated below).

## Decisions (resolved)

1. **Content flow: push Markdown to a per-city content repo.** The pipeline
   generates Markdown and pushes it to a **separate content repository per city**.
   A commit to that repo triggers the Cloudflare build/deploy. This also solves the
   single-authorship concern: each city's content repo can be opened to **trusted
   maintainers** who edit via normal git PRs — collaborative editing without a
   server or a CMS, and without in-browser editing (which we don't need yet).
2. **Hosting: Cloudflare Workers Static Assets** (locked 2026-12-10 on TRA-161;
   the 2026-10 draft leaned toward Pages). Deploy via `wrangler` from each city's
   content-repo CI, consolidating onto the $5/mo Workers Paid plan we already pay
   for, and keeping the door open for a same-origin dynamic `/ask` route proxying
   the Phase 3 RAG server. **Cloudflare Pages** stays a drop-in fallback (same
   content repo, swap only the deploy step). Capacity is a non-issue: static-asset
   requests are free and unlimited (they don't invoke a Worker or draw down the
   plan's metered budget), the Paid plan allows **500 Workers/account** vs
   California's **482 incorporated cities** (one Worker per city, 18 to spare),
   and **100,000 static files per Worker version** dwarfs a full Clayton site with
   complete history (~1,300–1,500 files, ≈1.5% of one Worker). Build in CI (not on
   Cloudflare) to avoid build-minute caps.
3. **Search: over AI summaries / LLM-generated keywords, not full transcripts.**
   The wiki has no full-text transcript search today, so we don't need to index
   full transcripts (which would bloat the client search index). Index the
   per-meeting **AI summaries** and/or **LLM-generated keywords**; deep transcript
   Q&A stays with the **Phase 3 RAG server**. The same generated Markdown is also
   trivially ingestible by RAG, so docs and retrieval share one content source.
4. **No in-browser editing at this stage.** Git-based edits by maintainers suffice;
   revisit a git-backed CMS overlay (e.g. Decap) only if a city needs it.
5. **A static SSG is the Phase 4 wiki backend — tool: Zensical** (the 2026-10
   decision named MkDocs; see the *Update (2026-12-10)* section). Standardize on
   it; keep MediaWiki as a still-pluggable target during transition.

## Update (2026-12-10): tool refined MkDocs → Zensical

The 2026-10 decision named **MkDocs + `mkdocs-material`**. The tool was since
refined to **Zensical**, and TRA-161 renamed accordingly (2026-10-22). The
architecture and every rationale above are unchanged — Zensical is the same
stack's successor, not a different approach.

- **What Zensical is:** a modern static site generator from the **Material for
  MkDocs team** (announced 2025-11-05). It consolidates MkDocs + Material for
  MkDocs into one coherent stack (generation + theming + customization), is
  written in **Rust + Python**, and ships as a **Python package** — so the
  "Python-native, low integration friction" point above still holds.
- **Low migration risk:** Zensical builds supported Material for MkDocs projects
  from their existing content + `mkdocs.yml`, so the Material-based plan (theme,
  hierarchical nav, client-side search) carries over rather than being rewritten.
  A prototype can even start on `mkdocs-material` and move to Zensical later.
- **Caveat to validate in the prototype:** Zensical is young (public since late
  2025), so confirm the specific pieces this plan leans on are supported at
  prototype time — client-side search over summaries/keywords, RSS output, and the
  Cloudflare Pages build — and fall back to `mkdocs-material` for any gap (same
  content, same architecture).

## Integration sketch

- New static-site publisher (a `docs` destination in `src/publishers/`; TRA-161
  sketches it as `MkDocsPublisher` — name it `ZensicalPublisher` when built):
  render per-meeting and per-year Markdown from the same meeting data
  `update_wiki.py` uses, write into the per-city content tree, and push to that
  city's content repo (Cloudflare builds/deploys on commit).
- **`reconcile`**: the wiki destination becomes "is the site a current render of
  the data" — mostly "rebuild" rather than stale-link auditing.
- **Reconcile model (implemented, TRA-228)**: the static destination is
  "rebuild to match data", not stale-link auditing. `StaticSiteUpdater`
  (`update_static_site.py`) sets `applies_floor = False` and returns every
  renderable meeting each run, so the whole site is re-rendered. In
  `ZensicalPublisher.run` (`src/publishers/registry.py`), `prune_stale_generated`
  (`src/publishers/content_repo.py`) then deletes pages listed in
  `.generated-manifest.json` from the prior cycle that were not regenerated, and
  rewrites the manifest. So removed, renamed, or reclassified meetings drop their
  old page and gain the new one; authored (non-manifest) files are never touched.
  The wiki's refresh/stale-section handling (`WikiUpdater._refresh_upgraded_meetings`
  in `update_wiki.py`) is wiki-only and never runs for `static_site`; broken
  links are instead prevented by indexing only pages that exist. Covered by
  `src/publishers/tests/test_content_repo.py`.
- **Per-city config**: a templated `mkdocs.yml` + Material theme per city,
  provisioned alongside the content repo (Zensical builds Material projects from
  the same `mkdocs.yml`).

## Open items to validate in a prototype

- Build time and search-index size on real data (confirm summaries/keywords keep
  the index small).
- Content-repo provisioning + the push/deploy mechanics (pipeline → content repo →
  Cloudflare build).
- Exact summary/keyword generation step feeding the search index.

## Recommended next step

Prototype `MkDocsPublisher` for **Clayton only**: generate Markdown from existing
meeting data, `mkdocs-material`, push to a Clayton content repo, deploy on
Cloudflare; A/B against MediaWiki behind the publisher flag; judge build time and
search UX; then standardize for Phase 4.
