#!/usr/bin/env python3
"""V2 FastAPI OpenAPI 3.1 唯一契约导出与零漂移守卫（ADR-0078 D1）。

定位：
- ``contracts/openapi/openapi.json`` 是平台 HTTP API 契约的唯一机器真源；
- ``frontend/src/utils/api/generated/schema.d.ts`` 由 ``openapi-typescript`` 自动生成，
  严禁手工修改；
- 本脚本顶层**仅依赖 Python 标准库**，适配 GitHub Actions ``lint`` 裸 Python + Node 环境；
  同时在装有 FastAPI 的环境（本地 ``.venv`` 与 CI ``pr-agent-tests``）直接拉起隔离
  子进程导出实时 ``fastapi_app.openapi()`` 并执行字节级比对，杜绝任何 Pydantic v2
  Schema 或路由字段漂移。

用法：
    python tools/dev/export_openapi.py --write                 # 刷新 openapi.json 与 schema.d.ts
    python tools/dev/export_openapi.py --check                 # 自动校验可用端（live + ts）
    python tools/dev/export_openapi.py --check --require-live  # 强制实时 FastAPI 校验（CI pr-agent-tests）
    python tools/dev/export_openapi.py --check --require-ts    # 强制 TS 生成字节级校验（CI lint）
    python tools/dev/export_openapi.py --self-test             # 红绿双向变异自检
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Optional

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OPENAPI_PATH = REPO_ROOT / "contracts" / "openapi" / "openapi.json"
DEFAULT_TS_SCHEMA_PATH = (
    REPO_ROOT / "frontend" / "src" / "utils" / "api" / "generated" / "schema.d.ts"
)
DEFAULT_FRONTEND_DIR = REPO_ROOT / "frontend"

_DETERMINISTIC_EXPORT_SNIPPET = """
import json, pathlib, sys
from backend.main import fastapi_app
schema = fastapi_app.openapi()
pathlib.Path(sys.argv[1]).write_text(
    json.dumps(schema, ensure_ascii=False, indent=2, sort_keys=True) + "\\n",
    encoding="utf-8",
)
"""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _safe_has_module(module_name: str) -> bool:
    """安全探测模块是否存在（父包缺失时不抛 ModuleNotFoundError）。"""
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ModuleNotFoundError, ValueError):
        return False


def _normalize_openapi_node(node: Any) -> Any:
    """规范化 FastAPI 小版本间等价的 OpenAPI 3.1 二进制上传表达。

    FastAPI 0.141.x 对 ``UploadFile`` 输出 ``{"type": "string", "contentMediaType": "application/octet-stream"}``，
    而 0.165+（CI lock）补回了 Swagger UI 兼容的 ``"format": "binary"``。统一补齐双字段
    保证本地与 CI 不同 FastAPI 补丁版本导出结果字节级完全一致。
    """
    if isinstance(node, list):
        return [_normalize_openapi_node(item) for item in node]
    if not isinstance(node, dict):
        return node
    out = {k: _normalize_openapi_node(v) for k, v in node.items()}
    if out.get("type") == "string" and (
        out.get("contentMediaType") == "application/octet-stream"
        or out.get("format") == "binary"
    ):
        out["contentMediaType"] = "application/octet-stream"
        out["format"] = "binary"
    return out


def canonicalize_openapi_bytes(schema: dict[str, Any]) -> bytes:
    """确定性 JSON 序列化（UTF-8、缩进 2、sort_keys=True、尾换行）。"""
    normalized = _normalize_openapi_node(schema)
    return (json.dumps(normalized, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def export_live_openapi_bytes(repo_root: Path = REPO_ROOT) -> bytes:
    """在隔离纯净子进程中导出实时 FastAPI OpenAPI 3.1 JSON（不读生产 .env.backend）。"""
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONUTF8": "1",
        "PYTHONPATH": str(repo_root),
        "TESTING": "1",
        "STP_API_DOCS_ENABLED": "1",
        "JWT_SECRET_KEY": "openapi-export-deterministic-dummy-key-32b",
        "DATABASE_URL": "postgresql+psycopg://openapi:openapi@127.0.0.1:5432/openapi_export_dummy",
    }
    with tempfile.TemporaryDirectory(prefix="stp-openapi-export-") as tmpdir:
        out_path = Path(tmpdir) / "openapi.json"
        proc = subprocess.run(
            [sys.executable, "-c", _DETERMINISTIC_EXPORT_SNIPPET, str(out_path)],
            cwd=str(repo_root),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            stderr_tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-15:]
            raise RuntimeError(
                "Failed to export live FastAPI OpenAPI schema:\n" + "\n".join(stderr_tail)
            )
        if not out_path.exists():
            raise RuntimeError("Live OpenAPI export subprocess did not produce output file")
        raw_json = out_path.read_text(encoding="utf-8")
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Live OpenAPI export produced invalid JSON (len={len(raw_json)}): {exc}"
        ) from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("Live OpenAPI export root must be a JSON object")
    return canonicalize_openapi_bytes(parsed)


def find_openapi_typescript_bin(frontend_dir: Path = DEFAULT_FRONTEND_DIR) -> Optional[Path]:
    """定位本地安装的 openapi-typescript CLI。"""
    local_bin = frontend_dir / "node_modules" / ".bin" / "openapi-typescript"
    if local_bin.exists() and os.access(local_bin, os.X_OK):
        return local_bin
    on_path = shutil.which("openapi-typescript")
    return Path(on_path) if on_path else None


def generate_ts_schema_bytes(
    openapi_path: Path,
    *,
    frontend_dir: Path = DEFAULT_FRONTEND_DIR,
) -> bytes:
    """调用 openapi-typescript --alphabetize 确定性生成 schema.d.ts 字节内容。"""
    cli = find_openapi_typescript_bin(frontend_dir)
    if cli is None:
        raise RuntimeError(
            f"openapi-typescript binary not found under {frontend_dir / 'node_modules' / '.bin'}"
        )
    with tempfile.TemporaryDirectory(prefix="stp-openapi-ts-") as tmpdir:
        out_path = Path(tmpdir) / "schema.d.ts"
        proc = subprocess.run(
            [str(cli), str(openapi_path), "-o", str(out_path), "--alphabetize"],
            cwd=str(frontend_dir),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"openapi-typescript failed (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
            )
        body = out_path.read_text(encoding="utf-8")
    normalized = body.replace("\r\n", "\n")
    if not normalized.endswith("\n"):
        normalized += "\n"
    # 不附加自定义头注释，保证与 `frontend/package.json` 的 `npm run gen:api` 字节级完全一致
    # （eslint.config.js 已全局忽略 src/utils/api/generated/**，openapi-typescript 自带自动生成头）。
    return normalized.encode("utf-8")


def summarize_openapi_diff(expected: dict[str, Any], actual: dict[str, Any]) -> list[str]:
    """生成人类可读的 OpenAPI 契约差异摘要（路径与 Schema 级）。"""
    diffs: list[str] = []

    exp_paths = expected.get("paths") if isinstance(expected.get("paths"), dict) else {}
    act_paths = actual.get("paths") if isinstance(actual.get("paths"), dict) else {}
    added_paths = sorted(set(exp_paths) - set(act_paths))
    removed_paths = sorted(set(act_paths) - set(exp_paths))
    changed_paths = sorted(
        p for p in (set(exp_paths) & set(act_paths)) if exp_paths[p] != act_paths[p]
    )
    if added_paths:
        diffs.append(f"新增/未同步路径 ({len(added_paths)}): {', '.join(added_paths[:10])}")
    if removed_paths:
        diffs.append(f"已删除/多余路径 ({len(removed_paths)}): {', '.join(removed_paths[:10])}")
    if changed_paths:
        diffs.append(f"签名变更路径 ({len(changed_paths)}): {', '.join(changed_paths[:10])}")

    exp_schemas = (
        expected.get("components", {}).get("schemas", {})
        if isinstance(expected.get("components"), dict)
        else {}
    )
    act_schemas = (
        actual.get("components", {}).get("schemas", {})
        if isinstance(actual.get("components"), dict)
        else {}
    )
    added_schemas = sorted(set(exp_schemas) - set(act_schemas))
    removed_schemas = sorted(set(act_schemas) - set(exp_schemas))
    changed_schemas = sorted(
        s for s in (set(exp_schemas) & set(act_schemas)) if exp_schemas[s] != act_schemas[s]
    )
    if added_schemas:
        diffs.append(f"新增/未同步 Schema ({len(added_schemas)}): {', '.join(added_schemas[:10])}")
    if removed_schemas:
        diffs.append(f"已删除/多余 Schema ({len(removed_schemas)}): {', '.join(removed_schemas[:10])}")
    if changed_schemas:
        diffs.append(f"字段变更 Schema ({len(changed_schemas)}): {', '.join(changed_schemas[:10])}")

    if not diffs:
        diffs.append("顶层元数据或键顺序不一致（非路径/Schema 差异）")
    return diffs


def validate_openapi_document(raw_bytes: bytes, *, require_v2_paths: bool = True) -> tuple[Optional[dict[str, Any]], list[str]]:
    """离线校验 OpenAPI 3.1 文档合法性与规范 JSON 格式化。"""
    issues: list[str] = []
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, [f"OpenAPI JSON 解析失败: {exc}"]

    if not isinstance(parsed, dict):
        return None, ["OpenAPI 根节点必须是 JSON 对象"]

    version = str(parsed.get("openapi", ""))
    if not version.startswith("3.1."):
        issues.append(f"OpenAPI 版本必须为 3.1.x，实际为 {version!r}")

    paths = parsed.get("paths")
    if not isinstance(paths, dict) or not paths:
        issues.append("OpenAPI paths 为空或非对象")
    elif require_v2_paths and not any(str(p).startswith("/api/v2/") for p in paths):
        issues.append("OpenAPI paths 中缺少 /api/v2/ 端点")

    schemas = parsed.get("components", {}).get("schemas") if isinstance(parsed.get("components"), dict) else None
    if not isinstance(schemas, dict) or not schemas:
        issues.append("OpenAPI components.schemas 为空或非对象")

    canonical = canonicalize_openapi_bytes(parsed)
    if raw_bytes != canonical:
        issues.append("openapi.json 未使用规范排序/缩进格式（请运行 export_openapi.py --write）")

    return parsed, issues


def check_contract_bytes(
    *,
    committed_openapi_bytes: bytes,
    committed_ts_bytes: bytes,
    live_openapi_bytes: Optional[bytes] = None,
    generated_ts_bytes: Optional[bytes] = None,
    require_v2_paths: bool = True,
) -> list[str]:
    """纯字节契约漂移校验核心（供 --check 与 --self-test 共用）。"""
    parsed_committed, issues = validate_openapi_document(
        committed_openapi_bytes,
        require_v2_paths=require_v2_paths,
    )
    if not committed_ts_bytes.strip():
        issues.append("生成的 TypeScript Schema 文件为空")

    if live_openapi_bytes is not None:
        if live_openapi_bytes != committed_openapi_bytes:
            try:
                parsed_live = json.loads(live_openapi_bytes.decode("utf-8"))
            except Exception:
                parsed_live = None
            if isinstance(parsed_live, dict) and isinstance(parsed_committed, dict):
                summary = "; ".join(summarize_openapi_diff(parsed_live, parsed_committed))
            else:
                summary = (
                    f"sha256 live={_sha256_bytes(live_openapi_bytes)[:12]} "
                    f"!= committed={_sha256_bytes(committed_openapi_bytes)[:12]}"
                )
            issues.append(
                f"后端 FastAPI OpenAPI 3.1 与已提交 contracts/openapi/openapi.json 发生漂移：{summary}"
            )

    if generated_ts_bytes is not None and generated_ts_bytes != committed_ts_bytes:
        issues.append(
            "contracts/openapi/openapi.json 与已提交 frontend/src/utils/api/generated/schema.d.ts 发生漂移"
            f"（expected sha256={_sha256_bytes(generated_ts_bytes)[:12]}, "
            f"actual={_sha256_bytes(committed_ts_bytes)[:12]}）"
        )

    return issues


def _atomic_write_if_changed(path: Path, data: bytes) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_bytes() == data:
        return False
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_bytes(data)
    os.replace(tmp_path, path)
    return True


def run_write(
    *,
    repo_root: Path = REPO_ROOT,
    openapi_path: Path = DEFAULT_OPENAPI_PATH,
    ts_schema_path: Path = DEFAULT_TS_SCHEMA_PATH,
    frontend_dir: Path = DEFAULT_FRONTEND_DIR,
) -> int:
    live_bytes = export_live_openapi_bytes(repo_root)
    parsed, issues = validate_openapi_document(live_bytes)
    if issues or parsed is None:
        for item in issues:
            print(f"[FAIL] {item}", file=sys.stderr)
        return 1

    openapi_changed = _atomic_write_if_changed(openapi_path, live_bytes)
    ts_bytes = generate_ts_schema_bytes(openapi_path, frontend_dir=frontend_dir)
    ts_changed = _atomic_write_if_changed(ts_schema_path, ts_bytes)

    paths_count = len(parsed.get("paths", {}))
    schemas_count = len(parsed.get("components", {}).get("schemas", {}))
    print(
        f"[OK] OpenAPI 3.1 导出完成：{paths_count} 路径 / {schemas_count} Schemas"
        f"（openapi.json={'updated' if openapi_changed else 'unchanged'}, "
        f"schema.d.ts={'updated' if ts_changed else 'unchanged'}）"
    )
    return 0


def run_check(
    *,
    repo_root: Path = REPO_ROOT,
    openapi_path: Path = DEFAULT_OPENAPI_PATH,
    ts_schema_path: Path = DEFAULT_TS_SCHEMA_PATH,
    frontend_dir: Path = DEFAULT_FRONTEND_DIR,
    require_live: bool = False,
    require_ts: bool = False,
) -> int:
    if not openapi_path.exists():
        print(f"[FAIL] 缺少 OpenAPI 契约真源: {openapi_path}", file=sys.stderr)
        return 1
    if not ts_schema_path.exists():
        print(f"[FAIL] 缺少生成的 TypeScript 类型文件: {ts_schema_path}", file=sys.stderr)
        return 1

    committed_openapi = openapi_path.read_bytes()
    committed_ts = ts_schema_path.read_bytes()

    live_openapi: Optional[bytes] = None
    if _safe_has_module("fastapi") and _safe_has_module("sqlalchemy"):
        live_openapi = export_live_openapi_bytes(repo_root)
    elif require_live:
        print(
            "[FAIL] --require-live 已启用，但当前 Python 环境未安装 fastapi/sqlalchemy",
            file=sys.stderr,
        )
        return 1
    else:
        print(
            "[NOTE] 当前环境未安装 fastapi，跳过实时后端 OpenAPI 导出校验（由 CI pr-agent-tests 强制执行）"
        )

    generated_ts: Optional[bytes] = None
    if find_openapi_typescript_bin(frontend_dir) is not None:
        generated_ts = generate_ts_schema_bytes(openapi_path, frontend_dir=frontend_dir)
    elif require_ts:
        print(
            f"[FAIL] --require-ts 已启用，但未找到 openapi-typescript（{frontend_dir}）",
            file=sys.stderr,
        )
        return 1
    else:
        print(
            "[NOTE] 未安装 openapi-typescript，跳过 schema.d.ts 重生校验（由 CI lint 强制执行）"
        )

    issues = check_contract_bytes(
        committed_openapi_bytes=committed_openapi,
        committed_ts_bytes=committed_ts,
        live_openapi_bytes=live_openapi,
        generated_ts_bytes=generated_ts,
    )
    if issues:
        for item in issues:
            print(f"[FAIL] openapi-drift: {item}", file=sys.stderr)
        print(
            "修复命令：.venv/bin/python tools/dev/export_openapi.py --write",
            file=sys.stderr,
        )
        return 1

    parsed = json.loads(committed_openapi.decode("utf-8"))
    modes = []
    if live_openapi is not None:
        modes.append("live-backend")
    if generated_ts is not None:
        modes.append("ts-codegen")
    mode_str = "+".join(modes) if modes else "offline-schema"
    print(
        f"[OK] openapi-drift 通过（{mode_str}；{len(parsed['paths'])} 路径 / "
        f"{len(parsed['components']['schemas'])} Schemas，零漂移）"
    )
    return 0


def run_self_test() -> int:
    """红绿双向自证：验证正常契约放行，且字段类型/新增路径/TS 过期/非规范 JSON 均必红。"""
    base_doc = {
        "openapi": "3.1.0",
        "info": {"title": "Test", "version": "1.0.0"},
        "paths": {
            "/api/v2/demo": {
                "get": {
                    "responses": {
                        "200": {"description": "OK"},
                    }
                }
            }
        },
        "components": {
            "schemas": {
                "DemoOut": {
                    "type": "object",
                    "properties": {"count": {"type": "integer"}},
                    "required": ["count"],
                }
            }
        },
    }
    canonical = canonicalize_openapi_bytes(base_doc)
    good_ts = "export interface paths { '/api/v2/demo': {}; }\n".encode("utf-8")

    # 1. 正向全绿
    ok_issues = check_contract_bytes(
        committed_openapi_bytes=canonical,
        committed_ts_bytes=good_ts,
        live_openapi_bytes=canonical,
        generated_ts_bytes=good_ts,
    )
    assert ok_issues == [], f"合法样例不应报错: {ok_issues}"

    # 2. 变异 A：后端 Schema 字段类型变更（integer -> string）未刷新 openapi.json → 必红
    mutated_type_doc = json.loads(canonical.decode("utf-8"))
    mutated_type_doc["components"]["schemas"]["DemoOut"]["properties"]["count"]["type"] = "string"
    type_issues = check_contract_bytes(
        committed_openapi_bytes=canonical,
        committed_ts_bytes=good_ts,
        live_openapi_bytes=canonicalize_openapi_bytes(mutated_type_doc),
        generated_ts_bytes=good_ts,
    )
    assert any("DemoOut" in msg for msg in type_issues), f"字段类型变异未拦截: {type_issues}"

    # 3. 变异 B：后端新增路径未刷新 openapi.json → 必红
    mutated_path_doc = json.loads(canonical.decode("utf-8"))
    mutated_path_doc["paths"]["/api/v2/new-endpoint"] = {"post": {"responses": {"200": {"description": "OK"}}}}
    path_issues = check_contract_bytes(
        committed_openapi_bytes=canonical,
        committed_ts_bytes=good_ts,
        live_openapi_bytes=canonicalize_openapi_bytes(mutated_path_doc),
        generated_ts_bytes=good_ts,
    )
    assert any("/api/v2/new-endpoint" in msg for msg in path_issues), f"新增路径变异未拦截: {path_issues}"

    # 4. 变异 C：openapi.json 更新但 schema.d.ts 过期 → 必红
    stale_ts = "export interface paths { '/api/v2/stale': {}; }\n".encode("utf-8")
    ts_issues = check_contract_bytes(
        committed_openapi_bytes=canonical,
        committed_ts_bytes=stale_ts,
        live_openapi_bytes=canonical,
        generated_ts_bytes=good_ts,
    )
    assert any("schema.d.ts" in msg for msg in ts_issues), f"TS 漂移未拦截: {ts_issues}"

    # 5. 变异 D：非 3.1 版本与非规范格式 JSON → 必红
    bad_ver_doc = json.loads(canonical.decode("utf-8"))
    bad_ver_doc["openapi"] = "3.0.3"
    bad_raw = json.dumps(bad_ver_doc, sort_keys=False).encode("utf-8")
    bad_issues = check_contract_bytes(
        committed_openapi_bytes=bad_raw,
        committed_ts_bytes=good_ts,
    )
    assert len(bad_issues) >= 2, f"坏版本与非规范格式未拦截: {bad_issues}"

    # 6. 裸环境安全探测（不存在的父包不得抛 ModuleNotFoundError）
    assert _safe_has_module("nonexistent_pkg_xyz.sub.module") is False

    # 7. FastAPI 小版本 UploadFile 二进制字段规范化等价性
    old_upload = {"type": "string", "contentMediaType": "application/octet-stream", "title": "File"}
    new_upload = {
        "type": "string",
        "format": "binary",
        "contentMediaType": "application/octet-stream",
        "title": "File",
    }
    assert canonicalize_openapi_bytes(old_upload) == canonicalize_openapi_bytes(new_upload)

    print(
        "[OK] export_openapi self-test 通过"
        "（合法全绿 / Schema 字段变异 / 新增路径 / TS 过期 / 非 3.1 与非规范 JSON 全拦截）"
    )
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="V2 FastAPI OpenAPI 3.1 导出与零漂移门禁")
    parser.add_argument("--write", action="store_true", help="重新导出 openapi.json 与 schema.d.ts")
    parser.add_argument("--check", action="store_true", help="检查契约文件是否与后端/TS 生成一致")
    parser.add_argument("--require-live", action="store_true", help="强制要求执行实时 FastAPI 导出比对")
    parser.add_argument("--require-ts", action="store_true", help="强制要求执行 openapi-typescript 重生比对")
    parser.add_argument("--self-test", action="store_true", help="执行红绿双向自证")
    args = parser.parse_args(argv)

    if args.self_test:
        rc = run_self_test()
        if rc != 0 or (not args.write and not args.check):
            return rc

    if args.write:
        return run_write()

    if args.check:
        return run_check(require_live=args.require_live, require_ts=args.require_ts)

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
