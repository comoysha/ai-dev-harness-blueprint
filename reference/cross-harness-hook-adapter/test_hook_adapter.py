"""Unit tests for cross-harness-hook-adapter (codecs, guards, PostToolUse, Fail-Open & installer)."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from hook_adapter import (  # noqa: E402
    GuardDecision,
    HookInstaller,
    NormalizedEvent,
    dispatch_hook,
    encode_response,
    evaluate_task_poll,
    parse_apply_patch,
    record_hook_telemetry,
)


def _init_managed_repo(
    root: Path,
    *,
    as_worktree: bool = True,
    manifest: dict | None = None,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    if as_worktree:
        (root / ".git").write_text("gitdir: /tmp/fake-main/.git/worktrees/issue-17\n", encoding="utf-8")
    else:
        (root / ".git").mkdir(exist_ok=True)

    cfg = manifest if manifest is not None else {
        "project": "acme-app",
        "tests": {
            "guard": {
                "runners": ["pytest", "pnpm vitest"],
                "suite": ["tests", "."],
                "allow": ["scripts/dev/full_check.sh"],
            }
        },
        "hooks": {
            "protected_paths": ["deploy/prod/", "config/*.lock"],
            "protect_main_checkout": True,
            "post_edit": [
                {"match": "*.py", "command": ["fake-linter", "{file}"]},
            ],
            "post_edit_timeout": 30,
        },
    }
    (root / "project-manifest.json").write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return root


class HookAdapterTests(unittest.TestCase):
    def test_protocol_codecs_codex_and_agy(self) -> None:
        # Codex PreToolUse: allow -> rc 0 + empty stdout/stderr; deny -> rc 2 + stderr
        r_allow = encode_response("codex", "PreToolUse", GuardDecision(allow=True))
        self.assertEqual((r_allow.exit_code, r_allow.stdout, r_allow.stderr), (0, "", ""))

        r_deny = encode_response("codex", "PreToolUse", GuardDecision(allow=False, reason="blocked"))
        self.assertEqual((r_deny.exit_code, r_deny.stdout, r_deny.stderr), (2, "", "blocked"))

        # Codex PostToolUse: allow -> empty stdout; warn -> hookSpecificOutput.additionalContext
        r_post_ok = encode_response("codex", "PostToolUse", GuardDecision(allow=True))
        self.assertEqual((r_post_ok.exit_code, r_post_ok.stdout), (0, ""))

        r_post_warn = encode_response("codex", "PostToolUse", GuardDecision(allow=False, reason="syntax err"))
        self.assertEqual(r_post_warn.exit_code, 0)
        body = json.loads(r_post_warn.stdout)
        self.assertEqual(body["hookSpecificOutput"]["hookEventName"], "PostToolUse")
        self.assertEqual(body["hookSpecificOutput"]["additionalContext"], "syntax err")

        # AGY PreToolUse: allow -> empty stdout (NOT {"decision":"allow"}); deny -> JSON deny
        a_allow = encode_response("agy", "PreToolUse", GuardDecision(allow=True))
        self.assertEqual((a_allow.exit_code, a_allow.stdout, a_allow.stderr), (0, "", ""))

        a_deny = encode_response("agy", "PreToolUse", GuardDecision(allow=False, reason="nope"))
        self.assertEqual(a_deny.exit_code, 0)
        self.assertEqual(json.loads(a_deny.stdout), {"decision": "deny", "reason": "nope"})

        # AGY PostToolUse: allow -> "{}"; warn -> overwriteResult
        a_post_ok = encode_response("agy", "PostToolUse", GuardDecision(allow=True))
        self.assertEqual((a_post_ok.exit_code, a_post_ok.stdout), (0, "{}"))

        a_post_warn = encode_response("agy", "PostToolUse", GuardDecision(allow=False, reason="bad json"))
        self.assertEqual(a_post_warn.exit_code, 0)
        self.assertIn("bad json", json.loads(a_post_warn.stdout)["overwriteResult"])

    def test_apply_patch_parser_and_plus_only_secret_scanning(self) -> None:
        fake_aws = "AKIA" + "1234567890ABCDEF"
        fake_ghp = "ghp_" + "1234567890abcdefghij123456"
        patch = "\n".join(
            [
                "*** Begin Patch",
                "*** Update File: app/config.py",
                "@@ -1,3 +1,3 @@",
                f"-OLD_KEY = '{fake_aws}'",
                f" CONTEXT = '{fake_ghp}'",
                "+SAFE_KEY = os.getenv('APP_KEY')",
                "*** Add File: app/new_mod.py",
                "+def hello():",
                "+    return 'ok'",
                "*** End Patch",
            ]
        )
        changes = parse_apply_patch(patch)
        self.assertEqual([c.path for c in changes], ["app/config.py", "app/new_mod.py"])
        self.assertEqual(changes[0].added_lines, ("SAFE_KEY = os.getenv('APP_KEY')",))

        with tempfile.TemporaryDirectory() as td:
            repo = _init_managed_repo(Path(td) / "wt-issue-17", as_worktree=True)
            # Removing a secret on `-` line and keeping context must pass
            resp = dispatch_hook(
                "codex",
                "PreToolUse",
                {"tool_name": "apply_patch", "tool_input": {"patch": patch}, "cwd": str(repo)},
            )
            self.assertEqual(resp.exit_code, 0)

            # Adding a secret on `+` line must be blocked
            bad_patch = "\n".join(
                [
                    "*** Begin Patch",
                    "*** Update File: app/config.py",
                    f"+AWS_KEY = '{fake_aws}'",
                    "*** End Patch",
                ]
            )
            resp_bad = dispatch_hook(
                "codex",
                "PreToolUse",
                {"tool_name": "apply_patch", "tool_input": {"patch": bad_patch}, "cwd": str(repo)},
            )
            self.assertEqual(resp_bad.exit_code, 2)
            self.assertIn("密钥写入拦截", resp_bad.stderr)

            # Escape hatch with reason allows synthetic test fixture
            escaped_patch = "\n".join(
                [
                    "*** Begin Patch",
                    "*** Update File: tests/test_scanner.py",
                    "+# HOOK_ALLOW_SECRET: unit-test-fixture",
                    f"+SAMPLE = '{fake_aws}'",
                    "*** End Patch",
                ]
            )
            resp_esc = dispatch_hook(
                "codex",
                "PreToolUse",
                {"tool_name": "apply_patch", "tool_input": {"patch": escaped_patch}, "cwd": str(repo)},
            )
            self.assertEqual(resp_esc.exit_code, 0)

    def test_protected_paths_and_main_checkout_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = _init_managed_repo(Path(td) / "wt-issue-17", as_worktree=True)
            main_repo = _init_managed_repo(Path(td) / "acme-app", as_worktree=False)

            # Block .git, .env, secrets.env, and manifest protected_paths
            for rel in (".git/config", ".env", "ops/secrets.env", "deploy/prod/app.yaml", "config/prod.lock"):
                r = dispatch_hook(
                    "agy",
                    "PreToolUse",
                    {
                        "tool_name": "write_file",
                        "tool_input": {"file_path": str(wt / rel), "content": "x = 1\n"},
                    },
                    cwd="/tmp",  # target path resolution overrides unrelated cwd
                )
                self.assertEqual(json.loads(r.stdout)["decision"], "deny", msg=f"should block {rel}")

            # Allow .env.example in worktree
            r_ok = dispatch_hook(
                "agy",
                "PreToolUse",
                {
                    "tool_name": "write_file",
                    "tool_input": {"file_path": str(wt / ".env.example"), "content": "PORT=8080\n"},
                },
            )
            self.assertEqual((r_ok.exit_code, r_ok.stdout), (0, ""))

            # Block normal file write inside main checkout when protect_main_checkout=True
            r_main = dispatch_hook(
                "codex",
                "PreToolUse",
                {
                    "tool_name": "write_file",
                    "tool_input": {"file_path": str(main_repo / "src/app.py"), "content": "print('hi')\n"},
                },
            )
            self.assertEqual(r_main.exit_code, 2)
            self.assertIn("主 checkout", r_main.stderr)

    def test_dangerous_commands_and_full_test_guard_with_escape_hatches(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = _init_managed_repo(Path(td) / "wt-issue-17", as_worktree=True)

            for cmd in (
                "rm -rf /",
                "rm -fr ~",
                "rm -rf $HOME",
                "git push --force origin main",
                "git push -f origin master",
                "git reset --hard HEAD~1",
            ):
                r = dispatch_hook(
                    "codex",
                    "PreToolUse",
                    {"tool_name": "run_command", "tool_input": {"command": cmd}, "cwd": str(wt)},
                )
                self.assertEqual(r.exit_code, 2, msg=f"should block {cmd}")

            # Escape hatch for dangerous command
            r_esc = dispatch_hook(
                "codex",
                "PreToolUse",
                {
                    "tool_name": "run_command",
                    "tool_input": {"command": "git reset --hard HEAD # HOOK_ALLOW_DANGEROUS: human-approved"},
                    "cwd": str(wt),
                },
            )
            self.assertEqual(r_esc.exit_code, 0)

            # Full test suite blocked, targeted test & allowlist & escape hatch allowed
            r_full = dispatch_hook(
                "agy",
                "PreToolUse",
                {"tool_name": "run_command", "tool_input": {"command": "pytest -v tests"}, "cwd": str(wt)},
            )
            self.assertEqual(json.loads(r_full.stdout)["decision"], "deny")

            for ok_cmd in (
                "pytest -v tests/services/test_auth.py",
                "bash scripts/dev/full_check.sh",
                "pytest -v tests # FULL_TESTS: verify-refactor",
            ):
                r_ok = dispatch_hook(
                    "agy",
                    "PreToolUse",
                    {"tool_name": "run_command", "tool_input": {"command": ok_cmd}, "cwd": str(wt)},
                )
                self.assertEqual(r_ok.stdout, "", msg=f"should allow {ok_cmd}")

    def test_post_tool_use_syntax_conflicts_no_pycache_and_bounded_post_edit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = _init_managed_repo(Path(td) / "wt-issue-17", as_worktree=True)

            # 1. Valid Python file: passes and creates NO __pycache__
            good_py = wt / "src" / "ok.py"
            good_py.parent.mkdir(parents=True, exist_ok=True)
            good_py.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

            recorded_timeouts: list[float] = []

            def _missing_tool_runner(_cmd: list[str], _cwd: Path, timeout: float) -> tuple[int, str, str]:
                recorded_timeouts.append(timeout)
                raise FileNotFoundError("fake-linter not installed")

            r_ok = dispatch_hook(
                "agy",
                "PostToolUse",
                {"tool_name": "write_file", "tool_input": {"file_path": str(good_py)}},
                runner=_missing_tool_runner,
            )
            self.assertEqual(r_ok.stdout, "{}")
            self.assertFalse((good_py.parent / "__pycache__").exists())
            # Manifest requested 30s, clamped to 15s max
            self.assertEqual(recorded_timeouts, [15.0])

            # 2. Broken Python syntax
            bad_py = wt / "src" / "broken.py"
            bad_py.write_text("def broken(:\n    pass\n", encoding="utf-8")
            r_bad_py = dispatch_hook(
                "codex",
                "PostToolUse",
                {"tool_name": "write_file", "tool_input": {"file_path": str(bad_py)}},
                runner=lambda _c, _d, _t: (0, "", ""),
            )
            ctx = json.loads(r_bad_py.stdout)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("Python 语法错误", ctx)

            # 3. Broken JSON syntax
            bad_json = wt / "data.json"
            bad_json.write_text('{"a": 1,}', encoding="utf-8")
            r_bad_json = dispatch_hook(
                "agy",
                "PostToolUse",
                {"tool_name": "write_file", "tool_input": {"file_path": str(bad_json)}},
                runner=lambda _c, _d, _t: (0, "", ""),
            )
            self.assertIn("JSON 语法错误", json.loads(r_bad_json.stdout)["overwriteResult"])

            # 4. Merge conflict markers in small text file
            conflict_md = wt / "notes.md"
            conflict_md.write_text("<<<<<<< HEAD\na\n=======\nb\n>>>>>>> main\n", encoding="utf-8")
            r_conflict = dispatch_hook(
                "codex",
                "PostToolUse",
                {"tool_name": "write_file", "tool_input": {"file_path": str(conflict_md)}},
                runner=lambda _c, _d, _t: (0, "", ""),
            )
            self.assertIn("合并冲突标记", json.loads(r_conflict.stdout)["hookSpecificOutput"]["additionalContext"])

            # 5. post_edit failure & timeout surfaced as advisory
            r_lint_fail = dispatch_hook(
                "codex",
                "PostToolUse",
                {"tool_name": "write_file", "tool_input": {"file_path": str(good_py)}},
                runner=lambda _c, _d, _t: (1, "", "F401 unused import"),
            )
            self.assertIn("F401 unused import", json.loads(r_lint_fail.stdout)["hookSpecificOutput"]["additionalContext"])

            def _timeout_runner(cmd: list[str], _cwd: Path, timeout: float) -> tuple[int, str, str]:
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)

            r_timeout = dispatch_hook(
                "agy",
                "PostToolUse",
                {"tool_name": "write_file", "tool_input": {"file_path": str(good_py)}},
                runner=_timeout_runner,
            )
            self.assertIn("快检超时", json.loads(r_timeout.stdout)["overwriteResult"])

    def test_unmanaged_repo_passthrough_and_fail_open_on_internal_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            unmanaged = Path(td) / "random-repo"
            unmanaged.mkdir()
            (unmanaged / ".git").mkdir()  # no project-manifest.json

            # Unmanaged repo passes through even for commands that managed repos guard
            r = dispatch_hook(
                "codex",
                "PreToolUse",
                {"tool_name": "run_command", "tool_input": {"command": "pytest"}, "cwd": str(unmanaged)},
            )
            self.assertEqual((r.exit_code, r.stdout, r.stderr), (0, "", ""))

            # Unexpected internal exception in evaluator must strictly Fail-Open
            managed = _init_managed_repo(Path(td) / "managed", as_worktree=True)

            def _boom(*_args: object, **_kwargs: object) -> GuardDecision:
                raise RuntimeError("simulated internal bug")

            r_open_codex = dispatch_hook(
                "codex",
                "PreToolUse",
                {"tool_name": "run_command", "tool_input": {"command": "echo ok"}, "cwd": str(managed)},
                pre_evaluator=_boom,
            )
            self.assertEqual((r_open_codex.exit_code, r_open_codex.stdout, r_open_codex.stderr), (0, "", ""))

            r_open_agy = dispatch_hook(
                "agy",
                "PostToolUse",
                {"tool_name": "write_file", "tool_input": {"file_path": str(managed / "a.py")}},
                post_evaluator=_boom,
            )
            self.assertEqual((r_open_agy.exit_code, r_open_agy.stdout), (0, "{}"))

    def test_idempotent_namespaced_installer_preserves_host_hooks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            codex_cfg = Path(td) / "codex-hooks.json"
            agy_cfg = Path(td) / "agy-hooks.json"

            # Pre-populate host custom hooks
            host_seed = {
                "otherSetting": True,
                "hooks": {
                    "PreToolUse": [{"command": "host-custom-pre"}],
                    "PostToolUse": [{"command": "host-custom-post"}],
                },
            }
            codex_cfg.write_text(json.dumps(host_seed), encoding="utf-8")
            agy_cfg.write_text(json.dumps(host_seed), encoding="utf-8")

            installer = HookInstaller(namespace="ai-dev-harness", adapter_command="harness-hook")

            # Install twice (idempotency check)
            installer.install(codex_cfg, protocol="codex")
            installer.install(codex_cfg, protocol="codex")
            installer.install(agy_cfg, protocol="agy")
            installer.install(agy_cfg, protocol="agy")

            st_codex = installer.status(codex_cfg)
            self.assertTrue(st_codex["installed"])
            self.assertEqual(st_codex["owned_count"], 2)
            self.assertEqual(st_codex["foreign_count"], 2)
            self.assertEqual(st_codex["events"], ["PostToolUse", "PreToolUse"])

            # Uninstall removes only owned namespace entries and preserves host hooks & unrelated keys
            installer.uninstall(codex_cfg)
            installer.uninstall(agy_cfg)

            after_codex = json.loads(codex_cfg.read_text(encoding="utf-8"))
            self.assertTrue(after_codex["otherSetting"])
            self.assertEqual(after_codex["hooks"]["PreToolUse"], [{"command": "host-custom-pre"}])
            self.assertEqual(after_codex["hooks"]["PostToolUse"], [{"command": "host-custom-post"}])
            self.assertFalse(installer.status(agy_cfg)["installed"])
            self.assertEqual(installer.status(agy_cfg)["foreign_count"], 2)

    def test_task_poll_cooldown_runs_before_repo_lookup_and_prunes_stale(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "task-poll-state.json"
            stats_path = Path(td) / "hooks-stats.json"
            non_git_dir = Path(td) / "ephemeral-runner"
            non_git_dir.mkdir()
            today = dt.date(2026, 12, 21)

            poll_payload = {
                "conversation_id": "conv-1",
                "tool_name": "manage_task",
                "tool_input": {"Action": "status", "TaskId": "task-a"},
                "cwd": str(non_git_dir),
            }

            # First poll in non-Git ephemeral directory is allowed
            r1 = dispatch_hook(
                "agy",
                "PreToolUse",
                poll_payload,
                task_poll_state_path=state_path,
                task_poll_cooldown_seconds=60.0,
                stats_path=stats_path,
                now=1000.0,
                today=today,
            )
            self.assertEqual((r1.exit_code, r1.stdout), (0, ""))

            # Second poll within 60s in non-Git directory is DENIED with corrective message
            r2 = dispatch_hook(
                "agy",
                "PreToolUse",
                poll_payload,
                task_poll_state_path=state_path,
                task_poll_cooldown_seconds=60.0,
                stats_path=stats_path,
                now=1015.0,
                today=today,
            )
            denied = json.loads(r2.stdout)
            self.assertEqual(denied["decision"], "deny")
            self.assertIn("<SYSTEM_MESSAGE>", denied["reason"])
            self.assertIn("45s", denied["reason"])

            # Control actions (kill / send_input) always bypass cooldown immediately
            for action in ("kill", "send_input"):
                ctrl = dispatch_hook(
                    "agy",
                    "PreToolUse",
                    {
                        "conversation_id": "conv-1",
                        "tool_name": "manage_task",
                        "tool_input": {"Action": action, "TaskId": "task-a"},
                        "cwd": str(non_git_dir),
                    },
                    task_poll_state_path=state_path,
                    task_poll_cooldown_seconds=60.0,
                    now=1016.0,
                )
                self.assertEqual((ctrl.exit_code, ctrl.stdout), (0, ""), msg=f"{action} must always pass")

            # After 60s expires, polling succeeds again and stale entries are pruned
            state_data = json.loads(state_path.read_text(encoding="utf-8"))
            state_data["old-conv:old-task"] = 10.0
            state_path.write_text(json.dumps(state_data), encoding="utf-8")

            d_after = evaluate_task_poll(
                NormalizedEvent(
                    event="PreToolUse",
                    tool_name="manage_task",
                    conversation_id="conv-1",
                    task_id="task-a",
                    task_action="status",
                ),
                state_path=state_path,
                cooldown_seconds=60.0,
                ttl_seconds=300.0,
                now=1061.0,
            )
            self.assertTrue(d_after.allow)
            updated = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertNotIn("old-conv:old-task", updated)
            self.assertIn("conv-1:task-a", updated)

            # Corrupt state file fails open
            state_path.write_text("{not-json", encoding="utf-8")
            self.assertTrue(
                evaluate_task_poll(
                    NormalizedEvent(
                        event="PreToolUse",
                        tool_name="manage_task",
                        conversation_id="conv-1",
                        task_id="task-a",
                        task_action="list",
                    ),
                    state_path=state_path,
                    now=1062.0,
                ).allow
            )

            # Telemetry recorded allow + block counts
            stats = json.loads(stats_path.read_text(encoding="utf-8"))
            self.assertEqual(stats["2026-12-21"]["allow"], 1)
            self.assertEqual(stats["2026-12-21"]["block"], 1)
            self.assertEqual(stats["2026-12-21"]["by_harness"]["agy"], 2)

    def test_rolling_30_day_hook_telemetry_and_fail_open(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            stats_path = Path(td) / "hooks-stats.json"
            base_day = dt.date(2026, 12, 21)

            # Seed an expired entry (35 days ago) and a retained entry (29 days ago)
            seed = {
                (base_day - dt.timedelta(days=35)).isoformat(): {
                    "allow": 9,
                    "block": 1,
                    "skip_missing_tool": 0,
                    "by_harness": {},
                    "by_event": {},
                    "missing_tools": {},
                },
                (base_day - dt.timedelta(days=29)).isoformat(): {
                    "allow": 2,
                    "block": 0,
                    "skip_missing_tool": 0,
                    "by_harness": {},
                    "by_event": {},
                    "missing_tools": {},
                },
            }
            stats_path.write_text(json.dumps(seed), encoding="utf-8")

            self.assertTrue(
                record_hook_telemetry(
                    stats_path,
                    outcome="skip_missing_tool",
                    protocol="codex",
                    event="PostToolUse",
                    missing_tool="ruff",
                    today=base_day,
                    retention_days=30,
                )
            )
            stats = json.loads(stats_path.read_text(encoding="utf-8"))
            self.assertNotIn((base_day - dt.timedelta(days=35)).isoformat(), stats)
            self.assertIn((base_day - dt.timedelta(days=29)).isoformat(), stats)
            cur = stats[base_day.isoformat()]
            self.assertEqual(cur["skip_missing_tool"], 1)
            self.assertEqual(cur["missing_tools"]["ruff"], 1)
            self.assertEqual(cur["by_harness"]["codex"], 1)
            self.assertEqual(cur["by_event"]["PostToolUse"], 1)

            # Dispatch integration: missing post_edit tool records skip_missing_tool
            wt = _init_managed_repo(Path(td) / "wt-telemetry", as_worktree=True)
            py_file = wt / "src" / "clean.py"
            py_file.parent.mkdir(parents=True, exist_ok=True)
            py_file.write_text("x = 1\n", encoding="utf-8")

            def _missing(_cmd: list[str], _cwd: Path, _timeout: float) -> tuple[int, str, str]:
                raise FileNotFoundError("fake-linter")

            dispatch_hook(
                "codex",
                "PostToolUse",
                {"tool_name": "write_file", "tool_input": {"file_path": str(py_file)}},
                runner=_missing,
                stats_path=stats_path,
                today=base_day,
            )
            stats2 = json.loads(stats_path.read_text(encoding="utf-8"))
            self.assertEqual(stats2[base_day.isoformat()]["skip_missing_tool"], 2)
            self.assertEqual(stats2[base_day.isoformat()]["missing_tools"]["fake-linter"], 1)

            # Pointing stats_path at a directory simulates write error -> Fail-Open returns False
            self.assertFalse(
                record_hook_telemetry(
                    Path(td),
                    outcome="allow",
                    protocol="agy",
                    event="PreToolUse",
                    today=base_day,
                )
            )


if __name__ == "__main__":
    unittest.main()
