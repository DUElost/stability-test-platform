# V2-S6 F2：空事件 4C 摘要 `"events":null` 跨端契约双向修复

Status: implemented
Class: bug-fix

## Decision

针对批次 V2-S6（`#4767` v1.2，`#4767#issuecomment-8302479386`）L4 验收在 `15.201` 检出的跨端契约缺陷 **F2**（无事件 4C 运行的 KV `job4c.<id>` 序列化为 `"events":null`，控制面 `Custom4CJobSummaryOut` 拒收 `None` 且 `_validate_custom_4c_summary` 静默返回 `None`，导致 `live-state` 丢失整份 `custom_4c`、监控页显示「尚无 4C 循环摘要上报」），采用最小双向修复且不触碰 `backend/services/monitoring_v2.py`（避开上帝文件行数上限）：

1. **Go 生产者根治（`agent-go/internal/engine/custom4c.go`）**：将 `marshalCustom4CSummaryBounded` 中对 `in.Events` 的拷贝逻辑从 `if in.Events == nil { ... } else { append([]Custom4CEvent(nil), in.Events...) }` 改为 `if len(in.Events) == 0 { in.Events = []Custom4CEvent{} } else { ev := make([]Custom4CEvent, len(in.Events)); copy(ev, in.Events); ... }`。`append([]T(nil), emptyNonNil...)` 会返回 `nil` 切片并被 `encoding/json` 编码为 `null`；改用 `len == 0` 分支与 `make+copy` 后，空事件切片始终序列化为 `"events":[]`。其余 `Steps`、`LastMetrics` 与有界裁剪路径经核查均初始化为非 `nil` 空 map/slice（包括超 16 KiB 逐级丢弃事件至 0 条及最小兜底信封），不会输出 `"events":null`、`"steps":null` 或 `"last_metrics":null`。
2. **Python 消费侧向后兼容归一化（`backend/api/schemas/monitoring_v2.py`）**：
   - `Custom4CStepSummaryOut` 新增 Pydantic v2 `@field_validator("last_metrics", mode="before")`，仅将 `None` 归一化为 `{}`；
   - `Custom4CJobSummaryOut` 新增 Pydantic v2 `@field_validator("steps", mode="before")`（`None → {}`）与 `@field_validator("events", mode="before")`（`None → []`）。
   保持字段类型注解不变，JSON Schema / OpenAPI / TypeScript 产物零漂移，同时兼容历史 `job4c.*` KV 与 PG `metrics_json.custom_4c` 存量 `null` 载荷。
3. **双端回归单测**：
   - `agent-go/internal/engine/custom4c_test.go` 新增 `TestCustom4CSummaryNeverMarshalsNullCollections`，覆盖非 `nil` 空切片、`nil` 切片/`steps`/`last_metrics` 以及超 16 KiB 满载裁剪至 0 条事件三种情形；
   - `backend/tests/test_custom_artifacts_v2.py` 新增 `test_custom_4c_null_collections_normalized_without_dropping_summary`，复现 `15.201` KV `job4c.17` 真实零事件载荷（`events: null`、`last_metrics: null`），验证 `Custom4CJobSummaryOut`、`_validate_custom_4c_summary` 与 `build_plan_run_live_state`（PG 与 KV 双路径）均不再返回 `None` 并保留全部计数字段。

涉及文件：`agent-go/internal/engine/custom4c.go`、`agent-go/internal/engine/custom4c_test.go`、`backend/api/schemas/monitoring_v2.py`、`backend/tests/test_custom_artifacts_v2.py`、`docs/notes/bug-fix/2027-01-02-v2-s6-f2-custom4c-empty-events-null.md`。

## Alternatives

1. **仅修 Go 侧**：无法兼容 `15.201` 或存量历史运行中已经落入 PG `metrics_json.custom_4c` / 未重启旧 Agent 上报的 `events: null` 与 `last_metrics: null` 载荷。
2. **仅修 Python 侧或改宽 schema 为 `Optional[...]`**：不修复 Go 生产者契约违约，且改宽字段类型为 `Optional` 会改变 `contracts/openapi/openapi.json` 与前端 `schema.d.ts` 契约，增加无谓的跨端漂移。
3. **修改 `backend/services/monitoring_v2.py` 的 `_validate_custom_4c_summary` 兜底逻辑**：该文件已触及上帝文件行数上限，且在 Pydantic schema 层做 `mode="before"` 归一化对所有消费方生效，侵入面更小。

## Verification

- Go 检查与竞态测试：`cd agent-go && go vet ./... && go test -race -count=1 ./internal/engine` — 通过（`ok github.com/DUElost/stability-test-platform/agent-go/internal/engine 13.465s`）。
- 后端隔离测试库 pytest：`unset TEST_DATABASE_URL && TESTING=1 JWT_SECRET_KEY=test-secret PYTHONPATH=. .venv/bin/python scripts/run_pytest.py backend/tests/test_custom_artifacts_v2.py backend/tests/test_monitoring_v2.py -q` — 通过（`49 passed, 1 skipped, 1 warning in 28.05s`，testcontainers Postgres + cgroup `memory.max=6442450944`）。
- OpenAPI / TS 漂移校验：`export_openapi.py --check --require-live --require-ts` — 通过（`288 路径 / 621 Schemas，零漂移`）。
- 函数体内 import 棘轮：`check_inner_imports.py` — 通过（`602 处 ≤ 基线 602`）。
- 内网 IP 泄漏检查：`check-internal-ip-leak.py --check` — 通过（`5186 个文件无真实内网主机地址`）。
- 静态门禁全集：`scripts/run_gates.py check:quick`（工作树临时挂载主仓 `frontend/node_modules` 软链并在退出时移除）— 通过（`[OK] check:quick (19 gates)`；`schema-at-head` 因未设 `DATABASE_URL` 打印 WARN 跳过）。
- Pending：远端 Draft PR 6 项 required CI 与 `15.201` 预演补跑 S-C / S-D2。

## Revisit

- 待本 PR 合入并重新部署到 `15.201` 后，补跑 S-C / S-D2 零事件 4C 场景，确认 `live-state` 正确返回 `custom_4c`（`events: []`）且监控页摘要区正常渲染计数。
- 若未来全机队已升级至包含本次 Go 修复的版本且不再存在历史 `events: null` / `steps: null` / `last_metrics: null` 记录，可评估保留或收敛 Python schema 层的 `None` 归一化 validator。
