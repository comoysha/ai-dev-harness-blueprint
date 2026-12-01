"""Unit tests for change_impact_router (test routing, diff reviews & Fail-Closed package planning)."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from change_impact_router import (  # noqa: E402
    RouterError,
    classify_platform_impact,
    is_check_path,
    parse_pr_declarations,
    plan_branch_packages,
    route_tests,
    verify_impact_reviews,
)


def _sample_manifest() -> dict:
    return {
        "tests": {
            "pattern": r"^tests/.*_test\.py$|^tests/.*/test_.*\.py$",
            "always": ["tests/structure_test.py"],
            "related": [
                {"match": r"^services/([^/]+)/", "tests": [r"tests/services/test_\1.py"]},
            ],
            "platforms": {
                "ios": {"related": [{"match": r"^apps/ios/", "tests": ["tests/mobile/test_ios.py"]}]},
            },
        },
        "platform_impact": {
            "runtime_paths": r"^(shared/contracts/|api/v1/schema\.json$)",
            "web_paths": r"^apps/web/",
            "check_paths": r"^(tests/|scripts/dev/.*_check\.py$)",
            "shared_paths": r"^(shared/|api/|package\.json$)",
            "platforms": {
                "ios": {"paths": r"^apps/ios/"},
                "android": {"paths": r"^apps/android/"},
            },
        },
    }


class ChangeImpactRouterTests(unittest.TestCase):
    def test_route_tests_layers_and_filtering(self) -> None:
        manifest = _sample_manifest()
        existing = {
            "tests/structure_test.py",
            "tests/services/test_billing.py",
            "tests/mobile/test_ios.py",
            "tests/utils/test_worktree.py",
            "tests/core/test_alpha.py",
        }
        routed = route_tests(
            [
                "services/billing/invoice.py",
                "apps/ios/App.swift",
                "pkg/worktree/_common.sh",
                "tests/core/test_alpha.py",
                "services/missing/ghost.py",  # rule points to non-existent file -> filtered
            ],
            manifest,
            existing_files=existing,
        )
        self.assertEqual(
            set(routed.keys()),
            {
                "tests/services/test_billing.py",
                "tests/mobile/test_ios.py",
                "tests/utils/test_worktree.py",
                "tests/core/test_alpha.py",
                "tests/structure_test.py",
            },
        )

    def test_is_check_path_rejects_build_scripts(self) -> None:
        self.assertTrue(is_check_path("scripts/dev/verify_check.py"))
        self.assertTrue(is_check_path("tests/unit/test_foo.py"))
        self.assertFalse(is_check_path("scripts/dev/publish_ios_test_build.sh"))
        self.assertFalse(is_check_path("scripts/dev/signing_helper.py"))

    def test_verify_impact_reviews_detects_hash_drift(self) -> None:
        blobs = {
            ("base", "shared/web_only.ts"): "h1",
            ("head", "shared/web_only.ts"): "h2",
        }
        ok = verify_impact_reviews(
            [{"path": "shared/web_only.ts", "kind": "web", "reason": "仅网页导出调用", "base_sha256": "h1", "head_sha256": "h2"}],
            lambda ref, path: blobs.get((ref, path)),
            "base",
            "head",
        )
        self.assertEqual(ok["shared/web_only.ts"]["kind"], "web")

        with self.assertRaises(RouterError):
            verify_impact_reviews(
                [{"path": "shared/web_only.ts", "kind": "web", "reason": "仅网页导出调用", "base_sha256": "h1", "head_sha256": "stale"}],
                lambda ref, path: blobs.get((ref, path)),
                "base",
                "head",
            )

    def test_classification_precedence_and_non_exemptible_paths(self) -> None:
        manifest = _sample_manifest()
        # Native & runtime_paths cannot be exempted even if an impact review says "web"
        fake_reviews = {
            "apps/ios/View.swift": {"kind": "web", "reason": "试图豁免原生代码"},
            "shared/contracts/user.ts": {"kind": "web", "reason": "试图豁免公共契约"},
            "shared/web_helper.ts": {"kind": "web", "reason": "仅网页调用"},
        }
        res = classify_platform_impact(
            ["README.md", "apps/ios/View.swift", "shared/contracts/user.ts", "shared/web_helper.ts"],
            manifest,
            verified_reviews=fake_reviews,
        )
        self.assertEqual(set(res["platforms"]), {"ios", "android"})
        by_file = {r["file"]: r for r in res["files"]}
        self.assertEqual(by_file["README.md"]["kind"], "docs")
        self.assertEqual(by_file["apps/ios/View.swift"]["kind"], "runtime")
        self.assertEqual(by_file["shared/contracts/user.ts"]["kind"], "runtime")
        self.assertEqual(by_file["shared/web_helper.ts"]["kind"], "web")

    def test_parse_pr_declarations_and_fail_closed_planning(self) -> None:
        manifest = _sample_manifest()
        pr_body = (
            "Fixes ISSUE-17\n"
            "- **分支测试包**：ios、android\n"
            "合并后打包：ios\n"
            "合并后部署：不要\n"
            "正文顺便提到 分支测试包：mac 不应被识别。\n"
        )
        parsed = parse_pr_declarations(pr_body)
        self.assertEqual(parsed["branch_packages"], ["ios", "android"])
        self.assertEqual(parsed["after_merge_packages"], ["ios"])
        self.assertEqual(parsed["deploy"], "skip")

        # Matching declaration succeeds
        plan_ok = plan_branch_packages(["shared/contracts/api.ts"], pr_body, manifest)
        self.assertEqual(plan_ok["branch_conflicts"], [])
        self.assertEqual(plan_ok["branch_platforms"], ["android", "ios"])

        # Writing "无" when ios code changed -> Fail-Closed conflict
        plan_missing = plan_branch_packages(["apps/ios/Home.swift"], "Fixes ISSUE-17\n分支测试包：无\n", manifest)
        self.assertTrue(plan_missing["branch_conflicts"])
        self.assertEqual(plan_missing["branch_platforms"], [])

        # Unknown platform -> Fail-Closed conflict
        plan_unknown = plan_branch_packages(["README.md"], "Fixes ISSUE-17\n分支测试包：symbian\n", manifest)
        self.assertTrue(plan_unknown["branch_conflicts"])
        self.assertEqual(plan_unknown["branch_platforms"], [])

        # Docs-only change with stale mobile declaration -> Fail-Closed conflict
        plan_stale = plan_branch_packages(["docs/guide.md"], "Fixes ISSUE-17\n分支测试包：ios\n", manifest)
        self.assertTrue(plan_stale["branch_conflicts"])
        self.assertEqual(plan_stale["branch_platforms"], [])


if __name__ == "__main__":
    unittest.main()
