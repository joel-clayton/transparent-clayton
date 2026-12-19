"""Run the static-site publisher once, outside the scheduled workflow (TRA-161 M2).

Renders every meeting to the static-site Markdown tree and — when
``CONTENT_REPO_REMOTE`` is configured — clones/pulls the content repo, prunes pages
generated in prior cycles but not this one, and pushes the whole cycle in one commit
(which triggers the Cloudflare build/deploy). With no content repo configured it just
writes the Markdown locally for inspection.

Use it to validate the online path, or to force an immediate render without waiting
for the hourly Celery beat:

    pipenv run python scripts/run_static_site_once.py

It calls the publisher directly, so it runs even when ``static_site`` is turned off
in DISABLED_PUBLISHERS (the *scheduled* chain still honours that flag); the current
flag state is printed for reference. The render is a pure re-render and idempotent —
a second run with no data change pushes nothing.
"""

from __future__ import annotations

import logging
import re

from src import settings
from src.publishers.registry import ZensicalPublisher


def _redact(remote: str) -> str:
    """Strip any ``user:token@`` userinfo from an HTTPS remote before it is logged.

    ``CONTENT_REPO_REMOTE`` may be an HTTPS token URL
    (``https://x-access-token:<token>@github.com/org/repo.git``), so logging it
    verbatim would leak a write-capable token into the pipeline logs. SSH remotes
    (``git@host:path``) carry no secret and pass through unchanged.
    """
    return re.sub(r"(https?://)[^@/]+@", r"\1", remote)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    log = logging.getLogger("run_static_site_once")

    publisher = ZensicalPublisher()
    remote = settings.CONTENT_REPO_REMOTE
    display = _redact(remote) if remote else "(none — offline, local render only)"
    log.info("Static-site publisher — content repo: %s", display)
    log.info(
        "destination %r in the scheduled chain: %s",
        publisher.destination,
        "enabled"
        if publisher.is_enabled()
        else "DISABLED in DISABLED_PUBLISHERS (this script runs it anyway)",
    )

    publisher.run()
    log.info("Done.")


if __name__ == "__main__":
    main()
