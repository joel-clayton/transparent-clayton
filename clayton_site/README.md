# Clayton static site (Zensical / MkDocs)

The static-site rendering of the Clayton pipeline (TRA-161). This is the
**backend-agnostic renderer's second emitter**: the pipeline's `ZensicalPublisher`
re-renders the canonical on-disk meeting store into Markdown here, and
MkDocs/Zensical builds it into a static site.

## Layout

- `mkdocs.yml` — Material for MkDocs config (Zensical-compatible). `nav` is omitted
  so navigation is auto-generated from the file tree.
- `docs/stylesheets/wikipedia.css` — presentation-only overrides giving a
  Wikipedia-inspired look (serif headings with the underline rule, dense
  sans-serif body, flat light chrome, classic blue links); wired via `extra_css`
  in `mkdocs.yml`. It is built on Material's classes and CSS custom properties
  (`.md-*`, `--md-*`, `data-md-color-scheme`); Zensical targets Material
  compatibility, so it should largely carry over, but re-verify after migration.
- `docs/index.md` — the authored home page. **Hand-edited; the publisher never
  writes it** (and never writes outside `docs/meetings/**` + `docs/transparency.md`).
- `docs/meetings/**` — generated: one page per meeting at
  `meetings/<type-slug>/<year>/<key-slug>.md`, plus per-type and per-year index
  pages. Git-ignored except the top-level `meetings/index.md` seed.
- `docs/transparency.md` — generated: meetings posted with no materials + meetings
  recorded without usable audio. Committed as an empty-state seed; overwritten each
  run.

## M1 (offline) — current

The pipeline writes the generated tree into `docs/` (see `STATIC_SITE_DIR` /
`STATIC_SITE_DOCS_DIR` in `src/settings.py`). To build locally after a pipeline
run (or render a sample):

```sh
pip install mkdocs-material        # build toolchain (not a pipeline dependency)
cd clayton_site
mkdocs build --strict              # zero broken internal links
mkdocs serve                       # preview at http://127.0.0.1:8000
```

The build toolchain intentionally lives with the site, not in the pipeline's
`Pipfile`: in M2 this scaffolding moves into a per-city **content repo** whose CI
runs the build and deploys to Cloudflare Workers Static Assets. Only the deploy
step is added there; the renderer and this layout stay the same.
