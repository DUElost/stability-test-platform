"""V2 基础设施与竖切 1 能力分域 Settings（ADR-0042 / ADR-0074 / ADR-0076）。

全部运行期特性开关默认 False，确保 V1 生产环境零行为变化；仅在 8.31 V2 预演场或
灰度验收环境按需显式开启。
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field

from backend.core.settings.base import DomainSettings


class NatsSettings(DomainSettings):
    """NATS JetStream 连接与拓扑配置（ADR-0074 D1）。"""

    stp_v2_nats_enabled: bool = False
    stp_v2_nats_url: str = "nats://127.0.0.1:4222"
    stp_v2_nats_token: str = ""
    stp_v2_nats_connect_timeout_seconds: float = Field(default=5.0, ge=0.5, le=60.0)
    stp_v2_nats_kv_presence_ttl_seconds: int = Field(default=45, ge=5, le=600)
    stp_v2_nats_stream_max_bytes: int = Field(
        default=2147483648,
        ge=16777216,
    )


class ObjectStoreSettings(DomainSettings):
    """单节点 S3 兼容对象存储配置（首选 SeaweedFS weed mini / 任意 S3 SigV4 服务端，ADR-0076 v1.1 D1）。"""

    stp_v2_object_store_enabled: bool = False
    stp_v2_object_store_endpoint: str = "127.0.0.1:9000"
    stp_v2_object_store_public_endpoint: str = ""
    stp_v2_object_store_access_key: str = ""
    stp_v2_object_store_secret_key: str = ""
    stp_v2_object_store_secure: bool = False
    stp_v2_object_store_region: str = "us-east-1"
    stp_v2_object_store_presign_ttl_seconds: int = Field(default=900, ge=60, le=3600)
    stp_v2_object_store_max_upload_bytes: int = Field(
        default=4294967296,
        ge=1024,
    )
    stp_v2_object_store_bucket_firmware: str = "stp-firmware"
    stp_v2_object_store_bucket_tools: str = "stp-tools"
    stp_v2_object_store_bucket_evidence: str = "stp-evidence"
    stp_v2_object_store_bucket_custom_artifacts: str = "stp-custom-artifacts"
    stp_v2_object_store_custom_ttl_days: int = Field(default=14, ge=1, le=365)

    @property
    def effective_public_endpoint(self) -> str:
        """供 Agent / 浏览器直连签名的对外端点（未显式配置时回退至内部端点）。"""
        return self.stp_v2_object_store_public_endpoint.strip() or self.stp_v2_object_store_endpoint.strip()

    @property
    def managed_buckets(self) -> tuple[str, ...]:
        return (
            self.stp_v2_object_store_bucket_firmware,
            self.stp_v2_object_store_bucket_tools,
            self.stp_v2_object_store_bucket_evidence,
            self.stp_v2_object_store_bucket_custom_artifacts,
        )


class TelemetryAdmissionV2Settings(DomainSettings):
    """V2 心跳 KV 卸载与零同步 RPC 纯异步准入配置（ADR-0074 D3 & D4）。"""

    stp_v2_telemetry_kv_enabled: bool = False
    stp_v2_telemetry_pg_fallback_interval_seconds: int = Field(
        default=240,
        ge=30,
        le=3600,
    )
    stp_v2_admission_enabled: bool = False
    stp_v2_admission_wall_budget_seconds: float = Field(
        default=15.0,
        ge=1.0,
        le=120.0,
    )
    stp_v2_host_capability_max_age_seconds: int = Field(
        default=180,
        ge=15,
        le=3600,
    )


class RealtimeV2Settings(DomainSettings):
    """V2 FastAPI 原生 WebSocket / SSE 增量推流与 NATS EventHub 配置（ADR-0078 D2）。"""

    stp_v2_ws_enabled: bool = False
    stp_v2_ws_heartbeat_seconds: int = Field(default=25, ge=5, le=300)
    stp_v2_ws_max_rooms_per_conn: int = Field(default=32, ge=1, le=256)
    stp_v2_ws_send_queue_size: int = Field(default=256, ge=16, le=4096)
    stp_v2_ws_subject_prefix: str = "stp.ui"


class LogFunnelV2Settings(DomainSettings):
    """V2 实时日志漏斗控制面消费器配置（ADR-0076 D3）。"""

    stp_v2_log_funnel_enabled: bool = False
    stp_v2_log_funnel_consumer_name: str = "v2-cp-log-funnel"
    stp_v2_log_funnel_batch_size: int = Field(default=16, ge=1, le=256)
    stp_v2_log_funnel_ack_wait_seconds: int = Field(default=60, ge=10, le=600)
    stp_v2_log_funnel_grant_ttl_seconds: int = Field(default=900, ge=60, le=3600)


class DeliveryV2ExportSettings(DomainSettings):
    """V2 B 段 15.4/8.31 同机本盘受控导出编排配置（ADR-0076 D4 / ADR-0077 D3）。"""

    stp_v2_delivery_exporter_token: str = ""
    stp_v2_delivery_export_vendor_prefix: str = "/home/jxtinno"
    stp_v2_delivery_export_presign_ttl_seconds: int = Field(default=900, ge=60, le=3600)
    stp_v2_delivery_export_claim_ttl_seconds: int = Field(default=1800, ge=60, le=86400)
    stp_v2_delivery_export_subject: str = "stp.jobs.delivery.export"


@lru_cache(maxsize=1)
def get_nats_settings() -> NatsSettings:
    return NatsSettings()


@lru_cache(maxsize=1)
def get_object_store_settings() -> ObjectStoreSettings:
    return ObjectStoreSettings()


@lru_cache(maxsize=1)
def get_telemetry_admission_v2_settings() -> TelemetryAdmissionV2Settings:
    return TelemetryAdmissionV2Settings()


@lru_cache(maxsize=1)
def get_realtime_v2_settings() -> RealtimeV2Settings:
    return RealtimeV2Settings()


@lru_cache(maxsize=1)
def get_log_funnel_v2_settings() -> LogFunnelV2Settings:
    return LogFunnelV2Settings()


@lru_cache(maxsize=1)
def get_delivery_v2_export_settings() -> DeliveryV2ExportSettings:
    return DeliveryV2ExportSettings()


def reset_v2_infra_settings_cache() -> None:
    get_nats_settings.cache_clear()
    get_object_store_settings.cache_clear()
    get_telemetry_admission_v2_settings.cache_clear()
    get_realtime_v2_settings.cache_clear()
    get_log_funnel_v2_settings.cache_clear()
    get_delivery_v2_export_settings.cache_clear()
