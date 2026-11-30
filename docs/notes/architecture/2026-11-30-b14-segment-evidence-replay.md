# B14-U0 专项执行证据回放记录

Status: proposed
Class: architecture

## Decision

以 [ADR-0068 草案](../../adr/ADR-0068-specialty-segment-evidence.md) 为 #4263 的模型裁决入口。代码与证据通路基线为 `af3fe43df`。本次只读检查了已归档开关机采样、Run 1767 的 setup/finish trace 和对应 DDR 结果明细。现场来源见 [#3801](https://github.com/DUElost/stability-test-platform/issues/3801)、[#3722](https://github.com/DUElost/stability-test-platform/issues/3722)、[#4253](https://github.com/DUElost/stability-test-platform/issues/4253)。

## Alternatives

设备时钟和文件名在归属不明时无法作为 JOIN 键。现有 `trace_event_id` 适合一条逻辑上报的幂等性；DDR setup 生成的会话键则是专项证据。独立的段身份使控制面可以同时验证事件幂等、业务归属及设备侧动作。

## Verification

### 已读取的现场输入与判定

| 样本 | 输入与实际回放 | 判定及边界 |
|---|---|---|
| 开关机 Job 201615 | setup 完成于 08:22:02 UTC，finish 完成于 08:31:51 UTC。段内同设备 uptime（秒）两次回落，08:22:04 至 08:22:40 从 40528.88 到 16.12，08:23:38 至 08:24:08 从 74.12 到 16.08。finish 为 2/2、0 次重启失败、PASS。 | 在这个受控短测中，轮次与设备两次重启相符。业务正例为已证实至少 2 次。 |
| 开关机 Job 201633 | setup 曾上报成功。段前/后 uptime 为 12173172.11/12174657.20 秒，增量约 1485 秒，与观察窗长度相符。段附近的 206 个有效采样推导出的开机时刻极差约 0.3 秒。进程证据为 Pending ServiceRecord 的 app=null，finish 为 0/0、INCOMPLETE。 | 同设备连续 uptime 覆盖测试段，在此条件下证实零次重启。只给 finish 或 Pending ServiceRecord 时应降为未知。 |
| DDR Job 211182，Run 1767 | setup UUID 与 finish 摘要、明细中的 pipeline 和 DDR 两份会话一致。7 个 MODULE_PASS_START，6 个 MODULE_PASS_PASS，末尾 TEST_END PASS；28 个 ITEM_PASS。 | 结合本会话的启动与设备进度，证实进入 7 轮，业务 PASS。单数 MODULE_PASS_PASS 会少算末轮。 |
| DDR Job 211183，同一跑次 | setup 与两份会话匹配。4 个 MODULE_PASS_START，3 个 MODULE_PASS_PASS；第 4 轮已有设备子项执行，随后 DDR:DONE_FAIL，当前轮为 4、计划 7。 | 证实进入 4 轮，业务 FAIL；失败样本仍贡献执行量。 |
| 跨会话负例（人为错配） | 故意将 211183 的 setup 与 211182 的 PASS 明细配对。前者的 setup UUID 与后者的会话 UUID 不等。 | 归属失败，返回未知；这个组合没有在生产发生。 |

Run 1767 的只读选择范围为该跑次的 Job 及 `aging_ddr_setup` / `aging_ddr_finish` 的 COMPLETED trace。共 96 条 setup、28 条 finish，28 个 Job 有收尾样本。按 trace 指向的原件核实，其中 27 组为同会话 PASS（当前轮 7/7），1 组为同会话 FAIL（4/7）。剩余 68 个 Job 在这个查询中没有 COMPLETED finish，单凭这次选样无法判定执行量。这里的 28 是步骤结果数，与 Job 终态统计使用不同口径。

### 复核步骤与离线反例

开关机归档目录为 `b6-20261025/l1/expanded-sample-20261026`。从 `final-traces.json` 提取上述 Job 的 setup/finish 时间，按 device_id 关联 `monitors/device-*.jsonl` 的有效 uptime，再与 `baselines.json`、`device-postchecks.json`、`final-business-metrics.json` 对账。DDR 侧通过 `job_instance.id = step_trace.job_id` 限定 plan_run_id=1767，取上述两类步骤输出。按同一 Job 的 setup UUID 校验明细两份会话，逐行读取模块开始、模块通过与终止记录。报告文本本身无独立会话标识，后续适配器还需验证本段报告更新或有会话绑定的设备进展。原始序列号、路径中的序列号和会话 UUID 均从示例中省略。

下面的无设备离线回放可在仓库根目录交给 `./scripts/project_python.sh -` 执行。字母代替真实会话 UUID，保留相等关系。段 A / B 是同一 Job、同一静态位置的两次逻辑启动，用于验证提案要求的区别；事件键来自基线 Agent 方法，段标识是候选模型的输入。此回放不证明未来的 checkpoint 持久化已经实现。

```python
from types import SimpleNamespace
from unittest.mock import Mock

from backend.agent.pipeline_engine import PipelineEngine

mq = Mock(connected=True)
engine = SimpleNamespace(_run_id=17, _fencing_token="fixture", _mq=mq)
def event(kind):
    PipelineEngine._report_step_trace_mq(engine, "setup", "init", kind, "ok")
    return mq.send_step_trace.call_args.kwargs["trace_event_id"]

first = event("COMPLETED")
assert event("COMPLETED") == first
assert event("STARTED") != first
# 同键的重传、其后再次进入同一位置：现行非 patrol 键相同。
receipts = [("A", first), ("A", first), ("B", event("COMPLETED"))]
assert len({trace for _, trace in receipts}) == 1
assert len(set(receipts)) == 2

# Job 201615 段内截取的两组相邻有效采样。这里用已核实的同段、同设备输入。
uptime_pairs = [(40528.88, 16.12), (74.12, 16.08)]
assert sum(after < before for before, after in uptime_pairs) == 2
# Job 201633 的段后 uptime 大于整个外层观察窗，故最近一次开机早于段起点。
assert 12174657.20 > 1485
assert abs((12174657.20 - 12173172.11) - 1485) < 1

def entered_rounds(setup, pipeline, device, rounds_with_device_progress):
    if not setup or len({setup, pipeline, device}) != 1:
        return None
    return len(set(rounds_with_device_progress)) or None

assert entered_rounds("A", "A", "A", range(1, 8)) == 7
assert entered_rounds("B", "B", "B", range(1, 5)) == 4
assert entered_rounds("B", "A", "A", range(1, 8)) is None
assert entered_rounds("A", "A", "B", range(1, 8)) is None
assert entered_rounds("A", "A", "A", []) is None
print("回放通过：事件重传、两个逻辑段、同会话 PASS / FAIL、错配与空证据")
```

## Revisit

U1 必须在正常入口验证分配后崩溃、setup 部分执行、恢复、更换租约及重传，区分预期段未启动和证据不足。遗失本地 checkpoint 后如何安全地认领已有段，是段身份协议的实现验收项。U2 需补 R30 的受控正反例与竞争重启来源。U3 需补会话一致但报告正文为旧内容、CSV 缺失及模块边界失败的反例。历史材料无法替代两族各一个新跑次的影子验收。
