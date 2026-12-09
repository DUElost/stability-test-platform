#!/usr/bin/env python3
"""V2 跨语言 Protobuf 契约代码生成与漂移守卫（ADR-0075 D5）。

唯一权威源：`contracts/proto/agent_v2.proto`
Python 生成目标：`backend/core/proto_v2/`（位于 core 层，符合 .importlinter C1/C4）

用法（仓库根）::

    .venv/bin/python tools/dev/gen_proto_v2.py              # 生成 Python stub + 摘要清单
    .venv/bin/python tools/dev/gen_proto_v2.py --check      # 校验零漂移（CI / 本地门禁）
    .venv/bin/python tools/dev/gen_proto_v2.py --self-test  # 红绿双向离线自测

漂移检出分两层：
1. 始终执行（零外部二进制依赖，适配 CI 裸 Python 环境）：
   - 解析 `contracts/proto/agent_v2.proto` 校验 package、message/enum 声明与字段号唯一性；
   - 比对 `backend/core/proto_v2/_manifest.py` 中登记的 `SOURCE_PROTO_SHA256`；
   - 导入 `backend.core.proto_v2.agent_v2_pb2` 验证每个 message/enum 描述符与 `.proto` 声明一致。
2. 当本机具备 `protoc` 或 `grpc_tools.protoc` 时，额外在临时目录重跑真实编译并逐字节比对
   `agent_v2_pb2.py` 与 `agent_v2_pb2.pyi`。
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PROTO_DIR = REPO_ROOT / "contracts" / "proto"
PROTO_FILE = PROTO_DIR / "agent_v2.proto"
PY_OUT_DIR = REPO_ROOT / "backend" / "core" / "proto_v2"
MANIFEST_FILE = PY_OUT_DIR / "_manifest.py"
INIT_FILE = PY_OUT_DIR / "__init__.py"
PB2_FILE = PY_OUT_DIR / "agent_v2_pb2.py"
PYI_FILE = PY_OUT_DIR / "agent_v2_pb2.pyi"

_MSG_RE = re.compile(r"^\s*message\s+([A-Za-z_][A-Za-z0-9_]*)\s*\{", re.M)
_ENUM_RE = re.compile(r"^\s*enum\s+([A-Za-z_][A-Za-z0-9_]*)\s*\{", re.M)
_PKG_RE = re.compile(r"^\s*package\s+([A-Za-z0-9_.]+)\s*;", re.M)
_FIELD_NUM_RE = re.compile(r"=\s*(\d+)\s*;")
_MANIFEST_SHA_RE = re.compile(r'^SOURCE_PROTO_SHA256\s*=\s*"([0-9a-f]{64})"$', re.M)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def parse_proto_surface(proto_text: str) -> tuple[str | None, set[str], set[str], list[str]]:
    """纯函数：提取 package、顶层 message 集、enum 集并检出明显结构错误。"""
    errors: list[str] = []
    pkg_match = _PKG_RE.search(proto_text)
    package = pkg_match.group(1) if pkg_match else None
    if not package:
        errors.append("agent_v2.proto 缺少 package 声明")

    messages = set(_MSG_RE.findall(proto_text))
    enums = set(_ENUM_RE.findall(proto_text))
    if not messages:
        errors.append("agent_v2.proto 未声明任何 message")
    if not enums:
        errors.append("agent_v2.proto 未声明任何 enum")

    # 按块检查每个 message/enum 内部是否存在重复字段号
    block_kind = None
    block_name = ""
    depth = 0
    seen_tags: set[int] = set()
    for lineno, raw_line in enumerate(proto_text.splitlines(), 1):
        line = raw_line.split("//", 1)[0].strip()
        if not line:
            continue
        if depth == 0:
            m_msg = _MSG_RE.match(line)
            m_enum = _ENUM_RE.match(line)
            if m_msg:
                block_kind, block_name = "message", m_msg.group(1)
                seen_tags = set()
            elif m_enum:
                block_kind, block_name = "enum", m_enum.group(1)
                seen_tags = set()
        # 计算进入本行 '{' 后的有效深度，兼容单行 `message Bad { a = 1; b = 1; }` 与多行块
        effective_depth = depth + line.count("{")
        if block_kind is not None and effective_depth >= 1:
            body_part = line.split("{", 1)[1] if depth == 0 and "{" in line else line
            for raw_tag in _FIELD_NUM_RE.findall(body_part):
                tag = int(raw_tag)
                if block_kind == "message" and tag <= 0:
                    errors.append(f"line {lineno}: message {block_name} 含非法字段号 {tag}")
                if tag in seen_tags:
                    errors.append(f"line {lineno}: {block_kind} {block_name} 字段号重复 {tag}")
                seen_tags.add(tag)
        depth += line.count("{") - line.count("}")
        if depth <= 0:
            depth = 0
            block_kind = None
            block_name = ""
            seen_tags = set()

    return package, messages, enums, errors


def _find_protoc_cmd(protoc_python: str | None = None) -> list[str] | None:
    if protoc_python:
        return [protoc_python, "-m", "grpc_tools.protoc"]
    if shutil.which("protoc"):
        return ["protoc"]
    for candidate in (
        sys.executable,
        "/tmp/stp-codegen-venv/bin/python",
    ):
        if not Path(candidate).is_file():
            continue
        probe = subprocess.run(
            [candidate, "-c", "import grpc_tools.protoc"],
            capture_output=True,
            text=True,
        )
        if probe.returncode == 0:
            return [candidate, "-m", "grpc_tools.protoc"]
    return None


def _run_protoc(protoc_cmd: list[str], proto_dir: Path, proto_file: Path, out_dir: Path) -> None:
    cmd = [
        *protoc_cmd,
        f"-I{proto_dir}",
        f"--python_out={out_dir}",
        f"--pyi_out={out_dir}",
        str(proto_file),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"protoc 编译失败 (rc={res.returncode}):\n{res.stderr or res.stdout}")


def _render_manifest(proto_sha: str, package: str) -> str:
    return (
        '"""Auto-generated Protobuf contract manifest (DO NOT EDIT).\n'
        "\n"
        "Regenerate via: .venv/bin/python tools/dev/gen_proto_v2.py\n"
        '"""\n'
        "\n"
        f'SOURCE_PROTO_PATH = "contracts/proto/agent_v2.proto"\n'
        f'SOURCE_PROTO_PACKAGE = "{package}"\n'
        f'SOURCE_PROTO_SHA256 = "{proto_sha}"\n'
    )


def _render_init() -> str:
    return (
        '"""V2 跨语言 Protobuf 契约 Python 绑定（ADR-0075 D5，由 contracts/proto/agent_v2.proto 生成）。"""\n'
        "\n"
        "from backend.core.proto_v2 import agent_v2_pb2\n"
        "from backend.core.proto_v2._manifest import (\n"
        "    SOURCE_PROTO_PACKAGE,\n"
        "    SOURCE_PROTO_PATH,\n"
        "    SOURCE_PROTO_SHA256,\n"
        ")\n"
        "\n"
        "__all__ = [\n"
        '    "SOURCE_PROTO_PACKAGE",\n'
        '    "SOURCE_PROTO_PATH",\n'
        '    "SOURCE_PROTO_SHA256",\n'
        '    "agent_v2_pb2",\n'
        "]\n"
    )


def generate(protoc_python: str | None = None) -> int:
    if not PROTO_FILE.is_file():
        print(f"[FAIL] 找不到契约源文件：{PROTO_FILE}", file=sys.stderr)
        return 1

    proto_bytes = PROTO_FILE.read_bytes()
    proto_text = proto_bytes.decode("utf-8")
    package, messages, enums, errors = parse_proto_surface(proto_text)
    if errors:
        for err in errors:
            print(f"[FAIL] proto 语法校验失败：{err}", file=sys.stderr)
        return 1

    protoc_cmd = _find_protoc_cmd(protoc_python)
    if protoc_cmd is None:
        print(
            "[FAIL] 未检测到 protoc 或 grpc_tools.protoc；请安装 protoc 或指定 --protoc-python",
            file=sys.stderr,
        )
        return 1

    PY_OUT_DIR.mkdir(parents=True, exist_ok=True)
    _run_protoc(protoc_cmd, PROTO_DIR, PROTO_FILE, PY_OUT_DIR)

    proto_sha = sha256_bytes(proto_bytes)
    MANIFEST_FILE.write_text(_render_manifest(proto_sha, package or ""), encoding="utf-8")
    INIT_FILE.write_text(_render_init(), encoding="utf-8")
    print(
        f"[OK] 已生成 {PY_OUT_DIR.relative_to(REPO_ROOT)} "
        f"(messages={len(messages)}, enums={len(enums)}, sha256={proto_sha[:12]})"
    )
    return 0


def check_drift(
    proto_file: Path = PROTO_FILE,
    out_dir: Path = PY_OUT_DIR,
    protoc_python: str | None = None,
    *,
    verify_descriptors: bool = True,
) -> list[str]:
    issues: list[str] = []
    if not proto_file.is_file():
        return [f"缺少契约源文件：{proto_file}"]

    proto_bytes = proto_file.read_bytes()
    proto_text = proto_bytes.decode("utf-8")
    expected_sha = sha256_bytes(proto_bytes)

    package, messages, enums, parse_errors = parse_proto_surface(proto_text)
    issues.extend(parse_errors)

    manifest_path = out_dir / "_manifest.py"
    pb2_path = out_dir / "agent_v2_pb2.py"
    pyi_path = out_dir / "agent_v2_pb2.pyi"

    for required in (manifest_path, pb2_path, pyi_path):
        if not required.is_file():
            issues.append(f"缺少生成产物：{required}")
    if issues:
        return issues

    manifest_text = manifest_path.read_text(encoding="utf-8")
    m_sha = _MANIFEST_SHA_RE.search(manifest_text)
    if not m_sha:
        issues.append(f"{manifest_path} 缺少 SOURCE_PROTO_SHA256 声明")
    elif m_sha.group(1) != expected_sha:
        issues.append(
            f"proto 摘要漂移：_manifest.py={m_sha.group(1)[:12]} != "
            f"agent_v2.proto={expected_sha[:12]}（请运行 gen_proto_v2.py 重新生成）"
        )

    pyi_text = pyi_path.read_text(encoding="utf-8")
    pyi_classes = set(re.findall(r"^class\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", pyi_text, re.M))
    missing_in_pyi = sorted((messages | enums) - pyi_classes)
    if missing_in_pyi:
        issues.append(f"agent_v2_pb2.pyi 缺少声明：{missing_in_pyi}")

    if (
        verify_descriptors
        and pb2_path.is_file()
        and importlib.util.find_spec("google.protobuf.runtime_version") is not None
    ):
        try:
            # 直接按文件路径加载 *_pb2.py，不触发 backend.core.__init__ 的 DATABASE_URL 副作用，
            # 确保门禁在无 .env.backend 的干净 CI / worktree 环境下确定性运行。
            spec = importlib.util.spec_from_file_location("_stp_agent_v2_pb2_check", pb2_path)
            if spec is None or spec.loader is None:
                raise RuntimeError(f"无法构造模块 spec：{pb2_path}")
            pb2_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(pb2_mod)
            desc = pb2_mod.DESCRIPTOR
            if desc.package != package:
                issues.append(f"描述符 package 失配：pb2={desc.package!r} != proto={package!r}")
            actual_msgs = set(desc.message_types_by_name.keys())
            actual_enums = set(desc.enum_types_by_name.keys())
            if actual_msgs != messages:
                issues.append(
                    f"message 集合漂移：missing={sorted(messages - actual_msgs)} "
                    f"extra={sorted(actual_msgs - messages)}"
                )
            if actual_enums != enums:
                issues.append(
                    f"enum 集合漂移：missing={sorted(enums - actual_enums)} "
                    f"extra={sorted(actual_enums - enums)}"
                )
        except Exception as exc:
            issues.append(f"导入 agent_v2_pb2 描述符失败：{exc}")

    protoc_cmd = _find_protoc_cmd(protoc_python)
    if protoc_cmd is not None and not issues:
        with tempfile.TemporaryDirectory(prefix="stp-proto-check-") as tmp:
            tmp_dir = Path(tmp)
            try:
                _run_protoc(protoc_cmd, proto_file.parent, proto_file, tmp_dir)
            except Exception as exc:
                issues.append(str(exc))
            else:
                for fname in ("agent_v2_pb2.py", "agent_v2_pb2.pyi"):
                    fresh = (tmp_dir / fname).read_bytes()
                    committed = (out_dir / fname).read_bytes()
                    if fresh != committed:
                        issues.append(
                            f"生成文件 {fname} 与当前 protoc 输出不一致（请运行 gen_proto_v2.py 重新生成）"
                        )

    return issues


def run_self_test() -> int:
    failures: list[str] = []

    valid_proto = (
        'syntax = "proto3";\n'
        "package demo.v2;\n"
        "enum State { STATE_UNSPECIFIED = 0; STATE_OK = 1; }\n"
        "message Ping { string id = 1; State state = 2; }\n"
    )
    pkg, msgs, enums, errs = parse_proto_surface(valid_proto)
    if errs or pkg != "demo.v2" or msgs != {"Ping"} or enums != {"State"}:
        failures.append(f"合法 proto 解析失败：pkg={pkg} msgs={msgs} enums={enums} errs={errs}")

    dup_proto = (
        'syntax = "proto3";\n'
        "package demo.v2;\n"
        "enum State { STATE_UNSPECIFIED = 0; }\n"
        "message Bad { string a = 1; string b = 1; }\n"
    )
    _, _, _, dup_errs = parse_proto_surface(dup_proto)
    if not dup_errs:
        failures.append("重复字段号未被拦")

    with tempfile.TemporaryDirectory(prefix="stp-proto-selftest-") as tmp:
        root = Path(tmp)
        pfile = root / "agent_v2.proto"
        out = root / "out"
        out.mkdir()
        pfile.write_text(valid_proto, encoding="utf-8")
        (out / "agent_v2_pb2.py").write_text("# stub\n", encoding="utf-8")
        (out / "agent_v2_pb2.pyi").write_text("# stub\n", encoding="utf-8")
        (out / "_manifest.py").write_text(
            _render_manifest("0" * 64, "demo.v2"), encoding="utf-8"
        )
        drift_errs = check_drift(pfile, out, verify_descriptors=False)
        if not any("摘要漂移" in e for e in drift_errs):
            failures.append(f"摘要漂移未被拦：{drift_errs}")

    if failures:
        for item in failures:
            print(f"[FAIL] self-test: {item}", file=sys.stderr)
        return 1
    print("[OK] gen_proto_v2 self-test 通过（合法解析 / 重复字段号 / 摘要漂移三态自证）")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="V2 Protobuf contract codegen & drift guard")
    parser.add_argument("--check", action="store_true", help="检查生成产物是否与 .proto 零漂移")
    parser.add_argument("--self-test", action="store_true", help="运行离线红绿自测")
    parser.add_argument("--protoc-python", default=None, help="指定含 grpc_tools.protoc 的 python 路径")
    args = parser.parse_args()

    if args.self_test:
        return run_self_test()
    if args.check:
        issues = check_drift(protoc_python=args.protoc_python)
        if issues:
            for item in issues:
                print(f"[FAIL] proto-drift: {item}", file=sys.stderr)
            return 1
        print("[OK] proto-drift 通过（agent_v2.proto ↔ backend/core/proto_v2 零漂移）")
        return 0
    return generate(protoc_python=args.protoc_python)


if __name__ == "__main__":
    sys.exit(main())
