"""Unit tests for worktree_lifecycle (stdlib unittest + real temp git repos)."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from worktree_lifecycle import (  # noqa: E402
    IDENTITY_FILENAME,
    PortSlotRegistry,
    WorktreeError,
    WorktreeManager,
    compute_setup_fingerprint,
    verify_docker_ownership,
    verify_host_listener_ownership,
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


class WorktreeLifecycleTests(unittest.TestCase):
    def _init_repo(self, tmp: Path) -> tuple[Path, Path]:
        bare = tmp / "remote.git"
        main = tmp / "acme-app"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
        subprocess.run(["git", "clone", str(bare), str(main)], check=True, capture_output=True)
        _git(main, "config", "user.name", "Test Bot")
        _git(main, "config", "user.email", "test@example.invalid")
        (main / "README.md").write_text("init\n", encoding="utf-8")
        (main / "pnpm-lock.yaml").write_text("lock-v1\n", encoding="utf-8")
        _git(main, "add", ".")
        _git(main, "commit", "-m", "init")
        _git(main, "push", "-u", "origin", "main")
        return bare, main

    def test_create_reuse_cache_and_port_assignment(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _, main = self._init_repo(tmp)
            mgr = WorktreeManager(tmp / "managed", tmp / "state")

            setup_calls: list[dict] = []
            res1 = mgr.create_or_reuse(
                main,
                "ISSUE-17",
                issue="ISSUE-17",
                port_range=(43101, 43105),
                setup_cmd="scripts/setup.sh",
                config_subset={"port_range": [43101, 43105]},
                setup_runner=lambda card: setup_calls.append(card),
                port_probe=lambda p: p != 43101,  # 43101 busy -> picks 43102
            )
            self.assertTrue(res1["setup_ran"])
            self.assertEqual(res1["port"], 43102)
            self.assertEqual(len(setup_calls), 1)
            real = Path(res1["real_root"])
            public = Path(res1["public_root"])
            self.assertTrue(public.is_symlink())
            self.assertEqual(public.resolve(), real)
            self.assertEqual(public.name, "acme-app-wt-issue-17")

            # Re-entry without passing issue explicitly preserves issue, port, and skips setup.
            res2 = mgr.create_or_reuse(
                main,
                "ISSUE-17",
                port_range=(43101, 43105),
                setup_cmd="scripts/setup.sh",
                config_subset={"port_range": [43101, 43105]},
                setup_runner=lambda card: setup_calls.append(card),
                port_probe=lambda _p: True,
            )
            self.assertFalse(res2["setup_ran"])
            self.assertEqual(res2["port"], 43102)
            self.assertEqual(res2["issue"], "ISSUE-17")
            self.assertEqual(len(setup_calls), 1)

            # Modifying lockfile invalidates fingerprint and re-runs setup.
            (real / "pnpm-lock.yaml").write_text("lock-v2\n", encoding="utf-8")
            res3 = mgr.create_or_reuse(
                main,
                "ISSUE-17",
                port_range=(43101, 43105),
                setup_cmd="scripts/setup.sh",
                config_subset={"port_range": [43101, 43105]},
                setup_runner=lambda card: setup_calls.append(card),
                port_probe=lambda _p: True,
            )
            self.assertTrue(res3["setup_ran"])
            self.assertEqual(len(setup_calls), 2)

    def test_port_registry_exhaustion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            reg = PortSlotRegistry(tmp / "state")
            wt1 = tmp / "wt1"
            wt2 = tmp / "wt2"
            wt1.mkdir()
            wt2.mkdir()
            self.assertEqual(reg.assign(wt1, "a", (45001, 45001), port_probe=lambda _p: True), 45001)
            with self.assertRaises(WorktreeError):
                reg.assign(wt2, "b", (45001, 45001), port_probe=lambda _p: True)

    def test_host_and_docker_ownership_checks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            wt = tmp / "wt"
            data_dir = wt / "data"
            data_dir.mkdir(parents=True)
            (wt / IDENTITY_FILENAME).write_text(
                '{"slug": "issue-17", "branch": "feat/issue-17"}', encoding="utf-8"
            )

            # Host ownership pass & fail
            pids = verify_host_listener_ownership(wt, 43101, lambda _p: [101], lambda _pid: wt / "sub")
            self.assertEqual(pids, {101})
            with self.assertRaises(WorktreeError):
                verify_host_listener_ownership(wt, 43101, lambda _p: [102], lambda _pid: tmp / "other")

            spec = {
                "kind": "docker",
                "container": "acme-api-{slug}",
                "worktree_label": "acme.served_worktree",
                "branch_label": "acme.served_branch",
                "container_port": 8080,
                "data_mount": "/data",
                "data_path": "data",
            }
            valid_info = {
                "running": True,
                "id": "a" * 64,
                "image": "sha256:" + "b" * 64,
                "started_at": "2026-12-01T10:00:00Z",
                "labels": {
                    "acme.served_worktree": str(wt.resolve()),
                    "acme.served_branch": "feat/issue-17",
                },
                "ports": {"8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": "43101"}]},
                "mounts": [{"Type": "bind", "Destination": "/data", "Source": str(data_dir.resolve())}],
            }
            out = verify_docker_ownership(wt, 43101, spec, lambda _name: valid_info)
            self.assertEqual(out["container"], "acme-api-issue-17")

            # Reject 0.0.0.0 exposure
            bad_port = {**valid_info, "ports": {"8080/tcp": [{"HostIp": "0.0.0.0", "HostPort": "43101"}]}}
            with self.assertRaises(WorktreeError):
                verify_docker_ownership(wt, 43101, spec, lambda _name: bad_port)

            # Reject wrong branch label
            bad_branch = {
                **valid_info,
                "labels": {"acme.served_worktree": str(wt.resolve()), "acme.served_branch": "feat/other"},
            }
            with self.assertRaises(WorktreeError):
                verify_docker_ownership(wt, 43101, spec, lambda _name: bad_branch)

    def test_teardown_guards_against_lost_work(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _, main = self._init_repo(tmp)
            mgr = WorktreeManager(tmp / "managed", tmp / "state")
            created = mgr.create_or_reuse(main, "ISSUE-20", port_range=(43201, 43205), port_probe=lambda _p: True)
            wt = Path(created["real_root"])

            # Refuse main checkout
            with self.assertRaises(WorktreeError):
                mgr.teardown(main, lambda _b: {"state": "MERGED", "head_sha": "abc"})

            # Dirty file blocks teardown
            (wt / "notes.txt").write_text("wip\n", encoding="utf-8")
            with self.assertRaises(WorktreeError):
                mgr.teardown(wt, lambda _b: {"state": "MERGED", "head_sha": "abc"})

            # Commit locally (unpushed & unmerged) -> blocked
            _git(wt, "add", "notes.txt")
            _git(wt, "commit", "-m", "feat: add notes")
            sha1 = _git(wt, "rev-parse", "HEAD")
            with self.assertRaises(WorktreeError):
                mgr.teardown(wt, lambda _b: {"state": "OPEN", "head_sha": sha1})

            # Cancelled without push -> blocked
            with self.assertRaises(WorktreeError):
                mgr.teardown(wt, lambda _b: {"state": "NONE", "head_sha": ""}, cancelled=True)

            # Merged PR whose head_sha is older than local extra commit -> blocked
            (wt / "extra.txt").write_text("extra\n", encoding="utf-8")
            _git(wt, "add", "extra.txt")
            _git(wt, "commit", "-m", "extra after merge")
            with self.assertRaises(WorktreeError):
                mgr.teardown(wt, lambda _b: {"state": "MERGED", "head_sha": sha1})

            # Push and teardown as cancelled -> succeeds & releases slot
            _git(wt, "push", "-u", "origin", "feat/issue-20")
            teardown_called: list[str] = []
            res = mgr.teardown(
                wt,
                lambda _b: {"state": "OPEN", "head_sha": _git(wt, "rev-parse", "HEAD")},
                cancelled=True,
                teardown_runner=lambda c: teardown_called.append(c["slug"]),
            )
            self.assertTrue(res["removed"])
            self.assertEqual(teardown_called, ["issue-20"])
            self.assertFalse(wt.exists())
            self.assertFalse(Path(created["public_root"]).exists())
            self.assertEqual(mgr.registry.assign(tmp / "new-wt", "new", (43201, 43201), port_probe=lambda _p: True), 43201)

    def test_fingerprint_changes_on_port(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            fp1 = compute_setup_fingerprint("setup.sh", 43101, {"a": 1}, wt)
            fp2 = compute_setup_fingerprint("setup.sh", 43102, {"a": 1}, wt)
            self.assertNotEqual(fp1, fp2)


if __name__ == "__main__":
    unittest.main()
