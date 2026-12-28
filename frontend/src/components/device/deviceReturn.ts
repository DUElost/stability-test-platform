/** ADR-0061 D1/D5 展示口径（#3723 U6）。
 *
 * 机器值 → 界面用语集中在这里：解除结果六值、专项归还状态、来源、
 * 设备级聚合。未知值一律原样返回，调用方不得抛错（激活前的兼容空态）。
 */

export type ReturnStateEntry = {
  state: string;
  source?: string;
  updated_at?: string;
  [key: string]: unknown;
};

export const DISARM_RESULT_LABELS: Record<string, string> = {
  confirmed: '已确认',
  executed_unverified: '已执行未验证',
  failed: '失败',
  readback_failed: '回读失败',
  not_executed: '未执行',
  incomplete: '未完成',
};

export function disarmResultLabel(value: string): string {
  return DISARM_RESULT_LABELS[value] ?? value;
}

/** 事件屏障义务族（仅在 returnState 存在条目时参与聚合，缺失不拉低已归还）。 */
export const FLASH_INTEGRITY_FAMILY = 'flash_integrity' as const;
export const AGING_DDR_FAMILY = 'aging-ddr' as const;
export const EVENT_SCOPED_FAMILIES = [FLASH_INTEGRITY_FAMILY, AGING_DDR_FAMILY] as const;

/** 常驻义务族（ADR-0061 / B13 / B18 U1 共享契约 6 族；缺失按未验证处理）。 */
export const STANDING_FAMILIES = [
  'power-cycle',
  'sleep',
  'mtbf',
  'gpu',
  'monkey',
  'usb_net',
] as const;

/** 已登记全部义务族（覆盖 OBLIGATION_FAMILIES 全部 7 族）；未知 family 保留机器值展示。 */
export const REGISTERED_FAMILIES = [...STANDING_FAMILIES, ...EVENT_SCOPED_FAMILIES] as const;

export const FAMILY_LABELS: Record<string, string> = {
  'power-cycle': '开关机',
  sleep: '休眠',
  mtbf: 'MTBF',
  gpu: 'GPU',
  monkey: 'Monkey',
  usb_net: 'USB 供网',
  flash_integrity: '刷机完整性',
  'aging-ddr': 'Aging DDR',
};

export function familyLabel(family: string): string {
  return FAMILY_LABELS[family] ?? family;
}

export const FAMILY_RETURN_STATE_LABELS: Record<string, string> = {
  returned: '已确认',
  debt: '欠账',
  unverified: '未验证',
};

export function familyReturnStateLabel(value: string): string {
  return FAMILY_RETURN_STATE_LABELS[value] ?? value;
}

/** 专项归还状态的来源（ADR-0061 D1.5）。 */
export const RETURN_SOURCE_LABELS: Record<string, string> = {
  job: 'job',
  init_check: 'init 检查',
  discharge: '清偿',
  override: '人工放行',
  stock: '存量初始化',
};

export function returnSourceLabel(value: string | null | undefined): string {
  if (!value) return '—';
  return RETURN_SOURCE_LABELS[value] ?? value;
}

/** 欠账条目的来源类型：job 或阶段 B 存量初始化。 */
export const DEBT_SOURCE_KIND_LABELS: Record<string, string> = {
  job: 'job',
  stock: '存量初始化',
};

export function debtSourceKindLabel(value: string): string {
  return DEBT_SOURCE_KIND_LABELS[value] ?? value;
}

export type DeviceReturnAggregate = 'uninitialized' | 'debt' | 'unverified' | 'returned';

/**
 * 设备级归还状态：欠账 > 未验证 > 已归还（ADR-0061 D1.4 / #4406 U4）。
 *
 * return_state 为空 = 未初始化（阶段 B 激活前），不得推断为已归还；
 * 常驻族缺失按未验证处理，事件屏障族（flash_integrity）仅在存在对应条目时参与聚合，
 * 与后端 `device_aggregate_return_state` 严格同构。
 */
export function deviceReturnAggregate(
  returnState?: Record<string, ReturnStateEntry> | null,
): DeviceReturnAggregate {
  if (!returnState || Object.keys(returnState).length === 0) return 'uninitialized';
  const states: string[] = STANDING_FAMILIES.map(
    (family) => returnState[family]?.state || 'unverified',
  );
  for (const family of EVENT_SCOPED_FAMILIES) {
    const entry = returnState[family];
    if (entry != null) {
      states.push(entry.state || 'unverified');
    }
  }
  if (states.includes('debt')) return 'debt';
  if (states.some((state) => state !== 'returned')) return 'unverified';
  return 'returned';
}

export const DEVICE_RETURN_AGGREGATE_LABELS: Record<DeviceReturnAggregate, string> = {
  uninitialized: '未初始化',
  debt: '欠账',
  unverified: '未验证',
  returned: '已归还',
};

/** 欠账自动清偿能力提示（#4406 U1/U2/U4；缺省或未知值优雅降级不抛错）。 */
export const DISCHARGE_CAPABILITY_LABELS: Record<string, string> = {
  auto_discharge: '可自动清偿',
  disarm_only_unverified: '可自动停服但机型未验证，需人工放行',
  remediation_flash: '可受控自动重刷恢复',
  manual_override_only: '仅支持人工放行',
};

export function dischargeCapabilityLabel(
  capability: string | null | undefined,
  family?: string,
): string | null {
  if (!capability) return null;
  if (capability === 'manual_override_only' && family === FLASH_INTEGRITY_FAMILY) {
    return '需确认无残留刷机进程后人工放行';
  }
  return DISCHARGE_CAPABILITY_LABELS[capability] ?? capability;
}

/** 欠账无法自动清偿的阻断原因提示（#4406 U1/U2/U4；未知值原样回退）。 */
export const DISCHARGE_BLOCKER_REASON_LABELS: Record<string, string> = {
  combination_unverified: '机型组合未验证',
  no_auto_discharge_script: '无自动解除脚本',
  remediation_disabled: '未启用自动重刷',
  force_abort: '强制中止（force_abort）',
  unknown_recovery: '失联恢复（unknown_recovery）',
  lease_lost: '租约丢失（lease_lost）',
  graceful_shutdown_unverified: '优雅关机未验证',
  source_job_terminal_info_missing: '来源作业终态缺失',
  source_job_not_clean_failed: '非洁净失败终态',
  not_onboarded: '专项未接入',
  unregistered_family: '未登记专项',
};

export function dischargeBlockerReasonLabel(reason: string | null | undefined): string | null {
  if (!reason) return null;
  return DISCHARGE_BLOCKER_REASON_LABELS[reason] ?? reason;
}

/** 人工放行原因类别（下拉固定四值，ADR-0061 D5.7 / #3723 U6）。 */
export const OVERRIDE_REASON_OPTIONS: Array<{ value: string; label: string }> = [
  { value: 'flashed', label: '已刷机' },
  { value: 'factory_reset', label: '已恢复出厂' },
  { value: 'manual_verified', label: '人工确认已停止' },
  { value: 'other', label: '其它' },
];
