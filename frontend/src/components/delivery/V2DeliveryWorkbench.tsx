import { useMemo, useState, type ReactNode } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import {
  AlertTriangle,
  CheckCircle2,
  FileDown,
  Loader2,
  RefreshCw,
  ShieldAlert,
  Upload,
} from 'lucide-react';
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog';
import { Button, buttonVariants } from '@/components/ui/button';
import { InlineError } from '@/components/ui/error-state';
import { Skeleton } from '@/components/ui/skeleton';
import {
  Table,
  TableBody,
  TableCell,
  TableEmptyRow,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import { planRunSubscription } from '@/config';
import { ALERT_BOX, PANEL, STATUS_CHIP, TEXT } from '@/design-system/tokens';
import { useAuthSession } from '@/hooks/useAuthSession';
import { isV2WsEnabled, useRealtimeV2 } from '@/hooks/useRealtimeV2';
import { cn } from '@/lib/utils';
import { toApiError } from '@/utils/api/client';
import { v2Keys } from '@/utils/api/queryKeys';
import { v2Api } from '@/utils/api/v2Client';
import { formatDateTimeFull } from '@/utils/format';
import { V2DeliveryExportDialog } from './V2DeliveryExportDialog';

/**
 * V2-S4 U4：V2 根任务树结果交付工作台（#4576 §1 I1/I2/I5/I6、§3 U4、#4575）。
 *
 * 独立子组件，同时薄挂载至 `PlanRunDetailPage(?section=delivery)` 与
 * `HandoffWorkbench` 入口壳（仅在根任务树引擎为 `v2`/`mixed` 时分流渲染）：
 * - 展示根树三维结束投影（执行态 × 日志收敛态 × 交付态）、按
 *   `platform × build_version` 的切片汇总与全部缺口明细；
 * - A 段只读冻结强门禁（`requires_gap_confirmation` 时必须显式勾选
 *   `confirm_known_gaps`）、`PENDING_EXPORT` 警示横幅与
 *   `preview_xls` / `review_workbook` 白名单下载；
 * - 终态后仍以 `projection.root_plan_run_id` 挂载独立 `useRealtimeV2`
 *   （不按 `isTerminal` 门控），持续响应 `v2.delivery.package_frozen` 与
 *   `v2.delivery.export_status`，直至 `EXPORTED` 且无在途导出；
 * - B 段受控导出历史、僵死取消逃生门（admin `force: true` 强撤）与
 *   `EXPORTED` 终稿回执摘要；后端取消落库为 `FAILED(cancelled_by_operator)`，
 *   UI 明确显示为「已取消（cancelled_by_operator）」并保持可重新导出。
 */
export interface V2DeliveryWorkbenchProps {
  /** PlanRun ID（可为根任务或子任务；投影返回根树 root_plan_run_id）。 */
  runId: number;
  /** 投影为纯 V1 引擎时的优雅回退内容（默认不渲染 V2 面板）。 */
  fallback?: ReactNode;
  className?: string;
}

type DeliveryPackage = Awaited<ReturnType<typeof v2Api.delivery.getFreezePackage>>;
type DeliveryPackageListItem = Awaited<
  ReturnType<typeof v2Api.delivery.listFreezePackages>
>[number];
type DeliveryExport = Awaited<ReturnType<typeof v2Api.delivery.listExports>>[number];

const EXECUTION_STATE_LABEL: Record<string, string> = {
  RUNNING: '执行中',
  FINISHING: '收敛中',
  SETTLED: '已定型',
};

const EXECUTION_STATE_CHIP: Record<string, string> = {
  RUNNING: STATUS_CHIP.primary,
  FINISHING: STATUS_CHIP.warning,
  SETTLED: STATUS_CHIP.success,
};

const LOG_STATE_LABEL: Record<string, string> = {
  COLLECTING: '日志采集中',
  CONVERGING: '日志收敛中',
  CONVERGED: '日志已收敛',
  CONVERGED_WITH_GAPS: '日志已收敛（带缺口）',
};

const LOG_STATE_CHIP: Record<string, string> = {
  COLLECTING: STATUS_CHIP.muted,
  CONVERGING: STATUS_CHIP.warning,
  CONVERGED: STATUS_CHIP.success,
  CONVERGED_WITH_GAPS: STATUS_CHIP.warning,
};

const DELIVERY_STATE_LABEL: Record<string, string> = {
  NOT_READY: '未就绪',
  READY: '可冻结',
  PENDING_EXPORT: '待导出（PENDING_EXPORT）',
  EXPORTED: '已导出（EXPORTED）',
};

const DELIVERY_STATE_CHIP: Record<string, string> = {
  NOT_READY: STATUS_CHIP.muted,
  READY: STATUS_CHIP.primary,
  PENDING_EXPORT: STATUS_CHIP.warning,
  EXPORTED: STATUS_CHIP.success,
};

const EXPORT_STATUS_LABEL: Record<string, string> = {
  PENDING: 'PENDING（排队中）',
  RUNNING: 'RUNNING（运行中）',
  SUCCEEDED: 'SUCCEEDED（成功）',
  FAILED: 'FAILED（失败）',
};

const CANCEL_OPERATOR_ERROR_CODE = 'cancelled_by_operator';

function normalizeUpper(value: string | null | undefined): string {
  return String(value ?? '').trim().toUpperCase();
}

function isCancelledExport(item: DeliveryExport): boolean {
  return (
    normalizeUpper(item.status) === 'FAILED'
    && item.error_code === CANCEL_OPERATOR_ERROR_CODE
  );
}

function exportStatusLabel(item: DeliveryExport): string {
  if (isCancelledExport(item)) return '已取消（cancelled_by_operator）';
  const status = normalizeUpper(item.status);
  return EXPORT_STATUS_LABEL[status] ?? item.status ?? '未知状态';
}

function exportStatusChip(item: DeliveryExport): string {
  if (isCancelledExport(item)) return STATUS_CHIP.warning;
  switch (normalizeUpper(item.status)) {
    case 'SUCCEEDED':
      return STATUS_CHIP.success;
    case 'RUNNING':
      return STATUS_CHIP.primary;
    case 'FAILED':
      return STATUS_CHIP.destructive;
    case 'PENDING':
      return STATUS_CHIP.warning;
    default:
      return STATUS_CHIP.muted;
  }
}

function isClaimExpired(item: DeliveryExport, now = Date.now()): boolean {
  if (!item.claim_expires_at) return true;
  const parsed = Date.parse(item.claim_expires_at);
  return Number.isNaN(parsed) ? true : parsed <= now;
}

function isStaleRunning(item: DeliveryExport): boolean {
  return normalizeUpper(item.status) === 'RUNNING' && isClaimExpired(item);
}

function canCancelExport(item: DeliveryExport, isAdmin: boolean): boolean {
  const status = normalizeUpper(item.status);
  if (status === 'PENDING') return true;
  if (status === 'RUNNING') return isStaleRunning(item) || isAdmin;
  return false;
}

function describeApiError(error: unknown): string {
  const api = toApiError(error);
  const detailCode =
    api.details && typeof api.details.code === 'string' && api.details.code.trim()
      ? api.details.code.trim()
      : null;
  const code = detailCode ?? api.code;
  const parts: string[] = [];
  if (api.status !== undefined) parts.push(`HTTP ${api.status}`);
  if (code && !api.message.includes(code)) parts.push(code);
  parts.push(api.message);
  return parts.join(' · ');
}

function formatReceiptEntries(receipt: unknown): string[] {
  if (!receipt || typeof receipt !== 'object' || Array.isArray(receipt)) return [];
  return Object.entries(receipt as Record<string, unknown>)
    .filter(([, value]) => value != null)
    .map(([key, value]) => `${key}=${typeof value === 'string' ? value : JSON.stringify(value)}`);
}

function formatSortedTime(...candidates: Array<string | null | undefined>): string {
  for (const candidate of candidates) {
    if (candidate) return formatDateTimeFull(candidate);
  }
  return '—';
}

export function V2DeliveryWorkbench({
  runId,
  fallback = null,
  className,
}: V2DeliveryWorkbenchProps) {
  const queryClient = useQueryClient();
  const sessionQ = useAuthSession();
  const isAdmin = String(sessionQ.data?.role ?? '').trim().toLowerCase() === 'admin';

  const [selectedPackageId, setSelectedPackageId] = useState<string | null>(null);
  const [confirmGaps, setConfirmGaps] = useState(false);
  const [creating, setCreating] = useState(false);
  const [createError, setCreateError] = useState<string | null>(null);
  const [exportDialogOpen, setExportDialogOpen] = useState(false);
  const [cancelTarget, setCancelTarget] = useState<DeliveryExport | null>(null);
  const [cancelForce, setCancelForce] = useState(false);
  const [cancelReason, setCancelReason] = useState('');
  const [cancelPending, setCancelPending] = useState(false);
  const [cancelError, setCancelError] = useState<string | null>(null);

  const projectionQ = useQuery({
    queryKey: v2Keys.deliveryProjection(runId),
    queryFn: () => v2Api.delivery.projection(runId),
    enabled: Number.isFinite(runId) && runId > 0,
    retry: false,
  });

  const projection = projectionQ.data;
  const engine = String(projection?.execution_engine ?? '').trim().toLowerCase();
  const isV2Engine = engine === 'v2' || engine === 'mixed';
  const rootPlanRunId =
    projection && Number.isFinite(projection.root_plan_run_id) && projection.root_plan_run_id > 0
      ? projection.root_plan_run_id
      : null;

  const packagesQ = useQuery({
    queryKey: v2Keys.freezePackages(rootPlanRunId),
    queryFn: () =>
      v2Api.delivery.listFreezePackages({
        root_plan_run_id: rootPlanRunId as number,
        limit: 20,
      }),
    enabled: isV2Engine && rootPlanRunId != null,
    retry: false,
  });

  const latestPackageId = projection?.latest_package?.package_id ?? null;
  const packageItems: DeliveryPackageListItem[] = useMemo(() => {
    const items = packagesQ.data ?? [];
    const latest = projection?.latest_package;
    if (latest && !items.some((item) => item.package_id === latest.package_id)) {
      return [latest, ...items];
    }
    return items;
  }, [packagesQ.data, projection?.latest_package]);
  const resolvedPackageId =
    selectedPackageId ?? latestPackageId ?? packageItems[0]?.package_id ?? null;

  const packageQ = useQuery({
    queryKey: v2Keys.freezePackage(resolvedPackageId ?? ''),
    queryFn: () => v2Api.delivery.getFreezePackage(resolvedPackageId as string),
    enabled: isV2Engine && resolvedPackageId != null,
    retry: false,
  });
  const pkg: DeliveryPackage | null = packageQ.data ?? null;

  const exportsQ = useQuery({
    queryKey: v2Keys.deliveryExports(resolvedPackageId ?? ''),
    queryFn: () => v2Api.delivery.listExports(resolvedPackageId as string, { limit: 20 }),
    enabled: isV2Engine && resolvedPackageId != null,
    retry: false,
  });
  const exportsList: DeliveryExport[] = exportsQ.data ?? [];

  const wsEnabled = isV2WsEnabled();
  const deliveryState = normalizeUpper(projection?.delivery_state);
  const hasActiveExport = exportsList.some((item) => {
    const status = normalizeUpper(item.status);
    return status === 'PENDING' || status === 'RUNNING';
  });
  const shouldTrack =
    isV2Engine
    && projection != null
    && (deliveryState !== 'EXPORTED' || hasActiveExport);
  const realtimeEnabled = wsEnabled && shouldTrack && rootPlanRunId != null;
  const realtimeDescriptor =
    rootPlanRunId != null ? planRunSubscription(rootPlanRunId) : '';
  useRealtimeV2(realtimeDescriptor, { enabled: realtimeEnabled });

  const requiresGapConfirm = projection?.requires_gap_confirmation === true;
  const gaps = projection?.gaps ?? [];
  const projectionSlices = projection?.log_convergence.slices ?? [];

  const createDisabledReason = !isV2Engine
    ? '仅 V2/mixed 引擎支持冻结预览'
    : creating
      ? '正在创建冻结预览包…'
      : requiresGapConfirm && !confirmGaps
        ? '存在已知缺口或执行/日志未定型，请先显式勾选确认已知缺口'
        : null;

  const exportedReceipt =
    pkg && normalizeUpper(pkg.status) === 'EXPORTED'
      ? (
          exportsList.find((item) => normalizeUpper(item.status) === 'SUCCEEDED')
          ?? exportsList[0]
          ?? null
        )
      : null;

  const handleRefresh = () => {
    void projectionQ.refetch();
    if (rootPlanRunId != null) void packagesQ.refetch();
    if (resolvedPackageId != null) {
      void packageQ.refetch();
      void exportsQ.refetch();
    }
  };

  const handleCreateFreezePackage = async () => {
    if (!projection || !isV2Engine || creating) return;
    if (requiresGapConfirm && !confirmGaps) return;
    setCreating(true);
    setCreateError(null);
    try {
      const created = await v2Api.delivery.createFreezePackage(
        rootPlanRunId != null
          ? { confirm_known_gaps: confirmGaps, root_plan_run_id: rootPlanRunId }
          : { confirm_known_gaps: confirmGaps, plan_run_id: runId },
      );
      queryClient.setQueryData(v2Keys.freezePackage(created.package_id), created);
      setSelectedPackageId(created.package_id);
      setConfirmGaps(false);
      if (rootPlanRunId != null) {
        void queryClient.invalidateQueries({
          queryKey: v2Keys.deliveryProjection(rootPlanRunId),
        });
      }
      void queryClient.invalidateQueries({ queryKey: v2Keys.freezePackagesAll() });
      void queryClient.invalidateQueries({
        queryKey: v2Keys.deliveryExports(created.package_id),
      });
    } catch (err: unknown) {
      setCreateError(describeApiError(err));
    } finally {
      setCreating(false);
    }
  };

  const openCancelDialog = (item: DeliveryExport) => {
    setCancelTarget(item);
    setCancelForce(normalizeUpper(item.status) === 'RUNNING' && !isStaleRunning(item));
    setCancelReason('');
    setCancelError(null);
  };

  const handleCancelDialogOpenChange = (next: boolean) => {
    if (!next && cancelPending) return;
    if (!next) {
      setCancelTarget(null);
      setCancelForce(false);
      setCancelReason('');
      setCancelError(null);
    }
  };

  const handleConfirmCancel = async () => {
    const target = cancelTarget;
    if (!target || cancelPending) return;
    setCancelPending(true);
    setCancelError(null);
    try {
      await v2Api.delivery.cancelExport(target.export_id, {
        force: cancelForce,
        reason: cancelReason.trim() || null,
      });
      const packageId = resolvedPackageId;
      setCancelPending(false);
      setCancelTarget(null);
      setCancelForce(false);
      setCancelReason('');
      setCancelError(null);
      if (packageId != null) {
        void queryClient.invalidateQueries({ queryKey: v2Keys.deliveryExports(packageId) });
        void queryClient.invalidateQueries({ queryKey: v2Keys.freezePackage(packageId) });
      }
      if (rootPlanRunId != null) {
        void queryClient.invalidateQueries({
          queryKey: v2Keys.deliveryProjection(rootPlanRunId),
        });
      }
      void queryClient.invalidateQueries({ queryKey: v2Keys.freezePackagesAll() });
    } catch (err: unknown) {
      setCancelPending(false);
      setCancelError(describeApiError(err));
    }
  };

  const handleExported = (resultPackageId: string) => {
    setExportDialogOpen(false);
    setSelectedPackageId(resultPackageId);
    void queryClient.invalidateQueries({ queryKey: v2Keys.deliveryExports(resultPackageId) });
    void queryClient.invalidateQueries({ queryKey: v2Keys.freezePackage(resultPackageId) });
    if (rootPlanRunId != null) {
      void queryClient.invalidateQueries({
        queryKey: v2Keys.deliveryProjection(rootPlanRunId),
      });
    }
    void queryClient.invalidateQueries({ queryKey: v2Keys.freezePackagesAll() });
  };

  if (projectionQ.isError && !projection) {
    return (
      <section
        data-testid="v2-delivery-workbench-error"
        className={cn(PANEL.root, 'p-3')}
      >
        <InlineError
          message="V2 交付投影加载失败"
          onRetry={() => void projectionQ.refetch()}
        />
      </section>
    );
  }

  if (!projection) {
    return (
      <section
        data-testid="v2-delivery-workbench-loading"
        className={cn(PANEL.root, 'space-y-2 p-3')}
      >
        <Skeleton className="h-4 w-48" />
        <Skeleton className="h-20 w-full" />
      </section>
    );
  }

  if (!isV2Engine) {
    return <>{fallback}</>;
  }

  const executionState = normalizeUpper(projection.execution_state) || 'UNKNOWN';
  const logState = normalizeUpper(projection.log_convergence_state) || 'UNKNOWN';
  const packageStatus = normalizeUpper(pkg?.status);
  const logConvergence = projection.log_convergence;
  const missingHosts = logConvergence.missing_hosts ?? [];
  const expectedHosts = logConvergence.expected_hosts ?? [];
  const pkgSlices = pkg?.slices ?? [];

  return (
    <section
      data-testid="v2-delivery-workbench"
      className={cn(PANEL.root, 'space-y-4 p-3', className)}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1.5">
          <ShieldAlert className="h-4 w-4 text-primary" />
          <h2 className={cn('text-sm font-semibold', TEXT.heading)}>
            V2 结果交付闭环（A 段冻结 / B 段受控导出）
          </h2>
          <span className={cn('rounded border px-1.5 py-0.5 text-[11px]', STATUS_CHIP.primary)}>
            根树 #{projection.root_plan_run_id}
          </span>
          {rootPlanRunId !== runId && (
            <span className={cn('text-[11px]', TEXT.caption)}>
              请求 Run #{runId} · 投影根树 #{projection.root_plan_run_id}
            </span>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <span
            data-testid="v2-delivery-realtime-status"
            className={cn('text-[11px]', TEXT.caption)}
          >
            {wsEnabled
              ? realtimeEnabled
                ? '实时跟踪已启用'
                : '实时跟踪已停止（已导出且无在途导出）'
              : '实时推送未启用'}
          </span>
          <Button
            type="button"
            variant="outline"
            size="sm"
            data-testid="v2-delivery-refresh"
            onClick={handleRefresh}
          >
            <RefreshCw className="h-3.5 w-3.5" />
            刷新
          </Button>
        </div>
      </div>

      {/* 根任务树三维结束投影：执行态 × 日志收敛态 × 交付态 */}
      <div className="grid gap-2 sm:grid-cols-3" data-testid="v2-delivery-projection-states">
        <div
          data-testid="v2-delivery-execution-state"
          className="rounded-md border border-border bg-background px-2.5 py-2"
        >
          <div className={cn('text-[11px]', TEXT.subtitle)}>执行态</div>
          <div className="mt-1 flex flex-wrap items-center gap-1.5">
            <span
              className={cn(
                'rounded border px-1.5 py-0.5 text-xs font-medium',
                EXECUTION_STATE_CHIP[executionState] ?? STATUS_CHIP.muted,
              )}
            >
              {EXECUTION_STATE_LABEL[executionState] ?? executionState}
            </span>
            <span className={cn('font-mono text-[11px]', TEXT.caption)}>
              {projection.execution_state}
            </span>
          </div>
        </div>
        <div
          data-testid="v2-delivery-log-convergence-state"
          className="rounded-md border border-border bg-background px-2.5 py-2"
        >
          <div className={cn('text-[11px]', TEXT.subtitle)}>日志收敛态</div>
          <div className="mt-1 flex flex-wrap items-center gap-1.5">
            <span
              className={cn(
                'rounded border px-1.5 py-0.5 text-xs font-medium',
                LOG_STATE_CHIP[logState] ?? STATUS_CHIP.muted,
              )}
            >
              {LOG_STATE_LABEL[logState] ?? logState}
            </span>
            <span className={cn('font-mono text-[11px]', TEXT.caption)}>
              {projection.log_convergence_state}
            </span>
          </div>
        </div>
        <div
          data-testid="v2-delivery-delivery-state"
          className="rounded-md border border-border bg-background px-2.5 py-2"
        >
          <div className={cn('text-[11px]', TEXT.subtitle)}>交付态</div>
          <div className="mt-1 flex flex-wrap items-center gap-1.5">
            <span
              className={cn(
                'rounded border px-1.5 py-0.5 text-xs font-medium',
                DELIVERY_STATE_CHIP[deliveryState] ?? STATUS_CHIP.muted,
              )}
            >
              {DELIVERY_STATE_LABEL[deliveryState] ?? deliveryState}
            </span>
            <span className={cn('font-mono text-[11px]', TEXT.caption)}>
              {projection.delivery_state}
            </span>
          </div>
        </div>
      </div>

      <div
        className={cn('flex flex-wrap items-center gap-x-4 gap-y-1 text-xs', TEXT.caption)}
        data-testid="v2-delivery-execution-summary"
      >
        <span>根任务树节点 {projection.plan_run_ids.length} 个</span>
        <span>
          Runs 终态 {projection.execution.runs_terminal}/{projection.execution.runs_total}
        </span>
        <span>
          Jobs 终态 {projection.execution.jobs_terminal}/{projection.execution.jobs_total}（活跃{' '}
          {projection.execution.jobs_active}）
        </span>
        <span>
          日志发生 {logConvergence.occurrence_count} · 问题组 {logConvergence.issue_groups_total}
        </span>
        <span>
          流收敛作业 {logConvergence.stream_converged_jobs}/{logConvergence.jobs_total}
        </span>
        <span>
          代表组 已验证 {logConvergence.representative_groups_verified}/待定{' '}
          {logConvergence.representative_groups_pending}/缺失{' '}
          {logConvergence.representative_groups_missing}
        </span>
        {expectedHosts.length > 0 && (
          <span>
            主机日志覆盖 {logConvergence.hosts_with_log_state?.length ?? 0}/{expectedHosts.length}
          </span>
        )}
        {missingHosts.length > 0 && (
          <span data-testid="v2-delivery-missing-hosts" className={TEXT.destructive}>
            缺失主机日志：{missingHosts.join(', ')}
          </span>
        )}
      </div>

      {/* 按 platform × build_version 切片汇总 */}
      <div className="space-y-1.5" data-testid="v2-delivery-slices-summary">
        <h3 className={cn('text-xs font-semibold', TEXT.heading)}>
          切片汇总（platform × build_version，{projectionSlices.length}）
        </h3>
        <div className="overflow-x-auto rounded-md border border-border">
          <Table className="text-xs">
            <TableHeader>
              <TableRow>
                <TableHead className="h-8">平台</TableHead>
                <TableHead className="h-8">Build 版本</TableHead>
                <TableHead className="h-8">设备数</TableHead>
                <TableHead className="h-8">问题数</TableHead>
                <TableHead className="h-8">发生次数</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {projectionSlices.length === 0 ? (
                <TableEmptyRow colSpan={5}>暂无切片（尚无日志发生或构建版本）</TableEmptyRow>
              ) : (
                projectionSlices.map((slice) => (
                  <TableRow
                    key={`${slice.platform}-${slice.build_version}`}
                    data-testid={`v2-delivery-slice-${slice.platform}-${slice.build_version}`}
                  >
                    <TableCell className="py-1.5 font-mono text-xs">
                      {slice.platform || '未知平台'}
                    </TableCell>
                    <TableCell className="py-1.5 text-xs">
                      {slice.build_version || '未知版本'}
                      {slice.build_version_missing && (
                        <span className={cn('ml-1', TEXT.destructive)}>（缺失）</span>
                      )}
                    </TableCell>
                    <TableCell className="py-1.5 font-mono text-xs">
                      {slice.device_count}
                    </TableCell>
                    <TableCell className="py-1.5 font-mono text-xs">
                      {slice.issue_count}
                    </TableCell>
                    <TableCell className="py-1.5 font-mono text-xs">
                      {slice.occurrence_count}
                    </TableCell>
                  </TableRow>
                ))
              )}
            </TableBody>
          </Table>
        </div>
      </div>

      {/* 全部缺口明细 */}
      <div className="space-y-1.5" data-testid="v2-delivery-gaps">
        <h3 className={cn('text-xs font-semibold', TEXT.heading)}>
          全部缺口明细（{gaps.length}）
        </h3>
        {gaps.length === 0 ? (
          <p
            data-testid="v2-delivery-gaps-empty"
            className={cn('text-xs', TEXT.subtitle)}
          >
            无缺口
          </p>
        ) : (
          <div className="overflow-x-auto rounded-md border border-border">
            <Table className="text-xs">
              <TableHeader>
                <TableRow>
                  <TableHead className="h-8">范围</TableHead>
                  <TableHead className="h-8">代码</TableHead>
                  <TableHead className="h-8">明细</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {gaps.map((gap, index) => (
                  <TableRow
                    key={`${gap.scope}-${gap.code}-${index}`}
                    data-testid={`v2-delivery-gap-${index}`}
                  >
                    <TableCell className="py-1.5 text-xs">{gap.scope}</TableCell>
                    <TableCell className="py-1.5 font-mono text-xs">{gap.code}</TableCell>
                    <TableCell className="py-1.5 text-xs">{gap.detail}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        )}
      </div>

      {/* A 段：只读冻结预览 */}
      <div
        className="space-y-2 rounded-md border border-border p-3"
        data-testid="v2-delivery-freeze-section"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className={cn('text-sm font-semibold', TEXT.heading)}>
            A 段：只读冻结预览
          </h3>
          <span className={cn('text-[11px]', TEXT.caption)}>
            不写 15.4 共享根 · 不调用 merge CLI · 产物恒标 PENDING_EXPORT
          </span>
        </div>

        {requiresGapConfirm && (
          <div
            data-testid="v2-delivery-gap-gate"
            className={cn('space-y-1.5 rounded-md px-3 py-2 text-xs', ALERT_BOX.warning)}
          >
            <div className="flex items-start gap-1.5 font-semibold">
              <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
              <span>
                冻结强门禁：存在已知缺口，或执行态/日志收敛态尚未定型；必须显式确认已知缺口后才能生成 A
                段只读冻结预览包。
              </span>
            </div>
            <label className="flex cursor-pointer items-start gap-2 font-normal">
              <input
                type="checkbox"
                data-testid="v2-delivery-confirm-gaps"
                checked={confirmGaps}
                disabled={creating}
                onChange={(event) => setConfirmGaps(event.target.checked)}
                className="mt-0.5 h-3.5 w-3.5 shrink-0"
              />
              <span>我已核对全部已知缺口，确认按现状冻结（confirm_known_gaps=true）</span>
            </label>
          </div>
        )}

        {createError && (
          <div
            role="alert"
            data-testid="v2-delivery-create-error"
            className={cn('rounded-md px-3 py-2 text-xs', ALERT_BOX.destructive)}
          >
            冻结预览包创建失败：{createError}
          </div>
        )}

        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            size="sm"
            data-testid="v2-delivery-create-freeze-btn"
            disabled={createDisabledReason != null}
            title={createDisabledReason ?? '生成 A 段只读冻结预览包（PENDING_EXPORT）'}
            onClick={() => void handleCreateFreezePackage()}
          >
            {creating ? (
              <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
            ) : (
              <ShieldAlert className="mr-1.5 h-3.5 w-3.5" />
            )}
            {creating ? '正在冻结…' : '生成冻结预览包（A 段）'}
          </Button>
          {requiresGapConfirm && !confirmGaps && (
            <span className={cn('text-[11px]', TEXT.caption)}>
              请先勾选确认已知缺口
            </span>
          )}
        </div>

        <div className="space-y-1.5" data-testid="v2-delivery-package-history">
          <h4 className={cn('text-xs font-semibold', TEXT.heading)}>
            冻结包历史（{packageItems.length}）
          </h4>
          {packagesQ.isError && (
            <InlineError
              message="冻结包列表加载失败"
              onRetry={() => void packagesQ.refetch()}
            />
          )}
          {packagesQ.isPending && packageItems.length === 0 ? (
            <Skeleton className="h-10 w-full" />
          ) : packageItems.length === 0 ? (
            <p
              data-testid="v2-delivery-package-empty"
              className={cn('text-xs', TEXT.subtitle)}
            >
              尚未创建冻结预览包
            </p>
          ) : (
            <ul className="divide-y divide-border rounded-md border border-border text-xs">
              {packageItems.map((item) => {
                const active = item.package_id === resolvedPackageId;
                const status = normalizeUpper(item.status);
                return (
                  <li
                    key={item.package_id}
                    className="flex flex-wrap items-center gap-2 px-3 py-2"
                  >
                    <button
                      type="button"
                      data-testid={`v2-delivery-package-select-${item.package_id}`}
                      className={cn(
                        'font-mono underline-offset-2 hover:underline',
                        active && 'font-semibold text-primary',
                      )}
                      onClick={() => {
                        setSelectedPackageId(item.package_id);
                        setExportDialogOpen(false);
                      }}
                    >
                      {item.package_id}
                    </button>
                    <span
                      className={cn(
                        'rounded border px-1.5 py-0.5 text-[11px]',
                        status === 'EXPORTED' ? STATUS_CHIP.success : STATUS_CHIP.warning,
                      )}
                    >
                      {item.status}
                    </span>
                    <span className={TEXT.caption}>
                      切片 {item.slice_count} · 问题 {item.issue_count_total} · 缺口{' '}
                      {item.gap_count} ·{' '}
                      {item.created_at ? formatDateTimeFull(item.created_at) : '—'}
                    </span>
                  </li>
                );
              })}
            </ul>
          )}
        </div>

        {resolvedPackageId != null && (
          <div className="space-y-2" data-testid="v2-delivery-package-detail">
            {packageQ.isError && !pkg ? (
              <InlineError
                message="冻结包详情加载失败"
                onRetry={() => void packageQ.refetch()}
              />
            ) : !pkg ? (
              <Skeleton className="h-16 w-full" />
            ) : (
              <>
                {packageStatus === 'PENDING_EXPORT' ? (
                  <div
                    role="status"
                    data-testid="v2-delivery-package-status-pending"
                    className={cn('rounded-md px-3 py-2 text-sm font-semibold', ALERT_BOX.warning)}
                  >
                    待导出（Path 尚未校验可达，不可直接送去提单）
                    <span className="mt-0.5 block text-xs font-normal opacity-90">
                      状态：{pkg.status} · A 段只读冻结预览，非终稿
                    </span>
                  </div>
                ) : packageStatus === 'EXPORTED' ? (
                  <div
                    role="status"
                    data-testid="v2-delivery-package-status-exported"
                    className={cn('rounded-md px-3 py-2 text-sm font-semibold', ALERT_BOX.success)}
                  >
                    已导出终稿（EXPORTED · Path 已校验可达）
                    <span className="mt-0.5 block text-xs font-normal opacity-90">
                      状态：{pkg.status}
                      {pkg.exported_at ? ` · 导出于 ${formatDateTimeFull(pkg.exported_at)}` : ''}
                    </span>
                  </div>
                ) : (
                  <div
                    data-testid="v2-delivery-package-status-other"
                    className={cn('rounded-md px-3 py-2 text-xs', ALERT_BOX.info)}
                  >
                    冻结包状态：{pkg.status}
                  </div>
                )}

                <div className={cn('flex flex-wrap gap-x-4 gap-y-1 text-xs', TEXT.caption)}>
                  <span className="font-mono">package_id={pkg.package_id}</span>
                  <span>
                    confirm_known_gaps={pkg.confirm_known_gaps ? 'true' : 'false'}
                  </span>
                  <span>切片 {pkg.slices?.length ?? 0}</span>
                  <span>冻结时缺口 {pkg.gaps?.length ?? 0}</span>
                  <span>冻结者 {pkg.created_by || '—'}</span>
                  <span>
                    创建于 {pkg.created_at ? formatDateTimeFull(pkg.created_at) : '—'}
                  </span>
                  <span className="min-w-0 break-all font-mono">
                    manifest_sha256={pkg.manifest_sha256}
                  </span>
                </div>

                <div className="space-y-1.5" data-testid="v2-delivery-package-slices">
                  <h4 className={cn('text-xs font-semibold', TEXT.heading)}>
                    冻结切片产物与白名单下载（{pkgSlices.length}）
                  </h4>
                  {pkgSlices.length === 0 ? (
                    <p className={cn('text-xs', TEXT.subtitle)}>冻结包无切片产物</p>
                  ) : (
                    pkgSlices.map((slice) => (
                      <div
                        key={slice.slice_key}
                        data-testid={`v2-delivery-package-slice-${slice.slice_key}`}
                        className="space-y-1.5 rounded-md border border-border/70 bg-background p-2.5"
                      >
                        <div className="flex flex-wrap items-baseline justify-between gap-2">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <span className={cn('text-xs font-semibold', TEXT.heading)}>
                              {slice.platform} · {slice.build_version || '未知版本'}
                            </span>
                            {slice.build_version_missing && (
                              <span className={cn('text-[11px]', TEXT.destructive)}>
                                （版本缺失）
                              </span>
                            )}
                            <span className={cn('font-mono text-[11px]', TEXT.caption)}>
                              slice_key={slice.slice_key}
                            </span>
                          </div>
                          <span className={cn('text-[11px]', TEXT.caption)}>
                            问题 {slice.issue_count} · 设备 {slice.device_count} · 发生{' '}
                            {slice.occurrence_count}
                          </span>
                        </div>
                        <div className="flex flex-wrap gap-2">
                          <a
                            href={v2Api.delivery.freezePackageFileUrl(
                              pkg.package_id,
                              'preview_xls',
                              { slice_key: slice.slice_key },
                            )}
                            data-testid={`v2-delivery-download-preview-${slice.slice_key}`}
                            download
                            className={buttonVariants({ variant: 'outline', size: 'sm' })}
                          >
                            <FileDown className="h-3.5 w-3.5" />
                            15 列预览 .xls
                            {slice.artifacts?.preview_xls?.filename
                              ? `（${slice.artifacts.preview_xls.filename}）`
                              : ''}
                          </a>
                          <a
                            href={v2Api.delivery.freezePackageFileUrl(
                              pkg.package_id,
                              'review_workbook',
                              { slice_key: slice.slice_key },
                            )}
                            data-testid={`v2-delivery-download-review-${slice.slice_key}`}
                            download
                            className={buttonVariants({ variant: 'outline', size: 'sm' })}
                          >
                            <FileDown className="h-3.5 w-3.5" />
                            5 页签复核工作簿
                            {slice.artifacts?.review_workbook?.filename
                              ? `（${slice.artifacts.review_workbook.filename}）`
                              : ''}
                          </a>
                        </div>
                      </div>
                    ))
                  )}
                </div>
              </>
            )}
          </div>
        )}
      </div>

      {/* B 段：受控导出 */}
      <div
        className="space-y-2 rounded-md border border-border p-3"
        data-testid="v2-delivery-export-section"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className={cn('text-sm font-semibold', TEXT.heading)}>
            B 段：受控导出到 15.4（stp-exporter）
          </h3>
          <Button
            type="button"
            size="sm"
            data-testid="v2-delivery-open-export-btn"
            disabled={!pkg || packageStatus === 'EXPORTED'}
            title={
              !pkg
                ? '请先在 A 段生成冻结预览包'
                : packageStatus === 'EXPORTED'
                  ? '冻结包已 EXPORTED，不可重复导出'
                  : '发起 B 段受控导出'
            }
            onClick={() => setExportDialogOpen(true)}
          >
            <Upload className="mr-1.5 h-3.5 w-3.5" />
            {packageStatus === 'EXPORTED' ? '已导出（EXPORTED）' : '发起受控导出'}
          </Button>
        </div>

        <p className={cn('text-[11px]', TEXT.caption)}>
          导出状态：PENDING → RUNNING → SUCCEEDED / FAILED；仅 SUCCEEDED 且全切片核验通过后冻结包推进为
          EXPORTED。取消导出落库为 FAILED（cancelled_by_operator），冻结包保持 PENDING_EXPORT
          可重新发起导出。
        </p>

        {!pkg ? (
          <p
            data-testid="v2-delivery-export-no-package"
            className={cn('text-xs', TEXT.subtitle)}
          >
            请先在 A 段生成冻结预览包，再进行 B 段受控导出。
          </p>
        ) : packageStatus === 'EXPORTED' ? (
          <div
            data-testid="v2-delivery-exported-receipt"
            className={cn('space-y-1 rounded-md px-3 py-2 text-xs', ALERT_BOX.success)}
          >
            <div className="flex items-center gap-1.5 font-semibold">
              <CheckCircle2 className="h-3.5 w-3.5 shrink-0" />
              已导出终稿（EXPORTED）回执摘要
            </div>
            <div className={cn('break-all font-mono text-[11px]', TEXT.caption)}>
              package_id={pkg.package_id} · manifest_sha256={pkg.manifest_sha256}
            </div>
            {exportedReceipt ? (
              <>
                <div>
                  export_id=<span className="font-mono">{exportedReceipt.export_id}</span> ·
                  目标目录 <span className="font-mono">{exportedReceipt.target_folder_name}</span> ·
                  策略 <span className="font-mono">{exportedReceipt.merge_strategy}</span> ·
                  尝试 {exportedReceipt.attempt}
                </div>
                <div>
                  厂商前缀{' '}
                  <span className="font-mono">{exportedReceipt.vendor_path_prefix || '—'}</span> ·
                  完成时间{' '}
                  {formatSortedTime(
                    exportedReceipt.completed_at,
                    exportedReceipt.started_at,
                    exportedReceipt.created_at,
                  )}
                </div>
                {formatReceiptEntries(exportedReceipt.receipt).length > 0 && (
                  <ul className="max-h-32 list-disc space-y-0.5 overflow-auto pl-4 font-mono text-[11px]">
                    {formatReceiptEntries(exportedReceipt.receipt).map((line, index) => (
                      <li key={`${index}-${line}`}>{line}</li>
                    ))}
                  </ul>
                )}
              </>
            ) : (
              <div>
                终稿导出于{' '}
                {pkg.exported_at ? formatDateTimeFull(pkg.exported_at) : '—'}（等待导出回执记录）
              </div>
            )}
          </div>
        ) : null}

        <div className="space-y-1.5" data-testid="v2-delivery-export-history">
          <h4 className={cn('text-xs font-semibold', TEXT.heading)}>
            导出历史（{exportsList.length}）
          </h4>
          {exportsQ.isError && (
            <InlineError
              message="导出历史加载失败"
              onRetry={() => void exportsQ.refetch()}
            />
          )}
          {pkg && exportsQ.isPending ? (
            <Skeleton className="h-12 w-full" />
          ) : exportsList.length === 0 ? (
            <p
              data-testid="v2-delivery-export-empty"
              className={cn('text-xs', TEXT.subtitle)}
            >
              暂无导出记录
            </p>
          ) : (
            <div className="overflow-x-auto rounded-md border border-border">
              <Table className="text-xs">
                <TableHeader>
                  <TableRow>
                    <TableHead className="h-8">Export</TableHead>
                    <TableHead className="h-8">状态</TableHead>
                    <TableHead className="h-8">目标目录</TableHead>
                    <TableHead className="h-8">策略</TableHead>
                    <TableHead className="h-8">尝试</TableHead>
                    <TableHead className="h-8">时间</TableHead>
                    <TableHead className="h-8">操作</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {exportsList.map((item) => (
                    <TableRow
                      key={item.export_id}
                      data-testid={`v2-export-row-${item.export_id}`}
                    >
                      <TableCell className="py-1.5 font-mono text-[11px]">
                        {item.export_id}
                      </TableCell>
                      <TableCell className="py-1.5 text-xs">
                        <span
                          data-testid={`v2-export-status-${item.export_id}`}
                          className={cn(
                            'inline-flex rounded border px-1.5 py-0.5 text-[11px] font-medium',
                            exportStatusChip(item),
                          )}
                        >
                          {exportStatusLabel(item)}
                        </span>
                        {item.error_detail && (
                          <div
                            className={cn(
                              'mt-0.5 max-w-[220px] truncate text-[11px]',
                              isCancelledExport(item) ? TEXT.subtitle : TEXT.destructive,
                            )}
                            title={item.error_detail}
                          >
                            {item.error_detail}
                          </div>
                        )}
                      </TableCell>
                      <TableCell className="py-1.5 text-xs">
                        <div className="break-all font-mono text-[11px]">
                          {item.target_folder_name}
                        </div>
                        {item.vendor_path_prefix && (
                          <div className={cn('break-all text-[11px]', TEXT.caption)}>
                            前缀 {item.vendor_path_prefix}
                          </div>
                        )}
                      </TableCell>
                      <TableCell className="py-1.5 font-mono text-[11px]">
                        {item.merge_strategy}
                      </TableCell>
                      <TableCell className="py-1.5 font-mono text-xs">{item.attempt}</TableCell>
                      <TableCell className="py-1.5 text-xs">
                        {formatSortedTime(
                          item.completed_at,
                          item.started_at,
                          item.created_at,
                        )}
                      </TableCell>
                      <TableCell className="py-1.5 text-xs">
                        {canCancelExport(item, isAdmin) ? (
                          <Button
                            type="button"
                            variant="outline"
                            size="sm"
                            data-testid={`v2-export-cancel-${item.export_id}`}
                            onClick={() => openCancelDialog(item)}
                          >
                            取消导出
                          </Button>
                        ) : (
                          <span className={TEXT.caption}>—</span>
                        )}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </div>
          )}
        </div>
      </div>

      {pkg && (
        <V2DeliveryExportDialog
          key={pkg.package_id}
          open={exportDialogOpen}
          onOpenChange={setExportDialogOpen}
          packageId={pkg.package_id}
          manifestSha256={pkg.manifest_sha256}
          onExported={() => handleExported(pkg.package_id)}
        />
      )}

      <AlertDialog
        open={cancelTarget != null}
        onOpenChange={handleCancelDialogOpenChange}
      >
        <AlertDialogContent
          data-testid="v2-delivery-cancel-dialog"
          className="max-w-lg"
          onEscapeKeyDown={(event) => {
            if (cancelPending) event.preventDefault();
          }}
        >
          <AlertDialogHeader>
            <AlertDialogTitle>取消导出任务</AlertDialogTitle>
            <AlertDialogDescription asChild>
              <div className="space-y-2 text-sm text-muted-foreground">
                <p>
                  取消导出行{' '}
                  <span className="font-mono">{cancelTarget?.export_id ?? '—'}</span>
                  （当前状态：{cancelTarget ? exportStatusLabel(cancelTarget) : '—'}）。
                </p>
                <p>
                  取消后该导出行落库为 FAILED（cancelled_by_operator），释放局部唯一索引锁；
                  冻结包保持 PENDING_EXPORT，可立即重新发起导出。
                </p>
                {cancelTarget && normalizeUpper(cancelTarget.status) === 'RUNNING' && (
                  <p
                    data-testid="v2-delivery-cancel-claim-note"
                    className={cn('text-xs', TEXT.caption)}
                  >
                    领取过期时间：{cancelTarget.claim_expires_at || '未记录（视为已过期）'}
                    {isStaleRunning(cancelTarget)
                      ? '（已过期，可直接取消）'
                      : '（尚未过期，仅 admin 可使用 force=true 强撤）'}
                  </p>
                )}
              </div>
            </AlertDialogDescription>
          </AlertDialogHeader>

          <div className="space-y-3">
            {cancelTarget &&
              isAdmin &&
              normalizeUpper(cancelTarget.status) === 'RUNNING' && (
                <label className="flex cursor-pointer items-start gap-2 text-xs">
                  <input
                    type="checkbox"
                    data-testid="v2-delivery-cancel-force"
                    checked={cancelForce}
                    disabled={cancelPending}
                    onChange={(event) => setCancelForce(event.target.checked)}
                    className="mt-0.5 h-3.5 w-3.5 shrink-0"
                  />
                  <span>
                    admin 强制撤销未过期的 RUNNING（force=true；非 admin 调用将被后端拒绝）
                  </span>
                </label>
              )}

            <label className="block space-y-1">
              <span className={cn('text-xs font-medium', TEXT.heading)}>
                取消原因（可选）
              </span>
              <input
                type="text"
                data-testid="v2-delivery-cancel-reason"
                value={cancelReason}
                disabled={cancelPending}
                onChange={(event) => setCancelReason(event.target.value)}
                placeholder="例如：导出任务僵死回收"
                className={cn(
                  'w-full rounded-md border border-border bg-background px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-ring',
                  cancelPending && 'opacity-60',
                )}
              />
            </label>

            {cancelError && (
              <div
                role="alert"
                data-testid="v2-delivery-cancel-error"
                className={cn('rounded-md px-3 py-2 text-xs', ALERT_BOX.destructive)}
              >
                取消导出失败：{cancelError}
              </div>
            )}
          </div>

          <AlertDialogFooter>
            <AlertDialogCancel
              data-testid="v2-delivery-cancel-dismiss"
              disabled={cancelPending}
              onClick={(event) => {
                if (cancelPending) event.preventDefault();
              }}
            >
              暂不取消
            </AlertDialogCancel>
            <button
              type="button"
              data-testid="v2-delivery-cancel-confirm"
              disabled={cancelPending}
              onClick={() => void handleConfirmCancel()}
              className={cn(
                buttonVariants({ variant: 'destructive', size: 'sm' }),
                cancelPending && 'pointer-events-none opacity-50',
              )}
            >
              {cancelPending ? '取消中…' : '确认取消导出'}
            </button>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </section>
  );
}
