import type { PlanRun, PlanRunAbortResult } from '@/utils/api/types';

/** 存在 finishing（含 atomic_commit）时，中止入口必须提供 force=true 二次确认。 */
export function planRunOffersForceAbort(run: PlanRun | undefined | null): boolean {
  if (!run) return false;
  if (run.ui_status === 'finishing') return true;
  const counts = run.finishing_kind_counts;
  if (!counts) return false;
  return Object.values(counts).some((n) => typeof n === 'number' && n > 0);
}

export type AbortFeedbackTone = 'success' | 'warning' | 'info';

export interface AbortFeedback {
  tone: AbortFeedbackTone;
  message: string;
}

/**
 * 将 abort 回执翻译为可见反馈（D2.6 / D5.8）。
 * force_unsupported_hosts 非空时不得宣称强杀成功。
 */
export function describePlanRunAbortResult(
  data: PlanRunAbortResult,
  opts?: { forceRequested?: boolean },
): AbortFeedback {
  const parts: string[] = [`PlanRun 中止已发起 — 状态: ${data.status}`];

  if (data.already_terminal) {
    parts.push('部分 Job 已处于终态（already_terminal），未覆写既有终态');
  }
  if (data.force_requested_before_complete_settled) {
    parts.push(
      '强制中止到达前 Job 已合法 complete（force_requested_before_complete_settled）',
    );
  }

  const unsupported = data.force_unsupported_hosts ?? [];
  if (unsupported.length > 0) {
    parts.push(
      `以下旧版 Agent 主机不支持 force 强杀，已继续下发普通兼容中止（未强杀成功）：${unsupported.join(', ')}`,
    );
    return { tone: 'warning', message: parts.join('。') };
  }

  if (opts?.forceRequested) {
    parts.push('已请求强制立即中断（force=true）');
  }

  return { tone: 'success', message: parts.join('。') };
}
