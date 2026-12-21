"""Unit tests for immutable-runtime-release."""

from __future__ import annotations

import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from runtime_release import (  # noqa: E402
    ReleaseError,
    RuntimeReleaseManager,
    remove_readonly_tree,
    stable_platform_root,
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def _init_sample_repo(repo: Path, *, message: str = "init", entry_code: str = "print('ok')\n") -> None:
    repo.mkdir(parents=True, exist_ok=True)
    if not (repo / ".git").exists():
        _git(repo, "init")
        _git(repo, "config", "user.name", "Developer")
        _git(repo, "config", "user.email", "developer@example.com")
    tool = repo / "tools" / "cli.py"
    tool.parent.mkdir(parents=True, exist_ok=True)
    tool.write_text(
        "import argparse\n"
        "p = argparse.ArgumentParser(description='demo')\n"
        "p.parse_args()\n"
        + entry_code,
        encoding="utf-8",
    )
    sh = repo / "tools" / "run.sh"
    sh.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    os.chmod(sh, 0o755)
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", message)


class RuntimeReleaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._safe_cleanup)
        self.base = Path(self._tmp.name)
        self.src = self.base / "source-repo"
        self.runtime = self.base / "runtime"

    def _safe_cleanup(self) -> None:
        # Must restore u+w on read-only snapshots BEFORE TemporaryDirectory removes them
        remove_readonly_tree(self.runtime)
        self._tmp.cleanup()

    def test_publish_excludes_git_and_dirty_files_locks_readonly_and_keeps_exec_bit(self) -> None:
        _init_sample_repo(self.src, message="v1")
        # Add untracked dirty file in source repo (must NOT appear in snapshot)
        (self.src / "dirty-untracked.txt").write_text("should-not-ship\n", encoding="utf-8")

        # Sibling runtime data dir (must remain untouched and writable)
        browser_dir = self.runtime / "browser"
        browser_dir.mkdir(parents=True, exist_ok=True)
        cookie_file = browser_dir / "state.json"
        cookie_file.write_text('{"ok": true}\n', encoding="utf-8")

        mgr = RuntimeReleaseManager(self.runtime, keep_versions=3)
        res = mgr.publish(self.src, version="v1-abc", smoke_entries=("tools/cli.py",))

        self.assertEqual(res.version, "v1-abc")
        self.assertFalse((res.release_dir / ".git").exists())
        self.assertFalse((res.release_dir / "dirty-untracked.txt").exists())

        # Read-only bits enforced, executable bit preserved
        cli_mode = (res.release_dir / "tools" / "cli.py").lstat().st_mode
        sh_mode = (res.release_dir / "tools" / "run.sh").lstat().st_mode
        self.assertEqual(cli_mode & 0o222, 0)
        self.assertEqual(sh_mode & 0o222, 0)
        self.assertTrue(sh_mode & stat.S_IXUSR)

        # Sibling data dir untouched & still writable
        self.assertTrue(cookie_file.is_file())
        cookie_file.write_text('{"ok": "updated"}\n', encoding="utf-8")

        # stable_platform_root returns logical symlink path (NOT resolved physical snapshot)
        logical = stable_platform_root(self.runtime)
        self.assertEqual(logical, self.runtime / "current")
        self.assertTrue(logical.is_symlink())
        self.assertNotEqual(logical, logical.resolve())
        self.assertEqual(logical.resolve(), res.release_dir.resolve())

    def test_failed_smoke_or_syntax_cleans_up_and_preserves_current(self) -> None:
        _init_sample_repo(self.src, message="v1")
        mgr = RuntimeReleaseManager(self.runtime, keep_versions=3)
        v1 = mgr.publish(self.src, version="v1-good", smoke_entries=("tools/cli.py",))

        # Commit broken Python syntax -> compileall fails, new snapshot cleaned, v1 stays active
        (self.src / "tools" / "broken.py").write_text("def oops(:\n    pass\n", encoding="utf-8")
        _git(self.src, "add", ".")
        _git(self.src, "commit", "-m", "v2-syntax-err")
        with self.assertRaises(ReleaseError):
            mgr.publish(self.src, version="v2-bad-syntax", smoke_entries=("tools/cli.py",))
        self.assertFalse((self.runtime / "releases" / "v2-bad-syntax").exists())
        self.assertEqual(mgr.current_link.resolve(), v1.release_dir.resolve())

        # Remove broken syntax, make smoke entry exit non-zero -> cleaned up, v1 stays active
        (self.src / "tools" / "broken.py").unlink()
        _git(self.src, "add", "-A")
        _git(self.src, "commit", "-m", "v3-smoke-fail")
        with self.assertRaises(ReleaseError):
            mgr.publish(
                self.src,
                version="v3-bad-smoke",
                smoke_entries=("tools/cli.py",),
                smoke_runner=lambda _e, _c: (1, "", "boom"),
            )
        self.assertFalse((self.runtime / "releases" / "v3-bad-smoke").exists())
        self.assertEqual(mgr.current_link.resolve(), v1.release_dir.resolve())

    def test_rollback_and_prune_keep_recent_n(self) -> None:
        _init_sample_repo(self.src, message="v1")
        mgr = RuntimeReleaseManager(self.runtime, keep_versions=2)

        mgr.publish(self.src, version="20261201-aaa", smoke_entries=("tools/cli.py",))
        mgr.publish(self.src, version="20261202-bbb", smoke_entries=("tools/cli.py",))
        r3 = mgr.publish(self.src, version="20261203-ccc", smoke_entries=("tools/cli.py",))

        # keep_versions=2 pruned the oldest read-only release safely
        self.assertEqual(r3.pruned_versions, ("20261201-aaa",))
        self.assertEqual(mgr.list_versions(), ["20261202-bbb", "20261203-ccc"])

        # Instant rollback to previous version
        rb = mgr.rollback()
        self.assertEqual(rb.version, "20261202-bbb")
        self.assertEqual(rb.previous_version, "20261203-ccc")
        self.assertEqual(mgr.current_link.resolve(), (self.runtime / "releases" / "20261202-bbb").resolve())

        # Rollback forward by unique version prefix
        rb_prefix = mgr.rollback("20261203")
        self.assertEqual(rb_prefix.version, "20261203-ccc")

        # Non-existent prefix raises ReleaseError
        with self.assertRaises(ReleaseError):
            mgr.rollback("99999999")


if __name__ == "__main__":
    unittest.main()
