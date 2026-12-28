import { useCallback, useEffect, useRef, useState } from 'react';
import { Link, useInRouterContext } from 'react-router-dom';
import {
  AlertTriangle,
  Check,
  ChevronLeft,
  ChevronRight,
  ClipboardCheck,
  Clock,
  Copy,
  Cpu,
  ExternalLink,
  FolderSync,
  HardDrive,
  Layers,
  Loader2,
  MemoryStick,
  Pencil,
  RefreshCw,
  RotateCcw,
  Server,
  ShieldCheck,
  Sparkles,
  Usb,
  X,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Progress } from '@/components/ui/progress';
import LiveConsole from '@/components/console/LiveConsole';
import { api, toApiError } from '@/utils/api';
import type { HostCapabilitiesConvergeResult } from '@/utils/api/hosts';
import {
  Sheet,
  SheetBody,
  SheetContent,
  SheetDescription,
  SheetFooter,
  SheetHeader,
  SheetTitle,
} from '@/components/ui/sheet';
import { StatusBadge } from '@/components/ui/status-badge';
import { cn } from '@/lib/utils';
import { resourceUsageBgClass, resourceUsageTextClass, TEXT } from '@/design-system/tokens';
import {
  formatBytesFromGb,
  formatDateTimeFull,
  formatDurationSeconds,
  formatLocalTime,
} from '@/utils/format';
import type {
  HostCapabilitiesMatrix,
  HostCapabilityPolicyPutPayload,
  HostCapabilityStatus,
  HostCapabilityTargetState,
  HostScriptPresence,
  ScriptPresenceItem,
  ScriptPresenceState,
} from '@/utils/api/types';
import { STATUS_CHIP } from '@/design-system/tokens';
import type {
  AgentCodeSyncStatus,
  HostTableData,
} from '@/components/network/ExpandableHostTable';

export interface HostPresenceLoad {
  status: 'loading' | 'ready' | 'error';
  data?: HostScriptPresence;
  error?: string;
}

interface HostDetailDrawerProps {
  host: HostTableData | null;
  onClose: () => void;
  isAdmin?: boolean;
  canManageWatcherAdminState?: boolean;
  onWatcherAdminStateChange?: (hostId: string | number, nextActive: boolean) => void;
  isWatcherAdminStateUpdating?: (hostId: string | number) => boolean;
  onNavigateToDevices?: (hostId: string | number) => void;
  onSetDeviceIntent?: (host: HostTableData) => void;
  onClearDeviceIntent?: (host: HostTableData) => void;
  isDeviceIntentUpdating?: (hostId: string | number) => boolean;
  onHotUpdate?: (hostId: string | number) => void;
  isHotUpdating?: (hostId: string | number) => boolean;
  onInstall?: (hostId: string | number) => void;
  isInstalling?: (hostId: string | number) => boolean;
  /** 按需脚本在位状态（仅抽屉打开时由父组件触发懒加载） */
  hasScriptPresenceLoader?: boolean;
  presence?: HostPresenceLoad;
  refreshingPresence?: boolean;
  onReloadScriptPresence?: (hostId: string | number) => void;
  onRefreshScriptPresence?: (hostId: string | number) => void;
  /** 列表内上下翻页导航（基于当前筛选排序后的主机序列） */
  currentIndex?: number;
  totalCount?: number;
  onPrev?: () => void;
  onNext?: () => void;
  /** 能力策略变更、收敛或受控回退完成后通知父页刷新主机列表/详情 */
  onCapabilitiesUpdated?: (hostId: string | number) => void;
  /** 标签与格式化工具回调由抽屉内聚，便于独立复用 */
  reasonLabels: Record<string, string>;
  usbKernelErrorLabels: Record<string, string>;
  probeTopologyLabels: Record<string, string>;
  probeVerdictLabels: Record<string, string>;
  formatHeartbeatLabel: (value?: string) => string;
}

const AGENT_SYNC_LABELS: Record<AgentCodeSyncStatus, string> = {
  matched: '已对齐',
  pending: '待上报',
  drift: '内容漂移',
  unknown: '未知',
};

function agentSyncBadgeClass(status: AgentCodeSyncStatus | undefined): string {
  switch (status) {
    case 'matched':
      return 'bg-success/10 text-success-text';
    case 'pending':
      return 'bg-info/10 text-info-text';
    case 'drift':
      return 'bg-destructive/10 text-destructive-text';
    default:
      return 'bg-muted/50 text-muted-foreground';
  }
}

const SCRIPT_PRESENCE_LABELS: Record<ScriptPresenceState, string> = {
  present: '在位',
  missing: '缺失',
  mismatch: '内容不符',
  unknown: '未知',
  n_a: '不适用',
  maintenance: '维护窗',
};

const SCRIPT_PRESENCE_ORDER: Record<ScriptPresenceState, number> = {
  missing: 0,
  mismatch: 1,
  unknown: 2,
  maintenance: 3,
  present: 4,
  n_a: 5,
};

function scriptPresenceStateClass(state: ScriptPresenceState): string {
  switch (state) {
    case 'present':
      return 'bg-success/10 text-success-text';
    case 'missing':
    case 'mismatch':
      return 'bg-destructive/10 text-destructive-text';
    case 'maintenance':
      return 'bg-warning/10 text-warning-text';
    default:
      return 'bg-muted/50 text-muted-foreground';
  }
}

function sortScriptPresenceItems(items: ScriptPresenceItem[]): ScriptPresenceItem[] {
  return [...items].sort((a, b) => {
    const byState = SCRIPT_PRESENCE_ORDER[a.state] - SCRIPT_PRESENCE_ORDER[b.state];
    if (byState !== 0) return byState;
    return `${a.name}@${a.version}`.localeCompare(`${b.name}@${b.version}`);
  });
}

function formatUsagePercent(value: number | null | undefined, digits = 1): string {
  if (value == null || !Number.isFinite(value)) return '未知';
  return `${value.toFixed(digits)}%`;
}

const CAPABILITY_STAGE_LABEL: Record<string, { label: string; tone: string }> = {
  ready: { label: '已就绪', tone: STATUS_CHIP.success },
  disabled_by_policy: { label: '按策略禁用', tone: STATUS_CHIP.muted },
  pending_verify: { label: '待心跳核验', tone: 'bg-info/10 text-info-text border border-info/20' },
  in_progress: { label: '收敛中', tone: STATUS_CHIP.warning },
  pending_converge: { label: '待收敛', tone: STATUS_CHIP.warning },
  missing: { label: '未补齐', tone: STATUS_CHIP.warning },
  conflict: { label: '策略冲突', tone: STATUS_CHIP.destructive },
  blocked: { label: '阻塞', tone: STATUS_CHIP.destructive },
  failed: { label: '失败', tone: STATUS_CHIP.destructive },
  manual_required: { label: '待人工处理', tone: STATUS_CHIP.destructive },
  rolled_back: { label: '已回退', tone: STATUS_CHIP.muted },
  unconfigured: { label: '未配置', tone: STATUS_CHIP.muted },
};

const TARGET_STATE_LABELS: Record<HostCapabilityTargetState, string> = {
  enabled: '启用',
  disabled: '禁用',
  unconfigured: '未配置',
};

function deriveFallbackCapabilities(host: HostTableData | null): HostCapabilityStatus[] {
  if (!host?.capabilities) return [];
  return Object.values(host.capabilities).map((s) => ({
    capability_id: s.capability_id,
    display_name: s.capability_id === 'usb_net' ? 'USB 反向供网 (usb_net)' : '刷机前置环境 (flash)',
    target_state: (s.target_state as HostCapabilityTargetState) || 'unconfigured',
    convergence_stage: s.convergence_stage || 'unconfigured',
    reported: Boolean(s.reported),
    ready: Boolean(s.ready),
    policy_version: 0,
    missing_items: s.missing_count > 0 ? [`共 ${s.missing_count} 项待补齐`] : [],
    rollback_available: false,
    verify_pubkey_configured: true,
    confirmed_at: s.confirmed_at ?? null,
  }));
}

function capabilityStageDisplay(cap: HostCapabilityStatus): { label: string; tone: string } {
  if (cap.ready && cap.target_state !== 'disabled') {
    return CAPABILITY_STAGE_LABEL.ready;
  }
  return (
    CAPABILITY_STAGE_LABEL[cap.convergence_stage] ?? {
      label: cap.convergence_stage,
      tone: STATUS_CHIP.muted,
    }
  );
}

interface OnlineUsbPortCandidate {
  devpath: string;
  serial: string;
  model?: string | null;
}

function formatCapabilityDisplayName(cap: HostCapabilityStatus): string {
  const suffix = ` (${cap.capability_id})`;
  if (cap.display_name.endsWith(suffix)) {
    return cap.display_name.slice(0, -suffix.length);
  }
  return cap.display_name;
}

function parseUsbPortTokens(raw: string): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const token of raw.split(/[\s,]+/)) {
    const trimmed = token.trim();
    if (!trimmed || seen.has(trimmed)) continue;
    seen.add(trimmed);
    out.push(trimmed);
  }
  return out;
}

const DEFAULT_DIRECT_EGRESS_PROFILE = {
  bridge: 'br-stpusb-dir',
  subnet_cidr: '10.200.0.0/22',
  upstream_dns: ['223.5.5.5', '223.6.6.6'],
  uplink_iface: null,
  local_dns_forward: false,
  vpn_gateway_ips: [],
} as const;

const USBNET_IFACE_RE = /^[a-zA-Z0-9][a-zA-Z0-9._-]{0,14}$/;

function parseCommaList(raw: string): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const token of raw.split(/[\s,，]+/)) {
    const trimmed = token.trim();
    if (!trimmed || seen.has(trimmed)) continue;
    seen.add(trimmed);
    out.push(trimmed);
  }
  return out;
}

function parseIpv4ToUint32(raw: string): number | null {
  const trimmed = raw.trim();
  const parts = trimmed.split('.');
  if (parts.length !== 4) return null;
  let value = 0;
  for (const part of parts) {
    if (!/^\d{1,3}$/.test(part)) return null;
    if (part.length > 1 && part.startsWith('0')) return null;
    const octet = Number(part);
    if (octet < 0 || octet > 255) return null;
    value = ((value << 8) | octet) >>> 0;
  }
  return value;
}

function isRoutableIpv4Unicast(raw: string): boolean {
  const value = parseIpv4ToUint32(raw);
  if (value === null) return false;
  if (value === 0) return false; // 0.0.0.0 unspecified
  if ((value >>> 24) === 127) return false; // 127.0.0.0/8 loopback
  if ((value >>> 16) === ((169 << 8) | 254)) return false; // 169.254.0.0/16 link-local
  if ((value >>> 28) === 0xe) return false; // 224.0.0.0/4 multicast
  if ((value >>> 28) === 0xf) return false; // 240.0.0.0/4 reserved incl. 255.255.255.255
  return true;
}

function parseRfc1918CidrRange(
  raw: string,
): { start: number; end: number; normalized: string } | null {
  const trimmed = raw.trim();
  const slashIdx = trimmed.indexOf('/');
  if (slashIdx <= 0 || trimmed.indexOf('/', slashIdx + 1) !== -1) return null;
  const ipPart = trimmed.slice(0, slashIdx).trim();
  const prefixPart = trimmed.slice(slashIdx + 1).trim();
  if (!/^\d{1,2}$/.test(prefixPart)) return null;
  const prefix = Number(prefixPart);
  if (prefix < 16 || prefix > 29) return null;
  const ip = parseIpv4ToUint32(ipPart);
  if (ip === null) return null;
  const mask = (0xffffffff << (32 - prefix)) >>> 0;
  const hostMask = (~mask) >>> 0;
  if (((ip & hostMask) >>> 0) !== 0) return null;
  const start = ip;
  const end = (ip | hostMask) >>> 0;
  const in10 = start >= 0x0a000000 && end <= 0x0affffff;
  const in172 = start >= 0xac100000 && end <= 0xac1fffff;
  const in192 = start >= 0xc0a80000 && end <= 0xc0a8ffff;
  if (!in10 && !in172 && !in192) return null;
  return { start, end, normalized: `${ipPart}/${prefix}` };
}

function isValidUsbnetUplinkIface(raw: string): boolean {
  if (!USBNET_IFACE_RE.test(raw)) return false;
  if (raw === 'lo' || raw === 'docker0' || raw.startsWith('br-')) return false;
  return true;
}

function extractConflictConsoleRunId(err: unknown): string | null {
  const apiErr = toApiError(err);
  if (apiErr.status !== 409) return null;
  const fromDetails = apiErr.details?.console_run_id;
  if (typeof fromDetails === 'string' && fromDetails.trim()) {
    return fromDetails.trim();
  }
  const data = apiErr.responseData;
  if (data && typeof data === 'object' && !Array.isArray(data)) {
    const record = data as Record<string, unknown>;
    const direct = record.console_run_id;
    if (typeof direct === 'string' && direct.trim()) {
      return direct.trim();
    }
    for (const key of ['detail', 'error'] as const) {
      const nested = record[key];
      if (nested && typeof nested === 'object' && !Array.isArray(nested)) {
        const cid = (nested as Record<string, unknown>).console_run_id;
        if (typeof cid === 'string' && cid.trim()) {
          return cid.trim();
        }
      }
    }
  }
  return null;
}

/**
 * 主机右侧标准详情抽屉（#4117 U3-1 / D2 / #465）。
 *
 * 替代旧表内跨行展开：
 * - 基于标准 `ui/sheet.tsx`（size="lg"，焦点陷阱、Esc 关闭与焦点归位）；
 * - 抽屉内核心标识/路径/异常原因/脚本明细允许完整换行显示，不做二次截断；
 * - 补齐 `mount_status` 呈现并链往 `/storage`，脚本在位区块链往 `/script-management`，底栏提供 AI 诊断深链。
 */
export function HostDetailDrawer({
  host,
  onClose,
  isAdmin = false,
  canManageWatcherAdminState = false,
  onWatcherAdminStateChange,
  isWatcherAdminStateUpdating,
  onNavigateToDevices,
  onSetDeviceIntent,
  onClearDeviceIntent,
  isDeviceIntentUpdating,
  onHotUpdate,
  isHotUpdating,
  onInstall,
  isInstalling,
  hasScriptPresenceLoader = false,
  presence,
  refreshingPresence = false,
  onReloadScriptPresence,
  onRefreshScriptPresence,
  currentIndex,
  totalCount,
  onPrev,
  onNext,
  onCapabilitiesUpdated,
  reasonLabels,
  usbKernelErrorLabels,
  probeTopologyLabels,
  probeVerdictLabels,
  formatHeartbeatLabel,
}: HostDetailDrawerProps) {
  const inRouter = useInRouterContext();
  const [copiedIp, setCopiedIp] = useState<string | null>(null);
  const [capMatrix, setCapMatrix] = useState<HostCapabilitiesMatrix | null>(null);
  const [capLoading, setCapLoading] = useState(false);
  const [capError, setCapError] = useState<string | null>(null);
  const [capSelected, setCapSelected] = useState<string[]>(['usb_net', 'flash']);
  const [editingCapId, setEditingCapId] = useState<string | null>(null);
  const [editTargetState, setEditTargetState] = useState<HostCapabilityTargetState>('enabled');
  const [editUsbPorts, setEditUsbPorts] = useState('');
  const [editMaxDevices, setEditMaxDevices] = useState('4');
  const [editEgresses, setEditEgresses] = useState<string[]>(['direct']);
  const [editBaseEgressProfiles, setEditBaseEgressProfiles] = useState<Record<string, unknown> | null>(null);
  const [editVpnSubnetCidr, setEditVpnSubnetCidr] = useState('');
  const [editVpnUpstreamDns, setEditVpnUpstreamDns] = useState('');
  const [editVpnUplinkIface, setEditVpnUplinkIface] = useState('');
  const [editVpnGatewayIps, setEditVpnGatewayIps] = useState('');
  const [editVpnLocalDnsForward, setEditVpnLocalDnsForward] = useState(false);
  const [policySaving, setPolicySaving] = useState(false);
  const [policyError, setPolicyError] = useState<string | null>(null);
  const [dryRunLoading, setDryRunLoading] = useState(false);
  const [dryRunResult, setDryRunResult] = useState<HostCapabilitiesConvergeResult | null>(null);
  const [convergeLoading, setConvergeLoading] = useState(false);
  const [rollbackCapId, setRollbackCapId] = useState<string | null>(null);
  const [rollbackReason, setRollbackReason] = useState('');
  const [rollbackLoading, setRollbackLoading] = useState(false);
  const [capActionMessage, setCapActionMessage] = useState<string | null>(null);
  const [activeCapConsoleId, setActiveCapConsoleId] = useState<string | null>(null);
  const [usbPortCandidates, setUsbPortCandidates] = useState<OnlineUsbPortCandidate[]>([]);
  const [usbPortCandidatesLoading, setUsbPortCandidatesLoading] = useState(false);
  const capPollTimerRef = useRef<number | null>(null);
  const hostIdKey = host ? String(host.id) : null;
  const activeHostIdRef = useRef<string | null>(hostIdKey);
  const capSessionEpochRef = useRef(0);
  const capLoadSeqRef = useRef(0);
  const capPollSeqRef = useRef(0);
  const policySaveSeqRef = useRef(0);
  const dryRunSeqRef = useRef(0);
  const convergeSeqRef = useRef(0);
  const rollbackSeqRef = useRef(0);
  const usbPortsSeqRef = useRef(0);

  const isCapSessionCurrent = useCallback(
    (targetHostId: string | number, expectedEpoch: number) =>
      activeHostIdRef.current === String(targetHostId) &&
      capSessionEpochRef.current === expectedEpoch,
    [],
  );

  const [prevHostIdKey, setPrevHostIdKey] = useState<string | null>(hostIdKey);
  if (prevHostIdKey !== hostIdKey) {
    setPrevHostIdKey(hostIdKey);
    setCapMatrix(null);
    setCapLoading(false);
    setCapError(null);
    setCapSelected(['usb_net', 'flash']);
    setEditingCapId(null);
    setEditBaseEgressProfiles(null);
    setEditVpnSubnetCidr('');
    setEditVpnUpstreamDns('');
    setEditVpnUplinkIface('');
    setEditVpnGatewayIps('');
    setEditVpnLocalDnsForward(false);
    setPolicySaving(false);
    setPolicyError(null);
    setDryRunLoading(false);
    setDryRunResult(null);
    setConvergeLoading(false);
    setRollbackCapId(null);
    setRollbackReason('');
    setRollbackLoading(false);
    setCapActionMessage(null);
    setActiveCapConsoleId(null);
    setUsbPortCandidates([]);
    setUsbPortCandidatesLoading(false);
  }

  const loadCapabilities = useCallback(
    async (targetHostId: string | number, expectedEpoch?: number) => {
      if (typeof api?.hostCapabilities?.get !== 'function') return;
      const epoch = expectedEpoch ?? capSessionEpochRef.current;
      if (!isCapSessionCurrent(targetHostId, epoch)) return;
      const loadSeq = ++capLoadSeqRef.current;
      setCapLoading(true);
      setCapError(null);
      try {
        const matrix = await api.hostCapabilities.get(targetHostId);
        if (!isCapSessionCurrent(targetHostId, epoch) || capLoadSeqRef.current !== loadSeq) {
          return;
        }
        setCapMatrix(matrix);
        if (matrix.active_console_run_id) {
          setActiveCapConsoleId(matrix.active_console_run_id);
        }
      } catch (err) {
        if (!isCapSessionCurrent(targetHostId, epoch) || capLoadSeqRef.current !== loadSeq) {
          return;
        }
        setCapError(toApiError(err).message || '加载能力矩阵失败');
      } finally {
        if (isCapSessionCurrent(targetHostId, epoch) && capLoadSeqRef.current === loadSeq) {
          setCapLoading(false);
        }
      }
    },
    [isCapSessionCurrent],
  );

  useEffect(() => {
    const sessionEpoch = ++capSessionEpochRef.current;
    activeHostIdRef.current = hostIdKey;
    capPollSeqRef.current += 1;
    capLoadSeqRef.current += 1;
    policySaveSeqRef.current += 1;
    dryRunSeqRef.current += 1;
    convergeSeqRef.current += 1;
    rollbackSeqRef.current += 1;
    usbPortsSeqRef.current += 1;
    if (capPollTimerRef.current != null) {
      window.clearTimeout(capPollTimerRef.current);
      capPollTimerRef.current = null;
    }

    if (hostIdKey && typeof api?.hostCapabilities?.get === 'function') {
      const targetHostId = hostIdKey;
      const loadSeq = ++capLoadSeqRef.current;
      api.hostCapabilities
        .get(targetHostId)
        .then((matrix) => {
          if (
            !isCapSessionCurrent(targetHostId, sessionEpoch) ||
            capLoadSeqRef.current !== loadSeq
          ) {
            return;
          }
          setCapMatrix(matrix);
          if (matrix.active_console_run_id) {
            setActiveCapConsoleId(matrix.active_console_run_id);
          }
        })
        .catch((err) => {
          if (
            !isCapSessionCurrent(targetHostId, sessionEpoch) ||
            capLoadSeqRef.current !== loadSeq
          ) {
            return;
          }
          setCapError(toApiError(err).message || '加载能力矩阵失败');
        });
    }

    return () => {
      capSessionEpochRef.current += 1;
      activeHostIdRef.current = null;
      capPollSeqRef.current += 1;
      capLoadSeqRef.current += 1;
      policySaveSeqRef.current += 1;
      dryRunSeqRef.current += 1;
      convergeSeqRef.current += 1;
      rollbackSeqRef.current += 1;
      if (capPollTimerRef.current != null) {
        window.clearTimeout(capPollTimerRef.current);
        capPollTimerRef.current = null;
      }
    };
  }, [hostIdKey, isCapSessionCurrent]);

  const pollCapabilityRunUntilTerminal = useCallback(
    (targetHostId: string | number, runId: string, expectedEpoch?: number) => {
      if (typeof api?.hostCapabilities?.status !== 'function') return;
      const epoch = expectedEpoch ?? capSessionEpochRef.current;
      if (!isCapSessionCurrent(targetHostId, epoch)) return;
      const pollSeq = ++capPollSeqRef.current;
      if (capPollTimerRef.current != null) {
        window.clearTimeout(capPollTimerRef.current);
        capPollTimerRef.current = null;
      }
      const tick = async () => {
        if (!isCapSessionCurrent(targetHostId, epoch) || capPollSeqRef.current !== pollSeq) {
          return;
        }
        try {
          const st = await api.hostCapabilities.status(targetHostId);
          if (!isCapSessionCurrent(targetHostId, epoch) || capPollSeqRef.current !== pollSeq) {
            return;
          }
          const terminal =
            st.console_status === 'SUCCESS' ||
            st.console_status === 'FAILED' ||
            st.console_status === 'CANCELED' ||
            st.status === 'succeeded' ||
            st.status === 'failed' ||
            st.status === 'canceled' ||
            st.status === 'lost';
          if (terminal && (!st.console_run_id || st.console_run_id === runId || st.status === 'lost')) {
            setCapActionMessage(
              st.console_status === 'SUCCESS' || st.status === 'succeeded'
                ? '能力任务已完成（等待新心跳或只读探针确认就绪）'
                : st.console_status === 'CANCELED' || st.status === 'canceled' || st.status === 'lost'
                  ? '能力任务已取消'
                  : `能力任务结束：${st.console_status || st.status}`,
            );
            await loadCapabilities(targetHostId, epoch);
            if (!isCapSessionCurrent(targetHostId, epoch) || capPollSeqRef.current !== pollSeq) {
              return;
            }
            onCapabilitiesUpdated?.(targetHostId);
            return;
          }
        } catch {
          if (!isCapSessionCurrent(targetHostId, epoch) || capPollSeqRef.current !== pollSeq) {
            return;
          }
          /* continue polling */
        }
        if (!isCapSessionCurrent(targetHostId, epoch) || capPollSeqRef.current !== pollSeq) {
          return;
        }
        capPollTimerRef.current = window.setTimeout(() => void tick(), 1500);
      };
      capPollTimerRef.current = window.setTimeout(() => void tick(), 1500);
    },
    [isCapSessionCurrent, loadCapabilities, onCapabilitiesUpdated],
  );

  const loadOnlineUsbPorts = useCallback(
    async (targetHostId: string | number, expectedEpoch: number) => {
      if (typeof api?.devices?.listPage !== 'function') return;
      const reqSeq = ++usbPortsSeqRef.current;
      setUsbPortCandidatesLoading(true);
      try {
        const res = await api.devices.listPage({
          host_id: String(targetHostId),
          status: 'ONLINE',
          limit: 50,
          projection: 'full',
        });
        if (!isCapSessionCurrent(targetHostId, expectedEpoch) || usbPortsSeqRef.current !== reqSeq) {
          return;
        }
        const byPath = new Map<string, OnlineUsbPortCandidate>();
        for (const item of res?.items ?? []) {
          const extra = (item as { extra?: Record<string, unknown> }).extra;
          const rawPath = extra?.usb_devpath;
          if (typeof rawPath !== 'string') continue;
          const devpath = rawPath.trim();
          if (!devpath || byPath.has(devpath)) continue;
          byPath.set(devpath, {
            devpath,
            serial: item.serial,
            model: item.model,
          });
        }
        setUsbPortCandidates(
          Array.from(byPath.values()).sort((a, b) =>
            a.devpath.localeCompare(b.devpath, undefined, { numeric: true }),
          ),
        );
      } catch {
        // 可选辅助提示，读取失败时保持手动输入可用，不阻塞策略编辑
      } finally {
        if (isCapSessionCurrent(targetHostId, expectedEpoch) && usbPortsSeqRef.current === reqSeq) {
          setUsbPortCandidatesLoading(false);
        }
      }
    },
    [isCapSessionCurrent],
  );

  const openPolicyEditor = (cap: HostCapabilityStatus) => {
    setEditingCapId(cap.capability_id);
    setEditTargetState(cap.target_state);
    setEditUsbPorts((cap.allowed_usb_ports ?? []).join(', '));
    setEditMaxDevices(cap.usbnet_max_devices != null ? String(cap.usbnet_max_devices) : '4');
    setEditEgresses(cap.allowed_egresses?.length ? cap.allowed_egresses : ['direct']);
    const rawProfiles =
      cap.egress_profiles &&
      typeof cap.egress_profiles === 'object' &&
      !Array.isArray(cap.egress_profiles)
        ? (cap.egress_profiles as Record<string, unknown>)
        : null;
    setEditBaseEgressProfiles(rawProfiles);
    const vpnProfile =
      rawProfiles &&
      rawProfiles.vpn &&
      typeof rawProfiles.vpn === 'object' &&
      !Array.isArray(rawProfiles.vpn)
        ? (rawProfiles.vpn as Record<string, unknown>)
        : null;
    setEditVpnSubnetCidr(typeof vpnProfile?.subnet_cidr === 'string' ? vpnProfile.subnet_cidr : '');
    setEditVpnUpstreamDns(
      Array.isArray(vpnProfile?.upstream_dns)
        ? vpnProfile.upstream_dns.filter((item): item is string => typeof item === 'string').join(', ')
        : '',
    );
    setEditVpnUplinkIface(typeof vpnProfile?.uplink_iface === 'string' ? vpnProfile.uplink_iface : '');
    setEditVpnGatewayIps(
      Array.isArray(vpnProfile?.vpn_gateway_ips)
        ? vpnProfile.vpn_gateway_ips.filter((item): item is string => typeof item === 'string').join(', ')
        : '',
    );
    setEditVpnLocalDnsForward(Boolean(vpnProfile?.local_dns_forward));
    setPolicyError(null);
    if (cap.capability_id === 'usb_net' && host) {
      void loadOnlineUsbPorts(host.id, capSessionEpochRef.current);
    }
  };

  const toggleUsbPortToken = (devpath: string) => {
    const tokens = parseUsbPortTokens(editUsbPorts);
    const next = tokens.includes(devpath)
      ? tokens.filter((item) => item !== devpath)
      : [...tokens, devpath];
    setEditUsbPorts(next.join(', '));
  };

  const handleSavePolicy = async (capId: string) => {
    if (!host || typeof api?.hostCapabilities?.updatePolicy !== 'function') return;
    const targetHostId = host.id;
    const savedTargetState = editTargetState;
    const payload: HostCapabilityPolicyPutPayload = { target_state: savedTargetState };
    if (capId === 'usb_net') {
      const parsedPorts = parseUsbPortTokens(editUsbPorts);
      const parsedMax = Number.parseInt(editMaxDevices, 10);
      if (savedTargetState === 'enabled') {
        if (parsedPorts.length === 0) {
          setPolicyError('启用 usb_net 时必须填写至少一个允许的 USB 端口（如 1-1.2）');
          return;
        }
        if (!Number.isFinite(parsedMax) || parsedMax < 1 || parsedMax > 32) {
          setPolicyError('usbnet_max_devices 必须为 1–32 之间的整数');
          return;
        }
        if (editEgresses.length === 0) {
          setPolicyError('启用 usb_net 时至少需要选择一个出口白名单（direct 或 vpn）');
          return;
        }
      }
      if (parsedPorts.length > 0 || savedTargetState === 'enabled') {
        payload.allowed_usb_ports = parsedPorts;
      }
      if (Number.isFinite(parsedMax) && parsedMax >= 1 && parsedMax <= 32) {
        payload.usbnet_max_devices = parsedMax;
      }
      if (editEgresses.length > 0) {
        payload.allowed_egresses = editEgresses;
      }
      if (editEgresses.includes('vpn')) {
        const vpnSubnetTrimmed = editVpnSubnetCidr.trim();
        const vpnDnsList = parseCommaList(editVpnUpstreamDns);
        const vpnUplinkTrimmed = editVpnUplinkIface.trim();
        const vpnGatewayList = parseCommaList(editVpnGatewayIps);
        const hasVpnDraft = Boolean(
          vpnSubnetTrimmed ||
            vpnDnsList.length > 0 ||
            vpnUplinkTrimmed ||
            vpnGatewayList.length > 0 ||
            editVpnLocalDnsForward,
        );
        if (savedTargetState === 'enabled' || hasVpnDraft) {
          if (!vpnSubnetTrimmed || vpnDnsList.length === 0) {
            setPolicyError(
              '勾选 vpn 出口时必须填写 VPN 出口配置（egress_profiles.vpn）：子网 CIDR（如 10.200.4.0/22）与上游 DNS（如 223.5.5.5）',
            );
            return;
          }
          const vpnRange = parseRfc1918CidrRange(vpnSubnetTrimmed);
          if (!vpnRange) {
            setPolicyError(
              'VPN 子网 CIDR 必须是无主机位的 RFC 1918 私网段，且前缀长度为 /16–/29（如 10.200.4.0/22）',
            );
            return;
          }
          if (vpnDnsList.length > 8 || vpnDnsList.some((ip) => !isRoutableIpv4Unicast(ip))) {
            setPolicyError('VPN 上游 DNS 必须为 1–8 个合法单播 IPv4 地址（逗号分隔）');
            return;
          }
          if (vpnUplinkTrimmed && !isValidUsbnetUplinkIface(vpnUplinkTrimmed)) {
            setPolicyError('VPN 上行网卡名格式无效（1–15 位字母/数字/._-，且不能为 lo、docker0 或 br-*）');
            return;
          }
          if (vpnGatewayList.length > 8 || vpnGatewayList.some((ip) => !isRoutableIpv4Unicast(ip))) {
            setPolicyError('VPN 网关 IP 最多 8 个，且必须为合法单播 IPv4 地址（逗号分隔）');
            return;
          }
          const nextProfiles: Record<string, unknown> = {};
          if (editEgresses.includes('direct')) {
            const existingDirect =
              editBaseEgressProfiles &&
              editBaseEgressProfiles.direct &&
              typeof editBaseEgressProfiles.direct === 'object' &&
              !Array.isArray(editBaseEgressProfiles.direct)
                ? (editBaseEgressProfiles.direct as Record<string, unknown>)
                : null;
            const directProfile = existingDirect
              ? { ...existingDirect }
              : {
                  ...DEFAULT_DIRECT_EGRESS_PROFILE,
                  upstream_dns: [...DEFAULT_DIRECT_EGRESS_PROFILE.upstream_dns],
                  vpn_gateway_ips: [],
                };
            const directCidr =
              typeof directProfile.subnet_cidr === 'string'
                ? directProfile.subnet_cidr
                : DEFAULT_DIRECT_EGRESS_PROFILE.subnet_cidr;
            const directRange = parseRfc1918CidrRange(directCidr);
            if (directRange && vpnRange.start <= directRange.end && directRange.start <= vpnRange.end) {
              setPolicyError(
                `VPN 子网 CIDR（${vpnRange.normalized}）与 direct 子网（${directRange.normalized}）重叠，请填写互不重叠的 RFC 1918 网段`,
              );
              return;
            }
            nextProfiles.direct = directProfile;
          }
          nextProfiles.vpn = {
            bridge: 'br-stpusb-vpn',
            subnet_cidr: vpnRange.normalized,
            upstream_dns: vpnDnsList,
            uplink_iface: vpnUplinkTrimmed || null,
            local_dns_forward: editVpnLocalDnsForward,
            vpn_gateway_ips: vpnGatewayList,
          };
          payload.egress_profiles = nextProfiles;
        }
      }
    }

    const epoch = capSessionEpochRef.current;
    const saveSeq = ++policySaveSeqRef.current;
    setPolicySaving(true);
    setPolicyError(null);
    try {
      await api.hostCapabilities.updatePolicy(targetHostId, capId, payload);
      if (!isCapSessionCurrent(targetHostId, epoch) || policySaveSeqRef.current !== saveSeq) {
        return;
      }
      setEditingCapId(null);
      dryRunSeqRef.current += 1;
      setDryRunLoading(false);
      setDryRunResult(null);
      setCapActionMessage(`已保存 ${capId} 策略（${TARGET_STATE_LABELS[savedTargetState]}）`);
      await loadCapabilities(targetHostId, epoch);
      if (!isCapSessionCurrent(targetHostId, epoch) || policySaveSeqRef.current !== saveSeq) {
        return;
      }
      onCapabilitiesUpdated?.(targetHostId);
    } catch (err) {
      if (!isCapSessionCurrent(targetHostId, epoch) || policySaveSeqRef.current !== saveSeq) {
        return;
      }
      setPolicyError(toApiError(err).message || '保存策略失败');
    } finally {
      if (isCapSessionCurrent(targetHostId, epoch) && policySaveSeqRef.current === saveSeq) {
        setPolicySaving(false);
      }
    }
  };

  const handleDryRun = async () => {
    if (!host || capSelected.length === 0 || typeof api?.hostCapabilities?.converge !== 'function') {
      return;
    }
    const targetHostId = host.id;
    const selectedCaps = [...capSelected];
    const epoch = capSessionEpochRef.current;
    const dryRunSeq = ++dryRunSeqRef.current;
    setDryRunLoading(true);
    setCapError(null);
    setCapActionMessage(null);
    try {
      const res = await api.hostCapabilities.converge(targetHostId, {
        capabilities: selectedCaps,
        dry_run: true,
      });
      if (!isCapSessionCurrent(targetHostId, epoch) || dryRunSeqRef.current !== dryRunSeq) {
        return;
      }
      setDryRunResult(res);
    } catch (err) {
      if (!isCapSessionCurrent(targetHostId, epoch) || dryRunSeqRef.current !== dryRunSeq) {
        return;
      }
      setCapError(toApiError(err).message || '预检失败');
    } finally {
      if (isCapSessionCurrent(targetHostId, epoch) && dryRunSeqRef.current === dryRunSeq) {
        setDryRunLoading(false);
      }
    }
  };

  const handleConvergeCapabilities = async () => {
    if (!host || capSelected.length === 0 || typeof api?.hostCapabilities?.converge !== 'function') {
      return;
    }
    const targetHostId = host.id;
    const selectedCaps = [...capSelected];
    const epoch = capSessionEpochRef.current;
    const convergeSeq = ++convergeSeqRef.current;
    dryRunSeqRef.current += 1;
    setDryRunLoading(false);
    setConvergeLoading(true);
    setCapError(null);
    setCapActionMessage(null);
    setDryRunResult(null);
    try {
      const res = await api.hostCapabilities.converge(targetHostId, {
        capabilities: selectedCaps,
      });
      if (!isCapSessionCurrent(targetHostId, epoch) || convergeSeqRef.current !== convergeSeq) {
        return;
      }
      if (res.console_run_id) {
        setActiveCapConsoleId(res.console_run_id);
        setCapActionMessage(`已启动能力收敛（RunConsole ${res.console_run_id}）`);
        pollCapabilityRunUntilTerminal(targetHostId, res.console_run_id, epoch);
      } else {
        setCapActionMessage(
          res.converged
            ? '目标能力已就绪或按策略禁用（no-op）'
            : `能力状态：${res.capability_status}`,
        );
        await loadCapabilities(targetHostId, epoch);
        if (!isCapSessionCurrent(targetHostId, epoch) || convergeSeqRef.current !== convergeSeq) {
          return;
        }
        onCapabilitiesUpdated?.(targetHostId);
      }
    } catch (err) {
      if (!isCapSessionCurrent(targetHostId, epoch) || convergeSeqRef.current !== convergeSeq) {
        return;
      }
      const apiErr = toApiError(err);
      const existingCid = extractConflictConsoleRunId(apiErr);
      if (existingCid) {
        setActiveCapConsoleId(existingCid);
        setCapActionMessage(`已有能力收敛任务运行中，已自动附着（RunConsole ${existingCid}）`);
        pollCapabilityRunUntilTerminal(targetHostId, existingCid, epoch);
      } else {
        setCapError(apiErr.message || '触发能力收敛失败');
      }
    } finally {
      if (isCapSessionCurrent(targetHostId, epoch) && convergeSeqRef.current === convergeSeq) {
        setConvergeLoading(false);
      }
    }
  };

  const handleConfirmRollback = async (capId: string) => {
    if (!host || typeof api?.hostCapabilities?.rollback !== 'function') return;
    const targetHostId = host.id;
    const trimmedReason = rollbackReason.trim();
    const epoch = capSessionEpochRef.current;
    const rollbackSeq = ++rollbackSeqRef.current;
    setRollbackLoading(true);
    setCapError(null);
    setCapActionMessage(null);
    try {
      const res = await api.hostCapabilities.rollback(targetHostId, capId, {
        reason: trimmedReason || undefined,
      });
      if (!isCapSessionCurrent(targetHostId, epoch) || rollbackSeqRef.current !== rollbackSeq) {
        return;
      }
      setRollbackCapId(null);
      setRollbackReason('');
      setActiveCapConsoleId(res.console_run_id);
      setCapActionMessage(
        `已启动 ${capId} 受控回退（回退成功后将按快照同步恢复对应的 DB 策略与 target_state）`,
      );
      pollCapabilityRunUntilTerminal(targetHostId, res.console_run_id, epoch);
    } catch (err) {
      if (!isCapSessionCurrent(targetHostId, epoch) || rollbackSeqRef.current !== rollbackSeq) {
        return;
      }
      const apiErr = toApiError(err);
      const existingCid = extractConflictConsoleRunId(apiErr);
      if (existingCid) {
        setRollbackCapId(null);
        setActiveCapConsoleId(existingCid);
        setCapActionMessage(`已有能力任务运行中，已自动附着（RunConsole ${existingCid}）`);
        pollCapabilityRunUntilTerminal(targetHostId, existingCid, epoch);
      } else {
        setCapError(apiErr.message || '触发受控回退失败');
      }
    } finally {
      if (isCapSessionCurrent(targetHostId, epoch) && rollbackSeqRef.current === rollbackSeq) {
        setRollbackLoading(false);
      }
    }
  };

  const handleCopyIp = async (ip: string) => {
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(ip);
      }
      setCopiedIp(ip);
      window.setTimeout(() => {
        setCopiedIp((prev) => (prev === ip ? null : prev));
      }, 1500);
    } catch {
      // ignore clipboard denial
    }
  };

  const capabilityRows: HostCapabilityStatus[] =
    capMatrix?.capabilities ?? deriveFallbackCapabilities(host);
  const reportedCapSet = new Set(
    capMatrix?.agent_capabilities ?? host?.agent_capabilities ?? [],
  );
  const presenceItems = presence?.data ? sortScriptPresenceItems(presence.data.items) : [];
  const mountEntries = host?.mount_status ?? [];
  const aiPrompt = host
    ? `请协助诊断主机 ${host.name || host.ip}（ID #${host.id}，IP ${host.ip}，状态 ${host.status}，健康度 ${host.health_status ?? 'HEALTHY'}，在线设备 ${host.device_count ?? 0}，USB ${host.usb_device_count ?? '未知'}）的当前健康、USB/Hub 或挂载异常。`
    : '';

  return (
    <Sheet
      open={Boolean(host)}
      onOpenChange={(nextOpen) => {
        if (!nextOpen) onClose();
      }}
    >
      {host ? (
        <SheetContent
          side="right"
          size="lg"
          hideCloseButton
          overlayTestId="fleet-host-drawer-overlay"
          data-testid="fleet-host-drawer"
          aria-label={`主机 ${host.name || host.ip || host.id} 详情`}
        >
          <SheetHeader className="flex-row items-start justify-between gap-3">
            <div className="min-w-0 flex-1 space-y-1">
              <SheetDescription className="flex flex-wrap items-center gap-1.5 text-xs">
                <span className="font-mono">Host #{host.id}</span>
                {host.ip ? (
                  <>
                    <span>·</span>
                    <span className="font-mono">{host.ip}</span>
                    <button
                      type="button"
                      onClick={() => void handleCopyIp(host.ip)}
                      aria-label="复制主机 IP"
                      title="复制主机 IP"
                      className="inline-flex h-5 w-5 items-center justify-center rounded border border-border text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
                    >
                      {copiedIp === host.ip ? (
                        <Check className="h-3 w-3 text-success-text" />
                      ) : (
                        <Copy className="h-3 w-3" />
                      )}
                    </button>
                  </>
                ) : null}
                {onNavigateToDevices ? (
                  <>
                    <span>·</span>
                    <button
                      type="button"
                      onClick={() => onNavigateToDevices(host.id)}
                      className="inline-flex items-center gap-1 text-primary hover:underline"
                    >
                      在线设备 {host.device_count ?? 0}
                      <ExternalLink className="h-3 w-3" />
                    </button>
                  </>
                ) : null}
              </SheetDescription>

              <div className="flex flex-wrap items-center gap-2">
                <SheetTitle className="break-words text-base font-semibold">
                  {host.name || host.ip}
                </SheetTitle>
                <StatusBadge kind="host" status={host.status} size="sm" />
                {host.health_status && host.health_status !== 'HEALTHY' ? (
                  <span
                    className={cn(
                      'inline-flex items-center rounded-full px-2 py-0.5 text-[11px] font-medium',
                      host.health_status === 'UNSCHEDULABLE'
                        ? 'bg-destructive/10 text-destructive-text'
                        : 'bg-warning/15 text-warning-text',
                    )}
                  >
                    {host.health_status === 'UNSCHEDULABLE' ? '禁调' : '降级'}
                  </span>
                ) : null}
                {host.retired_at ? (
                  <span className="rounded-full bg-muted px-2 py-0.5 text-[11px] text-muted-foreground">
                    {host.status === 'ONLINE' ? '已退役但仍在心跳' : '已退役'}
                  </span>
                ) : null}
                {host.emptied_at ? (
                  <span className="rounded-full bg-muted px-2 py-0.5 text-[11px] text-muted-foreground">
                    设备面已处置
                  </span>
                ) : null}
              </div>
            </div>

            <div className="flex shrink-0 items-center gap-1">
              {currentIndex != null && totalCount != null && totalCount > 1 ? (
                <div className="mr-1 flex items-center gap-0.5 rounded-md border border-border bg-muted/40 p-0.5">
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    aria-label="上一台主机"
                    data-testid="fleet-host-drawer-prev"
                    disabled={!onPrev || currentIndex <= 0}
                    onClick={onPrev}
                    className="h-6 w-6 p-0"
                  >
                    <ChevronLeft className="h-3.5 w-3.5" />
                  </Button>
                  <span className="px-1.5 font-mono text-[11px] tabular-nums text-muted-foreground">
                    {currentIndex + 1}/{totalCount}
                  </span>
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    aria-label="下一台主机"
                    data-testid="fleet-host-drawer-next"
                    disabled={!onNext || currentIndex >= totalCount - 1}
                    onClick={onNext}
                    className="h-6 w-6 p-0"
                  >
                    <ChevronRight className="h-3.5 w-3.5" />
                  </Button>
                </div>
              ) : null}
              <Button
                type="button"
                variant="ghost"
                size="sm"
                onClick={onClose}
                data-testid="fleet-host-drawer-close"
                aria-label="关闭主机详情"
                className="h-7 w-7 p-0"
              >
                <X className="h-4 w-4" />
              </Button>
            </div>
          </SheetHeader>

          <SheetBody className="space-y-4">
            {/* 健康异常原因完整展示（不截断） */}
            {(host.health_reasons?.length || host.retired_at || host.emptied_at) ? (
              <section className="space-y-1.5 rounded-lg border border-border bg-muted/30 p-3 text-xs">
                {host.health_reasons && host.health_reasons.length > 0 ? (
                  <div className="flex items-start gap-2">
                    <span className={cn('shrink-0 whitespace-nowrap', TEXT.subtitle)}>健康告警</span>
                    <div className="min-w-0 flex-1 break-words whitespace-normal text-foreground">
                      {host.health_reasons.map((r) => reasonLabels[r] || r).join('；')}
                    </div>
                  </div>
                ) : null}
                {host.retired_at ? (
                  <div className="flex items-start gap-2">
                    <span className={cn('shrink-0 whitespace-nowrap', TEXT.subtitle)}>退役记录</span>
                    <div className="min-w-0 flex-1 break-words whitespace-normal text-foreground">
                      {host.retired_by ? `${host.retired_by} · ` : ''}
                      {formatDateTimeFull(host.retired_at)}
                      {host.retire_reason ? ` · ${host.retire_reason}` : ''}
                    </div>
                  </div>
                ) : null}
                {host.emptied_at ? (
                  <div className="flex items-start gap-2">
                    <span className={cn('shrink-0 whitespace-nowrap', TEXT.subtitle)}>设备面豁免</span>
                    <div className="min-w-0 flex-1 break-words whitespace-normal text-foreground">
                      {host.emptied_by ? `${host.emptied_by} · ` : ''}
                      {formatDateTimeFull(host.emptied_at)}
                      {host.emptied_reason ? ` · ${host.emptied_reason}` : ''}
                    </div>
                  </div>
                ) : null}
              </section>
            ) : null}

            {/* 1. 运行资源与调度管理 */}
            <section className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              {/* CPU */}
              <div className="rounded-lg border border-border bg-card p-3">
                <div className="mb-2 flex items-center gap-2">
                  <Cpu className="h-4 w-4 text-muted-foreground" />
                  <span className="text-sm font-medium text-foreground">CPU</span>
                </div>
                {host.resources ? (
                  <div className="space-y-1.5 text-xs">
                    <div className="flex justify-between">
                      <span className={TEXT.subtitle}>负载</span>
                      <span className={cn('font-mono', resourceUsageTextClass(host.resources.cpu_load))}>
                        {host.resources.cpu_load.toFixed(1)}%
                      </span>
                    </div>
                    <Progress
                      value={host.resources.cpu_load}
                      className="h-1.5"
                      indicatorClassName={resourceUsageBgClass(host.resources.cpu_load)}
                    />
                    {host.resources.cpu_cores ? (
                      <div className="flex justify-between">
                        <span className={TEXT.subtitle}>核心数</span>
                        <span className="font-mono text-foreground">{host.resources.cpu_cores}</span>
                      </div>
                    ) : null}
                  </div>
                ) : (
                  <span className="text-xs text-muted-foreground">无数据</span>
                )}
              </div>

              {/* 内存 */}
              <div className="rounded-lg border border-border bg-card p-3">
                <div className="mb-2 flex items-center gap-2">
                  <MemoryStick className="h-4 w-4 text-muted-foreground" />
                  <span className="text-sm font-medium text-foreground">内存</span>
                </div>
                {host.resources ? (
                  <div className="space-y-1.5 text-xs">
                    <div className="flex justify-between">
                      <span className={TEXT.subtitle}>使用率</span>
                      <span className={cn('font-mono', resourceUsageTextClass(host.resources.ram_usage))}>
                        {host.resources.ram_usage.toFixed(1)}%
                      </span>
                    </div>
                    <Progress
                      value={host.resources.ram_usage}
                      className="h-1.5"
                      indicatorClassName={resourceUsageBgClass(host.resources.ram_usage)}
                    />
                    {host.resources.ram_total_gb ? (
                      <div className="flex justify-between">
                        <span className={TEXT.subtitle}>总量</span>
                        <span className="font-mono text-foreground">
                          {formatBytesFromGb(host.resources.ram_total_gb)}
                        </span>
                      </div>
                    ) : null}
                  </div>
                ) : (
                  <span className="text-xs text-muted-foreground">无数据</span>
                )}
              </div>

              {/* 磁盘 */}
              <div className="rounded-lg border border-border bg-card p-3">
                <div className="mb-2 flex items-center gap-2">
                  <HardDrive className="h-4 w-4 text-muted-foreground" />
                  <span className="text-sm font-medium text-foreground">磁盘</span>
                </div>
                {host.resources ? (
                  <div className="space-y-1.5 text-xs">
                    <div className="flex justify-between">
                      <span className={TEXT.subtitle}>使用率</span>
                      <span
                        className={cn(
                          'font-mono',
                          host.resources.disk_usage == null
                            ? 'text-muted-foreground'
                            : resourceUsageTextClass(host.resources.disk_usage),
                        )}
                      >
                        {formatUsagePercent(host.resources.disk_usage, 1)}
                      </span>
                    </div>
                    {host.resources.disk_usage != null ? (
                      <Progress
                        value={host.resources.disk_usage}
                        className="h-1.5"
                        indicatorClassName={resourceUsageBgClass(host.resources.disk_usage)}
                      />
                    ) : null}
                    {host.resources.disk_total_gb ? (
                      <div className="flex justify-between">
                        <span className={TEXT.subtitle}>总量</span>
                        <span className="font-mono text-foreground">
                          {formatBytesFromGb(host.resources.disk_total_gb)}
                        </span>
                      </div>
                    ) : null}
                  </div>
                ) : (
                  <span className="text-xs text-muted-foreground">无数据</span>
                )}
              </div>

              {/* 其他与 Watch 管理 */}
              <div className="rounded-lg border border-border bg-card p-3">
                <div className="mb-2 flex items-center gap-2">
                  <Clock className="h-4 w-4 text-muted-foreground" />
                  <span className="text-sm font-medium text-foreground">运行与 Watch</span>
                </div>
                <div className="space-y-1.5 text-xs">
                  <div className="flex items-center justify-between gap-2">
                    <span className={cn('shrink-0 whitespace-nowrap', TEXT.subtitle)}>Watch</span>
                    <div className="flex items-center gap-2">
                      <span className={host.watcher_admin_active !== false ? 'text-success-text' : 'text-destructive-text'}>
                        {host.watcher_admin_active !== false ? '已激活' : '未激活'}
                      </span>
                      {onWatcherAdminStateChange ? (
                        <button
                          type="button"
                          role="switch"
                          aria-checked={host.watcher_admin_active !== false}
                          aria-label={`${host.name ?? host.id} Watcher 管理开关`}
                          disabled={
                            !canManageWatcherAdminState ||
                            Boolean(isWatcherAdminStateUpdating?.(host.id))
                          }
                          data-testid={`watcher-admin-toggle-${host.id}`}
                          onClick={() =>
                            onWatcherAdminStateChange(host.id, !(host.watcher_admin_active !== false))
                          }
                          className={cn(
                            'relative inline-flex h-5 w-9 shrink-0 cursor-pointer items-center rounded-full',
                            'border-2 border-transparent transition-colors',
                            'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2',
                            'disabled:cursor-not-allowed disabled:opacity-50',
                            host.watcher_admin_active !== false ? 'bg-success' : 'bg-muted',
                          )}
                        >
                          <span
                            className={cn(
                              'pointer-events-none inline-block h-4 w-4 rounded-full bg-card shadow-sm',
                              'ring-0 transition-transform',
                              host.watcher_admin_active !== false ? 'translate-x-4' : 'translate-x-0',
                            )}
                          />
                        </button>
                      ) : null}
                    </div>
                  </div>
                  <div className="flex items-start justify-between gap-2">
                    <span className={cn('shrink-0 whitespace-nowrap', TEXT.subtitle)}>最近心跳</span>
                    <span
                      className="min-w-0 break-words text-right font-mono text-foreground"
                      title={host.last_heartbeat ? formatLocalTime(host.last_heartbeat) : undefined}
                    >
                      {formatHeartbeatLabel(host.last_heartbeat)}
                    </span>
                  </div>
                  {host.resources?.temperature !== undefined ? (
                    <div className="flex justify-between gap-2">
                      <span className={cn('shrink-0 whitespace-nowrap', TEXT.subtitle)}>温度</span>
                      <span
                        className={cn(
                          'font-mono tabular-nums',
                          host.resources.temperature > 80
                            ? 'text-destructive-text'
                            : host.resources.temperature > 60
                              ? 'text-warning-text'
                              : 'text-foreground',
                        )}
                      >
                        {host.resources.temperature.toFixed(1)}°C
                      </span>
                    </div>
                  ) : null}
                  {host.resources?.uptime_seconds !== undefined ? (
                    <div className="flex justify-between gap-2">
                      <span className={cn('shrink-0 whitespace-nowrap', TEXT.subtitle)}>运行时间</span>
                      <span className="font-mono text-foreground">
                        {formatDurationSeconds(host.resources.uptime_seconds, 'compact')}
                      </span>
                    </div>
                  ) : null}
                </div>
              </div>
            </section>

            {/* 2. 存储挂载状态（[L2] 显性化并链往 /storage） */}
            <section
              data-testid={`host-mount-status-${host.id}`}
              className="rounded-lg border border-border bg-card p-3.5"
            >
              <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <FolderSync className="h-4 w-4 text-muted-foreground" />
                  <h3 className="text-sm font-medium text-foreground">存储挂载</h3>
                </div>
                {inRouter ? (
                  <Link
                    to="/storage"
                    className="inline-flex items-center gap-1 text-xs font-medium text-primary hover:underline"
                  >
                    前往文件服务器
                    <ExternalLink className="h-3 w-3" />
                  </Link>
                ) : null}
              </div>
              {mountEntries.length > 0 ? (
                <ul className="divide-y divide-border/60 text-xs">
                  {mountEntries.map((m) => (
                    <li key={m.path} className="flex items-start justify-between gap-3 py-1.5">
                      <span className="min-w-0 flex-1 break-all font-mono text-foreground">
                        {m.path}
                      </span>
                      <div className="flex shrink-0 items-center gap-2">
                        {m.available_gb != null && m.total_gb != null ? (
                          <span className="font-mono text-[11px] text-muted-foreground">
                            可用 {formatBytesFromGb(m.available_gb)} / {formatBytesFromGb(m.total_gb)}
                          </span>
                        ) : null}
                        <span
                          className={cn(
                            'rounded-full px-1.5 py-0.5 text-[11px] font-medium',
                            m.mounted
                              ? 'bg-success/10 text-success-text'
                              : 'bg-destructive/10 text-destructive-text',
                          )}
                        >
                          {m.mounted ? '已挂载' : '未挂载'}
                        </span>
                      </div>
                    </li>
                  ))}
                </ul>
              ) : (
                <p className="text-xs text-muted-foreground">暂无挂载状态上报</p>
              )}
            </section>

            {/* 3. Agent 版本与对齐 */}
            <section className="rounded-lg border border-border bg-card p-3.5">
              <div className="mb-2 flex items-center gap-2">
                <Server className="h-4 w-4 text-muted-foreground" />
                <h3 className="text-sm font-medium text-foreground">Agent 版本</h3>
              </div>
              {host.agent_installed ? (
                <div className="space-y-1.5 text-xs">
                  <div className="flex items-start justify-between gap-3">
                    <span className={cn('shrink-0 whitespace-nowrap', TEXT.subtitle)}>协议</span>
                    <span className="min-w-0 break-all text-right font-mono text-foreground">
                      {host.agent_protocol_version ?? '—'}
                    </span>
                  </div>
                  <div className="flex items-start justify-between gap-3">
                    <span className={cn('shrink-0 whitespace-nowrap', TEXT.subtitle)}>部署摘要</span>
                    <span
                      className="min-w-0 break-all text-right font-mono text-foreground"
                      title={host.agent_artifact_digest ?? undefined}
                    >
                      {host.agent_artifact_digest
                        ? host.agent_artifact_digest.replace(/^sha256:/, '').slice(0, 12)
                        : '未上报'}
                    </span>
                  </div>
                  <div className="flex items-start justify-between gap-3">
                    <span className={cn('shrink-0 whitespace-nowrap', TEXT.subtitle)}>上报修订</span>
                    <span className="min-w-0 break-all text-right font-mono text-foreground">
                      {host.agent_code_revision ? `@${host.agent_code_revision}` : '—'}
                    </span>
                  </div>
                  <div className="flex items-start justify-between gap-3">
                    <span className={cn('shrink-0 whitespace-nowrap', TEXT.subtitle)}>期望修订</span>
                    <span className="min-w-0 break-all text-right font-mono text-foreground">
                      {host.expected_code_revision ? `@${host.expected_code_revision}` : '—'}
                    </span>
                  </div>
                  <div className="flex items-start justify-between gap-3">
                    <span className={cn('shrink-0 whitespace-nowrap', TEXT.subtitle)}>热更新部署</span>
                    <span className="min-w-0 break-all text-right font-mono text-foreground">
                      {host.agent_code_deployed ? `@${host.agent_code_deployed}` : '—'}
                    </span>
                  </div>
                  {host.agent_code_deployed_at ? (
                    <div className="flex items-start justify-between gap-3">
                      <span className={cn('shrink-0 whitespace-nowrap', TEXT.subtitle)}>部署时间</span>
                      <span className="min-w-0 break-words text-right font-mono text-foreground">
                        {formatDateTimeFull(host.agent_code_deployed_at)}
                      </span>
                    </div>
                  ) : null}
                  <div className="flex items-center justify-between gap-3">
                    <span className={cn('shrink-0 whitespace-nowrap', TEXT.subtitle)}>对齐状态</span>
                    <span
                      className={cn(
                        'rounded-full px-1.5 py-0.5 text-[11px] font-medium',
                        agentSyncBadgeClass(host.agent_code_sync_status),
                      )}
                      title={
                        host.agent_code_sync_status === 'matched' &&
                        host.expected_code_revision &&
                        host.agent_code_revision &&
                        host.expected_code_revision !== host.agent_code_revision
                          ? '期望修订随每次合入前进；载荷摘要未变则无需重推——对齐判据是「部署摘要」，不是修订文本'
                          : undefined
                      }
                    >
                      {AGENT_SYNC_LABELS[host.agent_code_sync_status ?? 'unknown']}
                    </span>
                  </div>
                  <div className="pt-0.5 text-[11px] leading-snug text-muted-foreground">
                    对齐以「部署摘要」判定；修订文本仅作溯源，期望修订随每次合入前进
                  </div>
                </div>
              ) : (
                <span className="text-xs text-muted-foreground">未安装 Agent</span>
              )}
            </section>

            {/* 4. 主机能力前置矩阵、逐主机策略与受控回退（ADR-0071 / B17-U3） */}
            <section
              data-testid={`host-capabilities-${host.id}`}
              className="rounded-lg border border-border bg-card p-3.5"
            >
              <div className="mb-2.5 flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <Layers className="h-4 w-4 text-muted-foreground" />
                  <h3 className="text-sm font-medium text-foreground">主机能力前置</h3>
                  {capLoading ? (
                    <Loader2 className="h-3.5 w-3.5 animate-spin text-muted-foreground" />
                  ) : null}
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  {(['usb_net', 'flash'] as const).map((capId) => {
                    const active = capSelected.includes(capId);
                    return (
                      <button
                        key={capId}
                        type="button"
                        data-testid={`host-cap-select-${capId}`}
                        aria-pressed={active}
                        onClick={() => {
                          dryRunSeqRef.current += 1;
                          setDryRunLoading(false);
                          setDryRunResult(null);
                          setCapSelected((prev) =>
                            prev.includes(capId)
                              ? prev.filter((c) => c !== capId)
                              : [...prev, capId],
                          );
                        }}
                        className={cn(
                          'rounded border px-2 py-0.5 font-mono text-[11px] transition-colors',
                          active
                            ? 'border-primary/40 bg-primary/10 font-medium text-primary'
                            : 'border-border text-muted-foreground hover:bg-muted',
                        )}
                      >
                        {capId}
                      </button>
                    );
                  })}
                  {isAdmin && !host.retired_at ? (
                    <>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        data-testid="host-cap-dry-run"
                        disabled={capSelected.length === 0 || dryRunLoading || convergeLoading}
                        onClick={() => void handleDryRun()}
                        className="h-7 px-2 text-xs"
                      >
                        {dryRunLoading ? '预检中…' : '预检 (dry_run)'}
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        data-testid="host-cap-converge"
                        disabled={capSelected.length === 0 || convergeLoading || dryRunLoading}
                        onClick={() => void handleConvergeCapabilities()}
                        className="h-7 px-2.5 text-xs"
                      >
                        {convergeLoading ? '启动中…' : '收敛选中能力'}
                      </Button>
                    </>
                  ) : null}
                </div>
              </div>

              {capError ? (
                <div
                  data-testid="host-cap-error"
                  className="mb-2 flex items-start gap-2 rounded border-l-4 border-destructive bg-destructive/10 px-3 py-2 text-xs text-destructive-text"
                >
                  <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                  <span className="break-words">{capError}</span>
                </div>
              ) : null}

              {capActionMessage ? (
                <div
                  data-testid="host-cap-message"
                  className="mb-2 flex items-start gap-2 rounded border-l-4 border-info bg-info/10 px-3 py-2 text-xs text-info-text"
                >
                  <ShieldCheck className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                  <span className="break-words">{capActionMessage}</span>
                </div>
              ) : null}

              {dryRunResult ? (
                <div
                  data-testid="host-cap-dry-run-result"
                  className="mb-2.5 space-y-1 rounded-md border border-border bg-muted/30 p-2.5 text-xs"
                >
                  <div className="flex items-center justify-between font-medium">
                    <span>dry_run 预检结果：{dryRunResult.capability_status}</span>
                    <span className="text-[11px] text-muted-foreground">
                      {dryRunResult.needs_converge ? '需执行收敛' : '无需写入动作'}
                    </span>
                  </div>
                  <div className="flex flex-wrap gap-1.5">
                    {Object.values(dryRunResult.capability_outcomes ?? {}).map((item) => (
                      <span
                        key={item.capability_id}
                        className={cn(
                          'rounded px-1.5 py-0.5 font-mono text-[11px]',
                          item.status === 'converged' || item.status === 'disabled_by_policy'
                            ? STATUS_CHIP.success
                            : item.status === 'blocked' || item.status === 'failed'
                              ? STATUS_CHIP.destructive
                              : STATUS_CHIP.warning,
                        )}
                      >
                        {item.capability_id}: {item.error_code || item.status}
                        {item.missing_items?.length
                          ? ` [${item.missing_items.join(', ')}]`
                          : ''}
                      </span>
                    ))}
                  </div>
                </div>
              ) : null}

              {capabilityRows.length > 0 ? (
                <div className="space-y-2.5">
                  {capabilityRows.map((cap) => {
                    const stageInfo = capabilityStageDisplay(cap);
                    const isEditing = editingCapId === cap.capability_id;
                    const isRollbackOpen = rollbackCapId === cap.capability_id;
                    const reported = cap.reported || reportedCapSet.has(cap.capability_id);
                    const selectedPortSet = new Set(parseUsbPortTokens(editUsbPorts));
                    return (
                      <div
                        key={cap.capability_id}
                        data-testid={`host-cap-card-${cap.capability_id}`}
                        className="rounded-md border border-border bg-muted/20 p-2.5 text-xs"
                      >
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="font-mono font-semibold text-foreground">
                            {cap.capability_id}
                          </span>
                          <span className="text-muted-foreground">
                            {formatCapabilityDisplayName(cap)}
                          </span>
                          <span className={cn('rounded-full px-1.5 py-0.5 text-[11px] font-medium', stageInfo.tone)}>
                            {stageInfo.label}
                          </span>
                          <span
                            className={cn(
                              'rounded-full px-1.5 py-0.5 text-[11px]',
                              reported ? STATUS_CHIP.success : STATUS_CHIP.muted,
                            )}
                          >
                            {reported ? '心跳已上报' : '心跳未上报'}
                          </span>
                          <span className="rounded bg-muted px-1.5 py-0.5 font-mono text-[11px] text-muted-foreground">
                            策略: {TARGET_STATE_LABELS[cap.target_state] ?? cap.target_state}
                            {cap.policy_version > 0 ? ` v${cap.policy_version}` : ''}
                          </span>
                          {isAdmin && !host.retired_at ? (
                            <div className="ml-auto flex items-center gap-1.5">
                              <Button
                                type="button"
                                size="sm"
                                variant="ghost"
                                data-testid={`host-cap-edit-${cap.capability_id}`}
                                onClick={() =>
                                  isEditing ? setEditingCapId(null) : openPolicyEditor(cap)
                                }
                                className="h-6 gap-1 px-2 text-[11px]"
                              >
                                <Pencil className="h-3 w-3" />
                                {isEditing ? '收起策略' : '编辑策略'}
                              </Button>
                              {cap.rollback_available ? (
                                <Button
                                  type="button"
                                  size="sm"
                                  variant="outline"
                                  data-testid={`host-cap-rollback-${cap.capability_id}`}
                                  onClick={() =>
                                    setRollbackCapId(isRollbackOpen ? null : cap.capability_id)
                                  }
                                  className="h-6 gap-1 px-2 text-[11px]"
                                >
                                  <RotateCcw className="h-3 w-3" />
                                  受控回退
                                </Button>
                              ) : null}
                            </div>
                          ) : null}
                        </div>

                        <div className="mt-1.5 flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-muted-foreground">
                          {cap.target_version ? (
                            <span>
                              目标版本：<code className="font-mono text-foreground">{cap.target_version}</code>
                            </span>
                          ) : null}
                          {cap.capability_id === 'usb_net' && cap.allowed_usb_ports?.length ? (
                            <span>
                              白名单端口：
                              <code className="font-mono text-foreground">
                                {cap.allowed_usb_ports.join(', ')}
                              </code>
                            </span>
                          ) : null}
                          {cap.capability_id === 'usb_net' && cap.usbnet_max_devices != null ? (
                            <span>
                              上限：<code className="font-mono text-foreground">{cap.usbnet_max_devices}</code>
                            </span>
                          ) : null}
                          {cap.confirmed_at ? (
                            <span
                              title={
                                cap.confirmed_instance_id
                                  ? `Agent 实例 ID: ${cap.confirmed_instance_id}`
                                  : undefined
                              }
                            >
                              确认于 {formatHeartbeatLabel(cap.confirmed_at)}
                              {cap.confirmed_instance_id ? (
                                <code className="ml-1 font-mono text-[10px] text-foreground/80">
                                  ({cap.confirmed_instance_id.slice(0, 8)})
                                </code>
                              ) : null}
                            </span>
                          ) : null}
                        </div>

                        {cap.capability_id === 'usb_net' &&
                        cap.target_state === 'enabled' &&
                        !cap.verify_pubkey_configured ? (
                          <div className="mt-1.5 rounded bg-destructive/10 px-2 py-1 text-[11px] text-destructive-text">
                            控制面供网验签公钥未配置（verify_pubkey_configured=false），收敛前需先在服务端配置 STP_USBNET_GRANT_SIGNING_KEY。
                          </div>
                        ) : null}

                        {cap.missing_items.length > 0 ? (
                          <div
                            data-testid={`host-cap-missing-${cap.capability_id}`}
                            className="mt-1.5 flex flex-wrap items-center gap-1 text-[11px] text-warning-text"
                          >
                            <span>缺项：</span>
                            {cap.missing_items.map((item) => (
                              <span
                                key={item}
                                className="rounded bg-warning/10 px-1.5 py-0.5 font-mono"
                              >
                                {item}
                              </span>
                            ))}
                          </div>
                        ) : null}

                        {cap.last_error ? (
                          <div className="mt-1 break-words text-[11px] text-destructive-text">
                            最近错误：{cap.last_error}
                          </div>
                        ) : null}

                        {isEditing ? (
                          <div
                            data-testid={`host-cap-editor-${cap.capability_id}`}
                            className="mt-2.5 space-y-2 rounded border border-border bg-card p-2.5"
                          >
                            <div className="flex flex-wrap items-center gap-1.5">
                              <span className="text-[11px] font-medium text-muted-foreground">
                                目标状态：
                              </span>
                              {(['enabled', 'disabled', 'unconfigured'] as const).map((st) => (
                                <button
                                  key={st}
                                  type="button"
                                  data-testid={`host-cap-target-${cap.capability_id}-${st}`}
                                  onClick={() => setEditTargetState(st)}
                                  className={cn(
                                    'rounded border px-2 py-0.5 text-[11px] transition-colors',
                                    editTargetState === st
                                      ? 'border-primary bg-primary/10 font-medium text-primary'
                                      : 'border-border text-muted-foreground hover:bg-muted',
                                  )}
                                >
                                  {TARGET_STATE_LABELS[st]}
                                </button>
                              ))}
                            </div>

                            {cap.capability_id === 'usb_net' ? (
                              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                                <label className="space-y-1 text-[11px]">
                                  <span className="text-muted-foreground">
                                    允许 USB 端口（逗号分隔，如 1-1.2, 1-1.3）
                                  </span>
                                  <Input
                                    data-testid="host-cap-usbnet-ports-input"
                                    value={editUsbPorts}
                                    onChange={(e) => setEditUsbPorts(e.target.value)}
                                    placeholder="1-1.2, 1-1.3"
                                    className="h-7 font-mono text-xs"
                                  />
                                </label>
                                <label className="space-y-1 text-[11px]">
                                  <span className="text-muted-foreground">
                                    最大供网设备数（1–32）
                                  </span>
                                  <Input
                                    type="number"
                                    min={1}
                                    max={32}
                                    data-testid="host-cap-usbnet-max-devices-input"
                                    value={editMaxDevices}
                                    onChange={(e) => setEditMaxDevices(e.target.value)}
                                    className="h-7 font-mono text-xs"
                                  />
                                </label>
                                {usbPortCandidatesLoading ? (
                                  <div className="text-[11px] text-muted-foreground sm:col-span-2">
                                    正在读取本机在线设备 USB 端口…
                                  </div>
                                ) : usbPortCandidates.length > 0 ? (
                                  <div
                                    data-testid="host-cap-usbnet-port-suggestions"
                                    className="flex flex-wrap items-center gap-1.5 sm:col-span-2"
                                  >
                                    <span className="text-[11px] text-muted-foreground">
                                      本机在线端口（点击选填）：
                                    </span>
                                    {usbPortCandidates.map((cand) => {
                                      const picked = selectedPortSet.has(cand.devpath);
                                      return (
                                        <button
                                          key={cand.devpath}
                                          type="button"
                                          data-testid={`host-cap-usbnet-port-chip-${cand.devpath}`}
                                          aria-pressed={picked}
                                          title={`${cand.serial}${cand.model ? ` (${cand.model})` : ''}`}
                                          onClick={() => toggleUsbPortToken(cand.devpath)}
                                          className={cn(
                                            'rounded border px-1.5 py-0.5 font-mono text-[11px] transition-colors',
                                            picked
                                              ? 'border-primary/40 bg-primary/10 font-medium text-primary'
                                              : 'border-border text-muted-foreground hover:bg-muted hover:text-foreground',
                                          )}
                                        >
                                          {cand.devpath}
                                        </button>
                                      );
                                    })}
                                  </div>
                                ) : null}
                                <div className="flex flex-wrap items-center gap-1.5 sm:col-span-2">
                                  <span className="text-[11px] text-muted-foreground">出口白名单：</span>
                                  {(['direct', 'vpn'] as const).map((egress) => {
                                    const active = editEgresses.includes(egress);
                                    return (
                                      <button
                                        key={egress}
                                        type="button"
                                        data-testid={`host-cap-egress-${egress}`}
                                        onClick={() => {
                                          setPolicyError(null);
                                          setEditEgresses((prev) =>
                                            prev.includes(egress)
                                              ? prev.filter((item) => item !== egress)
                                              : [...prev, egress],
                                          );
                                        }}
                                        className={cn(
                                          'rounded border px-2 py-0.5 font-mono text-[11px]',
                                          active
                                            ? 'border-primary/40 bg-primary/10 text-primary'
                                            : 'border-border text-muted-foreground',
                                        )}
                                      >
                                        {egress}
                                      </button>
                                    );
                                  })}
                                </div>
                                {editEgresses.includes('vpn') ? (
                                  <div
                                    data-testid="host-cap-usbnet-vpn-profile-panel"
                                    className="space-y-2 rounded border border-border/80 bg-muted/20 p-2 sm:col-span-2"
                                  >
                                    <div className="text-[11px] text-muted-foreground">
                                      VPN 出口配置（<code className="font-mono text-foreground">egress_profiles.vpn</code>
                                      ，固定网桥 <code className="font-mono text-foreground">br-stpusb-vpn</code>
                                      ，子网须为互不重叠的 RFC 1918 私网段）
                                    </div>
                                    <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                                      <label className="space-y-1 text-[11px]">
                                        <span className="text-muted-foreground">
                                          VPN 子网 CIDR *（/16–/29）
                                        </span>
                                        <Input
                                          data-testid="host-cap-vpn-subnet-input"
                                          value={editVpnSubnetCidr}
                                          onChange={(e) => setEditVpnSubnetCidr(e.target.value)}
                                          placeholder="10.200.4.0/22"
                                          className="h-7 bg-card font-mono text-xs"
                                        />
                                      </label>
                                      <label className="space-y-1 text-[11px]">
                                        <span className="text-muted-foreground">
                                          VPN 上游 DNS *（逗号分隔）
                                        </span>
                                        <Input
                                          data-testid="host-cap-vpn-dns-input"
                                          value={editVpnUpstreamDns}
                                          onChange={(e) => setEditVpnUpstreamDns(e.target.value)}
                                          placeholder="223.5.5.5, 223.6.6.6"
                                          className="h-7 bg-card font-mono text-xs"
                                        />
                                      </label>
                                      <label className="space-y-1 text-[11px]">
                                        <span className="text-muted-foreground">
                                          VPN 上行网卡（可选）
                                        </span>
                                        <Input
                                          data-testid="host-cap-vpn-uplink-input"
                                          value={editVpnUplinkIface}
                                          onChange={(e) => setEditVpnUplinkIface(e.target.value)}
                                          placeholder="tun0"
                                          className="h-7 bg-card font-mono text-xs"
                                        />
                                      </label>
                                      <label className="space-y-1 text-[11px]">
                                        <span className="text-muted-foreground">
                                          VPN 网关 IP（可选，逗号分隔）
                                        </span>
                                        <Input
                                          data-testid="host-cap-vpn-gateways-input"
                                          value={editVpnGatewayIps}
                                          onChange={(e) => setEditVpnGatewayIps(e.target.value)}
                                          placeholder="198.51.100.1"
                                          className="h-7 bg-card font-mono text-xs"
                                        />
                                      </label>
                                    </div>
                                    <label className="flex items-center gap-1.5 text-[11px] text-muted-foreground">
                                      <input
                                        type="checkbox"
                                        data-testid="host-cap-vpn-local-dns-checkbox"
                                        checked={editVpnLocalDnsForward}
                                        onChange={(e) => setEditVpnLocalDnsForward(e.target.checked)}
                                        className="h-3.5 w-3.5 rounded border-border"
                                      />
                                      <span>启用本地 DNS 转发（local_dns_forward）</span>
                                    </label>
                                  </div>
                                ) : null}
                              </div>
                            ) : null}

                            {policyError ? (
                              <div
                                data-testid="host-cap-policy-error"
                                className="text-[11px] text-destructive-text"
                              >
                                {policyError}
                              </div>
                            ) : null}

                            <div className="flex justify-end gap-2">
                              <Button
                                type="button"
                                size="sm"
                                variant="ghost"
                                onClick={() => setEditingCapId(null)}
                                className="h-7 px-2 text-xs"
                              >
                                取消
                              </Button>
                              <Button
                                type="button"
                                size="sm"
                                data-testid={`host-cap-save-${cap.capability_id}`}
                                disabled={policySaving}
                                onClick={() => void handleSavePolicy(cap.capability_id)}
                                className="h-7 px-2.5 text-xs"
                              >
                                {policySaving ? '保存中…' : '保存策略'}
                              </Button>
                            </div>
                          </div>
                        ) : null}

                        {isRollbackOpen ? (
                          <div
                            data-testid={`host-cap-rollback-confirm-box-${cap.capability_id}`}
                            className="mt-2.5 space-y-2 rounded border border-warning/40 bg-warning/10 p-2.5 text-xs"
                          >
                            <div className="font-medium text-warning-text">
                              受控配置回退说明：将按上一次收敛前快照回退远端配置；回退成功后后端会同步恢复对应的 DB 策略与 target_state（若快照为禁用态且当前策略仍为启用，请在回退后按需调整目标状态以防下次收敛重新启用）。
                            </div>
                            <Input
                              data-testid={`host-cap-rollback-reason-${cap.capability_id}`}
                              value={rollbackReason}
                              onChange={(e) => setRollbackReason(e.target.value)}
                              placeholder="回退原因（可选）"
                              className="h-7 bg-card text-xs"
                            />
                            <div className="flex justify-end gap-2">
                              <Button
                                type="button"
                                size="sm"
                                variant="ghost"
                                onClick={() => setRollbackCapId(null)}
                                className="h-7 px-2 text-xs"
                              >
                                取消
                              </Button>
                              <Button
                                type="button"
                                size="sm"
                                variant="destructive"
                                data-testid={`host-cap-rollback-submit-${cap.capability_id}`}
                                disabled={rollbackLoading}
                                onClick={() => void handleConfirmRollback(cap.capability_id)}
                                className="h-7 px-2.5 text-xs"
                              >
                                {rollbackLoading ? '回退中…' : '确认受控回退'}
                              </Button>
                            </div>
                          </div>
                        ) : null}
                      </div>
                    );
                  })}
                </div>
              ) : (
                <p className="text-xs text-muted-foreground">暂无能力前置数据</p>
              )}

              {activeCapConsoleId ? (
                <div
                  data-testid="host-cap-run-console"
                  className="mt-3 rounded-md border border-border p-2"
                >
                  <div className="mb-1.5 flex items-center justify-between text-[11px] text-muted-foreground">
                    <span className="font-mono">RunConsole: {activeCapConsoleId}</span>
                  </div>
                  <LiveConsole
                    key={`${host.id}:${activeCapConsoleId}`}
                    consoleRunId={activeCapConsoleId}
                    height="220px"
                    onStatusChange={(st) => {
                      const targetHostId = host.id;
                      const epoch = capSessionEpochRef.current;
                      if (!isCapSessionCurrent(targetHostId, epoch)) return;
                      if (st === 'SUCCESS' || st === 'FAILED' || st === 'CANCELED') {
                        void loadCapabilities(targetHostId, epoch).then(() => {
                          if (isCapSessionCurrent(targetHostId, epoch)) {
                            onCapabilitiesUpdated?.(targetHostId);
                          }
                        });
                      }
                    }}
                  />
                </div>
              ) : null}
            </section>

            {/* 5. USB / Hub 与对账诊断 */}
            <section
              data-testid={`host-usb-diagnostics-${host.id}`}
              className="rounded-lg border border-border bg-card p-3.5"
            >
              <div className="mb-2.5 flex flex-wrap items-center gap-2">
                <Usb className="h-4 w-4 text-muted-foreground" />
                <h3 className="text-sm font-medium text-foreground">USB / Hub 与对账诊断</h3>
                {host.usb_kernel_log ? (
                  <span
                    className={cn(
                      'rounded-full px-1.5 py-0.5 text-[11px] font-medium',
                      host.usb_kernel_log === 'ok'
                        ? 'bg-success/10 text-success-text'
                        : host.usb_kernel_log === 'unavailable'
                          ? 'bg-destructive/10 text-destructive-text'
                          : 'bg-muted text-muted-foreground',
                    )}
                  >
                    内核日志通道：
                    {host.usb_kernel_log === 'ok'
                      ? '正常'
                      : host.usb_kernel_log === 'unavailable'
                        ? '不可读'
                        : '未知'}
                  </span>
                ) : null}
                {isAdmin && !host.retired_at && (onSetDeviceIntent || onClearDeviceIntent) ? (
                  <div className="ml-auto flex items-center gap-1.5">
                    {host.emptied_at
                      ? onClearDeviceIntent && (
                          <button
                            type="button"
                            disabled={isDeviceIntentUpdating?.(host.id)}
                            onClick={() => onClearDeviceIntent(host)}
                            data-testid={`host-clear-emptied-${host.id}`}
                            className="inline-flex items-center gap-1 rounded-md bg-muted px-2.5 py-1 text-xs font-medium text-foreground transition-colors hover:bg-muted/80 disabled:opacity-50"
                          >
                            解除设备面已处置
                          </button>
                        )
                      : onSetDeviceIntent && (
                          <button
                            type="button"
                            disabled={isDeviceIntentUpdating?.(host.id)}
                            onClick={() => onSetDeviceIntent(host)}
                            data-testid={`host-set-emptied-${host.id}`}
                            className="inline-flex items-center gap-1 rounded-md bg-muted px-2.5 py-1 text-xs font-medium text-muted-foreground transition-colors hover:bg-muted/80 hover:text-foreground disabled:opacity-50"
                          >
                            标记设备面已处置（空置）
                          </button>
                        )}
                  </div>
                ) : null}
              </div>

              <div className="grid grid-cols-1 gap-3 text-xs sm:grid-cols-2">
                <div className="space-y-1">
                  <div className="font-medium text-muted-foreground">设备可见性（L1–L4）</div>
                  <div className="flex justify-between gap-2">
                    <span className="shrink-0 whitespace-nowrap text-muted-foreground">
                      USB / ADB 接口 / 在线
                    </span>
                    <span className="font-mono text-foreground">
                      {host.usb_device_count ?? '—'} / {host.adb_interface_count ?? '—'} /{' '}
                      {host.device_count ?? 0}
                    </span>
                  </div>
                  {host.ledger_device_count != null ? (
                    <div className="flex justify-between gap-2">
                      <span className="shrink-0 whitespace-nowrap text-muted-foreground">
                        台账在册设备
                      </span>
                      <span className="font-mono text-foreground">
                        {host.ledger_device_count}
                      </span>
                    </div>
                  ) : null}
                  {host.ledger_latest_seen_at ? (
                    <div className="flex justify-between gap-2 text-[11px]">
                      <span className="shrink-0 whitespace-nowrap text-muted-foreground">
                        台账最近活跃
                      </span>
                      <span className="font-mono text-foreground">
                        {formatDateTimeFull(host.ledger_latest_seen_at)}
                      </span>
                    </div>
                  ) : null}
                  {host.adb_state_counts ? (
                    <div className="flex flex-wrap gap-1.5 text-[11px] text-muted-foreground">
                      <span>device {host.adb_state_counts.device ?? 0}</span>
                      <span
                        className={
                          (host.adb_state_counts.offline ?? 0) > 0
                            ? 'font-medium text-warning-text'
                            : undefined
                        }
                      >
                        offline {host.adb_state_counts.offline ?? 0}
                      </span>
                      <span
                        className={
                          (host.adb_state_counts.unauthorized ?? 0) > 0
                            ? 'font-medium text-warning-text'
                            : undefined
                        }
                      >
                        unauth {host.adb_state_counts.unauthorized ?? 0}
                      </span>
                    </div>
                  ) : null}
                </div>

                <div className="space-y-1">
                  <div className="font-medium text-muted-foreground">外接 Hub 拓扑（sysfs）</div>
                  {host.usb_hub_topology ? (
                    <>
                      <div className="flex justify-between gap-2">
                        <span className="shrink-0 whitespace-nowrap text-muted-foreground">
                          级联 Hub / 无驱动半枚举
                        </span>
                        <span
                          className={cn(
                            'font-mono',
                            host.usb_hub_topology.unbound_hubs > 0
                              ? 'font-semibold text-warning-text'
                              : 'text-foreground',
                          )}
                        >
                          {host.usb_hub_topology.cascade_hubs} / {host.usb_hub_topology.unbound_hubs}
                        </span>
                      </div>
                      {host.usb_hub_topology.unbound_hubs > 0 ? (
                        <div className="break-words text-[11px] text-muted-foreground">
                          {host.usb_hub_topology.unbound_idle_bus_hubs >=
                          host.usb_hub_topology.unbound_hubs
                            ? '仅落在无在用设备的闲置总线（SS 退化分支）'
                            : `含 ${host.usb_hub_topology.unbound_hubs - host.usb_hub_topology.unbound_idle_bus_hubs} 只在用总线 Hub 未绑定驱动`}
                        </div>
                      ) : null}
                    </>
                  ) : (
                    <div className="text-muted-foreground">待 Agent 升级后上报</div>
                  )}
                </div>

                <div className="space-y-1">
                  <div className="font-medium text-muted-foreground">主控与端口体检（sysfs）</div>
                  {host.usb_controller_health ? (
                    (() => {
                      const c = host.usb_controller_health;
                      const items: Array<{ label: string; count: number; danger: boolean }> = [
                        { label: 'xHCI 失绑', count: c.unbound_xhci_controllers, danger: true },
                        { label: '根口禁用', count: c.disabled_root_ports, danger: true },
                        { label: '过流端口', count: c.over_current_ports, danger: true },
                        { label: 'Hub 口禁用', count: c.disabled_hub_ports, danger: false },
                        { label: '卡死(default)', count: c.stuck_default_ports, danger: false },
                      ].filter((item) => item.count > 0);
                      if (items.length === 0) {
                        return <div className="text-success-text">主控与端口状态正常</div>;
                      }
                      return (
                        <div className="flex flex-wrap gap-1.5">
                          {items.map((item) => (
                            <span
                              key={item.label}
                              className={cn(
                                'rounded px-1.5 py-0.5 font-mono text-[11px]',
                                item.danger
                                  ? 'bg-destructive/10 text-destructive-text'
                                  : 'bg-warning/10 text-warning-text',
                              )}
                            >
                              {item.label}: {item.count}
                            </span>
                          ))}
                        </div>
                      );
                    })()
                  ) : (
                    <div className="text-muted-foreground">待 Agent 升级后上报</div>
                  )}
                </div>

                <div className="space-y-1">
                  <div className="font-medium text-muted-foreground">近 1 小时内核 USB 错误</div>
                  {host.usb_kernel_errors_1h ? (
                    (() => {
                      const nonZero = Object.entries(host.usb_kernel_errors_1h).filter(
                        ([, v]) => typeof v === 'number' && v > 0,
                      );
                      if (nonZero.length === 0) {
                        return <div className="text-success-text">0 条错误</div>;
                      }
                      return (
                        <div className="flex flex-wrap gap-1.5">
                          {nonZero.map(([k, v]) => (
                            <span
                              key={k}
                              className="rounded bg-warning/10 px-1.5 py-0.5 font-mono text-[11px] text-warning-text"
                            >
                              {usbKernelErrorLabels[k] || k}: {v}
                            </span>
                          ))}
                        </div>
                      );
                    })()
                  ) : (
                    <div className="text-muted-foreground">无计数数据</div>
                  )}
                </div>

                <div className="space-y-1">
                  <div className="font-medium text-muted-foreground">SSH 拓扑对账探针</div>
                  {host.health_probe ? (
                    <>
                      <div className="flex items-start justify-between gap-2">
                        <span className="shrink-0 whitespace-nowrap text-muted-foreground">
                          拓扑 / 结论
                        </span>
                        <span
                          className={cn(
                            'min-w-0 break-words text-right font-medium',
                            host.health_probe.strike_open
                              ? 'text-destructive-text'
                              : 'text-foreground',
                          )}
                        >
                          {probeTopologyLabels[host.health_probe.topology ?? ''] ??
                            host.health_probe.topology ??
                            '—'}
                          {' · '}
                          {probeVerdictLabels[host.health_probe.verdict ?? ''] ??
                            host.health_probe.verdict ??
                            '—'}
                        </span>
                      </div>
                      <div className="flex justify-between gap-2 text-[11px] text-muted-foreground">
                        <span className="shrink-0 whitespace-nowrap">连续异常窗口</span>
                        <span
                          className={
                            host.health_probe.strike_open
                              ? 'font-medium text-destructive-text'
                              : undefined
                          }
                        >
                          {host.health_probe.strike_open ? '已触发（需核查）' : '正常'}
                        </span>
                      </div>
                      {(host.health_probe.uhubctl_status ||
                        (host.health_probe.powered_off_ports?.length ?? 0) > 0) ? (
                        <div className="mt-1.5 space-y-1 border-t border-border/60 pt-1.5 text-[11px]">
                          <div className="flex items-start justify-between gap-2">
                            <span className="shrink-0 whitespace-nowrap text-muted-foreground">
                              VBUS 供电（uhubctl）
                            </span>
                            {(host.health_probe.powered_off_ports?.length ?? 0) > 0 ? (
                              <span className="font-medium text-info-text">
                                {host.health_probe.powered_off_ports!.length} 口断电（0000 off）
                              </span>
                            ) : host.health_probe.uhubctl_status === 'ok' ? (
                              <span className="text-success-text">全部已供电</span>
                            ) : host.health_probe.uhubctl_status === 'unavailable' ? (
                              <span className="text-muted-foreground">未安装（可在上方主机能力前置中勾选 flash 收敛）</span>
                            ) : host.health_probe.uhubctl_status === 'skipped_unbound_hub' ? (
                              <span className="text-muted-foreground">已跳过（存在半枚举 Hub）</span>
                            ) : host.health_probe.uhubctl_status === 'timeout' ? (
                              <span className="text-warning-text">巡检超时</span>
                            ) : (
                              <span className="text-muted-foreground">未采集</span>
                            )}
                          </div>
                          {(host.health_probe.powered_off_ports?.length ?? 0) > 0 ? (
                            <>
                              <div className="flex flex-wrap gap-1">
                                {host.health_probe.powered_off_ports!.map((port) => {
                                  const serial = host.usb_power_slot_serials?.[port];
                                  return (
                                    <span
                                      key={port}
                                      className="rounded bg-info/10 px-1.5 py-0.5 font-mono text-[11px] text-info-text"
                                    >
                                      {serial ? `${port} (${serial})` : port}
                                    </span>
                                  );
                                })}
                              </div>
                              <div className="text-[10px] leading-snug text-muted-foreground">
                                端口供电被 uhubctl 关闭（非端口损坏），可用 uhubctl -a on 恢复供电
                              </div>
                            </>
                          ) : null}
                        </div>
                      ) : null}
                    </>
                  ) : (
                    <div className="text-muted-foreground">暂无探针记录</div>
                  )}
                  {host.self_heal ? (
                    <div className="mt-1.5 space-y-1 border-t border-border/60 pt-1.5 text-[11px]">
                      <div className="flex items-start justify-between gap-2">
                        <span className="shrink-0 whitespace-nowrap text-muted-foreground">
                          自愈熔断态
                        </span>
                        <span
                          className={cn(
                            'min-w-0 break-words text-right',
                            host.self_heal.fuse_open
                              ? 'font-medium text-destructive-text'
                              : 'text-foreground',
                          )}
                        >
                          {host.self_heal.fuse_open
                            ? `${host.self_heal.state === 'hardware_suspect' ? '疑似硬件' : '需人工'} (${host.self_heal.fuse_reason ?? '—'})`
                            : host.self_heal.state ?? 'idle'}
                        </span>
                      </div>
                      {host.self_heal.xhci ? (
                        <div className="flex items-start justify-between gap-2 text-muted-foreground">
                          <span className="shrink-0 whitespace-nowrap">xHCI 计数 (boot/48h)</span>
                          <span className="min-w-0 break-all text-right font-mono">
                            {host.self_heal.xhci.boot_attempts ?? 0} /{' '}
                            {host.self_heal.xhci.window_attempts ?? 0}
                            {host.self_heal.xhci.last_marker
                              ? ` · ${host.self_heal.xhci.last_marker}`
                              : ''}
                          </span>
                        </div>
                      ) : null}
                    </div>
                  ) : null}
                </div>
              </div>
            </section>

            {/* 6. 脚本在位（抽屉打开时按需懒加载 + 链往 /script-management） */}
            {hasScriptPresenceLoader ? (
              <section
                data-testid={`host-script-presence-${host.id}`}
                className="rounded-lg border border-border bg-card p-3.5"
              >
                <div className="mb-2 flex flex-wrap items-center gap-2">
                  <ClipboardCheck className="h-4 w-4 text-muted-foreground" />
                  <h3 className="text-sm font-medium text-foreground">脚本在位</h3>
                  {presence?.data?.checked_at ? (
                    <span
                      className="text-[11px] text-muted-foreground"
                      title={formatLocalTime(presence.data.checked_at)}
                    >
                      核验于 {formatHeartbeatLabel(presence.data.checked_at)}
                    </span>
                  ) : null}
                  <div className="ml-auto flex items-center gap-2">
                    {inRouter ? (
                      <Link
                        to="/script-management"
                        className="inline-flex items-center gap-1 text-xs font-medium text-primary hover:underline"
                      >
                        脚本库
                        <ExternalLink className="h-3 w-3" />
                      </Link>
                    ) : null}
                    {isAdmin && onRefreshScriptPresence ? (
                      <button
                        type="button"
                        onClick={() => onRefreshScriptPresence(host.id)}
                        disabled={refreshingPresence}
                        aria-label={`${host.name ?? host.id} 重新核验脚本在位`}
                        className="inline-flex items-center gap-1 rounded-md bg-primary/10 px-2.5 py-1 text-xs font-medium text-primary transition-colors hover:bg-primary/15 disabled:cursor-not-allowed disabled:opacity-50"
                      >
                        <RefreshCw className={cn('h-3.5 w-3.5', refreshingPresence && 'animate-spin')} />
                        {refreshingPresence ? '核验中...' : '重新核验'}
                      </button>
                    ) : null}
                  </div>
                </div>

                {presence?.status === 'error' ? (
                  <p className="mb-2 break-words text-[11px] text-destructive-text">
                    核验数据加载失败：{presence.error || '未知错误'}
                    {onReloadScriptPresence ? (
                      <button
                        type="button"
                        onClick={() => onReloadScriptPresence(host.id)}
                        className="ml-2 rounded-md px-1.5 py-0.5 font-medium text-primary hover:bg-primary/10"
                      >
                        重试
                      </button>
                    ) : null}
                  </p>
                ) : null}

                {!presence || (presence.status === 'loading' && !presence.data) ? (
                  <span className="text-xs text-muted-foreground">加载中...</span>
                ) : presence.data ? (
                  <div className="space-y-1.5">
                    <div className="flex flex-wrap gap-x-3 gap-y-1 text-[11px] text-muted-foreground">
                      <span>在位 {presence.data.counts.present}</span>
                      <span
                        className={
                          presence.data.counts.missing + presence.data.counts.mismatch > 0
                            ? 'text-destructive-text'
                            : undefined
                        }
                      >
                        缺口 {presence.data.counts.missing + presence.data.counts.mismatch}
                        （缺失 {presence.data.counts.missing} · 内容不符{' '}
                        {presence.data.counts.mismatch}）
                      </span>
                      <span>未知 {presence.data.counts.unknown}</span>
                      <span>维护窗 {presence.data.counts.maintenance}</span>
                    </div>
                    {presenceItems.length === 0 ? (
                      presence.data.counts.n_a > 0 ? (
                        <p className="text-xs text-muted-foreground">
                          本轮已 sweep，全部 {presence.data.counts.n_a} 项均「不适用」（可达集与目标版本不相交）。
                        </p>
                      ) : (
                        <p className="text-xs text-muted-foreground">
                          暂无条目——该主机尚未跑过 sweep，可点「重新核验」。
                        </p>
                      )
                    ) : (
                      <ul className="divide-y divide-border/60">
                        {presenceItems.map((item) => (
                          <li
                            key={`${item.name}@${item.version}`}
                            className="flex flex-wrap items-start gap-2 py-1.5"
                          >
                            <span
                              className={cn(
                                'mt-px inline-flex shrink-0 items-center rounded-full px-1.5 py-0.5 text-[11px] font-medium',
                                scriptPresenceStateClass(item.state),
                              )}
                            >
                              {SCRIPT_PRESENCE_LABELS[item.state] ?? item.state}
                            </span>
                            <span className="shrink-0 font-mono text-xs text-foreground">
                              {item.name}@{item.version}
                            </span>
                            {item.detail ? (
                              <span className="min-w-0 flex-1 break-all whitespace-normal text-[11px] text-muted-foreground">
                                {item.detail}
                              </span>
                            ) : null}
                          </li>
                        ))}
                      </ul>
                    )}
                  </div>
                ) : null}
              </section>
            ) : null}
          </SheetBody>

          <SheetFooter className="justify-between">
            {inRouter ? (
              <Button variant="outline" size="sm" asChild className="gap-1.5">
                <Link to={`/assistant?prompt=${encodeURIComponent(aiPrompt)}`}>
                  <Sparkles className="h-3.5 w-3.5 text-primary" />
                  向 AI 助手提问
                </Link>
              </Button>
            ) : (
              <span />
            )}
            <div className="flex items-center gap-2">
              {!host.retired_at && host.status === 'ONLINE' && onHotUpdate ? (
                <Button
                  type="button"
                  size="sm"
                  disabled={isHotUpdating?.(host.id)}
                  onClick={() => onHotUpdate(host.id)}
                >
                  {isHotUpdating?.(host.id) ? '更新中...' : '热更新 Agent'}
                </Button>
              ) : !host.retired_at && host.status !== 'ONLINE' && onInstall ? (
                <Button
                  type="button"
                  size="sm"
                  disabled={isInstalling?.(host.id)}
                  onClick={() => onInstall(host.id)}
                >
                  {isInstalling?.(host.id)
                    ? '安装中...'
                    : host.agent_installed
                      ? '重新安装'
                      : '首次安装'}
                </Button>
              ) : null}
              <Button type="button" variant="outline" size="sm" onClick={onClose}>
                关闭
              </Button>
            </div>
          </SheetFooter>
        </SheetContent>
      ) : null}
    </Sheet>
  );
}
