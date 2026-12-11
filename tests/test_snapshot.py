"""Unit tests for repo_replay.snapshot."""

from __future__ import annotations

import os
from pathlib import Path
import platform
import subprocess
import tempfile
import unittest
from unittest import mock

from repo_replay.snapshot import (
    RepoFingerprint,
    commit_timestamp_iso,
    cow_copy,
    create_time_travel_snapshot,
    fingerprint_repo,
    fingerprints_match,
    resolve_commit,
    scrub_memory_tree,
)


def _git(repo: Path, *args: str, env_extra: dict[str, str] | None = None) -> str:
    env = dict(os.environ)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    if env_extra:
        env.update(env_extra)
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    return res.stdout.strip()


def _init_sample_repo(repo: Path) -> dict[str, str]:
    """Create an isolated git repo with past, base, and future commits + tags + stash."""
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-b", "main", str(repo)],
        check=True,
        capture_output=True,
    )
    _git(repo, "config", "user.name", "Test Author")
    _git(repo, "config", "user.email", "author@example.com")
    _git(repo, "config", "commit.gpgsign", "false")

    # Commit 1 (2026-02-01)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    mem_dir = repo / "memory"
    mem_dir.mkdir()
    (mem_dir / "2026-02-01_init.md").write_text("initial memory\n", encoding="utf-8")
    (mem_dir / "MEMORY.md").write_text(
        "# Memory\n\n"
        "## 2026-02-01 Past Entry\nKeep this past section.\n\n"
        "## 2026-03-10 Base Entry\nKeep this base-day section.\n\n"
        "## 2026-04-15 Future Entry\nStrip this future section.\n"
        "### Nested future detail\nAlso strip nested detail.\n\n"
        "## Undated Notes\n"
        "- 2026-03-05 Keep old bullet\n"
        "- 2026-04-20 Strip future bullet\n"
        "  indented continuation line\n"
        "- [2026-05-01] Strip bracketed future bullet\n"
        "- Plain timeless bullet\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(
        repo,
        "commit",
        "-m",
        "initial commit",
        env_extra={
            "GIT_AUTHOR_DATE": "2026-02-01T10:00:00Z",
            "GIT_COMMITTER_DATE": "2026-02-01T10:00:00Z",
        },
    )
    c1 = _git(repo, "rev-parse", "HEAD")

    # Commit 2 = base commit (2026-03-10T12:00:00-05:00 == 17:00:00Z)
    (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    (mem_dir / "2026-04-05_leaked_filename.md").write_text("oops dated ahead\n", encoding="utf-8")
    (mem_dir / "frontmatter_future.md").write_text(
        "---\ntitle: Future\nupdated: 2026-03-11T00:00:00Z\n---\nSecret ahead.\n",
        encoding="utf-8",
    )
    (mem_dir / "frontmatter_ok.md").write_text(
        "---\ntitle: OK\ndate: 2026-03-10\n---\nValid note.\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(
        repo,
        "commit",
        "-m",
        "base commit",
        env_extra={
            "GIT_AUTHOR_DATE": "2026-03-10T12:00:00-05:00",
            "GIT_COMMITTER_DATE": "2026-03-10T12:00:00-05:00",
        },
    )
    c2 = _git(repo, "rev-parse", "HEAD")
    _git(repo, "tag", "v0.1-base", c2)

    # Commit 3 = future ground-truth commit (2026-04-01)
    (repo / "app.py").write_text("VALUE = 42  # FUTURE SOLUTION\n", encoding="utf-8")
    (repo / "future_only.txt").write_text("TOP_SECRET_FUTURE_SOLUTION\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(
        repo,
        "commit",
        "-m",
        "future fix",
        env_extra={
            "GIT_AUTHOR_DATE": "2026-04-01T09:00:00Z",
            "GIT_COMMITTER_DATE": "2026-04-01T09:00:00Z",
        },
    )
    c3 = _git(repo, "rev-parse", "HEAD")
    _git(repo, "tag", "v0.2-future", c3)
    future_blob = _git(repo, "rev-parse", f"{c3}:future_only.txt")

    # Add a future branch and a stash on source_repo
    _git(repo, "branch", "future-experiment", c3)
    (repo / "app.py").write_text("VALUE = 999\n", encoding="utf-8")
    _git(repo, "stash", "push", "-m", "secret stash")

    return {"c1": c1, "c2": c2, "c3": c3, "future_blob": future_blob}


class TestFingerprint(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = self.root / "repo"
        self.shas = _init_sample_repo(self.repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_clean_fingerprint_and_drift_detection(self) -> None:
        fp1 = fingerprint_repo(self.repo)
        fp2 = fingerprint_repo(self.repo)
        self.assertEqual(fp1.head_sha, self.shas["c3"])
        self.assertEqual(fp1.branch, "main")
        self.assertEqual(fp1.dirty_files, 0)
        self.assertTrue(fp1.captured_at.endswith("Z"))

        ok, msg = fingerprints_match(fp1, fp2)
        self.assertTrue(ok, msg)

        # Unstaged edit changes status_hash and dirty_files
        (self.repo / "app.py").write_text("VALUE = 100\n", encoding="utf-8")
        fp_dirty = fingerprint_repo(self.repo)
        self.assertEqual(fp_dirty.dirty_files, 1)
        ok, msg = fingerprints_match(fp1, fp_dirty)
        self.assertFalse(ok)
        self.assertIn("hash", msg)

        # Staged change differs from unstaged change
        _git(self.repo, "add", "app.py")
        fp_staged = fingerprint_repo(self.repo)
        ok, _ = fingerprints_match(fp_dirty, fp_staged)
        self.assertFalse(ok)

        # Untracked file bumps dirty_files
        (self.repo / "untracked.tmp").write_text("scratch\n", encoding="utf-8")
        fp_untracked = fingerprint_repo(self.repo)
        self.assertEqual(fp_untracked.dirty_files, 2)
        ok, msg = fingerprints_match(fp_staged, fp_untracked)
        self.assertFalse(ok)
        self.assertIn("dirty file count", msg)

    def test_branch_and_head_drift(self) -> None:
        fp1 = fingerprint_repo(self.repo)
        _git(self.repo, "checkout", "-b", "other-branch")
        fp2 = fingerprint_repo(self.repo)
        ok, msg = fingerprints_match(fp1, fp2)
        self.assertFalse(ok)
        self.assertIn("branch", msg)

        fake = RepoFingerprint(
            head_sha="0" * 40,
            branch=fp1.branch,
            status_hash=fp1.status_hash,
            dirty_files=fp1.dirty_files,
            captured_at=fp1.captured_at,
        )
        ok, msg = fingerprints_match(fp1, fake)
        self.assertFalse(ok)
        self.assertIn("HEAD", msg)


class TestCommitHelpersAndCowCopy(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = self.root / "repo"
        self.shas = _init_sample_repo(self.repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_resolve_and_timestamp(self) -> None:
        self.assertEqual(resolve_commit(self.repo, "v0.1-base"), self.shas["c2"])
        self.assertEqual(resolve_commit(self.repo, "HEAD~1"), self.shas["c2"])
        self.assertEqual(resolve_commit(self.repo, self.shas["c2"][:8]), self.shas["c2"])
        # 2026-03-10T12:00:00-05:00 converts to 2026-03-10T17:00:00Z
        self.assertEqual(commit_timestamp_iso(self.repo, self.shas["c2"]), "2026-03-10T17:00:00Z")

        with self.assertRaises(ValueError):
            resolve_commit(self.repo, "nonexistent-ref-xyz")

    def test_cow_copy_native_and_fallbacks(self) -> None:
        src = self.root / "cache_src"
        (src / "nested").mkdir(parents=True)
        f = src / "nested" / "blob.bin"
        f.write_bytes(b"hello world" * 100)
        os.utime(f, (1700000000, 1700000000))
        (src / "link.txt").symlink_to("nested/blob.bin")

        dst = self.root / "cache_dst"
        strategy, elapsed = cow_copy(src, dst)
        self.assertIn(strategy, {"apfs-cow", "reflink-cow", "copytree"})
        if platform.system() == "Darwin":
            self.assertEqual(strategy, "apfs-cow")
        self.assertGreaterEqual(elapsed, 0.0)
        self.assertEqual((dst / "nested" / "blob.bin").read_bytes(), f.read_bytes())
        self.assertTrue((dst / "link.txt").is_symlink())
        self.assertEqual(int((dst / "nested" / "blob.bin").stat().st_mtime), 1700000000)

        # Fallback to copytree when cp fails
        dst_fb = self.root / "cache_fallback"
        failed = subprocess.CompletedProcess(args=["cp"], returncode=1, stdout="", stderr="no cow")
        with mock.patch("repo_replay.snapshot.subprocess.run", return_value=failed):
            strat2, _ = cow_copy(src, dst_fb)
        self.assertEqual(strat2, "copytree")
        self.assertEqual((dst_fb / "nested" / "blob.bin").read_bytes(), f.read_bytes())

        # Linux reflink path
        dst_linux = self.root / "cache_linux"
        ok_proc = subprocess.CompletedProcess(args=["cp"], returncode=0, stdout="", stderr="")
        with (
            mock.patch("repo_replay.snapshot.platform.system", return_value="Linux"),
            mock.patch("repo_replay.snapshot.subprocess.run", return_value=ok_proc) as mocked_run,
        ):
            strat3, _ = cow_copy(src, dst_linux)
        self.assertEqual(strat3, "reflink-cow")
        self.assertEqual(mocked_run.call_args[0][0][:3], ["cp", "-a", "--reflink=auto"])


class TestScrubMemoryTree(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_scrub_filenames_frontmatter_sections_bullets_and_code_fences(self) -> None:
        mem = self.root / "memory"
        mem.mkdir()
        (mem / "2026-03-01_keep.md").write_text("old\n", encoding="utf-8")
        (mem / "2026-03-10_exact_day.md").write_text("same day\n", encoding="utf-8")
        (mem / "2026-03-11_future.md").write_text("future\n", encoding="utf-8")
        (mem / "fm_future_ts.md").write_text(
            "---\nupdated: 2026-03-10T18:00:00Z\n---\nfuture timestamp\n",
            encoding="utf-8",
        )
        (mem / "fm_past_ts.md").write_text(
            "---\nupdated: 2026-03-10T12:00:00Z\n---\npast timestamp\n",
            encoding="utf-8",
        )
        (mem / "binary.dat").write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe")
        (mem / "NOTES.md").write_text(
            "# Notes\n\n"
            "```bash\n"
            "# 2026-09-09 comment inside code fence must stay\n"
            "echo ok\n"
            "```\n\n"
            "## 2026-03-09 Good Section\n"
            "Keep me.\n\n"
            "## 2026-03-20 Bad Section\n"
            "Drop me.\n"
            "### Sub-detail\n"
            "Drop sub-detail too.\n\n"
            "## 2026-03-10 Cutoff Day Section\n"
            "- 2026-03-10 keep bullet\n"
            "- 2026-04-01 drop bullet\n"
            "  - nested child of dropped bullet\n"
            "- [2026-05-05] drop bracketed bullet\n"
            "- keep timeless bullet\n",
            encoding="utf-8",
        )

        stats = scrub_memory_tree(mem, "2026-03-10T15:00:00Z")
        self.assertEqual(stats["files_removed"], 2)
        self.assertEqual(stats["files_filtered"], 1)
        self.assertEqual(stats["sections_stripped"], 3)  # 1 section + 2 bullets
        self.assertEqual(stats["kept_files"], 5)

        self.assertTrue((mem / "2026-03-01_keep.md").exists())
        self.assertTrue((mem / "2026-03-10_exact_day.md").exists())
        self.assertFalse((mem / "2026-03-11_future.md").exists())
        self.assertFalse((mem / "fm_future_ts.md").exists())
        self.assertTrue((mem / "fm_past_ts.md").exists())
        self.assertTrue((mem / "binary.dat").exists())

        notes = (mem / "NOTES.md").read_text(encoding="utf-8")
        self.assertIn("# 2026-09-09 comment inside code fence must stay", notes)
        self.assertIn("Keep me.", notes)
        self.assertNotIn("Bad Section", notes)
        self.assertNotIn("Drop sub-detail too.", notes)
        self.assertIn("2026-03-10 keep bullet", notes)
        self.assertNotIn("drop bullet", notes)
        self.assertNotIn("nested child of dropped bullet", notes)
        self.assertNotIn("drop bracketed bullet", notes)
        self.assertIn("keep timeless bullet", notes)


class TestTimeTravelSnapshot(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.source_repo = self.root / "source"
        self.shas = _init_sample_repo(self.source_repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_hermetic_snapshot_anti_leakage_caches_memory_and_source_immutability(self) -> None:
        # Put an untracked cache dir and dirty changes in source_repo
        cache_dir = self.source_repo / ".cache" / "deps"
        cache_dir.mkdir(parents=True)
        (cache_dir / "pkg.bin").write_bytes(b"cached-artifact-12345")
        (self.source_repo / "dirty_untracked.txt").write_text("local WIP\n", encoding="utf-8")
        (self.source_repo / "app.py").write_text("VALUE = 777  # dirty\n", encoding="utf-8")

        before_fp = fingerprint_repo(self.source_repo)

        slot_dir = self.root / "slots" / "slot-1"
        res = create_time_travel_snapshot(
            source_repo=self.source_repo,
            slot_dir=slot_dir,
            base_commit=self.shas["c2"],
            ground_truth_commit=self.shas["c3"],
            memory_paths=("memory",),
            preserve_caches=(".cache/deps", "missing_cache_ignored"),
        )

        # Source repo MUST be 100% untouched
        after_fp = fingerprint_repo(self.source_repo)
        ok, msg = fingerprints_match(before_fp, after_fp)
        self.assertTrue(ok, f"source_repo mutated: {msg}")

        # Verify checkout & origin_bare state
        self.assertEqual(res.base_sha, self.shas["c2"])
        self.assertEqual(res.cutoff_iso, "2026-03-10T17:00:00Z")
        self.assertEqual(res.canary_sha, self.shas["c3"])
        self.assertTrue(res.canary_verified_absent)
        self.assertIn(res.clone_strategy, {"apfs-cow", "reflink-cow", "copytree"})
        self.assertGreater(res.clone_ms, 0.0)
        self.assertEqual(res.caches_preserved, [".cache/deps"])

        self.assertEqual(_git(res.workdir, "rev-parse", "HEAD"), self.shas["c2"])
        self.assertEqual(_git(res.workdir, "rev-parse", "--abbrev-ref", "HEAD"), "main")
        self.assertEqual((res.workdir / "app.py").read_text(encoding="utf-8"), "VALUE = 2\n")
        self.assertFalse((res.workdir / "future_only.txt").exists())
        self.assertFalse((res.workdir / "dirty_untracked.txt").exists())
        self.assertEqual(
            (res.workdir / ".cache" / "deps" / "pkg.bin").read_bytes(),
            b"cached-artifact-12345",
        )

        # Mathematical anti-leakage: future commit, future blob, tags, branches, stashes ALL absent!
        for target_repo in (res.workdir, res.origin_bare):
            for forbidden_obj in (self.shas["c3"], self.shas["future_blob"]):
                chk = subprocess.run(
                    ["git", "-C", str(target_repo), "cat-file", "-e", forbidden_obj],
                    capture_output=True,
                )
                self.assertNotEqual(chk.returncode, 0, f"{forbidden_obj} leaked into {target_repo}")
            tags = _git(target_repo, "tag", "-l")
            self.assertEqual(tags, "")
            refs = _git(target_repo, "for-each-ref", "--format=%(refname)")
            self.assertNotIn("future-experiment", refs)
            self.assertNotIn("refs/stash", refs)

        # Verify memory_scrub counts & contents
        self.assertEqual(res.memory_scrub["files_removed"], 2)
        self.assertEqual(res.memory_scrub["files_filtered"], 1)
        self.assertEqual(res.memory_scrub["sections_stripped"], 3)
        self.assertFalse((res.workdir / "memory" / "2026-04-05_leaked_filename.md").exists())
        self.assertFalse((res.workdir / "memory" / "frontmatter_future.md").exists())
        self.assertTrue((res.workdir / "memory" / "frontmatter_ok.md").exists())
        mem_md = (res.workdir / "memory" / "MEMORY.md").read_text(encoding="utf-8")
        self.assertIn("Past Entry", mem_md)
        self.assertIn("Base Entry", mem_md)
        self.assertNotIn("Future Entry", mem_md)
        self.assertNotIn("Strip future bullet", mem_md)
        self.assertNotIn("Strip bracketed future bullet", mem_md)
        self.assertIn("Keep old bullet", mem_md)

        # Sandboxed agent can commit and push to origin_bare cleanly even with empty HOME
        isolated_home = self.root / "empty_home"
        isolated_home.mkdir()
        (res.workdir / "agent_fix.py").write_text("FIXED = True\n", encoding="utf-8")
        _git(res.workdir, "add", "agent_fix.py", env_extra={"HOME": str(isolated_home)})
        _git(
            res.workdir,
            "commit",
            "-m",
            "agent commit",
            env_extra={"HOME": str(isolated_home)},
        )
        _git(res.workdir, "push", "origin", "main", env_extra={"HOME": str(isolated_home)})
        new_sha = _git(res.workdir, "rev-parse", "HEAD")
        self.assertEqual(_git(res.origin_bare, "rev-parse", "refs/heads/main"), new_sha)

        # Source repo STILL untouched after sandbox commit + push
        after_push_fp = fingerprint_repo(self.source_repo)
        ok, msg = fingerprints_match(before_fp, after_push_fp)
        self.assertTrue(ok, msg)

    def test_auto_canary_from_source_head_and_leak_guard_error(self) -> None:
        slot_dir = self.root / "slots" / "auto-canary"
        res = create_time_travel_snapshot(
            source_repo=self.source_repo,
            slot_dir=slot_dir,
            base_commit=self.shas["c2"],
        )
        self.assertEqual(res.canary_sha, self.shas["c3"])
        self.assertTrue(res.canary_verified_absent)

        # Misconfigured ground_truth_commit equal to an ancestor MUST raise RuntimeError
        with self.assertRaises(RuntimeError):
            create_time_travel_snapshot(
                source_repo=self.source_repo,
                slot_dir=self.root / "slots" / "bad-canary",
                base_commit=self.shas["c2"],
                ground_truth_commit=self.shas["c1"],
            )

    def test_untracked_future_mtime_scrubbed_in_git_repo(self) -> None:
        slot_dir = self.root / "slots" / "mtime-test"
        res = create_time_travel_snapshot(
            source_repo=self.source_repo,
            slot_dir=slot_dir,
            base_commit=self.shas["c2"],
            cutoff_date="2026-03-10",
        )
        untracked_future = res.workdir / "memory" / "fresh_untracked.md"
        untracked_future.write_text("no date in name or frontmatter\n", encoding="utf-8")
        # Set mtime strictly after 2026-03-10
        os.utime(untracked_future, (1775000000, 1775000000))  # 2026-03-31 UTC

        stats = scrub_memory_tree(res.workdir / "memory", "2026-03-10T23:59:59Z")
        self.assertFalse(untracked_future.exists())
        self.assertTrue((res.workdir / "memory" / "2026-02-01_init.md").exists())
        self.assertGreaterEqual(stats["files_removed"], 1)

    def test_preserve_caches_rejects_escape(self) -> None:
        with self.assertRaises(ValueError):
            create_time_travel_snapshot(
                source_repo=self.source_repo,
                slot_dir=self.root / "slots" / "escape",
                base_commit=self.shas["c2"],
                preserve_caches=("../outside",),
            )
        with self.assertRaises(ValueError):
            create_time_travel_snapshot(
                source_repo=self.source_repo,
                slot_dir=self.root / "slots" / "git-target",
                base_commit=self.shas["c2"],
                preserve_caches=(".git",),
            )


if __name__ == "__main__":
    unittest.main()
