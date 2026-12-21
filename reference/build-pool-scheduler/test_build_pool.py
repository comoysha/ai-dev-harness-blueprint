"""Unit tests for build-pool-scheduler."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from build_pool import (  # noqa: E402
    BuildError,
    BuildNode,
    BuildPoolScheduler,
    NodeProbe,
    ResourceBlocked,
    StreamLogRedactor,
    compute_cache_key,
    format_build_error,
)


class BuildPoolTests(unittest.TestCase):
    def _nodes(self) -> list[BuildNode]:
        return [
            BuildNode(
                node_id="node-fast",
                transport="ssh",
                ssh_target="node-fast-ssh",
                capabilities=frozenset({"ios", "android"}),
                min_free_mb=4096,
            ),
            BuildNode(
                node_id="node-mac",
                transport="local",
                capabilities=frozenset({"ios"}),
                min_free_mb=2048,
            ),
        ]

    def test_auto_priority_overflow_and_dual_layer_backpressure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "pool-cooldowns.json"
            sched = BuildPoolScheduler(self._nodes(), cooldown_seconds=900.0, state_path=state_path)

            # node-fast lacks memory -> marked ResourceBlocked (15m cooldown) and overflows to node-mac
            probes = {
                "node-fast": NodeProbe(online=True, free_mb=1024),
                "node-mac": NodeProbe(online=True, free_mb=4096),
            }
            picked = sched.select_node("ios", probe_headroom=lambda n: probes[n.node_id], now=1000.0)
            self.assertEqual(picked.node_id, "node-mac")
            self.assertTrue(sched.is_in_cooldown("node-fast", now=1200.0))

            # Even if node-fast recovers memory at t=1200, cooldown skips it without re-probing
            probed: list[str] = []

            def _probe_track(n: BuildNode) -> NodeProbe:
                probed.append(n.node_id)
                return NodeProbe(online=True, free_mb=8192)

            picked2 = sched.select_node("ios", probe_headroom=_probe_track, now=1200.0)
            self.assertEqual(picked2.node_id, "node-mac")
            self.assertEqual(probed, ["node-mac"])

            # After 15m (900s) expires, node-fast is selected first again
            picked3 = sched.select_node("ios", probe_headroom=lambda _n: NodeProbe(True, 8192), now=1901.0)
            self.assertEqual(picked3.node_id, "node-fast")

            # Transport command construction
            self.assertEqual(picked3.build_command(["xcodebuild", "-version"])[0], "ssh")
            self.assertEqual(picked.build_command(["xcodebuild", "-version"]), ["xcodebuild", "-version"])

    def test_locked_mode_fails_closed_when_offline_or_missing_capability(self) -> None:
        sched = BuildPoolScheduler(self._nodes())

        # Offline locked node -> BuildError (does NOT overflow to node-mac)
        with self.assertRaises(BuildError):
            sched.select_node(
                "ios",
                schedule_mode="locked",
                locked_node_id="node-fast",
                probe_headroom=lambda _n: NodeProbe(online=False, free_mb=0, reason="ssh timeout"),
            )

        # Missing capability -> BuildError
        with self.assertRaises(BuildError):
            sched.select_node(
                "android",
                schedule_mode="locked",
                locked_node_id="node-mac",
                probe_headroom=lambda _n: NodeProbe(online=True, free_mb=8192),
            )

        # All nodes low memory -> ResourceBlocked
        with self.assertRaises(ResourceBlocked):
            sched.select_node(
                "ios",
                schedule_mode="auto",
                probe_headroom=lambda _n: NodeProbe(online=True, free_mb=128),
            )

    def test_cache_key_dirty_cache_single_clean_retry_and_failure(self) -> None:
        k1 = compute_cache_key("acme-app", "production-ipa", "abc123")
        k2 = compute_cache_key("acme-app", "production-ipa", "abc123")
        k3 = compute_cache_key("acme-app", "production-ipa", "def456")
        self.assertEqual(k1, k2)
        self.assertNotEqual(k1, k3)

        sched = BuildPoolScheduler(self._nodes())
        node = self._nodes()[0]
        invalidated: list[str] = []
        attempts: list[bool] = []
        secret_token = "DUMMY_TEAM_SECRET_9876"

        def _dirty_then_ok(_n: BuildNode, _key: str, clean: bool) -> tuple[int, list[str], bool]:
            attempts.append(clean)
            if not clean:
                return (1, ["stale module map token=", secret_token[:8], secret_token[8:], "\n"], True)
            return (0, ["clean build succeeded\n"], False)

        outcome = sched.execute_with_cache_retry(
            node=node,
            repo_id="acme-app",
            recipe_name="production-ipa",
            toolchain_sha256="abc123",
            approved_inputs={"SIGNING_SECRET": secret_token},
            runner=_dirty_then_ok,
            invalidate_cache=lambda k: invalidated.append(k),
        )
        self.assertTrue(outcome.clean_retry_used)
        self.assertEqual(attempts, [False, True])
        self.assertEqual(invalidated, [k1])
        self.assertNotIn(secret_token, outcome.redacted_logs)
        self.assertIn("[REDACTED]", outcome.redacted_logs)

        # Second failure after clean retry -> BuildError with single-line redacted summary
        with self.assertRaises(BuildError) as ctx:
            sched.execute_with_cache_retry(
                node=node,
                repo_id="acme-app",
                recipe_name="production-ipa",
                toolchain_sha256="abc123",
                approved_inputs={"SIGNING_SECRET": secret_token},
                runner=lambda _n, _k, _c: (1, ["line1\nerr ", secret_token, "\nline3"], True),
                invalidate_cache=lambda k: invalidated.append(k),
            )
        err_msg = str(ctx.exception)
        self.assertNotIn(secret_token, err_msg)
        self.assertNotIn("\n", err_msg)
        self.assertIn("[REDACTED]", err_msg)

    def test_stream_log_redactor_handles_chunk_boundaries(self) -> None:
        secret = "SUPER_PRIVATE_VALUE_42"
        redactor = StreamLogRedactor({"CERT_PASS": secret})
        parts = [
            redactor.feed("prefix " + secret[:7]),
            redactor.feed(secret[7:15]),
            redactor.feed(secret[15:] + " suffix"),
            redactor.flush(),
        ]
        combined = "".join(parts)
        self.assertEqual(combined, "prefix [REDACTED] suffix")

        summary = format_build_error(f"fail\n  with {secret}\n" + ("x" * 300), {"CERT_PASS": secret}, max_len=80)
        self.assertNotIn(secret, summary)
        self.assertNotIn("\n", summary)
        self.assertLessEqual(len(summary), 80)


if __name__ == "__main__":
    unittest.main()
