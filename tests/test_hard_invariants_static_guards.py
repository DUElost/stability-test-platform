"""离线静态守卫：将 AGENTS.md 两条纯散文硬不变量升格为确定性 AST 门禁。

覆盖（#4589 + #4610 盲区收口）：
1. Pydantic 只使用 v2 API：
   - 跨文件不动点解析继承链，完整覆盖直接继承 `BaseModel`/`BaseSettings`、别名导入
     （`from pydantic import BaseModel as BM`）以及多层间接基类（如 `ORMBaseModel`）；
   - 拦回流 `pydantic.v1` 导入、`@validator` / `@root_validator`（含别名）、
     Pydantic 模型内嵌套 `class Config:`、`.parse_obj(` / `.from_orm(` / `.parse_raw(` /
     `.parse_file(` / `.dict(` 以及 Pydantic 形态的 `.json(`（同时不误伤 FastAPI/httpx 的
     `request.json()` / `resp.json()`）。
2. 新建数据库业务表名使用单数：
   - 同时解析 `ast.Assign`（`__tablename__ = "..."`）与 SQLAlchemy 2.0 `ast.AnnAssign`
     （`__tablename__: str = "..."`）；
   - 白名单精确锁定 `docs/design/05-data-model.md` 登记的 7 张历史复数表，棘轮只缩不扩。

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
    "parse_raw": "model_validate_json",
    "parse_file": "model_validate_json",
    "dict": "model_dump",
}
_PYDANTIC_V1_JSON_KWARGS = frozenset(
    {"include", "exclude", "by_alias", "skip_defaults", "exclude_unset", "exclude_defaults", "exclude_none"}
)
_ROOT_PYDANTIC_BASES: frozenset[str] = frozenset({"BaseModel", "BaseSettings"})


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
    """提取基类表达式的名称（支持 Name、Attribute 以及 Generic[T] 的 Subscript）。"""
    if isinstance(node, ast.Subscript):
        return _base_name(node.value)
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


def _extract_local_aliases(tree: ast.AST) -> tuple[dict[str, str], dict[str, str]]:
    """收集单文件内的导入别名映射：
    - imported_symbol_map: 本地名 -> 原始导入符号名（如 `BaseModel as BM` -> `BM: BaseModel`）
    - pydantic_v1_dec_aliases: 本地装饰器名 -> v1 装饰器原名（`validator` / `root_validator`）
    """
    imported_symbol_map: dict[str, str] = {}
    pydantic_v1_dec_aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".")[0]
            for alias in node.names:
                local = alias.asname or alias.name
                imported_symbol_map[local] = alias.name
                if top in ("pydantic", "pydantic_settings") and alias.name in _PYDANTIC_V1_IMPORTS:
                    pydantic_v1_dec_aliases[local] = alias.name
    return imported_symbol_map, pydantic_v1_dec_aliases


def resolve_pydantic_model_names(
    trees: list[tuple[str, ast.AST]],
    *,
    extra_known_bases: frozenset[str] = frozenset(),
) -> set[str]:
    """跨文件不动点计算所有直接或间接继承 BaseModel / BaseSettings 的类名。"""
    known: set[str] = set(_ROOT_PYDANTIC_BASES) | set(extra_known_bases)
    class_entries: list[tuple[str, list[str], dict[str, str]]] = []
    for _, tree in trees:
        alias_map, _ = _extract_local_aliases(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                bases = [_base_name(b) for b in node.bases]
                class_entries.append((node.name, bases, alias_map))

    changed = True
    while changed:
        changed = False
        for cls_name, bases, alias_map in class_entries:
            if cls_name in known:
                continue
            resolved_bases = {alias_map.get(b, b) for b in bases if b}
            if resolved_bases & known:
                known.add(cls_name)
                changed = True
    return known


def _scan_tree_pydantic_v1(
    tree: ast.AST,
    label: str,
    known_pydantic_bases: set[str],
) -> tuple[list[str], int]:
    """在已知全量 Pydantic 基类集合下扫描单棵 AST 的 v1 违规。"""
    violations: list[str] = []
    model_count = 0
    alias_map, v1_dec_aliases = _extract_local_aliases(tree)

    # 先收集文件内显式标注为已知 Pydantic 模型类型的局部变量名，用于精确识别 `.json()`
    annotated_model_vars: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            ann_name = _base_name(node.annotation)
            if alias_map.get(ann_name, ann_name) in known_pydantic_bases:
                annotated_model_vars.add(node.target.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                if arg.annotation is not None:
                    ann_name = _base_name(arg.annotation)
                    if alias_map.get(ann_name, ann_name) in known_pydantic_bases:
                        annotated_model_vars.add(arg.arg)

    for node in ast.walk(tree):
        # 1a. `import pydantic.v1 ...`
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "pydantic.v1" or alias.name.startswith("pydantic.v1."):
                    violations.append(
                        f"{label}:{node.lineno}: 禁止导入 `{alias.name}`（Pydantic v1 兼容层），改用 Pydantic v2"
                    )

        # 1b. `from pydantic.v1 import ...` 或 `from pydantic import validator / root_validator`
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module == "pydantic.v1" or node.module.startswith("pydantic.v1."):
                violations.append(
                    f"{label}:{node.lineno}: 禁止从 `{node.module}` 导入 Pydantic v1 API，改用 Pydantic v2"
                )
            elif node.module.split(".")[0] == "pydantic":
                for alias in node.names:
                    if alias.name in _PYDANTIC_V1_IMPORTS:
                        repl = "field_validator" if alias.name == "validator" else "model_validator"
                        violations.append(
                            f"{label}:{node.lineno}: 禁止导入 Pydantic v1 `{alias.name}`，改用 `{repl}`"
                        )

        # 2. 类定义内检查直接/间接 BaseModel 子类的嵌套 `class Config:`、v1 装饰器与 `self.json()`
        if isinstance(node, ast.ClassDef):
            resolved_bases = {alias_map.get(_base_name(b), _base_name(b)) for b in node.bases}
            is_pydantic_model = bool(resolved_bases & known_pydantic_bases)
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
                        orig_dec = v1_dec_aliases.get(dname, dname)
                        if orig_dec in _PYDANTIC_V1_IMPORTS:
                            repl = "@field_validator" if orig_dec == "validator" else "@model_validator"
                            violations.append(
                                f"{label}:{stmt.lineno}: 禁止使用 Pydantic v1 `@{dname}`，改用 `{repl}`"
                            )
                    if is_pydantic_model:
                        for sub in ast.walk(stmt):
                            if (
                                isinstance(sub, ast.Call)
                                and isinstance(sub.func, ast.Attribute)
                                and sub.func.attr == "json"
                                and isinstance(sub.func.value, ast.Name)
                                and sub.func.value.id == "self"
                            ):
                                violations.append(
                                    f"{label}:{sub.lineno}: `{node.name}` 禁止调用 Pydantic v1 `self.json(...)`，"
                                    "改用 `self.model_dump_json(...)`"
                                )

        # 3. `.parse_obj(...)` / `.from_orm(...)` / `.parse_raw(...)` / `.parse_file(...)` / `.dict(...)`
        #    以及明确指向 Pydantic 模型的 `.json(...)`
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            attr = node.func.attr
            if attr in _PYDANTIC_V1_CALLS:
                violations.append(
                    f"{label}:{node.lineno}: 禁止调用 Pydantic v1 `.{attr}(...)`，"
                    f"改用 `.{_PYDANTIC_V1_CALLS[attr]}(...)`"
                )
            elif attr == "json":
                kw_names = {kw.arg for kw in node.keywords if kw.arg}
                recv = node.func.value
                is_self_in_model = isinstance(recv, ast.Name) and recv.id == "self"
                if not is_self_in_model:
                    is_annotated_model = isinstance(recv, ast.Name) and recv.id in annotated_model_vars
                    has_v1_json_kw = bool(kw_names & _PYDANTIC_V1_JSON_KWARGS)
                    if is_annotated_model or has_v1_json_kw:
                        violations.append(
                            f"{label}:{node.lineno}: 禁止调用 Pydantic v1 `.json(...)`，"
                            "改用 `.model_dump_json(...)`"
                        )

    return violations, model_count


def scan_pydantic_v1_violations(
    source: str,
    label: str = "<memory>",
    *,
    extra_known_bases: frozenset[str] = frozenset(),
) -> tuple[list[str], int]:
    """扫描单个 Python 源码中的 Pydantic v1 残留（支持文件内多层继承与别名）。"""
    tree = ast.parse(source, filename=label)
    known = resolve_pydantic_model_names([(label, tree)], extra_known_bases=extra_known_bases)
    return _scan_tree_pydantic_v1(tree, label, known)


def _looks_plural_table_name(table_name: str) -> bool:
    last_word = table_name.rsplit("_", 1)[-1].lower()
    if not last_word.endswith("s"):
        return False
    if last_word in _SINGULAR_S_SUFFIXES:
        return False
    if last_word.endswith(("ss", "us", "is")):
        return False
    return True


def extract_tablenames_from_source(source: str, label: str = "<memory>") -> dict[str, str]:
    """从单个 Python 源码提取全部 SQLAlchemy `__tablename__`（兼容 Assign 与 AnnAssign）。"""
    tree = ast.parse(source, filename=label)
    found: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        for stmt in node.body:
            if isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    if isinstance(target, ast.Name) and target.id == "__tablename__":
                        if isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
                            found[stmt.value.value] = f"{label}:{stmt.lineno}"
            elif isinstance(stmt, ast.AnnAssign):
                if (
                    isinstance(stmt.target, ast.Name)
                    and stmt.target.id == "__tablename__"
                    and isinstance(stmt.value, ast.Constant)
                    and isinstance(stmt.value.value, str)
                ):
                    found[stmt.value.value] = f"{label}:{stmt.lineno}"
    return found


def collect_model_tablenames(models_dir: Path = _MODELS_DIR) -> dict[str, str]:
    """AST 扫描 backend/models/ 全部 SQLAlchemy `__tablename__` 字符串字面量。"""
    found: dict[str, str] = {}
    for path in sorted(models_dir.rglob("*.py")):
        if path.name == "__init__.py" or "__pycache__" in path.parts:
            continue
        rel = path.relative_to(_REPO_ROOT).as_posix()
        found.update(extract_tablenames_from_source(path.read_text(encoding="utf-8"), rel))
    return found


def test_pydantic_v2_guard_self_test():
    """红/绿双向自证：覆盖直接/间接基类（ORMBaseModel）、别名导入、pydantic.v1、v1 方法与合法 HTTP .json()。"""
    bad_src = dedent(
        """
        import pydantic.v1
        from pydantic.v1 import BaseModel as V1Model
        from pydantic import BaseModel as BM, validator as v1_val, root_validator

        class CustomBase(BM):
            pass

        class ChildOfCustom(CustomBase):
            x: int

            class Config:
                orm_mode = True

            @v1_val("x")
            def _v(cls, v):
                return v

            @root_validator
            def _rv(cls, values):
                return values

            def dump_it(self):
                return self.json()

        class ChildOfExternalORM(ORMBaseModel):
            class Config:
                from_attributes = True

        def caller(item: ChildOfCustom):
            ChildOfCustom.parse_obj({"x": 1})
            ChildOfCustom.from_orm(object())
            ChildOfCustom.parse_raw('{"x": 1}')
            item.dict()
            item.json()
            unknown_obj.json(exclude_unset=True)
        """
    )
    violations, model_cnt = scan_pydantic_v1_violations(
        bad_src,
        "bad.py",
        extra_known_bases=frozenset({"ORMBaseModel"}),
    )
    assert model_cnt == 3, f"应识别 CustomBase / ChildOfCustom / ChildOfExternalORM 全部 3 个模型，实际={model_cnt}"
    joined = "\n".join(violations)
    assert "pydantic.v1" in joined
    assert "field_validator" in joined
    assert "model_validator" in joined
    assert "`ChildOfCustom` 禁止使用 Pydantic v1 `class Config:`" in joined
    assert "`ChildOfExternalORM` 禁止使用 Pydantic v1 `class Config:`" in joined
    assert "model_validate" in joined
    assert "model_validate_json" in joined
    assert "model_dump" in joined
    assert "self.model_dump_json" in joined
    assert "model_dump_json" in joined

    good_src = dedent(
        """
        from pydantic import BaseModel, ConfigDict, field_validator, model_validator

        class BaseOut(BaseModel):
            model_config = ConfigDict(from_attributes=True)

        class GoodSchema(BaseOut):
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

        def http_consumer(request, resp):
            GoodSchema.model_validate({"x": 1})
            _ = request.json()
            _ = resp.json()
        """
    )
    good_violations, good_cnt = scan_pydantic_v1_violations(good_src, "good.py")
    assert good_cnt == 2
    assert good_violations == [], good_violations


def test_backend_uses_pydantic_v2_only():
    """硬不变量守卫：backend/ 生产代码不得引入 Pydantic v1 API（含跨文件 ORMBaseModel 继承链）。"""
    files = _iter_backend_prod_py()
    assert len(files) >= 50, f"扫描范围异常，仅发现 {len(files)} 个生产文件"

    parsed: list[tuple[str, ast.AST]] = []
    for path in files:
        rel = path.relative_to(_REPO_ROOT).as_posix()
        parsed.append((rel, ast.parse(path.read_text(encoding="utf-8"), filename=rel)))

    known_pydantic = resolve_pydantic_model_names(parsed)
    assert "ORMBaseModel" in known_pydantic, "跨文件继承解析未发现 ORMBaseModel，检查扫描路径"

    all_violations: list[str] = []
    total_models = 0
    for rel, tree in parsed:
        v, cnt = _scan_tree_pydantic_v1(tree, rel, known_pydantic)
        all_violations.extend(v)
        total_models += cnt

    assert total_models >= 280, f"BaseModel 全量继承计数低于下限（{total_models}），可能漏扫中间基类"
    assert not all_violations, "检测到 Pydantic v1 API 违规：\n" + "\n".join(all_violations)


def test_singular_tablename_classifier_and_annassign_self_test():
    """红/绿双向自证：复数词尾必红、单数词尾必绿，且同时捕获 Assign 与 AnnAssign 形态。"""
    for plural in ("device_events", "plan_runs", "hosts", "test_cases", "metrics"):
        assert _looks_plural_table_name(plural), f"应判定为复数：{plural}"
    for singular in ("device", "plan_run", "host_status", "build_process", "usb_bus", "dns_alias", "vbus"):
        assert not _looks_plural_table_name(singular), f"不应误判单数表为复数：{singular}"

    sample = dedent(
        """
        class ClassicModel:
            __tablename__ = "classic_widgets"

        class TypedModel:
            __tablename__: str = "typed_widgets"
        """
    )
    extracted = extract_tablenames_from_source(sample, "sample.py")
    assert set(extracted) == {"classic_widgets", "typed_widgets"}, extracted
    assert all(_looks_plural_table_name(name) for name in extracted)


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
