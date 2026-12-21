"""N-node heterogeneous priority build pool with dual-layer backpressure (Python 3 stdlib).

Covers:
- Mixed `local` direct execution and `ssh` remote build nodes in deterministic `pool` priority order.
- `schedule_mode`: `"auto"` overflows to the next healthy capable node; locked single-node mode
  fails closed when the pinned node is offline, lacks required capability, or lacks headroom.
- Dual-layer resource backpressure:
  1. Real-time headroom probe (`probe_headroom`, e.g. free memory MB).
  2. 15-minute `ResourceBlocked` cooldown window (default 900s) before retrying a constrained node.
- Toolchain-fingerprinted shared incremental cache key `(repo_id, recipe_name, toolchain_sha256)`
  and single clean retry state machine after a dirty-cache build failure.
- Streaming log redactor built from an approved private input allowlist and single-line redacted
  `BuildError` summary formatting.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import time
from typing import Callable


DEFAULT_COOLDOWN_SECONDS = 900.0  # 15 minutes


class BuildError(RuntimeError):
    """Fail-Closed build failure carrying a single-line redacted summary."""


class ResourceBlocked(BuildError):
    """Raised when a node cannot safely accept a heavy build due to resource pressure."""


@dataclass(frozen=True)
class BuildNode:
    node_id: str
    transport: str  # "local" | "ssh"
    capabilities: frozenset[str] = field(default_factory=frozenset)
    min_free_mb: int = 2048
    ssh_target: str = ""
    enabled: bool = True

    def build_command(self, cmd: list[str]) -> list[str]:
        if self.transport == "local":
            return list(cmd)
        if self.transport == "ssh":
            if not self.ssh_target:
                raise BuildError(f"SSH 节点 {self.node_id} 缺少 ssh_target")
            return ["ssh", "-o", "BatchMode=yes", self.ssh_target, *cmd]
        raise BuildError(f"不支持的节点传输方式：{self.transport!r}")


@dataclass(frozen=True)
class NodeProbe:
    online: bool
    free_mb: int
    reason: str = ""


@dataclass(frozen=True)
class BuildOutcome:
    node_id: str
    cache_key: str
    clean_retry_used: bool
    redacted_logs: str


def compute_cache_key(repo_id: str, recipe_name: str, toolchain_sha256: str) -> str:
    """Compute a deterministic bucketed shared cache key for incremental builds."""
    payload = json.dumps(
        {
            "repo_id": repo_id.strip(),
            "recipe_name": recipe_name.strip(),
            "toolchain_sha256": toolchain_sha256.strip().lower(),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


class StreamLogRedactor:
    """Redact approved private build inputs from streaming chunks without leaking split secrets."""

    def __init__(self, approved_inputs: dict[str, str], *, placeholder: str = "[REDACTED]") -> None:
        self.placeholder = placeholder
        # Sort longest-first so compound secrets are replaced before shorter substrings
        self._secrets: tuple[str, ...] = tuple(
            sorted({val for val in approved_inputs.values() if isinstance(val, str) and len(val) >= 4}, key=len, reverse=True)
        )
        self._carry = ""
        self._max_len = max((len(s) for s in self._secrets), default=0)

    def _scrub(self, text: str) -> str:
        out = text
        for secret in self._secrets:
            if secret in out:
                out = out.replace(secret, self.placeholder)
        return out

    def feed(self, chunk: str) -> str:
        """Process one streaming chunk, holding back a tiny tail to catch split secrets."""
        if not self._secrets or not chunk:
            return chunk
        buf = self._carry + chunk
        buf = self._scrub(buf)
        tail_len = self._max_len - 1
        if tail_len <= 0 or len(buf) <= tail_len:
            self._carry = buf
            return ""
        emit, self._carry = buf[:-tail_len], buf[-tail_len:]
        return emit

    def flush(self) -> str:
        """Flush any buffered tail at end of stream."""
        rem = self._scrub(self._carry)
        self._carry = ""
        return rem


def format_build_error(message: str, approved_inputs: dict[str, str], *, max_len: int = 220) -> str:
    """Produce a single-line redacted error summary safe for logs and issue comments."""
    redactor = StreamLogRedactor(approved_inputs)
    cleaned = redactor.feed(message) + redactor.flush()
    single_line = " ".join(cleaned.split())
    if len(single_line) > max_len:
        return single_line[: max(0, max_len - 3)] + "..."
    return single_line


class BuildPoolScheduler:
    """Priority FIFO scheduler with dual-layer headroom + cooldown backpressure."""

    def __init__(
        self,
        nodes: list[BuildNode],
        *,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
        state_path: Path | None = None,
    ) -> None:
        self.nodes = list(nodes)
        self.cooldown_seconds = float(cooldown_seconds)
        self.state_path = state_path
        self._cooldowns: dict[str, float] = {}
        self._load_state()

    def _load_state(self) -> None:
        if self.state_path is None or not self.state_path.is_file():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._cooldowns = {str(k): float(v) for k, v in data.items()}
        except (OSError, ValueError, TypeError):
            self._cooldowns = {}

    def _save_state(self) -> None:
        if self.state_path is None:
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._cooldowns, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.state_path)

    def mark_resource_blocked(self, node_id: str, *, now: float | None = None) -> None:
        """Record a ResourceBlocked cooldown timestamp for `node_id`."""
        ts = float(now if now is not None else time.time())
        self._cooldowns[node_id] = ts + self.cooldown_seconds
        self._save_state()

    def is_in_cooldown(self, node_id: str, *, now: float | None = None) -> bool:
        ts = float(now if now is not None else time.time())
        until = self._cooldowns.get(node_id)
        if until is None:
            return False
        if ts >= until:
            self._cooldowns.pop(node_id, None)
            self._save_state()
            return False
        return True

    def select_node(
        self,
        required_capability: str,
        *,
        schedule_mode: str = "auto",
        locked_node_id: str | None = None,
        probe_headroom: Callable[[BuildNode], NodeProbe],
        now: float | None = None,
    ) -> BuildNode:
        """Select the highest-priority healthy capable node or fail closed."""
        cur_ts = float(now if now is not None else time.time())

        if schedule_mode not in {"auto", "locked"}:
            raise BuildError(f"不支持的调度模式：{schedule_mode!r}")

        if schedule_mode == "locked":
            if not locked_node_id:
                raise BuildError("锁定单机模式必须指定 locked_node_id")
            node = next((n for n in self.nodes if n.node_id == locked_node_id), None)
            if node is None or not node.enabled:
                raise BuildError(f"锁定节点 {locked_node_id} 不存在或已禁用")
            if required_capability not in node.capabilities:
                raise BuildError(f"锁定节点 {node.node_id} 缺少所需能力：{required_capability}")
            if self.is_in_cooldown(node.node_id, now=cur_ts):
                raise ResourceBlocked(f"锁定节点 {node.node_id} 处于资源冷却期")
            probe = probe_headroom(node)
            if not probe.online:
                raise BuildError(f"锁定节点 {node.node_id} 离线：{probe.reason}")
            if probe.free_mb < node.min_free_mb:
                self.mark_resource_blocked(node.node_id, now=cur_ts)
                raise ResourceBlocked(
                    f"锁定节点 {node.node_id} 实时内存不足（{probe.free_mb}MB < {node.min_free_mb}MB）"
                )
            return node

        # `auto` priority overflow across pool order
        reasons: list[str] = []
        for node in self.nodes:
            if not node.enabled:
                reasons.append(f"{node.node_id}:disabled")
                continue
            if required_capability not in node.capabilities:
                reasons.append(f"{node.node_id}:missing-{required_capability}")
                continue
            if self.is_in_cooldown(node.node_id, now=cur_ts):
                reasons.append(f"{node.node_id}:cooldown")
                continue
            probe = probe_headroom(node)
            if not probe.online:
                reasons.append(f"{node.node_id}:offline")
                continue
            if probe.free_mb < node.min_free_mb:
                self.mark_resource_blocked(node.node_id, now=cur_ts)
                reasons.append(f"{node.node_id}:low-mem({probe.free_mb}MB)")
                continue
            return node

        raise ResourceBlocked(f"构建池无可用节点（能力={required_capability}；原因={', '.join(reasons)}）")

    def execute_with_cache_retry(
        self,
        *,
        node: BuildNode,
        repo_id: str,
        recipe_name: str,
        toolchain_sha256: str,
        approved_inputs: dict[str, str],
        runner: Callable[[BuildNode, str, bool], tuple[int, list[str], bool]],
        invalidate_cache: Callable[[str], None],
    ) -> BuildOutcome:
        """Run a build with shared cache key and at most one clean retry on dirty-cache failure.

        `runner(node, cache_key, is_clean)` returns `(exit_code, log_chunks, is_dirty_cache_error)`.
        """
        cache_key = compute_cache_key(repo_id, recipe_name, toolchain_sha256)
        redactor = StreamLogRedactor(approved_inputs)
        emitted: list[str] = []

        def _collect(chunks: list[str]) -> None:
            for chunk in chunks:
                part = redactor.feed(chunk)
                if part:
                    emitted.append(part)

        rc, chunks, dirty_cache_err = runner(node, cache_key, False)
        _collect(chunks)
        if rc == 0:
            tail = redactor.flush()
            if tail:
                emitted.append(tail)
            return BuildOutcome(
                node_id=node.node_id,
                cache_key=cache_key,
                clean_retry_used=False,
                redacted_logs="".join(emitted),
            )

        if not dirty_cache_err:
            tail = redactor.flush()
            if tail:
                emitted.append(tail)
            summary = format_build_error("".join(emitted) or f"exit={rc}", approved_inputs)
            raise BuildError(f"构建失败（{node.node_id}）：{summary}")

        # Single clean retry after invalidating the poisoned cache bucket
        invalidate_cache(cache_key)
        rc2, chunks2, _ = runner(node, cache_key, True)
        _collect(chunks2)
        tail = redactor.flush()
        if tail:
            emitted.append(tail)
        if rc2 == 0:
            return BuildOutcome(
                node_id=node.node_id,
                cache_key=cache_key,
                clean_retry_used=True,
                redacted_logs="".join(emitted),
            )

        summary = format_build_error("".join(emitted) or f"exit={rc2}", approved_inputs)
        raise BuildError(f"干净重试后仍构建失败（{node.node_id}）：{summary}")
