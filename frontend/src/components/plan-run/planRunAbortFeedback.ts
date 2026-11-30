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

function hasNoNewAbortAction(data: PlanRunAbortResult): boolean {
  return (
    (data.aborted_jobs?.length ?? 0) === 0 &&
    (data.abort_requested_jobs?.length ?? 0) === 0
  );
}

/**
 * 将 abort 回执翻译为可见反馈（D2.6 / D5.8）。
 * - 零新增动作不得宣称「中止已发起 / 已请求强制中断」；
 * - force_unsupported_hosts 非空时不得宣称全部强杀成功；
 * - 混合主机 force 请求须同时保留「支持主机已 force」与「旧主机兼容中止」事实。
 */
export function describePlanRunAbortResult(
  data: PlanRunAbortResult,
  opts?: { forceRequested?: boolean },
): AbortFeedback {
  const noNewAction = hasNoNewAbortAction(data);
  const unsupported = data.force_unsupported_hosts ?? [];
  const parts: string[] = [];

  if (noNewAction) {
    parts.push(
      `本次无新增 Job 中止（全部或命中 Job 已处于终态）— 状态: ${data.status}`,
    );
  } else {
    parts.push(`PlanRun 中止已发起 — 状态: ${data.status}`);
  }

  if (data.already_terminal && !noNewAction) {
    parts.push('部分 Job 已处于终态（already_terminal），未覆写既有终态');
  } else if (data.already_terminal && noNewAction) {
    parts.push('already_terminal');
  }

  if (data.force_requested_before_complete_settled) {
    parts.push(
      '强制中止到达前 Job 已合法 complete（force_requested_before_complete_settled）',
    );
  }

  if (unsupported.length > 0) {
    if (opts?.forceRequested) {
      parts.push(
        `支持 force 的主机已发起强制立即中断（force=true）；以下旧版 Agent 主机不支持 force，已继续下发普通兼容中止（未强杀成功）：${unsupported.join(', ')}`,
      );
    } else {
      parts.push(
        `以下旧版 Agent 主机不支持 force 强杀，已继续下发普通兼容中止（未强杀成功）：${unsupported.join(', ')}`,
      );
    }
    return { tone: 'warning', message: parts.join('。') };
  }

  // 零新增动作时不得机械宣称「已请求强制立即中断」
  if (opts?.forceRequested && !noNewAction) {
    parts.push('已请求强制立即中断（force=true）');
  }

  return {
    tone: noNewAction ? 'info' : 'success',
    message: parts.join('。'),
  };
}
