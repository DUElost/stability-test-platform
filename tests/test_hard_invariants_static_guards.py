"""离线静态守卫：将 AGENTS.md 两条纯散文硬不变量升格为确定性 AST 门禁。

覆盖：
1. Pydantic 只使用 v2 API（拦回流 `@validator` / `@root_validator` / `BaseModel` 嵌套 `class Config:` / `.parse_obj(` / `.from_orm(`）；
2. 新建数据库业务表名使用单数（白名单精确锁定 `docs/design/05-data-model.md` 登记的 7 张历史复数表，棘轮只缩不扩）。

所有扫描经 `ast.parse` 对结构节点断言（非裸文本 `not in`），附红/绿双向自证与非空扫描下限。
"""
from __future__ import annotations

import ast
from pathlib import Path
from textwrap import dedent

_REPO_ROOT = Path(__file__).resolve().parents[1]
_BACKEND_DIR = _REPO_ROOT / "backend"
_MODELS_DIR = _BACKEND_DIR / "models"

# 与 docs/design/05-data-model.md「复数历史例外（#889）」严格对齐（只缩不扩）
_PLURAL_TABLE_EXCEPTIONS: frozenset[str] = frozenset(
    {
        "users",
        "audit_logs",
        "device_leases",
        "notification_channels",
        "alert_rules",
        "notification_logs",
        "task_schedules",
    }
)

# 英文中以 s 结尾但本身是单数的常见业务词尾，避免误伤合理单数表名
_SINGULAR_S_SUFFIXES: tuple[str, ...] = (
    "status",
    "address",
    "process",
    "progress",
    "access",
    "class",
    "analysis",
    "alias",
    "harness",
    "chassis",
    "bus",
    "os",
    "dns",
    "nfs",
    "tls",
    "ws",
    "vbus",
)

_PYDANTIC_V1_IMPORTS = {"validator", "root_validator"}
_PYDANTIC_V1_CALLS = {
    "parse_obj": "model_validate",
    "from_orm": "model_validate",
}
_PYDANTIC_BASE_NAMES = {"BaseModel", "BaseSettings"}


def _iter_backend_prod_py(root: Path = _BACKEND_DIR) -> list[Path]:
    """枚举 backend/ 生产 Python 文件，跳过测试与 alembic 迁移。"""
    results: list[Path] = []
    for path in sorted(root.rglob("*.py")):
        rel_parts = path.relative_to(root).parts
        if any(p in ("tests", "alembic", "__pycache__") for p in rel_parts):
            continue
        if path.name.startswith("test_") or path.name.endswith("_test.py"):
            continue
        results.append(path)
    return results


def _base_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _decorator_name(node: ast.expr) -> str:
    target = node.func if isinstance(node, ast.Call) else node
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute):
        return target.attr
    return ""


def scan_pydantic_v1_violations(source: str, label: str = "<memory>") -> tuple[list[str], int]:
    """扫描单个 Python 源码中的 Pydantic v1 残留。返回 (违规列表, BaseModel 子类数)。"""
    tree = ast.parse(source, filename=label)
    violations: list[str] = []
    model_count = 0

    for node in ast.walk(tree):
        # 1. `from pydantic import validator / root_validator`
        if isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[0] == "pydantic":
            for alias in node.names:
                if alias.name in _PYDANTIC_V1_IMPORTS:
                    repl = "field_validator" if alias.name == "validator" else "model_validator"
                    violations.append(
                        f"{label}:{node.lineno}: 禁止导入 Pydantic v1 `{alias.name}`，改用 `{repl}`"
                    )

        # 2. 类定义内检查 BaseModel 子类的嵌套 `class Config:` 与 v1 装饰器
        if isinstance(node, ast.ClassDef):
            is_pydantic_model = any(_base_name(b) in _PYDANTIC_BASE_NAMES for b in node.bases)
            if is_pydantic_model:
                model_count += 1
            for stmt in node.body:
                if is_pydantic_model and isinstance(stmt, ast.ClassDef) and stmt.name == "Config":
                    violations.append(
                        f"{label}:{stmt.lineno}: `{node.name}` 禁止使用 Pydantic v1 `class Config:`，"
                        "改用 `model_config = ConfigDict(...)`"
                    )
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for dec in stmt.decorator_list:
                        dname = _decorator_name(dec)
                        if dname in _PYDANTIC_V1_IMPORTS:
                            repl = "@field_validator" if dname == "validator" else "@model_validator"
                            violations.append(
                                f"{label}:{stmt.lineno}: 禁止使用 Pydantic v1 `@{dname}`，改用 `{repl}`"
                            )

        # 3. `.parse_obj(...)` / `.from_orm(...)` 调用
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            attr = node.func.attr
            if attr in _PYDANTIC_V1_CALLS:
                violations.append(
                    f"{label}:{node.lineno}: 禁止调用 Pydantic v1 `.{attr}(...)`，"
                    f"改用 `.{_PYDANTIC_V1_CALLS[attr]}(...)`"
                )

    return violations, model_count


def _looks_plural_table_name(table_name: str) -> bool:
    last_word = table_name.rsplit("_", 1)[-1].lower()
    if not last_word.endswith("s"):
        return False
    if last_word in _SINGULAR_S_SUFFIXES:
        return False
    if last_word.endswith(("ss", "us", "is")):
        return False
    return True


def collect_model_tablenames(models_dir: Path = _MODELS_DIR) -> dict[str, str]:
    """AST 扫描 backend/models/ 全部 SQLAlchemy `__tablename__` 字符串字面量。"""
    found: dict[str, str] = {}
    for path in sorted(models_dir.rglob("*.py")):
        if path.name == "__init__.py" or "__pycache__" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        rel = path.relative_to(_REPO_ROOT).as_posix()
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            for stmt in node.body:
                if not isinstance(stmt, ast.Assign):
                    continue
                for target in stmt.targets:
                    if isinstance(target, ast.Name) and target.id == "__tablename__":
                        if isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
                            found[stmt.value.value] = f"{rel}:{stmt.lineno}"
    return found


def test_pydantic_v2_guard_self_test():
    """红/绿双向自证：4 类 Pydantic v1 写法必红，合法 v2 与普通类 Config 必绿。"""
    bad_src = dedent(
        """
        from pydantic import BaseModel, validator, root_validator

        class BadSchema(BaseModel):
            x: int

            class Config:
                orm_mode = True

            @validator("x")
            def _v(cls, v):
                return v

            @root_validator
            def _rv(cls, values):
                return values

        BadSchema.parse_obj({"x": 1})
        BadSchema.from_orm(object())
        """
    )
    violations, model_cnt = scan_pydantic_v1_violations(bad_src, "bad.py")
    assert model_cnt == 1
    assert len(violations) == 7, violations
    joined = "\n".join(violations)
    assert "field_validator" in joined
    assert "model_validator" in joined
    assert "ConfigDict" in joined
    assert "model_validate" in joined

    good_src = dedent(
        """
        from pydantic import BaseModel, ConfigDict, field_validator, model_validator

        class GoodSchema(BaseModel):
            model_config = ConfigDict(from_attributes=True)
            x: int

            @field_validator("x")
            @classmethod
            def _v(cls, v):
                return v

            @model_validator(mode="after")
            def _mv(self):
                return self

        class PlainNonPydantic:
            class Config:
                debug = True

        GoodSchema.model_validate({"x": 1})
        """
    )
    good_violations, good_cnt = scan_pydantic_v1_violations(good_src, "good.py")
    assert good_cnt == 1
    assert good_violations == [], good_violations


def test_backend_uses_pydantic_v2_only():
    """硬不变量守卫：backend/ 生产代码不得引入 Pydantic v1 API。"""
    files = _iter_backend_prod_py()
    assert len(files) >= 50, f"扫描范围异常，仅发现 {len(files)} 个生产文件"

    all_violations: list[str] = []
    total_models = 0
    for path in files:
        rel = path.relative_to(_REPO_ROOT).as_posix()
        v, cnt = scan_pydantic_v1_violations(path.read_text(encoding="utf-8"), rel)
        all_violations.extend(v)
        total_models += cnt

    assert total_models >= 20, f"BaseModel 计数低于下限（{total_models}），检查扫描逻辑"
    assert not all_violations, "检测到 Pydantic v1 API 违规：\n" + "\n".join(all_violations)


def test_singular_tablename_classifier_self_test():
    """红/绿双向自证：常见复数表名必红，单数及 -us/-ss/-is 词尾必绿。"""
    for plural in ("device_events", "plan_runs", "hosts", "test_cases", "metrics"):
        assert _looks_plural_table_name(plural), f"应判定为复数：{plural}"
    for singular in ("device", "plan_run", "host_status", "build_process", "usb_bus", "dns_alias", "vbus"):
        assert not _looks_plural_table_name(singular), f"不应误判单数表为复数：{singular}"


def test_backend_model_tablenames_are_singular_ratchet():
    """硬不变量守卫：新建数据库业务表名必须使用单数，历史复数例外只缩不扩。"""
    tables = collect_model_tablenames()
    assert len(tables) >= 30, f"仅扫描到 {len(tables)} 张 ORM 表，检查扫描路径"

    unexpected_plural = {
        name: loc
        for name, loc in sorted(tables.items())
        if _looks_plural_table_name(name) and name not in _PLURAL_TABLE_EXCEPTIONS
    }
    assert not unexpected_plural, (
        "检测到新建复数数据库业务表名（违反 AGENTS.md 硬不变量与 docs/design/05-data-model.md 约定，"
        "新建业务表必须使用单数）：\n"
        + "\n".join(f"  - {name} ({loc})" for name, loc in unexpected_plural.items())
    )

    stale_exceptions = sorted(_PLURAL_TABLE_EXCEPTIONS - set(tables))
    assert not stale_exceptions, (
        f"历史复数例外白名单含已不存在的表（棘轮只缩不扩，请同步移除）：{stale_exceptions}"
    )
