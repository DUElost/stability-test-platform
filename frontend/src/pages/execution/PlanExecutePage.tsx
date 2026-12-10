import { deviceProductText } from '@/utils/deviceProduct';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { Link, useNavigate, useSearchParams } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Skeleton } from '@/components/ui/skeleton';
import { useToast } from '@/hooks/useToast';
import { usePagination } from '@/hooks/usePagination';
import { api, ApiError, fetchAllDevices, fetchAllHosts, fetchAllPlans, type HostActiveJob, type PlanRunPreview } from '@/utils/api';
import { deviceKeys, hostKeys, jobKeys, planKeys, planRunKeys, projectKeys } from '@/utils/api/queryKeys';
import { Smartphone, ExternalLink, RefreshCw, Trash2, ChevronLeft } from 'lucide-react';
import { PageContainer, PageHeader } from '@/components/layout';
import { ALERT_BANNER, TEXT } from '@/design-system/tokens';
import { cn } from '@/lib/utils';
import { EmptyState } from '@/components/ui/empty-state';
import { ErrorState } from '@/components/ui/error-state';
import {
  compareNodeEntries,
  buildCapacityPlan,
  buildDeviceReadinessRows,
  markVbusSelectable,
  evaluateCapacityOverflow,
  summarizeDeviceReadiness,
  type ReadinessDevice,
} from '@/utils/planExecuteReadiness';
import { ExecuteCommandBar } from '@/components/execution/plan-execute/ExecuteCommandBar';
import { DeviceFilterBar } from '@/components/execution/plan-execute/DeviceFilterBar';
import { DeviceMatrix, applyMatrixSelection } from '@/components/execution/plan-execute/DeviceMatrix';
import { DeviceNodeRail } from '@/components/execution/plan-execute/DeviceNodeRail';
import { DeviceTablePanel } from '@/components/execution/plan-execute/DeviceTablePanel';
import { DeviceWorkspace } from '@/components/execution/plan-execute/DeviceWorkspace';
import { DispatchCockpit } from '@/components/execution/plan-execute/DispatchCockpit';
import { analyzePlanNetworkRequirements } from '@/components/execution/plan-execute/networkPoolRequirements';
import { PlanSelectPhase } from '@/components/execution/plan-execute/PlanSelectPhase';
import { SelectedDevicesRail } from '@/components/execution/plan-execute/SelectedDevicesRail';
import {
  useInitialPlanExecuteDraft,
  usePlanExecuteDraftWriter,
} from '@/components/execution/plan-execute/usePlanExecuteDraft';
import {
  extractDispatchDeviceIds,
  findDuplicateMatch,
  pickRunsNeedingDeviceFetch,
  type DuplicateMatch,
} from '@/components/execution/plan-execute/planExecuteDuplicate';
import {
  buildDeviceSelectionCsv,
  downloadTextFile,
  formatSerialsClipboard,
} from '@/components/execution/plan-execute/planExecuteExport';
import {
  UNMAPPED_PROJECT_FILTER,
  buildActiveFilterChips,
  clearActiveFilterChip,
  hasFilterQueryParams,
  parsePlanExecuteFilterParams,
  parseViewParam,
  writeFilterParamsToSearch,
  type ActiveFilterChipId,
} from '@/components/execution/plan-execute/planExecuteFilters';
import {
  GENERIC_PROJECT_FILTER,
  summarizeSelectionProjectAttribution,
} from '@/components/execution/plan-execute/planExecutePlanOptions';
import {
  shouldHandleEnterPrimary,
  shouldHandleEscapePhaseBack,
  shouldHandleSelectAllShortcut,
  hasOpenOverlay,
} from '@/components/execution/plan-execute/planExecuteKeyboard';
import {
  addPreset,
  applyPresetIntersection,
  deletePreset,
  loadPresets,
  type PlanExecutePreset,
} from '@/components/execution/plan-execute/planExecutePresets';
import { sortDevicesStable } from '@/components/execution/plan-execute/planExecuteSelection';
import {
  sortDevicesByColumn,
  parseTableSortParam,
  formatTableSortParam,
  type DeviceTableSort,
} from '@/components/execution/plan-execute/planExecuteTableSort';
import { estimatePlanWallClock } from '@/components/execution/plan-execute/planExecuteWallClock';
import { isSchedulable } from '@/components/execution/plan-execute/tileStatus';
import {
  phaseIndex,
  type DeviceViewMode,
  type ExecutePhase,
  type PlanExecuteDraftV2,
} from '@/components/execution/plan-execute/types';
import { hostLabel } from '@/utils/hostDisplay';
import { formatAtomicProtectionLost } from './atomicProtectionLost';

type DeviceSummary = ReadinessDevice;

export default function PlanExecutePage() {
  const navigate = useNavigate();
  const toast = useToast();
  const [searchParams, setSearchParams] = useSearchParams();
  // 草稿（sessionStorage）只在挂载时读取一次；恢复消费在下方单入口 effect 完成
  const initialDraft = useInitialPlanExecuteDraft();
  const lastClickedDeviceIdRef = useRef<number | null>(null);
  const pendingLocateIdRef = useRef<number | null>(null);
  const highlightClearTimerRef = useRef<number | null>(null);
  const workspaceRef = useRef<HTMLDivElement | null>(null);
  const primaryActionRef = useRef<() => void>(() => {});
  const selectAllFilteredRef = useRef<() => void>(() => {});
  const primaryDisabledRef = useRef(false);

  const rawPlanParam = searchParams.get('plan');
  const parsedUrlPlanId = rawPlanParam ? Number(rawPlanParam) : Number.NaN;
  const urlPlanId = Number.isInteger(parsedUrlPlanId) && parsedUrlPlanId > 0 ? parsedUrlPlanId : null;
  const urlSpecialtyParam = (searchParams.get('specialty') || '').trim() || null;
  const urlProjectParam = (searchParams.get('project') || '').trim() || null;
  // 复跑/设备页批量预填（?devices=1,2,3）：只消费一次（lazy initializer 等价于旧 ref 模式）
  const [prefillDevices, setPrefillDevices] = useState<string | null>(
    () => searchParams.get('devices'),
  );
  // B19 W2-U4 (R1)：无 ?plan= 入口传入的关机 VBUS 候选设备暂存，选中 VBUS 方案时自动承接；
  // 选中普通方案并进入选机时按不可用清理，不放宽普通方案离线准入。
  const [pendingVbusPrefillIds, setPendingVbusPrefillIds] = useState<number[]>([]);
  const hasUrlDevices = prefillDevices != null;
  const hasUrlContext =
    urlPlanId != null || urlSpecialtyParam != null || urlProjectParam != null || hasUrlDevices;

  const [selectedPlanId, setSelectedPlanId] = useState<number | null>(
    // 规则：URL 显式带 ?plan= 时以 URL 为准；若带入 ?project=/?specialty=/?devices= 上下文则不回填陈旧草稿 Plan
    urlPlanId ?? (hasUrlContext ? null : initialDraft?.planId ?? null),
  );
  const [selectedDeviceIds, setSelectedDeviceIds] = useState<Set<number>>(new Set());
  const [phase, setPhase] = useState<ExecutePhase>('plan');
  const [nodeSearch, setNodeSearch] = useState('');
  const [planSearch, setPlanSearch] = useState('');
  const [planSpecialtyFilter, setPlanSpecialtyFilter] = useState<string>(
    () => urlSpecialtyParam ?? 'all',
  );
  const [planProjectFilter, setPlanProjectFilter] = useState<string>(() =>
    urlProjectParam && urlProjectParam !== UNMAPPED_PROJECT_FILTER ? urlProjectParam : 'all',
  );

  // 恢复优先级：URL 筛选参数 >（?devices= 时默认空筛选）> 草稿
  const hasUrlFilters = hasFilterQueryParams(searchParams);
  const urlFilterState = parsePlanExecuteFilterParams(searchParams);
  const [view, setView] = useState<DeviceViewMode>(() => (
    searchParams.has('view')
      ? parseViewParam(searchParams.get('view'))
      : (hasUrlDevices ? 'matrix' : initialDraft?.view ?? 'matrix')
  ));
  const [readyOnly, setReadyOnly] = useState(() => (
    hasUrlFilters ? urlFilterState.readyOnly : (hasUrlDevices ? false : Boolean(initialDraft?.readyOnly))
  ));
  const [deviceFilter, setDeviceFilter] = useState(() => (
    hasUrlFilters ? urlFilterState.q : (hasUrlDevices ? '' : initialDraft?.deviceFilter ?? '')
  ));
  const [deviceProjectFilter, setDeviceProjectFilter] = useState(() => (
    urlProjectParam && urlProjectParam !== GENERIC_PROJECT_FILTER
      ? urlProjectParam
      : hasUrlFilters
        ? urlFilterState.project ?? 'all'
        : hasUrlDevices
          ? 'all'
          : initialDraft?.deviceProjectFilter ?? 'all'
  ));
  const [deviceVersionFilter, setDeviceVersionFilter] = useState(() => (
    hasUrlFilters ? urlFilterState.version : (hasUrlDevices ? 'all' : initialDraft?.deviceVersionFilter ?? 'all')
  ));
  const [deviceHostFilter, setDeviceHostFilter] = useState(() => (
    hasUrlFilters ? urlFilterState.host : (hasUrlDevices ? 'all' : initialDraft?.deviceHostFilter ?? 'all')
  ));
  const [deviceModelFilter, setDeviceModelFilter] = useState(() => (
    hasUrlFilters ? urlFilterState.model : (hasUrlDevices ? 'all' : initialDraft?.deviceModelFilter ?? 'all')
  ));
  const [deviceProductFilter, setDeviceProductFilter] = useState(() => (
    hasUrlFilters ? urlFilterState.product ?? 'all' : (hasUrlDevices ? 'all' : initialDraft?.deviceProductFilter ?? 'all')
  ));
  const [deviceTagFilter, setDeviceTagFilter] = useState<string[]>(() => (
    hasUrlFilters ? urlFilterState.tags : (hasUrlDevices ? [] : initialDraft?.deviceTagFilter ?? [])
  ));
  const [highlightId, setHighlightId] = useState<number | null>(null);
  const [presets, setPresets] = useState<PlanExecutePreset[]>(() => loadPresets());
  const [tableSort, setTableSort] = useState<DeviceTableSort | null>(() => {
    const fromUrl = parseTableSortParam(searchParams.get('sort'));
    if (fromUrl) return fromUrl;
    return parseTableSortParam(initialDraft?.tableSort ?? null);
  });

  const handlePlanProjectFilterChange = (next: string) => {
    setPlanProjectFilter(next);
    if (next === 'all' || next === GENERIC_PROJECT_FILTER) {
      setDeviceProjectFilter('all');
    } else {
      setDeviceProjectFilter(next);
    }
  };

  const handleDeviceProjectFilterChange = (next: string) => {
    setDeviceProjectFilter(next);
    if (next === 'all') {
      if (planProjectFilter !== GENERIC_PROJECT_FILTER) {
        setPlanProjectFilter('all');
      }
    } else if (next !== UNMAPPED_PROJECT_FILTER) {
      setPlanProjectFilter(next);
    }
  };

  const draftSnapshot = useMemo<PlanExecuteDraftV2>(() => ({
    planId: selectedPlanId,
    deviceIds: Array.from(selectedDeviceIds),
    phase,
    view,
    deviceFilter,
    deviceVersionFilter,
    deviceHostFilter,
    deviceModelFilter,
    deviceProductFilter,
    deviceProjectFilter,
    deviceTagFilter,
    readyOnly,
    tableSort: formatTableSortParam(tableSort),
  }), [
    selectedPlanId,
    selectedDeviceIds,
    phase,
    view,
    deviceFilter,
    deviceVersionFilter,
    deviceHostFilter,
    deviceModelFilter,
    deviceProductFilter,
    deviceProjectFilter,
    deviceTagFilter,
    readyOnly,
    tableSort,
  ]);
  const { draftConsumedRef, clearDraft } = usePlanExecuteDraftWriter({ draft: draftSnapshot });

  const [preview, setPreview] = useState<PlanRunPreview | null>(null);
  const [confirmationStale, setConfirmationStale] = useState(false);
  const [showClearConfirm, setShowClearConfirm] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [previewing, setPreviewing] = useState(false);
  const [runNote, setRunNote] = useState('');
  // 执行时的 WiFi 选择：null = 不连接（默认）。只带 pool_id，凭据留在资源池。
  const [wifiPoolId, setWifiPoolId] = useState<number | null>(null);
  const [retryingDispatch, setRetryingDispatch] = useState(false);
  const [dispatchFailure, setDispatchFailure] = useState<{
    planRunId: number;
    message: string;
    retryable: boolean;
  } | null>(null);

  const {
    page: devicePage,
    pageSize: devicePageSize,
    skip: deviceSkip,
    totalPages: deviceTotalPages,
    setTotal: setDeviceTotal,
    goToPage: goToDevicePage,
    nextPage: nextDevicePage,
    prevPage: prevDevicePage,
    changePageSize: changeDevicePageSize,
    canPreviousPage: canPrevDevicePage,
    canNextPage: canNextDevicePage,
  } = usePagination({ initialPageSize: 50 });

  const {
    data: plans,
    isLoading: plansLoading,
    isError: plansError,
    error: plansQueryError,
    refetch: refetchPlans,
  } = useQuery({
    queryKey: planKeys.list(500),
    // #3147：计划选择器要完整集合（此前请求 500，而加了 le=200 后会直接 422）
    queryFn: () => fetchAllPlans(),
  });

  // W2-U4：专项与项目字典（非阻塞辅助筛选数据源）
  const { data: specialties = [] } = useQuery({
    queryKey: ['specialties'],
    queryFn: () => api.plans.listSpecialties(),
    staleTime: 300_000,
  });
  const { data: activeProjects = [] } = useQuery({
    queryKey: projectKeys.active(),
    queryFn: () => api.projects.listActive(),
    staleTime: 60_000,
  });

  const { data: hostsList, isError: hostsError, refetch: refetchHosts } = useQuery({
    // #2053：就绪度里的 `retired_at` 门禁必须**拿得到**退役主机——默认的
    // fetchAllHosts(false) 会被后端过滤，hostMap 里查不到该设备，
    // 退役分支与「节点离线」分支都命中不了（门恒空转）。用 ADR-0038 已有的
    // retiredList 键（含退役）与主机页共享前缀失效。
    queryKey: hostKeys.retiredList(),
    queryFn: () => fetchAllHosts(true),  // #3152：翻页拉全（含退役，见上行注释）
    // #2599：host 维度曾只在挂载时取一次——页面挂载后新注册/变更的主机在长驻的
    // 选机工作台上看不到（标签退化成内部 slug、在线判定 fail-open、容量核算整体
    // 忽略）。与同页 devices / activeJobs 同频（20s），也与设备页既有做法一致。
    refetchInterval: 20_000,
  });

  const selectedPlan = plans?.find(p => p.id === selectedPlanId);
  const selectedPlanSpecialtyLabel = useMemo(() => {
    const key = selectedPlan?.specialty_key;
    if (!key) return null;
    const matched = specialties.find((s) => s.key.toLowerCase() === key.toLowerCase());
    return matched?.display_name ?? key;
  }, [selectedPlan?.specialty_key, specialties]);
  const executableStepCount =
    selectedPlan?.steps?.filter((step) => step.enabled !== false).length ?? 0;
  const networkRequirements = useMemo(
    () => analyzePlanNetworkRequirements(selectedPlan?.steps),
    [selectedPlan?.steps],
  );

  const skipPoolQueryForUsbNet = networkRequirements.requiredType === 'usb_net';
  const { data: wifiPoolList, isError: wifiPoolsError, refetch: refetchWifiPools } = useQuery({
    queryKey: [
      'resource-pools',
      'available',
      networkRequirements.requiredType ?? 'all',
      networkRequirements.requiredEgress ?? 'all',
    ],
    // #955 / ADR-0066 D3.5 & D7.3: available 端点白名单剥密，按当前 Plan 启用步骤交集过滤；
    // usb_net 脱离建池（#4212 B13-S1/S3），仅 requiredType=usb_net 时无需查询池列表。
    queryFn: () =>
      api.resourcePools.available({
        requiredType: networkRequirements.requiredType,
        requiredEgress: networkRequirements.requiredEgress,
      }),
    enabled: !networkRequirements.conflictReason && !skipPoolQueryForUsbNet,
  });
  const wifiPools = useMemo(
    () =>
      networkRequirements.conflictReason || skipPoolQueryForUsbNet
        ? []
        : (wifiPoolList ?? []).filter(
            (pool) => pool.is_active && pool.resource_type === 'wifi',
          ),
    [networkRequirements.conflictReason, skipPoolQueryForUsbNet, wifiPoolList],
  );
  const effectiveWifiPoolId = skipPoolQueryForUsbNet ? null : wifiPoolId;

  // B1b：一次拉取全平台占用（独立 /jobs 路由，避免 hosts/{id} N+1）
  const {
    data: activeJobsByDevice,
    isError: activeJobsError,
    refetch: refetchActiveJobs,
  } = useQuery({
    queryKey: jobKeys.activeByDevice(),
    queryFn: () => api.jobs.activeByDevice(),
    refetchInterval: 20_000,
  });
  const occupancyByDeviceId = useMemo(() => {
    const map = new Map<number, HostActiveJob>();
    for (const job of activeJobsByDevice ?? []) {
      map.set(job.device_id, job);
    }
    return map;
  }, [activeJobsByDevice]);

  const {
    data: devicesResp,
    isLoading: devLoading,
    isError: devicesError,
    error: devicesQueryError,
    refetch: refetchDevices,
  } = useQuery({
    queryKey: deviceKeys.all(),
    queryFn: () => fetchAllDevices(),
    refetchInterval: 20_000,
  });

  const {
    data: savedProjection,
    isError: projectionError,
    refetch: refetchProjection,
  } = useQuery({
    queryKey: planKeys.parameterProjection(selectedPlanId ?? 0),
    queryFn: () => api.plans.parameterProjection(selectedPlanId!),
    enabled: selectedPlanId != null,
    staleTime: 15_000,
  });

  const {
    data: recentPlanRuns = [],
    isLoading: recentPlanRunsLoading,
    isError: recentRunsError,
    refetch: refetchRecentRuns,
  } = useQuery({
    queryKey: [...planRunKeys.list(), { planId: selectedPlanId, limit: 10 }],
    queryFn: () => api.planRuns.list(0, 10, selectedPlanId!),
    enabled: selectedPlanId != null,
    staleTime: 30_000,
  });

  const { data: recentExecutedRuns = [] } = useQuery({
    queryKey: [...planRunKeys.list(), { recentForSelect: true, limit: 30 }],
    queryFn: () => api.planRuns.list(0, 30),
    staleTime: 60_000,
  });

  const selectedDeviceIdsKey = useMemo(
    () => Array.from(selectedDeviceIds).sort((a, b) => a - b).join(','),
    [selectedDeviceIds],
  );

  // React 官方"adjust state when prop changes"模式：previewResetKey 为稳定字符串比较。
  const previewResetKey = `${selectedPlanId}|${selectedDeviceIdsKey}|${wifiPoolId ?? ''}`;
  const [prevPreviewResetKey, setPrevPreviewResetKey] = useState(previewResetKey);
  // #819：预览请求代次——重置（改 Plan/改选）与重新发起预览都会使在途响应作废。
  const previewGenerationRef = useRef(0);
  if (prevPreviewResetKey !== previewResetKey) {
    setPrevPreviewResetKey(previewResetKey);
    setPreview(null);
  }
  useLayoutEffect(() => {
    previewGenerationRef.current += 1;
  }, [previewResetKey]);

  // #3495：失败不得读成「没有重复」——isError 单独交给驾驶舱提示（不阻断发起）。
  const {
    data: duplicateMatch = null,
    isError: duplicateCheckError,
    refetch: refetchDuplicateCheck,
  } = useQuery({
    queryKey: [
      'plan-execute-duplicate',
      selectedPlanId,
      selectedDeviceIdsKey,
      recentPlanRuns.map((run) => run.id).join(','),
    ],
    queryFn: async (): Promise<DuplicateMatch | null> => {
      const nowMs = Date.now();
      const needIds = pickRunsNeedingDeviceFetch(recentPlanRuns, nowMs);
      const details = needIds.length > 0
        // #2623：此处只读 run_context.dispatch_device_ids——不拉内嵌 jobs
        ? await Promise.all(needIds.map((id) => api.planRuns.get(id, { includeJobs: false })))
        : [];
      const byId = new Map(details.map((detail) => [detail.id, detail]));
      const candidates = recentPlanRuns.map((run) => {
        const enriched = byId.get(run.id) ?? run;
        return { run: enriched, deviceIds: extractDispatchDeviceIds(enriched) };
      });
      return findDuplicateMatch(selectedDeviceIds, candidates, nowMs);
    },
    enabled: selectedPlanId != null && selectedDeviceIds.size > 0 && recentPlanRuns.length > 0,
    staleTime: 15_000,
  });

  // ADR-0063 D7 第 6 条：选中 vbus 刷机计划时，OFFLINE 且槽位报告关机态的设备可以勾选。
  const vbusFlashPlan = Boolean(selectedPlan?.is_vbus_flash);
  const allDevices = useMemo(
    () => markVbusSelectable(devicesResp ?? [], vbusFlashPlan),
    [devicesResp, vbusFlashPlan],
  );

  const schedulableDeviceIds = useMemo(
    () => new Set(allDevices.filter(isSchedulable).map((d: DeviceSummary) => d.id)),
    [allDevices],
  );

  const selectedSchedulableDeviceIds = useMemo(
    () => Array.from(selectedDeviceIds).filter(id => schedulableDeviceIds.has(id)),
    [selectedDeviceIds, schedulableDeviceIds],
  );

  const selectedDevices = useMemo(
    () => allDevices.filter((device: DeviceSummary) => selectedDeviceIds.has(device.id)),
    [allDevices, selectedDeviceIds],
  );
  const selectionAttribution = useMemo(
    () => summarizeSelectionProjectAttribution(selectedDevices, selectedPlan?.project_key),
    [selectedDevices, selectedPlan?.project_key],
  );
  const projectOptions = useMemo(() => {
    const keys = new Set<string>();
    for (const p of activeProjects) {
      if (p.project_key) keys.add(p.project_key);
    }
    for (const p of plans ?? []) {
      if (p.project_key) keys.add(p.project_key);
    }
    for (const d of allDevices) {
      if (d.project_key) keys.add(d.project_key);
    }
    return Array.from(keys).sort();
  }, [activeProjects, plans, allDevices]);
  const hostMap = useMemo(() => new Map((hostsList ?? []).map(host => [String(host.id), host])), [hostsList]);

  const devicesInHostScope = useMemo(
    () => allDevices.filter((device: DeviceSummary) =>
      deviceHostFilter === 'all' || String(device.host_id ?? 'unassigned') === deviceHostFilter),
    [allDevices, deviceHostFilter],
  );
  const hostOptions = useMemo(() => Array.from(new Map(allDevices.map((device: DeviceSummary) => {
    const id = String(device.host_id ?? 'unassigned');
    const host = hostMap.get(id);
    return [id, hostLabel(host, id)];
  })).entries()), [allDevices, hostMap]);
  const devicesByHostId = useMemo(() => {
    const grouped = new Map<string, DeviceSummary[]>();
    for (const device of allDevices) {
      const id = String(device.host_id ?? 'unassigned');
      const bucket = grouped.get(id);
      if (bucket) bucket.push(device);
      else grouped.set(id, [device]);
    }
    return grouped;
  }, [allDevices]);
  const nodeSummaries = useMemo(() => hostOptions.map(([id, label]) => {
    const devices = devicesByHostId.get(id) ?? [];
    let selected = 0;
    let available = 0;
    for (const device of devices) {
      if (selectedDeviceIds.has(device.id)) selected += 1;
      if (isSchedulable(device)) available += 1;
    }
    const host = hostMap.get(id);
    return {
      id,
      label,
      total: devices.length,
      selected,
      available,
      // #2599：未知 ≠ 在线。host 记录缺失（缓存过旧/已删）时给 null，由展示层
      // 走中性态；此前 `!host` 直接当真，等于让「不知道」冒充「在线健康」。
      online: host ? host.status === 'ONLINE' : null,
      busy: host?.capacity?.active_jobs ?? 0,
      healthStatus: host?.health?.status ?? null,
      healthReasons: host?.health?.reasons ?? [],
    };
  }).sort(compareNodeEntries), [devicesByHostId, hostMap, hostOptions, selectedDeviceIds]);
  const visibleNodeSummaries = useMemo(() => {
    const keyword = nodeSearch.trim().toLowerCase();
    if (!keyword) return nodeSummaries;
    return nodeSummaries.filter(node => node.label.toLowerCase().includes(keyword) || node.id.toLowerCase().includes(keyword));
  }, [nodeSearch, nodeSummaries]);
  const deviceReadinessByDeviceId = useMemo(() => {
    const rows = buildDeviceReadinessRows(allDevices, hostsList ?? []);
    return new Map(rows.map((row) => [row.device.id, row]));
  }, [allDevices, hostsList]);
  const devicesInOptionScope = useMemo(
    () =>
      devicesInHostScope.filter(
        (device: DeviceSummary) =>
          !readyOnly || (isSchedulable(device) && Boolean(deviceReadinessByDeviceId.get(device.id)?.ready)),
      ),
    [devicesInHostScope, readyOnly, deviceReadinessByDeviceId],
  );
  const versionOptions = useMemo(
    () => Array.from(new Set(devicesInOptionScope.map((device: DeviceSummary) => device.build_display_id).filter(Boolean) as string[])).sort(),
    [devicesInOptionScope],
  );
  const modelOptions = useMemo(
    () => Array.from(new Set(devicesInOptionScope.map((device: DeviceSummary) => device.model).filter(Boolean) as string[])).sort(),
    [devicesInOptionScope],
  );
  const productOptions = useMemo(
    () => Array.from(new Set(devicesInOptionScope.map((device) => device.product).filter((value): value is string => Boolean(value)))).sort(),
    [devicesInOptionScope],
  );
  // 标签选项与版本/型号一致，随节点与就绪范围收窄
  const tagOptions = useMemo(
    () => Array.from(new Set(devicesInOptionScope.flatMap((device: DeviceSummary) => device.tags ?? []))).sort(),
    [devicesInOptionScope],
  );
  const readinessResult = useMemo(
    () => summarizeDeviceReadiness(selectedDevices, deviceReadinessByDeviceId),
    [selectedDevices, deviceReadinessByDeviceId],
  );
  // 所选节点当前活跃任务合计（heartbeat capacity，信息参考，不阻塞发起）
  const selectedHostActiveJobs = useMemo(() => {
    const hostIds = new Set(selectedDevices.map((device: DeviceSummary) => String(device.host_id ?? 'unassigned')));
    let total = 0;
    hostIds.forEach(id => { total += hostMap.get(id)?.capacity?.active_jobs ?? 0; });
    return total;
  }, [hostMap, selectedDevices]);
  // 容量超限：本次选中数 > effective_slots（剩余可派发）；槽位缺失不告警
  const capacityOverflowWarnings = useMemo(
    () => evaluateCapacityOverflow(selectedDevices, hostsList ?? []),
    [hostsList, selectedDevices],
  );
  // #2599：主机记录缺失的节点——`evaluateCapacityOverflow` 对它们静默跳过（既有取舍：
  // 心跳未到时不误报），这里把「跳过」变成可见的一行，不再伪装成「容量充足」。
  const unknownHostCount = useMemo(
    () => nodeSummaries.filter(node => node.online === null).length,
    [nodeSummaries],
  );
  const capacityPlanRows = useMemo(
    () => buildCapacityPlan(selectedDevices, hostsList ?? []),
    [hostsList, selectedDevices],
  );
  const wallClockEstimate = useMemo(
    () => estimatePlanWallClock(recentPlanRuns),
    [recentPlanRuns],
  );

  const filterKeyword = deviceFilter.trim().toLowerCase();
  const baseFilteredDevices = useMemo(
    () =>
      allDevices
        .filter(
          (d) =>
            !filterKeyword
            || d.serial.toLowerCase().includes(filterKeyword)
            || (d.model ?? '').toLowerCase().includes(filterKeyword)
            || deviceProductText(d.model, d.product).toLowerCase().includes(filterKeyword),
        )
        .filter(
          (d: DeviceSummary) =>
            (deviceProjectFilter === 'all'
              || (deviceProjectFilter === UNMAPPED_PROJECT_FILTER
                ? !d.project_key
                : d.project_key === deviceProjectFilter))
            && (deviceVersionFilter === 'all' || d.build_display_id === deviceVersionFilter)
            && (deviceHostFilter === 'all' || String(d.host_id ?? 'unassigned') === deviceHostFilter)
            && (deviceModelFilter === 'all' || d.model === deviceModelFilter)
            && (deviceProductFilter === 'all' || d.product === deviceProductFilter)
            && (deviceTagFilter.length === 0 || (d.tags ?? []).some((tag) => deviceTagFilter.includes(tag))),
        ),
    [
      allDevices,
      filterKeyword,
      deviceProjectFilter,
      deviceVersionFilter,
      deviceHostFilter,
      deviceModelFilter,
      deviceProductFilter,
      deviceTagFilter,
    ],
  );
  const poolReadinessByDeviceId = deviceReadinessByDeviceId;
  const filteredDevices = useMemo(() => {
    const list = readyOnly
      ? baseFilteredDevices.filter((d) => isSchedulable(d) && Boolean(poolReadinessByDeviceId.get(d.id)?.ready))
      : baseFilteredDevices;
    if (view === 'table' && tableSort) {
      return sortDevicesByColumn(list, tableSort, hostMap);
    }
    return sortDevicesStable(list, hostMap);
  }, [baseFilteredDevices, readyOnly, poolReadinessByDeviceId, hostMap, view, tableSort]);
  const filteredAvailableIds = filteredDevices.filter(isSchedulable).map((device: DeviceSummary) => device.id);
  const readyFilteredIds = filteredDevices
    .filter((d) => isSchedulable(d) && Boolean(poolReadinessByDeviceId.get(d.id)?.ready))
    .map((d) => d.id);
  const allFilteredSelected = filteredAvailableIds.length > 0 && filteredAvailableIds.every(id => selectedDeviceIds.has(id));
  const versionChipOptions = versionOptions.slice(0, 6);
  const modelChipOptions = modelOptions.slice(0, 6);
  const selectedVersionCount = new Set(
    selectedDevices.map((device) => device.build_display_id).filter(Boolean),
  ).size;
  const versionConsistent = selectedDevices.length === 0 || selectedVersionCount <= 1;
  const pagedDevices = useMemo(
    () => filteredDevices.slice(deviceSkip, deviceSkip + devicePageSize),
    [filteredDevices, deviceSkip, devicePageSize],
  );
  const pageReadinessByDeviceId = deviceReadinessByDeviceId;

  useEffect(() => {
    setDeviceTotal(filteredDevices.length);
    const maxPage = Math.max(1, Math.ceil(filteredDevices.length / devicePageSize));
    if (devicePage > maxPage) {
      goToDevicePage(maxPage);
    }
  }, [filteredDevices.length, devicePageSize, devicePage, goToDevicePage, setDeviceTotal]);

  // React 官方"adjust state when prop changes"模式：devicePageResetKey 为稳定字符串
  // 比较（7 个筛选条件序列化），筛选变化时受控回到第 1 页；无引用比较问题。
  const devicePageResetKey = JSON.stringify([deviceFilter, deviceProjectFilter, deviceVersionFilter, deviceHostFilter, deviceModelFilter, deviceProductFilter, deviceTagFilter, readyOnly]);
  const [prevDevicePageResetKey, setPrevDevicePageResetKey] = useState(devicePageResetKey);
  if (prevDevicePageResetKey !== devicePageResetKey) {
    setPrevDevicePageResetKey(devicePageResetKey);
    goToDevicePage(1);
  }

  useEffect(() => { lastClickedDeviceIdRef.current = null; }, [deviceFilter, deviceProjectFilter, deviceVersionFilter, deviceHostFilter, deviceModelFilter, deviceProductFilter, deviceTagFilter, readyOnly]);

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect -- 设备集剪枝 + 用户提示，需在 effect 中做
    setSelectedDeviceIds(prev => {
      const removedIds = Array.from(prev).filter(id => !schedulableDeviceIds.has(id));
      if (removedIds.length === 0) return prev;
      const next = new Set(Array.from(prev).filter(id => schedulableDeviceIds.has(id)));
      const serials = removedIds.map(id => allDevices.find(d => d.id === id)?.serial ?? `#${id}`);
      const shown = serials.slice(0, 5).join('、');
      toast.info(
        `${removedIds.length} 台样机状态已变化，已从本次执行中移除：${shown}${serials.length > 5 ? ' 等' : ''}`,
      );
      return next;
    });
  }, [schedulableDeviceIds, allDevices, toast]);

  // 选择恢复单入口（设备与 Plan 首次加载完成后执行一次）：
  // 1. URL 含 devices（复跑）→ 走预填，忽略草稿，与草稿恢复互斥
  // 2. URL 仅含 plan → URL Plan 为准（state 初始化已处理），设备集仍从草稿恢复
  // 3. 无 URL 参数 → 整体读草稿
  useEffect(() => {
    if (devLoading || plansLoading) return;

    const restoreIds = (wantedIds: number[], lostLabel: (count: number, shown: string, more: boolean) => string) => {
      const byId = new Map(allDevices.map((device: DeviceSummary) => [device.id, device]));
      const restored: number[] = [];
      const lost: string[] = [];
      for (const id of wantedIds) {
        const device = byId.get(id);
        if (device && isSchedulable(device)) restored.push(id);
        else lost.push(device?.serial ?? `#${id}`);
      }
      if (lost.length > 0) {
        const shown = lost.slice(0, 5).join('、');
        toast.info(lostLabel(lost.length, shown, lost.length > 5));
      }
      return restored;
    };

    // 复跑预填（?devices=1,2,3）：URL 优先
    const raw = prefillDevices;
    if (raw != null) {
      // eslint-disable-next-line react-hooks/set-state-in-effect -- 复跑预填只消费一次，消费后置 null
      setPrefillDevices(null);
      draftConsumedRef.current = true;
      const wantedIds = [...new Set(
        raw.split(',').map(Number).filter(n => Number.isInteger(n) && n > 0),
      )];
      if (wantedIds.length === 0) return;

      const byId = new Map(allDevices.map((device: DeviceSummary) => [device.id, device]));
      // B19 W2-U4 (R1)：若入口未带 ?plan=，暂留合法关机 VBUS 候选至用户选完方案再裁决
      const vbusEligibleIds = !selectedPlan
        ? new Set(
            markVbusSelectable(devicesResp ?? [], true)
              .filter(isSchedulable)
              .map((d) => d.id),
          )
        : new Set<number>();

      const restored: number[] = [];
      const deferredVbus: number[] = [];
      const lost: string[] = [];
      for (const id of wantedIds) {
        const device = byId.get(id);
        if (device && isSchedulable(device)) {
          restored.push(id);
        } else if (!selectedPlan && device && vbusEligibleIds.has(id)) {
          deferredVbus.push(id);
        } else {
          lost.push(device?.serial ?? `#${id}`);
        }
      }

      if (lost.length > 0) {
        const shown = lost.slice(0, 5).join('、');
        toast.info(
          `上次执行的样机中 ${lost.length} 台本次不可用：${shown}${lost.length > 5 ? ' 等' : ''}`,
        );
      }
      if (deferredVbus.length > 0) {
        setPendingVbusPrefillIds(deferredVbus);
      }
      if (restored.length === 0) return;
      setSelectedDeviceIds(new Set(restored));
      if (selectedPlan && executableStepCount > 0) setPhase('select');
      return;
    }

    // 草稿恢复（带入 ?project=/?specialty= 上下文且无 ?plan= 时跳过陈旧草稿恢复）
    if (draftConsumedRef.current) return;
    draftConsumedRef.current = true;
    if (urlPlanId == null && (urlProjectParam != null || urlSpecialtyParam != null)) return;
    const draft = initialDraft;
    if (!draft) return;
    const restored = restoreIds(
      draft.deviceIds,
      (count, shown, more) => `草稿中 ${count} 台样机当前不可用，已移除：${shown}${more ? ' 等' : ''}`,
    );
    if (draft.view && !searchParams.has('view')) setView(draft.view);
    if (!hasFilterQueryParams(searchParams) && draft.readyOnly) setReadyOnly(Boolean(draft.readyOnly));
    if (!searchParams.has('sort') && draft.tableSort) {
      const restoredSort = parseTableSortParam(draft.tableSort);
      if (restoredSort) setTableSort(restoredSort);
    }
    if (restored.length > 0) {
      setSelectedDeviceIds(new Set(restored));
      if (selectedPlan && executableStepCount > 0 && draft.phase !== 'plan') setPhase(draft.phase);
    } else if (draft.phase === 'select' && selectedPlan && executableStepCount > 0) {
      setPhase('select');
    }
    // prefillDevices 有意不进依赖：仅在首次加载完成后消费一次（消费后置 null），
    // 否则置 null 会二次触发本 effect 并重走草稿恢复。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [devLoading, plansLoading, allDevices, selectedPlan, executableStepCount, toast, initialDraft, draftConsumedRef, searchParams]);

  // B19 W2-U4 (R1)：延迟承接无 ?plan= 入口带入的合法 VBUS 关机候选设备
  useEffect(() => {
    if (pendingVbusPrefillIds.length === 0 || devLoading || plansLoading) return;
    if (selectedPlan && vbusFlashPlan) {
      const byId = new Map(allDevices.map((device: DeviceSummary) => [device.id, device]));
      const accepted: number[] = [];
      const lost: string[] = [];
      for (const id of pendingVbusPrefillIds) {
        const device = byId.get(id);
        if (device && isSchedulable(device)) accepted.push(id);
        else lost.push(device?.serial ?? `#${id}`);
      }
      // eslint-disable-next-line react-hooks/set-state-in-effect -- 一次性承接 VBUS 延迟预填，消费后清空
      setPendingVbusPrefillIds([]);
      if (accepted.length > 0) {
        setSelectedDeviceIds((prev) => {
          const next = new Set(prev);
          for (const id of accepted) next.add(id);
          return next;
        });
      }
      if (lost.length > 0) {
        const shown = lost.slice(0, 5).join('、');
        toast.info(
          `上次执行的样机中 ${lost.length} 台本次不可用：${shown}${lost.length > 5 ? ' 等' : ''}`,
        );
      }
      return;
    }
    if (phase !== 'plan') {
      // 普通方案离开选方案步骤后，关机设备按不可用处理并清空暂存（严禁放宽普通方案离线准入）
      const byId = new Map(allDevices.map((device: DeviceSummary) => [device.id, device]));
      const lost = pendingVbusPrefillIds.map((id) => byId.get(id)?.serial ?? `#${id}`);
      setPendingVbusPrefillIds([]);
      if (lost.length > 0) {
        const shown = lost.slice(0, 5).join('、');
        toast.info(
          `上次执行的样机中 ${lost.length} 台为关机状态，非 VBUS 方案不可用：${shown}${lost.length > 5 ? ' 等' : ''}`,
        );
      }
    }
  }, [pendingVbusPrefillIds, devLoading, plansLoading, selectedPlan, vbusFlashPlan, phase, allDevices, toast]);

  // 筛选 / 视图 / 上下文写入 URL（replace，保留 plan/devices）；与草稿并行
  useEffect(() => {
    setSearchParams((prev) => {
      const urlProject =
        deviceProjectFilter && deviceProjectFilter !== 'all'
          ? deviceProjectFilter
          : planProjectFilter === GENERIC_PROJECT_FILTER
            ? GENERIC_PROJECT_FILTER
            : 'all';
      const next = writeFilterParamsToSearch(prev, {
        q: deviceFilter,
        project: urlProject,
        version: deviceVersionFilter,
        model: deviceModelFilter,
        product: deviceProductFilter,
        host: deviceHostFilter,
        tags: deviceTagFilter,
        readyOnly,
        view,
      });
      if (planSpecialtyFilter && planSpecialtyFilter !== 'all') {
        next.set('specialty', planSpecialtyFilter);
      } else {
        next.delete('specialty');
      }
      const sortParam = formatTableSortParam(tableSort);
      if (sortParam) next.set('sort', sortParam);
      else next.delete('sort');
      return next.toString() === prev.toString() ? prev : next;
    }, { replace: true });
  }, [deviceFilter, deviceProjectFilter, planProjectFilter, deviceVersionFilter, deviceHostFilter, deviceModelFilter, deviceProductFilter, deviceTagFilter, readyOnly, view, tableSort, planSpecialtyFilter, setSearchParams]);

  // 步骤 ≥2 时若已无选中样机，退回样机选择
  useEffect(() => {
    if (phase === 'dispatch' && selectedDevices.length === 0) {
      // eslint-disable-next-line react-hooks/set-state-in-effect -- 状态联动 + 用户提示，需在 effect 中做
      setPhase('select');
      toast.info('已无选中样机，已返回样机选择');
    }
  }, [phase, selectedDevices.length, toast]);

  const toggleDevice = (device: DeviceSummary) => {
    if (!isSchedulable(device)) return;
    setSelectedDeviceIds(prev => {
      const next = new Set(prev);
      if (next.has(device.id)) next.delete(device.id);
      else next.add(device.id);
      return next;
    });
  };

  const toggleAll = () => {
    const available = filteredDevices.filter(isSchedulable).map(d => d.id);
    const allSelected = available.length > 0 && available.every(id => selectedDeviceIds.has(id));
    if (allSelected) {
      setSelectedDeviceIds(prev => {
        const next = new Set(prev);
        available.forEach(id => next.delete(id));
        return next;
      });
    } else {
      setSelectedDeviceIds(prev => {
        const next = new Set(prev);
        available.forEach(id => next.add(id));
        return next;
      });
    }
  };
  // 移除样机（Minimap 方块 / 版本确认分组 / 移除阻塞）统一走撤销通道
  const removeDeviceIds = (ids: number[]) => {
    if (ids.length === 0) return;
    setSelectedDeviceIds(prev => {
      const next = new Set(prev);
      ids.forEach(id => next.delete(id));
      return next;
    });
    toast.action(`已移除 ${ids.length} 台样机`, {
      label: '撤销',
      onClick: () => setSelectedDeviceIds(prev => new Set([...prev, ...ids])),
    });
  };

  const needsWifiPoolSelection =
    networkRequirements.setupRequired && !networkRequirements.allowsPoollessUsbnet;
  const networkBlockingReason =
    networkRequirements.conflictReason ??
    (needsWifiPoolSelection && effectiveWifiPoolId == null
      ? '当前 Plan 包含必选 WiFi 网络供给步骤，请先选择一个 WiFi 资源池'
      : null);

  const handlePreview = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedPlanId) { toast.error('请选择 Plan'); return; }
    if (!selectedPlan || executableStepCount === 0) {
      toast.error('Plan 至少需要一个已启用步骤才能执行');
      return;
    }
    if (selectedSchedulableDeviceIds.length === 0) { toast.error('请至少选择一台设备'); return; }
    if (!readinessResult.passed) { toast.error('测试准备检查未通过'); return; }
    if (networkBlockingReason) { toast.error(networkBlockingReason); return; }

    const generation = ++previewGenerationRef.current;
    setPreviewing(true);
    try {
      const frozenDeviceIds = [...selectedSchedulableDeviceIds];
      const p = await api.plans.previewRun(selectedPlanId, {
        device_ids: frozenDeviceIds,
        ...(effectiveWifiPoolId != null ? { network_pool_id: effectiveWifiPoolId } : {}),
      });

      // #819：响应返回时若代次已变（改 Plan/改选/重新预览），丢弃本次结果，
      // 避免旧冻结设备集复活后被「确认发起」派发。
      if (generation !== previewGenerationRef.current) return;
      if (p.total_steps === 0) {
        toast.error('Plan 没有可执行步骤，无法发起');
        return;
      }
      if (p.device_ids?.length) {
        const expected = [...frozenDeviceIds].sort((a, b) => a - b);
        const actual = [...p.device_ids].sort((a, b) => a - b);
        if (expected.length !== actual.length || expected.some((id, index) => id !== actual[index])) {
          toast.error('预览返回的样机集合已发生变化，请重新检查并预览');
          return;
        }
      }
      setPreview({
        ...p,
        device_ids: frozenDeviceIds,
      });
      setConfirmationStale(false);
      setDispatchFailure(null);
      toast.info('预览已生成，请核对驾驶舱后再次确认发起');
    } catch (err: unknown) {
      if (generation !== previewGenerationRef.current) return;
      const atomicMessage = err instanceof ApiError ? formatAtomicProtectionLost(err) : null;
      toast.error(atomicMessage ?? (err instanceof Error ? err.message : '预览失败'));
    } finally {
      setPreviewing(false);
    }
  };

  const handleConfirm = async () => {
    if (!selectedPlanId || !preview || preview.total_steps === 0) return;
    if (networkBlockingReason) { toast.error(networkBlockingReason); return; }
    const fingerprint = preview.confirmation_fingerprint;
    if (!fingerprint) {
      toast.error('本次预览没有确认指纹，请重新预览');
      return;
    }
    setSubmitting(true);
    try {
      const trimmedNote = runNote.trim();
      const run = await api.plans.run(selectedPlanId, {
        device_ids: [...preview.device_ids],
        ...(trimmedNote ? { note: trimmedNote } : {}),
        ...(effectiveWifiPoolId != null ? { network_pool_id: effectiveWifiPoolId } : {}),
        confirmation_fingerprint: fingerprint,
      });
      toast.success('Plan 已发起执行');
      clearDraft();
      navigate(`/execution/plan-runs/${run.id}`);
    } catch (err: unknown) {
      const apiError = err instanceof ApiError ? err : null;
      const atomicMessage = apiError ? formatAtomicProtectionLost(apiError) : null;
      if (atomicMessage) {
        toast.error(atomicMessage);
      } else if (apiError?.code === 'PLAN_CONFIRMATION_CHANGED') {
        setPreview(null);
        setConfirmationStale(true);
        toast.error(apiError.message || '计划配置已变化，请重新预览并确认');
      } else if (apiError?.status === 503 && apiError.planRunId != null) {
        setDispatchFailure({
          planRunId: apiError.planRunId,
          message: apiError.message,
          retryable: apiError.retryable !== false,
        });
        toast.error(apiError.message || '派发队列不可用');
      } else {
        toast.error(err instanceof Error ? err.message : '发起失败');
      }
    } finally {
      setSubmitting(false);
    }
  };

  const handleRetryDispatch = async () => {
    if (!dispatchFailure) return;
    setRetryingDispatch(true);
    try {
      await api.planRuns.retryDispatch(dispatchFailure.planRunId);
      toast.success('已重新入队派发门禁');
      navigate(`/execution/plan-runs/${dispatchFailure.planRunId}`);
    } catch (err: unknown) {
      toast.error(err instanceof Error ? err.message : '重试派发失败');
    } finally {
      setRetryingDispatch(false);
    }
  };

  const handlePhaseChange = useCallback((target: ExecutePhase) => {
    const targetIdx = phaseIndex(target);
    const currentIdx = phaseIndex(phase);
    if (targetIdx <= currentIdx) { setPhase(target); return; }
    if (!selectedPlanId || executableStepCount === 0) {
      toast.info('请先选择包含可执行步骤的测试计划');
      setPhase('plan');
      return;
    }
    if (target === 'dispatch' && selectedSchedulableDeviceIds.length === 0) {
      toast.info('请先选择至少一台可执行样机');
      setPhase('select');
      return;
    }
    setPhase(target);
  }, [phase, selectedPlanId, executableStepCount, selectedSchedulableDeviceIds, toast]);

  const handleMatrixToggle = (device: DeviceSummary, event: { shiftKey: boolean }) => {
    setSelectedDeviceIds((prev) =>
      applyMatrixSelection(filteredDevices, prev, device, event, lastClickedDeviceIdRef.current),
    );
  };

  const selectAllReady = () => {
    setSelectedDeviceIds((prev) => {
      const next = new Set(prev);
      readyFilteredIds.forEach((id) => next.add(id));
      return next;
    });
  };

  const selectAllFiltered = () => {
    setSelectedDeviceIds((prev) => {
      const next = new Set(prev);
      filteredAvailableIds.forEach((id) => next.add(id));
      return next;
    });
  };

  const handleSavePreset = (name: string) => {
    try {
      const created = addPreset(name, Array.from(selectedDeviceIds));
      setPresets(loadPresets());
      toast.success(`已保存方案「${created.name}」（${created.deviceIds.length} 台）`);
    } catch (err: unknown) {
      toast.error(err instanceof Error ? err.message : '保存方案失败');
    }
  };

  const handleApplyPreset = (preset: PlanExecutePreset) => {
    const { appliedIds, missingCount } = applyPresetIntersection(preset.deviceIds, schedulableDeviceIds);
    if (appliedIds.length === 0) {
      toast.info(`方案「${preset.name}」中的样机当前均不可调度`);
      return;
    }
    setSelectedDeviceIds(new Set(appliedIds));
    if (missingCount > 0) {
      toast.info(`已应用「${preset.name}」：${appliedIds.length} 台可用，${missingCount} 台已失效并跳过`);
    } else {
      toast.success(`已应用方案「${preset.name}」（${appliedIds.length} 台）`);
    }
  };

  const handleDeletePreset = (presetId: string) => {
    setPresets(deletePreset(presetId));
    toast.info('已删除选机方案');
  };

  const hostFilterLabel = useMemo(() => {
    if (deviceHostFilter === 'all') return undefined;
    const node = nodeSummaries.find((n) => n.id === deviceHostFilter);
    return node?.label ?? deviceHostFilter;
  }, [deviceHostFilter, nodeSummaries]);

  const activeFilterChips = useMemo(
    () => buildActiveFilterChips(
      {
        q: deviceFilter,
        project: deviceProjectFilter,
        version: deviceVersionFilter,
        model: deviceModelFilter,
        product: deviceProductFilter,
        host: deviceHostFilter,
        tags: deviceTagFilter,
        readyOnly,
      },
      { hostLabel: hostFilterLabel },
    ),
    [deviceFilter, deviceProjectFilter, deviceVersionFilter, deviceModelFilter, deviceProductFilter, deviceHostFilter, deviceTagFilter, readyOnly, hostFilterLabel],
  );

  const applyFilterChipClear = (chipId: ActiveFilterChipId) => {
    const next = clearActiveFilterChip(
      {
        q: deviceFilter,
        project: deviceProjectFilter,
        version: deviceVersionFilter,
        model: deviceModelFilter,
        product: deviceProductFilter,
        host: deviceHostFilter,
        tags: deviceTagFilter,
        readyOnly,
        view,
      },
      chipId,
    );
    setDeviceFilter(next.q);
    handleDeviceProjectFilterChange(next.project ?? 'all');
    setDeviceVersionFilter(next.version);
    setDeviceModelFilter(next.model);
    setDeviceProductFilter(next.product ?? 'all');
    setDeviceHostFilter(next.host);
    setDeviceTagFilter(next.tags);
    setReadyOnly(next.readyOnly);
  };

  const resetAllDeviceFilters = () => {
    setDeviceFilter('');
    handleDeviceProjectFilterChange('all');
    setDeviceVersionFilter('all');
    setDeviceModelFilter('all');
    setDeviceProductFilter('all');
    setDeviceHostFilter('all');
    setDeviceTagFilter([]);
    setReadyOnly(false);
  };

  const flashHighlight = (deviceId: number) => {
    setHighlightId(deviceId);
    if (highlightClearTimerRef.current != null) window.clearTimeout(highlightClearTimerRef.current);
    highlightClearTimerRef.current = window.setTimeout(() => setHighlightId(null), 1600);
  };

  const locateInCurrentPool = (deviceId: number) => {
    flashHighlight(deviceId);
    if (view === 'table') {
      const idx = filteredDevices.findIndex((d) => d.id === deviceId);
      if (idx >= 0) {
        goToDevicePage(Math.floor(idx / devicePageSize) + 1);
      }
      window.requestAnimationFrame(() => {
        document
          .querySelector(`[data-device-row-id="${deviceId}"]`)
          ?.scrollIntoView?.({ behavior: 'smooth', block: 'center' });
      });
    }
  };

  const locateSelectedDevice = (deviceId: number) => {
    if (filteredDevices.some((d) => d.id === deviceId)) {
      pendingLocateIdRef.current = null;
      locateInCurrentPool(deviceId);
      return;
    }
    pendingLocateIdRef.current = deviceId;
    setDeviceHostFilter('all');
    setReadyOnly(false);
    handleDeviceProjectFilterChange('all');
    setDeviceVersionFilter('all');
    setDeviceModelFilter('all');
    setDeviceProductFilter('all');
    setDeviceTagFilter([]);
    setDeviceFilter('');
    toast.info('已清除筛选以定位该样机');
  };

  useEffect(() => {
    const pendingId = pendingLocateIdRef.current;
    if (pendingId == null) return;
    if (!filteredDevices.some((d) => d.id === pendingId)) return;
    pendingLocateIdRef.current = null;
    flashHighlight(pendingId);
    if (view === 'table') {
      const idx = filteredDevices.findIndex((d) => d.id === pendingId);
      if (idx >= 0) goToDevicePage(Math.floor(idx / devicePageSize) + 1);
      window.requestAnimationFrame(() => {
        const row = document.querySelector(`[data-device-row-id="${pendingId}"]`);
        if (row && typeof row.scrollIntoView === 'function') {
          row.scrollIntoView({ behavior: 'smooth', block: 'center' });
        }
      });
    }
  }, [filteredDevices, view, devicePageSize, goToDevicePage]);

  const handleCopySerials = async () => {
    if (selectedDevices.length === 0) return;
    const text = formatSerialsClipboard(selectedDevices);
    try {
      await navigator.clipboard.writeText(text);
      toast.success(`已复制 ${selectedDevices.length} 个 serial`);
    } catch {
      toast.error('复制到剪贴板失败');
    }
  };

  const handleDownloadCsv = () => {
    if (selectedDevices.length === 0) return;
    const csv = buildDeviceSelectionCsv(selectedDevices, hostMap);
    downloadTextFile(`plan-execute-devices-${selectedDevices.length}.csv`, csv);
    toast.success(`已下载 ${selectedDevices.length} 台清单`);
  };

  const allNodesTotal = allDevices.length;
  const allNodesAvailable = schedulableDeviceIds.size;
  const allNodesSelected = selectedDeviceIds.size;

  const runPrimaryAction = () => {
    if (primaryDisabledRef.current) return;
    if (phase === 'plan') handlePhaseChange('select');
    else if (phase === 'select') handlePhaseChange('dispatch');
    else if (preview) void handleConfirm();
    else void handlePreview({ preventDefault() {} } as React.FormEvent);
  };

  const primaryDisabled =
    phase === 'plan'
      ? (!selectedPlanId || executableStepCount === 0)
      : phase === 'select'
        ? selectedSchedulableDeviceIds.length === 0
        : (previewing || submitting || !selectedPlanId || executableStepCount === 0 || selectedSchedulableDeviceIds.length === 0 || !readinessResult.passed || Boolean(networkBlockingReason));

  useLayoutEffect(() => {
    primaryActionRef.current = runPrimaryAction;
    selectAllFilteredRef.current = selectAllFiltered;
    primaryDisabledRef.current = primaryDisabled;
  });

  // P5：Enter = 主 CTA；Ctrl/⌘+A = 全选当前筛选结果（限选机舞台）
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      const hasOpenOverlayUi = showClearConfirm || hasOpenOverlay();

      if (shouldHandleSelectAllShortcut(event, {
        phase,
        workspace: workspaceRef.current,
      })) {
        event.preventDefault();
        selectAllFilteredRef.current();
        return;
      }

      if (shouldHandleEnterPrimary(event, { hasOpenDialog: hasOpenOverlayUi })) {
        event.preventDefault();
        primaryActionRef.current();
        return;
      }

      if (shouldHandleEscapePhaseBack(event, { hasOpenOverlay: hasOpenOverlayUi, workspace: workspaceRef.current })) {
        if (phase === 'dispatch') {
          event.preventDefault();
          handlePhaseChange('select');
        } else if (phase === 'select') {
          event.preventDefault();
          handlePhaseChange('plan');
        }
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [phase, showClearConfirm, handlePhaseChange]);

  return (
    <PageContainer
      width="bleed"
      scrollable={phase !== 'select'}
      className={cn(
        'min-h-0',
        phase === 'select'
          ? 'gap-2 overflow-hidden p-2 sm:p-3'
          : 'gap-3 overflow-auto p-3 sm:p-4',
      )}
    >
      {phase === 'plan' && (
        <PageHeader
          title="执行测试计划"
          subtitle="轻量入口：选 Plan、扫一眼结构与近期表现，再进入选机工作台"
        />
      )}
      {phase === 'select' && (
        <PageHeader
          title="执行测试计划"
          subtitle={
            view === 'matrix'
              ? '中区展示筛选结果候选池，并按节点分带；点击或 Shift+点击即可快速圈选样机'
              : '表格用于明细核对；选择集、状态语义与顶栏摘要和矩阵视图保持一致'
          }
        />
      )}
      {phase === 'dispatch' && (
        <PageHeader
          title="发起前确认"
          subtitle="容量驾驶舱 + 近期执行感知。不承诺精确开跑时钟"
        />
      )}

      {(hostsError || projectionError || recentRunsError || wifiPoolsError) && (
        <div className="space-y-1">
          {wifiPoolsError && (
            <div className={cn(ALERT_BANNER.destructive, 'flex items-center justify-between px-4 py-2 text-xs')}>
              <span>网络供给池列表加载失败：可选网络可能无法选择。普通用户仅可读去密列表，
                请联系管理员检查网络供给资源池服务。</span>
              <button type="button" onClick={() => void refetchWifiPools()} className="underline underline-offset-2">
                重试
              </button>
            </div>
          )}
          {hostsError && (
            <div className={cn(ALERT_BANNER.destructive, 'flex items-center justify-between px-4 py-2 text-xs')}>
              <span>主机列表加载失败：节点名称与容量信息可能不完整。</span>
              <button type="button" onClick={() => void refetchHosts()} className="underline underline-offset-2">
                重试
              </button>
            </div>
          )}
          {projectionError && (
            <div className={cn(ALERT_BANNER.destructive, 'flex items-center justify-between px-4 py-2 text-xs')}>
              <span>参数清单加载失败。没有安全投影时不展示原始参数。</span>
              <button type="button" onClick={() => void refetchProjection()} className="underline underline-offset-2">
                重试
              </button>
            </div>
          )}
          {recentRunsError && (
            <div className={cn(ALERT_BANNER.destructive, 'flex items-center justify-between px-4 py-2 text-xs')}>
              <span>近期执行记录加载失败：墙钟估算与去重提示可能不准确。</span>
              <button type="button" onClick={() => void refetchRecentRuns()} className="underline underline-offset-2">
                重试
              </button>
            </div>
          )}
        </div>
      )}

      <ExecuteCommandBar
        phase={phase}
        onPhaseChange={handlePhaseChange}
        compact={phase === 'select'}
        sticky={phase === 'dispatch'}
        summary={{
          planName: selectedPlan?.name,
          selectedCount: selectedDevices.length,
          hostCount: readinessResult.byHost.length,
          versionCount: selectedVersionCount,
          versionConsistent,
          readyCount: readinessResult.readyCount,
          blockedCount: readinessResult.blockedCount,
          showDeviceMeta: phase !== 'plan',
          capacityOverflowCount: capacityOverflowWarnings.length,
          unknownHostCount,
        }}
        primaryLabel={
          phase === 'plan'
            ? '进入选机'
            : phase === 'select'
              ? '预览发起'
              : submitting
                ? '发起中...'
                : previewing
                  ? '预览中...'
                  : preview
                    ? '确认发起'
                    : '生成执行预览'
        }
        primaryLoading={phase === 'dispatch' && (previewing || submitting)}
        primaryDisabled={primaryDisabled}
        onPrimary={runPrimaryAction}
        secondary={
          phase === 'plan' ? (
            <Button
              type="button"
              variant="outline"
              onClick={() => {
                clearDraft();
                navigate('/orchestration/plans');
              }}
            >
              取消
            </Button>
          ) : (
            <div className="flex flex-wrap items-center gap-2">
              <Button
                type="button"
                variant="outline"
                onClick={() => handlePhaseChange(phase === 'dispatch' ? 'select' : 'plan')}
              >
                <ChevronLeft className="mr-1.5 h-4 w-4" />
                {phase === 'dispatch' ? '返回修改' : '上一步'}
              </Button>
              {selectedDevices.length > 0 && (
                <Button type="button" variant="ghost" onClick={() => setShowClearConfirm(true)}>
                  清空选择
                </Button>
              )}
              {phase === 'dispatch' && readinessResult.blockedCount > 0 && (
                <Button
                  type="button"
                  variant="outline"
                  onClick={() => removeDeviceIds(readinessResult.blockedDeviceIds)}
                >
                  <Trash2 className="mr-1.5 h-4 w-4" />
                  移除阻塞
                </Button>
              )}
            </div>
          )
        }
      />

      <Dialog open={showClearConfirm} onOpenChange={setShowClearConfirm}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>清空已选样机</DialogTitle>
            <DialogDescription>
              将移除本次已选的 {selectedDevices.length} 台样机，此操作不可撤销。
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setShowClearConfirm(false)}>取消</Button>
            <Button
              variant="destructive"
              onClick={() => {
                setSelectedDeviceIds(new Set());
                setShowClearConfirm(false);
              }}
            >
              确认清空
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {dispatchFailure && (
        <ErrorState
          title={`PlanRun #${dispatchFailure.planRunId} 派发失败`}
          description={dispatchFailure.message}
          action={
            <div className="flex justify-center gap-2">
              <Button
                type="button"
                variant="outline"
                onClick={() => navigate(`/execution/plan-runs/${dispatchFailure.planRunId}`)}
              >
                <ExternalLink className="mr-2 h-4 w-4" /> 查看详情
              </Button>
              {dispatchFailure.retryable && (
                <Button
                  type="button"
                  onClick={() => void handleRetryDispatch()}
                  disabled={retryingDispatch}
                >
                  <RefreshCw className={cn('mr-2 h-4 w-4', retryingDispatch && 'animate-spin')} />
                  {retryingDispatch ? '重试中…' : '重试派发'}
                </Button>
              )}
            </div>
          }
        />
      )}

      <form
        onSubmit={handlePreview}
        className={cn(
          'flex min-h-0 flex-col',
          phase === 'select' ? 'flex-1 overflow-hidden' : 'flex-1 gap-3',
        )}
      >
        {phase === 'plan' && (
          <PlanSelectPhase
            plans={plans ?? []}
            recentExecutedRuns={recentExecutedRuns}
            plansLoading={plansLoading}
            plansError={Boolean(plansError)}
            plansErrorMessage={(plansQueryError as Error)?.message}
            onRetryPlans={() => void refetchPlans()}
            planSearch={planSearch}
            onPlanSearchChange={setPlanSearch}
            specialties={specialties}
            specialtyFilter={planSpecialtyFilter}
            onSpecialtyFilterChange={setPlanSpecialtyFilter}
            projectOptions={projectOptions}
            projectFilter={planProjectFilter}
            onProjectFilterChange={handlePlanProjectFilterChange}
            prefilledDeviceCount={selectedDeviceIds.size}
            pendingVbusDeviceCount={pendingVbusPrefillIds.length}
            onClearContextFilters={() => {
              setPlanSpecialtyFilter('all');
              handlePlanProjectFilterChange('all');
            }}
            selectedPlanId={selectedPlanId}
            onSelectPlan={(planId) => {
              setSelectedPlanId(planId);
              setPreview(null);
              setDispatchFailure(null);
            }}
            selectedPlan={selectedPlan}
            executableStepCount={executableStepCount}
            projection={savedProjection}
            projectionUnavailable={projectionError}
            recentPlanRuns={recentPlanRuns}
            recentPlanRunsLoading={recentPlanRunsLoading}
            onOpenRun={(runId) => navigate(`/execution/plan-runs/${runId}`)}
          />
        )}

        {phase === 'select' && (
          <div
            ref={workspaceRef}
            data-plan-execute-workspace
            className="flex min-h-0 flex-1 flex-col"
            aria-label="样机选择"
          >
            {devLoading ? (
              <Skeleton className="h-40 w-full" />
            ) : devicesError ? (
              <ErrorState
                title="加载设备失败"
                description={(devicesQueryError as Error)?.message || '请检查网络连接或稍后重试'}
                onRetry={() => void refetchDevices()}
              />
            ) : allDevices.length === 0 ? (
              <EmptyState
                title="暂无设备"
                description="设备列表为空。添加并接入测试设备后，这里才能选机。"
                icon={<Smartphone className="h-12 w-12" />}
                // #2385：原文案指向的动作页是 /devices，但只是纯文本——新环境用户
                // 得自己把「测试设备」翻译成路由。这里给同处的可点击出口。
                action={
                  <Button asChild variant="outline" size="sm">
                    <Link to="/devices">添加测试设备</Link>
                  </Button>
                }
              />
            ) : (
              <DeviceWorkspace
                nodeRail={
                  <DeviceNodeRail
                    nodes={visibleNodeSummaries}
                    selectedHostId={deviceHostFilter}
                    onSelectHost={setDeviceHostFilter}
                    search={nodeSearch}
                    onSearchChange={setNodeSearch}
                    allTotal={allNodesTotal}
                    allAvailable={allNodesAvailable}
                    allSelected={allNodesSelected}
                  />
                }
                stage={
                  <section
                    className="flex h-full min-h-0 min-w-0 flex-col overflow-hidden rounded-lg border bg-card shadow-none"
                    data-testid="plan-execute-stage"
                  >
                    <DeviceFilterBar
                      deviceFilter={deviceFilter}
                      onDeviceFilterChange={setDeviceFilter}
                      deviceProjectFilter={deviceProjectFilter}
                      onProjectChange={handleDeviceProjectFilterChange}
                      projectOptions={projectOptions}
                      deviceVersionFilter={deviceVersionFilter}
                      onVersionChange={setDeviceVersionFilter}
                      deviceProductFilter={deviceProductFilter}
                      onProductChange={setDeviceProductFilter}
                      productOptions={productOptions}
                      deviceModelFilter={deviceModelFilter}
                      onModelChange={setDeviceModelFilter}
                      deviceTagFilter={deviceTagFilter}
                      onTagFilterChange={setDeviceTagFilter}
                      versionOptions={versionOptions}
                      modelOptions={modelOptions}
                      tagOptions={tagOptions}
                      versionChips={versionChipOptions}
                      modelChips={modelChipOptions}
                      readyOnly={readyOnly}
                      onReadyOnlyChange={setReadyOnly}
                      view={view}
                      onViewChange={setView}
                      allFilteredSelected={allFilteredSelected}
                      filteredAvailableCount={filteredAvailableIds.length}
                      filteredCount={filteredDevices.length}
                      onToggleAll={toggleAll}
                      readyFilteredCount={readyFilteredIds.length}
                      onSelectAllReady={selectAllReady}
                      activeFilterChips={activeFilterChips}
                      onClearFilterChip={applyFilterChipClear}
                      onResetAll={resetAllDeviceFilters}
                    />
                    <div className="min-h-0 flex-1 overflow-hidden">
                      {view === 'matrix' ? (
                        <DeviceMatrix
                          className="h-full"
                          devices={filteredDevices}
                          selectedIds={selectedDeviceIds}
                          hostMap={hostMap}
                          readinessByDeviceId={poolReadinessByDeviceId}
                          occupancyByDeviceId={occupancyByDeviceId}
                          occupancyError={activeJobsError}
                          onRetryOccupancy={() => void refetchActiveJobs()}
                          highlightId={highlightId}
                          onToggle={handleMatrixToggle}
                          lastClickedDeviceIdRef={lastClickedDeviceIdRef}
                        />
                      ) : (
                        <DeviceTablePanel
                          devices={pagedDevices}
                          selectedIds={selectedDeviceIds}
                          hostMap={hostMap}
                          readinessByDeviceId={deviceReadinessByDeviceId}
                          pageReadinessByDeviceId={pageReadinessByDeviceId}
                          occupancyByDeviceId={occupancyByDeviceId}
                          occupancyError={activeJobsError}
                          onRetryOccupancy={() => void refetchActiveJobs()}
                          highlightId={highlightId}
                          tableSort={tableSort}
                          onTableSortChange={setTableSort}
                          onToggleDevice={toggleDevice}
                          onOpenPlanRun={(planRunId) => navigate(`/execution/plan-runs/${planRunId}`)}
                          page={devicePage}
                          totalPages={deviceTotalPages}
                          total={filteredDevices.length}
                          pageSize={devicePageSize}
                          canPreviousPage={canPrevDevicePage}
                          canNextPage={canNextDevicePage}
                          onGoToPage={goToDevicePage}
                          onNextPage={nextDevicePage}
                          onPrevPage={prevDevicePage}
                          onChangePageSize={changeDevicePageSize}
                        />
                      )}
                    </div>
                    {view === 'matrix' && (
                      <div
                        className={cn(
                          'flex shrink-0 flex-wrap items-center gap-3 border-t px-3 py-2 text-[11px]',
                          TEXT.subtitle,
                        )}
                      >
                        <span className="inline-flex items-center gap-1">
                          <i className="inline-block h-2.5 w-2.5 rounded-sm bg-success/75" />
                          就绪
                        </span>
                        <span className="inline-flex items-center gap-1">
                          <i
                            className="inline-block h-2.5 w-2.5 rounded-sm bg-destructive/70"
                            style={{
                              backgroundImage:
                                'repeating-linear-gradient(-45deg, hsl(var(--warning) / 0.7), hsl(var(--warning) / 0.7) 2px, hsl(var(--warning) / 0.45) 2px, hsl(var(--warning) / 0.45) 4px)',
                            }}
                          />
                          阻塞
                        </span>
                        <span className="inline-flex items-center gap-1">
                          <i className="inline-block h-2.5 w-2.5 rounded-sm bg-warning/70" />
                          占用
                        </span>
                        <span className="inline-flex items-center gap-1">
                          <i className="inline-block h-2.5 w-2.5 rounded-sm bg-muted-foreground/25" />
                          离线
                        </span>
                        <span className="inline-flex items-center gap-1">
                          <i className="inline-block h-2.5 w-2.5 rounded-sm border-2 border-foreground bg-success/75" />
                          已选
                        </span>
                        <span className="ml-auto">点击切换 · Shift+点击范围连选 · hover 看详情</span>
                      </div>
                    )}
                  </section>
                }
                selectedRail={
                  <SelectedDevicesRail
                    devices={selectedDevices}
                    readinessByDeviceId={deviceReadinessByDeviceId}
                    hostMap={hostMap}
                    highlightId={highlightId}
                    attributionSummary={selectionAttribution}
                    presets={presets}
                    onLocate={locateSelectedDevice}
                    onRemove={(id) => removeDeviceIds([id])}
                    onCopySerials={handleCopySerials}
                    onDownloadCsv={handleDownloadCsv}
                    onSavePreset={handleSavePreset}
                    onApplyPreset={handleApplyPreset}
                    onDeletePreset={handleDeletePreset}
                  />
                }
              />
            )}
          </div>
        )}

        {phase === 'dispatch' && (
          <DispatchCockpit
            planName={selectedPlan?.name || '未选择'}
            planProjectKey={selectedPlan?.project_key}
            planSpecialtyLabel={selectedPlanSpecialtyLabel}
            planContractWarningsCount={selectedPlan?.contract_warnings?.length ?? 0}
            attributionSummary={selectionAttribution}
            executableStepCount={executableStepCount}
            devices={selectedDevices}
            capacityRows={capacityPlanRows}
            readyCount={readinessResult.readyCount}
            blockedCount={readinessResult.blockedCount}
            warnings={readinessResult.warnings}
            selectedHostActiveJobs={selectedHostActiveJobs}
            projection={preview ? preview.parameter_projection ?? null : savedProjection}
            projectionUnavailable={preview ? preview.parameter_projection == null : projectionError}
            confirmationStale={confirmationStale}
            note={runNote}
            preview={preview}
            wallClock={wallClockEstimate}
            recentRuns={recentPlanRuns}
            recentRunsLoading={recentPlanRunsLoading}
            duplicateMatch={duplicateMatch}
            duplicateCheckError={duplicateCheckError}
            onRetryDuplicateCheck={() => void refetchDuplicateCheck()}
            wifiPools={wifiPools}
            wifiPoolId={effectiveWifiPoolId}
            onWifiPoolChange={setWifiPoolId}
            networkRequirements={networkRequirements}
            onNoteChange={setRunNote}
            onEditPlan={() => navigate(`/orchestration/plans/${selectedPlanId}`)}
            onOpenRun={(runId) => navigate(`/execution/plan-runs/${runId}`)}
            onRemoveBlocked={() => removeDeviceIds(readinessResult.blockedDeviceIds)}
          />
        )}
      </form>
    </PageContainer>
  );
}
