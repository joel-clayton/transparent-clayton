"""Backend-agnostic meeting rendering (TRA-161 M1).

The pipeline's canonical meeting data is rendered to a *page model*
(:mod:`page_model`) that knows nothing about any publishing backend, then handed
to an emitter that lays it out for one target. Today there is one emitter —
:mod:`wikitext` (MediaWiki) — and Slice 2 adds a Markdown emitter for the static
site over the exact same model. ``WikiUpdater`` keeps all Redis/disk gathering and
pywikibot I/O; it builds a :class:`~page_model.MeetingContent` and emits through
:mod:`wikitext`.
"""
