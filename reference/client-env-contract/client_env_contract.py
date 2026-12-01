"""Client environment contract binding artifacts to task-scoped Tailscale backends."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Callable
import zipfile


SHA_RE = re.compile(r"^[0-9a-f]{40,64}$")
SHORT_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")
HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$")


class ContractError(RuntimeError):
    """Raised when environment, artifact, or database isolation checks fail."""


def _canonical_digest(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def file_sha256(path: Path | str) -> str:
    """Compute streaming SHA-256 hex digest of a file."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def derive_tailscale_public_url(tailscale_host: str, worktree_port: int, port_offset: int = 10000) -> str:
    """Derive deterministic Tailscale HTTPS URL from a task's local worktree port."""
    host = (tailscale_host or "").strip()
    if not HOST_RE.fullmatch(host):
        raise ContractError(f"Tailscale 主机名格式无效：{tailscale_host!r}")
    if isinstance(worktree_port, bool) or not isinstance(worktree_port, int) or not 1 <= worktree_port <= 65535:
        raise ContractError(f"worktree 端口无效：{worktree_port!r}")
    external_port = worktree_port + port_offset
    if not 1 <= external_port <= 65535:
        raise ContractError(f"对外暴露端口超出合法范围：{external_port}")
    return f"https://{host}:{external_port}"


def _validate_data_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(snapshot, dict) or snapshot.get("mode") != "isolated-copy":
        raise ContractError("测试数据库必须使用 isolated-copy 模式")
    for key in ("clone_id", "source_id", "database_id"):
        if not isinstance(snapshot.get(key), str) or not snapshot[key]:
            raise ContractError(f"数据快照缺少字段：{key}")
    if snapshot["clone_id"] == snapshot["source_id"] or snapshot["database_id"] == snapshot["source_id"]:
        raise ContractError("隔离测试库身份不得与源库相同")
    snap_meta = snapshot.get("snapshot") or {}
    if not re.fullmatch(r"[0-9a-f]{64}", str(snap_meta.get("sha256", ""))):
        raise ContractError("数据快照缺少合法 SHA-256")
    try:
        captured = dt.datetime.fromisoformat(str(snap_meta.get("captured_at")))
    except ValueError as exc:
        raise ContractError("数据快照缺少合法 captured_at 时间戳") from exc
    if captured.utcoffset() is None:
        raise ContractError("数据快照时间必须包含时区偏移")
    return {
        "mode": "isolated-copy",
        "clone_id": snapshot["clone_id"],
        "source_id": snapshot["source_id"],
        "database_id": snapshot["database_id"],
        "snapshot": {
            "sha256": snap_meta["sha256"],
            "captured_at": snap_meta["captured_at"],
        },
    }


def _matches_commit(actual: Any, expected: str) -> bool:
    return isinstance(actual, str) and bool(SHORT_SHA_RE.fullmatch(actual)) and expected.startswith(actual)


def resolve_contract(
    worktree_root: Path | str,
    identity: dict[str, Any],
    manifest: dict[str, Any],
    data_snapshot: dict[str, Any] | None,
    git_sha: str,
    tailscale_host: str,
    slot_registry_port: int | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Resolve an immutable, fingerprinted environment contract for a task worktree."""
    root = Path(worktree_root).resolve()
    if Path(identity.get("real_root", "/missing")).resolve() != root:
        raise ContractError("工作目录与身份证 real_root 不一致")
    if Path(identity.get("main_root", "/missing")).resolve() == root:
        raise ContractError("主 checkout 不能用于客户端测试验收")
    if not SHA_RE.fullmatch(git_sha or ""):
        raise ContractError(f"当前提交 SHA 无效：{git_sha!r}")

    cfg = manifest.get("client")
    if not isinstance(cfg, dict) or cfg.get("version") != 1:
        raise ContractError("项目尚未配置 client.version=1 契约")
    mode = cfg.get("mode", "remote")
    if mode not in ("remote", "local"):
        raise ContractError(f"非法 client.mode：{mode!r}")

    port = identity.get("port")
    if mode == "local":
        reason = cfg.get("backend_not_applicable", "")
        if not isinstance(reason, str) or not reason.strip():
            raise ContractError("local 模式必须声明 backend_not_applicable 原因")
        if any(cfg.get(k) for k in ("backend", "testbench", "public", "data")):
            raise ContractError("local 模式不能声明 backend/testbench/public/data")
        contract: dict[str, Any] = {
            "version": 1,
            "mode": "local",
            "real_root": str(root),
            "issue": identity.get("issue", ""),
            "sha": git_sha,
            "worktree_port": port,
            "backend_not_applicable": reason.strip(),
            "config_sha256": _canonical_digest(cfg),
        }
    else:
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ContractError("remote 模式缺少合法的 worktree 端口")
        if slot_registry_port is not None and slot_registry_port != port:
            raise ContractError(f"身份证端口 {port} 与槽位注册表 {slot_registry_port} 冲突")
        offset = int((manifest.get("tailscale") or {}).get("external_port_offset", 10000))
        public_url = derive_tailscale_public_url(tailscale_host, port, port_offset=offset)
        if not data_snapshot:
            raise ContractError("remote 模式缺少隔离数据快照声明")
        data = _validate_data_snapshot(data_snapshot)
        contract = {
            "version": 1,
            "mode": "remote",
            "real_root": str(root),
            "issue": identity.get("issue", ""),
            "sha": git_sha,
            "worktree_port": port,
            "services": {
                "backend": {"url": f"http://127.0.0.1:{port}", "port": port},
                "testbench": {"url": f"http://127.0.0.1:{port}", "port": port},
            },
            "public_url": public_url,
            "data": data,
            "config_sha256": _canonical_digest(cfg),
            "health_path": ((cfg.get("backend") or {}).get("health_path") or "/health"),
            "instance_fields": list(((cfg.get("backend") or {}).get("identity") or {}).get("instance") or ["pid", "started_at"]),
            "commit_field": ((cfg.get("backend") or {}).get("identity") or {}).get("commit") or "commit",
        }

    contract["env_id"] = _canonical_digest({"root": str(root), "port": port, "issue": contract["issue"]})
    contract["fingerprint"] = _canonical_digest(contract)
    ts = now or dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))
    contract["created_at"] = ts.isoformat()
    return contract


def _verify_contract_integrity(contract: dict[str, Any], current_sha: str, max_age_seconds: int, now: dt.datetime | None) -> None:
    core = {k: v for k, v in contract.items() if k not in ("fingerprint", "created_at", "verification")}
    if _canonical_digest(core) != contract.get("fingerprint"):
        raise ContractError("环境契约内容已被篡改，fingerprint 不匹配")
    if current_sha != contract.get("sha"):
        raise ContractError("代码提交已发生变化，原环境契约已失效")
    try:
        created = dt.datetime.fromisoformat(str(contract["created_at"]))
    except (KeyError, ValueError) as exc:
        raise ContractError("环境契约缺少有效 created_at") from exc
    current_time = now or dt.datetime.now(created.tzinfo or dt.timezone.utc)
    age = (current_time - created).total_seconds()
    if not -60 <= age <= max_age_seconds:
        raise ContractError("环境契约已超过有效期，请重新验证环境")


def verify_live_environment(
    contract: dict[str, Any],
    current_sha: str,
    health_fetcher: Callable[[str], dict[str, Any]],
    db_probe: Callable[[], dict[str, Any]],
    max_age_seconds: int = 7200,
    include_public: bool = True,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Verify local backend, testbench proxy, Tailscale public route, and isolated DB probe."""
    _verify_contract_integrity(contract, current_sha, max_age_seconds, now)
    checked = dict(contract)
    verified_at = (now or dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))).isoformat()
    if contract["mode"] == "local":
        checked["verification"] = {"verified_at": verified_at, "mode": "local"}
        return checked

    health_path = contract.get("health_path", "/health")
    commit_field = contract.get("commit_field", "commit")
    instance_fields = contract.get("instance_fields", ["pid", "started_at"])

    routes: list[tuple[str, str]] = [
        ("backend", contract["services"]["backend"]["url"]),
        ("testbench", contract["services"]["testbench"]["url"]),
    ]
    if include_public:
        routes.append(("public", contract["public_url"]))

    evidence: dict[str, Any] = {"verified_at": verified_at}
    if not include_public:
        evidence["public"] = {"url": contract["public_url"], "status": "pending-publication"}

    observed_instances: list[dict[str, Any]] = []
    for label, base_url in routes:
        payload = health_fetcher(base_url.rstrip("/") + health_path)
        if not isinstance(payload, dict):
            raise ContractError(f"{label} 健康端点未返回 JSON 对象")
        if not _matches_commit(payload.get(commit_field), contract["sha"]):
            raise ContractError(f"{label} 正在运行旧提交或错误项目")
        instance = {}
        for field in instance_fields:
            val = payload.get(field)
            if val is None or val == "" or isinstance(val, (dict, list, bool)):
                raise ContractError(f"{label} 缺少运行实例字段：{field}")
            instance[field] = val
        observed_instances.append(instance)
        evidence[label] = {"url": base_url, "identity": instance}

    if any(inst != observed_instances[0] for inst in observed_instances[1:]):
        raise ContractError("本地后端、测试台代理与 Tailscale 公开地址不是同一个运行实例")

    probe = db_probe()
    if not isinstance(probe, dict) or probe.get("read_only") is not True:
        raise ContractError("数据库身份探针未确认通过只读事务查询")
    expected_db = {
        "clone_id": contract["data"]["clone_id"],
        "source_id": contract["data"]["source_id"],
        "database_id": contract["data"]["database_id"],
        "snapshot_sha256": contract["data"]["snapshot"]["sha256"],
    }
    for key, val in expected_db.items():
        if probe.get(key) != val:
            raise ContractError(f"实际连接的数据库与隔离快照不一致（字段 {key}）")
    evidence["data"] = expected_db
    checked["verification"] = evidence
    return checked


def inspect_zip_artifact(
    artifact_path: Path | str,
    config_entry: str = "Payload/App.app/runtime-config.json",
) -> dict[str, Any]:
    """Read real embedded runtime configuration from an .ipa/.apk/.zip package."""
    path = Path(artifact_path)
    if not path.is_file():
        raise ContractError(f"安装包不存在：{path}")
    digest = file_sha256(path)
    try:
        with zipfile.ZipFile(path, "r") as zf:
            raw = zf.read(config_entry)
    except (zipfile.BadZipFile, KeyError, OSError) as exc:
        raise ContractError(f"无法读取安装包内配置文件 {config_entry}：{path}") from exc
    try:
        cfg = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ContractError("安装包内运行时配置不是合法 JSON") from exc
    if not isinstance(cfg, dict):
        raise ContractError("安装包内运行时配置必须是 JSON 对象")
    return {
        "artifact_sha256": digest,
        "build_commit": cfg.get("build_commit", ""),
        "api_url": cfg.get("api_url", ""),
        "evidence": f"{config_entry}",
    }


def verify_artifact(
    contract: dict[str, Any],
    platform: str,
    artifact_path: Path | str,
    inspector: Callable[[Path], dict[str, Any]],
    live_verifier: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    """Verify artifact SHA-256 (anti-TOCTOU), embedded commit, Tailscale API URL, and live route identity."""
    path = Path(artifact_path).resolve()
    if not path.is_file():
        raise ContractError(f"找不到平台 {platform} 安装包：{path}")

    before_sha = file_sha256(path)
    inspected = inspector(path)
    if inspected.get("artifact_sha256") != before_sha:
        raise ContractError("inspector 返回的包摘要与真实文件 SHA-256 不一致")
    if not _matches_commit(inspected.get("build_commit"), contract["sha"]):
        raise ContractError("实际安装包不是基于当前提交构建")
    if not inspected.get("evidence"):
        raise ContractError("inspector 缺少包内配置读取位置证据")

    actual_api = inspected.get("api_url", "")
    if contract["mode"] == "remote":
        if actual_api != contract["public_url"]:
            raise ContractError(
                f"包内嵌入的 API 地址 {actual_api!r} 与当前任务 Tailscale 地址 {contract['public_url']!r} 不一致"
            )
    elif actual_api:
        raise ContractError("local 无后台模式安装包不应包含 api_url")

    checked = live_verifier()
    after_sha = file_sha256(path)
    if after_sha != before_sha:
        raise ContractError("安装包在核验期间被替换或修改（TOCTOU）")

    return {
        "platform": platform,
        "artifact": str(path),
        "artifact_sha256": before_sha,
        "build_commit": inspected["build_commit"],
        "api_url": actual_api,
        "evidence": inspected["evidence"],
        "contract_fingerprint": checked["fingerprint"],
        "verification": checked["verification"],
    }
