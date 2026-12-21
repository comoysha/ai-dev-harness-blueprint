"""Unit tests for scripts/privacy_guard.py."""

from __future__ import annotations

import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import privacy_guard  # noqa: E402


class PrivacyGuardTests(unittest.TestCase):
    def _write(self, root: Path, rel: str, content: str) -> Path:
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def test_allows_sanitized_placeholders_and_own_repo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._write(
                root,
                "docs/sample.md",
                "\n".join(
                    [
                        "https://dev-box.example.ts.net:51709",
                        "https://your-mac.ts.net:4100",
                        "https://example.ts.net",
                        "/Users/developer/acme-app",
                        "/Users/your-user/projects",
                        "/Users/username/work",
                        "/Users/example/demo",
                        "/Users/<user>/repo",
                        "/Users/<name>/repo",
                        "alice@example.com",
                        "bob@example.org",
                        "bot@example.invalid",
                        "12345+dev@users.noreply.github.com",
                        "https://github.com/comoysha/ai-dev-harness-blueprint",
                        "Copyright (c) 2026 comoysha",
                        "CIDR docs: 100.64.0.0/10 and 192.168.0.0/16",
                        "Version 100.64.0 and local 127.0.0.1:8080",
                    ]
                ),
            )
            findings = privacy_guard.scan_repository(root, include_runtime_user=False)
            self.assertEqual(findings, [])

    def test_blocks_tailscale_domains_and_private_ips(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._write(
                root,
                "bad.md",
                "\n".join(
                    [
                        "host: https://private-box." + "tailnet123." + "ts.net:8443",
                        "cgnat: " + "100.64." + "12.34",
                        "cgnat_hi: " + "100.127." + "255.1",
                        "lan: " + "192.168." + "1.42",
                    ]
                ),
            )
            findings = privacy_guard.scan_repository(root, include_runtime_user=False)
            rules = [f.rule for f in findings]
            self.assertIn("tailscale-domain", rules)
            self.assertEqual(rules.count("tailscale-ip"), 2)
            self.assertIn("lan-ip", rules)

    def test_blocks_real_user_paths_and_emails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._write(
                root,
                "profile.md",
                "\n".join(
                    [
                        "path=" + "/Users/" + "realperson/secret-proj",
                        "email=" + "person@" + "gmail.com",
                    ]
                ),
            )
            findings = privacy_guard.scan_repository(root, include_runtime_user=False)
            rules = [f.rule for f in findings]
            self.assertIn("local-user-path", rules)
            self.assertIn("personal-email", rules)

    def test_blocks_secret_patterns(self) -> None:
        fake_sk = "sk-" + "A" * 24
        fake_ghp = "ghp_" + "b" * 24
        fake_gho = "gho_" + "c" * 24
        fake_pat = "github_pat_" + "d" * 24
        fake_akia = "AKIA" + "0123456789ABCDEF"
        fake_xox = "xoxb-" + "123456-789012"
        fake_pem = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._write(
                root,
                "leaks.env.example",
                "\n".join([fake_sk, fake_ghp, fake_gho, fake_pat, fake_akia, fake_xox, fake_pem]),
            )
            findings = privacy_guard.scan_repository(root, include_runtime_user=False)
            rules = {f.rule for f in findings}
            self.assertEqual(
                rules,
                {
                    "api-key-sk",
                    "github-token",
                    "aws-access-key",
                    "slack-token",
                    "private-key-header",
                },
            )

    def test_blocks_owner_other_repo_and_extra_words_sources(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._write(root, ".privacy_words.local", "# comment\ninternal_codename\n内部测试产品\n")
            self._write(
                root,
                "notes.md",
                "\n".join(
                    [
                        "See https://github.com/" + "comoysha" + "/other-private-repo",
                        "Mention INTERNAL_CODENAME here",
                        "产品代号：内部测试产品",
                        "环境变量敏感词：secret_brand_xyz",
                    ]
                ),
            )
            with mock.patch.dict(os.environ, {"PRIVACY_GUARD_EXTRA_WORDS": "secret_brand_xyz"}):
                findings = privacy_guard.scan_repository(root, include_runtime_user=False)
            rules = [f.rule for f in findings]
            self.assertIn("owner-private-repo", rules)
            self.assertEqual(rules.count("extra-private-word"), 3)

    def test_skips_ignored_dirs_and_binaries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._write(root, ".git/config", "email=" + "bad@" + "gmail.com\n")
            self._write(root, "node_modules/pkg/index.js", "192.168." + "10.20\n")
            self._write(root, "__pycache__/junk.txt", "/Users/" + "realperson/x\n")
            self._write(root, ".dev-platform-workspace.json", '{"ip":"' + "100.64." + '0.1"}\n')
            img = root / "assets" / "arch.png"
            img.parent.mkdir(parents=True, exist_ok=True)
            img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"192.168." + b"1.1")
            findings = privacy_guard.scan_repository(root, include_runtime_user=False)
            self.assertEqual(findings, [])

    def test_no_emoji_option_detects_emoji_in_target_files_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._write(root, "README.md", "# Clean Header\n\nNo emoji here.\n")
            self._write(root, "docs/diagram.html", "<div>Status: \U0001F680 Launch</div>\n")
            self._write(root, "notes.txt", "Allowed outside glob: \u2705\n")

            ok_rc = privacy_guard.main(["--root", str(root), "--no-runtime-user", "--no-emoji", "README.md"])
            self.assertEqual(ok_rc, 0)

            bad_rc = privacy_guard.main(
                ["--root", str(root), "--no-runtime-user", "--no-emoji", "README.md", "docs/*.html"]
            )
            self.assertEqual(bad_rc, 1)

    def test_readme_no_mermaid_no_emoji_and_valid_local_links(self) -> None:
        readme_path = REPO_ROOT / "README.md"
        text = readme_path.read_text(encoding="utf-8")

        self.assertIsNone(
            re.search(r"```mermaid\b", text, re.IGNORECASE),
            "README.md 禁止使用 Mermaid 代码块，请改用 HTML 渲染的亮/暗双主题 2x PNG",
        )

        presentation_files = [
            "README.md",
            "docs/diagrams/01-harness-overview.html",
            "docs/diagrams/02-anti-polling-and-hooks.html",
            "docs/diagrams/03-runtime-and-build-pool.html",
        ]
        for rel in presentation_files:
            self.assertTrue((REPO_ROOT / rel).is_file(), f"缺少展示文件: {rel}")

        emoji_findings = privacy_guard.scan_no_emoji(REPO_ROOT, presentation_files)
        self.assertEqual(emoji_findings, [], f"检测到禁止的 Emoji: {emoji_findings}")

        # Strip fenced code blocks before checking Markdown links to avoid false matches
        prose = re.sub(r"```.*?```", "", text, flags=re.DOTALL)

        # Markdown links: [text](target)
        targets: list[str] = []
        for match in re.finditer(r"!?\[[^\]]*\]\(([^)\s]+)\)", prose):
            targets.append(match.group(1))
        # HTML <img src="..."> and <source srcset="...">
        for match in re.finditer(r'\b(?:src|srcset)=["\']([^"\']+)["\']', prose):
            targets.append(match.group(1))

        self.assertGreater(len(targets), 20, "README.md 本地相对链接/图片引用数量异常偏少")

        missing: list[str] = []
        for raw in targets:
            if raw.startswith(("http://", "https://", "mailto:", "#")):
                continue
            rel_part = raw.split("#", 1)[0].split("?", 1)[0]
            if not rel_part:
                continue
            resolved = (REPO_ROOT / rel_part).resolve()
            if not resolved.exists():
                missing.append(raw)

        self.assertEqual(missing, [], f"README.md 存在失效的本地相对链接或图片路径: {missing}")

        expected_assets = [
            "docs/assets/01-harness-overview-light.png",
            "docs/assets/01-harness-overview-dark.png",
            "docs/assets/02-anti-polling-and-hooks-light.png",
            "docs/assets/02-anti-polling-and-hooks-dark.png",
            "docs/assets/03-runtime-and-build-pool-light.png",
            "docs/assets/03-runtime-and-build-pool-dark.png",
        ]
        for asset in expected_assets:
            self.assertIn(asset, text, f"README.md 未嵌入架构配图: {asset}")
            self.assertTrue((REPO_ROOT / asset).is_file(), f"缺少架构配图文件: {asset}")


if __name__ == "__main__":
    unittest.main()
