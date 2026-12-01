"""Unit tests for client_env_contract (Tailscale URL binding, live probe & zip artifact verification)."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))

from client_env_contract import (  # noqa: E402
    ContractError,
    derive_tailscale_public_url,
    inspect_zip_artifact,
    resolve_contract,
    verify_artifact,
    verify_live_environment,
)


def _sample_manifest(mode: str = "remote") -> dict:
    if mode == "local":
        return {"client": {"version": 1, "mode": "local", "backend_not_applicable": "纯本地离线工具"}}
    return {
        "tailscale": {"external_port_offset": 10000},
        "client": {
            "version": 1,
            "mode": "remote",
            "backend": {
                "health_path": "/api/harness/identity",
                "identity": {"commit": "commit", "instance": ["pid", "started_at"]},
            },
        },
    }


def _sample_snapshot(same_source: bool = False) -> dict:
    return {
        "mode": "isolated-copy",
        "clone_id": "acme-live" if same_source else "acme-issue-17-clone",
        "source_id": "acme-live",
        "database_id": "acme_test_issue_17",
        "snapshot": {
            "sha256": "a" * 64,
            "captured_at": "2026-12-01T14:00:00+08:00",
        },
    }


class ClientEnvContractTests(unittest.TestCase):
    def test_tailscale_url_derivation(self) -> None:
        self.assertEqual(
            derive_tailscale_public_url("dev-box.example.ts.net", 41709),
            "https://dev-box.example.ts.net:51709",
        )
        with self.assertRaises(ContractError):
            derive_tailscale_public_url("https://bad-host", 41709)
        with self.assertRaises(ContractError):
            derive_tailscale_public_url("dev-box.example.ts.net", 60000)  # 70000 > 65535

    def test_resolve_and_verify_live_environment(self) -> None:
        sha = "c" * 40
        now = dt.datetime(2026, 12, 1, 15, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "wt"
            main = Path(td) / "main"
            root.mkdir()
            main.mkdir()
            ident = {"real_root": str(root), "main_root": str(main), "issue": "ISSUE-17", "port": 43101}

            contract = resolve_contract(
                root,
                ident,
                _sample_manifest("remote"),
                _sample_snapshot(),
                sha,
                "dev-box.example.ts.net",
                slot_registry_port=43101,
                now=now,
            )
            self.assertEqual(contract["public_url"], "https://dev-box.example.ts.net:53101")

            # Reject slot registry mismatch
            with self.assertRaises(ContractError):
                resolve_contract(
                    root, ident, _sample_manifest("remote"), _sample_snapshot(), sha, "dev-box.example.ts.net",
                    slot_registry_port=43102, now=now,
                )

            # Reject production DB mistaken as clone
            with self.assertRaises(ContractError):
                resolve_contract(
                    root, ident, _sample_manifest("remote"), _sample_snapshot(same_source=True), sha,
                    "dev-box.example.ts.net", now=now,
                )

            # Live verification across local + Tailscale public route with matching instance
            shared_identity = {"commit": sha[:12], "pid": 4242, "started_at": "2026-12-01T14:55:00+08:00"}
            good_db = {
                "read_only": True,
                "clone_id": "acme-issue-17-clone",
                "source_id": "acme-live",
                "database_id": "acme_test_issue_17",
                "snapshot_sha256": "a" * 64,
            }
            verified = verify_live_environment(
                contract,
                sha,
                health_fetcher=lambda _url: dict(shared_identity),
                db_probe=lambda: dict(good_db),
                now=now + dt.timedelta(minutes=5),
            )
            self.assertEqual(verified["fingerprint"], contract["fingerprint"])
            self.assertEqual(verified["verification"]["public"]["url"], "https://dev-box.example.ts.net:53101")

            # Public route pointing to another PID/instance must fail
            def mismatched_fetcher(url: str) -> dict:
                if "53101" in url:
                    return {**shared_identity, "pid": 9999}
                return dict(shared_identity)

            with self.assertRaises(ContractError):
                verify_live_environment(contract, sha, mismatched_fetcher, lambda: dict(good_db), now=now)

            # Non-read-only DB probe fails
            with self.assertRaises(ContractError):
                verify_live_environment(
                    contract, sha, lambda _u: dict(shared_identity), lambda: {**good_db, "read_only": False}, now=now
                )

            # Expired TTL fails
            with self.assertRaises(ContractError):
                verify_live_environment(
                    contract, sha, lambda _u: dict(shared_identity), lambda: dict(good_db),
                    max_age_seconds=60, now=now + dt.timedelta(minutes=10),
                )

    def test_verify_zip_artifact_tailscale_binding_and_anti_toctou(self) -> None:
        sha = "d" * 40
        now = dt.datetime(2026, 12, 1, 16, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "wt"
            main = Path(td) / "main"
            root.mkdir()
            main.mkdir()
            ident = {"real_root": str(root), "main_root": str(main), "issue": "ISSUE-17", "port": 43109}
            contract = resolve_contract(
                root, ident, _sample_manifest("remote"), _sample_snapshot(), sha, "dev-box.example.ts.net", now=now
            )

            ipa = Path(td) / "acme-issue-17.ipa"
            with zipfile.ZipFile(ipa, "w") as zf:
                zf.writestr(
                    "Payload/App.app/runtime-config.json",
                    json.dumps({"build_commit": sha, "api_url": "https://dev-box.example.ts.net:53109"}),
                )

            live_ok = {
                "fingerprint": contract["fingerprint"],
                "verification": {"verified_at": now.isoformat()},
            }
            ev = verify_artifact(contract, "ios", ipa, inspect_zip_artifact, lambda: live_ok)
            self.assertEqual(ev["api_url"], "https://dev-box.example.ts.net:53109")

            # Wrong API URL (e.g., pointing to production or wrong worktree port) fails
            bad_ipa = Path(td) / "acme-wrong-url.ipa"
            with zipfile.ZipFile(bad_ipa, "w") as zf:
                zf.writestr(
                    "Payload/App.app/runtime-config.json",
                    json.dumps({"build_commit": sha, "api_url": "https://api.acme-app.example.invalid"}),
                )
            with self.assertRaises(ContractError):
                verify_artifact(contract, "ios", bad_ipa, inspect_zip_artifact, lambda: live_ok)

            # Mutating the artifact file mid-verification triggers TOCTOU guard
            def mutating_live_verifier() -> dict:
                ipa.write_bytes(b"tampered")
                return live_ok

            with self.assertRaises(ContractError):
                verify_artifact(contract, "ios", ipa, inspect_zip_artifact, mutating_live_verifier)

    def test_local_mode_contract(self) -> None:
        sha = "e" * 40
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "wt"
            main = Path(td) / "main"
            root.mkdir()
            main.mkdir()
            ident = {"real_root": str(root), "main_root": str(main), "issue": "ISSUE-3"}
            contract = resolve_contract(
                root, ident, _sample_manifest("local"), None, sha, "dev-box.example.ts.net"
            )
            self.assertEqual(contract["mode"], "local")
            verified = verify_live_environment(contract, sha, lambda _u: {}, lambda: {})
            self.assertEqual(verified["verification"]["mode"], "local")


if __name__ == "__main__":
    unittest.main()
