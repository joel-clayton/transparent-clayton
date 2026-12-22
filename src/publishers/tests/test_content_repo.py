"""Content-repo push machinery + manifest cleanup (TRA-161 M2, Slice A).

Exercises the offline half of the M2 publisher — git and the filesystem only —
against throwaway **local bare repos**, so there is no network or Cloudflare:

- :class:`ContentRepo` clone/pull/commit/push, including the first-deploy empty
  remote and the reset-to-remote-each-cycle behaviour.
- :func:`prune_stale_generated` deletes only previously-generated pages, never
  authored ones, and tidies empty directories.
- ``ZensicalPublisher.run`` end to end: a real cycle clones, renders, commits, and
  pushes; a later cycle that drops a meeting deletes and pushes just that page;
  an unchanged cycle pushes nothing; authored pages survive throughout.
"""

import json
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from src import settings
from src.publishers.content_repo import (
    ContentRepo,
    content_repo_from_settings,
    prune_stale_generated,
    read_manifest,
    write_manifest,
)
from src.publishers.registry import ZensicalPublisher


def _git(cwd: str, *args: str) -> str:
    """Run git in ``cwd``, asserting success, returning stdout."""
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr}")
    return result.stdout.strip()


def _make_remote(tmp: str, branch: str = "main", seed: dict | None = None) -> str:
    """Create a bare remote whose default branch is ``branch``. When ``seed`` is
    given ({rel path: content}), push an initial commit carrying those files;
    otherwise leave the remote empty (the first-deploy case)."""
    remote = os.path.join(tmp, "remote.git")
    os.makedirs(remote)
    _git(remote, "init", "--bare")
    _git(remote, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
    if seed:
        work = os.path.join(tmp, "seed")
        _git(tmp, "clone", remote, work)
        _git(work, "checkout", "-B", branch)
        for rel, content in seed.items():
            path = os.path.join(work, *rel.split("/"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(content)
        _git(work, "add", "-A")
        _git(
            work, "-c", "user.name=Seed", "-c", "user.email=s@x", "commit", "-m", "seed"
        )
        _git(work, "push", "origin", f"HEAD:{branch}")
    return remote


def _repo(remote: str, local_dir: str, branch: str = "main") -> ContentRepo:
    return ContentRepo(
        remote=remote,
        local_dir=local_dir,
        branch=branch,
        author_name="Pipeline",
        author_email="pipeline@x",
    )


def _verify_tree(tmp: str, remote: str, branch: str = "main") -> str:
    """Clone the remote fresh and return the checkout path, for inspecting what was
    actually pushed."""
    verify = tempfile.mkdtemp(dir=tmp)
    _git(tmp, "clone", "--branch", branch, remote, verify)
    return verify


class TestContentRepoLifecycle(unittest.TestCase):
    def test_ensure_clone_fetches_authored_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            remote = _make_remote(tmp, seed={"docs/index.md": "# Home\n"})
            repo = _repo(remote, os.path.join(tmp, "clone"))
            repo.ensure_clone()
            self.assertEqual(
                _git(repo.local_dir, "rev-parse", "--abbrev-ref", "HEAD"), "main"
            )
            self.assertTrue(os.path.isfile(os.path.join(repo.docs_dir, "index.md")))

    def test_commit_all_and_push_delivers_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            remote = _make_remote(tmp, seed={"docs/index.md": "# Home\n"})
            repo = _repo(remote, os.path.join(tmp, "clone"))
            repo.ensure_clone()
            new = os.path.join(repo.docs_dir, "meetings", "a.md")
            os.makedirs(os.path.dirname(new), exist_ok=True)
            with open(new, "w", encoding="utf-8") as handle:
                handle.write("page\n")
            self.assertTrue(repo.commit_all_and_push("add a"))
            verify = _verify_tree(tmp, remote)
            self.assertTrue(
                os.path.isfile(os.path.join(verify, "docs", "meetings", "a.md"))
            )
            # Authored page untouched.
            self.assertTrue(os.path.isfile(os.path.join(verify, "docs", "index.md")))

    def test_commit_all_and_push_is_noop_when_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            remote = _make_remote(tmp, seed={"docs/index.md": "# Home\n"})
            repo = _repo(remote, os.path.join(tmp, "clone"))
            repo.ensure_clone()
            before = _git(repo.local_dir, "rev-parse", "HEAD")
            self.assertFalse(repo.commit_all_and_push("nothing"))
            self.assertEqual(_git(repo.local_dir, "rev-parse", "HEAD"), before)

    def test_ensure_clone_resets_existing_checkout_to_remote(self):
        with tempfile.TemporaryDirectory() as tmp:
            remote = _make_remote(tmp, seed={"docs/index.md": "# Home\n"})
            repo = _repo(remote, os.path.join(tmp, "clone"))
            repo.ensure_clone()
            # A local-only committed change that was never pushed.
            stray = os.path.join(repo.docs_dir, "stray.md")
            with open(stray, "w", encoding="utf-8") as handle:
                handle.write("local only\n")
            _git(repo.local_dir, "add", "-A")
            _git(
                repo.local_dir,
                "-c",
                "user.name=x",
                "-c",
                "user.email=x@x",
                "commit",
                "-m",
                "local",
            )
            # Next cycle resets to the remote, discarding it.
            repo.ensure_clone()
            self.assertFalse(os.path.exists(stray))

    def test_first_deploy_against_empty_remote(self):
        with tempfile.TemporaryDirectory() as tmp:
            remote = _make_remote(tmp)  # empty, no commits, no branch yet
            repo = _repo(remote, os.path.join(tmp, "clone"))
            repo.ensure_clone()
            page = os.path.join(repo.docs_dir, "index.md")
            os.makedirs(repo.docs_dir, exist_ok=True)
            with open(page, "w", encoding="utf-8") as handle:
                handle.write("# Home\n")
            self.assertTrue(repo.commit_all_and_push("first"))
            verify = _verify_tree(tmp, remote)
            self.assertTrue(os.path.isfile(os.path.join(verify, "docs", "index.md")))


class TestManifest(unittest.TestCase):
    def test_missing_manifest_reads_as_empty(self):
        self.assertEqual(read_manifest("/no/such/manifest.json"), set())

    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "m.json")
            write_manifest(path, {"b.md", "a.md"})
            self.assertEqual(read_manifest(path), {"a.md", "b.md"})
            # Stored sorted for a stable diff.
            with open(path, encoding="utf-8") as handle:
                self.assertEqual(json.load(handle), ["a.md", "b.md"])

    def test_prune_deletes_only_stale_and_keeps_authored(self):
        with tempfile.TemporaryDirectory() as tmp:
            docs = os.path.join(tmp, "docs")
            for rel in ("meetings/cc/2026/a.md", "meetings/index.md", "about.md"):
                p = os.path.join(docs, *rel.split("/"))
                os.makedirs(os.path.dirname(p), exist_ok=True)
                open(p, "w").close()
            manifest = os.path.join(tmp, ".m.json")
            write_manifest(manifest, {"meetings/cc/2026/a.md", "meetings/index.md"})

            deleted = prune_stale_generated(docs, manifest, {"meetings/index.md"})

            self.assertEqual(deleted, ["meetings/cc/2026/a.md"])
            self.assertFalse(
                os.path.exists(os.path.join(docs, "meetings/cc/2026/a.md"))
            )
            # Emptied directories pruned up to docs.
            self.assertFalse(os.path.exists(os.path.join(docs, "meetings/cc")))
            # Regenerated + authored files survive.
            self.assertTrue(os.path.exists(os.path.join(docs, "meetings/index.md")))
            self.assertTrue(os.path.exists(os.path.join(docs, "about.md")))
            # Manifest now reflects this cycle.
            self.assertEqual(read_manifest(manifest), {"meetings/index.md"})

    def test_from_settings_returns_none_without_remote(self):
        with patch.object(settings, "CONTENT_REPO_REMOTE", ""):
            self.assertIsNone(content_repo_from_settings())


class _StubPublisher(ZensicalPublisher):
    """ZensicalPublisher with the meeting render stubbed: writes a fixed set of
    pages into the configured docs dir and reports them, so the test drives the
    clone/prune/commit/push orchestration without Redis or real meeting data."""

    def __init__(self, generated: dict[str, str]) -> None:
        self._generated = generated

    def _render_all(self) -> set[str]:
        for rel, content in self._generated.items():
            path = os.path.join(settings.STATIC_SITE_DOCS_DIR, *rel.split("/"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(content)
        return set(self._generated)


class TestZensicalPublisherContentRepoCycle(unittest.TestCase):
    def test_full_cycle_commits_prunes_and_leaves_authored_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            remote = _make_remote(tmp, seed={"docs/index.md": "# Authored home\n"})
            clone = os.path.join(tmp, "clone")
            with (
                patch.object(settings, "CONTENT_REPO_REMOTE", remote),
                patch.object(settings, "CONTENT_REPO_DIR", clone),
                patch.object(settings, "CONTENT_REPO_BRANCH", "main"),
                patch.object(
                    settings, "STATIC_SITE_DOCS_DIR", os.path.join(clone, "docs")
                ),
            ):
                # Cycle 1: two meetings + indexes + transparency.
                _StubPublisher(
                    {
                        "meetings/city-council/2026/a.md": "A\n",
                        "meetings/city-council/2026/b.md": "B\n",
                        "meetings/city-council/2026/index.md": "YR\n",
                        "meetings/index.md": "ROOT\n",
                        "transparency.md": "T\n",
                    }
                ).run()

                v1 = _verify_tree(tmp, remote)
                self.assertTrue(
                    os.path.isfile(
                        os.path.join(v1, "docs/meetings/city-council/2026/a.md")
                    )
                )
                self.assertTrue(
                    os.path.isfile(os.path.join(v1, "docs/index.md"))
                )  # authored
                self.assertEqual(
                    read_manifest(os.path.join(v1, ".generated-manifest.json")),
                    {
                        "meetings/city-council/2026/a.md",
                        "meetings/city-council/2026/b.md",
                        "meetings/city-council/2026/index.md",
                        "meetings/index.md",
                        "transparency.md",
                    },
                )

                # Cycle 2: meeting 'b' is gone from the data -> its page is pruned.
                _StubPublisher(
                    {
                        "meetings/city-council/2026/a.md": "A\n",
                        "meetings/city-council/2026/index.md": "YR2\n",
                        "meetings/index.md": "ROOT\n",
                        "transparency.md": "T\n",
                    }
                ).run()

                v2 = _verify_tree(tmp, remote)
                self.assertFalse(
                    os.path.isfile(
                        os.path.join(v2, "docs/meetings/city-council/2026/b.md")
                    )
                )
                self.assertTrue(
                    os.path.isfile(
                        os.path.join(v2, "docs/meetings/city-council/2026/a.md")
                    )
                )
                self.assertTrue(
                    os.path.isfile(os.path.join(v2, "docs/index.md"))
                )  # authored survives

    def test_unchanged_cycle_pushes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            remote = _make_remote(tmp, seed={"docs/index.md": "# Home\n"})
            clone = os.path.join(tmp, "clone")
            pages = {"meetings/index.md": "ROOT\n", "transparency.md": "T\n"}
            with (
                patch.object(settings, "CONTENT_REPO_REMOTE", remote),
                patch.object(settings, "CONTENT_REPO_DIR", clone),
                patch.object(settings, "CONTENT_REPO_BRANCH", "main"),
                patch.object(
                    settings, "STATIC_SITE_DOCS_DIR", os.path.join(clone, "docs")
                ),
            ):
                _StubPublisher(pages).run()
                head1 = _git(clone, "rev-parse", "HEAD")
                _StubPublisher(pages).run()  # identical render
                head2 = _git(clone, "rev-parse", "HEAD")
            self.assertEqual(head1, head2)  # no second commit

    def test_renamed_and_reclassified_meetings_leave_no_orphans(self):
        """Reconcile: a meeting that is renamed (key change) or reclassified (moves
        to another type directory) has its old page pruned and the new one written,
        emptied directories go, and authored files in the same tree survive."""
        with tempfile.TemporaryDirectory() as tmp:
            remote = _make_remote(
                tmp,
                seed={
                    "docs/index.md": "# Authored home\n",
                    "docs/meetings/city-council/2026/notes.md": "authored\n",
                },
            )
            clone = os.path.join(tmp, "clone")
            with (
                patch.object(settings, "CONTENT_REPO_REMOTE", remote),
                patch.object(settings, "CONTENT_REPO_DIR", clone),
                patch.object(settings, "CONTENT_REPO_BRANCH", "main"),
                patch.object(
                    settings, "STATIC_SITE_DOCS_DIR", os.path.join(clone, "docs")
                ),
            ):
                _StubPublisher(
                    {
                        "meetings/city-council/2026/a.md": "A\n",
                        "meetings/city-council/2026/b.md": "B\n",
                        "meetings/city-council/2026/index.md": "YR\n",
                        "meetings/special-meeting/2026/index.md": "SP\n",
                        "meetings/special-meeting/2026/c.md": "C\n",
                    }
                ).run()
                # a: renamed (date corrected); b: reclassified to planning
                # commission; the special-meeting type vanishes entirely.
                _StubPublisher(
                    {
                        "meetings/city-council/2026/a-fixed.md": "A\n",
                        "meetings/city-council/2026/index.md": "YR2\n",
                        "meetings/planning-commission/2026/b.md": "B\n",
                        "meetings/planning-commission/2026/index.md": "PC\n",
                    }
                ).run()

                docs = os.path.join(_verify_tree(tmp, remote), "docs")
                present = {
                    os.path.relpath(os.path.join(root, f), docs).replace(os.sep, "/")
                    for root, _, files in os.walk(docs)
                    for f in files
                }
                self.assertEqual(
                    present,
                    {
                        "index.md",
                        "meetings/city-council/2026/notes.md",  # authored
                        "meetings/city-council/2026/a-fixed.md",
                        "meetings/city-council/2026/index.md",
                        "meetings/planning-commission/2026/b.md",
                        "meetings/planning-commission/2026/index.md",
                    },
                )
                self.assertFalse(
                    os.path.exists(os.path.join(docs, "meetings/special-meeting"))
                )


class TestReconcileIsStaticOnly(unittest.TestCase):
    def test_static_destination_has_no_wiki_audit_machinery(self):
        """Wiki refresh/stale-section handling (WikiUpdater._refresh_upgraded_meetings
        in update_wiki.py) must not be reachable from the static destination."""
        from src.processors.update_static_site import StaticSiteUpdater
        from src.processors.update_wiki import WikiUpdater
        from src.publishers.registry import PUBLISHERS

        self.assertIs(
            PUBLISHERS["update_static_site"].processor_class, StaticSiteUpdater
        )
        self.assertFalse(issubclass(StaticSiteUpdater, WikiUpdater))
        self.assertFalse(hasattr(StaticSiteUpdater, "_refresh_upgraded_meetings"))
        self.assertFalse(StaticSiteUpdater.applies_floor)


if __name__ == "__main__":
    unittest.main()
