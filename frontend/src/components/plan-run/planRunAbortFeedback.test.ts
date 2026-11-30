import { describe, expect, it } from 'vitest';
import {
  describePlanRunAbortResult,
  planRunOffersForceAbort,
} from './planRunAbortFeedback';
import type { PlanRun, PlanRunAbortResult } from '@/utils/api/types';

function baseRun(overrides: Partial<PlanRun> = {}): PlanRun {
  return {
    id: 1,
    plan_id: 2,
    status: 'RUNNING',
    run_type: 'MANUAL',
    started_at: '2026-11-30T00:00:00Z',
    ...overrides,
  };
}

describe('planRunOffersForceAbort', () => {
  it('is true when ui_status is finishing', () => {
    expect(planRunOffersForceAbort(baseRun({ ui_status: 'finishing' }))).toBe(true);
  });

  it('is true when finishing_kind_counts has positive members', () => {
    expect(
      planRunOffersForceAbort(
        baseRun({
          ui_status: 'running',
          finishing_kind_counts: { atomic_commit: 2 },
        }),
      ),
    ).toBe(true);
  });

  it('is false for plain running without finishing counts', () => {
    expect(planRunOffersForceAbort(baseRun({ ui_status: 'running' }))).toBe(false);
  });
});

describe('describePlanRunAbortResult', () => {
  const base: PlanRunAbortResult = {
    plan_run_id: 12,
    status: 'FAILED',
    phase: 'running',
    aborted_jobs: [],
    abort_requested_jobs: [1],
  };

  it('B2: zero new action + already_terminal does not claim abort/force initiated', () => {
    const feedback = describePlanRunAbortResult(
      {
        ...base,
        aborted_jobs: [],
        abort_requested_jobs: [],
        already_terminal: true,
      },
      { forceRequested: true },
    );
    expect(feedback.tone).toBe('info');
    expect(feedback.message).toContain('本次无新增 Job 中止');
    expect(feedback.message).toContain('already_terminal');
    expect(feedback.message).not.toContain('PlanRun 中止已发起');
    expect(feedback.message).not.toContain('已请求强制立即中断');
  });

  it('B2: mixed hosts keep force-capable fact and list unsupported hosts', () => {
    const feedback = describePlanRunAbortResult(
      {
        ...base,
        abort_requested_jobs: [1, 2],
        force_unsupported_hosts: ['old-alpha', 'old-beta'],
        already_terminal: false,
      },
      { forceRequested: true },
    );
    expect(feedback.tone).toBe('warning');
    expect(feedback.message).toContain('old-alpha');
    expect(feedback.message).toContain('old-beta');
    expect(feedback.message).toContain('支持 force 的主机已发起强制立即中断');
    expect(feedback.message).toContain('普通兼容中止');
  });

  it('mentions force_requested_before_complete_settled', () => {
    const feedback = describePlanRunAbortResult({
      ...base,
      force_requested_before_complete_settled: true,
    });
    expect(feedback.message).toContain('force_requested_before_complete_settled');
  });
});
