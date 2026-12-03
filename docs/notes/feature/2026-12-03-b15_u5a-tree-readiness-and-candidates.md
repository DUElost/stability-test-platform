# B15 U5a 设备归队计数、全树测试异常与挂载候选

Status: proposed
Class: feature

## Decision

按 #4296 v1.3 §3、§4.2 和 ADR-0070 D3/D6 实施两个只读接口。

- `GET /tree` 以整树派发目标与 Job 涉及设备的并集计算规划数。每台有 Job 的设备各返回一行。最新 Job 按结束、开始、创建时间依次取首个有效时间比较，同一时间以 Job ID 定序。通过对应 `COMPLETED`，补跑沿用详情页的 `FAILED / ABORTED / UNKNOWN` 口径。其中当前 `ONLINE` 且没有 `ACTIVE` 租约的设备计入可立即归队数。
- `device_log_summary` 以树节点的 Run ID 查询 DeviceLogEvent。每个 event_type 返回计数及该类最近发生的一条记录，保留事件 ID、来源 Run、设备、子类型和检测时间。事件总数包含该树所有事件行。
- `GET /attach-candidates` 以请求节点的项目、build、时间为线索。项目相同、非空 build 相同或时间相差不超过 7 天，命中任一项即进入相关性筛选。时间取结束时间，缺失时取开始时间。结构条件沿用挂载写接口对终态、无父、独立根、无子孙的校验，并排除请求节点及所在树根。设备重合数按候选 Run 与整棵请求树的设备交集计算，依次按重合数、结束时间、ID 降序排列，结束时间缺失排末。

## Alternatives

只统计已生成的 Job 会漏掉派发目标。逐设备读取当前状态与租约会让查询次数随设备数量增长，联查 Device 并用 EXISTS 判断活动租约可以一次读取整树设备状态。按 event_type 在 PostgreSQL 内选代表事件，响应大小随类型数增长。

## Verification

- `env -u TEST_DATABASE_URL -u DATABASE_URL TESTING=1 PYTHONPATH=. .venv/bin/python scripts/run_pytest.py backend/tests/api/test_b15_u5a_tree.py backend/tests/services/test_b15_u2_subplan_tree.py tests/test_api_response_shape_contract.py -q` 使用临时 PostgreSQL 16，25 项通过。覆盖跨三层树的 DLE、无关树排除、设备最新重跑结果、实时上下线与租约释放、候选排除和排序。方案所列旧入口 `tools/dev/run_pytest_guarded.py` 在基线缺失，调用退出 2。现行入口验证了 6 GiB 内存上限和零 swap。
- `.venv/bin/python scripts/run_gates.py check:quick` 通过 16 项门禁。Alembic 对齐探针按未配置 DATABASE_URL 的路径跳过。
- `cd frontend && npm run type-check` 通过。后端响应模型与 TypeScript 类型的键集对拍包含两个日志结构和候选项。

## Revisit

U5b 联调时观察 7 天窗口内候选数量、重合排序和代表事件能否帮助操作者选中目标。候选是查询时的状态，提交挂载时由既有写接口再次校验。
