import { useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { ShieldAlert } from 'lucide-react';
import { useToast } from '@/hooks/useToast';
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog';
import { buttonVariants } from '@/components/ui/button';
import { ALERT_BOX, FORM, TEXT } from '@/design-system/tokens';
import { cn } from '@/lib/utils';
import { v2Api, type V2AbortPlanRunOut } from '@/utils/api/v2Client';
import { planRunKeys, v2Keys } from '@/utils/api/queryKeys';
import type { PlanRun } from '@/utils/api/types';
import { isPlanRunTerminal } from './planRunStatus';

/**
 * V2-S4 U3：V2 PlanRun 三档分级强停弹窗内容（#4576 §1 I3/I6、#4574）。
 *
 * - 由 `PlanRunAbortDialog` 按 `run_context.execution_engine === 'v2'` 分流挂载，
 *   同时覆盖 `PlanRunHero` 与 `PlanRunListPage` 两处调用点（零 N+1 查询）；
 * - 直调 `v2Api.planRuns.abort`，成功后失效 `v2Keys.planRunLiveState`、
 *   `planRunKeys.detail` 与 `['plan-runs-list']`；
 * - 三档：普通优雅中止（force=false）／默认强停（force=true, skip_disarm=false，
 *   保 ≤30s 5A 解除后跳 5B 收取）／高危强杀（force=true, skip_disarm=true，
 *   需显式二次强确认并警告转 MAINTENANCE 欠账）。
 */
export interface V2AbortDialogContentProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  run: PlanRun;
  /** 覆盖默认 testid 前缀（列表行可传 runId）。 */
  testIdPrefix?: string;
}

type AbortTier = 'graceful' | 'force' | 'kill';

const ABORT_STATUS_LABEL: Record<string, string> = {
  QUEUED: '排队中',
  PRECHECK: '前置检查中',
  RUNNING: '运行中',
  ABORTING: '中止中',
  SUCCESS: '成功',
  PARTIAL_SUCCESS: '部分成功',
  FAILED: '失败',
  CANCELED: '已取消',
  ABORTED: '已中止',
};

function describeAbortResult(result: V2AbortPlanRunOut): string {
  const parts: string[] = [
    `V2 PlanRun 中止已受理（状态：${ABORT_STATUS_LABEL[result.status] ?? '已更新'}）`,
  ];
  const aborted = result.aborted_jobs?.length ?? 0;
  const requested = result.abort_requested_jobs?.length ?? 0;
  const skipped = result.skipped_jobs?.length ?? 0;
  if (aborted > 0) parts.push(`未发布作业直接中止 ${aborted} 个`);
  if (requested > 0) parts.push(`已派发作业请求中止 ${requested} 个`);
  if (result.commands_published > 0) parts.push(`已下发中止指令 ${result.commands_published} 条`);
  if (result.commands_failed > 0) parts.push(`中止指令下发失败 ${result.commands_failed} 条`);
  if (skipped > 0) parts.push(`跳过 ${skipped} 个（已终态或无活跃租约）`);
  if (result.delivery_error) parts.push(`投递异常：${result.delivery_error}`);
  return parts.join('；');
}

export function V2AbortDialogContent({
  open,
  onOpenChange,
  run,
  testIdPrefix = 'v2-abort',
}: V2AbortDialogContentProps) {
  const queryClient = useQueryClient();
  const toast = useToast();
  const [reason, setReason] = useState('');
  const [killStep, setKillStep] = useState(false);
  const [killAck, setKillAck] = useState(false);
  const [pendingTier, setPendingTier] = useState<AbortTier | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const terminal = isPlanRunTerminal(run.status);
  const busy = pendingTier !== null;

  const resetState = () => {
    setReason('');
    setKillStep(false);
    setKillAck(false);
    setPendingTier(null);
    setErrorMessage(null);
  };

  const handleOpenChange = (next: boolean) => {
    // 请求进行中禁止通过 Escape / 取消按钮关闭并清零 pendingTier，避免重开后重复提交。
    if (!next && busy) return;
    if (!next) resetState();
    onOpenChange(next);
  };

  const submit = async (tier: AbortTier) => {
    if (tier === 'kill' && !killAck) return;
    if (busy || terminal) return;
    setPendingTier(tier);
    setErrorMessage(null);
    try {
      const result = await v2Api.planRuns.abort(run.id, {
        reason: reason.trim() || 'aborted_by_user',
        force: tier !== 'graceful',
        skip_disarm: tier === 'kill',
        disarm_timeout_seconds: 30,
      });
      queryClient.invalidateQueries({ queryKey: v2Keys.planRunLiveState(run.id) });
      queryClient.invalidateQueries({ queryKey: planRunKeys.detail(run.id) });
      queryClient.invalidateQueries({ queryKey: ['plan-runs-list'] });
      const message = describeAbortResult(result);
      if (result.commands_failed > 0 || result.delivery_error) {
        toast.error(message);
      } else if ((result.skipped_jobs?.length ?? 0) > 0) {
        toast.info(message);
      } else {
        toast.success(message);
      }
      resetState();
      onOpenChange(false);
    } catch (err: unknown) {
      const message = err instanceof Error ? err.message : String(err);
      setErrorMessage(message);
      setPendingTier(null);
    }
  };

  return (
    <AlertDialog open={open} onOpenChange={handleOpenChange}>
      <AlertDialogContent
        data-testid={`${testIdPrefix}-dialog`}
        className="max-w-xl"
        onEscapeKeyDown={(event) => {
          if (busy) event.preventDefault();
        }}
      >
        <AlertDialogHeader>
          <AlertDialogTitle>V2 PlanRun 分级强停</AlertDialogTitle>
          <AlertDialogDescription asChild>
            <div className="space-y-2 text-sm text-muted-foreground">
              <p>
                当前运行由 V2 六阶段引擎驱动。请选择中止档位：已派发作业经 Agent
                确认停止并归还租约，未发布作业直接收敛；操作不可撤销。
              </p>
              {terminal && (
                <p
                  data-testid={`${testIdPrefix}-terminal-note`}
                  className="font-medium text-muted-foreground"
                >
                  当前 PlanRun 已处于终态，无需再发起中止。
                </p>
              )}
            </div>
          </AlertDialogDescription>
        </AlertDialogHeader>

        <div className="space-y-2">
          <label
            htmlFor={`${testIdPrefix}-reason`}
            className={cn('block text-sm font-medium', TEXT.heading)}
          >
            中止原因（可选）
          </label>
          <input
            id={`${testIdPrefix}-reason`}
            data-testid={`${testIdPrefix}-reason`}
            type="text"
            value={reason}
            onChange={(event) => setReason(event.target.value)}
            placeholder="例如：资源池整改"
            className={FORM.input}
          />
        </div>

        {errorMessage && (
          <div
            role="alert"
            data-testid={`${testIdPrefix}-error`}
            className={cn('rounded-md px-3 py-2 text-xs', ALERT_BOX.destructive)}
          >
            中止失败：{errorMessage}
          </div>
        )}

        <div className="space-y-2">
          {/* 档位 1：普通优雅中止 */}
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border p-3">
            <div className="min-w-0 space-y-0.5">
              <div className={cn('text-sm font-medium', TEXT.heading)}>普通优雅中止</div>
              <p className={cn('text-xs', TEXT.subtitle)}>
                force=false · skip_disarm=false：按常规路径中止并完成 5A 解除与租约归还。
              </p>
            </div>
            <button
              type="button"
              data-testid={`${testIdPrefix}-graceful`}
              disabled={busy || terminal}
              onClick={() => void submit('graceful')}
              className={cn(
                buttonVariants({ variant: 'outline', size: 'sm' }),
                (busy || terminal) && 'pointer-events-none opacity-50',
              )}
            >
              {pendingTier === 'graceful' ? '提交中…' : '优雅中止'}
            </button>
          </div>

          {/* 档位 2：默认强停（保留 ≤30s 解除窗口，避免 5A 解除欠账） */}
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-warning/40 bg-warning/5 p-3">
            <div className="min-w-0 space-y-0.5">
              <div className={cn('text-sm font-medium', TEXT.heading)}>默认强停</div>
              <p className={cn('text-xs', TEXT.subtitle)}>
                force=true · skip_disarm=false：保留 ≤30s 的 5A 解除窗口，随后跳 5B 收取，
                尽量不遗留解除欠账。
              </p>
            </div>
            <button
              type="button"
              data-testid={`${testIdPrefix}-force`}
              disabled={busy || terminal}
              onClick={() => void submit('force')}
              className={cn(
                buttonVariants({ variant: 'outline', size: 'sm' }),
                'border-warning text-warning-text',
                (busy || terminal) && 'pointer-events-none opacity-50',
              )}
            >
              {pendingTier === 'force' ? '提交中…' : '默认强停'}
            </button>
          </div>

          {/* 档位 3：高危强杀（需显式二次强确认） */}
          <div className="rounded-md border border-destructive/40 bg-destructive/5 p-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="min-w-0 space-y-0.5">
                <div className={cn('text-sm font-medium', TEXT.destructive)}>高危强杀</div>
                <p className={cn('text-xs', TEXT.subtitle)}>
                  force=true · skip_disarm=true：跳过 5A 解除，可能导致设备转入
                  MAINTENANCE 欠账。
                </p>
              </div>
              <button
                type="button"
                data-testid={`${testIdPrefix}-kill-open`}
                disabled={busy || terminal}
                onClick={() => {
                  setKillAck(false);
                  setKillStep(true);
                }}
                className={cn(
                  buttonVariants({ variant: 'outline', size: 'sm' }),
                  'border-destructive text-destructive-text',
                  (busy || terminal) && 'pointer-events-none opacity-50',
                )}
              >
                高危强杀…
              </button>
            </div>
            {killStep && (
              <div
                data-testid={`${testIdPrefix}-kill-ack-block`}
                className="mt-3 space-y-2 rounded-md border border-destructive/40 bg-background p-3"
              >
                <p
                  data-testid={`${testIdPrefix}-kill-warning`}
                  className={cn('flex items-start gap-1.5 text-xs', TEXT.destructive)}
                >
                  <ShieldAlert className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                  <span>
                    高危警告：skip_disarm=true 将跳过 5A 设备解除，设备可能转为
                    MAINTENANCE 欠账并需人工归还与核验；此操作不可撤销。
                  </span>
                </p>
                <label
                  htmlFor={`${testIdPrefix}-kill-ack`}
                  className={cn('flex cursor-pointer items-start gap-2 text-sm', TEXT.heading)}
                >
                  <input
                    id={`${testIdPrefix}-kill-ack`}
                    type="checkbox"
                    data-testid={`${testIdPrefix}-kill-ack`}
                    checked={killAck}
                    onChange={(event) => setKillAck(event.target.checked)}
                    className="mt-0.5 h-4 w-4 shrink-0"
                  />
                  <span>
                    我已理解 MAINTENANCE 欠账风险，仍要执行高危强杀（skip_disarm=true）。
                  </span>
                </label>
                <div className="flex flex-wrap items-center gap-3 pt-1">
                  <button
                    type="button"
                    data-testid={`${testIdPrefix}-kill-back`}
                    className={cn('text-xs underline-offset-2 hover:underline', TEXT.subtitle)}
                    onClick={() => {
                      setKillStep(false);
                      setKillAck(false);
                    }}
                  >
                    ← 取消高危强杀
                  </button>
                  <button
                    type="button"
                    data-testid={`${testIdPrefix}-kill-confirm`}
                    disabled={!killAck || busy || terminal}
                    onClick={() => void submit('kill')}
                    className={cn(
                      buttonVariants({ variant: 'destructive', size: 'sm' }),
                      (!killAck || busy || terminal) && 'pointer-events-none opacity-50',
                    )}
                  >
                    {pendingTier === 'kill' ? '提交中…' : '确认高危强杀'}
                  </button>
                </div>
              </div>
            )}
          </div>
        </div>

        <AlertDialogFooter>
          <AlertDialogCancel
            data-testid={`${testIdPrefix}-cancel`}
            disabled={busy}
            onClick={(event) => {
              if (busy) event.preventDefault();
            }}
          >
            取消
          </AlertDialogCancel>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}
