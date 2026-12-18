"""V2 实时日志漏斗与作业流状态 ORM（ADR-0076 D2/D3、ADR-0077 D1/D2）。

新业务表严格使用单数表名（AGENTS.md 硬不变量）：
- ``v2_job_stream_state``：单作业 V2 执行代次、LaunchReceipt、CollectorHealth、
  实时流消费水位与终态水印（``JobCompletionReport`` + ``JobCompletionAck``）；
- ``v2_log_occurrence``：单次异常发生摘要（``occurrence_key`` 全局唯一幂等，关联
  ``issue_signature`` / ``issue_occurrence`` 长期事实表）及代表证据预签名直传与
  顺位切换状态机（部分唯一索引保证每问题组至多 1 个 ``GRANTED``/``VERIFIED`` 代表）。

遵循 ADR-0056 事实持久化原则：对运行时表（``plan_run`` / ``job_instance``）仅保存
整数引用而不建级联删除外键，运行行清理后日志与收敛事实仍完整保留。
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB

from backend.core.database import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class V2JobStreamState(Base):
    """单作业 V2 实时日志流与终态水线状态表（每 ``job_id`` 唯一一行）。"""

    __tablename__ = "v2_job_stream_state"

    id = Column(Integer, primary_key=True)
    job_id = Column(Integer, nullable=False)
    plan_run_id = Column(Integer, nullable=False)
    root_plan_run_id = Column(Integer, nullable=False)
    host_id = Column(String(64), nullable=False, default="", server_default="")
    device_serial = Column(String(128), nullable=False, default="", server_default="")
    platform = Column(String(16), nullable=False, default="", server_default="")

    # ── ADR-0074 D5 围栏代次 ─────────────────────────────────────────────────
    execution_epoch = Column(BigInteger, nullable=False, default=0, server_default="0")
    lease_fencing_token = Column(BigInteger, nullable=False, default=0, server_default="0")

    # ── Stage 3 LaunchReceipt（ADR-0073 D2.3）────────────────────────────────
    has_launch_receipt = Column(Boolean, nullable=False, default=False, server_default="false")
    specialty_key = Column(String(64), nullable=True)
    active_pid = Column(Integer, nullable=True)
    launch_segment_id = Column(String(128), nullable=True)
    launch_probe_evidence = Column(Text, nullable=True)
    launch_verified = Column(Boolean, nullable=False, default=False, server_default="false")
    launched_at = Column(DateTime(timezone=True), nullable=True)

    # ── Stage 4B CollectorHealth（ADR-0076 D2.3，禁止静默致盲 #3786）─────────
    collector_health_status = Column(
        String(32), nullable=False, default="UNSPECIFIED", server_default="UNSPECIFIED",
    )
    collector_health_detail = Column(Text, nullable=True)
    collector_health_seq = Column(BigInteger, nullable=False, default=0, server_default="0")
    baseline_frozen_at = Column(DateTime(timezone=True), nullable=True)
    last_poll_ok_at = Column(DateTime(timezone=True), nullable=True)
    health_alert_active = Column(Boolean, nullable=False, default=False, server_default="false")

    # ── 实时摘要消费水位（与终态 log_stream_final_seq / count 对齐）──────────
    max_received_seq = Column(BigInteger, nullable=False, default=0, server_default="0")
    received_occurrence_count = Column(Integer, nullable=False, default=0, server_default="0")

    # ── 唯一终态边界与回执（JobCompletionReport / JobCompletionAck）──────────
    completion_id = Column(String(128), nullable=True)
    terminal_status = Column(String(32), nullable=True)
    termination_reason = Column(Text, nullable=True)
    terminal_payload_digest = Column(String(128), nullable=True)
    teardown_status = Column(String(64), nullable=True)
    disarm_results_json = Column(JSONB, nullable=True)
    log_stream_final_seq = Column(BigInteger, nullable=True)
    log_occurrence_count = Column(Integer, nullable=True)
    log_stream_complete = Column(Boolean, nullable=True)
    metrics_json = Column(JSONB, nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    ack_status = Column(String(32), nullable=True)
    lease_disposition = Column(String(64), nullable=True)
    acked_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at = Column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow,
    )

    __table_args__ = (
        UniqueConstraint("job_id", name="uq_v2_job_stream_state_job_id"),
        Index("idx_v2_job_stream_state_root_run", "root_plan_run_id"),
        Index("idx_v2_job_stream_state_plan_run", "plan_run_id"),
        Index("idx_v2_job_stream_state_host", "host_id"),
    )


class V2LogOccurrence(Base):
    """V2 单轨实时发生摘要与代表证据直传状态表（ADR-0076 D3）。

    - ``occurrence_key`` 全局唯一幂等，迟到/重投重复摘要安全收敛为同一行；
    - ``build_version_missing=True`` 显性标记缺失版本，绝不伪造 ``"unknown"``（#4417）；
    - 部分唯一索引 ``uq_v2_log_occ_active_representative`` 在 PG 层硬保证同一
      ``(root_plan_run_id, platform, build_version, issue_signature_id)`` 至多
      存在 1 条 ``is_representative=true AND upload_state IN ('GRANTED', 'VERIFIED')``
      记录；代表上传失败翻转 ``FAILED`` 后立即释放槽位供自动顺位切换候选发生。
    """

    __tablename__ = "v2_log_occurrence"

    id = Column(BigInteger, primary_key=True)
    occurrence_key = Column(String(64), nullable=False)
    event_id = Column(String(160), nullable=True)
    plan_run_id = Column(Integer, nullable=False)
    root_plan_run_id = Column(Integer, nullable=False)
    job_id = Column(Integer, nullable=False)
    host_id = Column(String(64), nullable=False)
    device_serial = Column(String(128), nullable=False)
    platform = Column(String(16), nullable=False)
    build_version = Column(String(256), nullable=False, default="", server_default="")
    build_version_missing = Column(Boolean, nullable=False, default=False, server_default="false")

    issue_signature_id = Column(
        Integer, ForeignKey("issue_signature.id"), nullable=False,
    )
    issue_occurrence_id = Column(
        Integer, ForeignKey("issue_occurrence.id"), nullable=False,
    )
    issue_signature = Column(String(512), nullable=False)
    event_subtype = Column(String(64), nullable=False, default="", server_default="")
    process_name = Column(String(256), nullable=False, default="", server_default="")
    risk_level = Column(String(16), nullable=False, default="UNKNOWN", server_default="UNKNOWN")
    event_dir_name = Column(String(256), nullable=False, default="", server_default="")
    summary_excerpt = Column(Text, nullable=False, default="", server_default="")
    occurred_at = Column(DateTime(timezone=True), nullable=False)
    collector_health = Column(String(32), nullable=False, default="OK", server_default="OK")
    execution_epoch = Column(BigInteger, nullable=False, default=1, server_default="1")
    lease_fencing_token = Column(BigInteger, nullable=False, default=0, server_default="0")
    stream_seq = Column(BigInteger, nullable=False, default=0, server_default="0")

    # ── 代表选择、预签名直传与顺位切换（ADR-0076 D3.4）──────────────────────
    is_representative = Column(Boolean, nullable=False, default=False, server_default="false")
    upload_state = Column(String(24), nullable=False, default="NONE", server_default="NONE")
    upload_grant_id = Column(String(128), nullable=True)
    upload_bucket = Column(String(128), nullable=True)
    upload_object_key = Column(String(512), nullable=True)
    upload_sha256 = Column(String(64), nullable=True)
    upload_size_bytes = Column(BigInteger, nullable=True)
    zstd_verified = Column(Boolean, nullable=False, default=False, server_default="false")
    upload_error = Column(Text, nullable=True)
    upload_attempts = Column(Integer, nullable=False, default=0, server_default="0")
    upload_granted_at = Column(DateTime(timezone=True), nullable=True)
    upload_verified_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at = Column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow,
    )

    __table_args__ = (
        UniqueConstraint("occurrence_key", name="uq_v2_log_occurrence_key"),
        Index(
            "uq_v2_log_occ_active_representative",
            "root_plan_run_id",
            "platform",
            "build_version",
            "issue_signature_id",
            unique=True,
            postgresql_where=text(
                "is_representative = true AND upload_state IN ('GRANTED', 'VERIFIED')"
            ),
        ),
        Index(
            "uq_v2_log_occ_upload_grant_id",
            "upload_grant_id",
            unique=True,
            postgresql_where=text("upload_grant_id IS NOT NULL"),
        ),
        Index(
            "idx_v2_log_occ_root_group",
            "root_plan_run_id",
            "platform",
            "build_version",
            "issue_signature_id",
        ),
        Index("idx_v2_log_occ_job_seq", "job_id", "stream_seq"),
        Index("idx_v2_log_occ_plan_run", "plan_run_id"),
        Index(
            "idx_v2_log_occ_upload_state",
            "upload_state",
            "upload_granted_at",
            postgresql_where=text("upload_state = 'GRANTED'"),
        ),
    )
