"""The per-city **content repo** push machinery (TRA-161 M2, Slice A).

M1 renders the static site into an in-repo scaffold with no git. M2 renders into a
local working clone of a separate per-city *content repo* and pushes the result:
a commit there is what triggers the Cloudflare build/deploy (wired in Slice B).

This module is the offline, destination-agnostic half of that — just git and the
filesystem, no Cloudflare and no knowledge of meetings:

- :class:`ContentRepo` wraps the git working clone: ``ensure_clone`` brings the
  local dir to the remote's current state at the start of a cycle, and
  ``commit_all_and_push`` stages the whole render (adds, modifies, *and*
  deletions), commits it as one batched cycle commit, and pushes it.
- :func:`prune_stale_generated` implements manifest-based cleanup: the publisher
  owns a subtree but must never touch authored pages, so each cycle it deletes
  only the files it generated in a *previous* cycle and did not regenerate in
  this one — tracked in a small manifest committed at the repo root. (M4 relies on
  this same "deletes only manifest-listed files" guarantee.)

The clone is reset to the remote at the start of every cycle, so the render is a
pure, idempotent re-render of the canonical on-disk store. A push that is rejected
(e.g. the remote advanced via a maintainer PR mid-cycle) raises; the next cycle
resets to the new remote state and re-renders on top, so the failure self-heals
rather than needing in-process rebase/merge handling.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from typing import List, Optional, Set

from src import settings

logger = logging.getLogger(__name__)

#: Committed at the content-repo root (outside ``docs/`` so MkDocs never serves
#: it). Records every file the publisher generated last cycle, so stale-page
#: cleanup survives a wiped/re-cloned working copy.
MANIFEST_FILENAME = ".generated-manifest.json"


class ContentRepo:
    """A git working clone of a city's content repo, managed by the pipeline.

    Construct via :func:`content_repo_from_settings`. All git runs against
    ``local_dir``; the commit identity is applied per-commit with ``git -c`` so the
    machine's global git config is never mutated.
    """

    def __init__(
        self,
        *,
        remote: str,
        local_dir: str,
        branch: str,
        author_name: str,
        author_email: str,
        log: Optional[logging.Logger] = None,
    ) -> None:
        self.remote = remote
        self.local_dir = local_dir
        self.branch = branch
        self.author_name = author_name
        self.author_email = author_email
        self.logger = log or logger

    # --- paths ---------------------------------------------------------------

    @property
    def manifest_path(self) -> str:
        return os.path.join(self.local_dir, MANIFEST_FILENAME)

    @property
    def docs_dir(self) -> str:
        return os.path.join(self.local_dir, "docs")

    # --- git plumbing --------------------------------------------------------

    def _git(
        self, *args: str, cwd: Optional[str] = None, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        """Run one git command in the clone. Raises with captured stderr on a
        nonzero exit unless ``check=False`` (used where a nonzero code is a
        meaningful answer, e.g. ``diff --cached --quiet``)."""
        result = subprocess.run(
            ["git", *args],
            cwd=cwd or self.local_dir,
            capture_output=True,
            text=True,
        )
        if check and result.returncode != 0:
            raise RuntimeError(
                f"git {' '.join(args)} failed ({result.returncode}): "
                f"{result.stderr.strip() or result.stdout.strip()}"
            )
        return result

    def _remote_has_branch(self) -> bool:
        result = self._git("ls-remote", "--heads", "origin", self.branch)
        return bool(result.stdout.strip())

    # --- lifecycle -----------------------------------------------------------

    def ensure_clone(self) -> None:
        """Bring the local clone to the remote's current state for ``branch``.

        Clones on first use; otherwise fetches and hard-resets the branch to the
        remote. Either way the working tree afterwards matches the remote, so the
        cycle renders on a clean, current base. An empty remote / first-ever deploy
        (the branch does not exist yet) yields a fresh branch to commit onto.
        """
        if os.path.isdir(os.path.join(self.local_dir, ".git")):
            self._git("fetch", "origin")
        else:
            parent = os.path.dirname(os.path.abspath(self.local_dir))
            os.makedirs(parent, exist_ok=True)
            self._git("clone", self.remote, self.local_dir, cwd=parent)
        if self._remote_has_branch():
            self._git("checkout", "-B", self.branch, f"origin/{self.branch}")
        else:
            # Brand-new branch (empty remote or first deploy); the first push creates
            # it on the remote.
            self._git("checkout", "-B", self.branch)
        self.logger.info(
            "Content repo ready at %s on branch %s", self.local_dir, self.branch
        )

    def commit_all_and_push(self, message: str) -> bool:
        """Stage the whole working tree (adds, edits, and deletions), commit it as
        one cycle commit, and push to ``branch``. Returns ``False`` without
        committing when the render produced no change. A rejected push raises."""
        self._git("add", "-A")
        if self._git("diff", "--cached", "--quiet", check=False).returncode == 0:
            self.logger.info("Content repo: no changes this cycle; nothing to push")
            return False
        self._git(
            "-c",
            f"user.name={self.author_name}",
            "-c",
            f"user.email={self.author_email}",
            "commit",
            "-m",
            message,
        )
        self._git("push", "origin", f"HEAD:{self.branch}")
        self.logger.info("Content repo: pushed cycle commit to %s", self.branch)
        return True


# --- manifest-based stale-page cleanup --------------------------------------


def read_manifest(path: str) -> Set[str]:
    """The set of docs-relative paths generated last cycle. Missing or unreadable
    manifest → empty set (treated as "nothing generated yet")."""
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return set()
    if not isinstance(data, list):
        return set()
    return {str(item) for item in data}


def write_manifest(path: str, generated: Set[str]) -> None:
    """Record this cycle's generated paths (sorted, for a stable diff)."""
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(sorted(generated), handle, indent=2)
        handle.write("\n")


def _prune_empty_dirs(start_dir: str, stop_dir: str) -> None:
    """Remove ``start_dir`` and its now-empty ancestors up to (but not including)
    ``stop_dir``, so a deleted year/type leaves no empty directory behind."""
    current = os.path.abspath(start_dir)
    stop = os.path.abspath(stop_dir)
    while current != stop and current.startswith(stop + os.sep):
        if os.path.isdir(current) and not os.listdir(current):
            os.rmdir(current)
            current = os.path.dirname(current)
        else:
            break


def prune_stale_generated(
    docs_dir: str, manifest_path: str, generated: Set[str]
) -> List[str]:
    """Delete files the publisher generated previously but not this cycle, then
    record this cycle's manifest.

    ``generated`` is the set of docs-relative (forward-slash) paths written this
    cycle. Only paths in the *previous* manifest are considered for deletion, so an
    authored page the publisher never generated is never touched. Returns the paths
    deleted, sorted.
    """
    previous = read_manifest(manifest_path)
    stale = sorted(previous - generated)
    for rel in stale:
        abs_path = os.path.join(docs_dir, *rel.split("/"))
        if os.path.isfile(abs_path):
            os.remove(abs_path)
            _prune_empty_dirs(os.path.dirname(abs_path), docs_dir)
    write_manifest(manifest_path, generated)
    return stale


def content_repo_from_settings(
    log: Optional[logging.Logger] = None,
) -> Optional[ContentRepo]:
    """A :class:`ContentRepo` when a content-repo remote is configured, else
    ``None`` (M1 offline mode: render in place, no git)."""
    if not settings.CONTENT_REPO_REMOTE:
        return None
    return ContentRepo(
        remote=settings.CONTENT_REPO_REMOTE,
        local_dir=settings.CONTENT_REPO_DIR,
        branch=settings.CONTENT_REPO_BRANCH,
        author_name=settings.CONTENT_REPO_AUTHOR_NAME,
        author_email=settings.CONTENT_REPO_AUTHOR_EMAIL,
        log=log,
    )
