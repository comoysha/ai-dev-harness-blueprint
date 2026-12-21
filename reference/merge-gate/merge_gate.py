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
UI_TEST_PLATFORMS = frozenset({"ios", "web"})
DEFAULT_IOS_PATTERNS: tuple[str, ...] = (r"^apps/ios/",)
DEFAULT_WEB_PATTERNS: tuple[str, ...] = (r"^apps/web/",)


class GateBlocked(RuntimeError):
    """Fail-Closed exception blocking prepare, transition, or merge."""

    def __init__(self, message: str, fixable: bool = False) -> None:
        super().__init__(message)
        self.fixable = fixable


def route_ui_test_platform(
    changed_files: list[str] | tuple[str, ...],
    *,
    ios_patterns: tuple[str, ...] = DEFAULT_IOS_PATTERNS,
    web_patterns: tuple[str, ...] = DEFAULT_WEB_PATTERNS,
) -> str | None:
    """Route a PR's changed files to a single incremental UI test platform (`ios` | `web`).

    - Blocks mixed Web + iOS PRs with `GateBlocked` (must be split into separate cards/PRs).
    - Returns `None` for pure backend/doc/infra changes so `agent_test` is not dispatched.
    """
    ios_res = [re.compile(pat) for pat in ios_patterns]
    web_res = [re.compile(pat) for pat in web_patterns]

    hit_ios = False
    hit_web = False
    for raw in changed_files:
        norm = str(raw).strip().lstrip("./")
        if not norm:
            continue
        if any(rx.search(norm) for rx in ios_res):
            hit_ios = True
        if any(rx.search(norm) for rx in web_res):
            hit_web = True

    if hit_ios and hit_web:
        raise GateBlocked("单端测试路由拦截：同一 PR 同时命中 iOS 与 Web 变更，禁止双端混测，请按端拆卡")
    if hit_ios:
        return "ios"
    if hit_web:
        return "web"
    return None


def parse_fixes_issue(pr_body: str) -> str | None:
    """Parse line-start `Fixes <ISSUE>` binding; ignore mid-sentence references."""
    match = FIXES_RE.search(pr_body or "")
    return match.group(1).upper() if match else None


def is_exact_confirm_phrase(body: str, phrase: str = "我测过了") -> bool:
    """Strip invisible HTML comments and verify exact equality to the confirmation phrase."""
    cleaned = HTML_COMMENT_RE.sub("", body or "").strip()
    return cleaned == phrase


def format_parent_handoffs(
    handoffs: list[dict[str, Any]],
    current_issue: str,
    max_items: int = 8,
    max_per_item: int = 500,
    max_total: int = 3000,
) -> str:
    """Build bounded upstream handoff context for a downstream longline subtask.

    Excludes `current_issue`, keeps the most recent `max_items`, caps each item at
    `max_per_item` characters, and caps the combined output at `max_total` characters.
    """
    if max_items <= 0 or max_per_item <= 0 or max_total <= 0:
        return ""

    cur = current_issue.strip().upper()
    eligible = [
        item
        for item in handoffs
        if isinstance(item, dict) and str(item.get("issue", "")).strip().upper() != cur
    ]
    recent = eligible[-max_items:]

    blocks: list[str] = []
    used = 0
    for item in recent:
        issue_id = str(item.get("issue", "UNKNOWN")).strip().upper()
        raw_text = str(item.get("text") if "text" in item else item.get("body", "")).strip()
        if not raw_text:
            continue
        if len(raw_text) > max_per_item:
            cutoff = max(0, max_per_item - 3)
            raw_text = raw_text[:cutoff] + ("..." if max_per_item >= 3 else "")

        entry = f"### {issue_id}\n{raw_text}"
        sep = "\n\n" if blocks else ""
        projected = used + len(sep) + len(entry)
        if projected <= max_total:
            blocks.append(entry)
            used = projected
            continue

        remaining = max_total - used - len(sep)
        if remaining > len(f"### {issue_id}\n") + 3:
            blocks.append(entry[: remaining - 3] + "...")
        break

    return "\n\n".join(blocks)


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
        max_review_bounces: int = 2,
        max_test_bounces: int = 2,
    ) -> None:
        self.store = store
        self.owner_tracker_id = owner_tracker_id
        self.owner_github_login = owner_github_login
        self.confirm_status = confirm_status
        self.confirm_phrase = confirm_phrase
        self.max_review_bounces = max_review_bounces
        self.max_test_bounces = max_test_bounces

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
        handoff_present: bool | None = None,
        is_sync_conflict: bool = False,
        skip_handoff_check: bool = False,
        require_handoff: bool = False,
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
            if not is_sync_conflict and not skip_handoff_check:
                if handoff_present is False or (require_handoff and not handoff_present):
                    raise GateBlocked(
                        f"长线父任务缺少子卡 {issue.upper()} 的 `<!-- longline-handoff -->` 交接契约，拒绝合入长线"
                    )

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
        existing = self.store.load_pending(issue.upper()) or {}
        record = {
            "issue": issue.upper(),
            "pr_number": pr["number"],
            "pr_url": pr.get("url", ""),
            "branch": worktree_state.get("branch", ""),
            "base": base,
            "sha": local_sha,
            "stage": "agent_review",
            "code_reviewed": False,
            "review_bounces": int(existing.get("review_bounces", 0)),
            "circuit_broken": False,
            "test_bounces": int(existing.get("test_bounces", 0)),
            "test_circuit_broken": False,
            "test_platform": None,
            "test_passed_platforms": [],
            "needs_human_test": False,
            "test_handoff_reason": "",
            "fresh_session_required": False,
            "prepared_at": ts.isoformat(),
        }
        self.store.save_pending(record)
        return {"status": "prepared", "record": record}

    def apply_review_verdict(
        self,
        issue: str,
        actor_role: str,
        verdict: str,
        *,
        ui_test_platform: str | None = None,
    ) -> dict[str, Any]:
        """Allow only an independent reviewer to submit a strict two-state verdict.

        `agent_review` accepts only `approved` or `changes_requested` (`handoff_human` is
        reserved exclusively for `agent_test`). When `ui_test_platform` is given (`ios` or
        `web`), `approved` routes to `agent_test` instead of directly to `in_review`.
        """
        if actor_role != "reviewer":
            raise GateBlocked(f"越权拦截：角色 {actor_role!r} 无权提交代码审结论或将任务转入 in_review")
        record = self.store.load_pending(issue.upper())
        if not record:
            raise GateBlocked(f"任务 {issue} 没有待审阅的 prepare 记录")
        if verdict == "approved":
            record["code_reviewed"] = True
            record["review_bounces"] = 0
            record["circuit_broken"] = False
            record["fresh_session_required"] = False
            if ui_test_platform is not None:
                plat = ui_test_platform.strip().lower()
                if plat not in UI_TEST_PLATFORMS:
                    raise GateBlocked(f"非法测试目标端：{ui_test_platform!r}（仅允许单个 `ios` 或 `web`）")
                record["stage"] = "agent_test"
                record["test_platform"] = plat
                record["needs_human_test"] = False
                record["test_handoff_reason"] = ""
            else:
                record["stage"] = "in_review"
                record["test_platform"] = None
        elif verdict == "changes_requested":
            bounces = int(record.get("review_bounces", 0)) + 1
            record["review_bounces"] = bounces
            record["code_reviewed"] = False
            record["test_platform"] = None
            if self.max_review_bounces > 0 and bounces > self.max_review_bounces:
                record["stage"] = "needs_human"
                record["circuit_broken"] = True
                record["fresh_session_required"] = False
            else:
                record["stage"] = "in_progress"
                record["circuit_broken"] = False
                record["fresh_session_required"] = True
        else:
            raise GateBlocked(f"非法审阅结论：{verdict!r}（agent_review 严格保持二态 approved / changes_requested）")
        self.store.save_pending(record)
        return record

    def apply_test_verdict(
        self,
        issue: str,
        actor_role: str,
        verdict: str,
        *,
        platform: str | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        """Allow only the independent UI tester to record a three-state `agent_test` verdict.

        - `approved`: records platform pass label and moves `agent_test` -> `in_review`.
        - `handoff_human`: skips invalid automated checks, sets `needs_human_test=True`
          (never marks platform as passed — prevents fake green), and moves -> `in_review`.
        - `changes_requested`: increments `test_bounces`, resets round review state, returns
          to `in_progress` or trips circuit breaker at `max_test_bounces + 1`.
        """
        if actor_role != "tester":
            raise GateBlocked(f"越权拦截：角色 {actor_role!r} 无权提交 UI 测试专员结论")
        record = self.store.load_pending(issue.upper())
        if not record:
            raise GateBlocked(f"任务 {issue} 没有待处理的 pending 记录")
        if record.get("stage") != "agent_test":
            raise GateBlocked(f"任务 {issue} 当前阶段为 {record.get('stage')!r}，不在 agent_test")

        assigned = str(record.get("test_platform") or "").strip().lower()
        if assigned not in UI_TEST_PLATFORMS:
            raise GateBlocked(f"任务 {issue} 未绑定合法的单一测试目标端：{assigned!r}")
        if platform is not None and platform.strip().lower() != assigned:
            raise GateBlocked(f"测试端不匹配：本轮派发端为 {assigned!r}，收到 {platform!r}")

        if verdict == "approved":
            passed = list(record.get("test_passed_platforms") or [])
            if assigned not in passed:
                passed.append(assigned)
            record["test_passed_platforms"] = passed
            record["needs_human_test"] = False
            record["test_handoff_reason"] = ""
            record["test_bounces"] = 0
            record["test_circuit_broken"] = False
            record["fresh_session_required"] = False
            record["stage"] = "in_review"
        elif verdict == "handoff_human":
            # Prevent fake green: do NOT append `assigned` to `test_passed_platforms`
            record["needs_human_test"] = True
            record["test_handoff_reason"] = reason.strip()
            record["test_bounces"] = 0
            record["test_circuit_broken"] = False
            record["fresh_session_required"] = False
            record["stage"] = "in_review"
        elif verdict == "changes_requested":
            bounces = int(record.get("test_bounces", 0)) + 1
            record["test_bounces"] = bounces
            record["code_reviewed"] = False
            record["test_platform"] = None
            record["needs_human_test"] = False
            record["test_handoff_reason"] = ""
            if self.max_test_bounces > 0 and bounces > self.max_test_bounces:
                record["stage"] = "needs_human"
                record["test_circuit_broken"] = True
                record["fresh_session_required"] = False
            else:
                record["stage"] = "in_progress"
                record["test_circuit_broken"] = False
                record["fresh_session_required"] = True
        else:
            raise GateBlocked(
                f"非法测试结论：{verdict!r}（仅允许 approved / changes_requested / handoff_human）"
            )

        self.store.save_pending(record)
        return record

    def reset_test_bounces(self, issue: str) -> dict[str, Any]:
        """Reset UI test bounce counter and circuit breaker after human intervention."""
        record = self.store.load_pending(issue.upper())
        if not record:
            raise GateBlocked(f"任务 {issue} 没有待处理的 pending 记录")
        record["test_bounces"] = 0
        record["test_circuit_broken"] = False
        if record.get("stage") == "needs_human":
            record["stage"] = "in_progress"
            record["fresh_session_required"] = True
        self.store.save_pending(record)
        return record

    def reset_review_bounces(self, issue: str) -> dict[str, Any]:
        """Reset review bounce counter and circuit breaker after human intervention."""
        record = self.store.load_pending(issue.upper())
        if not record:
            raise GateBlocked(f"任务 {issue} 没有待处理的 pending 记录")
        record["review_bounces"] = 0
        record["circuit_broken"] = False
        if record.get("stage") == "needs_human":
            record["stage"] = "in_progress"
            record["fresh_session_required"] = True
        self.store.save_pending(record)
        return record

    def skip_review_to_in_review(
        self,
        issue: str,
        pr_fetcher: Callable[[], dict[str, Any]],
        *,
        skip_review_granted_by_human: bool,
        latest_state_recheck_fn: Callable[[], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Fast-track a prepared PR to `in_review` only when explicitly authorized by human."""
        if not skip_review_granted_by_human:
            raise GateBlocked("越权拦截：未获得人类显式授予的「免审」授权，禁止跳过独立代码审")

        key = issue.upper()
        record = self.store.load_pending(key)
        if not record:
            raise GateBlocked(f"任务 {key} 缺少待验收的 prepare 记录，免审绝不可跳过 gate prepare")

        pr = pr_fetcher()
        if pr.get("state") != "OPEN":
            raise GateBlocked(f"PR #{record['pr_number']} 当前非 OPEN 状态（{pr.get('state')}），拒绝免审直通")
        if pr.get("head_sha") != record["sha"]:
            raise GateBlocked("当前 PR head_sha 与最近一次 prepare 记录不一致，请重新运行 prepare")

        if latest_state_recheck_fn is not None:
            latest = latest_state_recheck_fn()
            if not isinstance(latest, dict) or not latest.get("skip_review_granted_by_human"):
                raise GateBlocked("写入前二次复核发现「免审」授权已被撤销，安全拦截直通")
            if latest.get("cancelled") or latest.get("status") in {"cancelled", "done"}:
                raise GateBlocked("写入前二次复核发现任务已取消或已关闭，安全拦截直通")

        record["stage"] = "in_review"
        record["code_reviewed"] = False  # Honestly clear any stale code_reviewed mark
        record["skip_review"] = True
        record["circuit_broken"] = False
        record["fresh_session_required"] = False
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
