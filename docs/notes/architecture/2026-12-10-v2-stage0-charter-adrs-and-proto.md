# V2 阶段 0：宪章 ADR 组（ADR-0073–0078）、治理面同步与跨语言 Protobuf 契约

Status: implemented
Class: architecture

## Decision

承接 Owner 2026-12-09 裁决授权的 V2 第一性原理架构重构方案，本轮落地阶段 0（`V2-S0`）全部方向级宪章、治理面更新与跨语言 Wire 契约基线，采取当前仓库 `main` Strangler-Fig 增量演进路线，确保现网 78+ 台生产 Agent 主机零停机共存：

1. **总纲与 6 份 V2 宪章 ADR 定稿**：
   - 合入设计总纲 [`docs/design/2026-12-08-test-plan-workflow-skeleton.md`](../../design/2026-12-08-test-plan-workflow-skeleton.md)（v1.0，同步 §9.5 已拍板的刷机双模式共存与 `force` 默认保留 ≤30s 有界 5A Disarm 策略）；
   - 新建并接受 6 份 V2 宪章 ADR：[`ADR-0073`](../../adr/ADR-0073-v2-six-stage-workflow-and-execution-model.md)（六阶段执行模型）、[`ADR-0074`](../../adr/ADR-0074-v2-control-plane-async-nats-jetstream.md)（控制面 `PG + NATS JetStream` 与单异步 `asyncpg` 池）、[`ADR-0075`](../../adr/ADR-0075-v2-go-agent-and-privilege-runtime.md)（单二进制 Go Agent、Go 提权器、外置脚本兼容与三阶真机验证门禁）、[`ADR-0076`](../../adr/ADR-0076-v2-zero-mount-object-store-and-log-funnel.md)（全网 Agent 零挂载、15.4 单节点 MinIO 与单轨实时日志漏斗）、[`ADR-0077`](../../adr/ADR-0077-v2-root-tree-finalization-and-jira-delivery.md)（根任务树三维结束投影与双平台统一 JIRA 交付引擎）、[`ADR-0078`](../../adr/ADR-0078-v2-frontend-openapi-ws-and-workbench.md)（OpenAPI 自动类型生成、原生 WS/SSE 增量推流与六阶段工作台）。
2. **治理面与过渡台账同步**：
   - 同步更新 `docs/adr/README.md`（主表 + 新增 `M8` 看板行）、`docs/DOC-MAP.md`、`docs/design/2026-semantic-ownership.md`（6 条实锚入表，且 `frontend-feature-expansion` 由 `TBD` 升格为 `ADR-0078` 实锚）；
   - 按 Owner 授权修订 `AGENTS.md` 硬不变量（保持 79 行 / 7.2 KB 在 S6 预算内）并同步更新 `tools/dev/check_governance_surface.py` 的 S11 锚点与双向自测样例；
   - 在 `docs/governance/transitions.json` 登记 4 条有界 Strangler-Fig 过渡台账（`v2-dual-db-pool-shrink`、`v2-nats-redis-coexistence`、`v2-ws-socketio-coexistence`、`v2-openapi-handwritten-types-bridge`），每条显式绑定退出 ADR 锚与到期日。
3. **跨语言 Protobuf 契约与字段级漂移守卫（含 R1 独立复核全量收口）**：
   - 新增唯一 Wire 契约源 `contracts/proto/agent_v2.proto`（含 `buf.yaml`、`buf.gen.yaml`）与自动生成的 Python 绑定 `backend/core/proto_v2/`（位于 `core` 层，遵循 `.importlinter` C1/C4）；
   - 按 R1 复核补齐作业唯一终态契约（`JobCompletionReport` / `JobCompletionAck`）、`UNKNOWN → RUNNING` 围栏恢复握手（`JobResumeRequest` / `JobResumeResponse`）、与 `device_return.py` 1:1 对齐的 6 值逐专项解除结果（`DisarmResultStatus` + `FamilyDisarmResult`）、全量有状态采集/日志/上传消息的 `(execution_epoch, lease_fencing_token, stream_seq)` 强制字段与日志流完成水线，以及 `ADR-0073` 义务族补齐 `mtbf` 和 `ADR-0076` 显式写入 I4 原件保护护栏；
   - 在 `backend/requirements.txt` 引入 `protobuf>=5.29.0,<6.0` 并经 `scripts/ci/regenerate-lock.sh` 同步两份 `.lock` 文件；
   - 升级 `tools/dev/gen_proto_v2.py`：修复缺失父包 `google` 时 `find_spec` 崩溃缺陷，内置纯标准库二进制 `FileDescriptorProto` 解码器与 `.pyi` AST 字段级比对（即使无 `protoc` 且伪造 `_manifest.py` 摘要也能 100% 检出字段 Wire 类型/编号/枚举/注解漂移），接入 `scripts/run_gates.py`、`GATE_TO_CI_ANCHOR` 与 `.github/workflows/ci.yml` `lint` job，并在 `backend/tests/test_proto_v2_contract.py` 补充真实字段变异回归测试。

## Alternatives

- **备选 1（直接跳过宪章 ADR 立刻写竖切 1/2 代码）**：放弃。现行 `AGENTS.md`、S11 锚点、S15 语义归属表与 `ADR-0047`/`ADR-0018`/`ADR-0020` 均有硬性治理门禁，不先正式修订宪章会导致多处门禁冲突且丧失边界约束。
- **备选 2（单开长期 `v2` 分支或新建独立仓库）**：放弃。长期分叉分支与现网高并发修复（如 `B17`/`B18`/`B19`）极易产生大面积合并漂移；在 `main` 上以 Strangler-Fig 增量 PR + 特性开关演进风险更低。
- **备选 3（`proto-drift` 门禁强依赖 CI 安装 `buf`/`protoc`）**：放弃。采用「始终校验 `.proto` 语法 + `_manifest.py` SHA256 + 描述符一致，本机/容器具备 `protoc` 时再叠加逐字节比对」的双层守卫，确保裸 Python CI Runner 同样零漏检。

## Verification

- `tools/dev/check_governance_surface.py --self-test` 与 `--check --base origin/main`（S1–S15、S5x 全部阻塞项通过）；
- `tools/dev/check_transitions.py --self-test` 与 `tools/dev/check_transitions.py`（15 条 / 9 在途全通过）；
- `tools/dev/gen_proto_v2.py --self-test` 与 `--check`（合法解析、重复字段号、摘要漂移与真实 `protoc` 重编译比对全通过）；
- `tools/dev/check-internal-ip-leak.py --check -q`；
- `.venv/bin/python scripts/run_pytest.py backend/tests/test_proto_v2_contract.py tests/test_transitions_registry.py tests/test_requirements_lock.py`；
- `ruff`、`compileall`、`import-linter`（`.importlinter` C1–C5）、`env-inventory`、`inner-imports`、`god-files`、`tool-manifest`、`pollution`、`invariant-diff`。

## Revisit

- 竖切 2（`V2-S2`）引入 `agent-go/` 目录后，扩展 `tools/dev/gen_proto_v2.py` 同步校验 `agent-go/internal/proto/v2/agent_v2.pb.go` 零漂移；
- 竖切 4（`V2-S4`）物理退役 V1 双轨组件后，将 `docs/governance/transitions.json` 中 4 条 `v2-*` 过渡记录逐一置为 `done`（附 PR 证据），并将 `AGENTS.md` 硬不变量收窄为纯 V2 终态表述。
