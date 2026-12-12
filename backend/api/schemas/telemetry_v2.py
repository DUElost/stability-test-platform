"""V2 心跳 KV 卸载与零同步 RPC 异步准入 Pydantic v2 Schema（ADR-0074 D3 & D4）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field


class PackageDigestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=128)
    version: str = Field(..., min_length=1, max_length=64)
    kind: str = Field(default="script", pattern="^(script|tool)$")
    sha256: str = Field(..., min_length=1, max_length=128)


class HostCapabilitiesIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host_id: str = Field(..., min_length=1, max_length=64)
    agent_version: str = Field(default="", max_length=64)
    priv_version: str = Field(default="", max_length=64)
    capabilities: list[str] = Field(default_factory=list)
    installed_packages: list[PackageDigestIn] = Field(default_factory=list)
    flash_k_lane_limit: int = Field(default=1, ge=1, le=32)
    vbus_slot_count: int = Field(default=0, ge=0, le=64)
    reported_at_unix_ms: Optional[int] = Field(default=None, ge=0)


class HostCapabilitiesOut(BaseModel):
    host_id: str
    agent_version: str
    priv_version: str
    capabilities: list[str]
    installed_packages: list[PackageDigestIn]
    flash_k_lane_limit: int
    vbus_slot_count: int
    reported_at_unix_ms: int
    age_seconds: float
    stale: bool


class DeviceTelemetryIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    serial: str = Field(..., min_length=1, max_length=128)
    adb_state: str = Field(default="device", max_length=32)
    adb_connected: bool = True
    boot_completed: bool = True
    product: str = Field(default="", max_length=128)
    model: str = Field(default="", max_length=128)
    build_version: str = Field(default="", max_length=256)
    platform: str = Field(default="", max_length=32)
    battery_level: Optional[int] = Field(default=None, ge=0, le=100)
    temperature_c: Optional[float] = Field(default=None, ge=-40.0, le=120.0)
    data_free_mb: Optional[int] = Field(default=None, ge=0)
    usb_path: str = Field(default="", max_length=128)
    observed_at_unix_ms: Optional[int] = Field(default=None, ge=0)


class V2HeartbeatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host_id: str = Field(..., min_length=1, max_length=64)
    host_ip: Optional[str] = Field(default=None, max_length=64)
    agent_instance_id: str = Field(default="", max_length=64)
    status: str = Field(default="ONLINE", max_length=32)
    cpu_percent: float = Field(default=0.0, ge=0.0, le=100.0)
    memory_percent: float = Field(default=0.0, ge=0.0, le=100.0)
    hdd_free_gb: int = Field(default=0, ge=0)
    active_jobs: int = Field(default=0, ge=0)
    devices: list[DeviceTelemetryIn] = Field(default_factory=list)
    capabilities: Optional[HostCapabilitiesIn] = None
    observed_at_unix_ms: Optional[int] = Field(default=None, ge=0)


class V2HeartbeatOut(BaseModel):
    host_id: str
    kv_keys_written: int
    pg_write_performed: bool
    edges_detected: list[str]
    devices_processed: int
    capabilities_updated: bool
    suggested_interval_seconds: int
    observed_at: datetime


class DevicePresenceView(BaseModel):
    serial: str
    host_id: str
    adb_state: str
    boot_completed: bool
    product: str
    model: str
    build_version: str
    platform: str
    battery_level: int
    temperature_c: float
    data_free_mb: int
    usb_path: str
    observed_at_unix_ms: int


class HostPresenceOut(BaseModel):
    host_id: str
    present: bool
    agent_instance_id: str = ""
    cpu_percent: float = 0.0
    memory_percent: float = 0.0
    hdd_free_gb: int = 0
    active_jobs: int = 0
    observed_at_unix_ms: int = 0
    devices: list[DevicePresenceView] = Field(default_factory=list)
    capabilities: Optional[HostCapabilitiesOut] = None


class HostReadinessItem(BaseModel):
    host_id: str
    ready: bool
    status: str
    reason: Optional[str] = None
    missing_packages: list[dict[str, str]] = Field(default_factory=list)
    missing_capabilities: list[str] = Field(default_factory=list)
    capability_age_seconds: Optional[float] = None
    sync_command_published: bool = False


class AdmissionEvaluateOut(BaseModel):
    plan_run_id: int
    ready_to_admit: bool
    outcome: str
    fatal_reason: Optional[str] = None
    queue_reason: Optional[str] = None
    host_results: list[HostReadinessItem] = Field(default_factory=list)
    blockers: list[dict[str, Any]] = Field(default_factory=list)
    elapsed_ms: float
