# B14-U0 专项执行证据回放记录

Status: implemented
Class: architecture

## Decision

[ADR-0068 v0.2](../../adr/ADR-0068-specialty-segment-evidence.md) 供 #4263 裁决。首轮返修对应复核评论的三项需修改。保留历史样本摘要，补充现行调用与候选语义的对照，并登记尚缺的逐 Job 证据。[#4263 当前方案](https://github.com/DUElost/stability-test-platform/issues/4263) · [#4275 首轮复核](https://github.com/DUElost/stability-test-platform/pull/4275#issuecomment-7307757895)

## Alternatives

旧事件键以租约代次区分事件，DDR 会话 UUID 只属于 DDR 专项，时间和文件名只辅助定位。候选方案分别使用冻结段身份、稳定事件键、租约准入和专项动作单元去重。真实多段使用不同静态槽位，同一槽位恢复重入保留原段。首轮将静态槽位措辞列为**非阻塞**，此处保持原分类。

## Verification

### 基线核对

首轮复核 Head 为 `3e0fc2d0dae316da3da40147039c1bb54c2d60ee`，PR base 为 `86e42c55d7ad4dbadeb01e6eb739f18accc41829`，复核时 main 为 `48d6712ca2f53c5dcdd8e377e970f5b60e6a30e3`。返修在原 HEAD 上进行，提交前比对的 main 为 `7b0c3f8dd3eb74c657a8ea58c32eac16b7c9eda2`。

- PR base 到首轮 main 的 PipelineEngine 变化涉及 B13 网络会话和操作排队轮询。派发端新增刷机原子保护。核对过段相关 trace 事件键、成功巡检抑制、checkpoint 跳过 init 及 `step_key → step_id`。
- 首轮 main 到返修核对点的 B12 U8 修改了 PlanRun 设备行 finishing 视图、巡检与 teardown 证据优先级及相应 CI 守卫。这里的 finishing 是执行链阶段提示，仍无段归属或动作量。同期 USB devpath/心跳变更不提供专项动作进展。另有前端依赖锁文件变化。
- 两族脚本、LocalDB、巡检心跳上传器、StepTraceUploader、Reconciler、租约接收与恢复、用例摄入、PlanRun 保留清理的相关路径在 PR base 至核对点无变化。

### 本轮实测与预期

开关机文本反例对 STP 只给 `cycle 1/10 start`，对 R30 只给 `The 1 time implement result-PASS`，都缺同段 boot 代次。预期两份解析都可得到轮号 1，动作量仍未知。实际两个 APK 解析器均得到 `cycles_done=1, final_status=None`，条目分别保留计划轮数与 APK 结果。ADB 路径另有设备内核 boot 代次对照，代码核查确认这一来源。真机归属校准留待 Owner 裁决后的验收。

D1 输入依次是 Job 17 的槽位 A 确认一次动作、A 同内容重复、槽位 B 确认另一次动作、同槽位 A 在 token 轮换后回放同一次持久观测。最后一步单独检验键的稳定性，Reconciler 直调不经过 HTTP 租约准入。每格为（保留事件数，有动作证据的投影段数，动作量）。

| 输入与事件键 | 预期 | 纯模拟 | 实际 LocalDB | 实际 Reconciler 直接收四条 / 接 LocalDB 输出 |
|---|---|---|---|---|
| A、B 不同步骤键 · 现行键 | (3, 2, 2) | (3, 2, 2) | (3, 2, 2) | (3, 2, 2) / (3, 2, 2) |
| A、B 不同步骤键 · 候选键 | (2, 2, 2) | (2, 2, 2) | (2, 2, 2) | (2, 2, 2) / (2, 2, 2) |
| 强制两个段共用静态步键 · 现行键 | (2, 1, 1) | (2, 1, 1) | (2, 1, 1) | (2, 1, 1) / (2, 1, 1) |
| 强制两个段共用静态步键 · 候选键 | (2, 2, 2) | (2, 2, 2) | (2, 2, 2) | (2, 2, 2) / (2, 2, 2) |

两套键使用同一份夹具补入的段标签和动作单元。现行键由 `PipelineEngine._report_step_trace_mq` 产生，候选键与动作投影均由回放实现。实测调用 `LocalDB.save_step_trace` 和 `reconcile_step_traces`，分别执行 SQLite 唯一键和临时 PostgreSQL 的 `uq_step_trace_event_id`。每组服务端再次投递均插入 0 行。现行键在真实槽位上保留两个段，但同一观测随 token 改键，多保留一条事件。夹具按动作标识折叠后仍为 2，若直接按事件累计则为 3。强制共用静态步键是首轮碰撞的压力反例，超出现行 Plan 唯一性约束；同静态槽位重入属于同一段。

D4 向实际 `StepTraceUploader._upload_once` 返回模拟 HTTP 409。预期缓存停止重传且无上传计数，实测 `pending=0, uploaded=0`。该回放检验 Agent 行为；接收端真实 409、已接收事实与新观测的联合投影留待 U1。

DDR 输入是当前会话 A、无 `EXPORT:` 的报告文本、设备仅有一份旧会话 PASS CSV。预期现行 `ls -1t` 会选旧文件，候选判据拒绝其归属。实际执行 `aging_ddr_finish._run`，用假 ADB 走采集、拉取与本地归档，`remote_csv` 和 `csv_uri` 均指向选中旧件及其副本，改名后内容仍为旧 PASS。排除该 CSV 后，可采信与 setup 会话逐一核对的两份 DataStore、同会话的设备子项进展和另经归属校验的报告记录。夹具提供已核验的 1–4 轮进展时计 4；只有两份会话和当前轮指针、没有进展证据时为 `null`。如果只有未校验的报告和文件名，执行量和业务结论均保留未知。

### 历史摘要与 Run 1767 缺口

| 历史样本 | 首轮取得的脱敏摘要 | 本轮使用范围 |
|---|---|---|
| 开关机 Job 201615 | setup 08:22:02 UTC，finish 08:31:51 UTC，段内两组 uptime 回落 40528.88 → 16.12 秒、74.12 → 16.08 秒；finish 2/2、重启失败 0、PASS。 | 复算两次回落。在历史同设备、同段及受控重启条件下，至少 2 次。 |
| 开关机 Job 201633 | 段前后 uptime 为 12173172.11 / 12174657.20 秒；约 1485 秒观察窗，206 个有效采样推导的开机时刻极差约 0.3 秒。Pending ServiceRecord 的 app=null，finish 0/0、INCOMPLETE。 | 复算 uptime 差。在历史连续覆盖成立时证实零次。仅有 finish 或服务状态时为未知。 |
| DDR Job 211182 | setup UUID 与两份会话一致。7 条 MODULE_PASS_START，6 条 MODULE_PASS_PASS，末尾 TEST_END PASS，28 条 ITEM_PASS。 | 已绑定进展表示进入 7 轮；只数 MODULE_PASS_PASS 会少算末轮。 |
| DDR Job 211183 | setup 与两份会话匹配。4 条 MODULE_PASS_START、3 条 MODULE_PASS_PASS，第 4 轮已有子项，随后 DDR:DONE_FAIL，计划 7。 | 已绑定进展表示进入 4 轮，业务 FAIL。人为换入 211182 的明细与本例 setup 不匹配，模拟判为未知。 |

历史查询口径为 Run 1767 **96 个完成 `aging_ddr_setup` 的 Job**。其中 28 个有 `COMPLETED aging_ddr_finish`，包含 27 个同会话 PASS（7/7）和 1 个同会话 FAIL（4/7）。本轮复算 96 − 28 = 68。这里的 68 表示缺 COMPLETED finish 的 Job 数。

| 缺 COMPLETED finish 的归因 | 当前可确认数量 | 所缺的逐 Job 证据 |
|---|---:|---|
| finish 已进入，脚本收取失败、超时或被中断 | 0 经逐 Job 确认 | 缺 68 个 Job 与 finish STARTED / FAILED / SKIPPED、退出码、步骤 stderr 或控制面拒收记录的关联。 |
| 没走到 finish 或由 teardown 条件跳过 | 0 经逐 Job 确认 | 缺按 Job 对账的冻结 teardown 配置、进入 teardown 的时间、阶段转移、取消/阻断原因和对应步骤序列。 |
| finish 已产生但传输/接收缺失 | 0 经逐 Job 确认 | 缺 Agent finish 日志或 outbox 对应事件、发送结果、租约代次及服务端接收记录。 |
| 原因未知 | **68** | 上述归因尚无可与这 68 个 Job 逐个交叉的证据。0 经确认表示证据缺口，实际各类数量未知。 |

11 月 30 日针对 Run 1767 的详情、`/jobs` 与 `/timeline` 历史终态摘要为 27 COMPLETED、31 FAILED（29 `init_return_check:not_executed`、2 `failed`）、38 ABORTED（24 `lifecycle ended: abort`、14 `job_not_running`）。这是全 Run 的 Job 终态分类，缺与这 68 个 Job 及其 finish 事件的逐条交叉。巡检期间曾见 10 台 `root_denied`，也缺同一段的 finish 对账。成功 patrol trace 被抑制只解释巡检进展不可见，不能据此推断 finish 缺失原因。

原始开关机归档位于 `b6-20261025/l1/expanded-sample-20261026`。原抽取方法为从 `final-traces.json` 取段窗口，按 device_id 关联 `monitors/device-*.jsonl`，再与 `baselines.json`、`device-postchecks.json`、`final-business-metrics.json` 对账。原 DDR 方法通过 `job_instance.id = step_trace.job_id` 限定 Run 1767，以 setup UUID 对两份明细会话和模块记录。**本轮未复现**原件抽取、Run 1767 原库查询及逐 Job 归因。本轮只读取脱敏摘要并复算。原规模与设备问题另见 [#3801](https://github.com/DUElost/stability-test-platform/issues/3801) · [#3722](https://github.com/DUElost/stability-test-platform/issues/3722)。

### 重跑方式

在仓库根目录运行以下 Bash 块。需要已配置的项目 Python、`pg_config` 和 PostgreSQL 服务端工具。回放使用全新临时集群、私有 Unix socket、无 TCP 监听，退出时停止集群并清理目录。若临时盘空间不足，可将 `TMPDIR` 指向有足够空间且路径较短的临时目录。命令通过项目入口执行下方 Python 夹具。两块可以一起复制，将 Python 块内容放到 Bash 的 heredoc 中。

```bash
set -euo pipefail
pgbin="$(pg_config --bindir)"
fixture="$(mktemp -d)"
port=55475
trap '"$pgbin/pg_ctl" -D "$fixture/db" -m fast -w stop >/dev/null 2>&1 || true; rm -r "$fixture"' EXIT
"$pgbin/initdb" -D "$fixture/db" -A trust --no-locale >/dev/null
"$pgbin/pg_ctl" -D "$fixture/db" -l "$fixture/postgres.log" -o "-h '' -k $fixture -p $port" -w start >/dev/null
env -i PATH="$PATH" \
  DATABASE_URL="postgresql+psycopg:///postgres?host=$fixture&port=$port" \
  B14_REPLAY_SOCKET="$fixture" B14_REPLAY_PORT="$port" \
  ./scripts/project_python.sh - <<'PY'
# 将下方 Python 块的内容放在这里
PY
```

```python
import asyncio
import hashlib
import importlib
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests
from sqlalchemy import delete, select, text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.agent.pipeline_engine import PipelineEngine
from backend.agent.registry.local_db import LocalDB
from backend.agent.step_trace_uploader import StepTraceUploader
from backend.models.job import StepTrace
from backend.services.reconciler import reconcile_step_traces


def make_receipts(case):
    # real 的 A 与 B 是同 Job 两个不同 step_key 的真实槽位。
    # forced_collision 刻意使两段共用静态键，超出现行 Plan 约束。
    # 最后一行复用持久观测，刻意交换 token 以检验键独立性。
    first_step, second_step = ("check_a", "check_b") if case == "real" else ("setup_a", "setup_a")
    inputs = [
        ("A", first_step, 1, "17:1"),
        ("A", first_step, 1, "17:1"),
        ("B", second_step, 2, "17:1"),
        ("A", first_step, 1, "17:2"),
    ]
    stage = "patrol" if case == "real" else "init"
    mq = Mock(connected=True)
    receipts = []
    for segment, step, action, token in inputs:
        # 模拟已选中的动作证据事件，真实普通成功巡检默认不进入此调用。
        engine = SimpleNamespace(
            _run_id=17, _fencing_token=token, _mq=mq, _patrol_cycle_index=1,
        )
        fixture = {"segment_id": segment, "action": f"boot-{action}", "observation_seq": 1}
        PipelineEngine._report_step_trace_mq(
            engine, step, stage, "COMPLETED", "COMPLETED", metadata=fixture,
        )
        receipts.append(mq.send_step_trace.call_args.kwargs)
    return receipts


def with_candidate_id(receipt):
    identity = [
        receipt["job_id"], receipt["metadata"]["segment_id"], receipt["stage"],
        receipt["step_id"], receipt["event_type"], receipt["metadata"]["observation_seq"],
    ]
    encoded = json.dumps(identity, separators=(",", ":")).encode()
    return {**receipt, "trace_event_id": hashlib.sha256(encoded).hexdigest()}


def project(metadata):
    # 模拟投影。两套键使用同一段标签与动作标识作比较，不声称旧协议已存这些字段。
    actions = {(entry["segment_id"], entry["action"]) for entry in metadata}
    segments = {segment for segment, _ in actions}
    return len(metadata), len(segments), len(actions)


def replay_local(receipts, path):
    db = LocalDB()
    db.initialize(str(path))
    try:
        for receipt in receipts:
            db.save_step_trace(**receipt)
        rows = db.get_unacked_traces()
        return project([json.loads(row["metadata"]) for row in rows]), [
            {key: row[key] for key in receipts[0] if key != "metadata"}
            | {"metadata": json.loads(row["metadata"]), "original_ts": row["original_ts"]}
            for row in rows
        ]
    finally:
        db.close()


async def replay_server(db, receipts):
    await db.execute(delete(StepTrace))
    await db.commit()
    first = await reconcile_step_traces("fixture", receipts, db)
    again = await reconcile_step_traces("fixture", receipts, db)
    metadata = list(await db.scalars(select(StepTrace.step_metadata)))
    assert first == {"inserted": len(metadata), "transitioned_jobs": []}
    assert again == {"inserted": 0, "transitioned_jobs": []}
    return project(metadata)


async def replay_d1(root):
    socket = os.environ["B14_REPLAY_SOCKET"]
    port = int(os.environ["B14_REPLAY_PORT"])
    assert Path(socket, f".s.PGSQL.{port}").is_socket()
    engine = create_async_engine(URL.create(
        "postgresql+asyncpg", database="postgres",
        query={"host": socket, "port": str(port)},
    ))
    expected = {
        ("real", "legacy"): (3, 2, 2),
        ("real", "candidate"): (2, 2, 2),
        ("forced_collision", "legacy"): (2, 1, 1),
        ("forced_collision", "candidate"): (2, 2, 2),
    }
    try:
        async with engine.begin() as conn:
            # 临时集群内的最小外键前置，StepTrace 使用仓库模型的真实 DDL。
            await conn.execute(text("CREATE TABLE job_instance (id integer PRIMARY KEY)"))
            await conn.execute(text("INSERT INTO job_instance VALUES (17)"))
            await conn.run_sync(StepTrace.__table__.create)
        async with async_sessionmaker(engine)() as db:
            for case in ("real", "forced_collision"):
                legacy = make_receipts(case)
                for version, receipts in (
                    ("legacy", legacy), ("candidate", list(map(with_candidate_id, legacy))),
                ):
                    unique = {r["trace_event_id"] for r in receipts}
                    assert receipts[0]["trace_event_id"] == receipts[1]["trace_event_id"]
                    assert (receipts[0]["trace_event_id"] == receipts[3]["trace_event_id"]) == (
                        version == "candidate"
                    )
                    simulation = project([
                        next(r["metadata"] for r in receipts if r["trace_event_id"] == key)
                        for key in unique
                    ])
                    local, rows = replay_local(receipts, root / f"{case}-{version}.sqlite")
                    direct = await replay_server(db, receipts)
                    chained = await replay_server(db, rows)
                    assert simulation == local == direct == chained == expected[case, version]
                    print(f"D1 {case} {version}: sim={simulation} local={local} "
                          f"server_direct={direct} server_after_local={chained}")
    finally:
        await engine.dispose()


def replay_rejected_upload(root):
    db = LocalDB()
    db.initialize(str(root / "rejected.sqlite"))
    try:
        db.save_step_trace(**make_receipts("real")[0])
        uploader = StepTraceUploader("http://fixture.invalid", db)
        response = requests.Response()
        response.status_code = 409
        with patch("backend.agent.step_trace_uploader.requests.post", return_value=response):
            assert uploader._upload_once() == 1
        assert db.get_unacked_traces() == []
        assert uploader.uploaded_total == 0
        print("D4 simulated_http=409 pending=0 uploaded=0")
    finally:
        db.close()


def entered_rounds(setup, pipeline, device, verified_device_progress):
    if not setup or len({setup, pipeline, device}) != 1:
        return None
    return len(set(verified_device_progress)) or None


def replay_ddr(root):
    script_dir = Path("backend/agent/scripts/aging_ddr_finish").resolve()
    sys.path.insert(0, str(script_dir))
    try:
        finish = importlib.import_module("aging_ddr_finish")
    finally:
        sys.path.pop(0)

    old_csv = "/fixture/ddr_report_old_session.csv"
    device_files = {
        "aging_pipeline_session.preferences_pb": {"session_id": "A", "status": "FAIL"},
        "ddr_test_session.preferences_pb": {
            "session_id": "A", "current_module_pass": 4, "module_pass_count": 7,
        },
        "ddr_test_report.preferences_pb": {"records": "ITEM_FAIL,round=4", "result": "FAIL"},
        "ddr_test_params.preferences_pb": {"module_pass_count": 7},
    }
    # 当前设备会话无 EXPORT，假 ADB 的 ls 输出仅有旧文件。
    def adb(*args, **kwargs):
        if args[0] == "shell" and args[1].startswith("ls -1t"):
            return 0, old_csv + "\n", ""
        if args[0] == "pull":
            assert args[1] == old_csv
            Path(args[2]).write_text("session,result\nold,PASS\n")
            return 0, "", ""
        assert args[0] == "shell" and args[1].startswith("cat /cache/ddr_test_flag")
        return 0, "", ""

    with (
        patch.object(finish, "adb", side_effect=adb) as adb_mock,
        patch.object(finish, "ensure_adb_root", return_value=True),
        patch.object(finish, "read_datastore_file", side_effect=lambda name, **_: ("ok", device_files[name])),
        patch.object(finish, "_wait_device_online", return_value=True),
        patch.object(finish, "_mk_result_tmpdir", return_value=root),
        patch.object(finish, "device_serial", return_value="fixture_device"),
        patch.object(finish, "results_dir", return_value=root / "results"),
        patch.object(finish, "progress_stamp"),
    ):
        output = finish._run({"project": "fixture"})
    detail = json.loads(Path(output["detail_uri"]).read_text())
    assert any(call.args[1].startswith("ls -1t") for call in adb_mock.call_args_list)
    assert detail["remote_csv"] == old_csv
    assert Path(output["csv_uri"]).read_text() == "session,result\nold,PASS\n"
    assert "EXPORT:" not in detail["report_records"]
    assert detail["pipeline_session"]["session_id"] == detail["ddr_session"]["session_id"] == "A"
    # 轮次来自单独的、已与 A 会话绑定的子项进展夹具。
    assert entered_rounds("A", "A", "A", [1, 2, 3, 4]) == 4
    assert entered_rounds("A", "A", "A", []) is None
    assert entered_rounds("B", "A", "A", [1, 2, 3, 4]) is None
    assert entered_rounds("A", "A", "B", [1, 2, 3, 4]) is None
    assert entered_rounds("A", "A", "A", range(1, 8)) == 7
    print("DDR stale_csv_archived=True attributable=False observed_rounds=4 without_progress=None")


def replay_powercycle_text():
    path = Path("backend/agent/scripts/powercycle_finish/_lib.py")
    spec = importlib.util.spec_from_file_location("b14_powercycle_finish_lib", path)
    library = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(library)
    stp = library.parse_powercycle_result(b"cycle 1/10 start")
    r30 = library.parse_r30_powercycle_result(b"The 1 time implement result-PASS")
    for parsed in (stp, r30):
        assert parsed["cycles_done"] == 1
        assert parsed["final_status"] is None
        assert "boot_id" not in parsed["entries"][0]
    assert stp["entries"] == [{"kind": "cycle", "cycle": 1, "total": 10}]
    assert r30["entries"] == [{"kind": "cycle", "cycle": 1, "result": "PASS"}]
    print("powercycle STP cycles_done=1 R30 cycles_done=1 without_boot_evidence")


def replay_historical_arithmetic():
    assert sum(after < before for before, after in [(40528.88, 16.12), (74.12, 16.08)]) == 2
    assert 12174657.20 > 1485
    assert abs(12174657.20 - 12173172.11 - 1485) < 1
    assert 96 - (27 + 1) == 68


with TemporaryDirectory(prefix="b14-u0-fixture-") as directory:
    root = Path(directory)
    asyncio.run(replay_d1(root))
    replay_rejected_upload(root)
    replay_ddr(root)
    replay_powercycle_text()
    replay_historical_arithmetic()

print("B14_R1_REPLAY_OK")
```

## Revisit

U1 须沿正常入口验证首次动作前持久化、init 中途崩溃、跨 token 恢复、丢持久记录、同键异内容、旧 token 迟到及新事件被接纳。当前回放未复现真实设备恢复、巡检证据投影和保留删除。U2 须验证 R30 计数与真实重启、竞争重启和未就绪场景。ADB 范围待 Owner 裁决。U3 须验证会话一致但报告正文陈旧、缺 CSV 和模块边界失败。U4 须验证新跑次详情与导出对账，尤其是分页和保留边界。两族真机影子验收均未复现。
