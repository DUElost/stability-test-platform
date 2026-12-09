"""#4406 B18 U1：共享义务族注册表 OBLIGATION_FAMILIES 与 CI 完备性守卫。

威胁模型（ADR-0058 D11 第 1 条）：
- 防止未来新增第 N 个设备归还义务族时漏接控制面 / Agent / 前端消费面而再次制造死锁
  （防误改复发，不用于对抗恶意反射绕过）。

守卫支持的有限输入形态：
1. ``backend/agent/contracts/device_return.py`` 导出的 ``OBLIGATION_FAMILIES``、
   ``FAMILY_STEPS``、``ONBOARDED``；
2. ``backend/services/`` 与 ``backend/api/``（排除 ``tests/``）中对
   ``_upsert_open_debt_sync``、``_upsert_open_debt_async``、``DeviceReturnDebt(...)``
   的直接 AST 调用里 ``family=`` 关键字参数为字符串字面量、同模块顶层字符串常量赋值、
   或从精确绝对模块 ``backend.agent.contracts.device_return`` 导入的字符串常量的形态；
   其余动态表达式（含同后缀外部模块、被非受信导入/赋值覆盖的别名、缺少 ``family=`` 关键字）
   除下述精确白名单外一律 fail-closed；
3. ``frontend/src/components/device/deviceReturn.ts`` 中 ``FAMILY_LABELS`` /
   ``OBLIGATION_FAMILY_LABELS`` 导出字典键的静态文本解析形态。
"""

from __future__ import annotations

import ast
from copy import deepcopy
from pathlib import Path
import re
from typing import Any, Mapping

from backend.agent.contracts import device_return as dr_contract

REPO_ROOT = Path(__file__).resolve().parents[1]
SCAN_ROOTS = ("backend/services", "backend/api")
FRONTEND_DEVICE_RETURN_REL = "frontend/src/components/device/deviceReturn.ts"

_TARGET_CALL_NAMES = frozenset(
    {
        "_upsert_open_debt_sync",
        "_upsert_open_debt_async",
        "DeviceReturnDebt",
    }
)

# G4 精确 (文件路径, 函数名) 白名单：仅允许 backend/services/device_return.py
# 内部这 6 个已知循环/辅助函数传入受控参数 ``family=family``；其余任意文件或函数
# 中的动态表达式一律 fail-closed。
DYNAMIC_FAMILY_ALLOWLIST: frozenset[tuple[str, str]] = frozenset(
    {
        ("backend/services/device_return.py", "_upsert_open_debt_sync"),
        ("backend/services/device_return.py", "_upsert_open_debt_async"),
        ("backend/services/device_return.py", "_apply_job_disarm_to_debt_sync"),
        ("backend/services/device_return.py", "_apply_job_disarm_to_debt_async"),
        ("backend/services/device_return.py", "init_device_return_sync"),
        ("backend/services/device_return.py", "apply_init_check_sync"),
    }
)

# G5 过渡出口标注（#4411）：U1 合入早于 U4（#4411）期间仅允许这 2 个待前端补齐的族；
# 仅允许减不允许增，由 U4 同 PR 清零为 frozenset()。
FRONTEND_PENDING_FAMILIES: frozenset[str] = frozenset({"usb_net", "flash_integrity"})
_ALLOWED_TRANSITION_PENDING = frozenset({"usb_net", "flash_integrity"})

_REQUIRED_METADATA_FIELDS = (
    "kind",
    "auto_discharge_mode",
    "remediation_mode",
    "override_allowed",
    "override_precheck",
    "aggregate_mode",
)


def _exported_contract_string_constants() -> dict[str, str]:
    constants: dict[str, str] = {}
    for name, value in vars(dr_contract).items():
        if name.isupper() and isinstance(value, str):
            constants[name] = value
    return constants


def validate_obligation_registry(
    obligation_families: Mapping[str, Mapping[str, Any]],
    family_steps: Mapping[str, Mapping[str, Any]],
    onboarded: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    """Validate G1–G3 and R3/R4/R6 invariants over a registry snapshot."""
    errors: list[str] = []

    if dr_contract.FLASH_INTEGRITY_FAMILY not in obligation_families:
        errors.append(
            f"missing {dr_contract.FLASH_INTEGRITY_FAMILY!r} in OBLIGATION_FAMILIES"
        )

    for family in family_steps:
        if family not in obligation_families:
            errors.append(f"FAMILY_STEPS family {family!r} missing from OBLIGATION_FAMILIES")

    for family, spec in obligation_families.items():
        if not isinstance(spec, Mapping):
            errors.append(f"{family!r}: spec must be a mapping")
            continue
        missing_fields = [k for k in _REQUIRED_METADATA_FIELDS if k not in spec]
        if missing_fields:
            errors.append(f"{family!r}: missing metadata fields {missing_fields}")
            continue

        kind = spec["kind"]
        auto_mode = spec["auto_discharge_mode"]
        remediation_mode = spec["remediation_mode"]
        override_allowed = spec["override_allowed"]
        override_precheck = spec["override_precheck"]
        aggregate_mode = spec["aggregate_mode"]

        if kind not in dr_contract.OBLIGATION_KINDS:
            errors.append(f"{family!r}: invalid kind {kind!r}")
        if auto_mode not in dr_contract.AUTO_DISCHARGE_MODES:
            errors.append(f"{family!r}: invalid auto_discharge_mode {auto_mode!r}")
        if remediation_mode not in dr_contract.REMEDIATION_MODES:
            errors.append(f"{family!r}: invalid remediation_mode {remediation_mode!r}")
        if override_allowed is not True:
            errors.append(
                f"{family!r}: override_allowed must be True (got {override_allowed!r})"
            )
        if override_precheck not in dr_contract.OVERRIDE_PRECHECKS:
            errors.append(f"{family!r}: invalid override_precheck {override_precheck!r}")
        if aggregate_mode not in dr_contract.AGGREGATE_MODES:
            errors.append(f"{family!r}: invalid aggregate_mode {aggregate_mode!r}")

        if kind == dr_contract.OBLIGATION_KIND_FOOTPRINT_DISARM and family not in family_steps:
            errors.append(
                f"{family!r}: footprint_disarm family missing from FAMILY_STEPS"
            )
        if kind == dr_contract.OBLIGATION_KIND_HARDWARE_INTEGRITY and family in family_steps:
            errors.append(
                f"{family!r}: hardware_integrity family must not be in FAMILY_STEPS"
            )

        if auto_mode == dr_contract.AUTO_DISCHARGE_AGENT_DISARM_SCRIPT:
            onboard_spec = onboarded.get(family)
            if not isinstance(onboard_spec, Mapping) or not onboard_spec.get("disarm_script"):
                errors.append(
                    f"{family!r}: auto_discharge_mode='agent_disarm_script' requires "
                    "registration in ONBOARDED with non-empty disarm_script"
                )
        elif auto_mode == dr_contract.AUTO_DISCHARGE_NONE:
            if family in onboarded:
                errors.append(
                    f"{family!r}: auto_discharge_mode='none' must not be registered in ONBOARDED"
                )

    for family, onboard_spec in onboarded.items():
        if family not in obligation_families:
            errors.append(f"ONBOARDED family {family!r} missing from OBLIGATION_FAMILIES")
        elif (
            isinstance(onboard_spec, Mapping)
            and onboard_spec.get("disarm_script")
            and obligation_families[family].get("auto_discharge_mode")
            != dr_contract.AUTO_DISCHARGE_AGENT_DISARM_SCRIPT
        ):
            errors.append(
                f"ONBOARDED family {family!r} has disarm_script but OBLIGATION_FAMILIES "
                "does not declare auto_discharge_mode='agent_disarm_script'"
            )

    return errors


def _module_string_constants(
    tree: ast.Module,
    *,
    contract_constants: Mapping[str, str],
) -> dict[str, str]:
    """Resolve top-level module string constants and trusted contract imports."""
    constants: dict[str, str] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                bound = alias.asname or alias.name.split(".", 1)[0]
                constants.pop(bound, None)
        elif isinstance(stmt, ast.ImportFrom):
            is_trusted_contract = (
                stmt.level == 0
                and stmt.module == "backend.agent.contracts.device_return"
            )
            if is_trusted_contract:
                for alias in stmt.names:
                    if alias.name == "*":
                        continue
                    bound = alias.asname or alias.name
                    if alias.name in contract_constants:
                        constants[bound] = contract_constants[alias.name]
                    else:
                        constants.pop(bound, None)
            else:
                for alias in stmt.names:
                    if alias.name == "*":
                        constants.clear()
                    else:
                        bound = alias.asname or alias.name
                        constants.pop(bound, None)
        elif isinstance(stmt, ast.Assign):
            if (
                len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
            ):
                target_id = stmt.targets[0].id
                if isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
                    constants[target_id] = stmt.value.value
                else:
                    constants.pop(target_id, None)
            else:
                for target in stmt.targets:
                    for node in ast.walk(target):
                        if isinstance(node, ast.Name):
                            constants.pop(node.id, None)
        elif isinstance(stmt, ast.AnnAssign):
            if isinstance(stmt.target, ast.Name):
                target_id = stmt.target.id
                if (
                    stmt.value is not None
                    and isinstance(stmt.value, ast.Constant)
                    and isinstance(stmt.value.value, str)
                ):
                    constants[target_id] = stmt.value.value
                else:
                    constants.pop(target_id, None)
    return constants


def _call_target_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


class _DebtCallVisitor(ast.NodeVisitor):
    def __init__(
        self,
        *,
        rel_path: str,
        known_families: Mapping[str, Any],
        module_constants: Mapping[str, str],
        allowlist: frozenset[tuple[str, str]],
    ) -> None:
        self.rel_path = rel_path
        self.known_families = known_families
        self.module_constants = module_constants
        self.allowlist = allowlist
        self._func_stack: list[str] = []
        self.call_count = 0
        self.violations: list[str] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._func_stack.append(node.name)
        self.generic_visit(node)
        self._func_stack.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._func_stack.append(node.name)
        self.generic_visit(node)
        self._func_stack.pop()

    def visit_Call(self, node: ast.Call) -> None:
        target = _call_target_name(node.func)
        if target in _TARGET_CALL_NAMES:
            self.call_count += 1
            self._check_call(node, target)
        self.generic_visit(node)

    def _check_call(self, node: ast.Call, target: str) -> None:
        enclosing = self._func_stack[-1] if self._func_stack else "<module>"
        family_kw = next((kw for kw in node.keywords if kw.arg == "family"), None)
        if family_kw is None:
            self.violations.append(
                f"{self.rel_path}:{node.lineno} ({enclosing}): {target}(...) missing "
                "explicit family= keyword argument (fail-closed)"
            )
            return

        val = family_kw.value
        if isinstance(val, ast.Constant) and isinstance(val.value, str):
            if val.value not in self.known_families:
                self.violations.append(
                    f"{self.rel_path}:{node.lineno} ({enclosing}): {target} uses "
                    f"unregistered family literal {val.value!r}"
                )
            return

        if isinstance(val, ast.Name):
            if val.id in self.module_constants:
                resolved = self.module_constants[val.id]
                if resolved not in self.known_families:
                    self.violations.append(
                        f"{self.rel_path}:{node.lineno} ({enclosing}): {target} constant "
                        f"{val.id}={resolved!r} is not in OBLIGATION_FAMILIES"
                    )
                return
            if (self.rel_path, enclosing) in self.allowlist and val.id == "family":
                return

        self.violations.append(
            f"{self.rel_path}:{node.lineno} ({enclosing}): {target} passes unresolved "
            f"dynamic expression {ast.dump(val)} for family= (fail-closed)"
        )


def _iter_scan_files(repo_root: Path) -> list[Path]:
    files: list[Path] = []
    for rel in SCAN_ROOTS:
        base = repo_root / rel
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            if "__pycache__" in path.parts or "tests" in path.parts:
                continue
            if path.name.startswith("test_"):
                continue
            files.append(path)
    return files


def scan_debt_write_call_sites(
    files: list[Path],
    *,
    repo_root: Path,
    known_families: Mapping[str, Any],
    allowlist: frozenset[tuple[str, str]] = DYNAMIC_FAMILY_ALLOWLIST,
    contract_constants: Mapping[str, str] | None = None,
) -> tuple[int, list[str]]:
    """AST-scan debt write call sites and fail-closed on unknown or dynamic families."""
    exported = (
        _exported_contract_string_constants()
        if contract_constants is None
        else contract_constants
    )
    total_calls = 0
    violations: list[str] = []
    for path in files:
        rel_path = path.relative_to(repo_root).as_posix()
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=rel_path)
        except (OSError, SyntaxError) as exc:
            violations.append(f"{rel_path}: failed to parse AST ({exc})")
            continue
        mod_consts = _module_string_constants(tree, contract_constants=exported)
        visitor = _DebtCallVisitor(
            rel_path=rel_path,
            known_families=known_families,
            module_constants=mod_consts,
            allowlist=allowlist,
        )
        visitor.visit(tree)
        total_calls += visitor.call_count
        violations.extend(visitor.violations)
    return total_calls, violations


def _strip_ts_comments(text: str) -> str:
    """Remove // and /* */ comments while preserving quoted strings."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_quote: str | None = None
    while i < n:
        ch = text[i]
        if in_quote is not None:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            in_quote = ch
            out.append(ch)
            i += 1
            continue
        if text.startswith("//", i):
            end = text.find("\n", i)
            if end == -1:
                break
            i = end
            continue
        if text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end == -1:
                break
            i = end + 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _extract_balanced_brace_body(text: str, open_brace_idx: int) -> str | None:
    depth = 0
    in_quote: str | None = None
    i = open_brace_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if in_quote is not None:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            in_quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_brace_idx + 1 : i]
        i += 1
    return None


def parse_frontend_family_labels(ts_source: str) -> set[str]:
    """Extract declared family label keys from ``deviceReturn.ts`` (fail-closed)."""
    cleaned = _strip_ts_comments(ts_source)
    match = re.search(
        r"\bexport\s+const\s+(?:OBLIGATION_FAMILY_LABELS|FAMILY_LABELS)\b[^=]*=\s*\{",
        cleaned,
    )
    if match is None:
        raise ValueError(
            "Unable to locate exported FAMILY_LABELS / OBLIGATION_FAMILY_LABELS object"
        )
    open_idx = match.end() - 1
    body = _extract_balanced_brace_body(cleaned, open_idx)
    if body is None:
        raise ValueError("Unbalanced braces in frontend family labels object")

    keys: set[str] = set()
    for entry in body.split(","):
        item = entry.strip()
        if not item:
            continue
        key_match = re.match(
            r"^(?:'([^']+)'|\"([^\"]+)\"|([A-Za-z_][A-Za-z0-9_-]*))\s*:",
            item,
        )
        if key_match is None:
            raise ValueError(f"Unsupported frontend label entry form: {item!r}")
        key = key_match.group(1) or key_match.group(2) or key_match.group(3)
        if key:
            keys.add(key)
    if not keys:
        raise ValueError("Parsed 0 family keys from frontend labels object")
    return keys


def validate_frontend_family_coverage(
    ts_source: str,
    *,
    known_families: Mapping[str, Any],
    pending_families: frozenset[str] = FRONTEND_PENDING_FAMILIES,
) -> list[str]:
    """Validate frontend family labels cover all registered families minus pending exit."""
    if not (pending_families <= _ALLOWED_TRANSITION_PENDING):
        extra = sorted(pending_families - _ALLOWED_TRANSITION_PENDING)
        return [
            f"FRONTEND_PENDING_FAMILIES ratchet violated (#4411 exit only shrinks): {extra}"
        ]
    try:
        declared = parse_frontend_family_labels(ts_source)
    except ValueError as exc:
        return [f"frontend static parse failed (fail-closed): {exc}"]
    expected = set(known_families) - set(pending_families)
    missing = sorted(expected - declared)
    if missing:
        return [
            "frontend deviceReturn.ts labels missing obligation families: "
            f"{missing} (declared={sorted(declared)})"
        ]
    return []


# ── 绿清单 G1–G5（仓库现状）──────────────────────────────────────────────────


def test_g1_obligation_families_covers_all_families_and_valid_schema() -> None:
    """G1: FAMILY_STEPS 全部 6 族 + flash_integrity 均登记且字段合法。"""
    expected = set(dr_contract.FAMILY_STEPS) | {dr_contract.FLASH_INTEGRITY_FAMILY}
    assert expected == set(dr_contract.OBLIGATION_FAMILIES)
    errors = validate_obligation_registry(
        dr_contract.OBLIGATION_FAMILIES,
        dr_contract.FAMILY_STEPS,
        dr_contract.ONBOARDED,
    )
    assert errors == [], errors


def test_g2_auto_discharge_mode_matches_onboarded() -> None:
    """G2: auto_discharge_mode 与 ONBOARDED 双向一致。"""
    for family, spec in dr_contract.OBLIGATION_FAMILIES.items():
        if spec["auto_discharge_mode"] == dr_contract.AUTO_DISCHARGE_AGENT_DISARM_SCRIPT:
            assert family in dr_contract.ONBOARDED
            assert dr_contract.ONBOARDED[family].get("disarm_script")
        else:
            assert spec["auto_discharge_mode"] == dr_contract.AUTO_DISCHARGE_NONE
            assert family not in dr_contract.ONBOARDED


def test_g3_all_families_allow_override() -> None:
    """G3: OBLIGATION_FAMILIES 全部族的 override_allowed 为 True。"""
    assert all(
        spec["override_allowed"] is True
        for spec in dr_contract.OBLIGATION_FAMILIES.values()
    )


def test_g4_backend_debt_write_call_sites_are_registered_or_allowlisted() -> None:
    """G4: backend/services 与 backend/api 全部欠账写入调用点合法且非白名单动态表达式拦截。"""
    files = _iter_scan_files(REPO_ROOT)
    assert len(files) >= 10, f"扫描面异常偏小：{len(files)}"
    call_count, violations = scan_debt_write_call_sites(
        files,
        repo_root=REPO_ROOT,
        known_families=dr_contract.OBLIGATION_FAMILIES,
    )
    assert call_count >= 8, f"已知欠账写入调用点计数塌陷：{call_count}"
    assert violations == [], violations


def test_g5_frontend_device_return_labels_cover_obligation_families() -> None:
    """G5: deviceReturn.ts 声明的族标签集合覆盖 OBLIGATION_FAMILIES（#4411 过渡出口）。"""
    ts_path = REPO_ROOT / FRONTEND_DEVICE_RETURN_REL
    assert ts_path.is_file(), f"missing {FRONTEND_DEVICE_RETURN_REL}"
    violations = validate_frontend_family_coverage(
        ts_path.read_text(encoding="utf-8"),
        known_families=dr_contract.OBLIGATION_FAMILIES,
        pending_families=FRONTEND_PENDING_FAMILIES,
    )
    assert violations == [], violations


# ── 绿/红有限自证夹具 G6 & R1–R6 ──────────────────────────────────────────────


def test_g6_synthetic_valid_registered_family_passes(tmp_path: Path) -> None:
    """G6: 合法单测夹具注入已注册族字面量与顶层常量判定通过。"""
    sample = tmp_path / "backend" / "services" / "sample_ok.py"
    sample.parent.mkdir(parents=True)
    sample.write_text(
        "\n".join(
            [
                "from backend.agent.contracts.device_return import FLASH_INTEGRITY_FAMILY",
                "LOCAL_FAMILY = 'usb_net'",
                "def ok_calls(db):",
                "    _upsert_open_debt_sync(db, family='power-cycle')",
                "    _upsert_open_debt_async(db, family=LOCAL_FAMILY)",
                "    return DeviceReturnDebt(family=FLASH_INTEGRITY_FAMILY)",
            ]
        ),
        encoding="utf-8",
    )
    count, violations = scan_debt_write_call_sites(
        [sample],
        repo_root=tmp_path,
        known_families=dr_contract.OBLIGATION_FAMILIES,
    )
    assert count == 3
    assert violations == [], violations


def test_r1_unregistered_literal_family_rejected(tmp_path: Path) -> None:
    """R1: AST 夹具写入 _upsert_open_debt_sync(..., family='unregistered_debt') → 必红。"""
    sample = tmp_path / "backend" / "services" / "bad_literal.py"
    sample.parent.mkdir(parents=True)
    sample.write_text(
        "def bad(db):\n"
        "    return _upsert_open_debt_sync(db, device_id=1, family='unregistered_debt')\n",
        encoding="utf-8",
    )
    count, violations = scan_debt_write_call_sites(
        [sample],
        repo_root=tmp_path,
        known_families=dr_contract.OBLIGATION_FAMILIES,
    )
    assert count == 1
    assert len(violations) == 1
    assert "unregistered_debt" in violations[0]


def test_r2_unresolved_dynamic_expression_fail_closed(tmp_path: Path) -> None:
    """R2: AST 夹具写入 DeviceReturnDebt(family=get_dynamic_family())（无豁免）→ 必红。"""
    sample = tmp_path / "backend" / "services" / "bad_dynamic.py"
    sample.parent.mkdir(parents=True)
    sample.write_text(
        "def bad_dynamic():\n"
        "    return DeviceReturnDebt(family=get_dynamic_family())\n",
        encoding="utf-8",
    )
    count, violations = scan_debt_write_call_sites(
        [sample],
        repo_root=tmp_path,
        known_families=dr_contract.OBLIGATION_FAMILIES,
    )
    assert count == 1
    assert len(violations) == 1
    assert "fail-closed" in violations[0]


def test_r2a_suffix_spoofed_contract_import_rejected(tmp_path: Path) -> None:
    """R2 反例 A: 伪造同后缀外部模块导入常量不得误信为共享契约 → G4 必红。"""
    sample = tmp_path / "backend" / "services" / "bad_suffix_import.py"
    sample.parent.mkdir(parents=True)
    sample.write_text(
        "from backend.services.review_fixture.contracts.device_return import (\n"
        "    FLASH_INTEGRITY_FAMILY,\n"
        ")\n"
        "def bad_call(db):\n"
        "    return _upsert_open_debt_sync(db, family=FLASH_INTEGRITY_FAMILY)\n",
        encoding="utf-8",
    )
    count, violations = scan_debt_write_call_sites(
        [sample],
        repo_root=tmp_path,
        known_families=dr_contract.OBLIGATION_FAMILIES,
    )
    assert count == 1
    assert len(violations) == 1
    assert "fail-closed" in violations[0]


def test_r2b_overwritten_contract_alias_by_untrusted_import_rejected(tmp_path: Path) -> None:
    """R2 反例 B: 先合法导入共享契约常量，随后被外部普通模块同名导入覆盖 → G4 必红。"""
    sample = tmp_path / "backend" / "services" / "bad_shadowed_import.py"
    sample.parent.mkdir(parents=True)
    sample.write_text(
        "from backend.agent.contracts.device_return import FLASH_INTEGRITY_FAMILY\n"
        "from backend.services.other_mod import FLASH_INTEGRITY_FAMILY\n"
        "def bad_call(db):\n"
        "    return _upsert_open_debt_sync(db, family=FLASH_INTEGRITY_FAMILY)\n",
        encoding="utf-8",
    )
    count, violations = scan_debt_write_call_sites(
        [sample],
        repo_root=tmp_path,
        known_families=dr_contract.OBLIGATION_FAMILIES,
    )
    assert count == 1
    assert len(violations) == 1
    assert "fail-closed" in violations[0]


def test_r3_override_allowed_false_rejected() -> None:
    """R3: 注册表副本中存在 override_allowed=False 的族 → 必红。"""
    mutated = deepcopy(dr_contract.OBLIGATION_FAMILIES)
    mutated["flash_integrity"]["override_allowed"] = False
    violations = validate_obligation_registry(
        mutated, dr_contract.FAMILY_STEPS, dr_contract.ONBOARDED
    )
    assert any("override_allowed must be True" in v for v in violations), violations


def test_r4_agent_disarm_mode_missing_from_onboarded_rejected() -> None:
    """R4: 注册表副本中存在 auto_discharge_mode='agent_disarm_script' 但不在 ONBOARDED 的族 → 必红。"""
    mutated = deepcopy(dr_contract.OBLIGATION_FAMILIES)
    mutated["sleep"]["auto_discharge_mode"] = dr_contract.AUTO_DISCHARGE_AGENT_DISARM_SCRIPT
    violations = validate_obligation_registry(
        mutated, dr_contract.FAMILY_STEPS, dr_contract.ONBOARDED
    )
    assert any("ONBOARDED" in v and "sleep" in v for v in violations), violations


def test_r5_frontend_missing_family_rejected() -> None:
    """R5: 前端常量副本缺少任一 OBLIGATION_FAMILIES 键（如缺 flash_integrity 或 usb_net）→ 必红。"""
    ts_missing_flash_and_usbnet = """
    export const FAMILY_LABELS: Record<string, string> = {
      'power-cycle': '开关机',
      sleep: '休眠',
      mtbf: 'MTBF',
      gpu: 'GPU',
      monkey: 'Monkey',
    };
    """
    violations = validate_frontend_family_coverage(
        ts_missing_flash_and_usbnet,
        known_families=dr_contract.OBLIGATION_FAMILIES,
        pending_families=frozenset(),
    )
    assert len(violations) == 1
    assert "flash_integrity" in violations[0]
    assert "usb_net" in violations[0]


def test_r6_footprint_disarm_missing_from_family_steps_rejected() -> None:
    """R6: 某 footprint_disarm 族不在 FAMILY_STEPS → 必红。"""
    mutated = deepcopy(dr_contract.OBLIGATION_FAMILIES)
    mutated["new_footprint_family"] = {
        "kind": dr_contract.OBLIGATION_KIND_FOOTPRINT_DISARM,
        "auto_discharge_mode": dr_contract.AUTO_DISCHARGE_NONE,
        "remediation_mode": dr_contract.REMEDIATION_NONE,
        "override_allowed": True,
        "override_precheck": None,
        "aggregate_mode": dr_contract.AGGREGATE_MODE_STANDING,
    }
    violations = validate_obligation_registry(
        mutated, dr_contract.FAMILY_STEPS, dr_contract.ONBOARDED
    )
    assert any("new_footprint_family" in v and "FAMILY_STEPS" in v for v in violations), violations
