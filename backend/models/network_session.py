"""DeviceDesiredNetwork & DeviceNetworkSession ORM — ADR-0066 v2.0 D2.

``DeviceDesiredNetwork`` stores the persistent device-centric target network
configuration (no TTL, non-exclusive ``device_desired_network``).

``DeviceNetworkSession`` is the single authoritative ledger for managed
network-supply sessions (``wifi`` and ``usb_net``), spanning ``device``
(persistent desired state convergence), ``job`` (temporary override / per-run
handover), and legacy ``manual`` paths.

Database invariants enforced by PostgreSQL constraints & partial indexes:
- ``ck_device_desired_network_pool_binding``:
  ``wifi`` MUST bind ``resource_pool_id``; ``usb_net`` MUST have ``resource_pool_id IS NULL``.
- ``ck_device_network_session_lease_binding`` (ADR-0066 D2.2):
  ``lease_id IS NULL`` is permitted ONLY in:
  1) ``source = 'device'`` with ``generation IS NOT NULL`` and
     ``(resource_type = 'wifi' OR status != 'RELEASE_FAILED')`` (once ``usb_net``
     enters ``RELEASE_FAILED`` and mints a return-debt ``DeviceLease``, ``lease_id``
     is backfilled and stays non-NULL into ``RELEASED``);
  2) ``source = 'job' AND generation IS NULL AND status = 'RESERVED'``;
  3) ``source = 'job' AND generation IS NULL AND status = 'RELEASED' AND release_reason = 'unclaimed_canceled'``.
- ``uq_device_network_session_reserved_per_device`` &
  ``uq_device_network_session_runtime_per_device`` (ADR-0066 D2.3):
  split partial unique indexes allowing at most one ``RESERVED`` row and at most
  one runtime/releasing row per device concurrently.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import relationship

from backend.core.database import Base

ACTIVE_NETWORK_SESSION_STATUSES = (
    "RESERVED",
    "PROVISIONING",
    "ACTIVE",
    "PROVISION_FAILED",
    "RELEASING",
    "RELEASE_FAILED",
)

RUNTIME_NETWORK_SESSION_STATUSES = (
    "PROVISIONING",
    "ACTIVE",
    "PROVISION_FAILED",
    "RELEASING",
    "RELEASE_FAILED",
)

ALL_NETWORK_SESSION_STATUSES = (
    *ACTIVE_NETWORK_SESSION_STATUSES,
    "RELEASED",
)

VALID_NETWORK_SESSION_SOURCES = ("job", "manual", "device")
VALID_NETWORK_RELEASE_REASONS = (
    "teardown_confirmed",
    "unclaimed_canceled",
    "late_confirmed",
    "debt_discharged",
    "manual_released",
    "manual_override",
    "desired_cleared",
    "pre_flash_cleared",
    "temp_plan_replaced",
)


class DeviceDesiredNetwork(Base):
    """Persistent device-centric target network state (ADR-0066 v2.0 D2.1)."""

    __tablename__ = "device_desired_network"

    device_id = Column(
        Integer,
        ForeignKey("device.id", ondelete="CASCADE"),
        primary_key=True,
    )
    resource_type = Column(String(32), nullable=False)
    egress = Column(
        String(32),
        nullable=False,
        default="direct",
        server_default=text("'direct'"),
    )
    resource_pool_id = Column(
        Integer, ForeignKey("resource_pool.id"), nullable=True
    )
    desired_generation = Column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    enabled_by = Column(String(128), nullable=True)
    enabled_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    last_error = Column(String(512), nullable=True)
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    device = relationship(
        "backend.models.host.Device", foreign_keys=[device_id]
    )
    pool = relationship(
        "backend.models.resource_pool.ResourcePool",
        foreign_keys=[resource_pool_id],
    )

    __table_args__ = (
        CheckConstraint(
            "resource_type IN ('wifi', 'usb_net')",
            name="ck_device_desired_network_resource_type",
        ),
        CheckConstraint(
            "egress IN ('direct', 'vpn')",
            name="ck_device_desired_network_egress",
        ),
        CheckConstraint(
            "(resource_type = 'wifi' AND resource_pool_id IS NOT NULL) OR "
            "(resource_type = 'usb_net' AND resource_pool_id IS NULL)",
            name="ck_device_desired_network_pool_binding",
        ),
        Index("ix_device_desired_network_pool", "resource_pool_id"),
    )


class DeviceNetworkSession(Base):
    __tablename__ = "device_network_session"

    id = Column(Integer, primary_key=True)
    device_id = Column(Integer, ForeignKey("device.id"), nullable=False)
    host_id = Column(
        String(64),
        ForeignKey("host.id", ondelete="CASCADE", onupdate="CASCADE"),
        nullable=False,
    )
    resource_pool_id = Column(
        Integer, ForeignKey("resource_pool.id"), nullable=True
    )
    resource_type = Column(String(32), nullable=False)
    egress = Column(
        String(32),
        nullable=False,
        default="direct",
        server_default=text("'direct'"),
    )
    source = Column(String(32), nullable=False)
    plan_run_id = Column(Integer, ForeignKey("plan_run.id"), nullable=True)
    job_instance_id = Column(
        Integer, ForeignKey("job_instance.id"), nullable=True
    )
    lease_id = Column(Integer, ForeignKey("device_leases.id"), nullable=True)
    generation = Column(Integer, nullable=True)
    saved_desired_pool_id = Column(
        Integer, ForeignKey("resource_pool.id"), nullable=True
    )
    saved_desired_type = Column(String(32), nullable=True)
    saved_desired_egress = Column(String(32), nullable=True)
    saved_desired_generation = Column(Integer, nullable=True)
    legacy_path = Column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    status = Column(String(32), nullable=False)
    release_reason = Column(String(64), nullable=True)
    assigned_ip = Column(String(64), nullable=True)
    usb_devpath = Column(String(128), nullable=True)
    prior_network_snapshot = Column(JSONB, nullable=True)
    created_by = Column(String(128), nullable=True)
    expires_at = Column(DateTime(timezone=True), nullable=True)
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
    released_at = Column(DateTime(timezone=True), nullable=True)

    device = relationship(
        "backend.models.host.Device", foreign_keys=[device_id]
    )
    host = relationship("backend.models.host.Host", foreign_keys=[host_id])
    pool = relationship(
        "backend.models.resource_pool.ResourcePool",
        foreign_keys=[resource_pool_id],
    )
    saved_desired_pool = relationship(
        "backend.models.resource_pool.ResourcePool",
        foreign_keys=[saved_desired_pool_id],
    )
    plan_run = relationship(
        "backend.models.plan_run.PlanRun", foreign_keys=[plan_run_id]
    )
    job = relationship(
        "backend.models.job.JobInstance", foreign_keys=[job_instance_id]
    )
    lease = relationship(
        "backend.models.device_lease.DeviceLease", foreign_keys=[lease_id]
    )

    __table_args__ = (
        CheckConstraint(
            "(lease_id IS NOT NULL AND generation IS NOT NULL) OR ("
            "lease_id IS NULL AND ("
            "(generation IS NULL AND source = 'job' AND ("
            "status = 'RESERVED' OR "
            "(status = 'RELEASED' AND release_reason = 'unclaimed_canceled')"
            ")) OR "
            "(generation IS NOT NULL AND source = 'device' AND ("
            "resource_type = 'wifi' OR status != 'RELEASE_FAILED'"
            "))"
            "))",
            name="ck_device_network_session_lease_binding",
        ),
        CheckConstraint(
            "(source = 'job' AND job_instance_id IS NOT NULL) OR "
            "(source = 'manual' AND job_instance_id IS NULL AND expires_at IS NOT NULL) OR "
            "(source = 'device' AND job_instance_id IS NULL AND plan_run_id IS NULL AND expires_at IS NULL)",
            name="ck_device_network_session_source_fields",
        ),
        CheckConstraint(
            "status IN ('RESERVED', 'PROVISIONING', 'ACTIVE', 'PROVISION_FAILED', "
            "'RELEASING', 'RELEASE_FAILED', 'RELEASED')",
            name="ck_device_network_session_status",
        ),
        CheckConstraint(
            "resource_type IN ('wifi', 'usb_net')",
            name="ck_device_network_session_resource_type",
        ),
        CheckConstraint(
            "resource_type != 'wifi' OR resource_pool_id IS NOT NULL",
            name="ck_device_network_session_wifi_pool_required",
        ),
        CheckConstraint(
            "egress IN ('direct', 'vpn')",
            name="ck_device_network_session_egress",
        ),
        Index(
            "uq_device_network_session_reserved_per_device",
            "device_id",
            unique=True,
            postgresql_where=text("status = 'RESERVED'"),
        ),
        Index(
            "uq_device_network_session_runtime_per_device",
            "device_id",
            unique=True,
            postgresql_where=text(
                "status IN ('PROVISIONING', 'ACTIVE', 'PROVISION_FAILED', 'RELEASING', 'RELEASE_FAILED')"
            ),
        ),
        Index("ix_device_network_session_host_status", "host_id", "status"),
        Index(
            "ix_device_network_session_pool_status",
            "resource_pool_id",
            "status",
        ),
        Index("ix_device_network_session_job", "job_instance_id"),
    )
