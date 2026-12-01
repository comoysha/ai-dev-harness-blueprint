"""Route changed files to related tests and Fail-Closed platform package plans."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
import re
from typing import Any, Callable, Iterable


TEST_NAME_RE = re.compile(r"(^|/)(test_[^/]+\.py|[^/]+_test\.[a-z]+|[^/]+\.test\.[a-z]+|[^/]+\.spec\.[a-z]+)$")
DOC_EXTENSIONS = (".md", ".mdx", ".rst", ".txt")
MANIFEST_FILES = ("project-manifest.json", "project-manifest.ios.json", "project-manifest.android.json")

LINE_PREFIX_RE = re.compile(r"^[ \t>*_-]*")
BRANCH_PKG_RE = re.compile(r"^分支测试包[ \t]*[:：][ \t]*(.+)$", re.MULTILINE)
AFTER_PKG_RE = re.compile(r"^合并后打包[ \t]*[:：][ \t]*(.+)$", re.MULTILINE)
AFTER_DEPLOY_RE = re.compile(r"^合并后部署[ \t]*[:：][ \t]*(.+)$", re.MULTILINE)


class RouterError(RuntimeError):
    """Raised when an impact review proof is tampered/stale or configuration is invalid."""


def _is_test_file(path: str, pattern: str | None) -> bool:
    if pattern:
        return bool(re.search(pattern, path))
    return bool(TEST_NAME_RE.search(path))


def _default_test_candidates(path: str, existing_files: set[str] | None) -> list[str]:
    p = PurePosixPath(path)
    stem = p.stem
    if not stem or stem.startswith("_"):
        stem = p.parent.name
    candidates: list[str] = []
    if p.suffix == ".py" and str(p.parent) != ".":
        candidates.append(f"tests/{p.parent}/test_{p.name}")
    elif p.suffix == ".py":
        candidates.append(f"tests/test_{p.name}")
    if existing_files is not None and stem:
        patterns = (
            re.compile(rf"(^|/)tests/.*(^|/)test_{re.escape(stem)}\.py$"),
            re.compile(rf"(^|/)tests/.*(^|/){re.escape(stem)}_test\.[^/]+$"),
            re.compile(rf"(^|/)tests/.*(^|/){re.escape(stem)}\.(?:test|spec)\.[^/]+$"),
        )
        for cand in sorted(existing_files):
            if any(rx.search(cand) for rx in patterns):
                candidates.append(cand)
    return candidates


def route_tests(
    changed_files: Iterable[str],
    manifest: dict[str, Any],
    existing_files: Iterable[str] | None = None,
) -> dict[str, str]:
    """Resolve changed files to targeted unit tests with explanations."""
    tcfg = manifest.get("tests") or {}
    pattern = tcfg.get("pattern")
    existing = set(existing_files) if existing_files is not None else None

    declarations = list(tcfg.get("related", []))
    for plat_cfg in (tcfg.get("platforms") or {}).values():
        declarations.extend(plat_cfg.get("related", []))
    rules = [(re.compile(r["match"]), r.get("tests", [])) for r in declarations if r.get("match")]

    picked: dict[str, str] = {}
    for file_path in changed_files:
        if _is_test_file(file_path, pattern):
            picked.setdefault(file_path, "改到的就是测试")
            continue
        matched = False
        for rx, targets in rules:
            m = rx.search(file_path)
            if m:
                matched = True
                for target in targets:
                    picked.setdefault(m.expand(target), f"规则：{file_path}")
        if not matched:
            for cand in _default_test_candidates(file_path, existing):
                picked.setdefault(cand, f"同名对照：{file_path}")

    for always_test in tcfg.get("always", []):
        picked.setdefault(always_test, "每次都跑")

    return {
        test: why
        for test, why in sorted(picked.items())
        if (existing is None or test in existing) and (not pattern or re.search(pattern, test))
    }


def is_check_path(path: str) -> bool:
    """Allow test/check script locations to claim checks-only exemption; reject build/publish scripts."""
    name = PurePosixPath(path).name
    if path.startswith("scripts/") and re.search(
        r"(^|[_-])(publish|build|sign|signing|flash|release|package)([_-]|\.|$)", name
    ):
        return False
    return bool(
        re.search(
            r"(^|/)(tests?|__tests__|flows)/|(^|/)[^/]+[._-](test|spec)\.[^/]+$"
            r"|^scripts/(?:dev/)?[^/]*(?:test|check)[^/]*\.(?:py|sh|js|ts)$",
            path,
        )
    )


def verify_impact_reviews(
    reviews: list[dict[str, Any]],
    blob_hash_lookup: Callable[[str, str], str | None],
    base_ref: str,
    head_ref: str,
) -> dict[str, dict[str, str]]:
    """Verify content-bound diff impact reviews against actual base/head Git blob SHA-256."""
    verified: dict[str, dict[str, str]] = {}
    for entry in reviews:
        path = entry.get("path")
        kind = entry.get("kind")
        reason = (entry.get("reason") or "").strip()
        if not isinstance(path, str) or not path or kind not in ("web", "checks") or not reason:
            raise RouterError(f"impact-review 条目字段不完整：{entry!r}")
        actual_base = blob_hash_lookup(base_ref, path)
        actual_head = blob_hash_lookup(head_ref, path)
        if entry.get("base_sha256") != actual_base or entry.get("head_sha256") != actual_head:
            raise RouterError(f"差异影响说明已过期或哈希不匹配：{path}")
        verified[path] = {"kind": kind, "reason": reason}
    return verified


def classify_platform_impact(
    changed_files: Iterable[str],
    manifest: dict[str, Any],
    verified_reviews: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Classify every changed file by strict ownership and precedence rules."""
    impact = manifest.get("platform_impact") or {}
    platforms_cfg = impact.get("platforms") or {}
    all_platforms = list(platforms_cfg.keys())
    reviews = verified_reviews or {}

    rows: list[dict[str, Any]] = []
    for path in dict.fromkeys(changed_files):
        matched_platforms: list[str] = []
        kind, rule, reason = "unmatched", "", "未命中移动端影响规则"
        native = [p for p, cfg in platforms_cfg.items() if re.search(cfg["paths"], path)]
        review = reviews.get(path)

        if path in MANIFEST_FILES:
            matched_platforms, kind, rule, reason = all_platforms, "runtime", "config", "声明式配置变更"
        elif re.search(impact.get("runtime_paths") or r"(?!)", path):
            matched_platforms, kind, rule, reason = all_platforms, "runtime", "runtime_paths", "显式登记的公共契约或运行依赖（不可豁免）"
        elif path.lower().endswith(DOC_EXTENSIONS):
            kind, rule, reason = "docs", "documentation", "说明文档"
        elif re.search(impact.get("check_paths") or r"(?!)", path):
            kind, rule, reason = "checks", "check_paths", "测试或检查工具"
        elif review and review["kind"] == "checks" and is_check_path(path):
            kind, rule, reason = "checks", "reviewed_diff", review["reason"]
        elif native:
            matched_platforms, kind, rule, reason = native, "runtime", "platforms.paths", "原生平台源码（网页说明不可豁免）"
        elif review:
            kind, rule, reason = review["kind"], "reviewed_diff", review["reason"]
        elif re.search(impact.get("web_paths") or r"(?!)", path):
            kind, rule, reason = "web", "web_paths", "网页专用路径"
        elif re.search(impact.get("shared_paths") or r"(?!)", path):
            matched_platforms, kind, rule, reason = all_platforms, "shared", "shared_paths", "命中共享路径"

        rows.append({"file": path, "kind": kind, "platforms": matched_platforms, "rule": rule, "reason": reason})

    inferred = [p for p in all_platforms if any(p in r["platforms"] for r in rows)]
    return {"platforms": inferred, "files": rows}


def _clean_line(line: str) -> str:
    return line.strip().strip("*_` ")


def _split_platforms(raw: str) -> list[str]:
    cleaned = _clean_line(raw)
    if not cleaned or cleaned in ("无", "none", "None"):
        return []
    parts = [p.strip().lower() for p in re.split(r"[、,，]+", cleaned) if p.strip()]
    return list(dict.fromkeys(parts))


def parse_pr_declarations(pr_body: str) -> dict[str, Any]:
    """Parse line-start PR platform & deploy contract lines."""
    normalized_lines = [LINE_PREFIX_RE.sub("", line).replace("**", "") for line in (pr_body or "").splitlines()]
    normalized = "\n".join(normalized_lines)

    branch_match = BRANCH_PKG_RE.search(normalized)
    after_match = AFTER_PKG_RE.search(normalized)
    deploy_match = AFTER_DEPLOY_RE.search(normalized)

    deploy_val = _clean_line(deploy_match.group(1)) if deploy_match else None
    deploy_decision = "skip" if deploy_val == "不要" else ("deploy" if deploy_val == "要" else "unspecified")

    return {
        "branch_packages": _split_platforms(branch_match.group(1)) if branch_match else [],
        "branch_declared": branch_match is not None,
        "after_merge_packages": _split_platforms(after_match.group(1)) if after_match else [],
        "deploy": deploy_decision,
    }


def plan_branch_packages(
    changed_files: Iterable[str],
    pr_body: str,
    manifest: dict[str, Any],
    verified_reviews: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Reconcile PR branch package declarations against inferred impact; Fail-Closed on conflict."""
    known_platforms = set(((manifest.get("platform_impact") or {}).get("platforms") or {}).keys())
    parsed = parse_pr_declarations(pr_body)
    declared = parsed["branch_packages"]
    impact = classify_platform_impact(changed_files, manifest, verified_reviews=verified_reviews)
    inferred = impact["platforms"]

    conflicts: list[str] = []
    unknown = [p for p in declared if p not in known_platforms]
    if unknown:
        conflicts.append(f"PR 声明了未登记平台：{', '.join(unknown)}")

    declared_known = {p for p in declared if p in known_platforms}
    inferred_set = set(inferred)

    missing = sorted(inferred_set - declared_known)
    if missing:
        conflicts.append(f"改动影响端未在 PR「分支测试包」中点名：{', '.join(missing)}")

    extra = sorted(declared_known - inferred_set)
    if extra:
        conflicts.append(f"改动不影响以下端，但 PR 仍点名了分支测试包：{', '.join(extra)}")

    return {
        "declared_platforms": declared,
        "inferred_platforms": inferred,
        "branch_platforms": [] if conflicts else sorted(declared_known),
        "branch_conflicts": conflicts,
        "impact_files": impact["files"],
        "deploy": parsed["deploy"],
    }
