"""add segment_projection and segment_evidence_material tables (B14 U1)

Revision ID: c3d4e5f6a7b8
Revises: b84080a1b2c3
Create Date: 2026-12-02 11:10:00.000000
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "b14u1e2f3a4b"
down_revision = "b84080a1b2c3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "segment_projection",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("plan_run_id", sa.Integer(), sa.ForeignKey("plan_run.id"), nullable=False),
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("job_instance.id"), nullable=False),
        sa.Column("device_id", sa.Integer(), sa.ForeignKey("device.id"), nullable=False),
        sa.Column("specialty", sa.String(length=32), nullable=False),
        sa.Column("slot_key", sa.String(length=128), nullable=False),
        sa.Column("segment_id", sa.String(length=64), nullable=True),
        sa.Column("coverage_status", sa.String(length=32), nullable=False, server_default="covered"),
        sa.Column("segment_phase", sa.String(length=32), nullable=False, server_default="expected"),
        sa.Column("business_status", sa.String(length=32), nullable=True),
        sa.Column("verdict", sa.String(length=32), nullable=False, server_default="insufficient_evidence"),
        sa.Column("proven_count", sa.Integer(), nullable=True),
        sa.Column("unit", sa.String(length=32), nullable=True),
        sa.Column("planned_count", sa.Integer(), nullable=True),
        sa.Column("reason_codes", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("rule_version", sa.String(length=32), nullable=False, server_default="b14-u1-v1"),
        sa.Column("material_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("material_bytes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("budget_exceeded", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("summary_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("last_observation_seq", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_progress_ts", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint("job_id", "slot_key", name="uq_segment_projection_job_slot"),
    )
    op.create_index("idx_segment_projection_plan_run", "segment_projection", ["plan_run_id"])
    op.create_index("idx_segment_projection_segment_id", "segment_projection", ["segment_id"])
    op.create_index("idx_segment_projection_run_spec", "segment_projection", ["plan_run_id", "specialty"])

    op.create_table(
        "segment_evidence_material",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("plan_run_id", sa.Integer(), sa.ForeignKey("plan_run.id"), nullable=False),
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("job_instance.id"), nullable=False),
        sa.Column("segment_projection_id", sa.Integer(), sa.ForeignKey("segment_projection.id"), nullable=False),
        sa.Column("segment_id", sa.String(length=64), nullable=True),
        sa.Column("slot_key", sa.String(length=128), nullable=False),
        sa.Column("trace_event_id", sa.String(length=256), nullable=False),
        sa.Column("observation_seq", sa.Integer(), nullable=False),
        sa.Column("stage", sa.String(length=32), nullable=False),
        sa.Column("step_id", sa.String(length=128), nullable=False),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("evidence_kind", sa.String(length=32), nullable=False),
        sa.Column("content_digest", sa.String(length=64), nullable=False),
        sa.Column("fencing_token", sa.String(length=128), nullable=True),
        sa.Column("admission_source", sa.String(length=64), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("original_uri", sa.String(length=512), nullable=True),
        sa.Column("original_state", sa.String(length=32), nullable=False, server_default="unchecked"),
        sa.Column("material_bytes", sa.Integer(), nullable=False),
        sa.Column("material_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("is_conflict", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("conflict_reason", sa.String(length=128), nullable=True),
        sa.UniqueConstraint(
            "job_id",
            "slot_key",
            "trace_event_id",
            "content_digest",
            name="uq_segment_material_dedup",
        ),
    )
    op.create_index("idx_segment_material_proj", "segment_evidence_material", ["segment_projection_id"])
    op.create_index("idx_segment_material_run", "segment_evidence_material", ["plan_run_id"])
    op.create_index("idx_segment_material_job_slot", "segment_evidence_material", ["job_id", "slot_key"])


def downgrade() -> None:
    op.drop_index("idx_segment_material_job_slot", table_name="segment_evidence_material")
    op.drop_index("idx_segment_material_run", table_name="segment_evidence_material")
    op.drop_index("idx_segment_material_proj", table_name="segment_evidence_material")
    op.drop_table("segment_evidence_material")
    op.drop_index("idx_segment_projection_run_spec", table_name="segment_projection")
    op.drop_index("idx_segment_projection_segment_id", table_name="segment_projection")
    op.drop_index("idx_segment_projection_plan_run", table_name="segment_projection")
    op.drop_table("segment_projection")
