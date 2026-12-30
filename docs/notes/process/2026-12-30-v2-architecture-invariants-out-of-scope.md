# 登记 V2 架构演进三项「维持不变」边界至 out-of-scope 与总纲/ADR

Status: implemented
Class: process

## Decision

依据 Owner 2026-12-30 围绕「Linux Agent Host 从 Python 切换至 Go」所做的全域第一性原理复盘，将 5 项同量级长期复利演进方案建单跟踪（`#4738`–`#4742`），并同步将 3 项明确**维持不变**的技术栈边界正式声明入仓内 L1 权威文档：

1. **[`docs/governance/out-of-scope.md`](../../governance/out-of-scope.md)**（唯一 L1 已裁定边界清单，刷新「最后更新」为 `2026-12-30`）：新增三行条目，完整写明裁定结论、裁定出处与可观测复议触发条件：
   - **控制面后端语言（FastAPI 业务编排层）**：维持 Python FastAPI + 单 `asyncpg` 异步连接池，不整体重写为 Go/Rust；优化聚焦清零存量同步 DB 文件（`#517`）与 `#4689` 退役；
   - **前端框架栈（React 19 + Vite + TanStack）**：不更换框架、不引入第二套并行前端框架，长期复利走页面减法（`#4742`）与高频实时掌控面；
   - **原厂闭源刷机协议（`SPFlashTool` / `spd_dump` 等）**：不逆向或自研重写私有刷机协议，维持 Go `execrunner` 托管原厂二进制 + 外层安全与 K-Lane 护栏。
2. **[`docs/design/2026-12-08-test-plan-workflow-skeleton.md`](../../design/2026-12-08-test-plan-workflow-skeleton.md)** §10.2：增补「明确维持不变的三项技术栈边界」小节并刷新「最后更新」日期，使阅读 V2 顶层架构蓝图的新会话与规划者第一时间获知红线。
3. **[`ADR-0074`](../../adr/ADR-0074-v2-control-plane-async-nats-jetstream.md)、[`ADR-0075`](../../adr/ADR-0075-v2-go-agent-and-privilege-runtime.md)、[`ADR-0078`](../../adr/ADR-0078-v2-frontend-openapi-ws-and-workbench.md)** §3 备选方案与 §6 关联文档：补齐对应「不采用整站重写/换框架/逆向刷机协议」说明及指向 `out-of-scope.md` 的双向指针（未改动各 ADR 的 `- 日期：` 字段，遵守 S15⑦ 规范）。

## Alternatives

- **只写入 `docs/governance/out-of-scope.md`，不更新 V2 总纲与三份 ADR 的备选节**：否决——新会话常直接从 `ADR-0074`/`0075`/`0078` 或 `2026-12-08-test-plan-workflow-skeleton.md` 进入架构评估，若不在这些入口处补齐交叉指针，仍可能绕开 `out-of-scope.md` 反复提议重写控制面或烧录器。
- **写入 `AGENTS.md` 硬不变量**：否决——遵循 `2026-12-21-governance-out-of-scope-registry.md` 既定纪律，不挤占 `AGENTS.md` 常驻上下文预算，按需经 L1 `out-of-scope.md` 与 `doc_search.py` 检索触达。

## Verification

- `./scripts/project_python.sh tools/dev/doc_search.py "FastAPI 业务编排层" --mode current --limit 5` → 通过：L1 命中 `docs/design/2026-12-08-test-plan-workflow-skeleton.md` 与 `docs/governance/out-of-scope.md`
- `./scripts/project_python.sh tools/dev/doc_search.py "原厂闭源刷机协议" --mode current --limit 3` → 通过：L1 命中 `ADR-0075`、`2026-12-08-test-plan-workflow-skeleton.md` 与 `docs/governance/out-of-scope.md`
- `./scripts/project_python.sh tools/dev/doc_search.py "React 19" --mode current --limit 3` → 通过：L1 命中 `03-frontend.md`、`ADR-0078` 与 `2026-12-08-test-plan-workflow-skeleton.md`
- 6 个变更文件的相对 Markdown 链接校验 → 通过（0 个断链）
- `./scripts/project_python.sh tools/dev/check_governance_surface.py --check --base origin/main` → 通过（阻塞项全绿：S1–S15、S5x）
- `./scripts/project_python.sh tools/dev/check-internal-ip-leak.py` → 通过（无真实内网主机地址）
- `PATH="/opt/homebrew/bin:$PATH" ./scripts/project_python.sh scripts/run_gates.py check:quick` → `schema-at-head`（WARN，本机无 `DATABASE_URL`）、`env-inventory`、`ruff`、`eslint`、`tsc` 均通过；在 `knip` 停止（本机 `frontend/node_modules` 缺少 `openapi-typescript` 二进制，属本机依赖未刷新环境问题；本 PR 仅改 `docs/`）
- 补跑 `check:quick` 其余静态/治理门禁与 `check:pr` 静态子集（`compileall`、`layering`、`orphan-models`、`gov-surface`、`ai-work`、`god-files`、`inner-imports`、`tool-contract-fixture`、`tool-manifest`、`transitions`、`proto-drift`、`sync-db-ratchet`、`pollution`、`alembic-immutability`、`invariant-diff`、`ip-leak`）→ 16 项全绿；`openapi-drift` 的 `--self-test` 通过，但 `--require-ts` 同因本机缺少 `openapi-typescript` 失败
- `./scripts/project_python.sh scripts/run_pytest.py tests/test_doc_search.py tests/test_transitions_registry.py -q` → blocked（macOS 无 Linux cgroup v2 内存硬顶，遵循 `AGENTS.md` 不绕过 `run_pytest.py`，交由 Linux CI 验证）
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）

## Revisit

- 任一项满足 `docs/governance/out-of-scope.md` 中登记的「复议触发条件」（例如：清零 77 个同步 DB 文件后 150+ Host 压测仍实证 FastAPI CPU 为真实瓶颈，或原厂停止提供 Linux CLI 烧录器）时，携带实测证据在新 Issue 中发起裁决，并在同一变更 PR 同步更新 `out-of-scope.md` 与对应 ADR。
