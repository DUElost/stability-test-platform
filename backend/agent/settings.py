"""Agent 侧分域 Settings（ADR-0042：租约、磁盘/归档、心跳/协调/注册）。

与后端 `backend/core/settings/` 的分域 Settings **同口径**，但**自包含**：
Agent 进程不一定携带/安装 `backend.core`（见 `backend/agent/aee/reconciler.py`
的说明），因此本模块只依赖 `pydantic-settings`，不 import 后端包。

口径（ADR-0042 v1.0）：

1. **只读 `os.environ`（`env_file=None`）**：Agent 侧 `.env` 的加载与优先级由
   安装布局 + `main._reload_runtime_env()` 决定，本层不引入第二个来源解析器；
2. **名字不变**：字段名 snake_case ↔ 既有 env 名大写（`AGENT_LEASE_TTL` →
   `agent_lease_ttl`），不改名、不加前缀；
3. **热更新**：`reload_config` 路径重读 `.env` 后必须调用
   :func:`reset_agent_settings_caches`，否则缓存吞掉新值；
4. **凭据不入表**：`AGENT_SECRET` 等凭据保持裸读（本层只承载可调旋钮）。
"""

from __future__ import annotations

import logging
import math
from functools import lru_cache

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .xhci_auto_rebind import parse_host_whitelist

logger = logging.getLogger(__name__)


def _tolerant_pct(raw: object, default: float, name: str) -> float:
    """宽容百分比解析（#1710 语义）：缺失/非法/非有限/越界 → 默认值 + WARNING。"""
    text = str(raw).strip() if raw is not None else ""
    if not text:
        return default
    try:
        value = float(text)
    except (TypeError, ValueError):
        logger.warning("invalid %s=%r; using default %.1f", name, text, default)
        return default
    if not math.isfinite(value) or not 0.0 <= value <= 100.0:
        logger.warning("out-of-range %s=%r; using default %.1f", name, text, default)
        return default
    return value


def _tolerant_positive_int(raw: object, default: int, name: str) -> int:
    """宽容正整数解析：缺失/非法/非正 → 默认值 + WARNING。"""
    text = str(raw).strip() if raw is not None else ""
    if not text:
        return default
    try:
        value = int(text)
    except (TypeError, ValueError):
        logger.warning("invalid %s=%r; using default %d", name, text, default)
        return default
    if value <= 0:
        logger.warning("non-positive %s=%r; using default %d", name, text, default)
        return default
    return value


def _tolerant_seconds(raw: object, default: float, name: str) -> float:
    """宽容秒数解析（只要求有限；0/负值由调用点语义决定，不在此拦截）。"""
    text = str(raw).strip() if raw is not None else ""
    if not text:
        return default
    try:
        value = float(text)
    except (TypeError, ValueError):
        logger.warning("invalid %s=%r; using default %.1f", name, text, default)
        return default
    if not math.isfinite(value):
        logger.warning("non-finite %s=%r; using default %.1f", name, text, default)
        return default
    return value


# #2086：节奏类旋钮的下限（秒）。这些值直接喂 `Event.wait(...)`，0/负值 = 空转。
_MIN_PACING_SECONDS = 1.0


def _clamp_positive_seconds(
    raw: object, name: str, floor: float = _MIN_PACING_SECONDS,
) -> object:
    """#2086：节奏旋钮的非正值钳到 ``floor`` + WARNING（0/负值 = 忙循环）。

    与宽容组（``_tolerant_*``）的分工：宽容组是「非法即回落默认」；本函数**保持
    类型严格性**——非数值原样返回、仍由 pydantic 抛 ``ValidationError``（与迁移前
    ``float(os.getenv(...))`` 的失败面等价，ADR-0042 等价性原则），只收掉
    「数值合法但语义非法」的 0/负值。
    """
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return raw
    if value < floor:
        logger.warning(
            "non-positive %s=%r; clamped to %.1fs (#2086: 0 = busy loop)",
            name, raw, floor,
        )
        return floor
    return value


class DiskArchiveSettings(BaseSettings):
    """磁盘监控与日志归档域（ADR-0042 P2 #2）。

    **失败形态与迁移前逐旋钮对齐**（等价性优先）：

    - `STP_HDD_SPILL_CRITICAL_PCT` / `_CRITICAL_BATCH` / `_CATCHUP_INTERVAL`：
      迁移前是**宽容解析**（#1710：非法值只告警并回落默认，不得拖垮 Agent 启动）
      → `mode="before"` validator 保留同一语义与告警文案；
    - 其余五个：迁移前 `float(os.getenv(..., "…"))` 直转（非法值启动即失败）
      → 保持严格类型（pydantic `ValidationError` 即等价的失败面）。
    """

    model_config = SettingsConfigDict(
        env_file=None,       # 硬约束：不引入第二个 dotenv 来源
        extra="ignore",      # 非本域变量不参与校验
        case_sensitive=False,
    )

    # ── 宽容组（#1710 / #741 / #1522）──
    stp_hdd_spill_critical_pct: float = 98.0
    stp_hdd_spill_critical_batch: int = 100
    stp_hdd_spill_catchup_interval: float = 30.0

    # ── 严格组（main.py 直转）──
    stp_local_disk_monitor_interval_seconds: float = 300.0
    stp_local_disk_spill_threshold: float = 80.0
    stp_local_disk_spill_target: float = 70.0
    stp_log_archive_interval_seconds: float = 3600.0
    stp_log_archive_grace_seconds: float = 1800.0

    @field_validator("stp_hdd_spill_critical_pct", mode="before")
    @classmethod
    def _v_critical_pct(cls, value: object) -> float:
        return _tolerant_pct(value, 98.0, "STP_HDD_SPILL_CRITICAL_PCT")

    @field_validator("stp_hdd_spill_critical_batch", mode="before")
    @classmethod
    def _v_critical_batch(cls, value: object) -> int:
        return _tolerant_positive_int(value, 100, "STP_HDD_SPILL_CRITICAL_BATCH")

    @field_validator("stp_hdd_spill_catchup_interval", mode="before")
    @classmethod
    def _v_catchup(cls, value: object) -> float:
        return _tolerant_seconds(value, 30.0, "STP_HDD_SPILL_CATCHUP_INTERVAL")


class LeaseSettings(BaseSettings):
    """租约续期域旋钮（env 名 = 字段名大写）。

    ``agent_lock_renewal_interval`` 是节奏旋钮（0 = 忙循环）→ #2086 在
    Settings 层统一做正数下界钳制（非数值仍严格失败，见 :func:`_clamp_positive_seconds`）。
    """

    model_config = SettingsConfigDict(
        env_file=None,       # 硬约束：不引入第二个 dotenv 来源
        extra="ignore",      # 非本域变量不参与校验
        case_sensitive=False,
    )

    # 续期请求的 HTTP 重试（原实现 `max(int(...), 1)`，钳制留在调用点）
    agent_post_retries: int = 3
    agent_post_retry_base_delay: float = 1
    # 续租线程节奏（秒）
    agent_lock_renewal_interval: int = 60
    # 单次续期请求覆盖的 job 分块大小（原实现 `max(int(...), 1)`）
    agent_lease_extend_batch_chunk: int = 100
    # 租约 TTL（秒）：默认对齐后端 lease_manager.py:_DEFAULT_LEASE_SECONDS = 600
    agent_lease_ttl: int = 600

    @field_validator("agent_lock_renewal_interval", mode="before")
    @classmethod
    def _v_positive_pacing(cls, value: object, info) -> object:
        return _clamp_positive_seconds(value, info.field_name.upper())


class HeartbeatSettings(BaseSettings):
    """心跳与协调域（ADR-0042 P2 #3）：`heartbeat_thread` + `coordinator`。

    **失败形态与迁移前逐旋钮对齐**（等价性优先）：全部旋钮迁移前都是
    `float(...)`/`int(...)` 直转（非法值启动即失败）→ 保持严格类型
    （pydantic `ValidationError` 即等价的失败面）。

    #2086 例外：四个**节奏**旋钮（`COORDINATOR_HEARTBEAT_INTERVAL` /
    `STP_HEARTBEAT_INTERVAL_MIN` / `_MAX` / `STP_ADB_REPAIR_COOLDOWN_SECONDS`）
    的非正值钳到下限 + WARNING——它们直接喂 `Event.wait(...)`，0/负值是忙循环；
    非数值仍严格失败（见 :func:`_clamp_positive_seconds`）。

    字符串旋钮 `STP_ADB_AUTO_REPAIR` 迁移前是字符串比较，走**派生值**保留
    精确语义（见 :meth:`adb_auto_repair_enabled`）。
    """

    model_config = SettingsConfigDict(
        env_file=None,       # 硬约束：不引入第二个 dotenv 来源
        extra="ignore",      # 非本域变量不参与校验
        case_sensitive=False,
    )

    # ── coordinator：coordinator-heartbeat 周期与投影防御上限（#1014）──
    coordinator_heartbeat_interval: float = 30
    coordinator_max_plan_run_hosts: int = 200

    # ── heartbeat_thread：周期钳制区间（对控制面 hint 生效，ADR-0026 P0）──
    stp_heartbeat_interval_min: float = 10
    stp_heartbeat_interval_max: float = 120

    # ── heartbeat_thread：多 ADB server 冲突自动修复（#160）──
    stp_adb_auto_repair: str = "0"
    stp_adb_repair_cooldown_seconds: float = 300

    # ── heartbeat_thread：xHCI 空树自动 unbind/rebind（#2972）──
    # 仅精确 "1" 启用；空白名单 = 无人放行（须逐台写入 host id）
    stp_xhci_auto_rebind: str = "0"
    stp_xhci_auto_rebind_hosts: str = ""

    # ── heartbeat_thread：批量 adb offline 自愈重连（#2754 自愈半边）──
    # 仅精确 "1" 启用（同 stp_adb_auto_repair 的显式 opt-in 语义）
    stp_adb_reconnect_auto: str = "0"
    stp_adb_reconnect_cooldown_seconds: float = 600

    # ── heartbeat_thread：设备 /data 容量低频采样（#2757）──
    # 0/负 = 关闭（刻意不进 _v_positive_pacing 钳制——「关」是合法档位而非非法值）
    stp_device_disk_sample_interval_seconds: float = 300

    # ── heartbeat_thread：设备慢指标（电量/温度/版本/网络延迟）低频采样窗口 ──
    # 在线态（adb devices + echo 连通性）不受此旋钮影响，始终每拍上报。
    # 与 disk 旋钮不同：**0/负 = 不节流（回退每拍采集，改造前行为）**——慢指标
    # 是页面必采项，不存在「关掉」档；「不节流」才是非法值之外的安全回退。
    # 刻意不进 _v_positive_pacing 钳制（0 是合法语义）。强制采样不受窗口约束：
    # 新设备首见 / 断线恢复首拍 / settings 不可用（#2279）时始终每拍采。
    stp_device_info_sample_interval_seconds: float = 1800

    @field_validator(
        "coordinator_heartbeat_interval",
        "stp_heartbeat_interval_min",
        "stp_heartbeat_interval_max",
        "stp_adb_repair_cooldown_seconds",
        "stp_adb_reconnect_cooldown_seconds",
        mode="before",
    )
    @classmethod
    def _v_positive_pacing(cls, value: object, info) -> object:
        """#2086：节奏旋钮正数下界（0/负值 → 下限 + WARNING）。"""
        return _clamp_positive_seconds(value, info.field_name.upper())

    @property
    def adb_reconnect_auto_enabled(self) -> bool:
        """#2754 自愈半边：仅精确 `"1"` 视为启用（同 `adb_auto_repair_enabled`）。"""
        return self.stp_adb_reconnect_auto == "1"

    @property
    def adb_auto_repair_enabled(self) -> bool:
        """迁移前语义：仅精确 `"1"` 视为启用（同 auth 域 `cookie_secure_enabled`）。"""
        return self.stp_adb_auto_repair == "1"

    @property
    def xhci_auto_rebind_enabled(self) -> bool:
        """#2972：仅精确 `"1"` 启用 xHCI 自动 rebind。"""
        return self.stp_xhci_auto_rebind == "1"

    @property
    def xhci_auto_rebind_hosts(self) -> frozenset[str]:
        """#2972：白名单 host id；空集 = 无人放行。"""
        return parse_host_whitelist(self.stp_xhci_auto_rebind_hosts)

    @model_validator(mode="after")
    def _warn_inverted_interval_clamp(self) -> "HeartbeatSettings":
        """min > max 时只告警、不改值（迁移前是静默把 hint 全压到 min）。"""
        if self.stp_heartbeat_interval_min > self.stp_heartbeat_interval_max:
            logger.warning(
                "inverted STP_HEARTBEAT_INTERVAL_MIN=%s > MAX=%s; "
                "server hint 将被恒压到 min",
                self.stp_heartbeat_interval_min,
                self.stp_heartbeat_interval_max,
            )
        return self


class RegistrationSettings(BaseSettings):
    """自动注册域（ADR-0042 P2 #3）：`main.py` 启动期 `AUTO_REGISTER_HOST`。

    失败形态与迁移前对齐：`int(...)`/`float(...)` 直转保持严格类型。
    """

    model_config = SettingsConfigDict(
        env_file=None,       # 硬约束：不引入第二个 dotenv 来源
        extra="ignore",      # 非本域变量不参与校验
        case_sensitive=False,
    )

    auto_register_host: str = "false"
    auto_register_max_retries: int = 0  # 0 = infinite
    auto_register_retry_delay: float = 10

    @property
    def auto_register_enabled(self) -> bool:
        """迁移前语义：`os.getenv(..., "false").lower() == "true"`。"""
        return self.auto_register_host.lower() == "true"


class FirmwareCacheSettings(BaseSettings):
    """固件本地缓存域旋钮（ADR-0064 D2 #3，全部 9 个 ``STP_FIRMWARE_*`` Agent 键）。

    路径类缺省为空串：运行时由 ``firmware_cache`` 派生
    ``{AGENT_INSTALL_DIR}/firmware_cache`` 与 AEE 同级 ``stp_firmware_cache``。
    """

    model_config = SettingsConfigDict(
        env_file=None,
        extra="ignore",
        case_sensitive=False,
    )

    stp_firmware_cache_dir: str = ""
    stp_firmware_cache_fallback_dir: str = ""
    stp_firmware_cache_reserve_gb: float = 20.0
    stp_firmware_cache_max_gb: float = 60.0
    stp_firmware_cache_max_pct: float = 30.0
    stp_firmware_cache_ttl_days: float = 14.0
    stp_firmware_cache_cleanup_interval_seconds: float = 21600.0
    stp_firmware_transfer_permit_wait_timeout_seconds: float = 3600.0
    stp_firmware_transfer_unreachable_timeout_seconds: float = 300.0

    @field_validator("stp_firmware_cache_reserve_gb", mode="before")
    @classmethod
    def _v_reserve_gb(cls, value: object) -> float:
        return _tolerant_seconds(value, 20.0, "STP_FIRMWARE_CACHE_RESERVE_GB")

    @field_validator("stp_firmware_cache_max_gb", mode="before")
    @classmethod
    def _v_max_gb(cls, value: object) -> float:
        return _tolerant_seconds(value, 60.0, "STP_FIRMWARE_CACHE_MAX_GB")

    @field_validator("stp_firmware_cache_max_pct", mode="before")
    @classmethod
    def _v_max_pct(cls, value: object) -> float:
        return _tolerant_pct(value, 30.0, "STP_FIRMWARE_CACHE_MAX_PCT")

    @field_validator("stp_firmware_cache_ttl_days", mode="before")
    @classmethod
    def _v_ttl_days(cls, value: object) -> float:
        return _tolerant_seconds(value, 14.0, "STP_FIRMWARE_CACHE_TTL_DAYS")

    @field_validator("stp_firmware_cache_cleanup_interval_seconds", mode="before")
    @classmethod
    def _v_cleanup_interval(cls, value: object) -> object:
        return _clamp_positive_seconds(
            value, "STP_FIRMWARE_CACHE_CLEANUP_INTERVAL_SECONDS", floor=60.0
        )

    @field_validator("stp_firmware_transfer_permit_wait_timeout_seconds", mode="before")
    @classmethod
    def _v_permit_wait(cls, value: object) -> object:
        return _clamp_positive_seconds(
            value, "STP_FIRMWARE_TRANSFER_PERMIT_WAIT_TIMEOUT_SECONDS"
        )

    @field_validator(
        "stp_firmware_transfer_unreachable_timeout_seconds", mode="before"
    )
    @classmethod
    def _v_permit_unreachable(cls, value: object) -> object:
        return _clamp_positive_seconds(
            value, "STP_FIRMWARE_TRANSFER_UNREACHABLE_TIMEOUT_SECONDS"
        )


class UsbNetSettings(BaseSettings):
    """USB 反向供网 Agent 侧域旋钮（ADR-0066 D5 / D6.1 / #4212 B13-U4）。

    ``STP_USB_NET_ENABLED`` 缺省为 ``false``；即使设为 ``true``，仍必须通过 root 属主
    ``/etc/stp-usbnet.conf``（``stp-agent-priv usbnet-status`` 退出码 0）才会宣布 ``usb_net``。
    """

    model_config = SettingsConfigDict(
        env_file=None,
        extra="ignore",
        case_sensitive=False,
    )

    stp_usb_net_enabled: bool = False
    stp_usb_net_priv_bin: str = "/usr/local/sbin/stp-agent-priv"
    stp_usb_net_ledger_path: str = ""
    stp_usb_net_dns_probe_host: str = "www.baidu.com"
    stp_usb_net_http_probe_url: str = "http://connect.rom.miui.com/generate_204"
    stp_usb_net_probe_timeout_seconds: int = 5
    stp_usb_net_adb_reconnect_timeout_seconds: int = 20
    stp_usb_net_grant_renew_margin_seconds: int = 180
    stp_usb_net_heal_max_failures: int = 3
    stp_usb_net_heal_backoff_base_seconds: float = 10.0

    @field_validator("stp_usb_net_enabled", mode="before")
    @classmethod
    def _v_usb_net_enabled(cls, value: object) -> bool:
        if isinstance(value, bool):
            return value
        if value is None:
            return False
        text = str(value).strip().lower()
        if not text:
            return False
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off"):
            return False
        logger.warning("invalid STP_USB_NET_ENABLED=%r; defaulting to False", value)
        return False

    @field_validator("stp_usb_net_probe_timeout_seconds", mode="before")
    @classmethod
    def _v_probe_timeout(cls, value: object) -> int:
        parsed = _tolerant_seconds(value, 5.0, "STP_USB_NET_PROBE_TIMEOUT_SECONDS")
        return max(1, int(parsed))

    @field_validator("stp_usb_net_adb_reconnect_timeout_seconds", mode="before")
    @classmethod
    def _v_adb_timeout(cls, value: object) -> int:
        parsed = _tolerant_seconds(
            value, 20.0, "STP_USB_NET_ADB_RECONNECT_TIMEOUT_SECONDS"
        )
        return max(5, int(parsed))

    @field_validator("stp_usb_net_grant_renew_margin_seconds", mode="before")
    @classmethod
    def _v_renew_margin(cls, value: object) -> int:
        parsed = _tolerant_seconds(
            value, 180.0, "STP_USB_NET_GRANT_RENEW_MARGIN_SECONDS"
        )
        return max(30, int(parsed))

    @field_validator("stp_usb_net_heal_max_failures", mode="before")
    @classmethod
    def _v_heal_max(cls, value: object) -> int:
        parsed = _tolerant_seconds(value, 3.0, "STP_USB_NET_HEAL_MAX_FAILURES")
        return max(1, int(parsed))

    @field_validator("stp_usb_net_heal_backoff_base_seconds", mode="before")
    @classmethod
    def _v_heal_backoff(cls, value: object) -> object:
        return _clamp_positive_seconds(
            value, "STP_USB_NET_HEAL_BACKOFF_BASE_SECONDS", floor=1.0
        )


@lru_cache(maxsize=1)
def get_lease_settings() -> LeaseSettings:
    """取租约域 Settings（惰性 + 缓存；不读 `.env` 文件）。"""
    return LeaseSettings()


@lru_cache(maxsize=1)
def get_disk_archive_settings() -> DiskArchiveSettings:
    """取磁盘监控与日志归档域 Settings（惰性 + 缓存；不读 `.env` 文件）。"""
    return DiskArchiveSettings()


@lru_cache(maxsize=1)
def get_heartbeat_settings() -> HeartbeatSettings:
    """取心跳与协调域 Settings（惰性 + 缓存；不读 `.env` 文件）。"""
    return HeartbeatSettings()


@lru_cache(maxsize=1)
def get_registration_settings() -> RegistrationSettings:
    """取自动注册域 Settings（惰性 + 缓存；不读 `.env` 文件）。"""
    return RegistrationSettings()


@lru_cache(maxsize=1)
def get_firmware_cache_settings() -> FirmwareCacheSettings:
    """取固件本地缓存域 Settings（惰性 + 缓存；不读 `.env` 文件）。"""
    return FirmwareCacheSettings()


@lru_cache(maxsize=1)
def get_usb_net_settings() -> UsbNetSettings:
    """取 USB 反向供网域 Settings（惰性 + 缓存；不读 `.env` 文件）。"""
    return UsbNetSettings()


def reset_agent_settings_caches() -> None:
    """清 Agent 侧**全部** Settings 缓存（ADR-0042 P1 Note 预告的多域扩展）。

    调用点：`main.py` 的 `reload_config` 分支在 `_reload_runtime_env()` 之后
    （hot-update 改写 `.env` → 重读 → 清缓存 → 各域新值生效）。
    """
    get_lease_settings.cache_clear()
    get_disk_archive_settings.cache_clear()
    get_heartbeat_settings.cache_clear()
    get_registration_settings.cache_clear()
    get_firmware_cache_settings.cache_clear()
    get_usb_net_settings.cache_clear()
