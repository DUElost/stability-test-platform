# B15 U5a 设备归队计数、全树测试异常与挂载候选

Status: implemented
Class: feature

## Decision

按 #4296 v1.5 §3、§4.2 和 ADR-0070 D3/D6 实施两个只读接口。

- `GET /tree` 以整树派发目标与 Job 涉及设备的并集计算规划数。每台有 Job 的设备各返回一行。最新 Job 按结束、开始、创建时间依次取首个有效时间比较，同一时间以 Job ID 定序。通过对应 `COMPLETED`，补跑沿用详情页的 `FAILED / ABORTED / UNKNOWN` 口径。可立即归队仅限最新 Job 为 `FAILED / ABORTED`、当前 `ONLINE` 且准入无阻塞的设备。服务批量复用派发分类器，将首个阻塞原因写入 `recovery_blocker`。分类器未给出原因时，读侧用设备状态、已观测租约或作业状态解释归队限制。计数直接汇总 `is_recoverable_online` 为真的设备。
- 网络策略与派生入口共用当前计划的步骤解析逻辑。树详情默认使用请求节点的 Plan，显式传入 `target_plan_id` 后按指定 Plan 判定并在响应中回显其 ID。显式指定的 Plan 不存在时返回 404。只有默认 Plan 已缺失时，才从请求节点的冻结快照解析策略。
- 显式目标限于 PostgreSQL INTEGER 的正值范围。超界与不存在的目标均返回 404。Legacy AEE 计划遵循计划详情的可见性规则，显式改选返回 404。按该计划查看历史树时，所有设备返回 `legacy_aee_scripts_disabled` 且可归队数为 0。读侧用一条普通 SELECT 读取已提交的 Plan 和步骤，写侧沿用确认锁。
- `device_log_summary` 以树节点的 Run ID 查询 DeviceLogEvent。每个 event_type 返回计数及该类最近发生的一条记录，保留事件 ID、来源 Run、设备、子类型和检测时间。事件总数包含该树所有事件行。
- `GET /attach-candidates` 以请求节点的项目、build、时间为线索。项目相同、非空 build 相同或时间相差不超过 7 天，命中任一项即进入相关性筛选。时间取结束时间，缺失时取开始时间。结构条件沿用挂载写接口对终态、无父、独立根、无子孙的校验，并排除请求节点及所在树根。设备重合数按候选 Run 与整棵请求树的设备交集计算，依次按重合数、结束时间、ID 降序排列，结束时间缺失排末。

## Alternatives

只统计已生成的 Job 会漏掉派发目标。逐设备读取当前状态与租约会让查询次数随设备数量增长，联查 Device 并用 EXISTS 判断活动租约可以一次读取整树设备状态。按 event_type 在 PostgreSQL 内选代表事件，响应大小随类型数增长。

## Verification

- `env -u TEST_DATABASE_URL -u DATABASE_URL TESTING=1 PYTHONPATH=. .venv/bin/python scripts/run_pytest.py backend/tests/api/test_b15_u5a_tree.py backend/tests/services/test_b15_u2_subplan_tree.py tests/test_api_response_shape_contract.py backend/tests/services/test_plan_dispatcher_device_validation.py -q` 使用临时 PostgreSQL 16，95 项通过。网络 HTTP 反例从真实派发生成的标准快照出发，验证手工 USB 网络会话在无网络步骤、同计划改为 Wi-Fi 和显式改选 Wi-Fi 计划时与派生一致。另覆盖不存在的目标返回 404 和默认计划缺失时的快照回退。
- 第 3 轮返修的 PostgreSQL 回归覆盖正负越界、Legacy AEE 计划显式改选与历史树、只读事务以及另一会话持有 Plan 行锁。另用相同隔离 runner 单跑 `test_for_share_blocks_update_until_the_snapshot_freezes`，1 项通过，确认写侧仍持锁至快照冻结。
- `.venv/bin/python scripts/run_gates.py check:quick` 通过 16 项门禁。Alembic 对齐探针按未配置 DATABASE_URL 的路径跳过。
- `cd frontend && npm run type-check` 通过。后端响应模型与 TypeScript 类型的键集对拍包含两个日志结构和候选项。

## Revisit

U5b 联调时观察 7 天窗口内候选数量、重合排序和代表事件能否帮助操作者选中目标。候选是查询时的状态，提交挂载时由既有写接口再次校验。
归队就绪态反映读取时的准入，派发仍会按提交时的目标 Plan 和设备状态重新检查。
