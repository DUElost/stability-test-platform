"""Add V2 real-time log funnel tables (v2_job_stream_state, v2_log_occurrence).

Slice 3 Unit 2 (V2-S3-U2, ADR-0076 D2/D3, ADR-0077 D1/D2):
- ``v2_job_stream_state``: per-job V2 epoch fencing, LaunchReceipt, CollectorHealth,
  log stream consumption watermark, and JobCompletionReport/Ack persistence.
- ``v2_log_occurrence``: idempotent per-occurrence V2 summary facts linked to
  ``issue_signature`` / ``issue_occurrence``, plus representative evidence upload
  state machine enforced by a PostgreSQL partial unique index.

Revision ID: f20261218a3u2
Revises: e20261214a1b2
Create Date: 2026-12-18
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = "f20261218a3u2"
down_revision = "e20261214a1b2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "v2_job_stream_state",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("job_id", sa.Integer(), nullable=False),
        sa.Column("plan_run_id", sa.Integer(), nullable=False),
        sa.Column("root_plan_run_id", sa.Integer(), nullable=False),
        sa.Column("host_id", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("device_serial", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("platform", sa.String(length=16), nullable=False, server_default=""),
        sa.Column("execution_epoch", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("lease_fencing_token", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("has_launch_receipt", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("specialty_key", sa.String(length=64), nullable=True),
        sa.Column("active_pid", sa.Integer(), nullable=True),
        sa.Column("launch_segment_id", sa.String(length=128), nullable=True),
        sa.Column("launch_probe_evidence", sa.Text(), nullable=True),
        sa.Column("launch_verified", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("launched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "collector_health_status",
            sa.String(length=32),
            nullable=False,
            server_default="UNSPECIFIED",
        ),
        sa.Column("collector_health_detail", sa.Text(), nullable=True),
        sa.Column("collector_health_seq", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("baseline_frozen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_poll_ok_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("health_alert_active", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("max_received_seq", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("received_occurrence_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("completion_id", sa.String(length=128), nullable=True),
        sa.Column("terminal_status", sa.String(length=32), nullable=True),
        sa.Column("termination_reason", sa.Text(), nullable=True),
        sa.Column("terminal_payload_digest", sa.String(length=128), nullable=True),
        sa.Column("teardown_status", sa.String(length=64), nullable=True),
        sa.Column("disarm_results_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("log_stream_final_seq", sa.BigInteger(), nullable=True),
        sa.Column("log_occurrence_count", sa.Integer(), nullable=True),
        sa.Column("log_stream_complete", sa.Boolean(), nullable=True),
        sa.Column("metrics_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ack_status", sa.String(length=32), nullable=True),
        sa.Column("lease_disposition", sa.String(length=64), nullable=True),
        sa.Column("acked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("job_id", name="uq_v2_job_stream_state_job_id"),
    )
    op.create_index("idx_v2_job_stream_state_root_run", "v2_job_stream_state", ["root_plan_run_id"])
    op.create_index("idx_v2_job_stream_state_plan_run", "v2_job_stream_state", ["plan_run_id"])
    op.create_index("idx_v2_job_stream_state_host", "v2_job_stream_state", ["host_id"])

    op.create_table(
        "v2_log_occurrence",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("occurrence_key", sa.String(length=64), nullable=False),
        sa.Column("event_id", sa.String(length=160), nullable=True),
        sa.Column("plan_run_id", sa.Integer(), nullable=False),
        sa.Column("root_plan_run_id", sa.Integer(), nullable=False),
        sa.Column("job_id", sa.Integer(), nullable=False),
        sa.Column("host_id", sa.String(length=64), nullable=False),
        sa.Column("device_serial", sa.String(length=128), nullable=False),
        sa.Column("platform", sa.String(length=16), nullable=False),
        sa.Column("build_version", sa.String(length=256), nullable=False, server_default=""),
        sa.Column("build_version_missing", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("issue_signature_id", sa.Integer(), sa.ForeignKey("issue_signature.id"), nullable=False),
        sa.Column("issue_occurrence_id", sa.Integer(), sa.ForeignKey("issue_occurrence.id"), nullable=False),
        sa.Column("issue_signature", sa.String(length=512), nullable=False),
        sa.Column("event_subtype", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("process_name", sa.String(length=256), nullable=False, server_default=""),
        sa.Column("risk_level", sa.String(length=16), nullable=False, server_default="UNKNOWN"),
        sa.Column("event_dir_name", sa.String(length=256), nullable=False, server_default=""),
        sa.Column("summary_excerpt", sa.Text(), nullable=False, server_default=""),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("collector_health", sa.String(length=32), nullable=False, server_default="OK"),
        sa.Column("execution_epoch", sa.BigInteger(), nullable=False, server_default="1"),
        sa.Column("lease_fencing_token", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("stream_seq", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("is_representative", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("upload_state", sa.String(length=24), nullable=False, server_default="NONE"),
        sa.Column("upload_grant_id", sa.String(length=128), nullable=True),
        sa.Column("upload_bucket", sa.String(length=128), nullable=True),
        sa.Column("upload_object_key", sa.String(length=512), nullable=True),
        sa.Column("upload_sha256", sa.String(length=64), nullable=True),
        sa.Column("upload_size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("zstd_verified", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("upload_error", sa.Text(), nullable=True),
        sa.Column("upload_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("upload_granted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("upload_verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("occurrence_key", name="uq_v2_log_occurrence_key"),
    )
    op.create_index(
        "uq_v2_log_occ_active_representative",
        "v2_log_occurrence",
        ["root_plan_run_id", "platform", "build_version", "issue_signature_id"],
        unique=True,
        postgresql_where=sa.text(
            "is_representative = true AND upload_state IN ('GRANTED', 'VERIFIED')"
        ),
    )
    op.create_index(
        "uq_v2_log_occ_upload_grant_id",
        "v2_log_occurrence",
        ["upload_grant_id"],
        unique=True,
        postgresql_where=sa.text("upload_grant_id IS NOT NULL"),
    )
    op.create_index(
        "idx_v2_log_occ_root_group",
        "v2_log_occurrence",
        ["root_plan_run_id", "platform", "build_version", "issue_signature_id"],
    )
    op.create_index("idx_v2_log_occ_job_seq", "v2_log_occurrence", ["job_id", "stream_seq"])
    op.create_index("idx_v2_log_occ_plan_run", "v2_log_occurrence", ["plan_run_id"])
    op.create_index(
        "idx_v2_log_occ_upload_state",
        "v2_log_occurrence",
        ["upload_state", "upload_granted_at"],
        postgresql_where=sa.text("upload_state = 'GRANTED'"),
    )


def downgrade() -> None:
    op.drop_index("idx_v2_log_occ_upload_state", table_name="v2_log_occurrence")
    op.drop_index("idx_v2_log_occ_plan_run", table_name="v2_log_occurrence")
    op.drop_index("idx_v2_log_occ_job_seq", table_name="v2_log_occurrence")
    op.drop_index("idx_v2_log_occ_root_group", table_name="v2_log_occurrence")
    op.drop_index("uq_v2_log_occ_upload_grant_id", table_name="v2_log_occurrence")
    op.drop_index("uq_v2_log_occ_active_representative", table_name="v2_log_occurrence")
    op.drop_table("v2_log_occurrence")

    op.drop_index("idx_v2_job_stream_state_host", table_name="v2_job_stream_state")
    op.drop_index("idx_v2_job_stream_state_plan_run", table_name="v2_job_stream_state")
    op.drop_index("idx_v2_job_stream_state_root_run", table_name="v2_job_stream_state")
    op.drop_table("v2_job_stream_state")
