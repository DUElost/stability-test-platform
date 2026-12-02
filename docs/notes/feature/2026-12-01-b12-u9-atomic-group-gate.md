# B12-U9：atomic_group 保存往返 + 派发硬闸

Status: implemented
Class: feature

## Decision

落地 `#4206` 规划 v2.1 单元 **U9**（C13），与 U6/U8 文件集零重叠：

1. **保存往返**：前端 `PipelineStep` / `PlanStep` / `PlanStepCreate` 补
   `atomic_group` / `skip_satisfies_delivery`；`planEditUtils` 三处收口
   （`rebuildLifecycleFromPlan`、`buildStepsForApi`、`normalizeTemplateSteps`）
   按既有 `stall_seconds` 规则透传——已配置才写键，未配置不写键，保持
   `snapshot()` 脏检查稳定。后端 `plans.py` 侧字段由 U4b 已齐备，本单元以
   往返测试钉住「不得静默吞键」。
2. **派发硬闸 fail-closed**：`plan_dispatcher_core` 新增
   `check_atomic_protection_gate` / `find_atomic_protection_violations`；
   `preview_plan_run` 与 `run_plan` 共用 `_assert_atomic_protection_gate`。
   刷机步骤（已知刷机脚本族，或脚本版本声明 `critical_section_guard`）缺
   `atomic_group` 且目标主机具备原子保护能力时，以机读原因码
   `atomic_protection_lost` 拒绝（HTTP 400 结构化 `detail`）；前端预检/确认
   如实展示原因码与违规步骤/主机。
3. **能力词表双认**：主机能力认 `atomic_commit`（现行心跳词表），同时认字面
   `critical_section_guard`（C13 表述/脚本能力词表），任一命中即视为 capable；
   两者皆无的主机按 C13.3 滚动降级放行，不得误拒。MTK `flash_firmware`
   无内置模板，按脚本名识别，同样命中硬闸。

## Alternatives

- **保存时就拒绝无组刷机 Plan**：目标主机能力在保存时不可知，会误拒发往
  旧主机的合法 Plan；闸挂在预检/派发入口，保存链路只保证不丢组。
- **闸放进 `plan_dispatcher_sync`**：超出 U9 行文件集（U8 域）；改为在
  `plans.py` 两个 HTTP 入口前置同一把闸，调度/链式派发路径不在本单元范围
  （见 Revisit）。
- **只认脚本 `critical_section_guard` 声明判刷机步**：现行 MTK
  `flash_firmware@1.4.4` 未声明该能力且无模板，会漏闸；按刷机脚本族名识别
  为主、声明为辅。

## Verification

```bash
./scripts/project_python.sh scripts/run_pytest.py \
  backend/tests/services/test_atomic_group_gate_u9_4206.py -q
# 前端：planEditUtils 往返（两份展锐模板应用→保存→回读一致）+ 预检展示
cd frontend && npx vitest run \
  src/pages/orchestration/planEditUtils.test.ts \
  src/pages/execution/PlanExecutePage.test.tsx
./scripts/project_python.sh scripts/run_gates.py check:quick
```

本地结果：后端 21 passed；前端 2 文件 100 passed。required CI 以 PR 为准。

## Revisit

- U6（PR #4269）合入后，展锐模板自带 `atomic_group: "flash_delivery"`，
  本单元往返测试的合成模板夹具即与线上模板同形；届时可考虑改为直接读
  内置模板 JSON 断言。
- 调度/链式派发（`dispatch_plan_sync` 等非 `plans.py` 入口）未挂本闸：若
  后续要求调度路径同样 fail-closed，需另开单元把闸下沉到 dispatcher 层。
- 阶段 3 激活前 U9 须过独立复核 PASS（#4206 §5.2）；合入不等于生效。
