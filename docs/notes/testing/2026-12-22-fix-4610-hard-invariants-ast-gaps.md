# 收口硬不变量 AST 守卫漏扫盲区（Refs #4610）

Status: implemented
Class: testing

## Decision

针对 `#4610` 第 2 项实测指出的 `#4589` 离线 AST 守卫漏扫盲区，升级 [`tests/test_hard_invariants_static_guards.py`](../../../tests/test_hard_invariants_static_guards.py)：

1. **跨文件不动点继承解析（闭合 `ORMBaseModel` 约 19% 漏扫）**：
   - 新增 `resolve_pydantic_model_names`，对 `backend/` 全部生产文件做不动点闭包计算，自动追踪直接继承、导入别名（`from pydantic import BaseModel as BM`）以及任意多层间接基类（如 `ORMBaseModel` 及后续自定义基类）；
   - 将全仓 Pydantic 模型下限断言从 `>= 20` 抬升至 `>= 280` 并显式断言 `"ORMBaseModel" in known_pydantic`，防止退化回只扫直接基类。
2. **补全 Pydantic v1 导入与方法拦截**：
   - 拦截 `import pydantic.v1`、`from pydantic.v1 import ...`、`from pydantic import validator as ...` 别名装饰器；
   - 新增拦截 `.parse_raw(...)`、`.parse_file(...)`、`.dict(...)` 以及明确指向 Pydantic 模型的 `.json(...)`（类方法内 `self.json(...)`、带 Pydantic 类型注解的变量 `.json(...)`、或带 `exclude_unset`/`by_alias` 等 v1 关键字参数的 `.json(...)`），同时保留对 FastAPI/httpx 合法 `request.json()` / `resp.json()` 零误伤。
3. **兼容 SQLAlchemy 2.0 `ast.AnnAssign` 表名声明**：
   - `extract_tablenames_from_source` 同时解析 `__tablename__ = "..."`（`ast.Assign`）与 `__tablename__: str = "..."`（`ast.AnnAssign`）。
4. **增强红/绿双向自证**：
   - 覆盖上述全部新增拦截形态及合法 HTTP `.json()` 放行场景。

## Alternatives

- **硬编码把 `ORMBaseModel` 塞进 `_PYDANTIC_BASE_NAMES`**：否决——未来新建其他中间基类（如 `V2BaseOut`）仍会再次漏扫；跨文件不动点解析零维护成本且自动覆盖任意多层继承。
- **全仓无条件禁止 `.json()`**：否决——`backend/` 现存 5 处合法 `request.json()` / `resp.json()`，必须按接收方类型与关键字参数精准识别 Pydantic v1 形态。

## Verification

- 跨文件覆盖实测：`files=645, known_pydantic_names=482, total_models=483, ORMBaseModel_in_known=True`（完整覆盖间接继承 `ORMBaseModel` 的全部存量模型）
- `./scripts/project_python.sh scripts/run_pytest.py tests/test_hard_invariants_static_guards.py tests/test_source_scan_anchor_ratchet.py tests/test_offline_subset_guard.py -q` → **21 passed**（含新增间接基类、别名、`pydantic.v1`、`.dict()`/`.parse_raw()`/`.json()` 与 `ast.AnnAssign` 红/绿双向自证）
- `./scripts/project_python.sh tools/dev/check-internal-ip-leak.py` → 通过（4918 个文件无真实内网主机地址）
- `./scripts/project_python.sh scripts/run_gates.py check:quick` → **`[OK] check:quick (19 gates)`**（worktree 未配 `DATABASE_URL`，`schema-at-head` 按契约 WARN 跳过）
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）

## Revisit

- 若未来需要进一步覆盖运行时动态实例化但未加类型注解的 Pydantic 变量调用 `.json()`（无关键字参数），可再评估引入更细的局部赋值类型流推断；当前静态形态与所有已知 v1 迁移高频点已覆盖。
