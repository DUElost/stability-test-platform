# B12-U11：派发闸覆盖收口（C16）

Status: implemented
Class: feature

## Decision

落地 `#4206` 规划 v2.3 单元 **U11**，承接 U9（#4287）合入后复核的「需修改 +
退回规划者」处置：

1. **单一闸实现下沉**：将 U9 的 DB 装配闸从 `plans.py` 私有
   `_assert_atomic_protection_gate` 抽为
   `plan_dispatcher_sync.assert_atomic_protection_gate`；HTTP preview/run 与
   `prepare_plan_run`（进而覆盖 `dispatch_plan_sync` 的 SCHEDULE/CHAIN/AI 形态）
   均 import 同一函数，禁止复制判定逻辑。纯判定仍在
   `plan_dispatcher_core.check_atomic_protection_gate`。
2. **非 HTTP 入口挂闸**：`prepare_plan_run` 在步骤完整性校验之后、创建
   PlanRun 之前调用共享闸；capable 主机 + 无组刷机拒绝并返回
   `atomic_protection_lost`，与 HTTP 入口行为无差异。
3. **HTTP 接线钉子（U9 needs-fix）**：保留 preview/run 两处显式调用，并以 AST
   + 行为间谍测试钉死——删除任一调用必须变红；preview 不经 prepare，不能只靠
   dispatcher 内闸覆盖。
4. **滚动降级**：无能力主机经 prepare/dispatch 放行，口径与 C13.3 一致。

## Alternatives

- **仅在 `prepare_plan_run` 挂闸、删掉 HTTP 两处调用**：preview 走
  `preview_plan_dispatch_sync` 不经 prepare，会丢掉预检 fail-closed；且无法
  收口 U9「删调用仍绿」的接线钉子项。
- **在 `dispatch_plan_sync` 再显式调一次闸**：它只转调 `prepare_plan_run`，
  双调只会重复查库；以 prepare 一处挂闸 + 双入口行为测试覆盖 C16.1。
- **把 DB 装配闸放进 `plan_dispatcher_core`**：U11 文件集限定 sync + plans +
  测试；core 已持有纯判定，装配留在 sync 与派发 I/O 同层。

## Verification

```bash
./scripts/project_python.sh scripts/run_pytest.py \
  backend/tests/services/test_atomic_gate_entries_u11_4206.py -q
STP_GATE_BASE_REF=origin/main ./scripts/project_python.sh \
  scripts/run_gates.py check:quick
```

定向套件须全绿；`check:quick` 16 门全绿。复核者可负向：删 `plans.py`
preview/run 两处 `assert_atomic_protection_gate(...)` → AST/行为钉子变红；
删 `prepare_plan_run` 内调用 → AST 钉子变红且直调 prepare/dispatch 漏拒。

## Revisit

- 链式/调度入口若有 `plan_dispatcher_sync` 之外的第三条直发路径，登记后另行
  收口。
- `U9` 合入后复核的需修改项随本单元合入且复核通过一并收口；阶段 3 激活前置
  仍要求 U11 独立复核 PASS（合入不等于生效）。
