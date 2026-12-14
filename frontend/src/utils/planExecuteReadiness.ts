import { hostLabel } from '@/utils/hostDisplay';
export interface ReadinessDevice {
  id: number;
  serial: string;
  /** #2649：serial 为占位/重复值（后端读时派生）——选机侧提示用 */
  serial_suspect?: boolean;
  model?: string | null;
  product?: string | null;
  host_id?: string | number | null;
  /** ADR-0029 / ADR-0067：归属项目 key 与归属来源（用于按项目选机与预设预检） */
  project_key?: string | null;
  attribution_source?: 'mapped' | 'unmapped' | null;
  status: string;
  adb_connected?: boolean | null;
  adb_state?: string | null;
  build_display_id?: string | null;
  tags?: string[] | null;
  /** ADR-0057 D4 第 4 面：已退役设备不可派发（#2962 B） */
  retired_at?: string | null;
  /** #2962 A：陈旧设备（OFFLINE 且 7 天未见）默认不进新目标 */
  is_stale?: boolean;
  /** ADR-0063 D7 / #3918：vbus 槽位 USB 在位 */
  usb_presence?: { state: string; host_online?: boolean } | null;
  /** #4468：设备 USB 供电限流（mA，≤500 为低流口） */
  usb_current_max_ma?: number | null;
  usb_power_type?: string | null;
  /** ADR-0061：按专项的归还状态；任一专项为 `debt` 即有欠账（D4 第 2 条：欠账设备不放行） */
  return_state?: Record<string, { state?: string } | null | undefined> | null;
  /**
   * ADR-0063 D7 第 6 条：只在选中 vbus 刷机计划时由派发页标记——OFFLINE 且槽位报告关机态的设备
   * 可以勾选。后端 `run/preview` 与 D4 准入仍是最终依据。
   */
  vbus_selectable?: boolean;
}

function hasReturnDebt(device: ReadinessDevice): boolean {
  return Object.values(device.return_state ?? {}).some(entry => entry?.state === 'debt');
}

/**
 * ADR-0063 D7 第 6 条：OFFLINE、在役、无欠账、在线主机报告槽位为关机态（0e8d:2046）。
 * 所有选机入口（表格、矩阵、筛选、批量、草稿恢复）都经 `isSchedulable` 用这一个判定；
 * 欠账拦截放在这里，避免某个入口漏掉（复核 #3921 第 1 轮 P2）。
 */
export function isVbusPoweredOffCandidate(device: ReadinessDevice): boolean {
  return device.status === 'OFFLINE'
    && !device.retired_at
    && !hasReturnDebt(device)
    && device.usb_presence?.state === 'powered_off'
    && device.usb_presence?.host_online === true;
}

/** 选中 vbus 刷机计划时给关机候选打 `vbus_selectable`；其余情况原样返回（同一引用）。 */
export function markVbusSelectable<T extends ReadinessDevice>(devices: T[], vbusFlash: boolean): T[] {
  if (!vbusFlash) return devices;
  return devices.map(device => (isVbusPoweredOffCandidate(device) ? { ...device, vbus_selectable: true } : device));
}

export interface ReadinessHost {
  id: string | number;
  name?: string | null;
  ip?: string | null;
  status: string;
  /** ADR-0038 D5：退役主机的设备不可派发（派发面 fail-closed 的 UI 侧同口径） */
  retired_at?: string | null;
}

export interface CapacityOverflowHost {
  id: string | number;
  name?: string | null;
  ip?: string | null;
  status?: string;
  health?: {
    status?: string | null;
    reasons?: string[];
  } | null;
  capacity?: {
    effective_slots?: number;
    available_slots?: number;
    active_jobs?: number;
    active_devices?: number;
    online_healthy_devices?: number;
  } | null;
}

export interface CapacityOverflowWarning {
  hostId: string;
  hostLabel: string;
  selected: number;
  effectiveSlots: number;
  message: string;
}

export interface CapacityPlanRow {
  hostId: string;
  hostLabel: string;
  selected: number;
  effectiveSlots: number | null;
  immediate: number | null;
  queued: number | null;
  healthStatus: string | null;
  healthReasons: string[];
}

export interface NodeSortEntry {
  id: string;
  label: string;
}

function parseIpv4(value: string): number[] | null {
  const match = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(value.trim());
  if (!match) return null;
  return [Number(match[1]), Number(match[2]), Number(match[3]), Number(match[4])];
}

/**
 * 节点侧栏固定排序：IPv4 按八位组数值序，IP 优先于非 IP 名称，
 * 非 IP 之间按 numeric localeCompare，unassigned 恒置底。
 * 避免设备列表轮询刷新导致侧栏顺序漂移。
 */
export function compareNodeEntries(a: NodeSortEntry, b: NodeSortEntry): number {
  const aUnassigned = a.id === 'unassigned';
  const bUnassigned = b.id === 'unassigned';
  if (aUnassigned !== bUnassigned) return aUnassigned ? 1 : -1;
  const aIp = parseIpv4(a.label);
  const bIp = parseIpv4(b.label);
  if (aIp && bIp) {
    for (let i = 0; i < 4; i += 1) {
      if (aIp[i] !== bIp[i]) return aIp[i] - bIp[i];
    }
    return 0;
  }
  if (aIp) return -1;
  if (bIp) return 1;
  return a.label.localeCompare(b.label, undefined, { numeric: true });
}

/**
 * 按节点对比「本次选中数 vs effective_slots（剩余可派发槽位）」。
 * effective_slots 缺失时不告警，避免心跳未到/过期导致误报。
 */
export function evaluateCapacityOverflow(
  selectedDevices: ReadinessDevice[],
  hosts: CapacityOverflowHost[],
): CapacityOverflowWarning[] {
  const hostMap = new Map(hosts.map(host => [String(host.id), host]));
  const counts = new Map<string, number>();
  for (const device of selectedDevices) {
    const hostId = String(device.host_id ?? 'unassigned');
    if (hostId === 'unassigned') continue;
    counts.set(hostId, (counts.get(hostId) ?? 0) + 1);
  }
  const warnings: CapacityOverflowWarning[] = [];
  for (const [hostId, selected] of counts) {
    const host = hostMap.get(hostId);
    const slots = host?.capacity?.effective_slots;
    if (typeof slots !== 'number' || !Number.isFinite(slots)) continue;
    if (selected <= slots) continue;
    const label = hostLabel(host, hostId);
    warnings.push({
      hostId,
      hostLabel: label,
      selected,
      effectiveSlots: slots,
      message: `节点 ${label} 本次选中 ${selected} 台，超出剩余可派发槽位 ${slots} 个，将排队执行`,
    });
  }
  return warnings;
}

export function buildCapacityPlan(
  selectedDevices: ReadinessDevice[],
  hosts: CapacityOverflowHost[],
): CapacityPlanRow[] {
  const hostMap = new Map(hosts.map(host => [String(host.id), host]));
  const counts = new Map<string, number>();
  for (const device of selectedDevices) {
    const hostId = String(device.host_id ?? 'unassigned');
    counts.set(hostId, (counts.get(hostId) ?? 0) + 1);
  }

  return Array.from(counts, ([hostId, selected]) => {
    const host = hostMap.get(hostId);
    const rawSlots = host?.capacity?.effective_slots;
    const effectiveSlots = typeof rawSlots === 'number' && Number.isFinite(rawSlots)
      ? Math.max(0, Math.floor(rawSlots))
      : null;
    const label = hostLabel(host, hostId);
    return {
      hostId,
      hostLabel: label,
      selected,
      effectiveSlots,
      immediate: effectiveSlots == null ? null : Math.min(selected, effectiveSlots),
      queued: effectiveSlots == null ? null : Math.max(0, selected - effectiveSlots),
      healthStatus: host?.health?.status ?? host?.status ?? null,
      healthReasons: host?.health?.reasons ?? [],
    };
  }).sort((a, b) => compareNodeEntries(
    { id: a.hostId, label: a.hostLabel },
    { id: b.hostId, label: b.hostLabel },
  ));
}

export interface DeviceReadinessRow {
  device: ReadinessDevice;
  host: ReadinessHost | undefined;
  reasons: string[];
  ready: boolean;
}

export function buildDeviceReadinessRows(
  devices: ReadinessDevice[],
  hosts: ReadinessHost[],
): DeviceReadinessRow[] {
  const hostMap = new Map(hosts.map(host => [String(host.id), host]));
  return devices.map(device => {
    const reasons: string[] = [];
    const host = device.host_id != null ? hostMap.get(String(device.host_id)) : undefined;
    // #786：后端 DeviceOut 全仓零产出 `schedulable`，原「后端权威准入」分支恒走 status
    // 兜底；改为直接以 status 判定，不再假装存在后端准入决策。
    // ADR-0063 D7 第 6 条：vbus 刷机计划下的关机候选——离线 / ADB / 陈旧是预期状态，不算阻断。
    const vbusPoweredOff = device.vbus_selectable === true;
    if (device.status !== 'ONLINE' && !vbusPoweredOff) reasons.push('设备不可调度');
    // ADR-0057 D4 第 4 面（#2962 B）：退役是人工确认的终态——与主机退役同口径，
    // 明确提示「已退役」而不是混进「设备不可调度」。
    if (device.retired_at) reasons.push('设备已退役');
    // #2962 A：陈旧（OFFLINE 且 7 天未见）只提示，不改变既有可调度判定
    // （陈旧本身已由 status 挡下；这里让运维看到「为什么这台不该再选」）。
    else if (device.is_stale && !vbusPoweredOff) reasons.push('设备陈旧（>7 天未见）');
    if (device.adb_state === 'unauthorized'
      || (!vbusPoweredOff && (device.adb_connected === false || ['offline', 'unknown'].includes(device.adb_state ?? '')))) {
      reasons.push(`ADB ${device.adb_state || '离线'}`);
    }
    if (host?.retired_at) reasons.push('节点已退役');
    else if (host && host.status !== 'ONLINE') reasons.push('节点离线');
    return { device, host, reasons, ready: reasons.length === 0 };
  });
}

export function summarizeDeviceReadiness(
  devices: ReadinessDevice[],
  rowsByDeviceId: Map<number, DeviceReadinessRow>,
) {
  const rows = devices
    .map((device) => rowsByDeviceId.get(device.id))
    .filter((row): row is DeviceReadinessRow => row != null);
  const byHost = new Map<string, { label: string; total: number; ready: number }>();
  rows.forEach(row => {
    const key = String(row.device.host_id ?? 'unassigned');
    const current = byHost.get(key) ?? { label: hostLabel(row.host, key), total: 0, ready: 0 };
    current.total += 1;
    if (row.ready) current.ready += 1;
    byHost.set(key, current);
  });
  return {
    rows,
    byHost: Array.from(byHost.values()),
    readyCount: rows.filter(row => row.ready).length,
    blockedCount: rows.filter(row => !row.ready).length,
    blockedDeviceIds: rows.filter(row => !row.ready).map(row => row.device.id),
    warnings: [
      ...((new Set(devices.map(device => device.build_display_id).filter(Boolean))).size > 1 ? ['已选设备包含多个版本'] : []),
      ...((new Set(devices.map(device => device.model).filter(Boolean))).size > 1 ? ['已选设备包含多个型号'] : []),
      ...(devices.some(device => !device.build_display_id) ? ['部分设备缺少版本信息'] : []),
    ],
    passed: devices.length > 0 && rows.length === devices.length && rows.every(row => row.ready),
  };
}

export function evaluateDeviceReadiness(devices: ReadinessDevice[], hosts: ReadinessHost[]) {
  const rows = buildDeviceReadinessRows(devices, hosts);
  const rowsByDeviceId = new Map(rows.map(row => [row.device.id, row]));
  return summarizeDeviceReadiness(devices, rowsByDeviceId);
}
