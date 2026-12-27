import { useState } from 'react';
import { buttonVariants } from '@/components/ui/button';
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog';
import { TEXT } from '@/design-system/tokens';
import { cn } from '@/lib/utils';
import type { PlanRun } from '@/utils/api/types';
import { planRunOffersForceAbort } from './planRunAbortFeedback';
import { V2AbortDialogContent } from './V2AbortDialogContent';

export interface PlanRunAbortPayload {
  reason: string;
  force?: boolean;
}

interface Props {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  run: PlanRun | undefined;
  onConfirm: (payload: PlanRunAbortPayload) => void;
  /** 覆盖默认 testid 前缀（列表行可传 runId）。 */
  testIdPrefix?: string;
}

/**
 * 普通中止 + finishing 场景下的 force=true 二次确认（ADR-0065 D2.7 / #4206 U7）。
 *
 * force 第二步与首阶段「强制立即中断…」按钮结构隔离：须勾选风险确认后，
 * 才启用位于独立确认区的「确认强制立即中断」，防止同坐标连击误提交。
 */
function V1PlanRunAbortDialog({
  open,
  onOpenChange,
  run,
  onConfirm,
  testIdPrefix = 'plan-run-abort',
}: Props) {
  const [reason, setReason] = useState('');
  const [forceStep, setForceStep] = useState(false);
  const [forceAck, setForceAck] = useState(false);
  const offerForce = planRunOffersForceAbort(run);

  const resetAndClose = (next: boolean) => {
    if (!next) {
      setForceStep(false);
      setForceAck(false);
      setReason('');
    }
    onOpenChange(next);
  };

  const submit = (force: boolean) => {
    if (force && !forceAck) return;
    const payload: PlanRunAbortPayload = {
      reason: reason.trim() || 'aborted_by_user',
      ...(force ? { force: true } : {}),
    };
    resetAndClose(false);
    onConfirm(payload);
  };

  return (
    <AlertDialog open={open} onOpenChange={resetAndClose}>
      <AlertDialogContent data-testid={`${testIdPrefix}-dialog`}>
        <AlertDialogHeader>
          <AlertDialogTitle>
            {forceStep ? '确认强制立即中断？' : '确认中止 PlanRun?'}
          </AlertDialogTitle>
          <AlertDialogDescription asChild>
            <div className="space-y-2 text-sm text-muted-foreground">
              {forceStep ? (
                <>
                  <p data-testid={`${testIdPrefix}-force-warning`}>
                    强制立即中断（force=true）会跳过刷机临界区与解除收尾保护，可能导致设备滞留
                    下载态、变砖，并产生 flash_integrity 人工核验欠账（需复位与隔离恢复）。
                    此操作不可撤销。
                  </p>
                  {offerForce && (run?.finishing_kind_counts?.atomic_commit ?? 0) > 0 && (
                    <p className="font-medium text-destructive">
                      当前仍有 {run?.finishing_kind_counts?.atomic_commit} 台设备处于刷机临界区保护中。
                    </p>
                  )}
                </>
              ) : (
                <>
                  <p>
                    PENDING Job 将直接标记为 ABORTED；运行中 Job 会收到中止请求，并在 Agent
                    确认执行进程停止后释放租约。操作不可撤销。
                  </p>
                  {offerForce && (
                    <p data-testid={`${testIdPrefix}-finishing-hint`} className="text-warning">
                      当前存在收尾中（finishing）设备。默认普通中止会等待临界区闭环；
                      如需跳过保护，请使用「强制立即中断」。
                    </p>
                  )}
                </>
              )}
            </div>
          </AlertDialogDescription>
        </AlertDialogHeader>
        <div className="space-y-2">
          <label htmlFor={`${testIdPrefix}-reason`} className={cn('block text-sm font-medium', TEXT.heading)}>
            中止原因（可选）
          </label>
          <input
            id={`${testIdPrefix}-reason`}
            type="text"
            value={reason}
            onChange={(e) => setReason(e.target.value)}
            placeholder="例如：资源池整改"
            className="w-full rounded-md border border-border px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-destructive/30"
          />
        </div>

        {forceStep && (
          <div
            data-testid={`${testIdPrefix}-force-ack-block`}
            className="mt-1 space-y-3 rounded-md border border-destructive/40 bg-destructive/5 p-3"
          >
            <button
              type="button"
              data-testid={`${testIdPrefix}-force-back`}
              className={cn('text-xs underline-offset-2 hover:underline', TEXT.subtitle)}
              onClick={() => {
                setForceStep(false);
                setForceAck(false);
              }}
            >
              ← 返回普通中止
            </button>
            <label
              htmlFor={`${testIdPrefix}-force-ack`}
              className={cn('flex cursor-pointer items-start gap-2 text-sm', TEXT.heading)}
            >
              <input
                id={`${testIdPrefix}-force-ack`}
                type="checkbox"
                data-testid={`${testIdPrefix}-force-ack`}
                checked={forceAck}
                onChange={(e) => setForceAck(e.target.checked)}
                className="mt-0.5 h-4 w-4 shrink-0"
              />
              <span>
                我已理解硬件变砖风险与 flash_integrity 人工核验欠账，仍要强制立即中断。
              </span>
            </label>
            {/* 确认按钮放在独立确认区右侧，远离首阶段 force-open 的 footer 右下角坐标 */}
            <div className="flex justify-start pt-1">
              <AlertDialogAction
                data-testid={`${testIdPrefix}-force-confirm`}
                disabled={!forceAck}
                onClick={(e) => {
                  e.preventDefault();
                  submit(true);
                }}
                className={cn(
                  buttonVariants({ variant: 'destructive' }),
                  !forceAck && 'pointer-events-none opacity-50',
                )}
              >
                确认强制立即中断
              </AlertDialogAction>
            </div>
          </div>
        )}

        <AlertDialogFooter className="flex-col gap-2 sm:flex-row sm:justify-end">
          <AlertDialogCancel data-testid={`${testIdPrefix}-cancel`}>取消</AlertDialogCancel>
          {!forceStep && (
            <AlertDialogAction
              data-testid={`${testIdPrefix}-confirm`}
              onClick={(e) => {
                e.preventDefault();
                submit(false);
              }}
              className={cn(buttonVariants({ variant: 'destructive' }))}
            >
              确认中止
            </AlertDialogAction>
          )}
          {offerForce && !forceStep && (
            <button
              type="button"
              data-testid={`${testIdPrefix}-force-open`}
              className={cn(buttonVariants({ variant: 'outline' }), 'border-destructive text-destructive')}
              onClick={() => {
                setForceAck(false);
                setForceStep(true);
              }}
            >
              强制立即中断…
            </button>
          )}
          {/* forceStep 时 footer 右侧刻意留空，避免原 force-open 坐标落入可提交控件 */}
          {forceStep && (
            <div
              data-testid={`${testIdPrefix}-force-open-slot-spacer`}
              aria-hidden
              className="invisible h-9 min-w-[8.5rem] select-none sm:inline-flex"
            />
          )}
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}

/**
 * #4576 §1 I6 / §3 U3：按 `run_context.execution_engine` 零 N+1 分流。
 *
 * - 纯 V1（无标记或 `execution_engine === 'v1'`）：保持既有 ADR-0065 finishing 弹窗逻辑不变；
 * - V2（`execution_engine === 'v2'`）：挂载独立三档分级强停内容 `V2AbortDialogContent`，
 *   自动覆盖 `PlanRunHero` 与 `PlanRunListPage` 两处调用点。
 */
export function PlanRunAbortDialog(props: Props) {
  const engine = String(props.run?.run_context?.execution_engine ?? '').trim().toLowerCase();
  if (props.run && engine === 'v2') {
    return (
      <V2AbortDialogContent
        open={props.open}
        onOpenChange={props.onOpenChange}
        run={props.run}
        testIdPrefix={`${props.testIdPrefix ?? 'plan-run-abort'}-v2`}
      />
    );
  }
  return <V1PlanRunAbortDialog {...props} />;
}
