import { useEffect, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import {
  AlertTriangle,
  Loader2,
  ShieldCheck,
  RotateCw,
  Server,
  Wifi,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  AlertDialog,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog';
import { api, toApiError } from '@/utils/api';
import { formatTimeLabel } from '@/utils/format';
import { STATUS_CHIP, SURFACE, TEXT } from '@/design-system/tokens';
import { cn } from '@/lib/utils';
import type { HostActiveJob, NetworkSession } from '@/utils/api/types';

interface Props {
  /** When set, the dialog is open and will fetch live `active_jobs` & manual network sessions. */
  hostId: number | string | null;
  onClose: () => void;
  /** Called when user confirms; `abortRunningJobs` is true iff the user
   *  explicitly opted into the abort-then-update path. */
  onConfirm: (
    hostId: number | string,
    opts: { abortRunningJobs: boolean },
  ) => void;
  isHotUpdatePending?: boolean;
  /** Seconds the user should wait before retrying (HOST_ABORT_PENDING 409). */
  retryAfterSeconds?: number;
}

const RETRY_INIT = Symbol('retry-init');
/** #823：abort 收口期快照短轮询间隔（收口完成即停）。 */
const ABORT_POLL_MS = 5000;

function fmtTime(ts?: string | null): string {
  return formatTimeLabel(ts ?? null);
}

function ActiveJobRow({ job }: { job: HostActiveJob }) {
  return (
    <div
      data-testid={`hot-update-active-job-${job.id}`}
      className="grid grid-cols-[60px_1fr_auto_auto] items-center gap-2 border-b px-3 py-1.5 text-xs last:border-b-0"
    >
      <span className={cn('font-mono text-[11px]', TEXT.subtitle)}>#{job.id}</span>
      <span className={cn('truncate font-mono text-[11px]', TEXT.body)}>
        Device #{job.device_id}
        {job.plan_run_id && (
          <span className={cn('ml-2', TEXT.subtle)}>
            · PlanRun #{job.plan_run_id}
          </span>
        )}
      </span>
      <span
        className={cn(
          'rounded px-1.5 py-0.5 text-[11px] font-semibold uppercase tracking-wider',
          job.status === 'RUNNING' ? STATUS_CHIP.warning : STATUS_CHIP.primary,
        )}
      >
        {job.status}
      </span>
      {job.abort_pending ? (
        <span
          data-testid={`hot-update-job-abort-pending-${job.id}`}
          className={cn('rounded px-1.5 py-0.5 text-[11px] font-semibold', STATUS_CHIP.warning)}
        >
          收口中…
        </span>
      ) : (
        <span className={cn('font-mono text-[10.5px]', TEXT.subtle)}>
          {fmtTime(job.started_at)}
        </span>
      )}
    </div>
  );
}

function ManualSessionRow({ session }: { session: NetworkSession }) {
  return (
    <div
      data-testid={`hot-update-manual-session-${session.id}`}
      className="grid grid-cols-[64px_1fr_auto_auto] items-center gap-2 border-b px-3 py-1.5 text-xs last:border-b-0"
    >
      <span className={cn('font-mono text-[11px]', TEXT.subtitle)}>#{session.id}</span>
      <span className={cn('truncate font-mono text-[11px]', TEXT.body)}>
        Device #{session.device_id}
        {session.resource_type ? (
          <span className={cn('ml-2', TEXT.subtle)}>· {session.resource_type}</span>
        ) : null}
      </span>
      <span className={cn('rounded px-1.5 py-0.5 text-[11px] font-semibold uppercase', STATUS_CHIP.warning)}>
        {session.status}
      </span>
      <span className={cn('font-mono text-[10.5px]', TEXT.subtle)}>
        {session.expires_at ? `到期 ${fmtTime(session.expires_at)}` : 'manual'}
      </span>
    </div>
  );
}

export default function HostHotUpdateConfirmDialog({
  hostId,
  onClose,
  onConfirm,
  isHotUpdatePending = false,
  retryAfterSeconds,
}: Props) {
  const [abortChecked, setAbortChecked] = useState(false);
  const [countdown, setCountdown] = useState(0);
  const [prevHostId, setPrevHostId] = useState(hostId);
  if (prevHostId !== hostId) {
    setPrevHostId(hostId);
    setAbortChecked(false);
  }
  const retry = retryAfterSeconds ?? null;
  const [prevRetryAfter, setPrevRetryAfter] = useState<number | null | symbol>(RETRY_INIT);
  if (prevRetryAfter !== retry) {
    setPrevRetryAfter(retry);
    setCountdown(retry && retry > 0 ? retry : 0);
  }

  // Live countdown for retry_after_seconds
  useEffect(() => {
    if (!retryAfterSeconds || retryAfterSeconds <= 0) return;
    const t = setInterval(() => {
      setCountdown((n) => {
        const next = n - 1;
        if (next <= 0) clearInterval(t);
        return Math.max(0, next);
      });
    }, 1000);
    return () => clearInterval(t);
  }, [retryAfterSeconds]);

  // Always fetch the live host snapshot when the dialog opens — the host list
  // payload doesn't include the per-host `active_jobs` array, so we must hit
  // GET /hosts/{id}.  We disable caching on this query so re-opening the
  // dialog always reflects the latest state.
  const detailQ = useQuery({
    queryKey: ['host-detail', hostId],
    queryFn: () => api.hosts.getDetail(hostId!),
    enabled: hostId != null,
    staleTime: 0,
    refetchOnMount: 'always',
    // #823：abort 收口期间快照会过期（active_jobs.abort_pending 长期为真 → 确认按钮
    // 永久 disabled）；倒计时或收口中按 5s 短轮询推进，收口完成即停。
    refetchInterval: (query) => {
      const d = query.state.data;
      const pending =
        (d?.active_job_count ?? 0) > 0 && (d?.active_jobs ?? []).every((j) => j.abort_pending);
      return pending || countdown > 0 ? ABORT_POLL_MS : false;
    },
  });

  const canCheckManualSessions =
    hostId != null && typeof api.networkSupply?.listSessions === 'function';

  // ADR-0071 §4.2–4.3：预检未释放 source="manual" 设备供网会话，存在即阻塞提示（避免先 abort Job 后仍被拒）。
  const manualSessionsQ = useQuery({
    queryKey: ['host-manual-network-sessions', hostId],
    queryFn: async () => {
      try {
        const rows = await api.networkSupply.listSessions({
          host_id: String(hostId!),
          source: 'manual',
        });
        return (rows ?? []).filter((s) => s.status !== 'RELEASED');
      } catch {
        return [] as NetworkSession[];
      }
    },
    enabled: canCheckManualSessions,
    staleTime: 0,
    refetchOnMount: 'always',
  });

  const open = hostId != null;
  const isCheckingPrecheck =
    detailQ.isLoading || (canCheckManualSessions && manualSessionsQ.isLoading);
  const detail = detailQ.data;
  const activeCount = detail?.active_job_count ?? 0;
  const hasActive = activeCount > 0;
  const manualSessions = manualSessionsQ.data ?? [];
  const hasManualSessions = manualSessions.length > 0;

  const capabilityItems = detail?.capabilities ? Object.values(detail.capabilities) : [];
  const pendingCapabilities = capabilityItems.filter(
    (c) =>
      (c.target_state === 'enabled' && !c.ready) ||
      (c.target_state === 'disabled' && c.convergence_stage !== 'disabled_by_policy') ||
      c.convergence_stage === 'conflict' ||
      c.convergence_stage === 'blocked' ||
      c.convergence_stage === 'failed',
  );

  // v3: abort 收口中 — 所有 active job 均已标记 abort_requested (abort reaper 待收割).
  const allAbortPending = hasActive && (detail?.active_jobs ?? []).every((j) => j.abort_pending);

  const confirmDisabled =
    isCheckingPrecheck ||
    isHotUpdatePending ||
    allAbortPending ||
    hasManualSessions ||
    (hasActive && !abortChecked);

  const handleConfirm = () => {
    if (!hostId || hasManualSessions) return;
    onConfirm(hostId, { abortRunningJobs: hasActive && abortChecked });
  };

  return (
    <AlertDialog open={open} onOpenChange={(o) => !o && onClose()}>
      <AlertDialogContent
        data-testid="host-hot-update-dialog"
        className="max-w-lg"
      >
        <AlertDialogHeader>
          <AlertDialogTitle className="flex items-center gap-2">
            <RotateCw className="h-4 w-4" />
            热更新主机 {hostId != null ? `#${hostId}` : ''}
          </AlertDialogTitle>
          <AlertDialogDescription>
            将同步最新代码到 Agent 并按主机策略评估/收敛能力前置；必要时会重启服务并中断当前 Agent 进程。
          </AlertDialogDescription>
        </AlertDialogHeader>

        {/* Active-jobs & manual-session precheck section */}
        <section className={cn('space-y-2 rounded-lg border border-border p-3', SURFACE.subtle)}>
          {isCheckingPrecheck ? (
            <div
              data-testid="host-detail-loading"
              className={cn('flex items-center justify-center py-4 text-xs', TEXT.subtitle)}
            >
              <Loader2 className="mr-2 h-3.5 w-3.5 animate-spin" /> 拉取活跃 Job 与供网会话…
            </div>
          ) : detailQ.isError ? (
            <div className={cn('flex items-center gap-2 rounded border-l-4 px-3 py-2 text-xs', 'border-destructive bg-destructive/10 text-destructive-text')}>
              <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
              {detailQ.error ? toApiError(detailQ.error).message : '拉取主机失败'}
            </div>
          ) : (
            <>
              {hasManualSessions ? (
                <>
                  <div
                    data-testid="host-manual-sessions-banner"
                    className={cn('flex items-start gap-2 rounded border-l-4 px-3 py-2 text-xs', 'border-destructive bg-destructive/10 text-destructive-text')}
                  >
                    <Wifi className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                    <span>
                      存在{' '}
                      <b data-testid="host-manual-session-count" className="font-mono">
                        {manualSessions.length}
                      </b>{' '}
                      个未释放手动供网会话（<code className="font-mono">source=manual</code>
                      ）— 控制面将拒绝热更新与能力收敛（含{' '}
                      <code className="font-mono">abort_running_jobs</code>
                      ），请先在设备页释放占用会话。
                    </span>
                  </div>
                  <div className="rounded-md border border-border bg-card">
                    <div className={cn('flex items-center gap-2 border-b px-3 py-1.5 text-[11px] font-semibold uppercase tracking-wider', SURFACE.subtle, TEXT.subtitle)}>
                      <Wifi className="h-3 w-3" /> 阻塞热更新的手动供网会话
                    </div>
                    <div className="max-h-32 overflow-y-auto">
                      {manualSessions.map((s) => (
                        <ManualSessionRow key={s.id} session={s} />
                      ))}
                    </div>
                  </div>
                </>
              ) : null}

              {!hasActive && !hasManualSessions ? (
                <div
                  data-testid="host-no-active-jobs"
                  className={cn('flex items-center gap-2 rounded border-l-4 px-3 py-2 text-xs', 'border-success bg-success/10 text-success-text')}
                >
                  <ShieldCheck className="h-3.5 w-3.5 shrink-0" />
                  该主机当前无活跃 Job 与手动供网会话，可直接执行热更新
                </div>
              ) : null}

              {hasActive && allAbortPending ? (
                <>
                  <div
                    data-testid="host-abort-draining-banner"
                    className={cn('flex items-center gap-2 rounded border-l-4 px-3 py-2 text-xs', 'border-warning bg-warning/10 text-warning-text')}
                  >
                    <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin" />
                    <span>
                      Abort 收口中 —{' '}
                      <b
                        data-testid="host-active-job-count"
                        className="font-mono"
                      >
                        {activeCount}
                      </b>{' '}
                      个 Job 正在退出{countdown > 0 ? (
                        <span data-testid="host-retry-after">
                          , 预计 <b className="font-mono">{countdown}</b> 秒后可重试
                        </span>
                      ) : ', 请稍后重试'}
                    </span>
                  </div>

                  <div className="rounded-md border border-border bg-card">
                    <div className={cn('flex items-center gap-2 border-b px-3 py-1.5 text-[11px] font-semibold uppercase tracking-wider', SURFACE.subtle, TEXT.subtitle)}>
                      <Server className="h-3 w-3" /> 收口中的 Job
                    </div>
                    <div className="max-h-40 overflow-y-auto">
                      {detail?.active_jobs?.map((j) => (
                        <ActiveJobRow key={j.id} job={j} />
                      ))}
                    </div>
                  </div>
                </>
              ) : hasActive ? (
                <>
                  <div className={cn('flex items-center gap-2 rounded border-l-4 px-3 py-2 text-xs', 'border-warning bg-warning/10 text-warning-text')}>
                    <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                    <span>
                      该主机仍有{' '}
                      <b
                        data-testid="host-active-job-count"
                        className="font-mono"
                      >
                        {activeCount}
                      </b>{' '}
                      个活跃 Job — 默认拒绝热更新(避免破坏运行中的测试)
                    </span>
                  </div>

                  <div className="rounded-md border border-border bg-card">
                    <div className={cn('flex items-center gap-2 border-b px-3 py-1.5 text-[11px] font-semibold uppercase tracking-wider', SURFACE.subtle, TEXT.subtitle)}>
                      <Server className="h-3 w-3" /> 受影响 Job
                    </div>
                    <div className="max-h-40 overflow-y-auto">
                      {detail?.active_jobs?.map((j) => (
                        <ActiveJobRow key={j.id} job={j} />
                      ))}
                    </div>
                  </div>

                  {!hasManualSessions ? (
                    <label
                      data-testid="host-hot-update-abort-toggle-label"
                      className={cn('flex cursor-pointer items-start gap-2 rounded border-l-4 px-3 py-2 text-xs', 'border-destructive bg-destructive/10 text-destructive-text')}
                    >
                      <input
                        type="checkbox"
                        data-testid="host-hot-update-abort-toggle"
                        checked={abortChecked}
                        onChange={(e) => setAbortChecked(e.target.checked)}
                        className="mt-0.5 h-3.5 w-3.5 cursor-pointer accent-destructive"
                      />
                      <span>
                        我已知悉:确认后将先 abort 上述 {activeCount} 个 Job
                        (释放设备租约、Agent 自然退出 ≤45s),然后执行热更新。
                        <span className="block text-[10.5px] opacity-90">
                          所有受影响的 PlanRun 会被标记为
                          <b className="font-mono">FAILED</b> /{' '}
                          <b className="font-mono">DEGRADED</b>。
                        </span>
                      </span>
                    </label>
                  ) : null}
                </>
              ) : null}

              {pendingCapabilities.length > 0 ? (
                <div
                  data-testid="host-hot-update-capability-preview"
                  className={cn('rounded border border-border bg-card px-3 py-2 text-xs', TEXT.body)}
                >
                  <div className="font-medium">关联能力前置状态</div>
                  <div className="mt-1 flex flex-wrap gap-1.5">
                    {pendingCapabilities.map((c) => (
                      <span
                        key={c.capability_id}
                        className={cn(
                          'rounded px-1.5 py-0.5 font-mono text-[11px]',
                          c.convergence_stage === 'conflict' || c.convergence_stage === 'blocked'
                            ? STATUS_CHIP.destructive
                            : STATUS_CHIP.warning,
                        )}
                      >
                        {c.capability_id}: {c.target_state}/{c.convergence_stage}
                        {c.missing_count > 0 ? ` (缺${c.missing_count})` : ''}
                      </span>
                    ))}
                  </div>
                </div>
              ) : null}
            </>
          )}
        </section>

        <AlertDialogFooter>
          <Button
            variant="outline"
            data-testid="host-hot-update-cancel"
            onClick={onClose}
          >
            取消
          </Button>
          <Button
            data-testid="host-hot-update-confirm"
            variant={hasActive && abortChecked && !hasManualSessions ? 'destructive' : 'default'}
            disabled={confirmDisabled}
            onClick={handleConfirm}
          >
            {isHotUpdatePending && (
              <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />
            )}
            {hasManualSessions
              ? '手动供网会话阻塞中'
              : allAbortPending
                ? 'Abort 收口中…'
                : hasActive && abortChecked
                  ? '中止 Job 并热更新'
                  : hasActive
                    ? '需先勾选确认'
                    : '执行热更新'}
          </Button>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}
