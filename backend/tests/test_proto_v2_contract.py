"""V2 跨语言 Protobuf 契约单元测试（ADR-0073 / ADR-0075 D5 / ADR-0076）。

验证：
1. `contracts/proto/agent_v2.proto` 与生成产物 `backend/core/proto_v2/` 零漂移；
2. 六阶段编排、LaunchReceipt、分级 force 中止、4B 实时日志摘要、代表上传授信与
   Pull 原子自更新消息均可经顶层 Envelope 完整序列化/反序列化往返。
"""

from __future__ import annotations

from backend.core.proto_v2 import (
    SOURCE_PROTO_PACKAGE,
    SOURCE_PROTO_SHA256,
    agent_v2_pb2,
)
from tools.dev.gen_proto_v2 import check_drift


def test_proto_v2_contract_zero_drift():
    assert SOURCE_PROTO_PACKAGE == "stp.agent.v2"
    assert len(SOURCE_PROTO_SHA256) == 64
    issues = check_drift()
    assert issues == [], f"Protobuf contract drift detected: {issues}"


def test_six_stage_dispatch_and_launch_receipt_roundtrip():
    dispatch = agent_v2_pb2.StageDispatchCommand(
        command_id="cmd-dispatch-001",
        plan_run_id=1001,
        root_plan_run_id=1000,
        job_id=5001,
        host_id="host-lab-01",
        device_serial="SER12345678",
        execution_epoch=3,
        lease_fencing_token=42,
        specialty_key="monkey",
        effective_duration_seconds=259200,
        dispatched_at_unix_ms=1_796_860_800_000,
        steps=[
            agent_v2_pb2.StageStepSpec(
                step_id="s1-flash",
                stage=agent_v2_pb2.WORKFLOW_STAGE_FLASH,
                action_kind=agent_v2_pb2.ACTION_KIND_SCRIPT,
                action_name="flash_firmware",
                action_version="1.4.2",
                timeout_seconds=1800,
            ),
            agent_v2_pb2.StageStepSpec(
                step_id="s4a-monitor",
                stage=agent_v2_pb2.WORKFLOW_STAGE_LOOP_4A_MONITOR,
                action_kind=agent_v2_pb2.ACTION_KIND_BUILTIN,
                action_name="process_watchdog",
                interval_seconds=15,
            ),
            agent_v2_pb2.StageStepSpec(
                step_id="s4c-custom",
                stage=agent_v2_pb2.WORKFLOW_STAGE_LOOP_4C_CUSTOM,
                action_kind=agent_v2_pb2.ACTION_KIND_SCRIPT,
                action_name="custom_thermal_pull",
                action_version="1.0.0",
                interval_seconds=300,
                non_fatal=True,
            ),
            agent_v2_pb2.StageStepSpec(
                step_id="s5a-disarm",
                stage=agent_v2_pb2.WORKFLOW_STAGE_POST_5A_DISARM,
                action_kind=agent_v2_pb2.ACTION_KIND_BUILTIN,
                action_name="monkey_disarm",
                timeout_seconds=30,
            ),
        ],
    )
    env = agent_v2_pb2.Envelope(
        schema_version=2,
        trace_id="trace-dispatch-001",
        emitted_at_unix_ms=1_796_860_800_000,
        stage_dispatch=dispatch,
    )

    decoded = agent_v2_pb2.Envelope()
    decoded.ParseFromString(env.SerializeToString())
    assert decoded.WhichOneof("payload") == "stage_dispatch"
    assert decoded.stage_dispatch.execution_epoch == 3
    assert decoded.stage_dispatch.lease_fencing_token == 42
    assert len(decoded.stage_dispatch.steps) == 4
    assert decoded.stage_dispatch.steps[2].non_fatal is True

    receipt = agent_v2_pb2.LaunchReceipt(
        job_id=5001,
        device_serial="SER12345678",
        execution_epoch=3,
        lease_fencing_token=42,
        specialty_key="monkey",
        active_pid=24680,
        process_probe_evidence="com.android.commands.monkey",
        segment_id="seg-001",
        launched_at_unix_ms=1_796_860_900_000,
        verified=True,
    )
    env_receipt = agent_v2_pb2.Envelope(schema_version=2, launch_receipt=receipt)
    decoded_receipt = agent_v2_pb2.Envelope()
    decoded_receipt.ParseFromString(env_receipt.SerializeToString())
    assert decoded_receipt.launch_receipt.verified is True
    assert decoded_receipt.launch_receipt.active_pid == 24680


def test_tiered_force_abort_and_log_funnel_roundtrip():
    abort = agent_v2_pb2.AbortCommand(
        command_id="cmd-abort-001",
        plan_run_id=1001,
        job_id=5001,
        device_serial="SER12345678",
        execution_epoch=3,
        lease_fencing_token=42,
        force=True,
        disarm_timeout_seconds=30,
        skip_disarm=False,
        operator="qa-lead",
        reason="emergency_stop_with_bounded_disarm",
        issued_at_unix_ms=1_796_861_000_000,
    )
    env_abort = agent_v2_pb2.Envelope(schema_version=2, abort_command=abort)
    decoded_abort = agent_v2_pb2.Envelope()
    decoded_abort.ParseFromString(env_abort.SerializeToString())
    assert decoded_abort.abort_command.force is True
    assert decoded_abort.abort_command.disarm_timeout_seconds == 30
    assert decoded_abort.abort_command.skip_disarm is False

    summary = agent_v2_pb2.LogOccurrenceSummary(
        event_id="evt-001",
        plan_run_id=1001,
        root_plan_run_id=1000,
        job_id=5001,
        host_id="host-lab-01",
        device_serial="SER12345678",
        platform=agent_v2_pb2.DEVICE_PLATFORM_MTK,
        build_version="NX3_V2.1.0_20261210",
        occurrence_key="SER12345678::db.fatal.01.NE",
        issue_signature="NE:libhwui.so:RenderThread",
        risk_level=agent_v2_pb2.RISK_LEVEL_S,
        event_dir_name="db.fatal.01.NE",
        summary_excerpt="SIGSEGV in RenderThread",
        occurred_at_unix_ms=1_796_862_000_000,
        collector_health=agent_v2_pb2.COLLECTOR_HEALTH_OK,
    )
    env_log = agent_v2_pb2.Envelope(schema_version=2, log_occurrence_summary=summary)
    decoded_log = agent_v2_pb2.Envelope()
    decoded_log.ParseFromString(env_log.SerializeToString())
    assert decoded_log.log_occurrence_summary.build_version == "NX3_V2.1.0_20261210"
    assert decoded_log.log_occurrence_summary.risk_level == agent_v2_pb2.RISK_LEVEL_S


def test_agent_release_notice_and_upload_grant_roundtrip():
    grant = agent_v2_pb2.RepresentativeUploadGrant(
        grant_id="grant-001",
        occurrence_key="SER12345678::db.fatal.01.NE",
        issue_signature="NE:libhwui.so:RenderThread",
        host_id="host-lab-01",
        device_serial="SER12345678",
        bucket="stp-evidence",
        object_key="runs/1000/mtk/NX3_V2.1.0/db.fatal.01.NE.tar.zst",
        presigned_put_url="http://storage.internal:9000/stp-evidence/runs/1000?sig=demo",
        expires_at_unix_ms=1_796_863_000_000,
        max_bytes=536_870_912,
    )
    release = agent_v2_pb2.AgentReleaseNotice(
        release_id="rel-2.0.0",
        target_version="2.0.0",
        component="stp-agent",
        presigned_download_url="http://storage.internal:9000/stp-tools/stp-agent-2.0.0?sig=demo",
        sha256="a" * 64,
        health_window_seconds=30,
        published_at_unix_ms=1_796_864_000_000,
    )
    for field_name, msg in (
        ("representative_upload_grant", grant),
        ("agent_release_notice", release),
    ):
        env = agent_v2_pb2.Envelope(schema_version=2, **{field_name: msg})
        decoded = agent_v2_pb2.Envelope()
        decoded.ParseFromString(env.SerializeToString())
        assert decoded.WhichOneof("payload") == field_name
