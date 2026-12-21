#!/usr/bin/env python3
"""Zero-dependency privacy, secret, and optional emoji guard for public blueprint repos.

Scans tracked/managed text files under a repository root and fails non-zero on:
- Non-allowlisted `*.ts.net` domains
- Tailscale CGNAT (`100.64.0.0/10`) and LAN (`192.168.0.0/16`) IPv4 literals
- Non-allowlisted macOS local user paths (`/Users/<name>`)
- Non-allowlisted email addresses
- Common credential / token / private-key patterns
- Owner GitHub namespace references outside the exact allowlisted repo path
- Runtime-detected local username, untracked `.privacy_words.local`, and
  `PRIVACY_GUARD_EXTRA_WORDS` entries (never committed to the public repo)
- Optional `--no-emoji <file_or_glob...>` check for presentation files
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import fnmatch
import ipaddress
import os
from pathlib import Path
import re
import sys
from typing import Iterable, Sequence


SKIP_DIRS = frozenset(
    {
        ".git",
        "__pycache__",
        ".pytest_cache",
        ".venv",
        "venv",
        "node_modules",
    }
)

SKIP_FILES = frozenset(
    {
        ".git",
        ".DS_Store",
        ".dev-platform-workspace.json",
        ".privacy_words.local",
    }
)

BINARY_EXTENSIONS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".gif",
        ".ico",
        ".pdf",
        ".zip",
        ".tar",
        ".gz",
        ".tgz",
        ".pyc",
        ".pyo",
        ".so",
        ".dylib",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".mp4",
        ".mov",
        ".dmg",
        ".ipa",
        ".apk",
    }
)

ALLOWED_TS_DOMAINS = frozenset(
    {
        "dev-box.example.ts.net",
        "your-mac.ts.net",
        "example.ts.net",
    }
)

ALLOWED_LOCAL_USERS = frozenset(
    {
        "developer",
        "your-user",
        "username",
        "example",
        "<user>",
        "<name>",
    }
)

ALLOWED_EMAIL_DOMAINS = frozenset(
    {
        "example.com",
        "example.org",
        "example.invalid",
        "users.noreply.github.com",
    }
)

ALLOWED_OWNER_REPO = "comoysha/ai-dev-harness-blueprint"
OWNER_HANDLE = "comoysha"

GENERIC_RUNTIME_USERNAMES = frozenset(
    {
        "root",
        "runner",
        "ubuntu",
        "nobody",
        "developer",
        "your-user",
        "username",
        "example",
        "admin",
        "user",
        "guest",
        "test",
        "action",
        "ci",
    }
)

ALLOWED_CIDR_LITERALS = frozenset(
    {
        "100.64.0.0/10",
        "192.168.0.0/16",
    }
)

_TS_DOMAIN_RE = re.compile(r"\b(?:[A-Za-z0-9-]+\.)+ts\.net\b", re.IGNORECASE)
_IPV4_RE = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})(?:/(\d{1,2}))?\b")
_USERS_PATH_RE = re.compile(r"/Users/([^/\s\"'`<>:;,)\]}]+)")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
_OWNER_REPO_RE = re.compile(rf"\b{re.escape(OWNER_HANDLE)}/([A-Za-z0-9_.-]+)")

_TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")
_LAN_192_NET = ipaddress.ip_network("192.168.0.0/16")

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("api-key-sk", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    (
        "github-token",
        re.compile(
            r"\b(?:ghp|gho|ghu|ghs)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b"
        ),
    ),
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    (
        "private-key-header",
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |ENCRYPTED )?PRIVATE KEY-----"),
    ),
)

_EMOJI_RE = re.compile(
    "["
    "\U0001F000-\U0001F02F"
    "\U0001F1E6-\U0001F1FF"
    "\U0001F300-\U0001FAFF"
    "\u231A-\u231B"
    "\u23E9-\u23F3"
    "\u23F8-\u23FA"
    "\u2600-\u26FF"
    "\u2700-\u27BF"
    "\u2B50"
    "\u2B55"
    "\uFE0F"
    "\u200D"
    "]"
)


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    rule: str
    detail: str

    def format(self) -> str:
        return f"{self.path}:{self.line}: [{self.rule}] {self.detail}"


def _parse_extra_words(raw: str) -> list[str]:
    words: list[str] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        for token in re.split(r"[,;]", stripped):
            word = token.strip()
            if word:
                words.append(word)
    return words


def load_extra_words(
    root: Path,
    *,
    extra_words_file: Path | None = None,
    include_runtime_user: bool = True,
) -> list[str]:
    """Load private blocklist terms from runtime env and untracked local files."""
    terms: list[str] = []
    seen: set[str] = set()

    def _add(word: str) -> None:
        cleaned = word.strip()
        if not cleaned:
            return
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            terms.append(cleaned)

    local_file = root / ".privacy_words.local"
    if local_file.is_file():
        for word in _parse_extra_words(local_file.read_text(encoding="utf-8")):
            _add(word)

    if extra_words_file is not None and extra_words_file.is_file():
        for word in _parse_extra_words(extra_words_file.read_text(encoding="utf-8")):
            _add(word)

    env_words = os.environ.get("PRIVACY_GUARD_EXTRA_WORDS", "")
    if env_words:
        for word in _parse_extra_words(env_words):
            _add(word)

    if include_runtime_user:
        for candidate in (os.environ.get("USER", ""), Path.home().name):
            name = candidate.strip()
            if len(name) >= 4 and name.lower() not in GENERIC_RUNTIME_USERNAMES:
                _add(name)

    return terms


def _is_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def _compile_word_pattern(word: str) -> re.Pattern[str]:
    escaped = re.escape(word)
    if _is_cjk(word) or not re.match(r"^[A-Za-z0-9_].*[A-Za-z0-9_]$", word):
        return re.compile(escaped, re.IGNORECASE)
    return re.compile(rf"(?<![A-Za-z0-9_]){escaped}(?![A-Za-z0-9_])", re.IGNORECASE)


def iter_repo_files(root: Path) -> Iterable[Path]:
    """Yield managed candidate text files under `root`, skipping ignored dirs and binaries."""
    root = root.resolve()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        current_dir = Path(dirpath)
        for filename in sorted(filenames):
            if filename in SKIP_FILES:
                continue
            file_path = current_dir / filename
            if file_path.suffix.lower() in BINARY_EXTENSIONS:
                continue
            if not file_path.is_file() or file_path.is_symlink():
                continue
            yield file_path


def _read_text_file(path: Path) -> str | None:
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in raw[:4096]:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def scan_text(
    rel_path: str,
    text: str,
    *,
    extra_patterns: Sequence[tuple[str, re.Pattern[str]]] = (),
) -> list[Finding]:
    """Scan a single text file content for privacy and secret violations."""
    findings: list[Finding] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        # 1. Non-allowlisted *.ts.net domains
        for match in _TS_DOMAIN_RE.finditer(line):
            domain = match.group(0).lower()
            if domain not in ALLOWED_TS_DOMAINS:
                findings.append(
                    Finding(rel_path, lineno, "tailscale-domain", f"非白名单 Tailscale 域名: {match.group(0)}")
                )

        # 2. Private / Tailscale CGNAT IPv4 literals (allow canonical RFC CIDR specs)
        for match in _IPV4_RE.finditer(line):
            ip_str = match.group(1)
            prefix_len = match.group(2)
            if prefix_len and f"{ip_str}/{prefix_len}" in ALLOWED_CIDR_LITERALS:
                continue
            try:
                addr = ipaddress.IPv4Address(ip_str)
            except ipaddress.AddressValueError:
                continue
            if addr in _TAILSCALE_NET:
                findings.append(Finding(rel_path, lineno, "tailscale-ip", f"疑似 Tailscale 内网 IP: {ip_str}"))
            elif addr in _LAN_192_NET:
                findings.append(Finding(rel_path, lineno, "lan-ip", f"疑似局域网 IP: {ip_str}"))

        # 3. Non-allowlisted /Users/<name> local paths (ignore regex/template placeholders)
        for match in _USERS_PATH_RE.finditer(line):
            user_seg = match.group(1)
            if user_seg[:1] in {"(", "[", "{", "$"} or user_seg.lower() in ALLOWED_LOCAL_USERS:
                continue
            findings.append(
                Finding(rel_path, lineno, "local-user-path", f"非白名单本机用户路径: /Users/{user_seg}")
            )

        # 4. Non-allowlisted email addresses
        for match in _EMAIL_RE.finditer(line):
            domain = match.group(1).lower()
            if domain not in ALLOWED_EMAIL_DOMAINS:
                findings.append(Finding(rel_path, lineno, "personal-email", f"非白名单邮箱域名: {domain}"))

        # 5. Common secret tokens & PEM headers
        for rule_name, pattern in _SECRET_PATTERNS:
            if pattern.search(line):
                findings.append(Finding(rel_path, lineno, rule_name, f"检测到疑似凭据模式 ({rule_name})"))

        # 6. Owner namespace reference outside this public blueprint repo
        for match in _OWNER_REPO_RE.finditer(line):
            repo_ref = f"{OWNER_HANDLE}/{match.group(1)}"
            if repo_ref != ALLOWED_OWNER_REPO:
                findings.append(
                    Finding(
                        rel_path,
                        lineno,
                        "owner-private-repo",
                        f"检测到非本公开仓的仓库引用: {repo_ref}",
                    )
                )

        # 7. Runtime & local extra private terms
        for word, pattern in extra_patterns:
            if pattern.search(line):
                findings.append(Finding(rel_path, lineno, "extra-private-word", f"命中本地私有词表条目 (len={len(word)})"))

    return findings


def scan_no_emoji(root: Path, patterns: Sequence[str]) -> list[Finding]:
    """Scan specified files/globs under `root` for Emoji codepoints."""
    root = root.resolve()
    matched: list[Path] = []
    seen: set[Path] = set()

    all_files = list(iter_repo_files(root))
    for raw_pat in patterns:
        candidate = Path(raw_pat)
        if candidate.is_absolute() and candidate.is_file():
            resolved = candidate.resolve()
            if resolved not in seen:
                seen.add(resolved)
                matched.append(resolved)
            continue

        direct = root / raw_pat
        if direct.is_file():
            resolved = direct.resolve()
            if resolved not in seen:
                seen.add(resolved)
                matched.append(resolved)
            continue

        for file_path in all_files:
            rel = file_path.relative_to(root).as_posix()
            if fnmatch.fnmatch(rel, raw_pat) or fnmatch.fnmatch(file_path.name, raw_pat):
                if file_path not in seen:
                    seen.add(file_path)
                    matched.append(file_path)

    findings: list[Finding] = []
    for file_path in matched:
        text = _read_text_file(file_path)
        if text is None:
            continue
        try:
            rel = file_path.relative_to(root).as_posix()
        except ValueError:
            rel = str(file_path)
        for lineno, line in enumerate(text.splitlines(), start=1):
            match = _EMOJI_RE.search(line)
            if match:
                ch = match.group(0)
                findings.append(
                    Finding(rel, lineno, "no-emoji", f"展示文件禁止包含 Emoji (U+{ord(ch):04X})")
                )
    return findings


def scan_repository(
    root: Path,
    *,
    extra_words_file: Path | None = None,
    include_runtime_user: bool = True,
    no_emoji_patterns: Sequence[str] = (),
) -> list[Finding]:
    """Run full privacy scan (plus optional `--no-emoji` check) over `root`."""
    root = root.resolve()
    words = load_extra_words(
        root,
        extra_words_file=extra_words_file,
        include_runtime_user=include_runtime_user,
    )
    extra_patterns = [(w, _compile_word_pattern(w)) for w in words]

    findings: list[Finding] = []
    for file_path in iter_repo_files(root):
        text = _read_text_file(file_path)
        if text is None:
            continue
        rel = file_path.relative_to(root).as_posix()
        findings.extend(scan_text(rel, text, extra_patterns=extra_patterns))

    if no_emoji_patterns:
        findings.extend(scan_no_emoji(root, no_emoji_patterns))

    return findings


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan repository for privacy, secrets, and optional emoji.")
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Repository root directory to scan (defaults to repo root).",
    )
    parser.add_argument(
        "--extra-words-file",
        type=Path,
        default=None,
        help="Optional additional file of private words (one per line or comma-separated).",
    )
    parser.add_argument(
        "--no-runtime-user",
        action="store_true",
        help="Disable automatic scanning for current OS runtime username (for controlled tests).",
    )
    parser.add_argument(
        "--no-emoji",
        nargs="+",
        default=[],
        metavar="FILE_OR_GLOB",
        help="Reject Emoji Unicode codepoints in matching presentation files.",
    )
    args = parser.parse_args(argv)

    findings = scan_repository(
        args.root,
        extra_words_file=args.extra_words_file,
        include_runtime_user=not args.no_runtime_user,
        no_emoji_patterns=args.no_emoji,
    )
    if findings:
        for item in findings:
            print(item.format(), file=sys.stderr)
        print(f"privacy_guard: FAILED ({len(findings)} finding(s))", file=sys.stderr)
        return 1

    print("privacy_guard: OK (0 findings)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
