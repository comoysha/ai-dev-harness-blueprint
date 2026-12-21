"""Cross-harness thin hook adapter, pure-function guard engine, and idempotent installer.

Design principles:
- Single zero-dependency Python 3 stdlib guard engine shared across heterogeneous coding harnesses
  (e.g. `codex`-style and `agy`-style hook protocols).
- Thin protocol codecs isolate CLI/JSON envelope differences from business guard rules.
- Target-path-first repo & manifest resolution; unmanaged repos pass through cleanly.
- Strict Fail-Open on unexpected dispatcher errors so Build-time hooks never brick normal coding.
- Zero `__pycache__` side effects (`ast.parse` instead of `py_compile`).
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
import datetime as dt
import fnmatch
import json
import math
import os
from pathlib import Path
import re
import shlex
import subprocess
import time
from typing import Any, Callable


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NormalizedEvent:
    """Harness-agnostic tool event extracted by a thin protocol adapter."""

    event: str  # "PreToolUse" | "PostToolUse"
    tool_name: str
    target_paths: tuple[str, ...] = ()
    written_text: str = ""
    patch_text: str = ""
    command: str = ""
    cwd: str = ""
    raw_result: str = ""
    conversation_id: str = ""
    task_id: str = ""
    task_action: str = ""


@dataclass(frozen=True)
class GuardDecision:
    """Pure-function evaluation outcome before protocol encoding."""

    allow: bool
    reason: str = ""
    advisories: tuple[str, ...] = ()


@dataclass(frozen=True)
class HookResponse:
    """Wire-level hook process response (exit code + stdout + stderr)."""

    exit_code: int = 0
    stdout: str = ""
    stderr: str = ""


@dataclass(frozen=True)
class PatchFileChange:
    """Single file section parsed from an apply_patch payload."""

    path: str
    operation: str  # "update" | "add" | "delete" | "move"
    added_lines: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# apply_patch parser
# ---------------------------------------------------------------------------

_PATCH_HEADER_RE = re.compile(
    r"^\*\*\*\s+(Update File|Add File|Delete File|Move to):\s+(.+?)\s*$"
)


def parse_apply_patch(patch_text: str) -> list[PatchFileChange]:
    """Extract target file paths and `+` added lines from an apply_patch payload."""
    if not patch_text:
        return []

    changes: list[PatchFileChange] = []
    current_path: str | None = None
    current_op: str = "update"
    added: list[str] = []

    def _flush() -> None:
        nonlocal current_path, added
        if current_path is not None:
            changes.append(
                PatchFileChange(
                    path=current_path,
                    operation=current_op,
                    added_lines=tuple(added),
                )
            )
            current_path = None
            added = []

    for line in patch_text.splitlines():
        header = _PATCH_HEADER_RE.match(line)
        if header:
            action, raw_path = header.group(1), header.group(2).strip()
            if action == "Move to":
                _flush()
                changes.append(PatchFileChange(path=raw_path, operation="move"))
                continue
            _flush()
            current_path = raw_path
            current_op = action.split()[0].lower()
            continue

        if line.startswith("*** End Patch") or line.startswith("*** Begin Patch"):
            if line.startswith("*** End Patch"):
                _flush()
            continue

        if current_path is not None and line.startswith("+") and not line.startswith("+++"):
            added.append(line[1:])

    _flush()
    return changes


# ---------------------------------------------------------------------------
# Repo & manifest discovery (target-path first, cwd fallback)
# ---------------------------------------------------------------------------


def find_repo_root(start: Path) -> Path | None:
    """Walk upward from `start` to locate a Git repository root (`.git` dir or file)."""
    cur = start.resolve()
    if cur.is_file() or not cur.exists():
        cur = cur.parent
    for candidate in (cur, *cur.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def is_main_checkout(repo_root: Path) -> bool:
    """Return True when `.git` is a directory (main checkout) rather than a worktree link file."""
    git_entry = repo_root / ".git"
    return git_entry.is_dir()


def resolve_managed_repo(
    target_paths: tuple[str, ...],
    cwd: str = "",
    manifest_name: str = "project-manifest.json",
) -> tuple[Path | None, dict[str, Any] | None]:
    """Locate managed repo root and parsed manifest; target_paths take priority over cwd."""
    candidates: list[Path] = []
    base_cwd = Path(cwd).resolve() if cwd else Path.cwd().resolve()

    for raw in target_paths:
        p = Path(raw)
        if not p.is_absolute():
            p = base_cwd / p
        candidates.append(p)
    if cwd:
        candidates.append(base_cwd)

    seen_roots: set[Path] = set()
    for probe in candidates:
        root = find_repo_root(probe)
        if root is None or root in seen_roots:
            continue
        seen_roots.add(root)
        manifest_path = root / manifest_name
        if manifest_path.is_file():
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return root, data
    return None, None


# ---------------------------------------------------------------------------
# Pure-function PreToolUse guard rules
# ---------------------------------------------------------------------------

_ESCAPE_SECRET_RE = re.compile(r"#\s*HOOK_ALLOW_SECRET\s*:\s*\S+")
_ESCAPE_DANGEROUS_RE = re.compile(r"#\s*HOOK_ALLOW_DANGEROUS\s*:\s*\S+")
_ESCAPE_FULL_TESTS_RE = re.compile(r"#\s*FULL_TESTS\s*:\s*\S+")

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("AWS Access Key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("GitHub Token", re.compile(r"\b(?:ghp|gho|ghu|ghs)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("API Secret Token", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("Private Key Header", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    (
        "Hardcoded Credential Assignment",
        re.compile(
            r"""(?i)\b(?:api_key|secret_key|access_token|private_key|password)\s*[:=]\s*["']([^"'\s]{12,})["']"""
        ),
    ),
)

_DANGEROUS_COMMAND_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "高危根目录/家目录强制删除（rm -rf /|~|$HOME）",
        re.compile(
            r"""(?:^|[;&|]\s*)rm\s+(?:-[A-Za-z]*r[A-Za-z]*f[A-Za-z]*|-[A-Za-z]*f[A-Za-z]*r[A-Za-z]*)\s+(?:["']?(?:/|/\*|~|~/|\$HOME|\$\{HOME\})["']?)(?:\s|$|[;&|])"""
        ),
    ),
    (
        "向主分支强制推送（git push --force/-f main|master）",
        re.compile(
            r"""(?:^|[;&|]\s*)git\s+push\b[^\n;&|]*(?:--force(?:-with-lease)?|\s-f\b)[^\n;&|]*\b(?:main|master)\b"""
            r"""|(?:^|[;&|]\s*)git\s+push\b[^\n;&|]*\b(?:main|master)\b[^\n;&|]*(?:--force(?:-with-lease)?|\s-f\b)""",
        ),
    ),
    (
        "破坏性重置工作区（git reset --hard）",
        re.compile(r"""(?:^|[;&|]\s*)git\s+reset\b[^\n;&|]*--hard\b"""),
    ),
)

_WRITE_TOOLS = frozenset(
    {
        "write_file",
        "edit_file",
        "replace_file_content",
        "multi_replace_file_content",
        "apply_patch",
        "Write",
        "Edit",
    }
)

_SHELL_TOOLS = frozenset({"run_command", "shell", "bash", "Bash", "exec_command"})
_TASK_POLL_ACTIONS = frozenset({"status", "list"})
_DEFAULT_TASK_POLL_COOLDOWN_SECONDS = 60.0
_DEFAULT_TASK_POLL_TTL_SECONDS = 3600.0
_DEFAULT_TELEMETRY_RETENTION_DAYS = 30


def _atomic_write_json_file(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def evaluate_task_poll(
    event: NormalizedEvent,
    *,
    state_path: Path,
    cooldown_seconds: float = _DEFAULT_TASK_POLL_COOLDOWN_SECONDS,
    ttl_seconds: float = _DEFAULT_TASK_POLL_TTL_SECONDS,
    now: float | None = None,
) -> GuardDecision:
    """Rate-limit repeated background task status/list polling across all directories.

    - Keyed by `(conversation_id, task_id)`.
    - Control actions (`kill`, `send_input`, etc.) always pass through immediately.
    - Expired records are pruned atomically on each write.
    - I/O or JSON errors strictly Fail-Open so hooks never brick task control.
    """
    if event.tool_name != "manage_task":
        return GuardDecision(allow=True)
    action = event.task_action.strip().lower()
    if action not in _TASK_POLL_ACTIONS:
        return GuardDecision(allow=True)

    cur_ts = float(now if now is not None else time.time())
    conv = event.conversation_id.strip() or "__default__"
    task_key = event.task_id.strip() or "__list__"
    bucket_key = f"{conv}:{task_key}"
    max_age = max(float(ttl_seconds), float(cooldown_seconds) * 2.0)

    try:
        raw_state: dict[str, Any] = {}
        if state_path.is_file():
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw_state = loaded

        pruned: dict[str, float] = {}
        for k, v in raw_state.items():
            try:
                ts_val = float(v)
            except (TypeError, ValueError):
                continue
            if (cur_ts - ts_val) < max_age:
                pruned[str(k)] = ts_val

        last_ts = pruned.get(bucket_key)
        if last_ts is not None:
            elapsed = cur_ts - last_ts
            if 0 <= elapsed < cooldown_seconds:
                remaining = max(1, int(math.ceil(cooldown_seconds - elapsed)))
                return GuardDecision(
                    allow=False,
                    reason=(
                        f"后台任务轮询冷却中（剩余约 {remaining}s）："
                        "请立即结束当前回合等待 <SYSTEM_MESSAGE> 事件唤醒，"
                        "严禁绕路读任务日志或 sleep 空等。"
                    ),
                )

        pruned[bucket_key] = cur_ts
        _atomic_write_json_file(state_path, pruned)
        return GuardDecision(allow=True)
    except Exception:  # noqa: BLE001 — Fail-Open invariant
        return GuardDecision(allow=True)


def record_hook_telemetry(
    stats_path: Path,
    *,
    outcome: str,
    protocol: str,
    event: str,
    missing_tool: str | None = None,
    today: dt.date | None = None,
    retention_days: int = _DEFAULT_TELEMETRY_RETENTION_DAYS,
) -> bool:
    """Atomically update rolling N-day hook observability stats (`hooks-stats.json`).

    Strictly Fail-Open: returns False on unexpected read/write errors without raising.
    """
    norm_outcome = outcome if outcome in {"allow", "block", "skip_missing_tool"} else "allow"
    cur_date = today or dt.date.today()
    day_key = cur_date.isoformat()

    try:
        data: dict[str, Any] = {}
        if stats_path.is_file():
            loaded = json.loads(stats_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded

        # Prune date buckets older than retention_days
        cleaned: dict[str, Any] = {}
        for k, v in data.items():
            if not isinstance(v, dict):
                continue
            try:
                parsed = dt.date.fromisoformat(str(k))
            except ValueError:
                continue
            if (cur_date - parsed).days < max(1, retention_days):
                cleaned[str(k)] = v

        bucket = cleaned.setdefault(
            day_key,
            {
                "allow": 0,
                "block": 0,
                "skip_missing_tool": 0,
                "by_harness": {},
                "by_event": {},
                "missing_tools": {},
            },
        )
        bucket[norm_outcome] = int(bucket.get(norm_outcome, 0)) + 1

        by_harness = bucket.setdefault("by_harness", {})
        if isinstance(by_harness, dict):
            by_harness[protocol] = int(by_harness.get(protocol, 0)) + 1

        by_event = bucket.setdefault("by_event", {})
        if isinstance(by_event, dict):
            by_event[event] = int(by_event.get(event, 0)) + 1

        if missing_tool:
            missing_tools = bucket.setdefault("missing_tools", {})
            if isinstance(missing_tools, dict):
                missing_tools[missing_tool] = int(missing_tools.get(missing_tool, 0)) + 1

        _atomic_write_json_file(stats_path, cleaned)
        return True
    except Exception:  # noqa: BLE001 — Telemetry must never block normal coding
        return False


def _rel_posix(path_str: str, repo_root: Path, cwd: str) -> str:
    p = Path(path_str)
    if not p.is_absolute():
        base = Path(cwd).resolve() if cwd else repo_root
        p = (base / p).resolve()
    else:
        p = p.resolve()
    try:
        return p.relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return p.as_posix()


def check_protected_paths(
    target_paths: tuple[str, ...],
    repo_root: Path,
    hooks_cfg: dict[str, Any],
    cwd: str = "",
) -> GuardDecision:
    """Block writes to `.git/`, `.env` / `secrets.env`, manifest `protected_paths`, and main checkout."""
    if not target_paths:
        return GuardDecision(allow=True)

    if hooks_cfg.get("protect_main_checkout") and is_main_checkout(repo_root):
        return GuardDecision(
            allow=False,
            reason="受保护主仓库拦截：禁止在主 checkout 直接修改文件，请切换到任务持久化 Worktree",
        )

    extra_patterns = hooks_cfg.get("protected_paths") or []
    for raw in target_paths:
        rel = _rel_posix(raw, repo_root, cwd)
        parts = Path(rel).parts
        name = Path(rel).name

        if ".git" in parts:
            return GuardDecision(allow=False, reason=f"受保护路径拦截：禁止修改 Git 内部路径 `{rel}`")

        is_env_secret = (
            name == ".env"
            or (name.startswith(".env.") and name not in {".env.example", ".env.sample", ".env.template"})
            or name == "secrets.env"
            or name.endswith(".secrets.env")
        )
        if is_env_secret:
            return GuardDecision(allow=False, reason=f"受保护路径拦截：禁止写入环境/密钥文件 `{rel}`")

        for pattern in extra_patterns:
            pat = str(pattern).strip()
            if not pat:
                continue
            normalized_pat = pat.rstrip("/")
            if rel == normalized_pat or rel.startswith(normalized_pat + "/") or fnmatch.fnmatch(rel, pat):
                return GuardDecision(
                    allow=False,
                    reason=f"受保护路径拦截：`{rel}` 命中项目声明规则 `{pat}`",
                )

    return GuardDecision(allow=True)


def check_secret_writes(written_text: str, patch_text: str = "") -> GuardDecision:
    """Scan only written content and apply_patch `+` added lines for secrets."""
    chunks: list[str] = []
    if written_text:
        chunks.append(written_text)
    if patch_text:
        for change in parse_apply_patch(patch_text):
            if change.added_lines:
                chunks.append("\n".join(change.added_lines))

    if not chunks:
        return GuardDecision(allow=True)

    combined = "\n".join(chunks)
    if _ESCAPE_SECRET_RE.search(combined):
        return GuardDecision(allow=True)

    for label, pattern in _SECRET_PATTERNS:
        if pattern.search(combined):
            return GuardDecision(
                allow=False,
                reason=(
                    f"密钥写入拦截：检测到疑似 {label}。"
                    "若确认为脱敏测试样例，请在写入内容中添加 `# HOOK_ALLOW_SECRET: <理由>` 逃生阀"
                ),
            )
    return GuardDecision(allow=True)


def check_dangerous_command(command: str) -> GuardDecision:
    """Block destructive shell commands unless explicit escape hatch is provided."""
    if not command:
        return GuardDecision(allow=True)
    if _ESCAPE_DANGEROUS_RE.search(command):
        return GuardDecision(allow=True)

    for label, pattern in _DANGEROUS_COMMAND_PATTERNS:
        if pattern.search(command):
            return GuardDecision(
                allow=False,
                reason=(
                    f"高危命令拦截：{label}。"
                    "若确有人工授权需要执行，请在命令末尾附加 `# HOOK_ALLOW_DANGEROUS: <理由>`"
                ),
            )
    return GuardDecision(allow=True)


def check_full_test_guard(command: str, manifest: dict[str, Any]) -> GuardDecision:
    """Intercept unprompted full-suite test runs during Build phase."""
    if not command:
        return GuardDecision(allow=True)
    if _ESCAPE_FULL_TESTS_RE.search(command):
        return GuardDecision(allow=True)

    guard_cfg = (manifest.get("tests") or {}).get("guard") or {}
    allow_tokens = [str(a) for a in (guard_cfg.get("allow") or []) if str(a).strip()]
    for allowed in allow_tokens:
        if allowed in command:
            return GuardDecision(allow=True)

    runners = [str(r) for r in (guard_cfg.get("runners") or ["pytest", "pnpm vitest"])]
    suite_targets = set(str(s) for s in (guard_cfg.get("suite") or ["tests", "."]))

    # Strip trailing shell comments before tokenizing
    cmd_body = command.split("#", 1)[0].strip()
    if not cmd_body:
        return GuardDecision(allow=True)

    # Split chained commands (&&, ;, ||) and inspect each segment
    segments = re.split(r"\s*(?:&&|\|\||;)\s*", cmd_body)
    for seg in segments:
        seg = seg.strip()
        if not seg:
            continue
        for runner in runners:
            if not (seg == runner or seg.startswith(runner + " ")):
                continue
            rest = seg[len(runner) :].strip()
            try:
                tokens = shlex.split(rest)
            except ValueError:
                tokens = rest.split()
            positional = [t for t in tokens if not t.startswith("-")]
            if not positional or all(t.rstrip("/") in suite_targets for t in positional):
                return GuardDecision(
                    allow=False,
                    reason=(
                        "全量测试拦截：Build 阶段请只运行变更相关测试以节省反馈时间；"
                        "全量检查统一由合并闸 `gate prepare` 执行。"
                        "如确需手动跑全量，请附加 `# FULL_TESTS: <理由>`"
                    ),
                )

    return GuardDecision(allow=True)


def evaluate_pre_tool_use(
    event: NormalizedEvent,
    repo_root: Path,
    manifest: dict[str, Any],
) -> GuardDecision:
    """Pure-function PreToolUse guard pipeline."""
    hooks_cfg = manifest.get("hooks") or {}

    if event.tool_name in _WRITE_TOOLS or event.target_paths or event.patch_text:
        paths = list(event.target_paths)
        if event.patch_text:
            for change in parse_apply_patch(event.patch_text):
                if change.path not in paths:
                    paths.append(change.path)

        res = check_protected_paths(tuple(paths), repo_root, hooks_cfg, cwd=event.cwd)
        if not res.allow:
            return res

        res = check_secret_writes(event.written_text, event.patch_text)
        if not res.allow:
            return res

    if event.tool_name in _SHELL_TOOLS or event.command:
        res = check_dangerous_command(event.command)
        if not res.allow:
            return res
        res = check_full_test_guard(event.command, manifest)
        if not res.allow:
            return res

    return GuardDecision(allow=True)


# ---------------------------------------------------------------------------
# Pure-function PostToolUse fast-check engine
# ---------------------------------------------------------------------------

_CONFLICT_MARKER_RE = re.compile(r"^(?:<{7}(?:\s|$)|={7}$|>{7}(?:\s|$))", re.MULTILINE)
_MAX_CONFLICT_SCAN_BYTES = 256 * 1024
_DEFAULT_POST_EDIT_TIMEOUT = 5
_MAX_POST_EDIT_TIMEOUT = 15

CommandRunner = Callable[[list[str], Path, float], tuple[int, str, str]]


def _default_subprocess_runner(cmd: list[str], cwd: Path, timeout: float) -> tuple[int, str, str]:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _check_single_file_builtin(file_path: Path) -> list[str]:
    """Run zero-dependency built-in checks (.py ast.parse, .json json.loads, conflict markers)."""
    issues: list[str] = []
    if not file_path.is_file():
        return issues

    try:
        raw_bytes = file_path.read_bytes()
    except OSError:
        return issues

    # Skip obvious binary files
    if b"\x00" in raw_bytes[:4096]:
        return issues

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return issues

    suffix = file_path.suffix.lower()
    if suffix == ".py":
        try:
            ast.parse(text, filename=str(file_path))
        except SyntaxError as exc:
            issues.append(f"Python 语法错误 ({file_path.name}:{exc.lineno}): {exc.msg}")
    elif suffix == ".json":
        try:
            json.loads(text)
        except json.JSONDecodeError as exc:
            issues.append(f"JSON 语法错误 ({file_path.name}:{exc.lineno}:{exc.colno}): {exc.msg}")

    if len(raw_bytes) <= _MAX_CONFLICT_SCAN_BYTES and _CONFLICT_MARKER_RE.search(text):
        issues.append(f"检测到未解决的 Git 合并冲突标记 ({file_path.name})")

    return issues


def _run_declared_post_edit(
    file_path: Path,
    repo_root: Path,
    hooks_cfg: dict[str, Any],
    runner: CommandRunner,
    missing_tools_sink: list[str] | None = None,
) -> list[str]:
    """Execute manifest-declared `hooks.post_edit` single-file fast checks with bounded timeout."""
    rules = hooks_cfg.get("post_edit") or []
    if not rules:
        return []

    raw_timeout = hooks_cfg.get("post_edit_timeout", _DEFAULT_POST_EDIT_TIMEOUT)
    try:
        timeout = float(raw_timeout)
    except (TypeError, ValueError):
        timeout = float(_DEFAULT_POST_EDIT_TIMEOUT)
    timeout = min(max(timeout, 1.0), float(_MAX_POST_EDIT_TIMEOUT))

    try:
        rel = file_path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        rel = file_path.as_posix()

    issues: list[str] = []
    for entry in rules:
        if not isinstance(entry, dict):
            continue
        pattern = str(entry.get("match") or "*")
        if not (fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(file_path.name, pattern)):
            continue
        raw_cmd = entry.get("command")
        if isinstance(raw_cmd, str):
            cmd = [part.replace("{file}", rel) for part in shlex.split(raw_cmd)]
        elif isinstance(raw_cmd, list):
            cmd = [str(part).replace("{file}", rel) for part in raw_cmd]
        else:
            continue
        if not cmd:
            continue

        try:
            rc, out, err = runner(cmd, repo_root, timeout)
        except FileNotFoundError:
            # Tool missing on host -> silently skip (Fail-Open) and optionally record telemetry
            if missing_tools_sink is not None:
                missing_tools_sink.append(cmd[0])
            continue
        except subprocess.TimeoutExpired:
            issues.append(f"post_edit 快检超时（>{int(timeout)}s）: {' '.join(cmd)}")
            continue

        if rc != 0:
            detail = (err or out).strip().splitlines()[:3]
            snippet = " | ".join(detail) if detail else f"exit={rc}"
            issues.append(f"post_edit 快检失败 ({file_path.name}): {snippet}")

    return issues


def evaluate_post_tool_use(
    event: NormalizedEvent,
    repo_root: Path,
    manifest: dict[str, Any],
    runner: CommandRunner = _default_subprocess_runner,
    missing_tools_sink: list[str] | None = None,
) -> GuardDecision:
    """Run PostToolUse built-in syntax/conflict checks and manifest `hooks.post_edit`."""
    hooks_cfg = manifest.get("hooks") or {}
    paths = list(event.target_paths)
    if event.patch_text:
        for change in parse_apply_patch(event.patch_text):
            if change.operation != "delete" and change.path not in paths:
                paths.append(change.path)

    base = Path(event.cwd).resolve() if event.cwd else repo_root.resolve()
    advisories: list[str] = []
    for raw in paths:
        p = Path(raw)
        if not p.is_absolute():
            p = (base / p).resolve()
        advisories.extend(_check_single_file_builtin(p))
        if p.is_file():
            advisories.extend(
                _run_declared_post_edit(p, repo_root, hooks_cfg, runner, missing_tools_sink=missing_tools_sink)
            )

    if advisories:
        return GuardDecision(allow=False, reason="\n".join(advisories), advisories=tuple(advisories))
    return GuardDecision(allow=True)


# ---------------------------------------------------------------------------
# Thin protocol adapters (codex-style & agy-style)
# ---------------------------------------------------------------------------


def decode_event(protocol: str, event: str, payload: dict[str, Any], cwd: str = "") -> NormalizedEvent:
    """Decode a harness-specific JSON payload into a NormalizedEvent."""
    if protocol not in {"codex", "agy"}:
        raise ValueError(f"Unsupported hook protocol: {protocol!r}")

    tool_name = str(payload.get("tool_name") or payload.get("tool") or "")
    tool_input = payload.get("tool_input") or payload.get("input") or {}
    if not isinstance(tool_input, dict):
        tool_input = {}

    eff_cwd = str(payload.get("cwd") or cwd or "")
    target_paths: list[str] = []
    for key in ("file_path", "path", "Path", "TargetFile"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            target_paths.append(val.strip())

    written_parts: list[str] = []
    for key in ("content", "Content", "new_string", "Replacement", "ReplacementContent"):
        val = tool_input.get(key)
        if isinstance(val, str) and val:
            written_parts.append(val)
    edits = tool_input.get("Edits") or tool_input.get("edits")
    if isinstance(edits, list):
        for item in edits:
            if isinstance(item, dict):
                rep = item.get("Replacement") or item.get("new_string")
                if isinstance(rep, str) and rep:
                    written_parts.append(rep)

    patch_text = str(tool_input.get("patch") or tool_input.get("input") or "")
    if tool_name != "apply_patch" and "*** Begin Patch" not in patch_text:
        patch_text = ""

    command = str(tool_input.get("command") or tool_input.get("CommandLine") or "")
    raw_result = str(payload.get("tool_result") or payload.get("result") or "")
    conversation_id = str(payload.get("conversation_id") or payload.get("session_id") or "")
    task_id = str(tool_input.get("TaskId") or tool_input.get("task_id") or "")
    task_action = str(tool_input.get("Action") or tool_input.get("action") or "")

    return NormalizedEvent(
        event=event,
        tool_name=tool_name,
        target_paths=tuple(target_paths),
        written_text="\n".join(written_parts),
        patch_text=patch_text,
        command=command,
        cwd=eff_cwd,
        raw_result=raw_result,
        conversation_id=conversation_id,
        task_id=task_id,
        task_action=task_action,
    )


def encode_response(protocol: str, event: str, decision: GuardDecision) -> HookResponse:
    """Encode a GuardDecision into the exact wire format required by `protocol`."""
    if protocol == "codex":
        if event == "PreToolUse":
            if decision.allow:
                return HookResponse(exit_code=0, stdout="", stderr="")
            return HookResponse(exit_code=2, stdout="", stderr=decision.reason)
        if event == "PostToolUse":
            if decision.allow:
                return HookResponse(exit_code=0, stdout="", stderr="")
            body = {
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUse",
                    "additionalContext": decision.reason,
                }
            }
            return HookResponse(exit_code=0, stdout=json.dumps(body, ensure_ascii=False), stderr="")
        raise ValueError(f"Unsupported event: {event!r}")

    if protocol == "agy":
        if event == "PreToolUse":
            if decision.allow:
                # AGY PreToolUse allow MUST be empty stdout (NOT {"decision": "allow"})
                return HookResponse(exit_code=0, stdout="", stderr="")
            body = {"decision": "deny", "reason": decision.reason}
            return HookResponse(exit_code=0, stdout=json.dumps(body, ensure_ascii=False), stderr="")
        if event == "PostToolUse":
            if decision.allow:
                return HookResponse(exit_code=0, stdout="{}", stderr="")
            body = {"overwriteResult": f"[Hook Fast-Check]\n{decision.reason}"}
            return HookResponse(exit_code=0, stdout=json.dumps(body, ensure_ascii=False), stderr="")
        raise ValueError(f"Unsupported event: {event!r}")

    raise ValueError(f"Unsupported hook protocol: {protocol!r}")


# ---------------------------------------------------------------------------
# Unified Fail-Open dispatcher
# ---------------------------------------------------------------------------


def dispatch_hook(
    protocol: str,
    event: str,
    payload: dict[str, Any],
    cwd: str = "",
    manifest_name: str = "project-manifest.json",
    runner: CommandRunner = _default_subprocess_runner,
    pre_evaluator: Callable[[NormalizedEvent, Path, dict[str, Any]], GuardDecision] = evaluate_pre_tool_use,
    post_evaluator: Callable[
        [NormalizedEvent, Path, dict[str, Any], CommandRunner], GuardDecision
    ] = evaluate_post_tool_use,
    *,
    task_poll_state_path: Path | None = None,
    task_poll_cooldown_seconds: float = _DEFAULT_TASK_POLL_COOLDOWN_SECONDS,
    stats_path: Path | None = None,
    now: float | None = None,
    today: dt.date | None = None,
) -> HookResponse:
    """Route a hook event to the pure guard engine; strictly Fail-Open on unexpected errors.

    Task-poll 60s cooldown runs BEFORE `resolve_managed_repo` so non-Git ephemeral
    runner directories are equally protected against polling storms.
    """
    try:
        norm = decode_event(protocol, event, payload, cwd=cwd)

        # Pre-repo check: anti-polling cooldown covers non-Git temporary runner directories
        if event == "PreToolUse" and task_poll_state_path is not None:
            poll_decision = evaluate_task_poll(
                norm,
                state_path=task_poll_state_path,
                cooldown_seconds=task_poll_cooldown_seconds,
                now=now,
            )
            if not poll_decision.allow:
                if stats_path is not None:
                    record_hook_telemetry(
                        stats_path,
                        outcome="block",
                        protocol=protocol,
                        event=event,
                        today=today,
                    )
                return encode_response(protocol, event, poll_decision)

        paths_for_lookup = list(norm.target_paths)
        if norm.patch_text:
            for change in parse_apply_patch(norm.patch_text):
                if change.path not in paths_for_lookup:
                    paths_for_lookup.append(change.path)

        repo_root, manifest = resolve_managed_repo(
            tuple(paths_for_lookup),
            cwd=norm.cwd,
            manifest_name=manifest_name,
        )
        if repo_root is None or manifest is None:
            if stats_path is not None:
                record_hook_telemetry(
                    stats_path,
                    outcome="allow",
                    protocol=protocol,
                    event=event,
                    today=today,
                )
            return encode_response(protocol, event, GuardDecision(allow=True))

        missing_tools: list[str] = []
        if event == "PreToolUse":
            decision = pre_evaluator(norm, repo_root, manifest)
        elif event == "PostToolUse":
            if post_evaluator is evaluate_post_tool_use:
                decision = evaluate_post_tool_use(
                    norm,
                    repo_root,
                    manifest,
                    runner,
                    missing_tools_sink=missing_tools,
                )
            else:
                decision = post_evaluator(norm, repo_root, manifest, runner)
        else:
            decision = GuardDecision(allow=True)

        if stats_path is not None:
            if missing_tools:
                for tool_name in missing_tools:
                    record_hook_telemetry(
                        stats_path,
                        outcome="skip_missing_tool",
                        protocol=protocol,
                        event=event,
                        missing_tool=tool_name,
                        today=today,
                    )
            else:
                record_hook_telemetry(
                    stats_path,
                    outcome="allow" if decision.allow else "block",
                    protocol=protocol,
                    event=event,
                    today=today,
                )
        return encode_response(protocol, event, decision)
    except Exception:  # noqa: BLE001 — Build-time hook dispatcher is strictly Fail-Open
        if protocol in {"codex", "agy"} and event in {"PreToolUse", "PostToolUse"}:
            return encode_response(protocol, event, GuardDecision(allow=True))
        return HookResponse(exit_code=0, stdout="", stderr="")


# ---------------------------------------------------------------------------
# Idempotent namespaced installer for dual global hook configs
# ---------------------------------------------------------------------------


class HookInstaller:
    """Atomically install/uninstall namespaced hooks while preserving existing host entries."""

    NAMESPACE_KEY = "_harness_namespace"

    def __init__(self, namespace: str = "ai-dev-harness", adapter_command: str = "hook-adapter") -> None:
        self.namespace = namespace
        self.adapter_command = adapter_command

    @staticmethod
    def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)

    @staticmethod
    def _load_json(path: Path) -> dict[str, Any]:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"Hook config root must be a JSON object: {path}")
        return data

    def _build_entries(self, protocol: str) -> dict[str, list[dict[str, Any]]]:
        return {
            "PreToolUse": [
                {
                    self.NAMESPACE_KEY: self.namespace,
                    "command": f"{self.adapter_command} --protocol {protocol} --event PreToolUse",
                }
            ],
            "PostToolUse": [
                {
                    self.NAMESPACE_KEY: self.namespace,
                    "command": f"{self.adapter_command} --protocol {protocol} --event PostToolUse",
                }
            ],
        }

    def install(self, config_path: Path, protocol: str) -> dict[str, Any]:
        """Idempotently install namespaced hook entries into `config_path`."""
        data = self._load_json(config_path)
        hooks = data.setdefault("hooks", {})
        if not isinstance(hooks, dict):
            raise ValueError("`hooks` field must be a JSON object")

        desired = self._build_entries(protocol)
        for event_name, new_entries in desired.items():
            existing = hooks.get(event_name)
            if not isinstance(existing, list):
                existing = []
            preserved = [
                item
                for item in existing
                if not (isinstance(item, dict) and item.get(self.NAMESPACE_KEY) == self.namespace)
            ]
            hooks[event_name] = preserved + new_entries

        self._atomic_write_json(config_path, data)
        return data

    def uninstall(self, config_path: Path) -> dict[str, Any]:
        """Remove only entries belonging to `self.namespace`, preserving all host entries."""
        if not config_path.is_file():
            return {}
        data = self._load_json(config_path)
        hooks = data.get("hooks")
        if isinstance(hooks, dict):
            for event_name, existing in list(hooks.items()):
                if not isinstance(existing, list):
                    continue
                hooks[event_name] = [
                    item
                    for item in existing
                    if not (isinstance(item, dict) and item.get(self.NAMESPACE_KEY) == self.namespace)
                ]
        self._atomic_write_json(config_path, data)
        return data

    def status(self, config_path: Path) -> dict[str, Any]:
        """Report installation state and counts of namespaced vs foreign hook entries."""
        if not config_path.is_file():
            return {"installed": False, "owned_count": 0, "foreign_count": 0, "events": []}
        data = self._load_json(config_path)
        hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
        owned_events: list[str] = []
        owned_count = 0
        foreign_count = 0
        for event_name, entries in hooks.items():
            if not isinstance(entries, list):
                continue
            for item in entries:
                if isinstance(item, dict) and item.get(self.NAMESPACE_KEY) == self.namespace:
                    owned_count += 1
                    if event_name not in owned_events:
                        owned_events.append(event_name)
                else:
                    foreign_count += 1
        return {
            "installed": owned_count > 0,
            "owned_count": owned_count,
            "foreign_count": foreign_count,
            "events": sorted(owned_events),
        }
