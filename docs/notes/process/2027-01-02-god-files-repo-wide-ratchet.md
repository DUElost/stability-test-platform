# 上帝文件门禁升级为全仓源码行数棘轮（护航 V2 防止新增巨石文件）

Status: implemented
Class: process

## Decision

将 `tools/dev/check_god_files_ceiling.py` 从仅监控 2026-09 遗留的 4 个历史文件升级为全仓手写生产/工具源码棘轮（同步扩充 `tests/test_god_files_ceiling.py`）：

1. **保留既有 `CEILINGS` 4 个核心文件的严苛封顶**（`plan_runs.py` 507、`agent_api.py` 411、`projects.py` 378、`backend/agent/main.py` 34），完全兼容既有单测与历史瘦身成果；
2. **新增全仓扫描默认硬顶 `DEFAULT_MAX_LINES = 1000`**：覆盖 `backend/`、`agent-go/`、`frontend/src/`、`tools/`、`scripts/` 下全部手写源码（`.py`/`.ts`/`.tsx`/`.go`/`.js`/`.jsx`/`.sh`），豁免测试文件/目录与自动生成产物（`*.pb.go`、`_pb2.py*`、`*.d.ts`、`generated/`、`proto_v2/`）；任何新建或当前 ≤1,000 行的生产/工具文件不得突破 1,000 行；
3. **新增存量超千行冻结基线 `LEGACY_CEILINGS`（98 个文件）**：按 `main@516a09955` 实测行数锁定（含 V2 已长成的 `trigger_v2.py` 3,392、`admission_v2.py` 3,122、`log_funnel_v2.py` 2,640、`engine.go` 2,513、`delivery_v2.py` 2,462 等），执行「只降不升」棘轮；瘦身至 ≤1,000 行不报红并打印可移除提示，文件删除/改名未同步清理条目时按过期条目报红。

## Alternatives

1. **仅把几个 V2 大文件手工加入原 4 文件 `CEILINGS` 表**：下次新建 V2/脚本/前端文件时仍会悄然长成新的 2,000–3,000 行上帝文件，重演「只盯旧桩、新债失控」；全仓扫描默认硬顶才能根治；
2. **对存量 98 个文件统一加 5% 宽松缓冲**：允许大型 3,000 行文件无感再涨 150 行，削弱棘轮约束；按实测精确行数锁定使任何扩容都在 PR diff 中显式可见；
3. **把测试文件也纳入 1,000 行硬顶**：参数化测试夹具矩阵天然较长，强行拆测试收益低且增加摩擦，故豁免测试目录与测试文件名。

## Verification

- 本地运行 `.venv/bin/python tools/dev/check_god_files_ceiling.py --self-test` 与 `.venv/bin/python tools/dev/check_god_files_ceiling.py`（扫描 1,338 个手写生产/工具源码全绿）；
- 本地纯 Python 直接运行 `tests/test_god_files_ceiling.py` 全部 8 个测试断言通过；
- 本地通过 `check_governance_surface.py --check --base origin/main`、`check-internal-ip-leak.py`、`check_invariant_diff.py --base origin/main`、`check_transitions.py`、`doc_search.py --self-test`、`ruff`、`compileall`；
- 待远端 required CI（含 `lint` 与 `pr-agent-tests` 跑完整 `tests/test_god_files_ceiling.py`）全绿验收。

## Revisit

- 随 V2 切流后按 `#4689` 退役 V1 大文件或拆分 `trigger_v2.py` / `admission_v2.py` 时，同 PR 移除或下调 `LEGACY_CEILINGS` 条目；
- 若某类语言（如 Go 或前端组件）需要更细粒度阈值（如 800 行），可在本脚本内按后缀细分默认上限而无需新增门禁。
