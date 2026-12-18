// ─── 基础实体类型 ──────────────────────────────────────────────────────────────

// ADR-0021 hot-update gate: per-host snapshot of an active Job.
export interface HostActiveJob {
  id: number;
  plan_run_id?: number | null;
  plan_id?: number | null;
  device_id: number;
  status: string;
  started_at?: string | null;
  abort_pending?: boolean;  // v3: PlanRun.run_context 含 abort_requested
}

export interface Host {
  id: string;
  name?: string | null;
  ip?: string | null;
  ssh_port?: number;
  ssh_user: string | null;
  /** 认证方式（password | key）；密钥路径/密文不下发 */
  ssh_auth_type?: string | null;
  status: 'ONLINE' | 'OFFLINE' | 'DEGRADED';
  watcher_admin_active?: boolean;
  last_heartbeat: string | null;
  extra: Record<string, unknown>;
  mount_status: Record<string, unknown>;
  /** #496 / #4117 Q4：列表投影（projection=list）裁剪完整挂载明细后的轻量摘要标量 */
  mount_anomaly?: boolean;
  mount_count?: number;
  mount_failed_count?: number;
  capacity?: {
    active_jobs: number;
    active_devices: number;
    online_healthy_devices: number;
    /** 空闲设备槽位（未叠加健康门限） */
    available_slots?: number;
    /** 剩余可派发槽位（= min(available_slots, health_limit)，心跳数据） */
    effective_slots?: number;
    /**
     * lsusb 枚举到的疑似 Android 设备数（物理 USB 侧对照值，仅供观测对比）。
     * null/undefined = 未采集到（lsusb 缺失或失败），区别于 0。
     */
    usb_device_count?: number | null;
    /** sysfs 暴露 ADB 接口（ff:42）的 USB 设备数（L2/L4 分诊） */
    adb_interface_count?: number | null;
    /** adb devices 按 state 分桶计数（L3 分诊） */
    adb_state_counts?: {
      device?: number;
      offline?: number;
      unauthorized?: number;
      other?: number;
    } | null;
    /** 内核 USB 日志通道可读性（ok / unavailable / unknown） */
    usb_kernel_log?: 'ok' | 'unavailable' | 'unknown' | null;
    /** S1：零权限 sysfs 级联 Hub 拓扑与半枚举（无驱动）Hub 计数 */
    usb_hub_topology?: {
      cascade_hubs: number;
      unbound_hubs: number;
      unbound_idle_bus_hubs: number;
    } | null;
    /** S1：最近 1 小时滑动窗内的内核 USB 错误数值计数 */
    usb_kernel_errors_1h?: {
      link_errors: number;
      cable_suspect: number;
      disconnects: number;
      resets: number;
      enum_errors: number;
      hub_port_errors: number;
    } | null;
    /** 零权限 sysfs USB 主控与端口硬件异常体检（区分真实主控/端口故障与正常空柜） */
    usb_controller_health?: {
      unbound_xhci_controllers: number;
      disabled_root_ports: number;
      disabled_hub_ports: number;
      over_current_ports: number;
      stuck_default_ports: number;
    } | null;
    /** VBUS 槽位在位映射：{ serial: [hub:port, vid:pid | null] } */
    usb_power_slots?: Record<string, [string, string | null]> | null;
  };
  health?: {
    status: 'HEALTHY' | 'DEGRADED' | 'UNSCHEDULABLE';
    reasons: string[];
    cpu_load: number;
    ram_usage: number;
    disk_usage: number | null;
    mount_ok: boolean;
    adb_ok: boolean;
  };
  /** #2983 / S1：控制面 SSH 拓扑对账探针摘要 */
  health_probe?: {
    checked_at?: string;
    verdict?: string;
    signals?: string[];
    topology?: string;
    recent_verdicts?: string[];
    strike_open?: boolean;
    strike_need?: number;
    uhubctl_status?: 'ok' | 'unavailable' | 'skipped_unbound_hub' | 'timeout' | 'error' | string;
    powered_off_ports?: string[];
  } | null;
  /** #2972 / S4：Agent 侧 USB/ADB 自愈与持久化熔断状态 */
  self_heal?: {
    state?: 'idle' | 'healing' | 'recovered' | 'hardware_suspect' | 'need_human' | string;
    fuse_open?: boolean;
    fuse_reason?: string | null;
    xhci?: {
      state?: string;
      fuse_open?: boolean;
      fuse_reason?: string | null;
      boot_attempts?: number;
      window_attempts?: number;
      episode_failures?: number;
      last_action_at?: string | null;
      last_marker?: string | null;
    };
    adb_reconnect?: {
      state?: string;
      fuse_open?: boolean;
      fuse_reason?: string | null;
      boot_attempts?: number;
      window_attempts?: number;
      episode_failures?: number;
      last_action_at?: string | null;
      last_marker?: string | null;
    };
  } | null;
  // ADR-0021 hot-update gate — populated only on GET /hosts/{id}.
  active_job_count?: number;
  active_jobs?: HostActiveJob[];
  // ssh-keyscan result on create/update ("ok" | "failed: <reason>" | null).
  host_key_trust?: string | null;
  /** 与 ONLINE/OFFLINE 正交：曾安装 / 有过心跳 / agent_version */
  agent_installed?: boolean;
  agent_installed_at?: string | null;
  agent_protocol_version?: string | null;
  agent_code_revision?: string | null;
  /** ADR-0040 D2/P2：Agent 上报的部署身份（内容一致性比对源） */
  agent_artifact_digest?: string | null;
  /** @deprecated ADR-0040 D8 R4：host-resources 层退役，后端不再写入（仅回显存量值），随删列迁移移除 */
  agent_resources_digest?: string | null;
  expected_code_revision?: string | null;
  agent_code_deployed?: string | null;
  agent_code_deployed_at?: string | null;
  agent_code_sync_status?: 'unknown' | 'matched' | 'drift' | 'pending';
  /** ADR-0038 D6-(a)：身份当前值（换机 = 同 IP 同 id，unretire 恢复） */
  boot_id?: string | null;
  agent_instance_id?: string | null;
  /** ADR-0038 D1/D4：退役生命周期（retired_at 非空即退役，与 status 正交） */
  retired_at?: string | null;
  retired_by?: string | null;
  retire_reason?: string | null;
  /** 「已退役但仍在心跳」单次告警的去重时间戳 */
  retire_alerted_at?: string | null;
  /** ADR-0038 v0.3 D9：设备面意图（空置 / 人工清空）——置位后设备面告警豁免，清除即解除 */
  emptied_at?: string | null;
  emptied_by?: string | null;
  emptied_reason?: string | null;
  /** 台账在册（未退役）设备数与最近活跃时间（用于按 72h 窗口区分长期空置主机与近期失联空树主机） */
  ledger_device_count?: number | null;
  ledger_latest_seen_at?: string | null;
  /** Agent 心跳宣告能力矩阵与按能力聚合摘要（B17-U2 / #4392） */
  agent_capabilities?: string[];
  capabilities?: Record<string, HostCapabilitySummary>;
}

export interface HostCapabilitySummary {
  capability_id: string;
  target_state: string;
  convergence_stage: string;
  reported: boolean;
  ready: boolean;
  missing_count: number;
  confirmed_at?: string | null;
}

export type HostCapabilityTargetState = 'enabled' | 'disabled' | 'unconfigured';

export interface HostCapabilityStatus {
  capability_id: string;
  display_name: string;
  target_state: HostCapabilityTargetState;
  convergence_stage: string;
  reported: boolean;
  ready: boolean;
  policy_version: number;
  allowed_usb_ports?: string[] | null;
  allowed_egresses?: string[] | null;
  usbnet_max_devices?: number | null;
  egress_profiles?: Record<string, unknown> | null;
  target_digest?: string | null;
  current_digest?: string | null;
  target_version?: string | null;
  current_version?: string | null;
  missing_items: string[];
  rollback_available: boolean;
  rollback_snapshot_digest?: string | null;
  verify_pubkey_configured: boolean;
  last_error?: string | null;
  last_converged_at?: string | null;
  confirmed_at?: string | null;
  confirmed_instance_id?: string | null;
  updated_by?: string | null;
  updated_at?: string | null;
}

export interface HostCapabilitiesMatrix {
  host_id: string;
  agent_capabilities: string[];
  capabilities: HostCapabilityStatus[];
  active_console_run_id?: string | null;
  active_room?: string | null;
}

export interface HostCapabilityOutcome {
  capability_id: string;
  target_state: string;
  status: string;
  error_code?: string | null;
  missing_items: string[];
  message?: string | null;
}

export interface HostCapabilityPolicyPutPayload {
  target_state: HostCapabilityTargetState;
  allowed_usb_ports?: string[] | null;
  allowed_egresses?: string[] | null;
  usbnet_max_devices?: number | null;
  egress_profiles?: Record<string, unknown> | null;
}

export interface HostCapabilitiesConvergePayload {
  capabilities?: string[];
  dry_run?: boolean;
  abort_running_jobs?: boolean;
}

export interface HostCapabilityRollbackPayload {
  reason?: string;
  target_wrapper_capabilities?: string[];
}

/** #496 / #4117 B2-2：`GET /hosts/facets` 10 项全局计数模型。 */
export interface HostFacets {
  all: number;
  online: number;
  degraded: number;
  offline: number;
  usb_anomaly: number;
  upgrade_pending: number;
  health_anomaly: number;
  mount_anomaly: number;
  aligned_agent_count: number;
  trackable_agent_count: number;
}

export type HostListSortBy =
  | 'default'
  | 'priority'
  | 'id'
  | 'name'
  | 'devices'
  | 'cpu'
  | 'ram'
  | 'disk'
  | 'heartbeat';

export type HostListSortDir = 'asc' | 'desc';

export type HostSyncQueryFilter =
  | 'upgrade_pending'
  | 'drift'
  | 'matched'
  | 'pending'
  | 'unknown';

export interface HostFilterQueryParams {
  include_retired?: boolean;
  status?: 'ONLINE' | 'DEGRADED' | 'OFFLINE' | string;
  health_status?: 'HEALTHY' | 'DEGRADED' | 'UNSCHEDULABLE' | 'unhealthy' | string;
  sync_status?: HostSyncQueryFilter | string;
  usb_anomaly?: boolean;
  mount_anomaly?: boolean;
  q?: string;
}

export interface HostListPageQueryParams extends HostFilterQueryParams {
  skip?: number;
  limit?: number;
  sort_by?: HostListSortBy;
  sort_dir?: HostListSortDir;
  projection?: 'full' | 'list';
  snapshot_id?: string;
}

export type HostSelectionPreviewRequest = HostFilterQueryParams;

/** #496 / #4117 B2-2：`POST /hosts/selection-preview` 跨页选择预览响应模型。 */
export interface HostSelectionPreview {
  total_matched: number;
  host_ids: string[];
  online_count: number;
  offline_count: number;
  degraded_count: number;
  retired_count: number;
  first_install_count: number;
  reinstall_count: number;
  hot_update_count: number;
  flash_prereqs_count: number;
}

// ─── 脚本在位矩阵（#2958 第五道闸） ────────────────────────────────────────────

/**
 * 闭词表六态（与后端 `services.script_presence.PRESENCE_STATES` 同形）：
 * `present` 在位；`missing` 文件缺失 / `mismatch` 内容不符 → **缺口**（等价告警口径）；
 * `unknown` agent 不可达（既不是绿也不是缺口）；`n_a` 该机不会跑到；`maintenance` 维护窗内缺口。
 */
export type ScriptPresenceState =
  | 'present'
  | 'missing'
  | 'mismatch'
  | 'unknown'
  | 'n_a'
  | 'maintenance';

/** 按态计数：六态恒全（缺为 0），消费方不必补基线。 */
export interface ScriptPresenceCounts {
  present: number;
  missing: number;
  mismatch: number;
  unknown: number;
  n_a: number;
  maintenance: number;
}

/** 单个「host × 目标版本」的当前态（`items` 已过滤 `n_a`）。 */
export interface ScriptPresenceItem {
  name: string;
  version: string;
  state: ScriptPresenceState;
  detail: string;
}

/** `GET /script-presence/hosts/{host_id}`。 */
export interface HostScriptPresence {
  host_id: string;
  checked_at: string | null;
  sweep_id: string;
  counts: ScriptPresenceCounts;
  items: ScriptPresenceItem[];
}

/** `GET /script-presence/summary`（fleet 级聚合，**不含**逐台缺口名单）。 */
export interface ScriptPresenceSummary {
  counts: ScriptPresenceCounts;
  /** #3222：fleet 包模式分布（host.script_packages_mode 聚合；unknown = NULL 数） */
  fleet_packages: Record<string, number>;
  hosts_total: number;
  hosts_with_gap: number;
  full_versions: number;
  /**
   * 已 active 但**无任何 Plan 引用**的版本数（#3111）：进不了任何主机的可达集，
   * 账本一行都不写。读汇总时 `counts.missing/mismatch = 0` **只**覆盖 `full_versions`，
   * 不含它们——新合并、尚无 Plan 引用的脚本版本正落在这个盲区。
   */
  uncovered_active_versions: number;
  checked_at_min: string | null;
  checked_at_max: string | null;
  /** true = 最近一次完整 sweep 超过 48h 或无行——不得当绿读。 */
  stale: boolean;
}

/** `POST /script-presence/refresh?host_id=…`（单机按需重核）。 */
export interface ScriptPresenceRefreshResult {
  sweep_id: string;
  host_id: string;
  rows: number;
  counts: ScriptPresenceCounts;
}

/** `POST /devices/{deviceId}/leases/{leaseId}/release`（#3646，仅管理员；本单元无页面按钮）。 */
export interface DeviceLeaseReleaseRequest {
  reason: string;
}

export interface DeviceLeaseReleaseResult {
  lease_id: number;
  device_id: number;
  job_id: number;
  status: 'RELEASED';
}

/** ADR-0061 D5.7 / #3723 U6：人工放行原因类别（下拉固定四值）。 */
export type DeviceReturnOverrideReason =
  | 'flashed'
  | 'factory_reset'
  | 'manual_verified'
  | 'other';

export interface DeviceReturnOverrideRequest {
  families?: string[] | null;
  reason_category: DeviceReturnOverrideReason;
  evidence_ref: string;
  confirm_no_residual_flash_process?: boolean;
}

export interface DeviceReturnOverrideResult {
  device_id: number;
  families: string[];
  closed_count: number;
  debt_lease_released: boolean;
  open_debt_count: number;
}

export type DebtDischargeCapability =
  | 'auto_discharge'
  | 'disarm_only_unverified'
  | 'remediation_flash'
  | 'manual_override_only';

/** ADR-0061 D5.9 / #3723 U6 / #4406 U2：设备未关闭欠账条目（只读，后端不返回 evidence）。 */
export interface DeviceReturnDebtItem {
  id: number;
  family: string;
  source_kind: string;
  source_job_id?: number | null;
  cause: string;
  created_at: string;
  discharge_capability?: DebtDischargeCapability;
  discharge_blocker_reason?: string | null;
}

/** B16 W1-U4：单台设备的近期 PlanRun 历史条目（实时占用复用 jobs/active-by-device）。 */
export interface DeviceRecentRun {
  plan_run_id: number;
  root_plan_run_id: number;
  parent_plan_run_id: number | null;
  chain_role: string;
  plan_id: number;
  plan_name: string | null;
  is_generic_plan: boolean;
  project_key: string | null;
  specialty_key: string | null;
  build_version: string | null;
  run_status: string;
  run_type: string;
  started_at: string;
  ended_at: string | null;
  job_id: number | null;
  job_status: string | null;
  job_started_at: string | null;
  job_ended_at: string | null;
}

/** B16 W1-U4：GET /api/v1/devices/{device_id}/runs 响应模型。 */
export interface DeviceRecentRuns {
  device_id: number;
  serial: string;
  runs: DeviceRecentRun[];
}

export interface AgentReturnDischargeRequest {
  fencing_token: string;
  family_results: Record<string, Record<string, unknown>>;
}

export interface AgentReturnDischargeResult {
  device_id: number;
  discharged_families: string[];
  debt_lease_released: boolean;
  open_debt_count: number;
  fencing_token?: string | null;
}

export interface HeartbeatReturnDebt {
  device_id: number;
  serial: string;
  fencing_token: string;
  families: string[];
}


export interface Device {
  id: number;
  serial: string;
  /** 疑似占位序列号（后端按 is_placeholder_serial 计算，响应恒带；#2032 补齐） */
  serial_suspect?: boolean;
  model: string | null;
  product?: string | null;
  /** SoC platform (#73). Gates MTK-only subsystems such as the AEE Reconciler. */
  platform?: 'MTK' | 'UNISOC' | 'QCOM' | 'UNKNOWN' | null;
  host_id: string | number | null;
  /** ADR-0029：归属项目 key（F2 口径，后端不暴露数字 project_id） */
  project_key?: string | null;
  /** ADR-0029 v2.5：归属来源两态——mapped=型号有活跃成员行；unmapped=未映射 */
  attribution_source?: 'mapped' | 'unmapped' | null;
  status: 'ONLINE' | 'OFFLINE' | 'BUSY' | 'ERROR';
  last_seen: string | null;
  tags: string[];
  extra?: Record<string, unknown>;
  adb_state?: string | null;
  adb_connected?: boolean | null;
  battery_level?: number | null;
  battery_temp?: number | null;
  temperature?: number | null;
  /** #4468 / ADR-0079 D4：设备 USB 供电限流（mA）与供电类型 */
  usb_current_max_ma?: number | null;
  usb_power_type?: string | null;
  wifi_rssi?: number | null;
  wifi_ssid?: string | null;
  network_latency?: number | null;
  build_display_id?: string | null;
  cpu_usage?: number | null;
  mem_total?: number | null;
  mem_used?: number | null;
  disk_total?: number | null;
  disk_used?: number | null;
  /** ADR-0057 D1（#2962 B）：退役事实（null = 在役；心跳不改写，与 status 正交） */
  retired_at?: string | null;
  retired_by?: string | null;
  retire_reason?: string | null;
  /** #2962 A：陈旧度派生（OFFLINE 且 last_seen 早于 7 天/为空；后端现算不落库） */
  is_stale?: boolean;
  /** ADR-0057 E4：陈旧超过 30 天的退役建议（只提示，不动作） */
  retire_suggested?: boolean;
  /** ADR-0061 / #3723 U3: per-family return state */
  return_state?: Record<string, {
    state: string;
    source?: string;
    updated_at?: string;
    [key: string]: unknown;
  }> | null;
  /** ADR-0063 D7 / #3918：vbus 槽位 USB 在位（只有带槽位映射的主机上报；null = 无映射/未上报） */
  usb_presence?: DeviceUsbPresence | null;
  /** #3904 / #4185：当前 ACTIVE 租约类型（JOB / SCRIPT / MAINTENANCE；无租约为 null） */
  active_lease_type?: 'JOB' | 'SCRIPT' | 'MAINTENANCE' | string | null;
  /** #3904 / #4185：当前 ACTIVE 租约原因（如「归还欠账」/ manual_network_supply） */
  active_lease_reason?: string | null;
  /** B13-S2：当前未释放网络会话投影（区分 usb_net 与 wifi 图标及待清理状态） */
  active_network_type?: 'wifi' | 'usb_net' | string | null;
  active_network_status?: string | null;
  active_network_source?: string | null;
}

/** ADR-0063 D7：分类与后端共享契约 `backend/agent/contracts/usb_presence.py` 一致。 */
export type DeviceUsbPresenceState = 'powered_off' | 'adb_mode' | 'other' | 'absent';

export interface DeviceUsbPresence {
  /** `<hub_location>:<port>` */
  slot: string;
  /** sysfs `idVendor:idProduct`；口下没有设备时为 null */
  vid_pid: string | null;
  state: DeviceUsbPresenceState;
  /** 主机最近一次心跳时间 */
  reported_at: string | null;
  /** 主机当前在线；false 时在位数据可能过期 */
  host_online: boolean;
}

/** ADR-0057 D2（#2962 B）：批量退役逐台结果。 */
export interface DeviceRetireBatchResult {
  device_id: number;
  serial?: string | null;
  status: 'retired' | 'already_retired' | 'conflict' | 'not_found' | 'failed';
  error?: string | null;
}

export interface DeviceRetireBatchResponse {
  results: DeviceRetireBatchResult[];
  retired: number;
  already_retired: number;
  conflict: number;
  not_found: number;
  failed: number;
}

/** #3892：设备改绑请求体（目标主机 + 原因；响应为 Device）。 */
export interface DeviceRebindRequest {
  host_id: string;
  reason: string;
}

/** `POST /devices/bulk-swipe-trail` — 批量开关滑动留痕。 */
export interface BulkSwipeTrailResultItem {
  device_id: number;
  serial: string;
  status: 'ok' | 'failed' | 'skipped';
  error?: string | null;
}

export interface BulkSwipeTrailResult {
  enabled: boolean;
  ok: number;
  failed: number;
  skipped: number;
  results: BulkSwipeTrailResultItem[];
}

/** `POST /devices/bulk-skip-oobe` — 批量快捷跳过 OOBE（复用脚本库 oobe_skip）。 */
export interface BulkSkipOobeResultItem {
  device_id: number;
  serial: string;
  status: 'ok' | 'failed' | 'skipped';
  error?: string | null;
}

export interface BulkSkipOobeResult {
  script_version: string;
  ok: number;
  failed: number;
  skipped: number;
  results: BulkSkipOobeResultItem[];
}

/** `POST /devices/bulk-shutdown` — 批量快捷设备关机（`adb shell setprop sys.powerctl shutdown`）。 */
export interface BulkShutdownResultItem {
  device_id: number;
  serial: string;
  status: 'ok' | 'failed' | 'skipped';
  error?: string | null;
}

export interface BulkShutdownResult {
  ok: number;
  failed: number;
  skipped: number;
  results: BulkShutdownResultItem[];
}

/** `POST /devices/bulk-silence` — 批量静音 / 取消静音（复用脚本库 device_silence）。 */
export interface BulkSilenceResultItem {
  device_id: number;
  serial: string;
  status: 'ok' | 'failed' | 'skipped';
  error?: string | null;
}

export interface BulkSilenceResult {
  enabled: boolean;
  script_version: string;
  ok: number;
  failed: number;
  skipped: number;
  results: BulkSilenceResultItem[];
}

export type BulkUsbNetStatus =
  | 'enabled'
  | 'already_enabled'
  | 'disabled'
  | 'in_use'
  | 'skipped'
  | 'pending_cleanup'
  | 'failed';

/** `POST /devices/bulk-usb-net` — 批量开关 USB 供网。 */
export interface BulkUsbNetResultItem {
  device_id: number;
  serial: string;
  status: BulkUsbNetStatus;
  session_id?: number | null;
  assigned_ip?: string | null;
  error?: string | null;
  metrics?: Record<string, unknown> | null;
}

export interface BulkUsbNetResult {
  action: 'enable' | 'disable' | string;
  script_version: string;
  ok: number;
  already_enabled: number;
  in_use: number;
  pending_cleanup: number;
  skipped: number;
  failed: number;
  results: BulkUsbNetResultItem[];
}

/** #496 / #4117 B2-1：物理设备有界列表 DTO（`GET /devices?projection=list`）。 */
export interface DeviceListItem {
  id: number;
  serial: string;
  serial_suspect?: boolean;
  model: string | null;
  product?: string | null;
  platform?: 'MTK' | 'UNISOC' | 'QCOM' | 'UNKNOWN' | null;
  host_id: string | number | null;
  host_name?: string | null;
  project_key?: string | null;
  attribution_source?: 'mapped' | 'unmapped' | null;
  status: 'ONLINE' | 'OFFLINE' | 'BUSY' | 'ERROR';
  last_seen: string | null;
  tags: string[];
  /** #496 / #4117 Q2：列表投影因单行载荷预算发生截断时置 true，写标签前需按需拉取单机完整标签 */
  tags_truncated?: boolean;
  adb_state?: string | null;
  adb_connected?: boolean | null;
  battery_level?: number | null;
  battery_temp?: number | null;
  temperature?: number | null;
  /** #4468 / ADR-0079 D4：设备 USB 供电限流（mA）与供电类型 */
  usb_current_max_ma?: number | null;
  usb_power_type?: string | null;
  wifi_rssi?: number | null;
  wifi_ssid?: string | null;
  network_latency?: number | null;
  build_display_id?: string | null;
  disk_total?: number | null;
  disk_used?: number | null;
  retired_at?: string | null;
  retired_by?: string | null;
  retire_reason?: string | null;
  is_stale?: boolean;
  retire_suggested?: boolean;
  return_state?: Record<string, {
    state: string;
    source?: string;
    updated_at?: string;
    [key: string]: unknown;
  }> | null;
  usb_presence?: DeviceUsbPresence | null;
  /** #3904 / #4185：当前 ACTIVE 租约类型（JOB / SCRIPT / MAINTENANCE；无租约为 null） */
  active_lease_type?: 'JOB' | 'SCRIPT' | 'MAINTENANCE' | string | null;
  /** #3904 / #4185：当前 ACTIVE 租约原因（如「归还欠账」/ manual_network_supply） */
  active_lease_reason?: string | null;
  active_network_type?: 'wifi' | 'usb_net' | string | null;
  active_network_status?: string | null;
  active_network_source?: string | null;
}

export type DeviceListSortBy = 'serial' | 'host_id';
export type DeviceListSortDir = 'asc' | 'desc';

/** #496 / #4117 B2-1：物理设备列表与 Facets 共享筛选参数。 */
export interface DeviceFilterQueryParams {
  q?: string;
  status?: string;
  host_id?: string;
  model?: string;
  product?: string;
  version?: string;
  plan_run_id?: number;
  tags?: string;
  has_tags?: boolean;
  project_key?: string;
  unassigned?: boolean;
  include_stale?: boolean;
  include_retired?: boolean;
}

export interface DeviceListPageQueryParams extends DeviceFilterQueryParams {
  skip?: number;
  limit?: number;
  sort_by?: DeviceListSortBy;
  sort_dir?: DeviceListSortDir;
  projection?: 'full' | 'list';
}

export interface DeviceFacetStatusCounts {
  all: number;
  ONLINE: number;
  BUSY: number;
  OFFLINE: number;
  ERROR: number;
  need_attention: number;
  tagged: number;
}

export interface DeviceHostFacetOption {
  value: string;
  label: string;
}

export interface DevicePlanRunFacetOption {
  value: string;
  label: string;
}

export interface DeviceFacetOptions {
  hosts: DeviceHostFacetOption[];
  models: string[];
  products: string[];
  versions: string[];
  plan_runs?: DevicePlanRunFacetOption[];
}

/** `GET /devices/facets` 响应模型。 */
export interface DeviceFacets {
  status_counts: DeviceFacetStatusCounts;
  options: DeviceFacetOptions;
}

export type DeviceBulkPreviewAction =
  | 'tags'
  | 'assign_project'
  | 'swipe_trail'
  | 'skip_oobe'
  | 'shutdown'
  | 'silence'
  | 'retire'
  | 'unretire'
  | 'copy'
  | 'export';

/** `POST /devices/selection-preview` 请求体。 */
export interface DeviceSelectionPreviewRequest extends DeviceFilterQueryParams {
  action: DeviceBulkPreviewAction;
}

/** `POST /devices/selection-preview` 响应模型。 */
export interface DeviceSelectionPreview {
  action: DeviceBulkPreviewAction | string;
  total_matched: number;
  max_allowed: number | null;
  exceeds_limit: boolean;
  device_ids: number[];
  status_counts: DeviceFacetStatusCounts;
  affected_models: string[];
  devices_without_model_serials: string[];
  retired_count: number;
  active_count: number;
  stale_count: number;
}

export interface Task {
  id: number;
  name: string;
  type: string;
  template_id: number | null;
  params: Record<string, unknown>;
  pipeline_def?: Record<string, unknown> | null;
  target_device_id: number | null;
  status: 'PENDING' | 'QUEUED' | 'RUNNING' | 'COMPLETED' | 'FAILED' | 'CANCELED';
  priority: number;
  created_at: string;
  group_id?: string;
  is_distributed?: boolean;
  runs_count?: number;
}

export interface RunStep {
  id: number;
  run_id: number;
  phase: string;
  step_order: number;
  name: string;
  action: string;
  params: Record<string, unknown>;
  status: 'PENDING' | 'RUNNING' | 'COMPLETED' | 'FAILED' | 'SKIPPED' | 'CANCELED';
  started_at: string | null;
  finished_at: string | null;
  exit_code: number | null;
  error_message: string | null;
  log_line_count: number;
  created_at: string;
}

export interface TaskRun {
  id: number;
  task_id: number;
  host_id: number;
  device_id: number;
  status: string;
  group_id?: string;
  progress?: number;
  progress_message?: string;
  started_at: string | null;
  finished_at: string | null;
  exit_code: number | null;
  error_code: string | null;
  error_message: string | null;
  log_summary: string | null;
  artifacts: LogArtifact[];
  risk_summary?: RunRiskSummary | null;
}

export interface RuntimeLogEntry {
  stream_id?: string;
  job_id?: number | null;
  step_id?: string;
  level: string;
  timestamp: string;
  message: string;
}

export interface RuntimeLogQueryResponse {
  items: RuntimeLogEntry[];
  next_cursor: string | null;
  has_more: boolean;
  scanned: number;
}

export interface LogArtifact {
  id: number;
  run_id: number;
  storage_uri: string;
  artifact_type?: string | null;
  size_bytes: number | null;
  checksum: string | null;
  created_at: string;
}

export interface RunRiskSummary {
  risk_level?: 'S' | 'A' | 'B' | string;
  counts?: {
    events_total?: number;
    aee_entries?: number;
    restart_count?: number;
    by_type?: Record<string, number>;
    by_severity?: { S?: number; A?: number; B?: number };
  };
}

export interface RunRiskAlert {
  code: string;
  severity: 'HIGH' | 'MEDIUM' | 'LOW';
  message: string;
  metric?: string | null;
  value?: number | null;
  threshold?: number | null;
}

export interface RunReport {
  generated_at: string;
  /**
   * #1082：`/report/cached` 报告是**Job 完成时刻的快照**（= `post_processed_at`），不是最新重算。
   * 后端早已经响应体暴露该字段并要求「UI 据此标注截至 xx 时刻」，但前端 0 消费
   * （#2420 实测 dev+生产均只显「生成时间」）——于是用户无法区分快照与重算，
   * 而 #1082 当初关掉的前提正是「UI 已标注」。
   */
  cached_at?: string | null;
  run: TaskRun;
  task: Task;
  host: {
    id: number;
    name: string;
    ip: string;
    status: string;
  } | null;
  device: {
    id: number;
    serial: string;
    model: string | null;
    host_id: number | null;
    status: string;
  } | null;
  summary_metrics: Record<string, unknown>;
  risk_summary: RunRiskSummary | null;
  report_status?: string | null;
  alerts: RunRiskAlert[];
}

export interface JiraDraft {
  run_id: number;
  task_id: number;
  project_key: string;
  issue_type: string;
  priority: 'Critical' | 'Major' | 'Minor';
  component?: string | null;
  fix_version?: string | null;
  assignee?: string | null;
  summary: string;
  description: string;
  labels: string[];
  environment: Record<string, unknown>;
  custom_fields: Record<string, unknown>;
  extra: Record<string, unknown>;
}

/** #1532: `GET /runs/jira-drafts` 列表项——job_id 是 JobInstance id，plan_run_id 是 PlanRun id，两者是独立 id 域。 */
export interface JiraDraftListItem {
  job_id: number;
  plan_run_id: number | null;
  draft: JiraDraft;
  ended_at: string | null;
  post_processed_at: string;
}

export interface JiraRunRecord {
  id: number;
  console_run_id: string;
  jira_project_key?: string | null;
  vendor: 'transsion' | 'tinno' | string;
  stage: 'upload_list' | 'create' | string;
  dry_run: boolean;
  reporter?: string | null;
  input_source: string;
  plan_run_id?: number | null;
  artifact_id?: number | null;
  status: 'RUNNING' | 'SUCCESS' | 'FAILED' | 'CANCELED' | string;
  started_at: string;
  ended_at?: string | null;
  exit_code?: number | null;
  issue_keys: string[];
  error?: string | null;
  created_by_user_id?: number | null;
  created_at: string;
}

// ─── B11-U2 / #4199：`/api/v1/jira/handoff`（对齐 backend/api/schemas/jira_handoff.py）──

/** A 段交付态：待导出（Path 尚未校验可达）vs 未来 B 段终稿。前端不得自算。 */
export type HandoffBundleStatus = 'PENDING_EXPORT' | 'EXPORTED' | string;

/** 白名单产物种类（`GET .../files/{artifact_kind}`）。 */
export type HandoffArtifactKind = 'manifest' | 'preview_xls' | 'review_workbook';

/** `POST /jira/handoff/preflight` 请求体。 */
export interface HandoffPreflightIn {
  /** 显式 PlanRun ID 列表（与 `root_plan_run_id` 二选一，不得同时提供）。 */
  plan_run_ids?: number[];
  /** B20 W3-U3：按根专项任务自动展开全树拓扑序 `plan_run_ids`（与 `plan_run_ids` 二选一）。 */
  root_plan_run_id?: number;
  /** 支持字面 `mtk` 或 `unisoc`；非白名单值由后端 400。 */
  platform?: 'mtk' | 'unisoc' | string;
  /** ISO-8601；缺省由后端取当前 UTC。 */
  snapshot_cutoff?: string | null;
  /** 可选：显式允许在缺少已关闭 FINAL/现行报表时读取最新已关闭 PERIODIC 轮次（默认 false 仍锁终态）。 */
  allow_periodic_snapshot?: boolean;
}

/** `POST /jira/handoff/bundles` 请求体。 */
export interface HandoffBundleCreateIn extends HandoffPreflightIn {
  builds?: string[] | null;
  /** 仅作预览 Path 占位提示，A 段不写 15.4。 */
  target_folder_hint?: string | null;
}

export interface HandoffRunCoverageOut {
  plan_run_id: number;
  plan_name: string;
  status: string;
  partition_mode: string;
  snapshot_source?: string;
  snapshot_round_no?: number | null;
  started_at?: string | null;
  ended_at?: string | null;
  project_key?: string | null;
  jira_project_key?: string | null;
  hosts_expected: string[];
  hosts_with_reports: string[];
  missing_hosts: string[];
  unexpected_hosts: string[];
  mapping_status: string;
}

export interface HandoffIdentityGateOut {
  total_org_rows: number;
  unique_events: number;
  keyed_rows: number;
  compat_fallback_rows: number;
  unbound_rows: number;
  after_cutoff_skipped_rows: number;
  unbound_by_reason: Record<string, number>;
}

export interface HandoffUnboundRowOut {
  plan_run_id: number;
  host_id: string;
  report_file: string;
  row_no: number;
  serial: string;
  raw_path: string;
  reason: string;
}

export interface HandoffBuildPreviewOut {
  build: string;
  product: string;
  device_count: number;
  unique_event_count: number;
  suggested_target_folder_name?: string | null;
}

export interface HandoffGatesOut {
  coverage_complete: boolean;
  identity_degraded: boolean;
  blocking_issues: string[];
  warnings: string[];
}

/** `POST /jira/handoff/preflight` 响应。 */
export interface HandoffPreflightOut {
  platform: string;
  snapshot_cutoff: string;
  allow_periodic_snapshot?: boolean;
  first_run_started_at?: string | null;
  runs: HandoffRunCoverageOut[];
  identity_gate: HandoffIdentityGateOut;
  unbound_rows: HandoffUnboundRowOut[];
  builds: HandoffBuildPreviewOut[];
  gates: HandoffGatesOut;
}

export interface HandoffArtifactMetaOut {
  rel_path: string;
  filename: string;
  sha256: string;
  size_bytes: number;
}

export interface HandoffBaselineDistOut {
  current_only: number;
  mixed: number;
  baseline_only: number;
}

export interface HandoffRepresentativeOut {
  dedup_key: string;
  identity_source: string;
  occurrence_key?: string | null;
  dle_id?: string | null;
  serial: string;
  entry: string;
  evidence_location: string;
  evidence_tier: string;
}

export interface HandoffIssueOut {
  issue_index: number;
  build: string;
  count: number;
  device_count: number;
  device_ids: string[];
  source_runs: number[];
  baseline_class: string;
  clock_fallback_count: number;
  preview_path: string;
  representative: HandoffRepresentativeOut;
  member_dedup_keys: string[];
  form_fields: Record<string, string>;
}

export interface HandoffBuildBundleOut {
  build: string;
  build_slug: string;
  product: string;
  suggested_target_folder_name?: string | null;
  device_count: number;
  unique_events: number;
  issue_count: number;
  grouped_events: number;
  filtered_events: number;
  filtered_by_reason: Record<string, number>;
  baseline_distribution: HandoffBaselineDistOut;
  artifacts: Record<string, HandoffArtifactMetaOut>;
  issues: HandoffIssueOut[];
  filtered_rows: Record<string, unknown>[];
  events: Record<string, unknown>[];
}

/** `GET /jira/handoff/bundles` 列表项。 */
export interface HandoffBundleSummaryOut {
  handoff_id: string;
  status: HandoffBundleStatus;
  platform: string;
  created_at: string;
  created_by: string;
  plan_run_ids: number[];
  build_count: number;
  issue_count_total: number;
  coverage_complete: boolean;
  manifest_sha256: string;
}

/**
 * `POST/GET /jira/handoff/bundles[/{id}]` 详情。
 * 线格式字段名 `schema`（后端 Pydantic alias）；计数与路径一律以后端为准，前端严禁自算。
 */
export interface HandoffBundleOut {
  schema: string;
  schema_version: string;
  handoff_id: string;
  status: HandoffBundleStatus;
  platform: string;
  created_at: string;
  created_by: string;
  plan_run_ids: number[];
  snapshot_cutoff: string;
  allow_periodic_snapshot?: boolean;
  first_run_started_at?: string | null;
  target_folder_hint?: string | null;
  scan_tool_release?: Record<string, string> | null;
  gates: HandoffGatesOut;
  identity_gate: HandoffIdentityGateOut;
  runs: Record<string, unknown>[];
  unbound_rows: Record<string, unknown>[];
  builds: HandoffBuildBundleOut[];
  manifest_sha256: string;
}

export type HandoffExportMergeStrategy = 'create_new' | 'merge_existing';

export interface HandoffExportBuildTargetIn {
  build: string;
  target_folder_name: string;
  merge_strategy: HandoffExportMergeStrategy;
}

/** `POST /jira/handoff/bundles/{handoff_id}/export` 请求体（B 段 15.4 受控导出）。 */
export interface HandoffExportIn {
  manifest_sha256: string;
  builds: HandoffExportBuildTargetIn[];
}

export interface HandoffExportBuildResultOut {
  build: string;
  target_folder_name: string;
  merge_strategy: string;
  representatives: Record<string, unknown>[];
  final_xls: {
    filename?: string;
    sha256?: string;
    size_bytes?: number;
    backups?: Record<string, string>[];
    [key: string]: unknown;
  };
  verified_path_count: number;
}

/** `POST /jira/handoff/bundles/{handoff_id}/export` 响应（导出回执）。 */
export interface HandoffExportOut {
  schema: string;
  schema_version: string;
  handoff_id: string;
  status: HandoffBundleStatus;
  exported_at: string;
  exported_by: string;
  manifest_sha256: string;
  export_root: string;
  vendor_path_prefix: string;
  builds: HandoffExportBuildResultOut[];
}

export interface PipelineTemplatePlanDefaults {
  barrier_timeout_seconds?: number | null;
  barrier_max_wait_seconds?: number | null;
  auto_archive_interval_seconds?: number | null;
  watcher_policy?: WatcherPolicy | Record<string, unknown> | null;
}

export interface PipelineTemplate {
  name: string;
  display_name: string;
  specialty_key: string;
  status: 'ready' | 'skeleton';
  requires_suite: boolean;
  description: string;
  pipeline_def: PipelineDef;
  plan_defaults?: PipelineTemplatePlanDefaults | null;
}

export interface AgentLogOut {
  host_id: string;  // #940: Host.id 字符串 PK 契约
  log_path: string;
  content: string;
  lines_read: number;
  error?: string;
}

export interface User {
  id: number;
  username: string;
  role: string;
  is_active: string;
  created_at: string;
  last_login: string | null;
}

// ─── 统计/分析类型 ────────────────────────────────────────────────────────────

export interface RunsByStatus {
  finished: number;
  failed: number;
  canceled: number;
  running: number;
  total: number;
}

export interface TestTypeStat {
  /** #2631：`type` = specialty（专项）的 display_name（ADR-0029 D6「测试类型」的权威口径），
   *  未设专项 = 固定桶「未设专项」。**不是** Plan 名——旧口径基数无界，图会随 Plan 数退化。 */
  type: string;
  finished: number;
  failed: number;
  total: number;
}

export interface RiskDistribution {
  /** ADR-0045 D2：桶名 = 级别本身；「高/中/低」是前端文案，不是值域。 */
  s: number;
  a: number;
  b: number;
  /** 无判定依据（该 job 窗口内零异常事件）——不是"低风险"，D4 禁止压进 b。 */
  unknown: number;
}

/** ADR-0045 D2：对外风险词表就是判定级别本身（`S|A|B|UNKNOWN`），不再翻成 HIGH/MEDIUM/LOW。 */
export type RiskLevel = 'S' | 'A' | 'B' | 'UNKNOWN';

export interface RecentRun {
  /**
   * #2420：字段名叫 run，装的其实是 **JobInstance.id**（`results.py` 里
   * `RecentRun(run_id=job.id)`，报告端点 `/runs/{id}/report` 也是同一口径）。
   * 刻意不改 JSON 字段名（对外契约变更需单独裁决），但 UI 一律按 job 语义使用它，
   * 跳转走权威形状 `/jobs/:jobId/report`。
   */
  run_id: number;
  task_name: string;
  task_type: string;
  status: string;
  /** ADR-0045 D2：`S|A|B|UNKNOWN`（后端不再翻译）。 */
  risk_level: RiskLevel | string;
  /** ADR-0029：归属项目 key（plan_run 快照） */
  project_key?: string | null;
  duration_seconds: number | null;
  started_at: string | null;
  finished_at: string | null;
}

export interface ResultsSummary {
  runs_by_status: RunsByStatus;
  test_type_stats: TestTypeStat[];
  risk_distribution: RiskDistribution;
  recent_runs: RecentRun[];
}

/** ADR-0029 P2 + ADR-0045 D2：项目级风险趋势单日桶（S/A/B/UNKNOWN；UNKNOWN=零事件，原 NONE）。 */
export interface RiskTrendBucket {
  date: string; // YYYY-MM-DD
  S: number;
  A: number;
  B: number;
  UNKNOWN: number;
  runs: number;
}

export interface RiskTrend {
  project_key: string | null;
  days: number;
  buckets: RiskTrendBucket[];
  /** v2.5 D13：近窗口汇总（详情页 KPI） */
  total_runs: number;
  success_runs: number;
  success_rate: number;
  /** S 级事件 run 明细（可点进） */
  s_runs: { run_id: number; started_at: string | null; status: string }[];
}

/** B20 W3-U3：终态问题签名聚合台账单行（严格只读，来自 issue_signature / issue_occurrence）。 */
export interface IssueLedgerItem {
  signature_id: number;
  platform: string;
  event_type: string;
  normalized_key: string;
  signature_raw: string;
  risk_level: string;
  occurrence_count: number;
  device_count: number;
  project_keys: string[];
  specialty_keys: string[];
  build_versions: string[];
  issue_keys: string[];
  first_seen_plan_run_id?: number | null;
  first_seen_root_plan_run_id?: number | null;
  first_seen_at: string;
  last_seen_at: string;
}

/** B20 W3-U3：`GET /api/v1/results/issues` 分页响应。 */
export interface IssueLedgerPage {
  items: IssueLedgerItem[];
  total: number;
  skip: number;
  limit: number;
  total_occurrences: number;
  risk_counts: RiskDistribution;
}

/** `GET /api/v1/results/issues` 查询参数。 */
export interface IssueLedgerQueryParams {
  project_key?: string;
  specialty_key?: string;
  build_version?: string;
  platform?: string;
  risk_level?: string;
  root_plan_run_id?: number;
  q?: string;
  skip?: number;
  limit?: number;
}

export interface ActivityPoint {
  hour: string;
  started: number;
  completed: number;
  failed: number;
}

export interface ActivityResponse {
  points: ActivityPoint[];
  hours: number;
}

export interface CompletionTrendPoint {
  date: string;
  passed: number;
  failed: number;
}

export interface CompletionTrendResponse {
  points: CompletionTrendPoint[];
  days: number;
}

// ─── Dashboard Summary (权威聚合接口,替代分页列表) ──────────────────────────────

export interface DashboardHostSummary {
  total: number;
  online: number;
  offline: number;
  degraded: number;
  avg_cpu_load: number;
  avg_ram_usage: number;
  avg_disk_usage: number | null;
  online_rate: number;
}

export interface DashboardDeviceSummary {
  total: number;
  idle: number;
  testing: number;
  offline: number;
  error: number;
  low_battery: number;
  high_temp: number;
}

export interface DashboardAlertSummary {
  total: number;
  low_battery: number;
  high_temp: number;
  error: number;
}

export interface DashboardHostResourcePoint {
  ip: string;
  cpu_load: number;
  ram_usage: number;
  disk_usage: number | null;
}

export interface DashboardSummary {
  hosts: DashboardHostSummary;
  devices: DashboardDeviceSummary;
  alerts: DashboardAlertSummary;
  host_resources: DashboardHostResourcePoint[];
}

// ─── File server / NFS operations ───────────────────────────────────────────

export interface FileServerMetricPoint {
  timestamp: number;
  value: number;
}

export interface FileServerNodeIdentity {
  hostname: string;
  address: string;
  cpu_count: number | null;
  uptime_seconds: number | null;
}

export type FileServerUnmonitoredReason = 'external_share_no_collector' | string;

export interface FileServerNodeMonitoring {
  prometheus_available: boolean;
  error: string | null;
  /** 分源且未配 STP_STORAGE_NODE_JOB 时的预期降级（外部 NAS 无采集器）。 */
  unmonitored_reason?: FileServerUnmonitoredReason | null;
}

export interface FileServerClientMount {
  path: string;
  source: string | null;
  filesystem: string | null;
  mounted: boolean;
  backend_write_access: boolean;
}

export interface FileServerNodeSystem {
  cpu_usage_pct: number | null;
  memory_usage_pct: number | null;
  memory_total_bytes: number | null;
  load1: number | null;
  disk_read_bytes_per_second: number | null;
  disk_write_bytes_per_second: number | null;
  network_receive_bytes_per_second: number | null;
  network_transmit_bytes_per_second: number | null;
}

export interface FileServerStorage {
  path: string;
  source: string | null;
  filesystem: string | null;
  mounted: boolean;
  backend_write_access: boolean;
  total_bytes: number;
  used_bytes: number;
  available_bytes: number;
  used_pct: number;
  inode_total: number;
  inode_used: number;
  inode_available: number;
  inode_used_pct: number;
}

export interface FileServerNfs {
  service_ready: boolean | null;
  exported: boolean;
  export_targets: string[];
  /** 实际参与 /var/lib/nfs/etab 比对的导出路径（控制面根或同源日志根）。 */
  export_path?: string | null;
  /** control_plane_root = 控制面 NFS 导出；shared_log_root = 同源过渡期日志根。 */
  scope?: 'control_plane_root' | 'shared_log_root' | string | null;
  /** false 时前端应隐藏 NFS 服务面板（预留）。 */
  applicable?: boolean;
  server_threads: number | null;
  requests_per_second?: number | null;
  rpc_errors_per_second?: number | null;
  stale_file_handles_total?: number | null;
  connections_total?: number | null;
}

export interface FileServerHostProcess {
  /** argv0 基名（node 进程的 comm 常被线程名占用，故取 argv0）。 */
  comm: string;
  /** systemd cgroup unit（AI 会话/终端窗口可直接定位到具体 scope）。 */
  unit: string;
  anon_bytes: number;
}

export interface FileServerHostProcessPanel {
  available: boolean;
  error: string | null;
  items: FileServerHostProcess[];
}

export interface FileServerControlPlanePanel {
  node: FileServerNodeIdentity;
  system: FileServerNodeSystem;
  client_mount: FileServerClientMount;
  /** 控制面根本地存储容量与挂载状态（分源后独立保留控制面磁盘监控）。 */
  disk?: FileServerStorage | null;
  /** 控制面本机 NFS 导出（切盘后对准控制面根；同源过渡期可与日志根相同）。 */
  nfs?: FileServerNfs;
  monitoring: FileServerNodeMonitoring;
  processes: FileServerHostProcessPanel;
}

export interface FileServerStoragePanel {
  node: FileServerNodeIdentity;
  same_source: boolean;
  system: FileServerNodeSystem;
  disk: FileServerStorage;
  nfs: FileServerNfs;
  monitoring: FileServerNodeMonitoring;
}

export interface FileServerDeviceLogDisk {
  host_id: string;
  ip: string | null;
  path: string;
  total_bytes: number;
  used_bytes: number;
  available_bytes: number;
  usage_percent: number;
  last_heartbeat: string | null;
}

export interface FileServerNodeHistory {
  capacity_usage_pct: FileServerMetricPoint[];
  cpu_usage_pct: FileServerMetricPoint[];
  memory_usage_pct: FileServerMetricPoint[];
  nfs_requests_per_second?: FileServerMetricPoint[];
}

export interface FileServerOverview {
  generated_at: string;
  status: 'healthy' | 'warning' | 'critical';
  control_plane: FileServerControlPlanePanel;
  storage_server: FileServerStoragePanel;
  agents: {
    total: number;
    mounted: number;
    failed: number;
    unreported: number;
    items: Array<{
      host_id: string;
      ip: string | null;
      status: string;
      mounted: boolean | null;
      last_heartbeat: string | null;
    }>;
  };
  device_log_disks: {
    total: number;
    reported: number;
    warning: number;
    critical: number;
    items: FileServerDeviceLogDisk[];
  };
  history: {
    hours: number;
    capacity_usage_pct: FileServerMetricPoint[];
    cpu_usage_pct: FileServerMetricPoint[];
    memory_usage_pct: FileServerMetricPoint[];
    nfs_requests_per_second: FileServerMetricPoint[];
    hostproc_total_anon_bytes: FileServerMetricPoint[];
    control_plane?: FileServerNodeHistory | null;
  };
  alerts: Array<{
    severity: 'warning' | 'critical';
    code: string;
    message: string;
  }>;
}

// ─── 系统设置概览（GET /api/v1/settings）─────────────────────────────────────

export interface SystemSettings {
  platform_name: string;
  timezone: string;
  database_type: string;
  database_connected: boolean;
  agent_heartbeat_interval_seconds: number;
  offline_threshold_seconds: number;
  device_offline_notification_enabled: boolean;
  task_failure_notification_enabled: boolean;
}

// ─── Phase 2: 成功率/失败率细分 ──────────────────────────────────────────────

export interface HostFailureRateItem {
  host_id: string;
  hostname: string;
  ip_address: string | null;
  total_jobs: number;
  failed: number;
  failure_rate: number;
}

export interface HostFailureRateResponse {
  items: HostFailureRateItem[];
  days: number;
}

/** ADR-0048：失败设备数排行（job 级 FAILED/ABORTED 事实），取代「方案成功率」。 */
export interface PlanFailedDevicesItem {
  plan_id: number;
  plan_name: string;
  total_jobs: number;
  failed: number;
}

export interface PlanFailedDevicesResponse {
  items: PlanFailedDevicesItem[];
  days: number;
}

export interface PlanRunFailedDevicePoint {
  date: string;
  failed_devices: number;
  run_count: number;
}

export interface PlanRunFailedDeviceTrendResponse {
  points: PlanRunFailedDevicePoint[];
  days: number;
}

/** ADR-0048 v1.1（#2982）：终态 run 按日 completed/total 均值——纯展示指标，与失败设备数双口径并存。 */
export interface PlanRunPassRatePoint {
  date: string;
  avg_pass_rate: number;
  run_count: number;
}

export interface PlanRunPassRateTrendResponse {
  points: PlanRunPassRatePoint[];
  days: number;
}

// ─── 通知/调度/审计类型 ──────────────────────────────────────────────────────

export interface NotificationChannel {
  id: number;
  name: string;
  type: 'WEBHOOK' | 'EMAIL' | 'DINGTALK';
  config: Record<string, unknown>;
  enabled: boolean;
  created_at: string;
}

export interface AlertRule {
  id: number;
  name: string;
  event_type: 'RUN_COMPLETED' | 'RUN_FAILED' | 'RISK_HIGH' | 'DEVICE_OFFLINE' | 'CHAIN_INCOMPLETE';
  channel_id: number;
  channel_name?: string;
  filters: Record<string, unknown>;
  enabled: boolean;
  created_at: string;
}

export interface NotificationLog {
  id: number;
  source: 'PLATFORM' | 'ALERTMANAGER';
  event_type: string;
  severity: 'info' | 'warning' | 'critical';
  title: string;
  message: string;
  context: Record<string, unknown>;
  read: boolean;
  created_at: string;
}

export interface NotificationLogsResponse {
  items: NotificationLog[];
  total: number;
  skip: number;
  limit: number;
}

export interface UnreadCountResponse {
  unread: number;
}

export interface TaskSchedule {
  id: number;
  name: string;
  cron_expr: string;
  plan_id: number;
  device_ids?: number[] | null;
  enabled: boolean;
  last_run_at?: string | null;
  next_run_at?: string | null;
  created_by?: number | null;
  created_at: string;
}

export interface TaskScheduleCreatePayload {
  name: string;
  cron_expr: string;
  enabled?: boolean;
  plan_id: number;
  device_ids?: number[];
}

export interface TaskScheduleUpdatePayload {
  name?: string;
  cron_expr?: string;
  enabled?: boolean;
  plan_id?: number;
  device_ids?: number[];
}

export interface ScheduleRunNowResult {
  message: string;
  plan_run_id?: number | null;
  plan_id?: number | null;
}

export interface PaginatedResponse<T> {
  items: T[];
  total: number;
  skip: number;
  limit: number;
  /** 动态排序列表分页快照令牌（同一筛选/排序翻页回传，避免跨页重复与漏项） */
  snapshot_id?: string | null;
}

// ─── API error contract ───────────────────────────────────────────────────────

export interface ApiErrorCapabilities {
  retry?: boolean;
  retry_dispatch?: boolean;
  navigate_to_plan_run?: boolean;
  [key: string]: boolean | undefined;
}

export interface StructuredApiError {
  code: string;
  message: string;
  retryable?: boolean;
  plan_run_id?: number;
  current_status?: string;
  capabilities?: ApiErrorCapabilities;
  [key: string]: unknown;
}

export interface ApiResponseEnvelope<T> {
  data?: T;
  error?: StructuredApiError | null;
}

// ─── 项目登记簿（ADR-0029 P2）────────────────────────────────────────────────

/** 与后端 schemas/project.py ProjectOut 同步；对外一律 project_key（F2）。 */
export interface Project {
  project_key: string;
  display_name: string;
  jira_project_key: string | null;
  customer: string | null;
  /** ADR-0029 P1-B：platform 删列（事实层在设备），此为派生 distinct */
  platforms: string[];
  status: 'ACTIVE' | 'ARCHIVED';
  source: 'USER' | 'SEED';
  /** 旧版后端（未部署 mapping 端点前）响应不含该字段——消费方需 ?? [] 防御。 */
  match_models?: string[];
  /** ADR-0029 v2.7：PRODUCT 成员行（按 adb product 归因，优先于 match_models）。 */
  match_products?: string[];
  /** ADR-0067 D1（#4182 Phase 3）：受控白名单项目日志预设（NULL = 未配置）。 */
  log_profile?: ProjectLogProfile | null;
  /** ADR-0067 D1：单调递增日志预设版本号（未配置为 0）。 */
  log_profile_version?: number;
  created_at: string;
  updated_at: string;
}

/** ADR-0067 D1.2：项目级持续日志预设（仅 7 个白名单键）。 */
export interface ProjectLogProfile {
  mobilelog_size_mb?: number | null;
  mtk_auto_start?: boolean | null;
  mtk_sublog_cmd?: string | null;
  aee_mode?: string | null;
  ylog_size_mb?: number | null;
  ylog_rotate?: boolean | null;
  ylog_required_streams?: Array<'android' | 'kernel' | 'uboot' | 'lastlog'> | null;
}

/** ADR-0072 D1.3 / D4.1：标准公共前置只读契约项（仅用于软提示与前端分层渲染）。 */
export interface StandardPrestepSpec {
  stage: string;
  script_name: string;
  recommended_min_version: string;
  default_timeout_seconds: number;
  default_retry: number;
  default_params: Record<string, unknown>;
}

/** ADR-0072 D4.1：专项分类只读契约摘要。 */
export interface SpecialtyContract {
  offline_expected: boolean;
  default_abnormal_offline_seconds: number;
  requires_standard_presteps: boolean;
  default_template: string | null;
  standard_presteps: StandardPrestepSpec[];
}

/** ADR-0029 D6（#405）+ ADR-0072 D4.1：专项字典行，与后端 Specialty 表同步。 */
export interface Specialty {
  key: string;
  display_name: string;
  sort_order: number;
  contract?: SpecialtyContract | null;
}

/** ADR-0072 D3.2：基于专项分类的非阻断软契约警告。 */
export interface PlanContractWarning {
  code: string;
  severity: 'warning';
  script_name: string;
  stage: string;
  current_version?: string | null;
  recommended_min_version?: string | null;
  message: string;
}

/** ADR-0072 D3.3：无状态草稿前置合成变更条目。 */
export interface DraftPrestepChange {
  action: 'added' | 'upgraded' | 'reordered' | 'enabled';
  script_name: string;
  step_key: string;
  from_version?: string | null;
  to_version?: string | null;
  reason: string;
}

/** ADR-0072 D3.3：POST /api/v1/plans/sync-standard-presteps-draft 请求体（零 DB 写）。 */
export interface SyncStandardPrestepsDraftRequest {
  specialty_key?: string | null;
  steps: PlanStepCreate[];
}

/** ADR-0072 D3.3：POST /api/v1/plans/sync-standard-presteps-draft 响应体。 */
export interface SyncStandardPrestepsDraftResponse {
  specialty_key: string | null;
  applied: boolean;
  changed: boolean;
  steps: PlanStepCreate[];
  changes: DraftPrestepChange[];
  contract_warnings: PlanContractWarning[];
}

/** ADR-0029 D12：customer 字典行（编辑下拉数据源，列不动）。 */
export interface CustomerDict {
  key: string;
  display_name: string;
  sort_order: number;
}

export interface ProjectSummary extends Project {
  device_count: number;
  running_run_count: number;
}

export interface RecentProjectRun {
  id: number;
  status: string;
  started_at: string;
  ended_at: string | null;
}

export interface ProjectDetail extends ProjectSummary {
  plan_count: number;
  total_run_count: number;
  recent_runs: RecentProjectRun[];
}

/** ADR-0029 P2.5：一种 device.model 的 fleet 聚合。 */
export interface InventoryModel {
  model: string | null;
  device_count: number;
  platforms: string[];
  /** 人工 USER 项目（match_models 或 device.project_id）；不含 SEED 回填。 */
  mapped_project_keys: string[];
  unassigned_device_count: number;
}

export interface InventorySummary {
  total_devices: number;
  user_mapped_devices: number;
  distinct_models: number;
  unmapped_models: Array<string | null>;
  /** ADR-0029 P0：严格未归属口径（project_id IS NULL，与设备页 ?unassigned=true 一致） */
  unassigned_devices: number;
}

/** 某项目当前挂着的设备型号。 */
export interface ProjectModelCoverage {
  model: string | null;
  device_count: number;
  platforms: string[];
}

/** B16 W1-U4：项目覆盖矩阵的专项列定义。 */
export interface ProjectMatrixSpecialtyColumn {
  key: string;
  display_name: string;
  sort_order: number;
}

/** B16 W1-U4：Build × 专项 矩阵单元格摘要（按根任务树聚合）。 */
export interface ProjectMatrixCell {
  specialty_key: string;
  status: string;
  latest_root_run_id: number;
  latest_plan_id: number;
  latest_plan_name: string | null;
  is_generic_plan: boolean;
  latest_started_at: string;
  latest_ended_at: string | null;
  run_tree_count: number;
  latest_tree_node_count: number;
  latest_tree_device_count: number;
  build_versions: string[];
}

/** B16 W1-U4：矩阵按 Build 聚合行（区分单 Build / 混 Build / 未上报 Build）。 */
export interface ProjectMatrixBuildRow {
  build_key: string;
  display_label: string;
  bucket_kind: 'single' | 'mixed' | 'unknown';
  build_versions: string[];
  latest_started_at: string;
  run_tree_count: number;
  cells: ProjectMatrixCell[];
}

/** B16 W1-U4：GET /api/v1/projects/{project_key}/matrix 响应模型。 */
export interface ProjectCoverageMatrix {
  project_key: string;
  display_name: string;
  specialties: ProjectMatrixSpecialtyColumn[];
  rows: ProjectMatrixBuildRow[];
  total_build_rows: number;
  total_root_trees: number;
  truncated: boolean;
}

export interface ProjectCreateInput {
  project_key: string;
  display_name: string;
  customer?: string | null;
  jira_project_key?: string | null;
}

export interface ProjectUpdateInput {
  display_name?: string;
  customer?: string | null;
  jira_project_key?: string | null;
  log_profile?: ProjectLogProfile | null;
}

/** ADR-0029 v2.7：成员行类型（型号 / adb product 串）。 */
export type ProjectMatchType = 'MODEL' | 'PRODUCT';

export interface ProjectMapConflict {
  device_id: number;
  serial: string;
  model: string | null;
  from_project_key: string;
}

export interface ProjectMapPreview {
  target_project_key: string;
  models: string[];
  will_assign: number;
  already_in_target: number;
  conflicts: ProjectMapConflict[];
  unknown_models: string[];
}

// ─── 编排模型类型 ──────────────────────────────────────────────────────────────

export interface ScriptTags {
  role: 'common_init' | 'specialty_init' | 'patrol' | 'teardown' | 'ops' | string;
  specialties: string[];
  platforms: string[];
}

/** ADR-0051 只读外置依赖包单版本条目（来源：tool_manifest.json kind=tool）。 */
export interface ToolPackageVersion {
  version: string;
  artifact?: string | null;
  package_sha256?: string | null;
  script?: string | null;
  python?: string | null;
  retired: boolean;
}

/** ADR-0051 只读外置依赖包族摘要（B20 W3-U4）。 */
export interface ToolPackageFamily {
  name: string;
  kind: string;
  latest_version?: string | null;
  active_version_count: number;
  versions: ToolPackageVersion[];
}

export interface ScriptEntry {
  id: number;
  name: string;
  display_name?: string | null;
  category?: string | null;
  script_type: 'python' | 'shell' | 'bat' | string;
  version: string;
  nfs_path: string;
  content_sha256: string;
  /** ADR-0051 D3：整包 sha（tool_manifest 登记，scan 回填）；null = 尚未登记为包。 */
  package_sha256?: string | null;
  param_schema: Record<string, unknown>;
  default_params: Record<string, unknown>;
  /** #3653 U1：掩码后的脚本参数投影。原始 default_params / param_schema 仍保留。 */
  parameter_projection?: ScriptParameterProjection;
  /** #4182 Phase 2：轻量脚本分类标签（仅服务 UI 筛选，不改脚本发布单元）。 */
  tags?: ScriptTags | null;
  is_active: boolean;
  capabilities?: string[];
  description?: string | null;
  created_at?: string;
  updated_at?: string;
}

/** scan 结果里 {name, version} 形态的条目。 */
export interface ScriptScanEntry {
  name: string;
  version: string;
}

/** scan 的重锚条目（force_rebaseline=true 时内容 sha 漂移被重锚）。 */
export interface ScriptScanRebaselinedEntry {
  name: string;
  version: string;
  old_sha256: string;
  new_sha256: string;
}

/** scan 的包面问题条目（package_conflicts / package_missing；键集随来源分支不同）。 */
export interface ScriptScanPackageIssue {
  name: string;
  version: string;
  reason: string;
  db_sha256?: string;
  manifest_sha256?: string;
  artifact?: string;
}

/** manifest `retired: true` 显式退役的版本条目。 */
export interface ScriptScanDeactivatedEntry {
  name: string;
  version: string;
  nfs_path: string;
}

/**
 * #3285：`POST /scripts/scan` 的注册结果，与 backend `ScriptScanOut` 一一对应。
 * ADR-0051 三个闸口的报告面（package_conflicts / package_missing /
 * unregistered_active）此前在 UI 完全不可见；本类型只对齐声明面，展示与否另议。
 */
export interface ScriptScanOut {
  created: number;
  skipped: number;
  deactivated: number;
  conflicts: ScriptScanEntry[];
  rebaselined: ScriptScanRebaselinedEntry[];
  package_backfilled: number;
  package_conflicts: ScriptScanPackageIssue[];
  package_missing: ScriptScanPackageIssue[];
  unregistered_active: ScriptScanEntry[];
  deactivated_versions: ScriptScanDeactivatedEntry[];
  /** #3349（ADR-0023 D6 源头守卫）：retired 但仍被 plan_step 引用、is_active 未翻转。 */
  retire_blocked: number;
  retire_blocked_versions: ScriptScanRetireBlocked[];
}

/** #3349：retired 登记被引用阻断的明细（与 409 SCRIPT_STILL_REFERENCED 同信息）。 */
export interface ScriptScanRetireBlocked {
  name: string;
  version: string;
  plan_ids: number[];
}

/** ADR-0029 P2-10：脚本在某项目的使用统计（run 维度成功率）。 */
export interface ScriptUsageVersionUsed {
  script_version: string;
  run_count: number;
  success_count: number;
  success_rate: number;
}

export interface ScriptUsageProject {
  project_key: string;
  plan_count: number;
  run_count: number;
  success_count: number;
  success_rate: number;
  versions_used: ScriptUsageVersionUsed[];
}

export interface ScriptUsageVersionProject {
  project_key: string;
  run_count: number;
  success_count: number;
  success_rate: number;
}

/** #706：版本级执行事实（退役判据的运行侧；只含窗口内有执行的版本）。 */
export interface ScriptUsageVersion {
  script_version: string;
  run_count: number;
  success_count: number;
  success_rate: number;
  project_count: number;
  projects: ScriptUsageVersionProject[];
}

export interface ScriptUsage {
  script_id: number;
  days: number;
  projects: ScriptUsageProject[];
  versions: ScriptUsageVersion[];
}

export interface PipelineStep {
  step_id: string;
  action: string;
  version?: string;
  params?: Record<string, unknown>;
  /**
   * 步骤墙钟。**缺省=未配置**，与 `0`（不限）和 `n>0` 是三种不同语义，展示分流见
   * `components/pipeline/stepTiming.ts`。#2382：schema 里这个键是可省的
   * （省略才表达「回落 STP_STEP_WALL_CLOCK_SECONDS / 300s」），写成必填会让
   * 「按 OpenAPI 建出来的 lifecycle」与后端判据各说各话。
   */
  timeout_seconds?: number | null;
  /**
   * 停滞钟（#115）：多久无 PROGRESS 戳算卡死。编辑器不提供输入框，但**必须**
   * 带在这里——PlanEditPage 保存时整体替换 PlanStep 行，字段不透传就等于把
   * 已配好的停滞钟静默清成 NULL。
   */
  stall_seconds?: number | null;
  /**
   * 原子组名（B12 / ADR-0065）：刷机临界区步骤经模板/保存链路往返时必须原样
   * 透传；缺失即「未配置」，编辑器不得静默丢弃已配置的组名。
   */
  atomic_group?: string | null;
  /** 该步骤是否不计入原子组履约判定（delivery 凭证）。 */
  skip_satisfies_delivery?: boolean;
  retry?: number;
  enabled?: boolean;
}

export type PipelinePhase = 'init' | 'patrol' | 'teardown';

export interface PipelinePatrol {
  interval_seconds: number;
  steps: PipelineStep[];
}

export interface PipelineLifecycle {
  timeout_seconds?: number;
  barrier_timeout_seconds?: number;
  barrier_max_wait_seconds?: number;
  init: PipelineStep[];
  patrol?: PipelinePatrol;
  teardown: PipelineStep[];
}

export interface PipelineDef {
  lifecycle: PipelineLifecycle;
}

export type JobStatus =
  | 'PENDING'
  | 'RUNNING'
  | 'COMPLETED'
  | 'FAILED'
  | 'ABORTED'
  | 'UNKNOWN';

export interface StepTrace {
  id: number;
  job_id: number;
  step_id: string;
  stage: string;
  event_type: 'STARTED' | 'COMPLETED' | 'FAILED' | 'RETRIED';
  status: string;
  output?: string | null;
  error_message?: string | null;
  exit_code?: number | null;
  metadata?: Record<string, unknown> | null;
  original_ts: string;
  created_at: string;
}

export interface JobArtifactEntry {
  id: number;
  job_id: number;
  filename: string | null;
  artifact_type: string;
  size_bytes?: number | null;
  checksum?: string | null;
  created_at?: string | null;
}

// ─── Plan / PlanRun (ADR-0020) ──────────────────────────────────────────────────

export interface PlanStep {
  id: number;
  step_key: string;
  script_name: string;
  script_version: string;
  stage: 'init' | 'patrol' | 'teardown';
  sort_order: number;
  timeout_seconds?: number | null;
  /** 停滞钟（#115 阶段 1）：多久无 PROGRESS 戳算卡死。null/0 = 关闭。 */
  stall_seconds?: number | null;
  /** 步骤级 params（#508）：执行时覆盖脚本版本 default_params。null/缺省 = 纯默认。 */
  params?: Record<string, unknown> | null;
  /** 原子组名（B12 / ADR-0065）：后端返回必须透传进编辑器 lifecycle，否则保存会静默清组。 */
  atomic_group?: string | null;
  /** 是否不计入原子组履约判定（delivery 凭证）。 */
  skip_satisfies_delivery?: boolean;
  retry: number;
  enabled: boolean;
}

export interface PlanStepCreate {
  step_key: string;
  script_name: string;
  script_version: string;
  stage: 'init' | 'patrol' | 'teardown';
  sort_order?: number;
  timeout_seconds?: number | null;
  stall_seconds?: number | null;
  /** 步骤级 params（#508）：执行时覆盖脚本版本 default_params。 */
  params?: Record<string, unknown> | null;
  /** 原子组名（B12 / ADR-0065）：未配置时省略该键，与后端「未写=未配置」语义一致。 */
  atomic_group?: string | null;
  /** 是否不计入原子组履约判定（delivery 凭证）。 */
  skip_satisfies_delivery?: boolean;
  retry?: number;
  enabled?: boolean;
}

export type WatcherUnavailableAction = 'fail' | 'degraded' | 'skip';

export interface WatcherPolicy {
  paths?: Record<string, string[]>;
  required_categories?: string[];
  on_unavailable?: WatcherUnavailableAction;
  batch_interval_seconds?: number;
  batch_max_events?: number;
  event_queue_maxsize?: number;
  pull_max_file_mb?: number;
  nfs_quota_mb?: number;
  inotifyd_reconnect_delay?: number;
  polling_interval_seconds?: number;
  probe_timeout_seconds?: number;
  exit_drain_timeout_seconds?: number;
  emit_via_socketio?: boolean;
  emit_via_http_outbox?: boolean;
  log_level?: string;
  /** #3653：claim 口径下的总开关。缺省不是关闭。 */
  enabled?: boolean;
  pull_timeout_seconds?: number;
}

export type ParameterLayer = 'L1' | 'L2' | 'L3' | 'L4';
export type ParameterSource =
  | 'schema_default'
  | 'script_default'
  | 'project_preset'
  | 'step_override'
  | 'dispatch_injection';
export type ParameterState =
  | 'explicit'
  | 'unset_definite'
  | 'env_fallback'
  | 'pending_dispatch'
  | 'actual';

export type ProjectLogProfileStatus =
  | 'applied'
  | 'not_applicable'
  | 'skipped_unbound_plan'
  | 'skipped_project_inactive'
  | 'skipped_empty_profile'
  | 'skipped_device_mismatch'
  | 'pending_devices';

export type ProjectLogProfileResolutionSource = 'plan_bound' | 'device_derived';

export interface ProjectLogProfileMismatchSummary {
  unmapped_count: number;
  other_project_keys: string[];
  other_project_device_count: number;
}

export interface ProjectLogProfileProjection {
  status: ProjectLogProfileStatus;
  resolution_source?: ProjectLogProfileResolutionSource | null;
  project_id?: number | null;
  project_key?: string | null;
  log_profile_version?: number | null;
  effective_profile: Record<string, unknown>;
  evaluated_device_ids: number[];
  excluded_serial_conflict_device_ids: number[];
  mismatch_summary?: ProjectLogProfileMismatchSummary | null;
}

export interface ParameterItem {
  path: Array<string | number>;
  label: string;
  meaning: string;
  unit?: string | null;
  cautions?: string | null;
  source?: ParameterSource | null;
  state: ParameterState;
  value?: unknown;
  sensitive: boolean;
  is_set: boolean;
  fallback_chain?: string | null;
  authority?: string | null;
  base_value?: unknown;
  decision_factors?: string[];
  diagnostic?: string | null;
  ui_editable?: boolean | null;
  write_boundary?: string | null;
}

export interface ParameterProjectionStep {
  step_key?: string | null;
  script_name?: string | null;
  script_version?: string | null;
  stage?: string | null;
  sort_order: number;
  enabled: boolean;
  executes: boolean;
  metadata_missing: boolean;
  missing_reason?: string | null;
  params: ParameterItem[];
  settings: ParameterItem[];
}

export interface ParameterProjection {
  layer: ParameterLayer;
  context: {
    plan_id?: number | null;
    plan_run_id?: number | null;
    job_id?: number | null;
    device_id?: number | null;
    host_id?: string | null;
    read_at: string;
    authority: string;
  };
  steps: ParameterProjectionStep[];
  plan_settings: ParameterItem[];
  watcher_policy: {
    note: string;
    items: ParameterItem[];
    effective_policy?: Record<string, unknown> | null;
    frozen_host_admin?: Record<string, boolean> | null;
  };
  dispatch_decisions: Array<{
    kind: string;
    state: ParameterState;
    factors?: string[];
    job_id?: number | null;
    device_id?: number | null;
    host_id?: string | null;
  }>;
  project_log_profile?: ProjectLogProfileProjection | null;
  safe_debug: {
    steps: Array<Record<string, unknown>>;
    plan_settings: Record<string, unknown>;
    watcher_policy: Record<string, unknown>;
  };
}

export interface ScriptParameterProjection {
  script_name: string;
  script_version: string;
  params: ParameterItem[];
  safe_debug: ParameterProjection['safe_debug'];
}

/** POST /plans/parameter-projection：未保存草稿，不要求专项或项目。 */
export interface DraftParameterProjectionRequest {
  patrol_interval_seconds?: number | null;
  timeout_seconds?: number | null;
  barrier_timeout_seconds?: number | null;
  barrier_max_wait_seconds?: number | null;
  auto_archive_interval_seconds?: number | null;
  watcher_policy?: Record<string, unknown> | null;
  project_key?: string | null;
  steps?: PlanStepCreate[];
}

// ADR-0020 §2 唯一事实源：Plan 不再包含 lifecycle JSON，前端按 PlanStep 行 + 直列字段交互。
export interface Plan {
  id: number;
  name: string;
  description?: string | null;
  patrol_interval_seconds?: number | null;
  timeout_seconds?: number | null;
  /**
   * INIT→PATROL barrier 预算（秒）。null = 沿用后端 600s。
   * 不是独立旋钮：只有先到者在等，要覆盖同 host 的 init 落差
   * ≈ (ceil(设备数 / permit_cap) − 1) × 单设备 init 耗时。
   * 含自动刷机等长耗时前置步骤的计划必须抬高。
   */
  barrier_timeout_seconds?: number | null;
  /**
   * #174 / #3652: barrier 绝对硬顶（秒）。正整数 = 显式硬顶；
   * null = 继承主机 STP_BARRIER_MAX_WAIT_SECONDS → 1800s（非法 env 回落
   * 1800s；非正值 env = 无硬顶），不是确定的「无硬顶」。
   * 从首次进入 barrier 等待起算，与 barrier_timeout_seconds（全体停滞
   * 滑动兜底）取更早者。
   */
  barrier_max_wait_seconds?: number | null;
  auto_archive_interval_seconds?: number | null;
  next_plan_id?: number | null;
  /** ADR-0070 / B15 U1：失败兜底链（与 next_plan_id 合并有向图无环）。 */
  on_fail_plan_id?: number | null;
  /** ADR-0070 / B15 U1：兜底链设备过滤；默认 failed_only。 */
  fallback_device_scope?: 'all' | 'succeeded_only' | 'failed_only';
  /** ADR-0070 / B15 U1：非人工中止 FAILED 时是否允许自动 merge。 */
  auto_merge_on_fail?: boolean;
  watcher_policy?: WatcherPolicy | null;
  /** ADR-0029：当前归属项目 key（F2 口径；标签/筛选用） */
  project_key?: string | null;
  /** ADR-0029 D6（#405）：专项 key（字典见 GET /specialties） */
  specialty_key?: string | null;
  /** ADR-0030 v1.4：绑定套件名（对外引用键；null = P0 文件真源模式） */
  suite_name?: string | null;
  created_by?: string | null;
  created_at: string;
  updated_at: string;
  steps: PlanStep[];
  /** ADR-0063 D7 / #3918：首个启用的 init 步骤是 vbus 刷机（与 D4 同一判定）。派发页据此放开关机设备的勾选。 */
  is_vbus_flash?: boolean;
  /** ADR-0072 D3.2：基于专项分类的非阻断软契约警告。 */
  contract_warnings?: PlanContractWarning[];
}

export interface PlanCreate {
  name: string;
  description?: string;
  patrol_interval_seconds?: number | null;
  timeout_seconds?: number | null;
  /**
   * INIT→PATROL barrier 预算（秒）。null = 沿用后端 600s。
   * 不是独立旋钮：只有先到者在等，要覆盖同 host 的 init 落差
   * ≈ (ceil(设备数 / permit_cap) − 1) × 单设备 init 耗时。
   * 含自动刷机等长耗时前置步骤的计划必须抬高。
   */
  barrier_timeout_seconds?: number | null;
  /**
   * #174 / #3652: barrier 绝对硬顶（秒）。正整数 = 显式硬顶；
   * null = 继承主机安全策略（见 Plan.barrier_max_wait_seconds），不是无硬顶。
   */
  barrier_max_wait_seconds?: number | null;
  auto_archive_interval_seconds?: number | null;
  next_plan_id?: number | null;
  watcher_policy?: WatcherPolicy | null;
  /** ADR-0029（#405）：归属项目/专项 key */
  project_key?: string | null;
  specialty_key?: string | null;
  /** ADR-0030 v1.4（#404）：绑定套件名 */
  suite_name?: string | null;
  steps?: PlanStepCreate[];
}

export interface PlanUpdate {
  name?: string;
  description?: string;
  patrol_interval_seconds?: number | null;
  timeout_seconds?: number | null;
  /**
   * INIT→PATROL barrier 预算（秒）。null = 沿用后端 600s。
   * 不是独立旋钮：只有先到者在等，要覆盖同 host 的 init 落差
   * ≈ (ceil(设备数 / permit_cap) − 1) × 单设备 init 耗时。
   * 含自动刷机等长耗时前置步骤的计划必须抬高。
   */
  barrier_timeout_seconds?: number | null;
  /**
   * #174 / #3652: barrier 绝对硬顶（秒）。正整数 = 显式硬顶；
   * null = 继承主机安全策略（见 Plan.barrier_max_wait_seconds），不是无硬顶。
   */
  barrier_max_wait_seconds?: number | null;
  auto_archive_interval_seconds?: number | null;
  next_plan_id?: number | null;
  watcher_policy?: WatcherPolicy | null;
  /** ADR-0029（#405）：语义随字段是否出现——显式 null = 清除归属 */
  project_key?: string | null;
  specialty_key?: string | null;
  /** ADR-0030 v1.4：显式 null = 解绑套件（回到 P0 文件真源模式） */
  suite_name?: string | null;
  steps?: PlanStepCreate[];
  /**
   * 乐观锁令牌（#268 多Worker B3）：带上加载时 Plan.updated_at；
   * 与后端当前值不一致 → 409，防两个浏览器基于同一旧版本互相覆盖。
   */
  expected_updated_at?: string;
}

/** ADR-0030：套件列表行（Plan 编辑器下拉 / 管理页）。 */
export interface TestSuiteSummary {
  id: number;
  name: string;
  display_name?: string | null;
  project_key?: string | null;
  export_dir?: string | null;
  apk_binding?: string[] | null;
  case_count: number;
  enabled_case_count: number;
  exported_sha256?: string | null;
  exported_global_sha256?: string | null;
  is_active: boolean;
  export_stale: boolean;
  created_at: string;
  updated_at: string;
}

/** ADR-0030：套件详情（含漂移指纹）。 */
export interface TestSuiteDetail extends TestSuiteSummary {
  root_config: Record<string, unknown>;
  global_params?: Record<string, unknown> | null;
  source_sha256?: string | null;
  exported_content_sha256?: string | null;
  content_sha256?: string | null;
}

export interface TestSuiteCreateInput {
  name: string;
  display_name?: string | null;
  project_key?: string | null;
  export_dir?: string | null;
  apk_binding?: string[] | null;
  root_config?: Record<string, unknown>;
  global_params?: Record<string, unknown> | null;
}

export interface TestSuiteUpdateInput {
  display_name?: string | null;
  project_key?: string | null;
  export_dir?: string | null;
  apk_binding?: string[] | null;
  root_config?: Record<string, unknown>;
  global_params?: Record<string, unknown> | null;
  is_active?: boolean;
}

export interface TestCase {
  id: number;
  name: string;
  ordinal: number;
  times: number;
  enabled: boolean;
  exec_descs: Record<string, unknown>[];
}

export interface TestCaseInput {
  name: string;
  ordinal?: number;
  times?: number;
  enabled?: boolean;
  exec_descs?: Record<string, unknown>[];
}

export interface SuiteValidateIssue {
  severity: string;
  code: string;
  message: string;
  testpoint?: string | null;
}

export interface SuiteValidateResult {
  valid: boolean;
  issues: SuiteValidateIssue[];
}

export interface SuiteExportResult {
  export_dir: string;
  runtask_path: string;
  global_path?: string | null;
  exported_sha256: string;
  exported_content_sha256: string;
  exported_global_sha256?: string | null;
}

/**
 * 链尾追加（#281 P1）：由后端在单事务内「锁定链尾 → 校验版本 → 创建新
 * Plan → 更新 next_plan_id」，冲突整体回滚，不再产生孤立 Plan。
 */
export interface PlanChainTailCreate {
  name: string;
  description?: string;
  steps?: PlanStepCreate[];
  /**
   * 链尾版本令牌：加载链尾时的 updated_at；无法确定链尾（超出最近 200 条
   * 窗口）时可省略，后端仍以行锁保证原子追加。
   */
  expected_updated_at?: string | null;
}

export type PlanRunStatus =
  | 'QUEUED'
  | 'PRECHECK'
  | 'RUNNING'
  | 'SUCCESS'
  | 'PARTIAL_SUCCESS'
  | 'FAILED';
export type PlanRunType = 'MANUAL' | 'SCHEDULE' | 'CHAIN';

export interface PlanDispatchState {
  enqueue_key?: string | null;
  requeue_attempts?: number;
  status?: 'queued' | 'running' | 'completed' | 'failed' | string;
  enqueued_at?: string | null;
  started_at?: string | null;
  completed_at?: string | null;
  last_error?: string | null;
  /** Backend authority for whether retry-dispatch is currently legal. */
  retryable?: boolean;
  /** Backend-derived stale projection/deadline. */
  stale?: boolean;
  deadline_at?: string | null;
}

export interface PlanSnapshotStep {
  id?: number;
  stage: 'init' | 'patrol' | 'teardown';
  step_key: string;
  script_name: string;
  script_version: string;
  nfs_path: string;
  script_type?: string;
  content_sha256?: string;
  param_schema: Record<string, unknown>;
  default_params: Record<string, unknown>;
  /** #508 步骤级参数覆盖（快照固化 [default_params + params] 合并结果）。 */
  params?: Record<string, unknown>;
  timeout_seconds?: number | null;
  stall_seconds?: number | null;
  retry: number;
  enabled: boolean;
  sort_order: number;
}

export interface PlanSnapshot {
  schema_version?: number;
  captured_at?: string;
  plan: {
    id: number;
    name: string;
    description?: string | null;
      patrol_interval_seconds?: number | null;
    timeout_seconds?: number | null;
    barrier_timeout_seconds?: number | null;
    barrier_max_wait_seconds?: number | null;
    auto_archive_interval_seconds?: number | null;
    next_plan_id?: number | null;
    watcher_policy: WatcherPolicy | Record<string, never>;
    created_by?: string | null;
    created_at?: string;
    updated_at?: string;
  };
  steps: PlanSnapshotStep[];
  lifecycle?: PipelineLifecycle;
  /** ADR-0067 D5：派发准入时按单一裁决冻结的项目日志预设快照（历史运行无此键）。 */
  project_log_profile?: ProjectLogProfileProjection | null;
}

export interface PlanRunCapabilities {
  abort?: boolean;
  retry_dispatch?: boolean;
  final_archive?: boolean;
  /** B8 G7：平台 -> CURRENT / DEDUP_FIRST；无记录的平台按 CURRENT 解释。 */
  partition_modes?: Record<string, string>;
  /** B8 G7 / D13 第 4 条：只有先去重分区时为 false（extract 会被拒绝）。 */
  extract?: boolean;
}

/**
 * `POST /plans/{id}/run` / `append-chain-tail` 的触发响应（后端 `PlanRunSummaryOut`）。
 *
 * 这不是 `PlanRun`（那是 plan-runs 列表/详情投影，多 9 个键）——此前 plans.run()
 * 误标 `PlanRun`，唯一调用点只读 .id 才没出事；#2187 opt-in plans.py 的对拍把
 * 这个幽灵声明钉了出来（触发端点从不返回 capabilities/jobs/…）。
 * 勿与 `GET /plan-runs/{id}/summary` 的聚合（`PlanRunSummary`）混淆——名字近、形状远。
 */
export interface PlanRunTriggerResult {
  id: number;
  plan_id: number;
  status: string;
  run_type: string;
  triggered_by?: string | null;
  started_at: string;
  ended_at?: string | null;
  result_summary?: PlanRunResultSummary | null;
  run_context?: PlanRunContext | null;
  plan_snapshot?: PlanSnapshot | null;
  parent_plan_run_id?: number | null;
  root_plan_run_id?: number | null;
  chain_index?: number;
  next_plan_triggered?: boolean;
  /** ADR-0070 / B15 U1：父子树角色。 */
  chain_role?:
    | 'root'
    | 'sequence'
    | 'catchup'
    | 'fallback'
    | 'append'
    | 'manual_attach';
  /** ADR-0070 / B15 U1：子计划目标设备过滤范围。 */
  target_device_scope?:
    | 'all'
    | 'succeeded_only'
    | 'failed_only'
    | 'manual_subset'
    | 'survivors'
    | null;
  /** ADR-0070 / B15 U1：on_fail 兜底链触发幂等标志。 */
  fallback_plan_triggered?: boolean;
}

export interface PlanRun {
  id: number;
  plan_id: number;
  status: PlanRunStatus;
  run_type: PlanRunType;
  triggered_by?: string | null;
  started_at: string;
  ended_at?: string | null;
  result_summary?: PlanRunResultSummary | null;
  // ADR-0021 dispatch gate progress (PrecheckState typed below)
  run_context?: PlanRunContext | null;
  plan_snapshot?: PlanSnapshot | null;
  parent_plan_run_id?: number | null;
  root_plan_run_id?: number | null;
  chain_index?: number;
  next_plan_triggered?: boolean;
  /** ADR-0070 / B15 U1：父子树角色。 */
  chain_role?:
    | 'root'
    | 'sequence'
    | 'catchup'
    | 'fallback'
    | 'append'
    | 'manual_attach';
  /** ADR-0070 / B15 U1：子计划目标设备过滤范围。 */
  target_device_scope?:
    | 'all'
    | 'succeeded_only'
    | 'failed_only'
    | 'manual_subset'
    | 'survivors'
    | null;
  /** ADR-0070 / B15 U1：on_fail 兜底链触发幂等标志。 */
  fallback_plan_triggered?: boolean;
  plan_name?: string | null;
  /** ADR-0029：归属项目 key（plan_run 快照，F2 口径） */
  project_key?: string | null;
  /** ADR-0072 D2.2 / ADR-0079 D1：规范化专项键（冻结快照优先），驱动前端专项视图插槽 */
  specialty_key?: string | null;
  /** 列表页：JobInstance 数 ≈ 参与设备量 */
  device_count?: number;
  /** `PlanRunDetailOut.jobs`：detail 端点带 Job 明细（trace 空装），list items 恒为 []
   *  ——wire 上一直有这个键，此前 TS 未声明（#1520 对拍批暴露的缺口，非新增字段）。 */
  jobs?: PlanJobInstance[];
  capabilities?: PlanRunCapabilities | null;
  /** ADR-0026 admission queue — null/absent for legacy runs. */
  queue_reason?: 'DEVICE_BUSY' | 'RESOURCE_BUSY' | 'PRIORITY_WAIT' | 'PRECHECK_STALE' | string | null;
  enqueued_at?: string | null;
  next_admission_at?: string | null;
  priority?: number;
  /** #3653 U1：详情为 L2 投影；列表为 null。 */
  parameter_projection?: ParameterProjection | null;
  /** ADR-0065 / #4206 U2：Run 级收尾投影（混合活跃时多为 running）。 */
  ui_status?: 'running' | 'finishing' | 'completed' | 'failed' | 'aborted' | 'pending' | string | null;
  /** Run 内按 finishing_kind 分组计数；无收尾 Job 时为 null。 */
  finishing_kind_counts?: {
    teardown_disarm?: number;
    atomic_commit?: number;
    [kind: string]: number | undefined;
  } | null;
  /** Run 内最近有效 finishing_deadline_at（ISO）；纯采集或无截止时可为 null。 */
  finishing_deadline_at?: string | null;
}

/** GET /plan-runs 分页响应（ApiResponse.data）。 */
export interface PlanRunListStats {
  total: number;
  running: number;
  failed: number;
}

export interface PlanRunListPage {
  items: PlanRun[];
  total: number;
  skip: number;
  limit: number;
  stats: PlanRunListStats;
}

export interface PlanRunCreate {
  device_ids: number[];
  /** Optional operator note → PlanRun.run_context.note */
  note?: string;
  /**
   * Per-execution network supply choice → PlanRun.run_context.network_pool_id
   * (ADR-0066 D3.1: wifi / usb_net ResourcePool id; credentials stay server-side).
   */
  network_pool_id?: number | null;
  /**
   * Backward-compatible WiFi alias → PlanRun.run_context.wifi_pool_id.
   */
  wifi_pool_id?: number | null;
  /**
   * #3653 U2 才会在后端比对。本批只声明类型；当前 trigger 仍 extra=forbid，
   * 发送该字段会被 422。
   */
  confirmation_fingerprint?: string | null;
}

export interface PlanRunPreview {
  plan_id: number;
  plan_name: string;
  device_ids: number[];
  device_count: number;
  job_count: number;
  total_steps: number;
  lifecycle: PipelineLifecycle;
  parameter_projection?: ParameterProjection;
  /** ADR-0067 D3：预览期的项目日志预设判定与不匹配摘要。 */
  project_log_profile?: ProjectLogProfileProjection | null;
  /** U2 指纹。U1 的 preview 响应可以没有这一键。 */
  confirmation_fingerprint?: string | null;
  /** #1356 / #3723 U6：派发前可疑设备提示（device_return_debt 等，不阻断）。 */
  warnings?: DispatchWarning[];
}

/** `POST /plans/{id}/run/preview` 的 warnings 行。 */
export interface DispatchWarning {
  device_id: number;
  serial: string;
  host_id?: string | null;
  code: string;
  message: string;
  status?: string;
}

/** ADR-0026 §3: RUNNING job sub-state for permit/barrier/patrol observability. */
export type JobExecutionState =
  | 'WAITING_BARRIER'
  | 'WAITING_EXECUTION_SLOT'
  | 'EXECUTING_STEP'
  | 'PATROL_SLEEP'
  | 'EXECUTING_DISARM';

/** ADR-0061 D1.2 / #3723：单项解除结果六值 + 证据 */
export type DisarmResultValue =
  | 'confirmed'
  | 'executed_unverified'
  | 'failed'
  | 'readback_failed'
  | 'not_executed'
  | 'incomplete';

export interface DisarmResultEntry {
  result: DisarmResultValue | string;
  step_id?: string;
  exit_code?: number | null;
  readback_summary?: string;
  reason?: string;
  evidence?: {
    readback?: string | null;
    kind?: string | null;
    boot_completed?: string | null;
    permission_model?: string | null;
    autotesttool_apk_sha256?: string | null;
    script_name?: string;
    script_version?: string;
    package_sha256?: string | null;
    mode?: string | null;
    success?: boolean;
    [key: string]: unknown;
  };
}

export interface PlanJobInstance {
  id: number;
  plan_run_id?: number | null;
  plan_id?: number | null;
  device_id: number;
  device_serial?: string | null;
  host_id?: string | null;
  status: JobStatus;
  status_reason?: string | null;
  execution_state?: JobExecutionState | null;
  last_execution_heartbeat_at?: string | null;
  last_progress_at?: string | null;
  started_at?: string | null;
  ended_at?: string | null;
  created_at?: string | null;
  /** ADR-0061 D4 / #3723 U2：按专项解除结果 */
  disarm_results?: Record<string, DisarmResultEntry> | null;
  step_traces?: StepTrace[];
}

export interface PlanRunSummary {
  plan_run_id: number;
  /** 值域与 detail 的 `PlanRun.status` 同一套（后端两侧都是 str，此处按既有口径建模）；
   *  #2623 的终态判定靠它，两侧不同型会让 `TERMINAL.includes(...)` 在编译期失去保护。 */
  status: PlanRunStatus;
  /** #2623：与 detail 同源（现查 Plan.name）；plan_id 为空时为 null。 */
  plan_name?: string | null;
  total_jobs: number;
  status_counts: Record<string, number>;
  started_at?: string | null;
  ended_at?: string | null;
  result_summary?: Record<string, unknown> | null;
}

// ─── ADR-0021 dispatch gate precheck (PlanRun.run_context.precheck) ──────────

export type PrecheckPhase = 'verifying' | 'syncing' | 'reverifying' | 'ready' | 'failed';
export type PrecheckHostStatus = 'pending' | 'ok' | 'syncing' | 'synced' | 'failed';
export type PrecheckFinalResult = 'ready' | 'failed' | 'aborted';

export interface PrecheckScriptCheck {
  name: string;
  version: string;
  expected_sha: string;
  actual_sha?: string | null;
  exists: boolean;
  ok: boolean;
  error?: string | null;
}

export interface PrecheckHostState {
  status: PrecheckHostStatus;
  checked_at?: string | null;
  synced_at?: string | null;
  scripts: PrecheckScriptCheck[];
  sync_attempts: number;
  error?: string | null;
}

export interface PrecheckGateFailure {
  code: string;
  message: string;
  inactive_host_ids: string[];
}

export interface PrecheckState {
  phase: PrecheckPhase;
  started_at: string;
  completed_at?: string | null;
  hosts: Record<string, PrecheckHostState>;
  final_result?: PrecheckFinalResult | null;
  errors: string[];
  /** Backend env DISPATCH_SYNC_MAX_ATTEMPTS (ADR Phase B). */
  sync_max_attempts?: number;
  gate_failure?: PrecheckGateFailure | null;
}

export interface PlanRunAbortRequest {
  at: string;
  reason: string;
  triggered_by?: string | null;
  deadline_at?: string | null;
  requested_job_ids?: number[];
  acknowledged_job_ids?: number[];
  /** ADR-0065 / #4206 U4：主体中止强度（force > graceful，单调不降级）。 */
  force?: boolean;
}

/** #300 P3-2: merge_task 落 run_context.upload_summary 的事件上送进度。 */
export interface RunContextUploadSummary {
  total: number;
  detected: number;
  pull_failed: number;
  local: number;
  upload_pending: number;
  pending: number;
  uploading: number;
  upload_failed: number;
  failed: number;
  remote: number;
  archived: number;
  pruned: number;
  /** merge_task 等齐超时前的最终判定（false = 有缺口仍继续 extract）。 */
  ready?: boolean;
  /** 本轮 scan 的标记水位线是否已确认（false → 标记超时）。 */
  mark_ready?: boolean;
  /** 远端事件是否已无 in-flight（false → 仍有 pending）。 */
  events_ready?: boolean;
  /** ready=false 的原因；取值见 merge_task（upload_mark_timeout / upload_events_pending /
   *  merge_skipped_failed_plan_run）。此前 TS 侧无此字段，界面只能显示「未等齐」而说不出原因。 */
  incomplete_reason?: string;
  /** 缺口下的补偿动作（当前只有 best_effort_extract）。 */
  compensation?: string;
  /** B8 G7：按平台拆分的同一口径（total/local/pending/remote）。 */
  by_platform?: Record<string, { total: number; local: number; pending: number; remote: number }>;
}

/** #300 P3-4: run_extract_sync 落 run_context.extract 的提取完成度。 */
export interface RunContextExtractSummary {
  targets: number;
  copied: number;
  missing: number;
  existing: number;
  merge_xls_copied: number;
  archived: number;
  /** #2186：缺口清单（有界，前 `_MISSING_ITEMS_MAX` 条），与 `missing` 同源累加。 */
  missing_items?: string[];
  /** #2186：缺口总数（清单可能被上限截断，总数不会）。 */
  missing_total?: number;
  /** #766：同 basename 已存在而跳过的 merge 报表数。 */
  merge_xls_skipped_same_name?: number;
  /** #386：同 basename 未进 jira、保持 REMOTE 的行数（内容差异时人工复核）。 */
  same_basename_left_remote?: number;
}

/** #2174：逐平台 merge 结果（`run_context.merge_platforms`，可观测不改控制流）。 */
export interface RunContextMergePlatforms {
  /** 平台 → 结果码。未知结果码由消费侧**原样露出**，类型层不收成枚举。 */
  platforms?: Record<string, string>;
  recorded_at?: string;
}

export interface PlanRunContext {
  precheck?: PrecheckState;
  dispatch_state?: PlanDispatchState | null;
  dispatch_device_ids?: number[];
  abort_requested?: PlanRunAbortRequest;
  /** Optional operator note from plan-execute (no dedicated DB column). */
  note?: string;
  /** #300 P3-2: 上送进度（merge_task 写入）。 */
  upload_summary?: RunContextUploadSummary;
  /** #300 P3-4: 提取完成度（run_extract_sync 写入）。 */
  extract?: RunContextExtractSummary;
  /** #2174：逐平台 merge 结果（`dedup_scan._record_merge_platforms` 写入）。 */
  merge_platforms?: RunContextMergePlatforms;
  /**
   * #2288 口径说明：`run_context` 在后端声明为 `Optional[dict]`
   * （`backend/api/schemas/plan_run.py`），故 `tests/test_api_response_shape_contract.py`
   * 的模型对拍**结构上覆盖不到本字段的键集合**——这里登记的是写入方当下的形状，
   * 新增键仍需写入侧自觉同步（前后端类型同步守卫跟踪于 #2032）。
   */
  [key: string]: unknown;
}

// ─── ADR-0021/0022 C5a₂ aggregation endpoints (PlanRunDetailPage) ────────────

export interface ChainDispatchFailed {
  at: string;
  error: string;
}

export interface PlanRunResultSummary {
  total?: number;
  completed?: number;
  failed?: number;
  chain_dispatch_failed?: ChainDispatchFailed;
  [key: string]: unknown;
}

export interface ChainNode {
  plan_id: number;
  /** ADR-0048：失败设备台数事实（取代 pass_rate/failure_threshold）。 */
  failed_jobs?: number | null;
  plan_name?: string | null;
  plan_run_id?: number | null;          // null when status === 'pending' (next not yet triggered)
  status: string;                        // PlanRun.status or 'pending'
  chain_index: number;
  started_at?: string | null;
  ended_at?: string | null;
  duration_seconds?: number | null;
  is_current: boolean;
  is_blocked: boolean;
  block_reason?: string | null;
}

export interface PlanChain {
  plan_run_id: number;
  root_plan_run_id: number;
  nodes: ChainNode[];                    // ordered by chain_index ascending
}

// ─── ADR-0070 / B15 U2/U4: PlanRun 根级树聚合与派生/归并契约 ────────────────

export type PlanRunChainRole =
  | 'root'
  | 'sequence'
  | 'catchup'
  | 'fallback'
  | 'append'
  | 'manual_attach';

export type PlanRunTargetDeviceScope =
  | 'all'
  | 'succeeded_only'
  | 'failed_only'
  | 'manual_subset'
  | 'survivors';

export interface PlanRunDeriveChildInput {
  chain_role: 'catchup' | 'append';
  device_ids: number[];
  plan_id?: number | null;
  target_device_scope?: PlanRunTargetDeviceScope | null;
  timeout_seconds?: number | null;
  use_root_remaining_timeout?: boolean;
}

export interface PlanRunAttachChildInput {
  child_plan_run_id: number;
}

export interface PlanRunTreeNode {
  plan_run_id: number;
  plan_id: number;
  parent_plan_run_id?: number | null;
  root_plan_run_id: number;
  chain_role: PlanRunChainRole;
  chain_index: number;
  status: string;
  run_type: string;
  target_device_scope?: PlanRunTargetDeviceScope | null;
  started_at?: string | null;
  ended_at?: string | null;
  scan_status?: string | null;
  merge_status?: string | null;
  physical_root_plan_run_id: number;
  is_request_anchor: boolean;
}

export interface PlanRunTreeDevice {
  device_id: number;
  device_serial: string;
  host_id: string | null;
  device_status: string;
  has_active_lease: boolean;
  is_recoverable_online: boolean;
  recovery_blocker: string | null;
  plan_run_id: number;
  job_id: number;
  job_status: string;
  ended_at?: string | null;
}

export interface PlanRunTreeErrorItem {
  plan_run_id: number;
  error: unknown;
}

export interface PlanRunTreeLogEvent {
  id: string;
  plan_run_id: number;
  device_serial: string;
  event_type: string;
  event_subtype: string | null;
  detected_at: string;
}

export interface PlanRunTreeLogSummary {
  total: number;
  by_event_type: Record<string, number>;
  representative_events: PlanRunTreeLogEvent[];
}

export interface PlanRunAttachCandidate {
  id: number;
  plan_name: string;
  status: string;
  ended_at: string | null;
  device_count: number;
  overlap_device_count: number;
}

export interface PlanRunTree {
  planned_device_count: number;
  passed_device_count: number;
  failed_device_count: number;
  recoverable_online_count: number;
  device_log_summary: PlanRunTreeLogSummary;
  root_plan_run_id: number;
  request_plan_run_id: number;
  target_plan_id?: number | null;
  nodes: PlanRunTreeNode[];
  root_errors: PlanRunTreeErrorItem[];
  latest_devices: PlanRunTreeDevice[];
}

export interface PlanRunTreeResolveItem {
  plan_run_id: number;
  parent_plan_run_id?: number | null;
  chain_role: PlanRunChainRole;
  physical_root_plan_run_id: number;
}

export interface PlanRunTreeResolve {
  root_plan_run_id: number;
  plan_run_ids: number[];
  items: PlanRunTreeResolveItem[];
}

export type StageStatus = 'pending' | 'running' | 'completed' | 'failed' | 'skipped';

export interface StageStep {
  step_key: string;
  script_name: string;
  /** #3350（ADR-0023 D2）：快照里的脚本版本；旧快照缺该键 → null */
  script_version?: string | null;
  stage: 'init' | 'patrol' | 'teardown';
  sort_order: number;
  device_total: number;
  device_succeeded: number;
  device_failed: number;
  device_skipped?: number;  // v3: event_type=COMPLETED + status=SKIPPED
  device_running: number;
}

export interface TimelineStage {
  stage: 'init' | 'patrol' | 'teardown';
  status: StageStatus;
  started_at?: string | null;
  ended_at?: string | null;
  duration_seconds?: number | null;
  device_total: number;
  device_succeeded: number;
  device_failed: number;
  device_skipped?: number;  // v3: summed from steps
  // patrol-only
  patrol_cycle_index?: number | null;
  patrol_active_devices?: number | null;
  patrol_interval_seconds?: number | null;
  steps: StageStep[];
}

export interface PlanRunTimeline {
  plan_run_id: number;
  current_stage: 'init' | 'patrol' | 'teardown' | 'done' | 'pending';
  stages: TimelineStage[];
  aborted_job_count?: number;  // v3: ABORTED jobs 计数
  triggered_at: string;
  triggered_by?: string | null;
  run_type: PlanRunType;
  plan_name?: string | null;
}

export type EventStage = 'trigger' | 'init' | 'patrol' | 'teardown' | 'system';
export type EventSeverity = 'ok' | 'info' | 'warn' | 'err';
export type EventCategory = 'trigger' | 'step' | 'log_signal' | 'audit' | 'system';

export interface PlanRunEvent {
  ts: string;
  stage: EventStage;
  severity: EventSeverity;
  category: EventCategory;
  title: string;
  description: string;
  job_id?: number | null;
  device_id?: number | null;
  device_serial?: string | null;
  ref?: { type: string; id: number } | null;
  /** #3350（ADR-0023 D2）：仅 category='step' 的事件带脚本身份（快照派生） */
  script_name?: string | null;
  script_version?: string | null;
}

export interface PlanRunEventsPayload {
  plan_run_id: number;
  events: PlanRunEvent[];
  total: number;                         // total under current filter (post-facet)
  facets: {
    by_stage: Record<string, number>;    // includes 'all'
    by_severity: Record<string, number>; // includes 'all'
  };
}

/** GET /api/v1/log-signals/orphans — admin (#213 D3) */
export interface OrphanLogSignal {
  id: number;
  host_id: string;
  device_serial: string;
  seq_no: number;
  category: string;
  source: string;
  path_on_device: string;
  artifact_uri?: string | null;
  detected_at?: string | null;
  received_at?: string | null;
  device_log_event_id?: string | null;
  extra?: Record<string, unknown> | null;
}

export interface OrphanLogSignalList {
  items: OrphanLogSignal[];
  total: number;
  skip: number;
  limit: number;
  excluding_call_sites: string[];
}

export type DeviceUiStatus =
  | 'completed'
  | 'running'
  | 'failed'
  | 'aborted'
  | 'unknown'
  | 'backoff'
  | 'pending'
  | 'finishing';

/** Device ADB / host reachability — orthogonal to job execution state. */
export type DeviceLinkStatus =
  | 'online'
  | 'offline'
  | 'adb_error'
  | 'host_offline'
  | 'unknown';

export interface JobActionCapabilities {
  manual_retry: boolean;
  manual_exit: boolean;
  open_report?: boolean;
  /** Present when manual_retry is false for a RUNNING job due to device disconnect. */
  manual_retry_blocked_reason?: 'device_disconnected' | null;
}

export interface DeviceMatrixItem {
  device_id: number;
  device_serial?: string | null;
  device_model?: string | null;
  host_id?: string | null;
  job_id: number;
  job_status: JobStatus;
  ui_status: DeviceUiStatus;
  /**
   * Job execution projection independent of device link (patrol/backoff/etc.).
   * Prefer this over `ui_status` for the 执行 dimension — `ui_status` blends in
   * device reachability and is kept only for backward compatibility.
   */
  job_exec_status?: DeviceUiStatus;
  /** Device ADB / host reachability for manual-retry gating and display. */
  device_link_status?: DeviceLinkStatus;
  adb_state?: string | null;
  adb_connected?: boolean | null;
  current_stage: 'init' | 'patrol' | 'teardown' | 'done' | 'pending' | 'failed' | 'aborted' | 'unknown';
  current_step?: string | null;
  /** #3350（ADR-0023 D2）：current_step 在快照里查到的脚本身份；查不到 → null */
  current_script_name?: string | null;
  current_script_version?: string | null;
  patrol_cycle_count: number;
  patrol_success_cycle_count: number;
  patrol_failed_cycle_count: number;
  current_failure_streak: number;
  next_retry_at?: string | null;
  manual_action?: 'RETRY_NOW' | 'EXIT_REQUESTED' | null;
  log_signal_count: number;
  last_heartbeat_at?: string | null;
  started_at?: string | null;
  created_at?: string | null;
  ended_at?: string | null;
  /** Failure reason e.g. "pending_timeout: agent never claimed job" */
  status_reason?: string | null;
  /** UNKNOWN reconciler grace window remaining (seconds). */
  grace_remaining_seconds?: number | null;
  /** PENDING claim SLA remaining (seconds). */
  pending_claim_remaining_seconds?: number | null;
  /** Absolute server-derived claim deadline, preferred over frontend SLA math. */
  pending_claim_deadline_at?: string | null;
  /** ADR-0069 D4.1 / #4276 U4：PENDING 排队子原因（如 "flash_lane"）。 */
  pending_reason?: 'flash_lane' | string | null;
  /** Absolute server-derived RUNNING heartbeat/stall deadline. */
  heartbeat_deadline_at?: string | null;
  /** Authoritative backend projection; avoids duplicating timeout policy. */
  is_stuck?: boolean;
  /** ADR-0061 D4.4 / #3723 U6：按专项解除结果（六值 + 证据）。 */
  disarm_results?: Record<string, DisarmResultEntry> | null;
  /** Why device is BUSY / blocked: active_lease | device_offline | host_offline */
  busy_reason?: string | null;
  /** Job ID holding the active lease when busy_reason=active_lease. */
  busy_lease_job_id?: number | null;
  /** Authoritative manual actions for the current Job state. */
  capabilities?: JobActionCapabilities | null;
  /** ADR-0065 / #4206 U2：单 Job 收尾子类型（Minimap 不得出现）。 */
  finishing_kind?: 'teardown_disarm' | 'atomic_commit' | string | null;
  /** 收尾触发原因：natural_end / manual_abort / manual_exit 等。 */
  finishing_trigger?: 'natural_end' | 'manual_abort' | 'manual_exit' | string | null;
  /** 单 Job 护盾截止（ISO）；纯采集 teardown 恒为 null。 */
  finishing_deadline_at?: string | null;
  /** #4468 / ADR-0079 D4：Job 运行期最低电量及设备 USB 供电档位 */
  min_battery_level?: number | null;
  min_battery_at?: string | null;
  usb_current_max_ma?: number | null;
  usb_power_type?: string | null;
}

export interface PlanRunDevicesPayload {
  plan_run_id: number;
  total: number;
  /** #83 / #4117 B2-3：当前筛选条件下的精确匹配条数（不覆盖 total 全集数） */
  filtered_total?: number;
  /** Facet over `job_exec_status` (执行维度). Includes 'all'. */
  by_status: Record<string, number>;
  /** Facet over `device_link_status` (连接维度). Includes 'all'. */
  by_link_status?: Record<string, number>;
  by_host: Record<string, number>;
  devices: DeviceMatrixItem[];
}

/** #83 / #4117 B2-3：Minimap 轻量 7 字段设备投影（无 ui_status / disarm_results）。 */
export interface PlanRunMinimapDevice {
  job_id: number;
  device_id: number;
  device_serial: string | null;
  host_id: string | null;
  job_exec_status: DeviceUiStatus;
  device_link_status: DeviceLinkStatus;
  log_signal_count: number;
}

export interface PlanRunMinimapFacets {
  total: number;
  by_status: Record<string, number>;
  by_link_status: Record<string, number>;
  by_host: Record<string, number>;
}

/** `GET /plan-runs/{runId}/devices/minimap` 响应模型。 */
export interface PlanRunDevicesMinimapPayload {
  plan_run_id: number;
  facets: PlanRunMinimapFacets;
  hosts: Record<string, string>;
  stuck_job_ids: number[];
  offline_failed_job_ids?: number[];
  offline_expected?: boolean;
  devices: PlanRunMinimapDevice[];
}

/** `GET /plan-runs/{runId}/jobs/{jobId}` 单机完整详情模型。 */
export interface PlanRunJobDetail extends DeviceMatrixItem {
  plan_run_id: number;
  host_name?: string | null;
  watcher_capability?: string | null;
  execution_state?: string | null;
  last_execution_heartbeat_at?: string | null;
  last_progress_at?: string | null;
  step_trace_count: number;
  artifact_count: number;
  /** ADR-0065 D5 / #4206 U7：中止排空中纯原子交付成功落 COMPLETED。 */
  completed_during_abort_drain?: boolean | null;
  /** ADR-0065 D5 / #4206 U7：冻结 atomic_group 成员实证成功。 */
  atomic_group_completed?: boolean | null;
}

export interface PlanRunJobTraceItem {
  id: number;
  stage: string;
  step_id: string;
  event_type: string;
  status: string;
  exit_code?: number | null;
  error_message?: string | null;
  /** #4467 / ADR-0079：该步骤是否有可按需展开的截断版 output 预览。 */
  has_output?: boolean;
  output_preview?: string | null;
  script_name?: string | null;
  script_version?: string | null;
  original_ts: string;
  created_at: string;
}

/** `GET /plan-runs/{runId}/jobs/{jobId}/timeline` 响应模型。 */
export interface PlanRunJobTimelinePayload {
  plan_run_id: number;
  job_id: number;
  total: number;
  skip: number;
  limit: number;
  items: PlanRunJobTraceItem[];
}

export interface PlanRunJobWatcherSignalItem {
  id: number;
  seq_no: number;
  category: string;
  source: string;
  detected_at: string;
  received_at: string;
  path_on_device: string;
  artifact_uri?: string | null;
  device_log_event_id?: string | null;
  size_bytes?: number | null;
}

/** `GET /plan-runs/{runId}/jobs/{jobId}/watcher-signals` 响应模型。 */
export interface PlanRunJobWatcherSignalsPayload {
  plan_run_id: number;
  job_id: number;
  total: number;
  skip: number;
  limit: number;
  items: PlanRunJobWatcherSignalItem[];
}

export interface WatcherCategory {
  category: string;                      // AEE / VENDOR_AEE / ANR / TOMBSTONE / MOBILELOG
  count: number;
  affected_device_count: number;
  trend_change: number;                  // current window - previous (same length) window
  latest_device_serial?: string | null;
  latest_detected_at?: string | null;
}

export interface WatcherPlatformBucket {
  platform: string;
  categories: WatcherCategory[];
  total: number;
  affected_device_count: number;
  /** RUNNING Job 覆盖的去重设备数（无 watcher 信号时也展示平台桶） */
  running_device_count?: number;
  /** 本 PlanRun 内该平台去重参与设备数（终态无 RUNNING 时兜底展示） */
  participating_device_count?: number;
  /**
   * R4-b b1（ADR-0032 v0.9 裁决 2026-09-15）：该平台是否有采集实现。
   * false → 展示「平台未支持」，区分「没有异常」与「平台未支持」。
   * 缺省（旧后端）视作 true。
   */
  reconciler_supported?: boolean;
}

export interface PackageStat {
  package_name: string;                  // 空 / 缺失统一归 "unknown"
  crash_count: number;                   // AEE + COALESCE(extra.event_type,'CRASH')='CRASH',按 nfs_path 去重
  vendor_crash_count: number;            // VENDOR_AEE 同条件
  anr_count: number;                     // category=ANR OR extra.event_type='ANR',按 path_on_device 去重
  latest_detected_at?: string | null;
}

export interface AeeBreakdown {
  crash_count: number;                   // 跨包累加(与 vendor_crash 互斥)
  vendor_crash_count: number;
  anr_count: number;
  packages: string[];                    // distinct package_name(已合并 unknown 桶)
  by_package: PackageStat[];             // 按 crash + vendor_crash + anr 总数 DESC,平局 pkg ASC
}

export type WatcherTimeScope = 'all' | '15m' | '1h' | '6h' | '24h';

export interface PackageSubtypeCount {
  subtype: string;
  /** #1956：同 subtype 可能来自不同分组（如 AEE 与 UNIVIEW 都有 ANR），故带 group。 */
  group?: 'AEE' | 'VENDOR_AEE' | 'UNIVIEW' | string;
  count: number;
}

export interface SubtypeDistribution {
  subtype: string;
  group: 'AEE' | 'VENDOR_AEE' | string;
  count: number;
  share: number;
}

export interface PackageRanking {
  package_name: string;
  total_count: number;
  affected_device_count: number;
  latest_detected_at?: string | null;
  subtype_breakdown: PackageSubtypeCount[];
}

export interface CrashDetailEntry {
  package_name: string;
  subtype: string;
  group: string;
  device_serial: string;
  detected_at: string | null;
  entry_origin?: string | null;
  /** #4469：UNIVIEW 事件精简可读摘要与原因字段 */
  event_summary?: string | null;
  pwroff_reason?: string | null;
  reboot_reason?: string | null;
  kick_datetime?: string | null;
  hint_category?: 'environment_power' | 'kernel_panic' | string | null;
}

export interface AeeDashboardSection {
  total_events: number;
  affected_device_count: number;
  top_package_name?: string | null;
  top_subtype?: string | null;
  subtype_distribution: SubtypeDistribution[];
  package_ranking: PackageRanking[];
}

export interface WatcherSummary {
  plan_run_id: number;
  window_minutes?: number | null;
  time_scope?: WatcherTimeScope | string;
  window_start_at: string;
  window_end_at: string;
  categories: WatcherCategory[];
  total: number;
  affected_device_count: number;
  total_devices: number;
  abnormal_rate: number;                 // affected / total_devices（ADR-0048：不再与阈值比较）
  supports_origin_split?: boolean;
  current_run?: AeeDashboardSection;
  preexisting?: AeeDashboardSection;
  // M0/PR #2: reconciler signal 附带 extra 才会填充;无关联 Job 走早返回 → null
  aee_breakdown?: AeeBreakdown | null;
  // M0/C-6 (§2.4 #5): 该 PlanRun 下 Job 的 watcher 能力快照(后端取最"降级"的一档)。
  //   'unavailable' → reconciler 单通道模式(PlanRun 详情顶栏降级徽章);
  //   其余值 / null → 不显示徽章。来源 JobInstance.watcher_capability。
  watcher_capability?: string | null;
  // ADR-0025 Sprint 3: 运行日志归档状态（控制面按需拉取聚合）；无关联 Job 时 null
  archive?: WatcherArchive | null;
  platform_buckets?: WatcherPlatformBucket[];
}

export interface WatcherAgentOpsMetrics {
  pruned_total: number;
  local_disk_usage_pct: number | null;
  spill_cycles: number;
  spilled_total: number;
}

export type DedupScanStatus = 'pending' | 'scanned' | 'merged' | null;

export interface WatcherSignalLinkStats {
  total_signals: number;
  linked_signals: number;
  unlinked_linkable: number;
  signal_only_signals: number;
  /** 含「尚未归档」的 signal，会因此偏低——不是故障率。 */
  link_rate: number;
  /** job 完全没有 DLE 行：按 ADR-0028 事件仍在 Agent 本地，尚未归档。 */
  not_yet_archived: number;
  /** job 有 DLE 但无匹配 signal_seq_no：不源自 signal，链接不了。 */
  unlinkable: number;
  /** 匹配的 DLE 存在却没链上：唯一的真故障，sweep 可修。 */
  unlinked_fixable: number;
  /** 告警用：只算「已链接 + 真故障」。 */
  fixable_link_rate: number;
}

export interface WatcherArchive {
  ops_metrics: WatcherAgentOpsMetrics;
  scan_status?: DedupScanStatus;
  scan_triggered_at?: string | null;
  signaled_jobs?: number;
  pending_jobs?: number;
  failed_jobs?: number;
  link_stats?: WatcherSignalLinkStats | null;
  /** Authoritative readiness for final archive extraction. */
  readiness?: {
    ready: boolean;
    reason?: string | null;
  } | null;
  /** Compatibility with backends exposing the readiness boolean directly. */
  ready_for_extract?: boolean;
}

export interface PlanRunLogEvent {
  id: string;
  serial: string;
  platform: string;
  event_type: string;
  event_subtype?: string | null;
  state: string;
  local_path: string;
  remote_path?: string | null;
  detected_at: string;
  device_timestamp?: string | null;
  job_id?: number | null;
  host_id: string;
  signal_seq_no?: number | null;
  /** B8 G7：该事件已有已校验代表证据——即使 PRUNED/无 remote_path 也可从证据区下载。 */
  delivery_evidence?: boolean;
  /** #4469：UNIVIEW 事件精简可读摘要（来自 unievent_info） */
  event_summary?: string | null;
  pwroff_reason?: string | null;
  reboot_reason?: string | null;
  kick_datetime?: string | null;
  hint_category?: 'environment_power' | 'kernel_panic' | string | null;
}

export interface PlanRunLogEventsPayload {
  plan_run_id: number;
  data_authority: 'device_log_event';
  total: number;
  items: PlanRunLogEvent[];
  /**
   * #2288：该 run 的 DLE 里**实际出现过**的平台全集（不随 `limit`/`platform` 收窄）。
   * 筛选选项一旦派生自「已加载行」，单平台主导 + `MAX_LIMIT=500` 就永远翻不到其它平台。
   */
  platforms?: string[];
}

/** 去重产物行（`PlanRunArtifact`）。对应后端 `DedupArtifactOut`。 */
export interface DedupArtifact {
  id: number;
  host_id: string | null;
  storage_uri: string;
  artifact_type: string;
  size_bytes: number | null;
  created_at: string | null;
}

/**
 * 本轮 scan 完备性（`run_context.archive`）。
 *
 * 写入方 `dedup_scan.record_scan_archive_state`；后端 `DedupScanArchiveOut` 声明为
 * `extra="allow"`（未知键透传），故这里同样允许索引签名——新增键不该在类型层被否认。
 */
export interface DedupScanArchive {
  hosts_triggered?: number;
  scan_artifacts_registered?: number;
  hosts_with_artifacts?: number;
  hosts_not_acked?: number;
  /** (host, 平台) 对口径（#2271）：阶段判定以它为准；老数据无此键时回落 host 口径。 */
  units_satisfied?: number;
  units_expected?: number;
  hosts_expected?: number;
  [key: string]: unknown;
}

/**
 * 一个分区（实际 PlanRun × 平台）的状态（ADR-0062 D13/D16，B8 G7）。
 *
 * `delivery` 只在「先去重」分区存在；现行分区的 delivery 为 null。
 * `delivery.occurrences` 是发生数（issue_occurrence 去重），`observed_events`
 * 是 DLE 观察数——两者不是同一口径（#3886）。
 */
export interface DedupPartition {
  platform: string;
  mode: 'CURRENT' | 'DEDUP_FIRST' | string;
  mode_recorded: boolean;
  delivery?: {
    status: string;
    reason: string;
    archive_complete: boolean;
    version_no: number | null;
    software_versions: string[];
    round_ids: number[];
    coverage: { expected: number; covered: number; missing: Array<Record<string, unknown>> };
    issues: number;
    occurrences: number;
    machines: number;
    observed_events: number;
    representatives: { selected: number; published: number; pending: number; failed: number };
    gaps: Array<Record<string, unknown>>;
    pending_items: unknown[];
    primary_folders: string[];
  } | null;
  observed_events?: number | null;
  machines?: number | null;
  rounds: Array<{
    round_no: number;
    kind: string;
    status: string;
    merge_status: string | null;
    merge_generation: number;
    closed_at: string | null;
  }>;
  capabilities: {
    extract: boolean;
    current_merge: boolean;
    delivery_merge: boolean;
    delivery_download: boolean;
  };
}

/** `GET /plan-runs/{id}/dedup/status`。对应后端 `DedupStatusOut`（#2129 契约对拍轴线 C）。 */
export interface DedupStatusPayload {
  plan_run_id: number;
  artifacts: DedupArtifact[];
  archive?: DedupScanArchive | null;
  scan_failed?: boolean;
  /** B8 G7：按分区的模式、覆盖、交付与缺口。 */
  partitions?: DedupPartition[];
}

/** 本轮 scan 未纳入的主机。对应后端 `DedupSkippedHostOut`（#2187 轴线 C）。 */
export interface DedupSkippedHost {
  host_id: string;
  status: string;
}

/** `POST /plan-runs/{id}/dedup/scan`。对应后端 `DedupScanTriggerOut`（#2187 轴线 C）。 */
export interface DedupScanTriggerPayload {
  plan_run_id: number;
  enqueued: string;
  is_final: boolean;
  triggered_hosts: string[];
  skipped_offline: DedupSkippedHost[];
  skipped_retired: DedupSkippedHost[];
}

/** `POST /plan-runs/{id}/dedup/merge`。对应后端 `DedupMergeTriggerOut`（#2187 轴线 C）。 */
export interface DedupMergeTriggerPayload {
  status: string;
  plan_run_id: number;
  scan_round_id: string | null;
  round_started_at: string | null;
}

/** `POST /plan-runs/{id}/dedup/extract`。对应后端 `DedupExtractOut`（#2187 轴线 C）。 */
export interface DedupExtractPayload {
  plan_run_id: number;
  jira_dir: string;
  extracted_count: number;
}

/** `POST /jira/runs`。对应后端 `JiraRunStartOut`（#2187 轴线 C）。 */
export interface JiraRunStartPayload {
  console_run_id: string;
  room: string;
  vendor: string;
  stage: string;
  source: string;
  jira_project_key: string | null;
}

/** `POST /jira/runs/{id}/cancel`。对应后端 `JiraRunCancelOut`（#2187 轴线 C）。 */
export interface JiraRunCancelPayload {
  console_run_id: string;
  canceled: boolean;
}

/** `POST /plan-runs/hosts/{id}/reload-config`。对应后端 `DedupAgentConfigReloadOut`（#2187 轴线 C）。 */
export interface AgentConfigReloadPayload {
  host_id: string;
  command: string;
  status: string;
}

/** 单条 compat_rerun_supply。对应后端 `CompatRerunSupplyItemOut`（#4080 轴线 C）。 */
export interface CompatRerunSupplyItem {
  supply_id: number;
  compat_rerun_id: number;
  plan_run_id: number;
  platform: string;
  request_key: string;
  delivery_version_id: number | null;
  dle_id: string;
  state: string;
  attempts: number;
  destination_rel_path: string | null;
  executor_host_id: string;
  checksum: string | null;
  size_bytes: number | null;
  failure_reason: string | null;
}

/** `POST /plan-runs/{id}/dedup/compat-rerun-supply`。对应后端 `CompatRerunSupplyRequestOut`（#4080 轴线 C）。 */
export interface CompatRerunSupplyRequestPayload {
  compat_rerun_id: number;
  request_key: string;
  delivery_version_id: number;
  delivery_version_no: number;
  status: string;
  created_count: number;
  supplies: CompatRerunSupplyItem[];
}

/** ADR-0030 P2 — PlanRun 逐条用例结果。 */
export interface TestCaseResultRow {
  id: number;
  plan_run_id: number;
  job_id: number;
  suite_id: number | null;
  case_id: number | null;
  case_name: string;
  status: string;
  detail: string | null;
  artifact_uri: string | null;
  run_dir: string | null;
  created_at: string;
  device_id: number | null;
  host_id: string | null;
}

export interface TestCaseResultSummary {
  total: number;
  passed: number;
  failed: number;
  error: number;
}

export interface TestCaseResultsPayload {
  items: TestCaseResultRow[];
  total: number;
  summary: TestCaseResultSummary;
}

export interface JobManualActionResult {
  job_id: number;
  plan_run_id: number;
  action: 'manual_retry' | 'manual_exit';
  status: JobStatus;
  manual_action?: string | null;
  next_retry_at?: string | null;
  current_failure_streak: number;
}

/** `POST /plan-runs/{id}/abort` 请求体（`PlanRunAbortIn`）。 */
export interface PlanRunAbortInput {
  reason?: string | null;
  /** ADR-0065 / #4206 U4 */
  force?: boolean;
}

export interface PlanRunAbortResult {
  // #1520 写侧正规化：后端模型五键**恒在**（QUEUED/PRECHECK 分支的
  // abort_requested_jobs 由缺键统一为空数组——「空」用值表达，#2089 判据）；
  // phase 实际值域含 'queued'（此前 TS union 漏配，枚举双端对齐修正）。
  plan_run_id: number;
  status: string;
  phase: 'precheck' | 'running' | 'queued';
  aborted_jobs: number[];
  abort_requested_jobs: number[];
  /** ADR-0065 / #4206 U4 */
  already_terminal?: boolean;
  force_requested_before_complete_settled?: boolean;
  force_unsupported_hosts?: string[];
}

export interface PlanRunDispatchRetryResult {
  plan_run_id: number;
  status: string;
  /** #1520 写侧正规化：唯一返回路径恒带 dispatch_state。 */
  dispatch_state: PlanDispatchState;
}

// ─── ResourcePool ────────────────────────────────────────────────────────────────

export interface ResourcePool {
  id: number;
  name: string;
  resource_type: string;
  config: Record<string, unknown>;
  max_concurrent_devices: number;
  host_group: string | null;
  is_active: boolean;
}

export interface ResourcePoolLoad {
  id: number;
  name: string;
  resource_type: string;
  max_concurrent_devices: number;
  current_devices: number;
  host_group?: string | null;
  is_active: boolean;
  /** 列表展示用公网字段（ssid/router_ip 等），不含 password。 */
  config?: Record<string, unknown>;
}

export interface ResourcePoolCreatePayload {
  name: string;
  resource_type?: string;
  config?: Record<string, unknown>;
  max_concurrent_devices?: number;
  host_group?: string | null;
  is_active?: boolean;
}

// ─── Network Supply Sessions (ADR-0066 D2/D7) ──────────────────────────────────

export type NetworkResourceType = 'wifi' | 'usb_net';
export type NetworkEgressType = 'direct' | 'vpn';
export type NetworkSessionStatus =
  | 'RESERVED'
  | 'PROVISIONING'
  | 'ACTIVE'
  | 'RELEASING'
  | 'RELEASE_FAILED'
  | 'RELEASED';
export type NetworkSessionSource = 'job' | 'manual';

export interface NetworkSession {
  id: number;
  device_id: number;
  device_serial: string | null;
  host_id: string;
  resource_pool_id: number;
  pool_name: string | null;
  resource_type: NetworkResourceType | string;
  egress: NetworkEgressType | string;
  source: NetworkSessionSource | string;
  plan_run_id: number | null;
  job_instance_id: number | null;
  lease_id: number | null;
  generation: number | null;
  legacy_path: boolean;
  status: NetworkSessionStatus | string;
  release_reason: string | null;
  assigned_ip: string | null;
  usb_devpath: string | null;
  created_by: string | null;
  expires_at: string | null;
  created_at: string | null;
  updated_at: string | null;
  released_at: string | null;
  usbnet_grant?: string;
  usbnet_grant_exp?: number | null;
}

export interface ManualNetworkEnablePayload {
  device_id: number;
  resource_pool_id: number;
  ttl_seconds?: number;
}

export interface NetworkSessionAuditOverridePayload {
  reason_category: string;
  evidence_ref: string;
}

export interface NetworkSessionAuditOverrideResult {
  session: NetworkSession;
  closed_debt_count: number;
  lease_released: boolean;
  lease_converted_to_debt: boolean;
  open_debt_count: number;
  usbnet_revoke_directive: {
    session_id: number;
    generation: number;
    device_serial: string;
    host_id: string;
    usb_devpath: string | null;
  } | null;
}

// ─── 平台 AI 助手（ADR-0031，/api/v1/ai-assistant）─────────────────────────────

export type AiMessageRole = 'user' | 'assistant' | 'tool' | 'system';

export type AiMessageStatus = 'pending' | 'running' | 'completed' | 'failed';

export type AiActionStatus =
  | 'proposed'
  | 'approved'
  | 'rejected'
  | 'expired'
  | 'running'
  | 'succeeded'
  | 'failed'
  | 'cancelled';

/** GET /config 返回——api_key 永不回明文，只回掩码。 */
export interface AiAssistantConfig {
  base_url: string;
  model: string;
  /** 如 `sk-***abcd`；null = 未配置 */
  api_key_masked: string | null;
  enabled: boolean;
  temperature: number;
  max_turns: number;
  /** 自动执行链累计续轮上限（#1227） */
  max_auto_continuations: number;
  request_timeout_seconds: number;
  /** T1 测试门禁收回开关：true = 测试类工具也走审批 */
  t1_require_confirm: boolean;
  /** 免确认白名单（仅 T2 级低危工具可加入，后端校验） */
  auto_approve_tools: string[];
  /** T2b 按 plan_id 自动派发白名单（仅 dispatch_plan_run） */
  t2b_auto_dispatch_allowlist: T2bAutoDispatchAllowlistEntry[];
  updated_at?: string | null;
}

export interface T2bAutoDispatchAllowlistEntry {
  plan_id: number;
  max_devices: number;
  tools: string[];
}

/** PUT /config——api_key 留空（不传字段）= 不变更。 */
export interface AiAssistantConfigUpdate {
  base_url?: string;
  model?: string;
  api_key?: string;
  enabled?: boolean;
  temperature?: number;
  max_turns?: number;
  max_auto_continuations?: number;
  request_timeout_seconds?: number;
  t1_require_confirm?: boolean;
  auto_approve_tools?: string[];
  t2b_auto_dispatch_allowlist?: T2bAutoDispatchAllowlistEntry[];
}

export interface AiConnectionTestResult {
  ok: boolean;
  /** 握手往返延迟；ok=false 时为 null */
  latency_ms: number | null;
  model: string;
  /** ok=false 时的归一化错误说明（含错误码，如 ai_auth_error） */
  error: string | null;
}

export interface AiChatSession {
  id: number;
  title: string;
  created_at: string;
  updated_at?: string | null;
}

export interface AiToolCallInfo {
  id: string;
  name: string;
  arguments: Record<string, unknown>;
}

export interface AiChatMessageMeta {
  usage?: { prompt_tokens: number; completion_tokens: number } | null;
  latency_ms?: number | null;
  error?: string | null;
  /** 非 null = 本条助手消息附带一个待审批/已流转的操作卡 */
  proposed_action_id?: number | null;
  /** #1219：一轮多个待审批动作的完整关联集合（旧消息可能只有单数键） */
  proposed_action_ids?: number[] | null;
}

export interface AiChatMessage {
  id: number;
  session_id: number;
  role: AiMessageRole;
  content: string;
  tool_calls: AiToolCallInfo[];
  tool_call_id: string | null;
  status: AiMessageStatus;
  meta: AiChatMessageMeta;
  created_at: string;
}

export interface AiAssistantAction {
  id: number;
  session_id: number;
  tool_name: string;
  params: Record<string, unknown>;
  status: AiActionStatus;
  console_run_id: string | null;
  result_summary: string | null;
  preview_text: string | null;
  requested_by?: string | null;
  decided_by: string | null;
  created_at: string;
  decided_at: string | null;
}

export interface AiPendingAction {
  id: number;
  tool_name: string;
  preview_text: string | null;
  requested_by: string | null;
  created_at: string;
}

/** GET /actions/{id}/log —— 镜像 jira-run 的日志读取契约。 */
export interface AiActionLogEntry {
  seq: number;
  ts: string | null;
  stream: 'stdout' | 'stderr';
  line: string;
}

/** #2629：一个真实写入过的筛选值 + 全表条数（GET /audit-logs/facets）。 */
export interface AuditFacetValue {
  value: string;
  count: number;
}

/** 审计筛选候选。**值域来自实际写入的记录**，不是前端清单——
 *  前端硬编码词表时曾出现 6 个「选中即 0 条」的死选项（#2629）。 */
export interface AuditFacets {
  resource_types: AuditFacetValue[];
  actions: AuditFacetValue[];
}
