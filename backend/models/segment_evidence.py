"""B14 D1-D4 control-plane models: segment_projection and segment_evidence_material."""

from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB

from backend.core.database import Base


class SegmentProjection(Base):
    """Per-(job_id, slot_key) segment evidence projection within a PlanRun."""

    __tablename__ = "segment_projection"

    id = Column(Integer, primary_key=True)
    plan_run_id = Column(Integer, ForeignKey("plan_run.id"), nullable=False)
    job_id = Column(Integer, ForeignKey("job_instance.id"), nullable=False)
    device_id = Column(Integer, ForeignKey("device.id"), nullable=False)
    specialty = Column(String(32), nullable=False)
    slot_key = Column(String(128), nullable=False)
    segment_id = Column(String(64), nullable=True)
    coverage_status = Column(String(32), nullable=False, default="covered")
    segment_phase = Column(String(32), nullable=False, default="expected")
    business_status = Column(String(32), nullable=True)
    verdict = Column(String(32), nullable=False, default="insufficient_evidence")
    proven_count = Column(Integer, nullable=True)
    unit = Column(String(32), nullable=True)
    planned_count = Column(Integer, nullable=True)
    reason_codes = Column(JSONB, nullable=False, default=list)
    rule_version = Column(String(32), nullable=False, default="b14-u1-v1")
    material_count = Column(Integer, nullable=False, default=0, server_default="0")
    material_bytes = Column(Integer, nullable=False, default=0, server_default="0")
    budget_exceeded = Column(Boolean, nullable=False, default=False, server_default="false")
    summary_json = Column(JSONB, nullable=False, default=dict)
    last_observation_seq = Column(Integer, nullable=False, default=0, server_default="0")
    last_progress_ts = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    __table_args__ = (
        UniqueConstraint("job_id", "slot_key", name="uq_segment_projection_job_slot"),
        Index("idx_segment_projection_plan_run", "plan_run_id"),
        Index("idx_segment_projection_segment_id", "segment_id"),
        Index("idx_segment_projection_run_spec", "plan_run_id", "specialty"),
    )


class SegmentEvidenceMaterial(Base):
    """Standardized, bounded review material persisted per segment (<= 4096 B, <= 1024 rows/seg)."""

    __tablename__ = "segment_evidence_material"

    id = Column(Integer, primary_key=True)
    plan_run_id = Column(Integer, ForeignKey("plan_run.id"), nullable=False)
    job_id = Column(Integer, ForeignKey("job_instance.id"), nullable=False)
    segment_projection_id = Column(
        Integer, ForeignKey("segment_projection.id"), nullable=False
    )
    segment_id = Column(String(64), nullable=True)
    slot_key = Column(String(128), nullable=False)
    trace_event_id = Column(String(256), nullable=False)
    observation_seq = Column(Integer, nullable=False)
    stage = Column(String(32), nullable=False)
    step_id = Column(String(128), nullable=False)
    event_type = Column(String(32), nullable=False)
    evidence_kind = Column(String(32), nullable=False)
    content_digest = Column(String(64), nullable=False)
    fencing_token = Column(String(128), nullable=True)
    admission_source = Column(String(64), nullable=False)
    observed_at = Column(DateTime(timezone=True), nullable=True)
    received_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    original_uri = Column(String(512), nullable=True)
    original_state = Column(String(32), nullable=False, default="unchecked")
    material_bytes = Column(Integer, nullable=False)
    material_json = Column(JSONB, nullable=False)
    is_conflict = Column(Boolean, nullable=False, default=False, server_default="false")
    conflict_reason = Column(String(128), nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "job_id",
            "slot_key",
            "trace_event_id",
            "content_digest",
            name="uq_segment_material_dedup",
        ),
        Index("idx_segment_material_proj", "segment_projection_id"),
        Index("idx_segment_material_run", "plan_run_id"),
        Index("idx_segment_material_job_slot", "job_id", "slot_key"),
    )
