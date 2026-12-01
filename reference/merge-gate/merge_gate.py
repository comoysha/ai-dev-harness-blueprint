"""Separation-of-powers merge gate (prepare / independent review / human confirm)."""

from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import time
from typing import Any, Callable


FIXES_RE = re.compile(
    r"^[ \t>*-]*(?:fix(?:es|ed)?|close[sd]?|resolve[sd]?)[ \t]*:?[ \t]+([A-Za-z][A-Za-z0-9]*-[0-9]+)\b",
    re.IGNORECASE | re.MULTILINE,
)
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)


class GateBlocked(RuntimeError):
    """Fail-Closed exception blocking prepare, transition, or merge."""

    def __init__(self, message: str, fixable: bool = False) -> None:
        super().__init__(message)
        self.fixable = fixable


def parse_fixes_issue(pr_body: str) -> str | None:
    """Parse line-start `Fixes <ISSUE>` binding; ignore mid-sentence references."""
    match = FIXES_RE.search(pr_body or "")
    return match.group(1).upper() if match else None


def is_exact_confirm_phrase(body: str, phrase: str = "我测过了") -> bool:
    """Strip invisible HTML comments and verify exact equality to the confirmation phrase."""
    cleaned = HTML_COMMENT_RE.sub("", body or "").strip()
    return cleaned == phrase


@dataclass(frozen=True)
class ConfirmProof:
    """Structured evidence proving who confirmed acceptance and when."""

    kind: str  # "tracker_status" | "pr_comment" | "terminal_tty"
    confirmed_at: dt.datetime
    status: str = ""
    actor_type: str = ""
    actor_id: str = ""
    author_login: str = ""
    comment_body: str = ""
    is_tty: bool = False
    terminal_input: str = ""


class PendingStore:
    """File-backed state store with PID-aware task locks and atomic JSON updates."""

    def __init__(self, state_dir: Path | str) -> None:
        self.state_dir = Path(state_dir)
        self.pending_dir = self.state_dir / "pending"
        self.done_dir = self.state_dir / "done"
        self.locks_dir = self.state_dir / "locks"

    def _pending_path(self, issue: str) -> Path:
        return self.pending_dir / f"{issue}.json"

    def load_pending(self, issue: str) -> dict[str, Any] | None:
        path = self._pending_path(issue)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def save_pending(self, record: dict[str, Any]) -> None:
        self.pending_dir.mkdir(parents=True, exist_ok=True)
        path = self._pending_path(record["issue"])
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)

    def archive_done(self, record: dict[str, Any], outcome: str) -> Path:
        self.done_dir.mkdir(parents=True, exist_ok=True)
        archived = {**record, "outcome": outcome, "closed_at": time.strftime("%Y-%m-%d %H:%M:%S")}
        dest = self.done_dir / f"{record['issue']}-{int(time.time())}.json"
        dest.write_text(json.dumps(archived, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self._pending_path(record["issue"]).unlink(missing_ok=True)
        return dest

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def acquire_lock(self, issue: str) -> bool:
        """Acquire a per-issue lock directory, reclaiming stale locks from dead PIDs."""
        self.locks_dir.mkdir(parents=True, exist_ok=True)
        lock_dir = self.locks_dir / issue
        for attempt in range(2):
            try:
                lock_dir.mkdir()
                (lock_dir / "pid").write_text(str(os.getpid()), encoding="utf-8")
                return True
            except FileExistsError:
                try:
                    holder = int((lock_dir / "pid").read_text(encoding="utf-8").strip())
                except (OSError, ValueError):
                    holder = -1
                if holder > 0 and self._pid_alive(holder):
                    return False
                if attempt == 1:
                    return False
                shutil.rmtree(lock_dir, ignore_errors=True)
        return False

    def release_lock(self, issue: str) -> None:
        lock_dir = self.locks_dir / issue
        try:
            holder = int((lock_dir / "pid").read_text(encoding="utf-8").strip())
            if holder == os.getpid():
                shutil.rmtree(lock_dir, ignore_errors=True)
        except (OSError, ValueError):
            pass


class MergeGate:
    """Enforce separation of powers across prepare, independent review, and human confirm."""

    def __init__(
        self,
        store: PendingStore,
        owner_tracker_id: str,
        owner_github_login: str,
        confirm_status: str = "测试通过",
        confirm_phrase: str = "我测过了",
    ) -> None:
        self.store = store
        self.owner_tracker_id = owner_tracker_id
        self.owner_github_login = owner_github_login
        self.confirm_status = confirm_status
        self.confirm_phrase = confirm_phrase

    def prepare(
        self,
        issue: str,
        pr: dict[str, Any],
        worktree_state: dict[str, Any],
        checks_runner: Callable[[], bool],
        testbench_runner: Callable[[], bool] | None = None,
        branch_pkg_runner: Callable[[], bool] | None = None,
        active_longlines: set[str] | None = None,
        now: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Prepare an issue PR for review; never merges into mainline."""
        if worktree_state.get("is_main_checkout"):
            raise GateBlocked("禁止在主 checkout 运行 prepare，请在任务持久化 worktree 执行")
        if worktree_state.get("is_ephemeral_runner_dir"):
            raise GateBlocked("禁止在 Agent 临时起跑目录运行 prepare")
        if worktree_state.get("is_dirty"):
            raise GateBlocked("工作区存在未提交改动，请先提交并推送")

        local_sha = worktree_state.get("local_sha", "")
        remote_sha = worktree_state.get("remote_sha", "")
        if not local_sha or local_sha != remote_sha:
            raise GateBlocked("本地提交与远端分支不一致，请先推送")
        if pr.get("state") != "OPEN" or pr.get("head_sha") != local_sha:
            raise GateBlocked("PR 不存在、已关闭或最新提交与本地不一致")

        linked_issue = parse_fixes_issue(pr.get("body", ""))
        if linked_issue != issue.upper():
            raise GateBlocked(f"PR 行首缺少 `Fixes {issue.upper()}` 声明（识别结果：{linked_issue!r}）")

        base = worktree_state.get("base_branch") or "main"
        if pr.get("base_branch") != base:
            raise GateBlocked(f"PR 目标分支 {pr.get('base_branch')} 与工作目录基准 {base} 不一致")

        is_longline = base.startswith("long/")
        if is_longline:
            if base == "main" or base not in (active_longlines or set()):
                raise GateBlocked(f"目标长线 {base} 未登记或已非活跃状态，拒绝合入")

        if not checks_runner():
            raise GateBlocked("全量检查未通过，阻断进入验收")

        recheck = worktree_state.get("recheck_clean_fn")
        if is_longline:
            if recheck and not recheck():
                raise GateBlocked("检查脚本修改了源码，长线准入失效")
            return {"status": "longline_authorized", "issue": issue.upper(), "sha": local_sha, "base": base}

        if testbench_runner is not None and not testbench_runner():
            raise GateBlocked("测试台启动失败，阻断进入验收")
        if branch_pkg_runner is not None and not branch_pkg_runner():
            raise GateBlocked("分支测试包发布或安装包契约自检失败")
        if recheck and not recheck():
            raise GateBlocked("检查或测试台钩子修改了源码，验收计划失效")

        ts = now or dt.datetime.now(dt.timezone.utc)
        record = {
            "issue": issue.upper(),
            "pr_number": pr["number"],
            "pr_url": pr.get("url", ""),
            "branch": worktree_state.get("branch", ""),
            "base": base,
            "sha": local_sha,
            "stage": "agent_review",
            "code_reviewed": False,
            "prepared_at": ts.isoformat(),
        }
        self.store.save_pending(record)
        return {"status": "prepared", "record": record}

    def apply_review_verdict(self, issue: str, actor_role: str, verdict: str) -> dict[str, Any]:
        """Allow only an independent reviewer to advance agent_review -> in_review."""
        if actor_role != "reviewer":
            raise GateBlocked(f"越权拦截：角色 {actor_role!r} 无权提交代码审结论或将任务转入 in_review")
        record = self.store.load_pending(issue.upper())
        if not record:
            raise GateBlocked(f"任务 {issue} 没有待审阅的 prepare 记录")
        if verdict == "approved":
            record["stage"] = "in_review"
            record["code_reviewed"] = True
        elif verdict == "changes_requested":
            record["stage"] = "in_progress"
            record["code_reviewed"] = False
        else:
            raise GateBlocked(f"非法审阅结论：{verdict!r}")
        self.store.save_pending(record)
        return record

    def _validate_human_proof(self, proof: ConfirmProof) -> str:
        if proof.kind == "tracker_status":
            if proof.status != self.confirm_status:
                raise GateBlocked(f"任务状态不是「{self.confirm_status}」，拒绝合并")
            if proof.actor_type != "member" or proof.actor_id != self.owner_tracker_id:
                raise GateBlocked(f"操作者为 {proof.actor_type}:{proof.actor_id}，非人类 Owner 本人，禁止合并")
            return "Tracker"
        if proof.kind == "pr_comment":
            if proof.author_login != self.owner_github_login:
                raise GateBlocked(f"PR 评论作者 {proof.author_login!r} 非本人，禁止合并")
            if not is_exact_confirm_phrase(proof.comment_body, self.confirm_phrase):
                raise GateBlocked(f"PR 评论正文不是精确口令「{self.confirm_phrase}」")
            return "PR Comment"
        if proof.kind == "terminal_tty":
            if not proof.is_tty:
                raise GateBlocked("终端确认必须在真实交互 TTY 中由本人执行")
            if proof.terminal_input.strip() != self.confirm_phrase:
                raise GateBlocked("终端输入口令不匹配，已取消合并")
            return "Terminal"
        raise GateBlocked(f"未知确认方式：{proof.kind!r}")

    def confirm(
        self,
        issue: str,
        proof: ConfirmProof,
        pr_fetcher: Callable[[], dict[str, Any]],
        worktree_checker: Callable[[str], None],
        unresolved_reviews_fn: Callable[[], int],
        overlap_retest_fn: Callable[[dict[str, Any]], str | None],
        merger_fn: Callable[[int, str], None],
        teardown_fn: Callable[[dict[str, Any]], None],
    ) -> dict[str, Any]:
        """Verify human confirmation, pin head SHA, retest overlap if needed, and merge."""
        key = issue.upper()
        if not self.store.acquire_lock(key):
            raise GateBlocked(f"任务 {key} 正在被另一确认流程持锁处理")

        try:
            record = self.store.load_pending(key)
            if not record:
                raise GateBlocked(f"未找到任务 {key} 的待验收记录，请先重新运行 prepare")

            via = self._validate_human_proof(proof)
            prepared_at = dt.datetime.fromisoformat(record["prepared_at"])
            if proof.confirmed_at <= prepared_at:
                raise GateBlocked("确认时间早于最近一次 prepare，禁止复用旧轮次确认")

            pr = pr_fetcher()
            if pr.get("state") != "OPEN":
                raise GateBlocked(f"PR #{record['pr_number']} 当前非 OPEN 状态（{pr.get('state')}）")
            if pr.get("head_sha") != record["sha"]:
                raise GateBlocked("验收之后分支又有新提交，合入内容与验收版本不一致，请重新 prepare")

            worktree_checker(record["sha"])

            unresolved = unresolved_reviews_fn()
            if unresolved != 0:
                raise GateBlocked(f"PR 上仍有 {unresolved} 条未解决评审意见，安全起见禁止合并")

            target_sha = record["sha"]
            updated_sha = overlap_retest_fn(dict(record))
            if updated_sha:
                target_sha = updated_sha
                record["sha"] = target_sha
                self.store.save_pending(record)

            merger_fn(record["pr_number"], target_sha)
            archived = self.store.archive_done(record, "merged")
            teardown_fn(dict(record))
            return {
                "merged": True,
                "via": via,
                "pinned_sha": target_sha,
                "archived_path": str(archived),
            }
        except GateBlocked:
            raise
        except Exception as exc:  # noqa: BLE001 — Fail-Closed safety invariant
            raise GateBlocked(f"合并闸发生未预期异常，安全拦截：{type(exc).__name__}: {exc}") from exc
        finally:
            self.store.release_lock(key)
