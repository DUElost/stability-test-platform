"""V2 对象存储预签名传输 API Pydantic v2 Schema（ADR-0076 D1）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field

from backend.core.object_store import ObjectRole


class PresignUploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: ObjectRole
    object_key: str = Field(..., min_length=1, max_length=512)
    expected_sha256: str = Field(..., min_length=64, max_length=64)
    expected_size_bytes: int = Field(..., ge=1)
    host_id: str = Field(..., min_length=1, max_length=128)
    plan_run_id: Optional[int] = Field(default=None, ge=1)
    job_id: Optional[int] = Field(default=None, ge=1)
    execution_epoch: Optional[int] = Field(default=None, ge=0)
    lease_fencing_token: Optional[int] = Field(default=None, ge=0)
    ttl_seconds: Optional[int] = Field(default=None, ge=60, le=3600)


class PresignUploadOut(BaseModel):
    upload_url: str
    method: str = "PUT"
    bucket: str
    object_key: str
    expires_at: datetime
    ttl_seconds: int
    max_bytes: int


class CompleteUploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: ObjectRole
    object_key: str = Field(..., min_length=1, max_length=512)
    expected_sha256: str = Field(..., min_length=64, max_length=64)
    expected_size_bytes: int = Field(..., ge=1)
    host_id: str = Field(..., min_length=1, max_length=128)
    plan_run_id: Optional[int] = Field(default=None, ge=1)
    job_id: Optional[int] = Field(default=None, ge=1)
    execution_epoch: Optional[int] = Field(default=None, ge=0)
    lease_fencing_token: Optional[int] = Field(default=None, ge=0)
    zstd_verified: bool = False


class CompleteUploadOut(BaseModel):
    verified: bool
    bucket: str
    object_key: str
    size_bytes: int
    etag: str
    expected_sha256: str
    zstd_verified: bool
    verified_at: datetime


class PresignDownloadOut(BaseModel):
    download_url: str
    method: str = "GET"
    bucket: str
    object_key: str
    expires_at: datetime
    ttl_seconds: int


class V2InfraHealthOut(BaseModel):
    nats_enabled: bool
    nats_ready: bool
    object_store_enabled: bool
    object_store_ready: bool
    nats: Optional[dict[str, Any]] = None
    object_store: Optional[dict[str, Any]] = None
