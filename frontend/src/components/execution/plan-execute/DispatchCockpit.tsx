import { CheckCircle2, Clock3, Trash2 } from 'lucide-react';
import { ParameterProjectionList } from '@/components/parameters/ParameterProjectionList';
import { ProjectLogProfileBanner } from '@/components/parameters/ProjectLogProfileBanner';
import type { PlanRun, PlanRunPreview, ResourcePool } from '@/utils/api';
import type { ParameterProjection } from '@/utils/api/types';
import type { CapacityPlanRow, ReadinessDevice } from '@/utils/planExecuteReadiness';
import { Button } from '@/components/ui/button';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import { ALERT_BOX, STAT, TEXT } from '@/design-system/tokens';
import { cn } from '@/lib/utils';
import { formatDurationSeconds } from '@/utils/format';
import { DuplicateLaunchBanner } from './DuplicateLaunchBanner';
import {
  formatNetworkEgressLabel,
  formatNetworkPoolTypeLabel,
  poolEgressOf,
  type PlanNetworkRequirements,
} from './networkPoolRequirements';
import { SerialConflictBanner } from './SerialConflictBanner';
import type { DuplicateMatch } from './planExecuteDuplicate';
import type { SelectionProjectAttributionSummary } from './planExecutePlanOptions';
import { RecentPlanRunsInline } from './RecentPlanRunsInline';
import type { WallClockEstimate } from './planExecuteWallClock';

interface DispatchCockpitProps {
  planName: string;
  planProjectKey?: string | null;
  planSpecialtyLabel?: string | null;
  planContractWarningsCount?: number;
  attributionSummary?: SelectionProjectAttributionSummary | null;
  executableStepCount: number;
  devices: ReadinessDevice[];
  capacityRows: CapacityPlanRow[];
  readyCount: number;
  blockedCount: number;
  warnings: string[];
  selectedHostActiveJobs: number;
  projection: ParameterProjection | null | undefined;
  projectionUnavailable?: boolean;
  confirmationStale?: boolean;
  note: string;
  preview: PlanRunPreview | null;
  wallClock: WallClockEstimate;
  recentRuns: PlanRun[];
  recentRunsLoading: boolean;
  duplicateMatch: DuplicateMatch | null;
  /** 重复检测查询失败（#3495）：失败不得静默——提示不可用，但不阻断发起。 */
  duplicateCheckError?: boolean;
  onRetryDuplicateCheck?: () => void;
  /** Active network resource pools matching plan requirements; empty = nothing configured yet. */
  wifiPools: ResourcePool[];
  /** null = 不连接（默认） */
  wifiPoolId: number | null;
  onWifiPoolChange: (poolId: number | null) => void;
  networkRequirements?: PlanNetworkRequirements;
  onNoteChange: (value: string) => void;
  onEditPlan: () => void;
  onOpenRun: (runId: number) => void;
  onRemoveBlocked: () => void;
}

export function DispatchCockpit({
  planName,
  planProjectKey,
  planSpecialtyLabel,
  planContractWarningsCount = 0,
  attributionSummary,
  executableStepCount,
  devices,
  capacityRows,
  readyCount,
  blockedCount,
  warnings,
  selectedHostActiveJobs,
  projection,
  projectionUnavailable = false,
  confirmationStale = false,
  note,
  preview,
  wallClock,
  recentRuns,
  recentRunsLoading,
  duplicateMatch,
  duplicateCheckError,
  onRetryDuplicateCheck,
  wifiPools,
  wifiPoolId,
  onWifiPoolChange,
  networkRequirements,
  onNoteChange,
  onEditPlan,
  onOpenRun,
  onRemoveBlocked,
}: DispatchCockpitProps) {
  const immediateCount = capacityRows.reduce((total, row) => total + (row.immediate ?? 0), 0);
  const queuedCount = capacityRows.reduce((total, row) => total + (row.queued ?? 0), 0);
  const unknownCapacityCount = capacityRows.filter((row) => row.effectiveSlots == null).length;

  return (
      <div className="space-y-4" data-testid="dispatch-cockpit">
        <SerialConflictBanner
          serials={devices
            .filter((device) => device.serial_suspect)
            .map((device) => device.serial)}
        />

        {/* #3495 复核修订：TanStack v5 refetch 失败会保留上一次成功的 data（isError=true
            且 duplicateMatch 仍为旧值）——失败态必须优先于旧命中，否则旧横幅冒充
            「当前检查结果」，把这次失败读成确定事实。 */}
        {duplicateCheckError ? (
          <div
            data-testid="duplicate-check-unavailable-hint"
            className={cn(
              ALERT_BOX.destructive,
              'flex flex-wrap items-center justify-between gap-2 rounded-lg px-3.5 py-2.5 text-sm',
            )}
          >
            <span>重复发起检查不可用</span>
            {onRetryDuplicateCheck ? (
              <button type="button" onClick={onRetryDuplicateCheck} className="underline underline-offset-2">
                重试
              </button>
            ) : null}
          </div>
        ) : duplicateMatch ? (
          <DuplicateLaunchBanner match={duplicateMatch} onOpenRun={onOpenRun} />
        ) : null}

        {confirmationStale ? (
          <div
            data-testid="plan-confirmation-changed"
            className={cn(ALERT_BOX.destructive, 'rounded-lg px-3 py-2 text-sm')}
          >
            计划配置已变化，请重新预览并确认
          </div>
        ) : null}

        {preview?.warnings?.length ? (
          <div
            data-testid="dispatch-preview-warnings"
            className={cn(ALERT_BOX.warning, 'rounded-lg px-3 py-2 text-sm')}
          >
            <div className="font-semibold">派发前提醒</div>
            <ul className="mt-1 space-y-1 text-xs">
              {preview.warnings.map((warning) => (
                <li
                  key={warning.code + '-' + warning.device_id}
                  data-testid={'dispatch-warning-' + warning.code + '-' + warning.device_id}
                >
                  <span className="font-mono font-semibold">{warning.serial}</span>
                  {' · '}
                  {warning.code === 'device_return_debt'
                    ? '归还欠账：需清偿或人工放行后才能派发'
                    : warning.message}
                </li>
              ))}
            </ul>
          </div>
        ) : null}

        {preview?.confirmation_fingerprint ? (
          <div
            data-testid="dispatch-fingerprint-ready"
            className="flex items-center gap-2 rounded-lg border border-success/40 bg-success/10 px-3 py-2 text-sm text-success-text"
          >
            <CheckCircle2 className="h-4 w-4" />
            预览已生成并冻结 {preview.device_ids.length || preview.device_count || devices.length} 台设备，已绑定本次预览的确认指纹。请再次确认发起
          </div>
        ) : preview ? (
          <div className="flex items-center gap-2 rounded-lg border border-success/40 bg-success/10 px-3 py-2 text-sm text-success-text">
            <CheckCircle2 className="h-4 w-4" />
            预览已生成并冻结 {preview.device_ids.length || preview.device_count || devices.length} 台设备；请再次确认发起
          </div>
        ) : null}

        <ProjectLogProfileBanner
          profile={preview?.project_log_profile ?? projection?.project_log_profile ?? null}
        />

        {!preview && attributionSummary ? (
          <div
            data-testid="dispatch-prepreview-attribution"
            data-outcome={attributionSummary.outcome}
            className={cn(
              'rounded-lg px-3 py-2 text-xs',
              attributionSummary.outcome === 'device_derived_ready' ||
                attributionSummary.outcome === 'plan_bound_match'
                ? ALERT_BOX.info
                : ALERT_BOX.warning,
            )}
          >
            <div className="font-semibold">
              {attributionSummary.outcome === 'device_derived_ready'
                ? `待预览推导：通用方案 + 单项目设备（${attributionSummary.derivedProjectKey}）`
                : attributionSummary.outcome === 'plan_bound_match'
                  ? `待预览核验：全部有效设备归属绑定项目（${attributionSummary.boundProjectKey}）`
                  : attributionSummary.outcome === 'all_serial_conflict'
                    ? '待预览告警：所选设备均存在序列号冲突（#2649）'
                    : '待预览提醒：设备跨项目或含未归属机型，预计安全回退默认日志配置'}
            </div>
            <p className="mt-0.5 text-[11px] opacity-90">
              {attributionSummary.outcome === 'device_derived_ready'
                ? `有效设备归属满足条件（${attributionSummary.derivedProjectKey}）；点击「生成执行预览」后，由服务端按 ADR-0067 校验项目状态与日志配置决定是否应用（device_derived）并绑定 stp-l1-v3 确认指纹。`
                : attributionSummary.outcome === 'plan_bound_match'
                  ? `点击「生成执行预览」后，服务端将锁定 ${attributionSummary.boundProjectKey} 项目日志预设与 stp-l1-v3 确认指纹。`
                  : attributionSummary.outcome === 'all_serial_conflict'
                    ? '全部目标设备均为序列号冲突态，服务端将拒绝派发，请返回修改选机。'
                    : `${attributionSummary.mappedProjectKeys.length > 0 ? `涉及项目：${attributionSummary.mappedProjectKeys.join(', ')}` : ''}${attributionSummary.unmappedCount > 0 ? `${attributionSummary.mappedProjectKeys.length > 0 ? ' · ' : ''}未映射设备 ${attributionSummary.unmappedCount} 台` : ''}；点击「生成执行预览」查看服务端权威回退结论（skipped_device_mismatch）。`}
            </p>
          </div>
        ) : null}

        <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
          <div className="rounded-lg border bg-card p-4">
            <p className={STAT.label}>本次设备</p>
            <p className={cn(STAT.value, 'mt-2')}>{devices.length}</p>
            <p className={cn('mt-1 text-xs', TEXT.subtitle)}>跨 {capacityRows.length} 节点</p>
          </div>
          <div className="rounded-lg border bg-card p-4">
            <p className={STAT.label}>可立即消化</p>
            <p className={cn(STAT.value, 'mt-2')}>{unknownCapacityCount ? '—' : immediateCount}</p>
            <p className={cn('mt-1 text-xs', TEXT.subtitle)}>按心跳剩余槽位合计</p>
          </div>
          <div className="rounded-lg border bg-card p-4">
            <p className={STAT.label}>将排队</p>
            <p className={cn(STAT.value, 'mt-2', queuedCount > 0 && 'text-warning-text')}>
              {unknownCapacityCount ? '—' : queuedCount}
            </p>
            <p className={cn('mt-1 text-xs', TEXT.subtitle)}>
              {unknownCapacityCount ? `${unknownCapacityCount} 个节点缺槽位数据` : '节点侧容量提示'}
            </p>
          </div>
          <div className="rounded-lg border bg-card p-4">
            <p className={cn(STAT.label, 'flex items-center gap-1')}>
              <Clock3 className="h-3.5 w-3.5" />历史墙钟参考
            </p>
            <p className={cn(STAT.value, 'mt-2')}>
              {wallClock.averageSeconds == null
                ? '暂无'
                : `~${formatDurationSeconds(wallClock.averageSeconds, 'compact', '暂无')}`}
            </p>
            <p className={cn('mt-1 text-xs', TEXT.subtitle)}>
              {wallClock.averageSeconds == null
                ? '至少需要 2 次有效终态样本'
                : `近 ${wallClock.sampleCount} 次整次均值 · 长稳可能为天级`}
            </p>
          </div>
        </div>

        <div className="grid gap-3 xl:grid-cols-[minmax(0,1.2fr)_minmax(280px,0.8fr)]">
          <div className="rounded-lg border bg-card">
            <div className="border-b px-3 py-2 text-sm font-semibold">按节点派发计划</div>
            <div className="space-y-3 px-3 py-2.5">
              <div className="overflow-auto">
                <Table className="text-sm">
                  <TableHeader className="bg-muted/50 text-left text-xs text-muted-foreground">
                    <TableRow className="hover:bg-transparent">
                      <TableHead className="h-auto px-3 py-2">节点</TableHead>
                      <TableHead className="h-auto px-3 py-2">本次选中</TableHead>
                      <TableHead className="h-auto px-3 py-2">剩余槽位</TableHead>
                      <TableHead className="h-auto px-3 py-2">容量预估</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {capacityRows.map((row) => (
                      <TableRow key={row.hostId}>
                        <TableCell className="px-3 py-2">
                          <div className="font-medium">{row.hostLabel}</div>
                          <div className={cn('mt-0.5 text-[11px]', TEXT.subtitle)}>
                            {row.healthStatus || '健康状态未知'}
                            {row.healthReasons.length ? ` · ${row.healthReasons.join('、')}` : ''}
                          </div>
                        </TableCell>
                        <TableCell className="px-3 py-2">{row.selected}</TableCell>
                        <TableCell className="px-3 py-2">{row.effectiveSlots ?? '暂无'}</TableCell>
                        <TableCell className={cn('px-3 py-2 font-medium', (row.queued ?? 0) > 0 ? 'text-warning-text' : 'text-success-text')}>
                          {row.effectiveSlots == null
                            ? <span className={TEXT.subtitle}>槽位数据缺失，不估算</span>
                            : row.queued
                              ? `${row.immediate} 立即 · ${row.queued} 将排队`
                              : '全部立即执行'}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
              <div className={cn('rounded-lg bg-muted px-3 py-2 text-xs leading-5', TEXT.subtitle)}>
                “将排队”仅表示超过节点当前 effective_slots 的选中量，不是 PlanRun 级 QUEUED 准入，也不代表精确开跑时间。
              </div>
              <details className="rounded-lg border">
                <summary className="cursor-pointer px-3 py-2 text-sm font-medium">查看设备 Serial（{devices.length}）</summary>
                <div className="grid max-h-40 gap-x-4 overflow-auto border-t p-3 font-mono text-xs leading-6 sm:grid-cols-2">
                  {devices.map((device) => <div key={device.id}>{device.serial}</div>)}
                </div>
              </details>
            </div>
          </div>

          <div className="space-y-3">
            <div className="rounded-lg border bg-card px-3 py-2.5">
                <RecentPlanRunsInline
                  runs={recentRuns}
                  loading={recentRunsLoading}
                  onOpenRun={onOpenRun}
                />
            </div>

            <div className="rounded-lg border bg-card">
              <div className="flex items-center justify-between gap-2 border-b px-3 py-2">
                  <div className="text-sm font-semibold">参数与检查单</div>
                  <Button type="button" variant="outline" size="sm" onClick={onEditPlan}>编辑 Plan</Button>
              </div>
              <div className="space-y-3 px-3 py-2.5 text-sm">
                <div className="overflow-hidden rounded-lg border" data-testid="dispatch-parameter-list">
                  <ParameterProjectionList
                    projection={projection}
                    unavailable={projectionUnavailable}
                    showProjectLogProfileBanner={false}
                  />
                </div>
                <div className="border-t pt-3">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="font-medium">{planName}</span>
                    {planSpecialtyLabel ? (
                      <span className="rounded bg-primary/10 px-1.5 py-0.5 text-[10px] font-medium text-primary">
                        {planSpecialtyLabel}
                      </span>
                    ) : null}
                    {planProjectKey !== undefined ? (
                      <span className="rounded bg-muted px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground">
                        {planProjectKey ? planProjectKey : '通用方案'}
                      </span>
                    ) : null}
                  </div>
                  <div className={cn('mt-1 text-xs', TEXT.subtitle)}>{executableStepCount} 个启用步骤</div>
                  {planContractWarningsCount > 0 ? (
                    <p className="mt-1 text-[11px] text-warning-text" data-testid="dispatch-plan-contract-warnings">
                      存在 {planContractWarningsCount} 项标准前置软提示（不阻断发起，可点上方「编辑 Plan」补齐）。
                    </p>
                  ) : null}
                </div>
                <div className="space-y-2 border-t pt-3 text-xs">
                  <div className="flex justify-between gap-3">
                    <span>设备与节点在线状态</span>
                    <span className={blockedCount === 0 && devices.length > 0 ? 'text-success-text' : 'text-destructive-text'}>
                      {blockedCount === 0 && devices.length > 0 ? `${readyCount} 台通过` : `${blockedCount} 台阻塞`}
                    </span>
                  </div>
                  <div className="flex justify-between gap-3">
                    <span>版本与型号一致性</span>
                    <span className={warnings.length ? 'text-warning-text' : 'text-success-text'}>
                      {warnings.length ? '存在提醒' : '通过'}
                    </span>
                  </div>
                  <div className="flex justify-between gap-3">
                    <span>所选节点当前活跃任务</span>
                    <span className={TEXT.subtitle}>{selectedHostActiveJobs} 个</span>
                  </div>
                </div>
                {blockedCount > 0 ? (
                  <Button type="button" variant="outline" className="w-full" onClick={onRemoveBlocked}>
                    <Trash2 className="mr-2 h-4 w-4" />移除全部阻塞设备
                  </Button>
                ) : null}
              </div>
            </div>
          </div>
        </div>

        <div className="rounded-lg border bg-card px-3 py-2.5" data-testid="network-supply-selector">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className={cn('text-xs font-medium', TEXT.subtitle)}>
                网络供给
                {networkRequirements?.setupRequired && !networkRequirements.allowsPoollessUsbnet
                  ? '（必选 WiFi 池）'
                  : networkRequirements?.autoPoollessUsbnet
                    ? '（USB 直连自动供网）'
                    : '（选填）'}
              </div>
              {networkRequirements?.hasNetworkSteps && !networkRequirements.conflictReason ? (
                <div className={cn('text-[11px]', TEXT.subtitle)}>
                  约束：
                  {networkRequirements.requiredType
                    ? formatNetworkPoolTypeLabel(networkRequirements.requiredType)
                    : 'WiFi / USB 反向供网'}
                  {' · '}
                  {networkRequirements.requiredEgress
                    ? formatNetworkEgressLabel(networkRequirements.requiredEgress)
                    : '直连 / VPN 出口'}
                </div>
              ) : null}
            </div>
            <p className={cn('mt-1 text-[11px]', TEXT.subtitle)}>
              {networkRequirements?.autoPoollessUsbnet
                ? '仅本次执行生效。含 setup_network 的 Plan 无需为 USB 供网建池或选池，平台自动开启并安排收尾（已手动开网设备会复用并在结束后保留）；如需改走 WiFi，请在下方选择 WiFi 供给池。'
                : networkRequirements?.allowsPoollessUsbnet
                  ? '仅本次执行生效。当前 Plan 的 setup_network 为可选配置（未固定 usb_net 且 required=false），选择「不连接（默认）」时本次将跳过新建连接（已手动开网设备会复用并保留）；若需每次执行自动开启 USB 直连供网，请在 Plan 中将 setup_network 设为 required_type="usb_net" 或 required=true；若需走 WiFi，请在下方选择 WiFi 供给池。'
                  : '仅本次执行生效。选择 WiFi 供给池后，设备会在初始化阶段按池配置接入 WiFi；不选则跳过（若 Plan 强制要求 WiFi 供给则必须选择）。'}
            </p>
            {networkRequirements?.conflictReason ? (
              <div
                data-testid="network-step-conflict-banner"
                className={cn(ALERT_BOX.destructive, 'mt-2 rounded px-3 py-2 text-xs')}
              >
                {networkRequirements.conflictReason}
              </div>
            ) : (
              <>
                <div className="mt-2 space-y-1.5" role="radiogroup" aria-label="网络供给">
                  <label className="flex items-center gap-2 text-sm">
                    <input
                      type="radio"
                      name="plan-execute-wifi"
                      value=""
                      checked={wifiPoolId == null}
                      onChange={() => onWifiPoolChange(null)}
                    />
                    <span>
                      {networkRequirements?.autoPoollessUsbnet
                        ? 'USB 反向供网（直连 · 宿主自动供网，无需选池）（默认）'
                        : '不连接（默认）'}
                    </span>
                  </label>
                  {wifiPools.map((pool) => {
                    const egress = poolEgressOf(pool.config);
                    const detailText =
                      pool.resource_type === 'usb_net'
                        ? typeof pool.config?.bridge_name === 'string'
                          ? `${pool.config.bridge_name}${typeof pool.config?.subnet_cidr === 'string' ? ` · ${pool.config.subnet_cidr}` : ''}`
                          : null
                        : typeof pool.config?.ssid === 'string' && pool.config.ssid !== pool.name
                          ? pool.config.ssid
                          : null;
                    return (
                      <label key={pool.id} className="flex flex-wrap items-center gap-2 text-sm">
                        <input
                          type="radio"
                          name="plan-execute-wifi"
                          value={pool.id}
                          checked={wifiPoolId === pool.id}
                          onChange={() => onWifiPoolChange(pool.id)}
                        />
                        <span>{pool.name}</span>
                        <span className={cn('rounded px-1.5 py-0.5 text-[11px]', 'bg-primary/10 text-primary')}>
                          {formatNetworkPoolTypeLabel(pool.resource_type)}
                        </span>
                        <span className={cn('rounded px-1.5 py-0.5 text-[11px]', egress === 'vpn' ? 'bg-warning/15 text-warning-text' : 'bg-muted text-muted-foreground')}>
                          {formatNetworkEgressLabel(egress)}
                        </span>
                        {detailText ? (
                          <span className={cn('text-[11px]', TEXT.subtitle)}>({detailText})</span>
                        ) : null}
                      </label>
                    );
                  })}
                </div>
                {wifiPools.length === 0 && networkRequirements?.requiredType !== 'usb_net' ? (
                  <p className={cn('mt-2 text-[11px]', TEXT.subtitle)}>
                    尚未配置符合当前 Plan 约束的网络供给池。需要 WiFi 供网时，请先在「网络供给」页添加 WiFi 资源池。
                  </p>
                ) : null}
              </>
            )}
        </div>

        <div className="rounded-lg border bg-card px-3 py-2.5">
            <label htmlFor="plan-execute-note" className={cn('text-xs font-medium', TEXT.subtitle)}>
              执行备注（选填）
            </label>
            <textarea
              id="plan-execute-note"
              value={note}
              onChange={(event) => onNoteChange(event.target.value.slice(0, 500))}
              rows={2}
              maxLength={500}
              placeholder="记录本次发起目的、批次或关注点"
              className="mt-2 w-full resize-y rounded-md border bg-background px-3 py-2 text-sm outline-none focus-visible:ring-2 focus-visible:ring-ring"
            />
            <div className={cn('mt-1 text-right text-[11px]', TEXT.subtitle)}>{note.length}/500</div>
        </div>
      </div>
  );
}
