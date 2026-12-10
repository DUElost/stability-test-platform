import { describe, expect, it } from 'vitest';
import type { PlanRun } from '@/utils/api/types';
import {
  buildPlanRunListTreeRows,
  effectivePlanRunRootId,
  formatListChainRoleLabel,
  isPlanRunChild,
} from './planRunListTree';

function makeRun(overrides: Partial<PlanRun> & { id: number }): PlanRun {
  return {
    plan_id: 1,
    plan_name: `Plan ${overrides.id}`,
    status: 'SUCCESS',
    run_type: 'MANUAL',
    triggered_by: 'alice',
    started_at: '2026-12-09T01:00:00Z',
    ended_at: '2026-12-09T02:00:00Z',
    parent_plan_run_id: null,
    root_plan_run_id: null,
    chain_index: 0,
    ...overrides,
  };
}

describe('planRunListTree', () => {
  it('groups child runs under their root while keeping newest group order', () => {
    // 列表按最新倒序：子节点 #202（补跑）先出现，随后独立根 #300，再随后根节点 #200 和孙节点 #203
    const runs: PlanRun[] = [
      makeRun({
        id: 202,
        parent_plan_run_id: 200,
        root_plan_run_id: 200,
        chain_index: 1,
        chain_role: 'catchup',
        status: 'RUNNING',
        ended_at: null,
      }),
      makeRun({ id: 300, status: 'SUCCESS' }),
      makeRun({ id: 200, root_plan_run_id: 200, chain_role: 'root', status: 'PARTIAL_SUCCESS' }),
      makeRun({
        id: 203,
        parent_plan_run_id: 202,
        root_plan_run_id: 200,
        chain_index: 2,
        chain_role: 'manual_attach',
        status: 'FAILED',
      }),
    ];

    const rows = buildPlanRunListTreeRows(runs);
    expect(rows).toHaveLength(2);
    expect(rows[0].kind).toBe('root');
    if (rows[0].kind === 'root') {
      expect(rows[0].run.id).toBe(200);
      expect(rows[0].hasActiveChild).toBe(true);
      expect(rows[0].hasFailedChild).toBe(true);
      expect(rows[0].children.map((c) => [c.run.id, c.depth])).toEqual([
        [202, 1],
        [203, 2],
      ]);
    }
    expect(rows[1].kind).toBe('root');
    if (rows[1].kind === 'root') {
      expect(rows[1].run.id).toBe(300);
      expect(rows[1].children).toHaveLength(0);
    }
  });

  it('keeps orphan child runs visible when root is absent from current page', () => {
    const runs: PlanRun[] = [
      makeRun({
        id: 405,
        parent_plan_run_id: 400,
        root_plan_run_id: 400,
        chain_role: 'catchup',
        status: 'FAILED',
      }),
      makeRun({ id: 410, status: 'FAILED' }),
    ];

    const rows = buildPlanRunListTreeRows(runs);
    expect(rows).toHaveLength(2);
    expect(rows[0]).toEqual({
      kind: 'orphan_child',
      run: runs[0],
      effectiveRootId: 400,
    });
    expect(rows[1].kind).toBe('root');
  });

  it('resolves root id, child predicate, and role labels cleanly', () => {
    const root = makeRun({ id: 10 });
    const childWithoutRole = makeRun({ id: 11, parent_plan_run_id: 10, root_plan_run_id: 10, chain_role: 'root' });
    const catchup = makeRun({ id: 12, parent_plan_run_id: 10, root_plan_run_id: 10, chain_role: 'catchup' });

    expect(effectivePlanRunRootId(root)).toBe(10);
    expect(effectivePlanRunRootId(childWithoutRole)).toBe(10);
    expect(isPlanRunChild(root)).toBe(false);
    expect(isPlanRunChild(childWithoutRole)).toBe(true);
    expect(formatListChainRoleLabel(root.chain_role, false)).toBeNull();
    expect(formatListChainRoleLabel(childWithoutRole.chain_role, true)).toBe('子任务');
    expect(formatListChainRoleLabel(catchup.chain_role, true)).toBe('补跑');
  });
});
