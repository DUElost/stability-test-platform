#!/usr/bin/env python3
"""V2 跨语言 Protobuf 契约代码生成与字段级漂移守卫（ADR-0075 D5）。

唯一权威源：`contracts/proto/agent_v2.proto`
Python 生成目标：`backend/core/proto_v2/`（位于 core 层，符合 .importlinter C1/C4）
Go 生成目标：`agent-go/internal/proto/v2/agent_v2.pb.go`（独立 Go Agent 模块）

用法（仓库根）::

    .venv/bin/python tools/dev/gen_proto_v2.py              # 同步生成 Python + Go stub 与摘要清单
    .venv/bin/python tools/dev/gen_proto_v2.py --check      # 校验零漂移（CI / 本地门禁）
    .venv/bin/python tools/dev/gen_proto_v2.py --self-test  # 红绿双向离线自测

漂移检出分三层（前两层纯标准库，零第三方依赖，适配无 google.protobuf/protoc/go 的 CI lint runner）：
1. 源与产物摘要校验：比对 `_manifest.py` 记录的 `SOURCE_PROTO_SHA256`、`PB2_SHA256`、`PYI_SHA256`、`GO_PB_SHA256`；
2. 字段级语义全量比对（即使人工篡改 `_manifest.py` 摘要也能 100% 检出）：
   - 解析 `agent_v2.proto` 全量 `package`、`go_package`、每个 `enum` 的 `(值名, 编号)`、每个 `message` 的
     `(字段名, 编号, Proto 类型, repeated, oneof)`；
   - 通过纯标准库 Protobuf Wire 解码器解包 `agent_v2_pb2.py` 与 `agent_v2.pb.go` 内嵌的二进制
     `FileDescriptorProto`，逐字段比对类型、编号、基数、oneof 与枚举值；
   - 通过 Python 标准库 `ast` 解析 `agent_v2_pb2.pyi`，逐类逐字段比对 `__slots__`、`*_FIELD_NUMBER` 与类型注解；
   - 通过纯标准库 Go 源码表层解析校验 `agent_v2.pb.go` 的 `package`、枚举常量与 struct 字段/protobuf tag 类型；
3. 当环境具备 `google.protobuf >= 5` 或 `protoc`/`protoc-gen-go` 时，额外执行运行时描述符加载与临时重编译逐字节比对。
"""

from __future__ import annotations

import argparse
import ast
import dataclasses
import hashlib
import importlib.util
import os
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
GO_OUT_DIR = REPO_ROOT / "agent-go" / "internal" / "proto" / "v2"
GO_PB_FILE = GO_OUT_DIR / "agent_v2.pb.go"

# Protobuf FieldDescriptorProto.Type 枚举（google/protobuf/descriptor.proto 固定常量）
_WIRE_TYPE_INT_TO_NAME: dict[int, str] = {
    1: "double",
    2: "float",
    3: "int64",
    4: "uint64",
    5: "int32",
    6: "fixed64",
    7: "fixed32",
    8: "bool",
    9: "string",
    11: "message",
    12: "bytes",
    13: "uint32",
    14: "enum",
    15: "sfixed32",
    16: "sfixed64",
    17: "sint32",
    18: "sint64",
}

_SCALAR_TO_PYI_TYPE: dict[str, str] = {
    "double": "float",
    "float": "float",
    "int64": "int",
    "uint64": "int",
    "int32": "int",
    "fixed64": "int",
    "fixed32": "int",
    "sfixed32": "int",
    "sfixed64": "int",
    "sint32": "int",
    "sint64": "int",
    "uint32": "int",
    "bool": "bool",
    "string": "str",
    "bytes": "bytes",
}

_SCALAR_TO_GO_TYPE: dict[str, str] = {
    "double": "float64",
    "float": "float32",
    "int64": "int64",
    "uint64": "uint64",
    "int32": "int32",
    "fixed64": "uint64",
    "fixed32": "uint32",
    "sfixed32": "int32",
    "sfixed64": "int64",
    "sint32": "int32",
    "sint64": "int64",
    "uint32": "uint32",
    "bool": "bool",
    "string": "string",
    "bytes": "[]byte",
}

_PKG_RE = re.compile(r"^\s*package\s+([A-Za-z0-9_.]+)\s*;", re.M)
_GO_PKG_RE = re.compile(r'^\s*option\s+go_package\s*=\s*"([^"]+)"\s*;', re.M)
_MSG_START_RE = re.compile(r"^message\s+([A-Za-z_][A-Za-z0-9_]*)\s*\{(.*)$")
_ENUM_START_RE = re.compile(r"^enum\s+([A-Za-z_][A-Za-z0-9_]*)\s*\{(.*)$")
_ONEOF_START_RE = re.compile(r"^oneof\s+([A-Za-z_][A-Za-z0-9_]*)\s*\{(.*)$")
_ENUM_VAL_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(-?\d+)\s*;$")
_FIELD_RE = re.compile(
    r"^(?:(repeated|optional)\s+)?([A-Za-z_][A-Za-z0-9_.]*)\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(\d+)\s*;$"
)


@dataclasses.dataclass(frozen=True)
class ProtoField:
    name: str
    number: int
    proto_type: str  # 标量名（如 "uint32"）或枚举/消息短名（如 "WorkflowStage"）
    repeated: bool = False
    oneof: str | None = None


@dataclasses.dataclass(frozen=True)
class ProtoSchema:
    package: str
    go_package: str
    enums: dict[str, dict[str, int]]
    messages: dict[str, dict[str, ProtoField]]


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _strip_comments(proto_text: str) -> str:
    no_block = re.sub(r"/\*.*?\*/", "", proto_text, flags=re.S)
    return "\n".join(line.split("//", 1)[0] for line in no_block.splitlines())


def _split_proto_statements(cleaned: str) -> list[str]:
    """按顶层/块内分号与大括号拆句，保留双引号字符串内的分号（如 go_package 的 ';agentv2'）。"""
    stmts: list[str] = []
    buf: list[str] = []
    in_quotes = False
    escaped = False
    for ch in cleaned:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if in_quotes:
            buf.append(ch)
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_quotes = False
            continue
        if ch == '"':
            in_quotes = True
            buf.append(ch)
        elif ch in ("{", ";"):
            buf.append(ch)
            s = "".join(buf).strip()
            if s:
                stmts.append(s)
            buf = []
        elif ch == "}":
            s = "".join(buf).strip()
            if s:
                stmts.append(s)
            stmts.append("}")
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        stmts.append(tail)
    return stmts


def parse_proto_schema(proto_text: str) -> tuple[ProtoSchema | None, list[str]]:
    """纯标准库解析 proto3 顶层 enum / message / field / oneof，并校验编号唯一性。"""
    errors: list[str] = []
    cleaned = _strip_comments(proto_text)

    pkg_m = _PKG_RE.search(cleaned)
    package = pkg_m.group(1) if pkg_m else ""
    if not package:
        errors.append("agent_v2.proto 缺少 package 声明")

    go_pkg_m = _GO_PKG_RE.search(cleaned)
    go_package = go_pkg_m.group(1) if go_pkg_m else ""

    enums: dict[str, dict[str, int]] = {}
    messages: dict[str, dict[str, ProtoField]] = {}

    block_kind: str | None = None
    block_name = ""
    current_oneof: str | None = None
    seen_tags: set[int] = set()
    depth = 0

    for stmt in _split_proto_statements(cleaned):
        if not stmt:
            continue
        if stmt == "}":
            if depth == 2 and current_oneof is not None:
                current_oneof = None
                depth = 1
            elif depth == 1:
                block_kind = None
                block_name = ""
                seen_tags = set()
                depth = 0
            else:
                depth = max(0, depth - 1)
            continue

        if depth == 0:
            if stmt.startswith(("syntax ", "package ", "option ", "import ")):
                continue
            m_msg = _MSG_START_RE.match(stmt)
            m_enum = _ENUM_START_RE.match(stmt)
            if m_msg:
                block_kind, block_name = "message", m_msg.group(1)
                if block_name in messages:
                    errors.append(f"重复声明 message {block_name}")
                messages[block_name] = {}
                seen_tags = set()
                depth = 1
                continue
            if m_enum:
                block_kind, block_name = "enum", m_enum.group(1)
                if block_name in enums:
                    errors.append(f"重复声明 enum {block_name}")
                enums[block_name] = {}
                seen_tags = set()
                depth = 1
                continue
            errors.append(f"未识别的顶层语句：{stmt}")
            continue

        if block_kind == "enum" and depth == 1:
            ev = _ENUM_VAL_RE.match(stmt)
            if not ev:
                errors.append(f"enum {block_name} 含无法解析条目：{stmt}")
                continue
            val_name, val_num = ev.group(1), int(ev.group(2))
            if val_name in enums[block_name]:
                errors.append(f"enum {block_name} 枚举名重复：{val_name}")
            if val_num in seen_tags:
                errors.append(f"enum {block_name} 枚举编号重复：{val_num}")
            seen_tags.add(val_num)
            enums[block_name][val_name] = val_num
            continue

        if block_kind == "message":
            if depth == 1:
                m_oneof = _ONEOF_START_RE.match(stmt)
                if m_oneof:
                    current_oneof = m_oneof.group(1)
                    depth = 2
                    continue
            fm = _FIELD_RE.match(stmt)
            if not fm:
                errors.append(f"message {block_name} 含无法解析字段：{stmt}")
                continue
            label, ftype, fname, fnum_str = fm.groups()
            fnum = int(fnum_str)
            if fnum <= 0:
                errors.append(f"message {block_name}.{fname} 字段号非法：{fnum}")
            if fnum in seen_tags:
                errors.append(f"message {block_name} 字段号重复：{fnum}")
            if fname in messages[block_name]:
                errors.append(f"message {block_name} 字段名重复：{fname}")
            seen_tags.add(fnum)
            messages[block_name][fname] = ProtoField(
                name=fname,
                number=fnum,
                proto_type=ftype.rsplit(".", 1)[-1],
                repeated=(label == "repeated"),
                oneof=current_oneof,
            )

    if not messages:
        errors.append("agent_v2.proto 未声明任何 message")
    if not enums:
        errors.append("agent_v2.proto 未声明任何 enum")

    # 校验所有字段引用类型必须为合法标量、同文件 enum 或同文件 message
    known_types = set(_SCALAR_TO_PYI_TYPE) | set(enums) | set(messages)
    for mname, fields in messages.items():
        for fld in fields.values():
            if fld.proto_type not in known_types:
                errors.append(f"message {mname}.{fld.name} 引用未知类型：{fld.proto_type}")

    if errors:
        return None, errors
    return ProtoSchema(package=package, go_package=go_package, enums=enums, messages=messages), []


# ── 纯标准库 Protobuf Wire 解码器（解码 pb2 内嵌 FileDescriptorProto）────────────


def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while True:
        if pos >= len(buf):
            raise ValueError("truncated varint")
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return result, pos
        shift += 7
        if shift > 70:
            raise ValueError("varint overflow")


def _iter_wire_fields(buf: bytes) -> list[tuple[int, int, int | bytes]]:
    out: list[tuple[int, int, int | bytes]] = []
    pos = 0
    end = len(buf)
    while pos < end:
        tag, pos = _read_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:
            val, pos = _read_varint(buf, pos)
            out.append((field_num, wire_type, val))
        elif wire_type == 1:
            out.append((field_num, wire_type, buf[pos : pos + 8]))
            pos += 8
        elif wire_type == 2:
            length, pos = _read_varint(buf, pos)
            out.append((field_num, wire_type, buf[pos : pos + length]))
            pos += length
        elif wire_type == 5:
            out.append((field_num, wire_type, buf[pos : pos + 4]))
            pos += 4
        else:
            raise ValueError(f"unsupported wire_type={wire_type}")
    return out


def _decode_enum_descriptor(buf: bytes) -> tuple[str, dict[str, int]]:
    name = ""
    values: dict[str, int] = {}
    for fnum, wtype, val in _iter_wire_fields(buf):
        if fnum == 1 and wtype == 2 and isinstance(val, bytes):
            name = val.decode("utf-8")
        elif fnum == 2 and wtype == 2 and isinstance(val, bytes):
            vname, vnum = "", 0
            for vf, vw, vv in _iter_wire_fields(val):
                if vf == 1 and vw == 2 and isinstance(vv, bytes):
                    vname = vv.decode("utf-8")
                elif vf == 2 and vw == 0 and isinstance(vv, int):
                    vnum = vv
            values[vname] = vnum
    return name, values


def _decode_message_descriptor(buf: bytes) -> tuple[str, dict[str, ProtoField]]:
    name = ""
    oneofs: list[str] = []
    raw_fields: list[bytes] = []
    for fnum, wtype, val in _iter_wire_fields(buf):
        if fnum == 1 and wtype == 2 and isinstance(val, bytes):
            name = val.decode("utf-8")
        elif fnum == 2 and wtype == 2 and isinstance(val, bytes):
            raw_fields.append(val)
        elif fnum == 8 and wtype == 2 and isinstance(val, bytes):
            oname = ""
            for of, ow, ov in _iter_wire_fields(val):
                if of == 1 and ow == 2 and isinstance(ov, bytes):
                    oname = ov.decode("utf-8")
            oneofs.append(oname)

    fields: dict[str, ProtoField] = {}
    for fbuf in raw_fields:
        fname = ""
        fnumber = 0
        flabel = 1
        ftype_code = 0
        ftype_name = ""
        oneof_idx: int | None = None
        for ff, fw, fv in _iter_wire_fields(fbuf):
            if ff == 1 and fw == 2 and isinstance(fv, bytes):
                fname = fv.decode("utf-8")
            elif ff == 3 and fw == 0 and isinstance(fv, int):
                fnumber = fv
            elif ff == 4 and fw == 0 and isinstance(fv, int):
                flabel = fv
            elif ff == 5 and fw == 0 and isinstance(fv, int):
                ftype_code = fv
            elif ff == 6 and fw == 2 and isinstance(fv, bytes):
                ftype_name = fv.decode("utf-8")
            elif ff == 9 and fw == 0 and isinstance(fv, int):
                oneof_idx = fv

        wire_t = _WIRE_TYPE_INT_TO_NAME.get(ftype_code, f"type_{ftype_code}")
        resolved_type = ftype_name.rsplit(".", 1)[-1] if wire_t in ("message", "enum") else wire_t
        oneof_name = (
            oneofs[oneof_idx] if oneof_idx is not None and 0 <= oneof_idx < len(oneofs) else None
        )
        fields[fname] = ProtoField(
            name=fname,
            number=fnumber,
            proto_type=resolved_type,
            repeated=(flabel == 3),
            oneof=oneof_name,
        )
    return name, fields


def _decode_file_descriptor_bytes(serialized: bytes) -> ProtoSchema:
    package = ""
    go_package = ""
    enums: dict[str, dict[str, int]] = {}
    messages: dict[str, dict[str, ProtoField]] = {}

    for fnum, wtype, val in _iter_wire_fields(serialized):
        if fnum == 2 and wtype == 2 and isinstance(val, bytes):
            package = val.decode("utf-8")
        elif fnum == 4 and wtype == 2 and isinstance(val, bytes):
            mname, mfields = _decode_message_descriptor(val)
            messages[mname] = mfields
        elif fnum == 5 and wtype == 2 and isinstance(val, bytes):
            ename, evals = _decode_enum_descriptor(val)
            enums[ename] = evals
        elif fnum == 8 and wtype == 2 and isinstance(val, bytes):
            for of, ow, ov in _iter_wire_fields(val):
                if of == 11 and ow == 2 and isinstance(ov, bytes):
                    go_package = ov.decode("utf-8")

    return ProtoSchema(package=package, go_package=go_package, enums=enums, messages=messages)


def decode_pb2_file_descriptor(pb2_text: str) -> ProtoSchema:
    """从 agent_v2_pb2.py 的 AddSerializedFile(b'...') AST 节点提取并解码完整 Schema。"""
    tree = ast.parse(pb2_text)
    serialized: bytes | None = None
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "AddSerializedFile"
            and len(node.args) == 1
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, bytes)
        ):
            serialized = node.args[0].value
            break
    if serialized is None:
        raise ValueError("agent_v2_pb2.py 缺少 AddSerializedFile(b'...') 描述符字节串")
    return _decode_file_descriptor_bytes(serialized)


_GO_SIMPLE_ESCAPES: dict[str, int] = {
    "a": 0x07,
    "b": 0x08,
    "f": 0x0C,
    "n": 0x0A,
    "r": 0x0D,
    "t": 0x09,
    "v": 0x0B,
    "\\": 0x5C,
    '"': 0x22,
}


def _unescape_go_string_literal(body: str) -> bytes:
    """按 Go 语言规范解码解释型双引号字符串内容为原始字节序列。"""
    out = bytearray()
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if ch != "\\":
            out.extend(ch.encode("utf-8"))
            i += 1
            continue
        i += 1
        if i >= n:
            raise ValueError("Go 字符串转义在末尾截断")
        esc = body[i]
        if esc in _GO_SIMPLE_ESCAPES:
            out.append(_GO_SIMPLE_ESCAPES[esc])
            i += 1
        elif esc == "x":
            if i + 3 > n:
                raise ValueError("Go \\x 转义字节不足")
            out.append(int(body[i + 1 : i + 3], 16))
            i += 3
        elif esc in "01234567":
            if i + 3 > n:
                raise ValueError("Go 八进制转义位数不足")
            out.append(int(body[i : i + 3], 8))
            i += 3
        elif esc == "u":
            if i + 5 > n:
                raise ValueError("Go \\u 转义位数不足")
            out.extend(chr(int(body[i + 1 : i + 5], 16)).encode("utf-8"))
            i += 5
        elif esc == "U":
            if i + 9 > n:
                raise ValueError("Go \\U 转义位数不足")
            out.extend(chr(int(body[i + 1 : i + 9], 16)).encode("utf-8"))
            i += 9
        else:
            raise ValueError(f"不支持的 Go 字符串转义：\\{esc}")
    return bytes(out)


def decode_go_pb_file_descriptor(go_text: str) -> ProtoSchema:
    """从 agent_v2.pb.go 内嵌的 file_*_rawDesc 提取并解码完整 FileDescriptorProto。"""
    # 形态 A（protoc-gen-go >= v1.35）：const file_agent_v2_proto_rawDesc = "" + "\n" + ...
    const_m = re.search(
        r"(?m)^const\s+file_[A-Za-z0-9_]+_rawDesc\s*=\s*(.+?)(?=\n(?:var|func|const|type)\s|\Z)",
        go_text,
        flags=re.S,
    )
    if const_m:
        raw_expr = const_m.group(1)
        literals = re.findall(r'"((?:[^"\\]|\\.)*)"', raw_expr)
        if literals:
            serialized = b"".join(_unescape_go_string_literal(lit) for lit in literals)
            if serialized:
                return _decode_file_descriptor_bytes(serialized)

    # 形态 B（protoc-gen-go < v1.35）：var file_agent_v2_proto_rawDesc = []byte{ 0x0a, ... }
    byte_m = re.search(
        r"var\s+file_[A-Za-z0-9_]+_rawDesc\s*=\s*\[\]byte\{([^}]+)\}",
        go_text,
        flags=re.S,
    )
    if byte_m:
        hex_bytes = [int(tok, 16) for tok in re.findall(r"0x[0-9a-fA-F]{2}", byte_m.group(1))]
        if hex_bytes:
            return _decode_file_descriptor_bytes(bytes(hex_bytes))

    raise ValueError("agent_v2.pb.go 缺少 file_*_rawDesc 二进制描述符定义")


def compare_schemas(expected: ProtoSchema, actual: ProtoSchema, label: str) -> list[str]:
    issues: list[str] = []
    if actual.package != expected.package:
        issues.append(f"{label} package 漂移：actual={actual.package!r} != proto={expected.package!r}")
    if expected.go_package and actual.go_package != expected.go_package:
        issues.append(
            f"{label} go_package 漂移：actual={actual.go_package!r} != proto={expected.go_package!r}"
        )

    if set(actual.enums) != set(expected.enums):
        issues.append(
            f"{label} enum 集合漂移：missing={sorted(set(expected.enums) - set(actual.enums))} "
            f"extra={sorted(set(actual.enums) - set(expected.enums))}"
        )
    for ename in sorted(set(expected.enums) & set(actual.enums)):
        if actual.enums[ename] != expected.enums[ename]:
            issues.append(
                f"{label} enum {ename} 值定义漂移："
                f"actual={actual.enums[ename]} != proto={expected.enums[ename]}"
            )

    if set(actual.messages) != set(expected.messages):
        issues.append(
            f"{label} message 集合漂移：missing={sorted(set(expected.messages) - set(actual.messages))} "
            f"extra={sorted(set(actual.messages) - set(expected.messages))}"
        )
    for mname in sorted(set(expected.messages) & set(actual.messages)):
        exp_fields = expected.messages[mname]
        act_fields = actual.messages[mname]
        if set(act_fields) != set(exp_fields):
            issues.append(
                f"{label} message {mname} 字段集漂移："
                f"missing={sorted(set(exp_fields) - set(act_fields))} "
                f"extra={sorted(set(act_fields) - set(exp_fields))}"
            )
        for fname in sorted(set(exp_fields) & set(act_fields)):
            ef, af = exp_fields[fname], act_fields[fname]
            if af != ef:
                issues.append(
                    f"{label} 字段 {mname}.{fname} 漂移："
                    f"actual=(num={af.number}, type={af.proto_type}, repeated={af.repeated}, oneof={af.oneof}) != "
                    f"proto=(num={ef.number}, type={ef.proto_type}, repeated={ef.repeated}, oneof={ef.oneof})"
                )
    return issues


# ── 纯标准库 .pyi AST 字段类型校验 ────────────────────────────────────────────


def _expected_pyi_annotation(field: ProtoField, schema: ProtoSchema) -> str:
    if field.proto_type in _SCALAR_TO_PYI_TYPE:
        inner = _SCALAR_TO_PYI_TYPE[field.proto_type]
        return f"_containers.RepeatedScalarFieldContainer[{inner}]" if field.repeated else inner
    if field.proto_type in schema.enums:
        if field.repeated:
            return f"_containers.RepeatedScalarFieldContainer[{field.proto_type}]"
        return field.proto_type
    if field.repeated:
        return f"_containers.RepeatedCompositeFieldContainer[{field.proto_type}]"
    return field.proto_type


def check_pyi_surface(pyi_text: str, schema: ProtoSchema) -> list[str]:
    """解析 agent_v2_pb2.pyi 的 AST，逐类逐字段校验枚举值、__slots__、字段号常量与类型注解。"""
    issues: list[str] = []
    try:
        tree = ast.parse(pyi_text)
    except SyntaxError as exc:
        return [f"agent_v2_pb2.pyi 语法错误：{exc}"]

    classes: dict[str, ast.ClassDef] = {
        node.name: node for node in tree.body if isinstance(node, ast.ClassDef)
    }

    expected_classes = set(schema.enums) | set(schema.messages)
    missing = sorted(expected_classes - set(classes))
    if missing:
        issues.append(f"agent_v2_pb2.pyi 缺少类声明：{missing}")

    for ename, evals in sorted(schema.enums.items()):
        cls = classes.get(ename)
        if cls is None:
            continue
        actual_names = {
            stmt.target.id
            for stmt in cls.body
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)
        }
        if actual_names != set(evals):
            issues.append(
                f"agent_v2_pb2.pyi enum {ename} 成员漂移："
                f"missing={sorted(set(evals) - actual_names)} "
                f"extra={sorted(actual_names - set(evals))}"
            )

    for mname, fields in sorted(schema.messages.items()):
        cls = classes.get(mname)
        if cls is None:
            continue
        ann_map: dict[str, str] = {}
        slots: tuple[str, ...] | None = None
        for stmt in cls.body:
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                ann_map[stmt.target.id] = ast.unparse(stmt.annotation)
            elif (
                isinstance(stmt, ast.Assign)
                and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
                and stmt.targets[0].id == "__slots__"
                and isinstance(stmt.value, ast.Tuple)
            ):
                slots = tuple(
                    elt.value
                    for elt in stmt.value.elts
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                )

        if slots is not None and set(slots) != set(fields):
            issues.append(
                f"agent_v2_pb2.pyi {mname}.__slots__ 漂移："
                f"actual={sorted(slots)} != proto={sorted(fields)}"
            )

        for fname, fld in sorted(fields.items()):
            const_name = f"{fname.upper()}_FIELD_NUMBER"
            if const_name not in ann_map:
                issues.append(f"agent_v2_pb2.pyi {mname} 缺少 {const_name}")
            expected_ann = _expected_pyi_annotation(fld, schema)
            actual_ann = ann_map.get(fname)
            if actual_ann != expected_ann:
                issues.append(
                    f"agent_v2_pb2.pyi 字段 {mname}.{fname} 类型漂移："
                    f"actual={actual_ann!r} != expected={expected_ann!r}"
                )

    return issues


# ── 纯标准库 agent_v2.pb.go Go 声明表层校验 ───────────────────────────────────


def _expected_go_package_name(go_package: str) -> str:
    if ";" in go_package:
        return go_package.rsplit(";", 1)[-1].strip()
    return go_package.rstrip("/").rsplit("/", 1)[-1].strip()


def _expected_go_type(field: ProtoField, schema: ProtoSchema) -> str:
    if field.proto_type in _SCALAR_TO_GO_TYPE:
        base = _SCALAR_TO_GO_TYPE[field.proto_type]
        return f"[]{base}" if field.repeated else base
    if field.proto_type in schema.enums:
        return f"[]{field.proto_type}" if field.repeated else field.proto_type
    # message
    return f"[]*{field.proto_type}" if field.repeated else f"*{field.proto_type}"


_GO_STRUCT_RE = re.compile(r"(?ms)^type\s+([A-Za-z_][A-Za-z0-9_]*)\s+struct\s*\{(.*?)^\}")
_GO_PB_FIELD_RE = re.compile(
    r"^\s*([A-Z][A-Za-z0-9_]*)\s+([^\s`]+)\s+`[^`]*protobuf:\"([^\"]+)\"[^`]*`"
)
_GO_ENUM_TYPE_RE = re.compile(r"(?m)^type\s+([A-Za-z_][A-Za-z0-9_]*)\s+int32\s*$")
_GO_ENUM_CONST_RE = re.compile(
    r"(?m)^\s*([A-Za-z_][A-Za-z0-9_]*)\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(-?\d+)\s*$"
)


def _expected_go_wire_kind(field: ProtoField, schema: ProtoSchema) -> str:
    wire_map = {
        "int32": "varint",
        "int64": "varint",
        "uint32": "varint",
        "uint64": "varint",
        "bool": "varint",
        "sint32": "zigzag32",
        "sint64": "zigzag64",
        "fixed32": "fixed32",
        "sfixed32": "fixed32",
        "float": "fixed32",
        "fixed64": "fixed64",
        "sfixed64": "fixed64",
        "double": "fixed64",
        "string": "bytes",
        "bytes": "bytes",
    }
    if field.proto_type in wire_map:
        return wire_map[field.proto_type]
    if field.proto_type in schema.enums:
        return "varint"
    return "bytes"


def _parse_go_pb_tag(tag: str) -> tuple[str, int, bool, str, bool] | None:
    parts = tag.split(",")
    if len(parts) < 4:
        return None
    wire_kind = parts[0]
    try:
        number = int(parts[1])
    except ValueError:
        return None
    repeated = parts[2] == "rep"
    proto_name = ""
    is_oneof = False
    for part in parts[3:]:
        if part.startswith("name="):
            proto_name = part[5:]
        elif part == "oneof":
            is_oneof = True
    if not proto_name:
        return None
    return wire_kind, number, repeated, proto_name, is_oneof


def check_go_pb_surface(go_text: str, schema: ProtoSchema) -> list[str]:
    """纯标准库校验 agent_v2.pb.go 的 package、枚举常量与 struct 字段/protobuf tag 类型。"""
    issues: list[str] = []

    pkg_m = re.search(r"(?m)^package\s+([A-Za-z_][A-Za-z0-9_]*)\s*$", go_text)
    actual_pkg = pkg_m.group(1) if pkg_m else ""
    expected_pkg = _expected_go_package_name(schema.go_package)
    if expected_pkg and actual_pkg != expected_pkg:
        issues.append(f"agent_v2.pb.go package 漂移：actual={actual_pkg!r} != expected={expected_pkg!r}")

    enum_types = set(_GO_ENUM_TYPE_RE.findall(go_text))
    enum_consts: dict[str, dict[str, int]] = {}
    for full_name, type_name, val_str in _GO_ENUM_CONST_RE.findall(go_text):
        prefix = f"{type_name}_"
        if full_name.startswith(prefix):
            short_name = full_name[len(prefix) :]
            enum_consts.setdefault(type_name, {})[short_name] = int(val_str)

    for ename, evals in sorted(schema.enums.items()):
        if ename not in enum_types:
            issues.append(f"agent_v2.pb.go 缺少 enum 类型声明：{ename}")
            continue
        actual_vals = enum_consts.get(ename, {})
        if actual_vals != evals:
            issues.append(
                f"agent_v2.pb.go enum {ename} 常量漂移：actual={actual_vals} != proto={evals}"
            )

    structs: dict[str, str] = {m.group(1): m.group(2) for m in _GO_STRUCT_RE.finditer(go_text)}

    for mname, fields in sorted(schema.messages.items()):
        if mname not in structs:
            issues.append(f"agent_v2.pb.go 缺少 struct 声明：{mname}")
            continue

        # 收集主 struct 以及属于该消息的 oneof wrapper struct（type <Msg>_<Branch> struct）中的全部 protobuf 字段
        found: dict[str, tuple[str, int, bool, str, bool]] = {}
        candidate_bodies: list[tuple[bool, str]] = [(False, structs[mname])]
        wrapper_prefix = f"{mname}_"
        for sname, sbody in structs.items():
            if sname.startswith(wrapper_prefix):
                candidate_bodies.append((True, sbody))

        for is_wrapper, body in candidate_bodies:
            for line in body.splitlines():
                fm = _GO_PB_FIELD_RE.match(line)
                if not fm:
                    continue
                go_type = fm.group(2)
                parsed = _parse_go_pb_tag(fm.group(3))
                if parsed is None:
                    continue
                wire_kind, num, rep, pname, is_oneof = parsed
                if is_wrapper and not is_oneof:
                    continue
                found[pname] = (wire_kind, num, rep, go_type, is_oneof)

        if set(found) != set(fields):
            issues.append(
                f"agent_v2.pb.go struct {mname} 字段集漂移："
                f"missing={sorted(set(fields) - set(found))} "
                f"extra={sorted(set(found) - set(fields))}"
            )

        for fname, fld in sorted(fields.items()):
            if fname not in found:
                continue
            act_wire, act_num, act_rep, act_type, act_oneof = found[fname]
            exp_wire = _expected_go_wire_kind(fld, schema)
            exp_type = _expected_go_type(fld, schema)
            exp_oneof = fld.oneof is not None
            if (act_wire, act_num, act_rep, act_type, act_oneof) != (
                exp_wire,
                fld.number,
                fld.repeated,
                exp_type,
                exp_oneof,
            ):
                issues.append(
                    f"agent_v2.pb.go 字段 {mname}.{fname} 漂移："
                    f"actual=(wire={act_wire!r}, num={act_num}, rep={act_rep}, type={act_type!r}, oneof={act_oneof}) != "
                    f"expected=(wire={exp_wire!r}, num={fld.number}, rep={fld.repeated}, type={exp_type!r}, oneof={exp_oneof})"
                )

    return issues


def _has_protobuf_v5_runtime() -> bool:
    """安全探测 google.protobuf >= 5，缺少父包 google 时绝不抛 ModuleNotFoundError。"""
    try:
        if importlib.util.find_spec("google") is None:
            return False
        if importlib.util.find_spec("google.protobuf") is None:
            return False
        return importlib.util.find_spec("google.protobuf.runtime_version") is not None
    except (ModuleNotFoundError, ImportError):
        return False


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


def _find_protoc_gen_go() -> str | None:
    found = shutil.which("protoc-gen-go")
    if found:
        return found
    candidates = [
        Path.home() / ".local" / "bin" / "protoc-gen-go",
        Path.home() / "go" / "bin" / "protoc-gen-go",
    ]
    gobin = os.environ.get("GOBIN")
    if gobin:
        candidates.insert(0, Path(gobin) / "protoc-gen-go")
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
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
        raise RuntimeError(f"protoc Python 编译失败 (rc={res.returncode}):\n{res.stderr or res.stdout}")


def _run_protoc_go(
    protoc_cmd: list[str],
    protoc_gen_go: str,
    proto_dir: Path,
    proto_file: Path,
    go_out_dir: Path,
) -> None:
    cmd = [
        *protoc_cmd,
        f"-I{proto_dir}",
        f"--plugin=protoc-gen-go={protoc_gen_go}",
        f"--go_out={go_out_dir}",
        "--go_opt=paths=source_relative",
        str(proto_file),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"protoc Go 编译失败 (rc={res.returncode}):\n{res.stderr or res.stdout}")


def _render_manifest(
    proto_sha: str,
    pb2_sha: str,
    pyi_sha: str,
    package: str,
    go_pb_sha: str = "",
) -> str:
    lines = [
        '"""Auto-generated Protobuf contract manifest (DO NOT EDIT).',
        "",
        "Regenerate via: .venv/bin/python tools/dev/gen_proto_v2.py",
        '"""',
        "",
        'SOURCE_PROTO_PATH = "contracts/proto/agent_v2.proto"',
        f'SOURCE_PROTO_PACKAGE = "{package}"',
        f'SOURCE_PROTO_SHA256 = "{proto_sha}"',
        f'PB2_SHA256 = "{pb2_sha}"',
        f'PYI_SHA256 = "{pyi_sha}"',
    ]
    if go_pb_sha:
        lines.append(f'GO_PB_SHA256 = "{go_pb_sha}"')
    return "\n".join(lines) + "\n"


def _render_init(*, include_go_sha: bool = True) -> str:
    imports = []
    exports = []
    if include_go_sha:
        imports.append("    GO_PB_SHA256,")
        exports.append('    "GO_PB_SHA256",')
    imports.extend(
        [
            "    PB2_SHA256,",
            "    PYI_SHA256,",
            "    SOURCE_PROTO_PACKAGE,",
            "    SOURCE_PROTO_PATH,",
            "    SOURCE_PROTO_SHA256,",
        ]
    )
    exports.extend(
        [
            '    "PB2_SHA256",',
            '    "PYI_SHA256",',
            '    "SOURCE_PROTO_PACKAGE",',
            '    "SOURCE_PROTO_PATH",',
            '    "SOURCE_PROTO_SHA256",',
            '    "agent_v2_pb2",',
        ]
    )
    return (
        '"""V2 跨语言 Protobuf 契约 Python 绑定（ADR-0075 D5，由 contracts/proto/agent_v2.proto 生成）。"""\n'
        "\n"
        "from backend.core.proto_v2 import agent_v2_pb2\n"
        "from backend.core.proto_v2._manifest import (\n"
        + "\n".join(imports)
        + "\n)\n\n"
        "__all__ = [\n"
        + "\n".join(exports)
        + "\n]\n"
    )


def _parse_manifest_constants(manifest_text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    tree = ast.parse(manifest_text)
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            out[node.targets[0].id] = node.value.value
    return out


def generate(protoc_python: str | None = None, *, include_go: bool = True) -> int:
    if not PROTO_FILE.is_file():
        print(f"[FAIL] 找不到契约源文件：{PROTO_FILE}", file=sys.stderr)
        return 1

    proto_bytes = PROTO_FILE.read_bytes()
    schema, errors = parse_proto_schema(proto_bytes.decode("utf-8"))
    if errors or schema is None:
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

    protoc_gen_go: str | None = None
    if include_go:
        protoc_gen_go = _find_protoc_gen_go()
        if protoc_gen_go is None:
            print(
                "[FAIL] 未检测到 protoc-gen-go；请安装 google.golang.org/protobuf/cmd/protoc-gen-go 或加 --no-go",
                file=sys.stderr,
            )
            return 1

    PY_OUT_DIR.mkdir(parents=True, exist_ok=True)
    _run_protoc(protoc_cmd, PROTO_DIR, PROTO_FILE, PY_OUT_DIR)

    go_pb_sha = ""
    if include_go and protoc_gen_go is not None:
        GO_OUT_DIR.mkdir(parents=True, exist_ok=True)
        _run_protoc_go(protoc_cmd, protoc_gen_go, PROTO_DIR, PROTO_FILE, GO_OUT_DIR)
        go_pb_sha = sha256_bytes(GO_PB_FILE.read_bytes())
    elif GO_PB_FILE.is_file():
        go_pb_sha = sha256_bytes(GO_PB_FILE.read_bytes())

    proto_sha = sha256_bytes(proto_bytes)
    pb2_sha = sha256_bytes(PB2_FILE.read_bytes())
    pyi_sha = sha256_bytes(PYI_FILE.read_bytes())
    MANIFEST_FILE.write_text(
        _render_manifest(proto_sha, pb2_sha, pyi_sha, schema.package, go_pb_sha=go_pb_sha),
        encoding="utf-8",
    )
    INIT_FILE.write_text(_render_init(include_go_sha=bool(go_pb_sha)), encoding="utf-8")
    go_note = f", go={GO_PB_FILE.relative_to(REPO_ROOT)}" if include_go else ""
    print(
        f"[OK] 已生成 {PY_OUT_DIR.relative_to(REPO_ROOT)}{go_note} "
        f"(messages={len(schema.messages)}, enums={len(schema.enums)}, sha256={proto_sha[:12]})"
    )
    return 0


def check_drift(
    proto_file: Path = PROTO_FILE,
    out_dir: Path = PY_OUT_DIR,
    protoc_python: str | None = None,
    *,
    go_pb_path: Path | None = None,
    verify_descriptors: bool = True,
    allow_compiler: bool = True,
) -> list[str]:
    issues: list[str] = []
    if not proto_file.is_file():
        return [f"缺少契约源文件：{proto_file}"]

    proto_bytes = proto_file.read_bytes()
    expected_proto_sha = sha256_bytes(proto_bytes)
    schema, parse_errors = parse_proto_schema(proto_bytes.decode("utf-8"))
    issues.extend(parse_errors)

    manifest_path = out_dir / "_manifest.py"
    pb2_path = out_dir / "agent_v2_pb2.py"
    pyi_path = out_dir / "agent_v2_pb2.pyi"
    effective_go_pb = go_pb_path if go_pb_path is not None else (GO_PB_FILE if out_dir == PY_OUT_DIR else None)

    required_paths = [manifest_path, pb2_path, pyi_path]
    if effective_go_pb is not None:
        required_paths.append(effective_go_pb)
    for required in required_paths:
        if not required.is_file():
            issues.append(f"缺少生成产物：{required}")
    if issues or schema is None:
        return issues

    pb2_bytes = pb2_path.read_bytes()
    pyi_bytes = pyi_path.read_bytes()
    manifest_consts = _parse_manifest_constants(manifest_path.read_text(encoding="utf-8"))

    if manifest_consts.get("SOURCE_PROTO_SHA256") != expected_proto_sha:
        issues.append(
            f"proto 源摘要漂移：_manifest.py={manifest_consts.get('SOURCE_PROTO_SHA256', '<missing>')[:12]} != "
            f"agent_v2.proto={expected_proto_sha[:12]}（请运行 gen_proto_v2.py 重新生成）"
        )
    if manifest_consts.get("PB2_SHA256") != sha256_bytes(pb2_bytes):
        issues.append("agent_v2_pb2.py 摘要与 _manifest.py 不一致（疑似手工改写生成产物）")
    if manifest_consts.get("PYI_SHA256") != sha256_bytes(pyi_bytes):
        issues.append("agent_v2_pb2.pyi 摘要与 _manifest.py 不一致（疑似手工改写生成产物）")

    # 纯标准库字段级深度比对（不依赖 protoc / google.protobuf / go）
    try:
        pb2_schema = decode_pb2_file_descriptor(pb2_bytes.decode("utf-8"))
    except Exception as exc:
        issues.append(f"解码 agent_v2_pb2.py 二进制描述符失败：{exc}")
    else:
        issues.extend(compare_schemas(schema, pb2_schema, "agent_v2_pb2.py"))

    issues.extend(check_pyi_surface(pyi_bytes.decode("utf-8"), schema))

    if effective_go_pb is not None:
        go_bytes = effective_go_pb.read_bytes()
        if manifest_consts.get("GO_PB_SHA256") != sha256_bytes(go_bytes):
            issues.append("agent_v2.pb.go 摘要与 _manifest.py 不一致（疑似手工改写或未同步生成 Go 绑定）")
        go_text = go_bytes.decode("utf-8")
        try:
            go_schema = decode_go_pb_file_descriptor(go_text)
        except Exception as exc:
            issues.append(f"解码 agent_v2.pb.go 二进制描述符失败：{exc}")
        else:
            issues.extend(compare_schemas(schema, go_schema, "agent_v2.pb.go"))
        issues.extend(check_go_pb_surface(go_text, schema))

    if verify_descriptors and _has_protobuf_v5_runtime():
        try:
            spec = importlib.util.spec_from_file_location("_stp_agent_v2_pb2_check", pb2_path)
            if spec is None or spec.loader is None:
                raise RuntimeError(f"无法构造模块 spec：{pb2_path}")
            pb2_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(pb2_mod)
            desc = pb2_mod.DESCRIPTOR
            if desc.package != schema.package:
                issues.append(
                    f"运行时描述符 package 失配：pb2={desc.package!r} != proto={schema.package!r}"
                )
        except Exception as exc:
            issues.append(f"导入 agent_v2_pb2 运行时描述符失败：{exc}")

    protoc_cmd = _find_protoc_cmd(protoc_python) if allow_compiler else None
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
            protoc_gen_go = _find_protoc_gen_go()
            if effective_go_pb is not None and protoc_gen_go is not None and not issues:
                go_tmp = tmp_dir / "go"
                go_tmp.mkdir()
                try:
                    _run_protoc_go(protoc_cmd, protoc_gen_go, proto_file.parent, proto_file, go_tmp)
                except Exception as exc:
                    issues.append(str(exc))
                else:
                    fresh_go = (go_tmp / "agent_v2.pb.go").read_bytes()
                    committed_go = effective_go_pb.read_bytes()
                    if fresh_go != committed_go:
                        issues.append(
                            "生成文件 agent_v2.pb.go 与当前 protoc-gen-go 输出不一致（请运行 gen_proto_v2.py 重新生成）"
                        )

    return issues


def run_self_test() -> int:
    failures: list[str] = []

    # 1. 合法 proto 解析
    valid_proto = (
        'syntax = "proto3";\n'
        "package demo.v2;\n"
        'option go_package = "example.com/demo/v2;demov2";\n'
        "enum State { STATE_UNSPECIFIED = 0; STATE_OK = 1; }\n"
        "message Ping { string id = 1; uint32 ttl = 2; State state = 3; }\n"
    )
    schema, errs = parse_proto_schema(valid_proto)
    if errs or schema is None or schema.messages["Ping"]["ttl"].proto_type != "uint32":
        failures.append(f"合法 proto 解析失败：schema={schema} errs={errs}")

    # 2. 重复字段号被拦
    dup_proto = (
        'syntax = "proto3";\n'
        "package demo.v2;\n"
        "enum State { STATE_UNSPECIFIED = 0; }\n"
        "message Bad { string a = 1; string b = 1; }\n"
    )
    _, dup_errs = parse_proto_schema(dup_proto)
    if not dup_errs:
        failures.append("重复字段号未被拦")

    # 3. 无编译器 + 伪造全部 SHA256 场景下，修改真实契约字段类型（uint32 -> string）必须被 pb2 / pyi / pb.go 三端同时拦下
    if PROTO_FILE.is_file() and PB2_FILE.is_file() and PYI_FILE.is_file() and GO_PB_FILE.is_file():
        with tempfile.TemporaryDirectory(prefix="stp-proto-selftest-") as tmp:
            root = Path(tmp)
            pfile = root / "agent_v2.proto"
            out = root / "out"
            out.mkdir()
            go_out = root / "agent_v2.pb.go"

            mutated_proto = PROTO_FILE.read_text(encoding="utf-8").replace(
                "uint32 effective_duration_seconds = 10;",
                "string effective_duration_seconds = 10;",
            )
            pfile.write_text(mutated_proto, encoding="utf-8")
            pb2_bytes = PB2_FILE.read_bytes()
            pyi_bytes = PYI_FILE.read_bytes()
            go_bytes = GO_PB_FILE.read_bytes()
            (out / "agent_v2_pb2.py").write_bytes(pb2_bytes)
            (out / "agent_v2_pb2.pyi").write_bytes(pyi_bytes)
            go_out.write_bytes(go_bytes)
            # 刻意伪造一致的摘要，验证不依赖摘要也能检出字段级 Wire 类型漂移
            (out / "_manifest.py").write_text(
                _render_manifest(
                    sha256_bytes(mutated_proto.encode("utf-8")),
                    sha256_bytes(pb2_bytes),
                    sha256_bytes(pyi_bytes),
                    "stp.agent.v2",
                    go_pb_sha=sha256_bytes(go_bytes),
                ),
                encoding="utf-8",
            )
            mut_errs = check_drift(
                pfile, out, go_pb_path=go_out, verify_descriptors=False, allow_compiler=False
            )
            if not any("agent_v2_pb2.py" in e and "effective_duration_seconds" in e for e in mut_errs):
                failures.append(f"无编译器字段类型变异未被 pb2 解码拦截：{mut_errs}")
            if not any("agent_v2_pb2.pyi" in e and "effective_duration_seconds" in e for e in mut_errs):
                failures.append(f"无编译器字段类型变异未被 pyi AST 拦截：{mut_errs}")
            if not any("agent_v2.pb.go" in e and "effective_duration_seconds" in e for e in mut_errs):
                failures.append(f"无编译器字段类型变异未被 pb.go 解码/表层拦截：{mut_errs}")

            # 4. 仅篡改 .pyi 字段注解类型（同时伪造摘要），必须被 .pyi AST 拦下
            pfile.write_bytes(PROTO_FILE.read_bytes())
            mutated_pyi = pyi_bytes.decode("utf-8").replace(
                "effective_duration_seconds: int",
                "effective_duration_seconds: str",
                1,
            )
            (out / "agent_v2_pb2.pyi").write_text(mutated_pyi, encoding="utf-8")
            (out / "_manifest.py").write_text(
                _render_manifest(
                    sha256_bytes(PROTO_FILE.read_bytes()),
                    sha256_bytes(pb2_bytes),
                    sha256_bytes(mutated_pyi.encode("utf-8")),
                    "stp.agent.v2",
                    go_pb_sha=sha256_bytes(go_bytes),
                ),
                encoding="utf-8",
            )
            pyi_errs = check_drift(
                pfile, out, go_pb_path=go_out, verify_descriptors=False, allow_compiler=False
            )
            if not any("agent_v2_pb2.pyi" in e and "effective_duration_seconds" in e for e in pyi_errs):
                failures.append(f".pyi 字段类型篡改未被拦截：{pyi_errs}")

            # 5. 仅篡改 agent_v2.pb.go struct 字段类型（保留 rawDesc 不动且伪造摘要），必须被 Go 表层检查拦下
            (out / "agent_v2_pb2.pyi").write_bytes(pyi_bytes)
            mutated_go = re.sub(
                r"(EffectiveDurationSeconds\s+)uint32",
                r"\1string",
                go_bytes.decode("utf-8"),
                count=1,
            )
            go_out.write_text(mutated_go, encoding="utf-8")
            (out / "_manifest.py").write_text(
                _render_manifest(
                    sha256_bytes(PROTO_FILE.read_bytes()),
                    sha256_bytes(pb2_bytes),
                    sha256_bytes(pyi_bytes),
                    "stp.agent.v2",
                    go_pb_sha=sha256_bytes(mutated_go.encode("utf-8")),
                ),
                encoding="utf-8",
            )
            go_errs = check_drift(
                pfile, out, go_pb_path=go_out, verify_descriptors=False, allow_compiler=False
            )
            if not any("agent_v2.pb.go" in e and "effective_duration_seconds" in e for e in go_errs):
                failures.append(f"agent_v2.pb.go 字段类型篡改未被拦截：{go_errs}")

    if failures:
        for item in failures:
            print(f"[FAIL] self-test: {item}", file=sys.stderr)
        return 1
    print(
        "[OK] gen_proto_v2 self-test 通过"
        "（合法解析 / 重复字段号 / 无编译器+伪造摘要字段类型变异[pb2+pyi+pb.go] / .pyi 与 .pb.go 单独篡改全拦截）"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="V2 Protobuf contract codegen & field-level drift guard")
    parser.add_argument("--check", action="store_true", help="检查生成产物是否与 .proto 零漂移")
    parser.add_argument("--self-test", action="store_true", help="运行离线红绿自测")
    parser.add_argument("--protoc-python", default=None, help="指定含 grpc_tools.protoc 的 python 路径")
    parser.add_argument("--no-compiler", action="store_true", help="跳过外部 protoc 重编译，仅跑纯标准库深检")
    parser.add_argument("--no-go", action="store_true", help="生成时跳过 Go 绑定（默认同步生成 Python + Go）")
    args = parser.parse_args()

    if args.self_test:
        return run_self_test()
    if args.check:
        issues = check_drift(
            protoc_python=args.protoc_python,
            allow_compiler=not args.no_compiler,
        )
        if issues:
            for item in issues:
                print(f"[FAIL] proto-drift: {item}", file=sys.stderr)
            return 1
        print("[OK] proto-drift 通过（agent_v2.proto ↔ backend/core/proto_v2 + agent-go/internal/proto/v2 字段级零漂移）")
        return 0
    return generate(protoc_python=args.protoc_python, include_go=not args.no_go)


if __name__ == "__main__":
    sys.exit(main())
