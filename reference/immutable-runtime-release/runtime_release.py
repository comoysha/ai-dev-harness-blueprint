"""Immutable read-only runtime snapshot release manager (Python 3 stdlib only).

Prevents self-hosting corruption when coding agents edit the platform source repo
while background daemons and merge gates are running:
- Exports a clean snapshot via `git archive` (no `.git`, no untracked dirty files).
- Pre-compiles Python bytecode and applies recursive read-only mode (`chmod a-w`)
  while preserving executable bits and never touching sibling runtime data dirs (e.g. `browser/`).
- Runs offline smoke checks (`--help` / syntax) before switching. Failed snapshots
  are removed safely and the existing `current` symlink stays untouched.
- Atomically switches `current` via temporary symlink + `os.replace`.
- Supports instant `rollback` to previous version or version prefix.
- Keeps the logical `current` symlink path via `stable_platform_root()` instead of `.resolve()`.
"""

from __future__ import annotations

import compileall
from dataclasses import dataclass
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tarfile
import time
from typing import Callable, Sequence


class ReleaseError(RuntimeError):
    """Fail-Closed error raised when snapshot export, smoke gate, or rollback fails."""


@dataclass(frozen=True)
class ReleaseResult:
    version: str
    release_dir: Path
    current_link: Path
    previous_version: str | None
    pruned_versions: tuple[str, ...] = ()


def stable_platform_root(runtime_root: Path | str) -> Path:
    """Return the logical `current` symlink path WITHOUT calling `.resolve()`.

    Callers (daemons, LaunchAgents, hook installers) MUST keep this logical path so
    future atomic symlink flips take effect without pinning processes to an old snapshot.
    """
    return Path(runtime_root) / "current"


def _restore_user_write(path: Path) -> None:
    """Recursively add user write bit (`u+w`) so read-only snapshots can be safely removed."""
    if not path.exists() and not path.is_symlink():
        return
    if path.is_symlink():
        return
    for dirpath, dirnames, filenames in os.walk(path, topdown=True):
        dp = Path(dirpath)
        try:
            mode = dp.lstat().st_mode
            if not stat.S_ISLNK(mode):
                os.chmod(dp, mode | stat.S_IWUSR | stat.S_IXUSR)
        except OSError:
            pass
        for name in filenames:
            fp = dp / name
            try:
                mode = fp.lstat().st_mode
                if not stat.S_ISLNK(mode):
                    os.chmod(fp, mode | stat.S_IWUSR)
            except OSError:
                pass


def remove_readonly_tree(path: Path) -> None:
    """Safely delete a read-only directory tree by restoring `u+w` first."""
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
        return
    if not path.exists():
        return
    _restore_user_write(path)
    shutil.rmtree(path)


def _apply_readonly_tree(root: Path) -> None:
    """Remove all write bits (`a-w`) while preserving existing read/execute bits."""
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        dp = Path(dirpath)
        for name in filenames:
            fp = dp / name
            mode = fp.lstat().st_mode
            if not stat.S_ISLNK(mode):
                os.chmod(fp, mode & ~0o222)
        mode = dp.lstat().st_mode
        if not stat.S_ISLNK(mode):
            os.chmod(dp, mode & ~0o222)


def _atomic_symlink_switch(link_path: Path, target: Path) -> None:
    """Atomically point `link_path` at `target` via sibling temp symlink + `os.replace`."""
    link_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_link = link_path.parent / f".{link_path.name}.tmp.{os.getpid()}.{int(time.time() * 1000)}"
    if tmp_link.exists() or tmp_link.is_symlink():
        tmp_link.unlink()
    os.symlink(str(target), str(tmp_link))
    os.replace(tmp_link, link_path)


def _safe_extract_tar(raw_tar: bytes, dest_dir: Path) -> None:
    """Extract a `git archive` tarball safely without allowing path traversal."""
    dest_resolved = dest_dir.resolve()
    with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:") as tf:
        for member in tf.getmembers():
            member_path = (dest_resolved / member.name).resolve()
            if member_path != dest_resolved and dest_resolved not in member_path.parents:
                raise ReleaseError(f"Tar path traversal rejected: {member.name}")
            if member.issym() or member.islnk():
                raise ReleaseError(f"Unexpected link in archive: {member.name}")
            if member.name == ".git" or member.name.startswith(".git/"):
                continue
        if sys.version_info >= (3, 12):
            tf.extractall(dest_resolved, filter="data")
        else:
            tf.extractall(dest_resolved)


def _default_smoke_runner(entry_path: Path, cwd: Path) -> tuple[int, str, str]:
    proc = subprocess.run(
        [sys.executable, str(entry_path), "--help"],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


class RuntimeReleaseManager:
    """Manage immutable read-only releases under `<runtime_root>/releases/<version>`."""

    def __init__(self, runtime_root: Path | str, *, keep_versions: int = 5) -> None:
        self.runtime_root = Path(runtime_root)
        self.releases_dir = self.runtime_root / "releases"
        self.current_link = stable_platform_root(self.runtime_root)
        self.history_file = self.runtime_root / "release-history.json"
        self.keep_versions = max(1, int(keep_versions))

    def _current_version(self) -> str | None:
        if not self.current_link.is_symlink():
            return None
        target = os.readlink(self.current_link)
        return Path(target).name if target else None

    def _load_history(self) -> list[str]:
        if not self.history_file.is_file():
            return []
        try:
            data = json.loads(self.history_file.read_text(encoding="utf-8"))
            return [str(v) for v in data] if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    def _save_history(self, history: list[str]) -> None:
        self.runtime_root.mkdir(parents=True, exist_ok=True)
        tmp = self.history_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(history, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.history_file)

    def _git_head_short(self, source_repo: Path) -> str:
        proc = subprocess.run(
            ["git", "-C", str(source_repo), "rev-parse", "--short=12", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            raise ReleaseError(f"无法读取源码仓库 HEAD：{proc.stderr.strip()}")
        return proc.stdout.strip()

    def _export_clean_archive(self, source_repo: Path, ref: str, dest_dir: Path) -> None:
        proc = subprocess.run(
            ["git", "-C", str(source_repo), "archive", "--format=tar", ref],
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise ReleaseError(f"git archive 导出失败：{err}")
        dest_dir.mkdir(parents=True, exist_ok=True)
        _safe_extract_tar(proc.stdout, dest_dir)

    def _verify_smoke_entries(
        self,
        snapshot_dir: Path,
        smoke_entries: Sequence[str],
        smoke_runner: Callable[[Path, Path], tuple[int, str, str]],
    ) -> None:
        for rel in smoke_entries:
            entry = snapshot_dir / rel
            if not entry.is_file():
                raise ReleaseError(f"离线冒烟门禁失败：缺少入口文件 {rel}")
            rc, out, err = smoke_runner(entry, snapshot_dir)
            if rc != 0:
                detail = (err or out).strip().splitlines()[:1]
                msg = detail[0] if detail else f"exit={rc}"
                raise ReleaseError(f"离线冒烟门禁失败（{rel}）：{msg}")

    def list_versions(self) -> list[str]:
        if not self.releases_dir.is_dir():
            return []
        return sorted(p.name for p in self.releases_dir.iterdir() if p.is_dir())

    def prune_old_releases(self) -> list[str]:
        """Keep the most recent `keep_versions` snapshots plus the active `current` version."""
        versions = self.list_versions()
        active = self._current_version()
        history = self._load_history()

        # Preserve order from history first, then any remaining directories lexicographically
        ordered: list[str] = [v for v in history if v in versions]
        for v in versions:
            if v not in ordered:
                ordered.append(v)

        keep = set(ordered[-self.keep_versions :])
        if active:
            keep.add(active)

        pruned: list[str] = []
        for ver in ordered:
            if ver not in keep:
                remove_readonly_tree(self.releases_dir / ver)
                pruned.append(ver)

        if pruned:
            remaining = [v for v in ordered if v not in pruned]
            self._save_history(remaining)
        return pruned

    def publish(
        self,
        source_repo: Path | str,
        *,
        ref: str = "HEAD",
        version: str | None = None,
        smoke_entries: Sequence[str] = (),
        smoke_runner: Callable[[Path, Path], tuple[int, str, str]] = _default_smoke_runner,
    ) -> ReleaseResult:
        """Export, byte-compile, lock read-only, smoke-test, and atomically switch `current`."""
        repo = Path(source_repo)
        if not (repo / ".git").exists():
            raise ReleaseError(f"源码目录不是有效 Git 仓库：{repo}")

        sha_short = self._git_head_short(repo)
        ver = version or f"{time.strftime('%Y%m%d%H%M%S')}-{sha_short}"
        release_dir = self.releases_dir / ver
        if release_dir.exists():
            raise ReleaseError(f"目标快照版本已存在：{ver}")

        self.releases_dir.mkdir(parents=True, exist_ok=True)
        previous = self._current_version()

        try:
            self._export_clean_archive(repo, ref, release_dir)

            # Pre-compile bytecode BEFORE making the tree read-only
            compiled_ok = compileall.compile_dir(
                str(release_dir),
                quiet=1,
                force=True,
                legacy=False,
            )
            if not compiled_ok:
                raise ReleaseError("字节码预编译校验失败，拒绝发布快照")

            # Physically lock snapshot read-only while preserving executable bits
            _apply_readonly_tree(release_dir)

            # Offline smoke checks run against the read-only snapshot itself
            self._verify_smoke_entries(release_dir, smoke_entries, smoke_runner)
        except Exception:
            remove_readonly_tree(release_dir)
            raise

        # Atomic symlink flip (never touches sibling data dirs like browser/)
        _atomic_symlink_switch(self.current_link, release_dir)

        history = [v for v in self._load_history() if v != ver]
        history.append(ver)
        self._save_history(history)

        pruned = self.prune_old_releases()
        return ReleaseResult(
            version=ver,
            release_dir=release_dir,
            current_link=self.current_link,
            previous_version=previous,
            pruned_versions=tuple(pruned),
        )

    def rollback(self, target_prefix: str | None = None) -> ReleaseResult:
        """Roll back `current` atomically to the previous release or matching prefix."""
        active = self._current_version()
        available = self.list_versions()
        history = [v for v in self._load_history() if v in available]

        chosen: str | None = None
        if target_prefix:
            matches = [v for v in available if v.startswith(target_prefix)]
            if not matches:
                raise ReleaseError(f"未找到匹配前缀 {target_prefix!r} 的快照版本")
            if len(matches) > 1:
                raise ReleaseError(f"前缀 {target_prefix!r} 匹配多个版本：{matches}")
            chosen = matches[0]
        else:
            candidates = [v for v in history if v != active]
            if not candidates:
                candidates = [v for v in available if v != active]
            if not candidates:
                raise ReleaseError("没有可回滚的历史快照版本")
            chosen = candidates[-1]

        target_dir = self.releases_dir / chosen
        _atomic_symlink_switch(self.current_link, target_dir)

        updated = [v for v in history if v != chosen]
        updated.append(chosen)
        self._save_history(updated)

        return ReleaseResult(
            version=chosen,
            release_dir=target_dir,
            current_link=self.current_link,
            previous_version=active,
        )
