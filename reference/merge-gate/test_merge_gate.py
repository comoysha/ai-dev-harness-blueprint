"""Unit tests for merge_gate (separation of powers, human proof, locks & overlap retest)."""

from __future__ import annotations

import datetime as dt
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from merge_gate import (  # noqa: E402
    ConfirmProof,
    GateBlocked,
    MergeGate,
    PendingStore,
    format_parent_handoffs,
    is_exact_confirm_phrase,
    parse_fixes_issue,
    route_ui_test_platform,
)


class MergeGateTests(unittest.TestCase):
    def _base_pr(self, sha: str = "a" * 40, base: str = "main", body: str = "Fixes ISSUE-17\n说明") -> dict:
        return {
            "number": 42,
            "url": "https://github.com/acme/acme-app/pull/42",
            "state": "OPEN",
            "head_sha": sha,
            "base_branch": base,
            "body": body,
        }

    def _base_wt(self, sha: str = "a" * 40, base: str = "main") -> dict:
        return {
            "is_main_checkout": False,
            "is_ephemeral_runner_dir": False,
            "is_dirty": False,
            "local_sha": sha,
            "remote_sha": sha,
            "branch": "feat/issue-17",
            "base_branch": base,
        }

    def test_parsers(self) -> None:
        self.assertEqual(parse_fixes_issue("- Fixes ISSUE-17\n正文"), "ISSUE-17")
        self.assertIsNone(parse_fixes_issue("顺便提到 Fixes ISSUE-99 但不在行首"))
        self.assertTrue(is_exact_confirm_phrase("<!-- tag:1 -->\n我测过了\n<!-- end -->"))
        self.assertFalse(is_exact_confirm_phrase("我测过了，顺便改点别的"))

    def test_prepare_guards_and_separation_of_powers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = PendingStore(Path(td))
            gate = MergeGate(store, owner_tracker_id="human-1", owner_github_login="alice")
            t0 = dt.datetime(2026, 12, 1, 10, 0, tzinfo=dt.timezone.utc)

            # Reject main checkout & ephemeral dir
            with self.assertRaises(GateBlocked):
                gate.prepare("ISSUE-17", self._base_pr(), {**self._base_wt(), "is_main_checkout": True}, lambda: True)
            with self.assertRaises(GateBlocked):
                gate.prepare(
                    "ISSUE-17", self._base_pr(), {**self._base_wt(), "is_ephemeral_runner_dir": True}, lambda: True
                )

            # Prepare writes pending record at agent_review without merging
            res = gate.prepare(
                "ISSUE-17",
                self._base_pr(),
                self._base_wt(),
                checks_runner=lambda: True,
                testbench_runner=lambda: True,
                branch_pkg_runner=lambda: True,
                now=t0,
            )
            self.assertEqual(res["status"], "prepared")
            self.assertEqual(res["record"]["stage"], "agent_review")

            # Developer agent cannot self-approve to in_review
            with self.assertRaises(GateBlocked):
                gate.apply_review_verdict("ISSUE-17", actor_role="developer_agent", verdict="approved")

            # Independent reviewer moves agent_review -> in_review
            reviewed = gate.apply_review_verdict("ISSUE-17", actor_role="reviewer", verdict="approved")
            self.assertEqual(reviewed["stage"], "in_review")
            self.assertTrue(reviewed["code_reviewed"])

    def test_confirm_blocks_agents_stale_proofs_and_drift(self) -> None:
        sha = "a" * 40
        t0 = dt.datetime(2026, 12, 1, 10, 0, tzinfo=dt.timezone.utc)
        t_before = t0 - dt.timedelta(minutes=5)
        t_after = t0 + dt.timedelta(minutes=5)

        with tempfile.TemporaryDirectory() as td:
            store = PendingStore(Path(td))
            gate = MergeGate(store, owner_tracker_id="human-1", owner_github_login="alice")
            gate.prepare("ISSUE-17", self._base_pr(sha), self._base_wt(sha), lambda: True, now=t0)

            noop_merge: list[tuple[int, str]] = []
            common = {
                "pr_fetcher": lambda: self._base_pr(sha),
                "worktree_checker": lambda _s: None,
                "unresolved_reviews_fn": lambda: 0,
                "overlap_retest_fn": lambda _r: None,
                "merger_fn": lambda n, s: noop_merge.append((n, s)),
                "teardown_fn": lambda _r: None,
            }

            # Agent trying to confirm via tracker status -> blocked
            with self.assertRaises(GateBlocked):
                gate.confirm(
                    "ISSUE-17",
                    ConfirmProof(kind="tracker_status", confirmed_at=t_after, status="测试通过", actor_type="agent", actor_id="bot-1"),
                    **common,
                )

            # Wrong human on PR comment -> blocked
            with self.assertRaises(GateBlocked):
                gate.confirm(
                    "ISSUE-17",
                    ConfirmProof(kind="pr_comment", confirmed_at=t_after, author_login="bob", comment_body="我测过了"),
                    **common,
                )

            # Non-TTY terminal confirm -> blocked
            with self.assertRaises(GateBlocked):
                gate.confirm(
                    "ISSUE-17",
                    ConfirmProof(kind="terminal_tty", confirmed_at=t_after, is_tty=False, terminal_input="我测过了"),
                    **common,
                )

            # Stale confirmation earlier than prepared_at -> blocked
            with self.assertRaises(GateBlocked):
                gate.confirm(
                    "ISSUE-17",
                    ConfirmProof(kind="tracker_status", confirmed_at=t_before, status="测试通过", actor_type="member", actor_id="human-1"),
                    **common,
                )

            # Post-acceptance commit drift -> blocked
            with self.assertRaises(GateBlocked):
                gate.confirm(
                    "ISSUE-17",
                    ConfirmProof(kind="tracker_status", confirmed_at=t_after, status="测试通过", actor_type="member", actor_id="human-1"),
                    **{**common, "pr_fetcher": lambda: self._base_pr("b" * 40)},
                )

            # Unresolved review thread -> blocked
            with self.assertRaises(GateBlocked):
                gate.confirm(
                    "ISSUE-17",
                    ConfirmProof(kind="tracker_status", confirmed_at=t_after, status="测试通过", actor_type="member", actor_id="human-1"),
                    **{**common, "unresolved_reviews_fn": lambda: 2},
                )

            self.assertEqual(noop_merge, [])

    def test_confirm_success_overlap_retest_and_dead_pid_lock_recovery(self) -> None:
        sha1 = "a" * 40
        sha2 = "b" * 40
        t0 = dt.datetime(2026, 12, 1, 10, 0, tzinfo=dt.timezone.utc)
        t_after = t0 + dt.timedelta(minutes=5)

        with tempfile.TemporaryDirectory() as td:
            store = PendingStore(Path(td))
            gate = MergeGate(store, owner_tracker_id="human-1", owner_github_login="alice")
            gate.prepare("ISSUE-17", self._base_pr(sha1), self._base_wt(sha1), lambda: True, now=t0)

            # Simulate stale lock left by dead PID 999999
            stale = store.locks_dir / "ISSUE-17"
            stale.mkdir(parents=True, exist_ok=True)
            (stale / "pid").write_text("999999", encoding="utf-8")

            merged_calls: list[tuple[int, str]] = []
            teardown_calls: list[str] = []
            out = gate.confirm(
                "ISSUE-17",
                ConfirmProof(kind="pr_comment", confirmed_at=t_after, author_login="alice", comment_body="我测过了"),
                pr_fetcher=lambda: self._base_pr(sha1),
                worktree_checker=lambda _s: None,
                unresolved_reviews_fn=lambda: 0,
                overlap_retest_fn=lambda _r: sha2,
                merger_fn=lambda pr_num, s: merged_calls.append((pr_num, s)),
                teardown_fn=lambda rec: teardown_calls.append(rec["issue"]),
            )
            self.assertTrue(out["merged"])
            self.assertEqual(merged_calls, [(42, sha2)])
            self.assertEqual(teardown_calls, ["ISSUE-17"])
            self.assertIsNone(store.load_pending("ISSUE-17"))

            # Live lock rejects concurrent confirm
            gate.prepare("ISSUE-18", self._base_pr(sha1, body="Fixes ISSUE-18"), self._base_wt(sha1), lambda: True, now=t0)
            live = store.locks_dir / "ISSUE-18"
            live.mkdir(parents=True, exist_ok=True)
            (live / "pid").write_text(str(os.getpid()), encoding="utf-8")
            with self.assertRaises(GateBlocked):
                gate.confirm(
                    "ISSUE-18",
                    ConfirmProof(kind="terminal_tty", confirmed_at=t_after, is_tty=True, terminal_input="我测过了"),
                    pr_fetcher=lambda: self._base_pr(sha1),
                    worktree_checker=lambda _s: None,
                    unresolved_reviews_fn=lambda: 0,
                    overlap_retest_fn=lambda _r: None,
                    merger_fn=lambda _n, _s: None,
                    teardown_fn=lambda _r: None,
                )

    def test_longline_subtask_vs_inactive_longline(self) -> None:
        sha = "c" * 40
        with tempfile.TemporaryDirectory() as td:
            gate = MergeGate(PendingStore(Path(td)), owner_tracker_id="human-1", owner_github_login="alice")
            ok = gate.prepare(
                "ISSUE-21",
                self._base_pr(sha, base="long/issue-10", body="Fixes ISSUE-21"),
                self._base_wt(sha, base="long/issue-10"),
                checks_runner=lambda: True,
                active_longlines={"long/issue-10"},
            )
            self.assertEqual(ok["status"], "longline_authorized")

            with self.assertRaises(GateBlocked):
                gate.prepare(
                    "ISSUE-22",
                    self._base_pr(sha, base="long/issue-99", body="Fixes ISSUE-22"),
                    self._base_wt(sha, base="long/issue-99"),
                    checks_runner=lambda: True,
                    active_longlines={"long/issue-10"},
                )

    def test_review_bounce_circuit_breaker_and_reset(self) -> None:
        sha = "d" * 40
        with tempfile.TemporaryDirectory() as td:
            store = PendingStore(Path(td))
            gate = MergeGate(
                store,
                owner_tracker_id="human-1",
                owner_github_login="alice",
                max_review_bounces=2,
            )
            gate.prepare("ISSUE-30", self._base_pr(sha, body="Fixes ISSUE-30"), self._base_wt(sha), lambda: True)

            # Bounce 1 & 2 -> return to in_progress with fresh_session_required=True
            b1 = gate.apply_review_verdict("ISSUE-30", actor_role="reviewer", verdict="changes_requested")
            self.assertEqual(b1["stage"], "in_progress")
            self.assertEqual(b1["review_bounces"], 1)
            self.assertTrue(b1["fresh_session_required"])
            self.assertFalse(b1["circuit_broken"])

            gate.prepare("ISSUE-30", self._base_pr(sha, body="Fixes ISSUE-30"), self._base_wt(sha), lambda: True)
            b2 = gate.apply_review_verdict("ISSUE-30", actor_role="reviewer", verdict="changes_requested")
            self.assertEqual(b2["stage"], "in_progress")
            self.assertEqual(b2["review_bounces"], 2)
            self.assertTrue(b2["fresh_session_required"])
            self.assertFalse(b2["circuit_broken"])

            # Bounce 3 (N+1) -> circuit breaker trips to needs_human
            gate.prepare("ISSUE-30", self._base_pr(sha, body="Fixes ISSUE-30"), self._base_wt(sha), lambda: True)
            b3 = gate.apply_review_verdict("ISSUE-30", actor_role="reviewer", verdict="changes_requested")
            self.assertEqual(b3["stage"], "needs_human")
            self.assertEqual(b3["review_bounces"], 3)
            self.assertTrue(b3["circuit_broken"])
            self.assertFalse(b3["fresh_session_required"])

            # Human replies -> reset_review_bounces clears counter and breaker
            reset = gate.reset_review_bounces("ISSUE-30")
            self.assertEqual(reset["stage"], "in_progress")
            self.assertEqual(reset["review_bounces"], 0)
            self.assertFalse(reset["circuit_broken"])

            # Approved clears bounces & circuit_broken
            gate.apply_review_verdict("ISSUE-30", actor_role="reviewer", verdict="changes_requested")
            approved = gate.apply_review_verdict("ISSUE-30", actor_role="reviewer", verdict="approved")
            self.assertEqual(approved["stage"], "in_review")
            self.assertTrue(approved["code_reviewed"])
            self.assertEqual(approved["review_bounces"], 0)
            self.assertFalse(approved["circuit_broken"])

            # max_review_bounces <= 0 disables circuit breaker
            gate_off = MergeGate(store, "human-1", "alice", max_review_bounces=0)
            gate_off.prepare("ISSUE-31", self._base_pr(sha, body="Fixes ISSUE-31"), self._base_wt(sha), lambda: True)
            for idx in range(1, 5):
                rec = gate_off.apply_review_verdict("ISSUE-31", actor_role="reviewer", verdict="changes_requested")
                self.assertEqual(rec["stage"], "in_progress")
                self.assertEqual(rec["review_bounces"], idx)
                self.assertFalse(rec["circuit_broken"])

    def test_skip_review_fast_track_guards_and_honest_flag(self) -> None:
        sha = "e" * 40
        with tempfile.TemporaryDirectory() as td:
            store = PendingStore(Path(td))
            gate = MergeGate(store, owner_tracker_id="human-1", owner_github_login="alice")

            # Cannot skip prepare
            with self.assertRaises(GateBlocked):
                gate.skip_review_to_in_review(
                    "ISSUE-40",
                    pr_fetcher=lambda: self._base_pr(sha, body="Fixes ISSUE-40"),
                    skip_review_granted_by_human=True,
                )

            gate.prepare("ISSUE-40", self._base_pr(sha, body="Fixes ISSUE-40"), self._base_wt(sha), lambda: True)
            # Simulate stale code_reviewed=True from an earlier round
            stale = store.load_pending("ISSUE-40")
            assert stale is not None
            stale["code_reviewed"] = True
            store.save_pending(stale)

            # Without human grant -> blocked
            with self.assertRaises(GateBlocked):
                gate.skip_review_to_in_review(
                    "ISSUE-40",
                    pr_fetcher=lambda: self._base_pr(sha, body="Fixes ISSUE-40"),
                    skip_review_granted_by_human=False,
                )

            # SHA drift -> blocked
            with self.assertRaises(GateBlocked):
                gate.skip_review_to_in_review(
                    "ISSUE-40",
                    pr_fetcher=lambda: self._base_pr("f" * 40, body="Fixes ISSUE-40"),
                    skip_review_granted_by_human=True,
                )

            # Concurrent label revocation / cancellation during recheck -> blocked
            with self.assertRaises(GateBlocked):
                gate.skip_review_to_in_review(
                    "ISSUE-40",
                    pr_fetcher=lambda: self._base_pr(sha, body="Fixes ISSUE-40"),
                    skip_review_granted_by_human=True,
                    latest_state_recheck_fn=lambda: {"skip_review_granted_by_human": False, "cancelled": False},
                )
            with self.assertRaises(GateBlocked):
                gate.skip_review_to_in_review(
                    "ISSUE-40",
                    pr_fetcher=lambda: self._base_pr(sha, body="Fixes ISSUE-40"),
                    skip_review_granted_by_human=True,
                    latest_state_recheck_fn=lambda: {"skip_review_granted_by_human": True, "cancelled": True},
                )

            # Authorized fast-track succeeds and honestly keeps code_reviewed=False
            fast = gate.skip_review_to_in_review(
                "ISSUE-40",
                pr_fetcher=lambda: self._base_pr(sha, body="Fixes ISSUE-40"),
                skip_review_granted_by_human=True,
                latest_state_recheck_fn=lambda: {"skip_review_granted_by_human": True, "cancelled": False},
            )
            self.assertEqual(fast["stage"], "in_review")
            self.assertFalse(fast["code_reviewed"])
            self.assertTrue(fast["skip_review"])

    def test_longline_handoff_gate_and_bounded_context_injection(self) -> None:
        sha = "c" * 40
        with tempfile.TemporaryDirectory() as td:
            gate = MergeGate(PendingStore(Path(td)), owner_tracker_id="human-1", owner_github_login="alice")

            # Explicit handoff_present=False -> Fail-Closed
            with self.assertRaises(GateBlocked):
                gate.prepare(
                    "ISSUE-51",
                    self._base_pr(sha, base="long/issue-10", body="Fixes ISSUE-51"),
                    self._base_wt(sha, base="long/issue-10"),
                    checks_runner=lambda: True,
                    active_longlines={"long/issue-10"},
                    handoff_present=False,
                )

            # require_handoff=True with handoff_present=None -> Fail-Closed
            with self.assertRaises(GateBlocked):
                gate.prepare(
                    "ISSUE-51",
                    self._base_pr(sha, base="long/issue-10", body="Fixes ISSUE-51"),
                    self._base_wt(sha, base="long/issue-10"),
                    checks_runner=lambda: True,
                    active_longlines={"long/issue-10"},
                    require_handoff=True,
                )

            # Sync conflict subtask & explicit skip_handoff_check are exempt
            for kwargs in (
                {"handoff_present": False, "is_sync_conflict": True},
                {"handoff_present": False, "skip_handoff_check": True},
                {"handoff_present": True, "require_handoff": True},
            ):
                res = gate.prepare(
                    "ISSUE-51",
                    self._base_pr(sha, base="long/issue-10", body="Fixes ISSUE-51"),
                    self._base_wt(sha, base="long/issue-10"),
                    checks_runner=lambda: True,
                    active_longlines={"long/issue-10"},
                    **kwargs,
                )
                self.assertEqual(res["status"], "longline_authorized")

        # format_parent_handoffs: excludes self, caps max_items, max_per_item, max_total
        items = [{"issue": f"ISSUE-{i}", "text": f"contract-{i} " + ("x" * 120)} for i in range(1, 12)]
        items.append({"issue": "ISSUE-99", "text": "self-should-be-excluded"})
        out = format_parent_handoffs(items, current_issue="issue-99", max_items=4, max_per_item=40, max_total=120)
        self.assertNotIn("ISSUE-99", out)
        self.assertNotIn("ISSUE-1\n", out)
        self.assertIn("ISSUE-8", out)
        self.assertLessEqual(len(out), 120)
        for block in out.split("\n\n"):
            body = block.split("\n", 1)[1]
            self.assertLessEqual(len(body), 40)

    def test_agent_test_single_platform_routing_and_three_state_verdicts(self) -> None:
        # Routing: single platform ok, pure backend returns None, mixed iOS+Web blocked
        self.assertEqual(route_ui_test_platform(["apps/web/src/App.tsx", "README.md"]), "web")
        self.assertEqual(route_ui_test_platform(["apps/ios/Views/HomeView.swift"]), "ios")
        self.assertIsNone(route_ui_test_platform(["services/api/main.py", "docs/arch.md"]))
        with self.assertRaises(GateBlocked):
            route_ui_test_platform(["apps/web/src/App.tsx", "apps/ios/App.swift"])

        sha = "9" * 40
        with tempfile.TemporaryDirectory() as td:
            store = PendingStore(Path(td))
            gate = MergeGate(
                store,
                owner_tracker_id="human-1",
                owner_github_login="alice",
                max_test_bounces=2,
            )

            # 1. agent_review remains strictly two-state (rejects handoff_human)
            gate.prepare("ISSUE-60", self._base_pr(sha, body="Fixes ISSUE-60"), self._base_wt(sha), lambda: True)
            with self.assertRaises(GateBlocked):
                gate.apply_review_verdict("ISSUE-60", actor_role="reviewer", verdict="handoff_human")

            # Invalid / dual platform rejected on review -> test transition
            with self.assertRaises(GateBlocked):
                gate.apply_review_verdict(
                    "ISSUE-60", actor_role="reviewer", verdict="approved", ui_test_platform="ios,web"
                )

            # Approved with single target platform routes to agent_test
            staged = gate.apply_review_verdict(
                "ISSUE-60", actor_role="reviewer", verdict="approved", ui_test_platform="web"
            )
            self.assertEqual(staged["stage"], "agent_test")
            self.assertEqual(staged["test_platform"], "web")

            # Non-tester role & wrong platform blocked
            with self.assertRaises(GateBlocked):
                gate.apply_test_verdict("ISSUE-60", actor_role="reviewer", verdict="approved", platform="web")
            with self.assertRaises(GateBlocked):
                gate.apply_test_verdict("ISSUE-60", actor_role="tester", verdict="approved", platform="ios")

            # approved -> in_review with platform recorded as passed
            passed = gate.apply_test_verdict("ISSUE-60", actor_role="tester", verdict="approved", platform="web")
            self.assertEqual(passed["stage"], "in_review")
            self.assertEqual(passed["test_passed_platforms"], ["web"])
            self.assertFalse(passed["needs_human_test"])

            # 2. handoff_human -> in_review with needs_human_test=True and NO fake-green pass mark
            gate.prepare("ISSUE-61", self._base_pr(sha, body="Fixes ISSUE-61"), self._base_wt(sha), lambda: True)
            gate.apply_review_verdict("ISSUE-61", actor_role="reviewer", verdict="approved", ui_test_platform="ios")
            handoff = gate.apply_test_verdict(
                "ISSUE-61",
                actor_role="tester",
                verdict="handoff_human",
                platform="ios",
                reason="仅涉及系统支付真机弹窗，无法自动化实测",
            )
            self.assertEqual(handoff["stage"], "in_review")
            self.assertTrue(handoff["needs_human_test"])
            self.assertEqual(handoff["test_passed_platforms"], [])

            # 3. changes_requested increments test_bounces and trips circuit breaker on 3rd bounce
            gate.prepare("ISSUE-62", self._base_pr(sha, body="Fixes ISSUE-62"), self._base_wt(sha), lambda: True)
            for expected_bounce in (1, 2):
                gate.apply_review_verdict("ISSUE-62", actor_role="reviewer", verdict="approved", ui_test_platform="web")
                res = gate.apply_test_verdict("ISSUE-62", actor_role="tester", verdict="changes_requested", platform="web")
                self.assertEqual(res["stage"], "in_progress")
                self.assertEqual(res["test_bounces"], expected_bounce)
                self.assertFalse(res["code_reviewed"])
                self.assertTrue(res["fresh_session_required"])
                self.assertFalse(res["test_circuit_broken"])
                # Re-prepare persists test_bounces across rework rounds
                prep = gate.prepare("ISSUE-62", self._base_pr(sha, body="Fixes ISSUE-62"), self._base_wt(sha), lambda: True)
                self.assertEqual(prep["record"]["test_bounces"], expected_bounce)

            gate.apply_review_verdict("ISSUE-62", actor_role="reviewer", verdict="approved", ui_test_platform="web")
            tripped = gate.apply_test_verdict("ISSUE-62", actor_role="tester", verdict="changes_requested", platform="web")
            self.assertEqual(tripped["stage"], "needs_human")
            self.assertEqual(tripped["test_bounces"], 3)
            self.assertTrue(tripped["test_circuit_broken"])

            reset = gate.reset_test_bounces("ISSUE-62")
            self.assertEqual(reset["stage"], "in_progress")
            self.assertEqual(reset["test_bounces"], 0)
            self.assertFalse(reset["test_circuit_broken"])


if __name__ == "__main__":
    unittest.main()
