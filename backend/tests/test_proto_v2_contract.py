"""V2 跨语言 Protobuf 契约单元测试与 R1 变异回归测试（ADR-0073 / ADR-0074 / ADR-0075 / ADR-0076）。

验证：
1. `contracts/proto/agent_v2.proto` 与 `backend/core/proto_v2/` 在有/无编译器下均字段级零漂移；
2. 缺失父包 `google` 的裸 Python 环境不抛 `ModuleNotFoundError`（R1 Finding #1）；
3. 无编译器 + 伪造 `_manifest.py` 摘要场景下，字段类型/字段号/枚举值/`.pyi` 类型变异全部拦截（R1 Finding #2）；
4. 作业终态 `JobCompletionReport`/`JobCompletionAck`、恢复握手 `JobResumeRequest`/`Response`、
   ADR-0061 6 值逐专项 `FamilyDisarmResult` 与 `device_return.py` 1:1 对齐（R1 Finding #3）；
5. `ADR-0073` 覆盖 `device_return.py::OBLIGATION_FAMILIES` 全集含 `mtbf`（R1 Finding #4）；
6. 全部有状态作业与采集/日志/上传消息均强制携带 `execution_epoch` 与 `lease_fencing_token`（R1 Finding #5）。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

from backend.agent.contracts.device_return import DISARM_RESULTS, OBLIGATION_FAMILIES
from backend.core.proto_v2 import (
    GO_PB_SHA256,
    PB2_SHA256,
    PYI_SHA256,
    SOURCE_PROTO_PACKAGE,
    SOURCE_PROTO_SHA256,
    agent_v2_pb2,
)
from tools.dev.gen_proto_v2 import (
    GO_PB_FILE,
    PB2_FILE,
    PROTO_FILE,
    PYI_FILE,
    REPO_ROOT,
    _has_protobuf_v5_runtime,
    _render_init,
    _render_manifest,
    check_drift,
    sha256_bytes,
)


def test_proto_v2_contract_zero_drift_with_and_without_compiler():
    assert SOURCE_PROTO_PACKAGE == "stp.agent.v2"
    assert len(SOURCE_PROTO_SHA256) == 64
    assert len(PB2_SHA256) == 64
    assert len(PYI_SHA256) == 64
    assert len(GO_PB_SHA256) == 64
    assert GO_PB_FILE.is_file()
    assert check_drift(allow_compiler=False) == []
    assert check_drift(allow_compiler=True) == []


def test_missing_google_parent_package_does_not_crash(monkeypatch):
    """R1 #1: 裸 Python 环境缺父包 google 时，find_spec 不得抛 ModuleNotFoundError。"""

    def _boom(name: str):
        if name == "google":
            return None
        raise ModuleNotFoundError(f"No module named {name!r}")

    monkeypatch.setattr(importlib.util, "find_spec", _boom)
    assert _has_protobuf_v5_runtime() is False

    def _raise_directly(name: str):
        raise ModuleNotFoundError(f"No module named {name!r}")

    monkeypatch.setattr(importlib.util, "find_spec", _raise_directly)
    assert _has_protobuf_v5_runtime() is False


def test_field_level_mutations_caught_without_compiler_even_with_forged_manifest(tmp_path: Path):
    """R1 #2 & Slice 2 Go parity: 即使无 protoc/go 且摘要被人工伪造，Python/Go 字段类型/字段号/枚举值篡改必须全部拦截。"""
    orig_proto = PROTO_FILE.read_text(encoding="utf-8")
    pb2_bytes = PB2_FILE.read_bytes()
    pyi_bytes = PYI_FILE.read_bytes()
    go_bytes = GO_PB_FILE.read_bytes()

    def _run_case(proto_text: str, pyi_text: str, go_text: str | None = None) -> list[str]:
        pfile = tmp_path / "agent_v2.proto"
        out = tmp_path / "out"
        out.mkdir(exist_ok=True)
        go_out = tmp_path / "agent_v2.pb.go"
        pfile.write_text(proto_text, encoding="utf-8")
        (out / "agent_v2_pb2.py").write_bytes(pb2_bytes)
        pyi_raw = pyi_text.encode("utf-8")
        (out / "agent_v2_pb2.pyi").write_bytes(pyi_raw)
        go_raw = go_bytes if go_text is None else go_text.encode("utf-8")
        go_out.write_bytes(go_raw)
        (out / "_manifest.py").write_text(
            _render_manifest(
                sha256_bytes(proto_text.encode("utf-8")),
                sha256_bytes(pb2_bytes),
                sha256_bytes(pyi_raw),
                "stp.agent.v2",
                go_pb_sha=sha256_bytes(go_raw),
            ),
            encoding="utf-8",
        )
        return check_drift(
            pfile, out, go_pb_path=go_out, verify_descriptors=False, allow_compiler=False
        )

    # 1) 字段 Wire 类型变异：uint32 -> string（Python pb2/pyi 与 Go pb.go 三端同时拦截）
    errs_type = _run_case(
        orig_proto.replace(
            "uint32 effective_duration_seconds = 10;",
            "string effective_duration_seconds = 10;",
        ),
        pyi_bytes.decode("utf-8"),
    )
    assert any("agent_v2_pb2.py" in e and "effective_duration_seconds" in e for e in errs_type)
    assert any("agent_v2_pb2.pyi" in e and "effective_duration_seconds" in e for e in errs_type)
    assert any("agent_v2.pb.go" in e and "effective_duration_seconds" in e for e in errs_type)

    # 2) 字段号变异：10 -> 99
    errs_num = _run_case(
        orig_proto.replace(
            "uint32 effective_duration_seconds = 10;",
            "uint32 effective_duration_seconds = 99;",
        ),
        pyi_bytes.decode("utf-8"),
    )
    assert any("agent_v2_pb2.py" in e and "effective_duration_seconds" in e for e in errs_num)
    assert any("agent_v2.pb.go" in e and "effective_duration_seconds" in e for e in errs_num)

    # 3) 仅篡改 .pyi 字段注解：int -> str
    errs_pyi = _run_case(
        orig_proto,
        pyi_bytes.decode("utf-8").replace(
            "effective_duration_seconds: int",
            "effective_duration_seconds: str",
            1,
        ),
    )
    assert any("agent_v2_pb2.pyi" in e and "effective_duration_seconds" in e for e in errs_pyi)

    # 4) 仅篡改 agent_v2.pb.go struct 字段类型（保留 rawDesc 不动且伪造摘要）
    errs_go_struct = _run_case(
        orig_proto,
        pyi_bytes.decode("utf-8"),
        go_text=go_bytes.decode("utf-8").replace(
            "EffectiveDurationSeconds uint32",
            "EffectiveDurationSeconds string",
            1,
        ),
    )
    assert any("agent_v2.pb.go" in e and "effective_duration_seconds" in e for e in errs_go_struct)

    # 4b) N2: 仅篡改 agent_v2.pb.go protobuf tag 首段 wire 编码名（varint -> fixed32）也必须被拦下
    errs_go_wire = _run_case(
        orig_proto,
        pyi_bytes.decode("utf-8"),
        go_text=go_bytes.decode("utf-8").replace(
            'protobuf:"varint,10,opt,name=effective_duration_seconds',
            'protobuf:"fixed32,10,opt,name=effective_duration_seconds',
            1,
        ),
    )
    assert any("agent_v2.pb.go" in e and "effective_duration_seconds" in e for e in errs_go_wire)

    # 5) 枚举编号变异：DISARM_RESULT_READBACK_FAILED 4 -> 40
    errs_enum = _run_case(
        orig_proto.replace(
            "DISARM_RESULT_READBACK_FAILED = 4;",
            "DISARM_RESULT_READBACK_FAILED = 40;",
        ),
        pyi_bytes.decode("utf-8"),
    )
    assert any("agent_v2_pb2.py" in e and "DisarmResultStatus" in e for e in errs_enum)
    assert any("agent_v2.pb.go" in e and "DisarmResultStatus" in e for e in errs_enum)

    # N2: 无 Go 绑定模式渲染 __init__.py 不得导入缺失的 GO_PB_SHA256
    assert "GO_PB_SHA256" not in _render_init(include_go_sha=False)
    assert "GO_PB_SHA256" in _render_init(include_go_sha=True)


def test_disarm_enum_and_adr0073_align_with_device_return_contract():
    """R1 #3 & #4: 6 值解除枚举与 OBLIGATION_FAMILIES（含 mtbf）与现行共享契约 1:1 对齐。"""
    enum_names = set(agent_v2_pb2.DisarmResultStatus.DESCRIPTOR.values_by_name.keys())
    for machine_val in DISARM_RESULTS:
        expected_enum = f"DISARM_RESULT_{machine_val.upper()}"
        assert expected_enum in enum_names, f"agent_v2.proto 缺少 ADR-0061 解除结果：{expected_enum}"

    adr73 = (
        REPO_ROOT / "docs" / "adr" / "ADR-0073-v2-six-stage-workflow-and-execution-model.md"
    ).read_text(encoding="utf-8")
    for family in OBLIGATION_FAMILIES:
        assert f"`{family}`" in adr73, f"ADR-0073 遗漏义务族 `{family}`"


def test_all_stateful_job_and_log_messages_carry_epoch_and_fencing_token():
    """R1 #5: 全部有状态作业/采集/日志/上传消息均强制携带 execution_epoch 与 lease_fencing_token。"""
    stateful_messages = (
        "StageDispatchCommand",
        "LaunchReceipt",
        "StageProgressEvent",
        "AbortCommand",
        "JobCompletionReport",
        "JobCompletionAck",
        "CollectorHealthReport",
        "LogOccurrenceSummary",
        "RepresentativeUploadGrant",
        "RepresentativeUploadReceipt",
    )
    for msg_name in stateful_messages:
        desc = agent_v2_pb2.DESCRIPTOR.message_types_by_name[msg_name]
        fields = desc.fields_by_name
        assert "execution_epoch" in fields, f"{msg_name} 缺少 execution_epoch"
        assert "lease_fencing_token" in fields, f"{msg_name} 缺少 lease_fencing_token"


def test_terminal_completion_ack_resume_and_collector_epoch_roundtrip():
    """R1 #3 & #5: 终态上报、逐专项解除、ACK、UNKNOWN 恢复握手与带代次采集健康完整往返。"""
    completion = agent_v2_pb2.JobCompletionReport(
        completion_id="comp-5001-e3",
        plan_run_id=1001,
        root_plan_run_id=1000,
        job_id=5001,
        host_id="host-lab-01",
        device_serial="SER12345678",
        execution_epoch=3,
        lease_fencing_token=42,
        terminal_status=agent_v2_pb2.JOB_TERMINAL_ABORTED,
        termination_reason="abort",
        terminal_payload_digest="b" * 64,
        teardown_status="disarm_partial",
        disarm_results=[
            agent_v2_pb2.FamilyDisarmResult(
                obligation_family="mtbf",
                result=agent_v2_pb2.DISARM_RESULT_CONFIRMED,
                probe_evidence="osm_stopped=true",
                disarm_action_name="mtbf_finish",
                disarm_action_version="1.2.0",
                verified_at_unix_ms=1_796_862_500_000,
            ),
            agent_v2_pb2.FamilyDisarmResult(
                obligation_family="monkey",
                result=agent_v2_pb2.DISARM_RESULT_READBACK_FAILED,
                probe_evidence="pid_still_alive=24680",
                disarm_action_name="monkey_teardown",
                disarm_action_version="1.1.0",
                verified_at_unix_ms=1_796_862_501_000,
            ),
        ],
        log_stream_final_seq=17,
        log_occurrence_count=17,
        log_stream_complete=True,
        has_launch_receipt=True,
        completed_at_unix_ms=1_796_862_502_000,
    )
    ack = agent_v2_pb2.JobCompletionAck(
        completion_id="comp-5001-e3",
        job_id=5001,
        execution_epoch=3,
        lease_fencing_token=42,
        ack_status=agent_v2_pb2.TERMINAL_ACK_ACCEPTED,
        lease_disposition="converted_to_maintenance_debt",
        opened_debt_families=["monkey"],
        acked_at_unix_ms=1_796_862_503_000,
    )
    resume_req = agent_v2_pb2.JobResumeRequest(
        request_id="res-5001-1",
        job_id=5001,
        host_id="host-lab-01",
        device_serial="SER12345678",
        current_execution_epoch=3,
        lease_fencing_token=42,
        resume_attempt=1,
        requested_at_unix_ms=1_796_862_100_000,
    )
    resume_resp = agent_v2_pb2.JobResumeResponse(
        request_id="res-5001-1",
        job_id=5001,
        granted=True,
        granted_execution_epoch=4,
        lease_fencing_token=42,
        responded_at_unix_ms=1_796_862_101_000,
    )
    health = agent_v2_pb2.CollectorHealthReport(
        job_id=5001,
        host_id="host-lab-01",
        device_serial="SER12345678",
        platform=agent_v2_pb2.DEVICE_PLATFORM_MTK,
        status=agent_v2_pb2.COLLECTOR_HEALTH_OK,
        baseline_frozen_at_unix_ms=1_796_860_850_000,
        last_poll_ok_unix_ms=1_796_862_000_000,
        execution_epoch=3,
        lease_fencing_token=42,
        stream_seq=12,
    )

    for field_name, msg in (
        ("job_completion_report", completion),
        ("job_completion_ack", ack),
        ("job_resume_request", resume_req),
        ("job_resume_response", resume_resp),
        ("collector_health", health),
    ):
        env = agent_v2_pb2.Envelope(schema_version=2, **{field_name: msg})
        decoded = agent_v2_pb2.Envelope()
        decoded.ParseFromString(env.SerializeToString())
        assert decoded.WhichOneof("payload") == field_name

    decoded_comp = agent_v2_pb2.Envelope()
    decoded_comp.ParseFromString(
        agent_v2_pb2.Envelope(schema_version=2, job_completion_report=completion).SerializeToString()
    )
    assert len(decoded_comp.job_completion_report.disarm_results) == 2
    assert decoded_comp.job_completion_report.disarm_results[1].result == (
        agent_v2_pb2.DISARM_RESULT_READBACK_FAILED
    )
    assert decoded_comp.job_completion_report.log_stream_final_seq == 17
    assert decoded_comp.job_completion_report.log_stream_complete is True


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
                step_id="s4c-custom",
                stage=agent_v2_pb2.WORKFLOW_STAGE_LOOP_4C_CUSTOM,
                action_kind=agent_v2_pb2.ACTION_KIND_SCRIPT,
                action_name="custom_thermal_pull",
                action_version="1.0.0",
                interval_seconds=300,
                non_fatal=True,
            ),
        ],
    )
    env = agent_v2_pb2.Envelope(schema_version=2, stage_dispatch=dispatch)
    decoded = agent_v2_pb2.Envelope()
    decoded.ParseFromString(env.SerializeToString())
    assert decoded.stage_dispatch.execution_epoch == 3
    assert decoded.stage_dispatch.steps[1].non_fatal is True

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
        execution_epoch=3,
        lease_fencing_token=42,
        stream_seq=1,
    )
    env_log = agent_v2_pb2.Envelope(schema_version=2, log_occurrence_summary=summary)
    decoded_log = agent_v2_pb2.Envelope()
    decoded_log.ParseFromString(env_log.SerializeToString())
    assert decoded_log.log_occurrence_summary.execution_epoch == 3
    assert decoded_log.log_occurrence_summary.stream_seq == 1


def test_python_go_cross_language_canonical_wire_vector():
    """与 agent-go/internal/proto/v2/contract_test.go 共享同一确定性 Wire 向量，证明 Python↔Go 二进制字节级互通。"""
    canonical_hex = (
        "0802120f776972652d696e7465726f702d763218f0c8e7eaa534d2019f010a0c636f6d702d353030312d6533"
        "10e90718e8072089272a0b686f73742d6c61622d3031320b53455231323334353637383803402a4803520561"
        "626f7274620e64697361726d5f7061727469616c6a1a0a046d74626610011a106f736d5f73746f707065643d"
        "747275656a210a066d6f6e6b657910041a157069645f7374696c6c5f616c6976653d32343638307011781180"
        "01018801019801f0c8e7eaa534"
    )
    env = agent_v2_pb2.Envelope(
        schema_version=2,
        trace_id="wire-interop-v2",
        emitted_at_unix_ms=1_796_862_502_000,
        job_completion_report=agent_v2_pb2.JobCompletionReport(
            completion_id="comp-5001-e3",
            plan_run_id=1001,
            root_plan_run_id=1000,
            job_id=5001,
            host_id="host-lab-01",
            device_serial="SER12345678",
            execution_epoch=3,
            lease_fencing_token=42,
            terminal_status=agent_v2_pb2.JOB_TERMINAL_ABORTED,
            termination_reason="abort",
            teardown_status="disarm_partial",
            disarm_results=[
                agent_v2_pb2.FamilyDisarmResult(
                    obligation_family="mtbf",
                    result=agent_v2_pb2.DISARM_RESULT_CONFIRMED,
                    probe_evidence="osm_stopped=true",
                ),
                agent_v2_pb2.FamilyDisarmResult(
                    obligation_family="monkey",
                    result=agent_v2_pb2.DISARM_RESULT_READBACK_FAILED,
                    probe_evidence="pid_still_alive=24680",
                ),
            ],
            log_stream_final_seq=17,
            log_occurrence_count=17,
            log_stream_complete=True,
            has_launch_receipt=True,
            completed_at_unix_ms=1_796_862_502_000,
        ),
    )
    assert env.SerializeToString(deterministic=True).hex() == canonical_hex
