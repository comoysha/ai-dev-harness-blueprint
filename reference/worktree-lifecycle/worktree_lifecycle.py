"""Task-scoped persistent worktree, port slot registry, ownership & safe teardown."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import time
from typing import Any, Callable, Iterable


IDENTITY_FILENAME = ".harness-workspace.json"
ISSUE_RE = re.compile(r"^[A-Za-z]+-[0-9]+$")
LOCKFILE_NAMES = (
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "bun.lockb",
    "uv.lock",
    "poetry.lock",
    "requirements.txt",
    "Pipfile.lock",
    "Gemfile.lock",
)


class WorktreeError(RuntimeError):
    """Raised when a persistent worktree invariant or safety check fails."""


def slugify(name: str) -> str:
    """Normalize a task name or issue key into a safe lowercase kebab-case slug."""
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    if not slug or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug):
        raise WorktreeError(f"无法从名称生成合法 slug：{name!r}")
    return slug


def is_local_port_free(port: int) -> bool:
    """Probe whether 127.0.0.1:<port> can accept a listener (SO_REUSEADDR enabled)."""
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise WorktreeError(f"非法端口号：{port!r}")
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


class PortSlotRegistry:
    """Atomic directory-locked port registry for concurrent task worktrees."""

    def __init__(self, state_dir: Path | str, lock_timeout: float = 5.0) -> None:
        self.state_dir = Path(state_dir)
        self.slots_file = self.state_dir / "slots.json"
        self.lock_dir = self.state_dir / "slots.lock"
        self.lock_timeout = lock_timeout

    def _acquire_lock(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.lock_timeout
        while True:
            try:
                self.lock_dir.mkdir()
                return
            except FileExistsError:
                if time.monotonic() >= deadline:
                    raise WorktreeError(f"获取端口槽位锁超时：{self.lock_dir}")
                time.sleep(0.02)

    def _release_lock(self) -> None:
        try:
            self.lock_dir.rmdir()
        except OSError:
            pass

    def _read(self) -> dict[str, dict[str, Any]]:
        if not self.slots_file.exists():
            return {}
        try:
            data = json.loads(self.slots_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise WorktreeError(f"无法读取端口槽位表：{self.slots_file}") from exc
        if not isinstance(data, dict):
            raise WorktreeError("端口槽位表格式必须是 JSON 对象")
        return data

    def _write(self, data: dict[str, dict[str, Any]]) -> None:
        tmp = self.slots_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.slots_file)

    def assign(
        self,
        real_root: Path | str,
        slug: str,
        port_range: tuple[int, int],
        port_probe: Callable[[int], bool] | None = None,
    ) -> int:
        """Assign or idempotently reuse a local port for the given canonical worktree path."""
        lo, hi = port_range
        if lo <= 0 or hi > 65535 or lo > hi:
            raise WorktreeError(f"非法端口范围：{port_range!r}")
        real = str(Path(real_root).resolve())
        probe = port_probe or is_local_port_free

        self._acquire_lock()
        try:
            data = self._read()
            aliases = [k for k in data if k != real and os.path.realpath(k) == real]
            for alias in aliases:
                if real in data and data[real].get("port") != data[alias].get("port"):
                    raise WorktreeError(f"端口槽位存在别名冲突：{alias} 与 {real} 端口不一致")
                data.setdefault(real, data[alias])
                del data[alias]
            if aliases:
                self._write(data)

            if real in data and isinstance(data[real].get("port"), int):
                return int(data[real]["port"])

            used = {entry.get("port") for entry in data.values() if isinstance(entry, dict)}
            for candidate in range(lo, hi + 1):
                if candidate in used:
                    continue
                if probe(candidate):
                    data[real] = {"slug": slug, "port": candidate}
                    self._write(data)
                    return candidate
            raise WorktreeError(f"端口段 {lo}-{hi} 已耗尽或全部被占用")
        finally:
            self._release_lock()

    def release(self, real_root: Path | str) -> None:
        """Release any slot entries pointing to the given canonical worktree path."""
        real = str(Path(real_root).resolve())
        if not self.slots_file.exists():
            return
        self._acquire_lock()
        try:
            data = self._read()
            filtered = {k: v for k, v in data.items() if os.path.realpath(k) != real}
            if len(filtered) != len(data):
                self._write(filtered)
        finally:
            self._release_lock()


def compute_setup_fingerprint(
    setup_cmd: str,
    port: int | None,
    config_subset: dict[str, Any] | None,
    worktree_root: Path | str,
) -> str:
    """Compute a 16-char SHA-256 fingerprint for idempotent worktree setup caching."""
    root = Path(worktree_root)
    hasher = hashlib.sha256()
    hasher.update(f"{setup_cmd}\n{'' if port is None else port}\n".encode("utf-8"))
    if config_subset is not None:
        canonical = json.dumps(config_subset, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        hasher.update(canonical.encode("utf-8"))
        hasher.update(b"\n")
    for lock_name in LOCKFILE_NAMES:
        lock_path = root / lock_name
        if lock_path.is_file():
            hasher.update(f"{lock_name}\n".encode("utf-8"))
            hasher.update(lock_path.read_bytes())
    return hasher.hexdigest()[:16]


def verify_host_listener_ownership(
    real_root: Path | str,
    port: int,
    pids_for_port: Callable[[int], Iterable[int]],
    cwd_for_pid: Callable[[int], Path | str | None],
) -> set[int]:
    """Verify every PID listening on port has its cwd inside real_root."""
    root = Path(real_root).resolve()
    pids = {int(pid) for pid in pids_for_port(port)}
    if not pids:
        raise WorktreeError(f"端口 {port} 上没有检测到监听进程")
    for pid in pids:
        raw_cwd = cwd_for_pid(pid)
        if not raw_cwd:
            raise WorktreeError(f"无法读取监听进程 PID {pid} 的工作目录")
        cwd = Path(raw_cwd).resolve()
        if cwd != root and root not in cwd.parents:
            raise WorktreeError(f"端口 {port} 上的进程 PID {pid} 不属于当前工作目录 {root}（实际 cwd={cwd}）")
    return pids


def verify_docker_ownership(
    real_root: Path | str,
    expected_port: int,
    spec: dict[str, Any],
    inspect_fn: Callable[[str], dict[str, Any]],
) -> dict[str, Any]:
    """Inspect public Docker metadata (labels, bind mount, loopback port) without reading secrets."""
    root = Path(real_root).resolve()
    ident_path = root / IDENTITY_FILENAME
    try:
        ident = json.loads(ident_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise WorktreeError("Docker 归属核验缺少合法的工作目录身份证") from exc

    slug = ident.get("slug")
    branch = ident.get("branch")
    if not isinstance(slug, str) or not slug or not isinstance(branch, str) or not branch:
        raise WorktreeError("工作目录身份证缺少 slug 或 branch")

    required_fields = {"kind", "container", "worktree_label", "branch_label", "data_mount", "data_path", "container_port"}
    if not isinstance(spec, dict) or not required_fields.issubset(spec) or spec.get("kind") != "docker":
        raise WorktreeError("Docker ownership 配置不完整")

    container_name = str(spec["container"]).format_map({"slug": slug})
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", container_name):
        raise WorktreeError(f"Docker 容器名非法：{container_name}")

    info = inspect_fn(container_name)
    if not isinstance(info, dict) or info.get("running") is not True:
        raise WorktreeError(f"Docker 容器 {container_name} 未处于运行状态")

    cid = info.get("id", "")
    image = info.get("image", "")
    if not re.fullmatch(r"[0-9a-f]{64}", cid) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise WorktreeError("Docker 容器或镜像摘要格式非法")

    labels = info.get("labels") or {}
    if labels.get(spec["worktree_label"]) != str(root) or labels.get(spec["branch_label"]) != branch:
        raise WorktreeError("Docker 容器标签与当前工作目录或分支不匹配")

    port_key = f"{int(spec['container_port'])}/tcp"
    bindings = (info.get("ports") or {}).get(port_key)
    expected_binding = [{"HostIp": "127.0.0.1", "HostPort": str(expected_port)}]
    if bindings != expected_binding:
        raise WorktreeError(f"Docker 端口映射必须仅绑定 127.0.0.1:{expected_port}，实际：{bindings!r}")

    expected_data = (root / spec["data_path"]).resolve(strict=True)
    mounts = [m for m in (info.get("mounts") or []) if m.get("Destination") == spec["data_mount"]]
    if len(mounts) != 1 or mounts[0].get("Type") != "bind":
        raise WorktreeError("Docker 数据目录必须为单一 bind mount")
    actual_source = Path(mounts[0].get("Source", "")).resolve(strict=True)
    if actual_source != expected_data:
        raise WorktreeError(f"Docker 数据挂载路径不匹配：预期 {expected_data}，实际 {actual_source}")

    return {
        "kind": "docker",
        "container": container_name,
        "container_id": cid,
        "image": image,
        "started_at": info.get("started_at"),
        "data_path": str(expected_data),
        "port": expected_port,
    }


def _run_git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise WorktreeError(f"git {' '.join(args)} 失败：{detail}")
    return proc


def _main_root_of(path: Path) -> Path:
    common = _run_git(path, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    return Path(common).parent.resolve()


def _is_main_checkout(path: Path) -> bool:
    gd = Path(_run_git(path, "rev-parse", "--absolute-git-dir").stdout.strip()).resolve()
    cd = Path(_run_git(path, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()).resolve()
    return gd == cd


class WorktreeManager:
    """Manage task-scoped persistent Git worktrees and safe Fail-Closed teardown."""

    def __init__(self, managed_root: Path | str, state_dir: Path | str) -> None:
        self.managed_root = Path(managed_root)
        self.registry = PortSlotRegistry(state_dir)

    def _registered_branch_path(self, main_root: Path, branch: str) -> Path | None:
        out = _run_git(main_root, "worktree", "list", "--porcelain").stdout
        current_path: str | None = None
        target_ref = f"refs/heads/{branch}"
        for line in out.splitlines():
            if line.startswith("worktree "):
                current_path = line[len("worktree "):]
            elif line == f"branch {target_ref}" and current_path:
                return Path(current_path).resolve()
        return None

    def _ensure_info_exclude(self, worktree_root: Path) -> None:
        common = Path(_run_git(worktree_root, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip())
        exclude_file = common / "info" / "exclude"
        exclude_file.parent.mkdir(parents=True, exist_ok=True)
        existing = exclude_file.read_text(encoding="utf-8").splitlines() if exclude_file.exists() else []
        entry = f"/{IDENTITY_FILENAME}"
        if entry not in existing:
            with exclude_file.open("a", encoding="utf-8") as fh:
                fh.write(f"{entry}\n")

    def create_or_reuse(
        self,
        main_root: Path | str,
        name: str,
        issue: str | None = None,
        base_branch: str = "main",
        port_range: tuple[int, int] | None = None,
        setup_cmd: str = "",
        config_subset: dict[str, Any] | None = None,
        setup_runner: Callable[[dict[str, Any]], None] | None = None,
        force_setup: bool = False,
        port_probe: Callable[[int], bool] | None = None,
    ) -> dict[str, Any]:
        """Create a task-scoped persistent worktree or reuse an existing one cleanly."""
        main = Path(main_root).resolve()
        slug = slugify(name)
        repo = main.name
        branch = f"feat/{slug}"

        existing = self._registered_branch_path(main, branch)
        if existing is not None:
            real = existing
        else:
            real = self.managed_root / slug / repo
            if real.exists():
                raise WorktreeError(f"目标目录已存在但并非 {branch} 的 worktree：{real}")
            real.parent.mkdir(parents=True, exist_ok=True)
            has_local = _run_git(main, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode == 0
            if has_local:
                _run_git(main, "worktree", "add", "-q", str(real), branch)
            else:
                origin_base = f"refs/remotes/origin/{base_branch}"
                has_origin = _run_git(main, "show-ref", "--verify", "--quiet", origin_base, check=False).returncode == 0
                start_point = f"origin/{base_branch}" if has_origin else base_branch
                _run_git(main, "worktree", "add", "-q", "-b", branch, str(real), start_point)
            real = real.resolve()

        public = main.parent / f"{repo}-wt-{slug}"
        if public.is_symlink():
            if public.resolve() != real:
                raise WorktreeError(f"公共入口软链 {public} 指向其他目录，拒绝覆盖")
        elif public.exists():
            if public.resolve() != real:
                raise WorktreeError(f"公共入口位置 {public} 已被非同源实体占用")
        else:
            public.symlink_to(real)

        self._ensure_info_exclude(real)

        port: int | None = None
        if port_range is not None:
            port = self.registry.assign(real, slug, port_range, port_probe=port_probe)

        id_file = real / IDENTITY_FILENAME
        prev_card: dict[str, Any] = {}
        if id_file.is_file():
            try:
                prev_card = json.loads(id_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                prev_card = {}

        resolved_issue = issue
        if not resolved_issue and prev_card:
            if (
                prev_card.get("real_root") == str(real)
                and prev_card.get("slug") == slug
                and prev_card.get("branch") == branch
                and isinstance(prev_card.get("issue"), str)
                and ISSUE_RE.match(prev_card["issue"])
            ):
                resolved_issue = prev_card["issue"]

        fp = compute_setup_fingerprint(setup_cmd, port, config_subset, real)
        prev_fp = prev_card.get("setup_fingerprint", "")

        card: dict[str, Any] = {
            "slug": slug,
            "branch": branch,
            "base_branch": base_branch,
            "port": port,
            "real_root": str(real),
            "public_root": str(public),
            "main_root": str(main),
        }
        if resolved_issue:
            card["issue"] = resolved_issue
        id_file.write_text(json.dumps(card, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        setup_ran = False
        if setup_runner is not None and (force_setup or prev_fp != fp):
            setup_runner(dict(card))
            setup_ran = True

        card["setup_fingerprint"] = fp
        id_file.write_text(json.dumps(card, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {**card, "setup_ran": setup_ran}

    def teardown(
        self,
        worktree_path: Path | str,
        pr_state_fn: Callable[[str], dict[str, Any]],
        cancelled: bool = False,
        teardown_runner: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Safely remove a task worktree only when no uncommitted or unmerged/unpushed work can be lost."""
        wt = Path(worktree_path).resolve()
        if not wt.is_dir():
            raise WorktreeError(f"worktree 目录不存在：{wt}")
        if _is_main_checkout(wt):
            raise WorktreeError(f"拒绝拆除主 checkout：{wt}")

        branch = _run_git(wt, "branch", "--show-current").stdout.strip()
        if not branch:
            raise WorktreeError(f"目录处于 detached HEAD 状态，拒绝按猜测拆除：{wt}")

        main = _main_root_of(wt)
        id_file = wt / IDENTITY_FILENAME
        if id_file.is_file():
            card = json.loads(id_file.read_text(encoding="utf-8"))
            base = card.get("base_branch") or "main"
            slug = card.get("slug") or slugify(branch.removeprefix("feat/"))
            public = Path(card.get("public_root") or (main.parent / f"{main.name}-wt-{slug}"))
        else:
            raise WorktreeError(f"缺少工作目录身份证 {IDENTITY_FILENAME}，拒绝拆除非托管目录")

        status_lines = [
            line for line in _run_git(wt, "status", "--porcelain", "--untracked-files=all").stdout.splitlines()
            if not line.endswith(f" {IDENTITY_FILENAME}") and line.strip()
        ]
        if status_lines:
            raise WorktreeError(f"分支 {branch} 存在未提交改动，保留现场避免丢活")

        base_ref = (
            f"origin/{base}"
            if _run_git(main, "show-ref", "--verify", "--quiet", f"refs/remotes/origin/{base}", check=False).returncode == 0
            else base
        )
        ahead = int(_run_git(wt, "rev-list", "--count", f"{base_ref}..HEAD").stdout.strip() or "0")
        merged = False
        if ahead > 0:
            pr_info = pr_state_fn(branch)
            state = (pr_info or {}).get("state", "NONE")
            pr_head = (pr_info or {}).get("head_sha") or ""
            head_sha = _run_git(wt, "rev-parse", "HEAD").stdout.strip()

            if state == "MERGED":
                is_anc = bool(
                    pr_head and _run_git(wt, "merge-base", "--is-ancestor", "HEAD", pr_head, check=False).returncode == 0
                )
                if head_sha != pr_head and not is_anc:
                    raise WorktreeError(f"PR 已合并，但本地在合并之外又新增了提交，保留目录避免丢活")
                merged = True
            elif cancelled:
                remote_sha = _run_git(
                    main, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{branch}", check=False
                ).stdout.strip()
                pushed_remote = bool(
                    remote_sha and _run_git(wt, "merge-base", "--is-ancestor", "HEAD", remote_sha, check=False).returncode == 0
                )
                closed_match = state == "CLOSED" and head_sha == pr_head
                if not (pushed_remote or closed_match):
                    raise WorktreeError(f"任务已取消但 {branch} 有未推送到远端的提交，拒绝拆除")
            else:
                raise WorktreeError(f"分支 {branch} 还有 {ahead} 个未合并提交（PR 状态：{state}），保留目录避免丢活")

        if teardown_runner is not None:
            teardown_runner(dict(card))

        self.registry.release(wt)
        if public.is_symlink() and public.resolve() == wt:
            public.unlink()
        id_file.unlink(missing_ok=True)
        _run_git(main, "worktree", "remove", str(wt))
        _run_git(main, "branch", "-D", branch, check=False)

        slug_dir = wt.parent
        if slug_dir.name == slug:
            try:
                slug_dir.rmdir()
            except OSError:
                pass

        return {"removed": True, "branch": branch, "merged": merged}
