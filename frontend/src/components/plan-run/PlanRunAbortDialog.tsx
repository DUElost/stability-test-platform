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
 */
export function PlanRunAbortDialog({
  open,
  onOpenChange,
  run,
  onConfirm,
  testIdPrefix = 'plan-run-abort',
}: Props) {
  const [reason, setReason] = useState('');
  const [forceStep, setForceStep] = useState(false);
  const offerForce = planRunOffersForceAbort(run);

  const resetAndClose = (next: boolean) => {
    if (!next) {
      setForceStep(false);
      setReason('');
    }
    onOpenChange(next);
  };

  const submit = (force: boolean) => {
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
              onClick={() => setForceStep(true)}
            >
              强制立即中断…
            </button>
          )}
          {forceStep && (
            <AlertDialogAction
              data-testid={`${testIdPrefix}-force-confirm`}
              onClick={(e) => {
                e.preventDefault();
                submit(true);
              }}
              className={cn(buttonVariants({ variant: 'destructive' }))}
            >
              确认强制立即中断
            </AlertDialogAction>
          )}
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}
