# 修复主干全量 CI 的两处后端夹具

Status: implemented
Class: bug-fix

## Decision

- 动态 CPU 排序分页测试在独立测试库内按序给四台主机分配互异 IP，避免随机地址在插入时触发 `uq_host_ip`。保留排名变化、快照分页和只读断言。
- Teardown 恢复测试给任务夹具补上 `negotiated_capabilities=None`，对应 `JobInstance` 上未协商能力的可空字段。保留恢复标记、清理结果和终止原因断言。

## Alternatives

- 扩大随机地址范围仍会保留撞号概率。修改恢复服务的字段读取会扩大改动范围，该字段已由任务模型声明。

## Verification

- [全量 CI 首轮](https://github.com/DUElost/stability-test-platform/actions/runs/46344024124/attempts/1)出现两处失败。自动重跑再次报出恢复夹具的 `AttributeError`。
- 修改前在隔离 PostgreSQL 上复现恢复夹具失败。修改后使用项目 pytest 入口执行主机分页、Teardown 恢复和 U4b 能力兼容三个测试文件，20 个用例通过。

## Revisit

- 当恢复响应依赖新的持久化字段时，同步检查直接构造任务夹具的用例。
