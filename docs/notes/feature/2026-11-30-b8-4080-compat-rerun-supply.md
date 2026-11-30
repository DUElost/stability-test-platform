# B8 #4080：受控兼容补跑的 Agent 本地原件异步供给协议

Status: implemented
Class: feature

日期：2026-11-30　关联：#4080（承接 #4045 / 探针 #4046；Refs #3800）
Owner 签字：issue 评论 7270332966（五项接口契约锁定）

## Decision

按 Owner 签字落地「绑定单次 CompatRerun 的异步供给」，不复用 G6 记录语义：

1. **表**：新建单数表 `compat_rerun_supply`（`FOR UPDATE` + attempts 退避）；不用 JSONB。
2. **触发**：显式 `POST …/dedup/compat-rerun-supply` 预登记 `AWAITING_SUPPLY` 并写入供给行；
   不得在 trigger 内阻塞等待。全部供给 `VERIFIED`/`FAILED` 后，同 `request_key` 首次且唯一
   一次 `COMPLETED` 装配；命中已 VERIFIED 隔离副本时禁止自删覆写；仍缺源按 D15-7
   `is_partial` + `missing_items`。
3. **权限/安全与稳态 I4 衔接**：仅 Owner/admin；五元组
   `plan_run_id / platform / delivery_version_id / request_key / compat_rerun_id`；
   只按已登记 `dle_id + host_id` 索取。首次发起时，正常完结 run 的 `FINAL` 轮已 `CLOSED` 且
   G6 代表已 `VERIFIED`（此时在途保护集为空），本地原件未过期的判据为 `PlanRun` 未被清理且
   候选 `DLE.state != PRUNED`（ADR-0062 D11 第 1 条）；写入 `PENDING` 供给行后自动占用
   `list_material_protected_run_ids` 阻止在途回收（Agent 轮询与回执侧同步核验该保护位）。
   若缺中心副本的发生已全部 `PRUNED`，在建单前以 `409 SUPPLY_OUTSIDE_I4` 拒绝且不留空行。
   目的地仅 `compat_reruns/{run}/{platform}/r{id}/events/`；禁止写入 `evidence/`、禁止改写
   DLE/DeliveryVersion/证据台账、禁止通用 pull。
4. **Agent**：G6 式轮询待办 + 回执（`X-Agent-Secret`）；隔离 temp 无 symlink 复制后
   `rename`；控制面重读哈希才 `VERIFIED`。复制保持 `published == src_before`，
   **不**调用 `aee_extract` 物化 `*.DEC`。
5. **上限**（env 可调，已登记 `.env.example` + env_inventory）：单次最多 200 事件、
   累计 20 GiB、单事件 2 GiB、总超时 30 min（`supply_timeout`）；`MAX_ATTEMPTS=5`，
   退避 60/120/240/480，轮询上限 50。
6. **路径守卫（CodeQL py/path-injection on #4265）**：装配 `_compat_under`、供给
   `_supply_under` 均为**同文件** sanitizer——分量显式拒 `..`/分隔符，
   `os.path.realpath` + `startswith(root + sep)` 后返回 **realpath 字符串**，
   sink 用 `os.makedirs` / `os.path.exists` / `shutil.rmtree` 吃该字符串（GHAS
   能识别；仅 `is_relative_to` / 跨模块 helper 在本 pack 上不足以消警 132–138）。
   `aee_subdir` 白名单仅 `aee_exp`/`vendor_aee_exp`。属真风险面硬化，非误报压制。

## Alternatives

- **扩展 G6 `EvidencePublication`**：探针 P3 否证（身份=分区×代表、目的地=`evidence/`、
  VERIFIED 触发交付重算）。
- **trigger 内同步等待 / 自动异步挂起**：签字否决同步阻塞；本方案用显式供给端点 +
  同 key 收口，装配前对未结算供给返回 409。
- **控制面推命令通道**：签字选择沿用 Agent 轮询。
- **供给副本同样物化 `.DEC`**：签字选择纯字节等价，避免在线 Agent 批量 `aee_extract`；
  Jira 导出仍走控制面既有补解兜底。

## Verification

- `./scripts/project_python.sh scripts/run_pytest.py backend/tests/services/test_b8_4080_compat_rerun_supply.py -q`
  → `14 passed`（隔离 PG16 testcontainers + 临时根；含 P1–P4 继承守卫、真实稳态 `FINAL` 已闭 + 代表已 `VERIFIED` 经真实 Agent HTTP 路由供给非代表并完成同 key 装配的端到端正例、全缺源已 `PRUNED` 建单前 `409 SUPPLY_OUTSIDE_I4` 拒绝且零孤儿行、同 key 终态装配不覆写、超事件/超字节/超时/回执期 PRUNED/越界/symlink/COMPLETED 不可改写）。
- `./scripts/project_python.sh tools/dev/env_inventory.py --write` 已刷新
  `docs/development/environment-variables.md`。
- 门禁：本地 `run_gates.py check:quick` 16 gates 通过；required CI 以本 PR 为准。
- `CompatRerunSupplyRequestOut` / `CompatRerunSupplyItemOut` 已登记 `_MODEL_PAIRS`
  （对拍 `CompatRerunSupplyRequestPayload` / `CompatRerunSupplyItem`）；
  `tests/test_api_response_shape_contract.py::test_typed_endpoints_are_registered_or_reasoned`。
- 未执行：生产实机 Agent 真机复制与多 host 并发供给。

## Revisit

- 已收口（#4080 补刀）：消除首次供给对「必须已有未关闭轮次或在途 G6 发布」的循环前置依赖，稳态完结 run 直接按未 `PRUNED` 本地原件建单并在途锁住 I4。若未来按 ADR-0062 D11 第 2 条为本地缓冲设独立 N 天窗口，Agent 清理器将超期事件置为 `PRUNED` 后本判据自动联动拒绝。
- Agent `CompatSupplyUploader` 与 `EvidenceUploader` 双轮询的主机负载；若需合并轮询
  周期可再收敛。
- 留存口径已由 #4050/#4056 合入，本单不重复改。
