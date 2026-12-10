import { describe, expect, it } from 'vitest';
import {
  GENERIC_PROJECT_FILTER,
  groupPlansForSelect,
  summarizeSelectionProjectAttribution,
} from './planExecutePlanOptions';
import type { Plan } from '@/utils/api';

function plan(partial: Partial<Plan> & { id: number; name: string }): Plan {
  return {
    description: null,
    steps: [],
    patrol_interval_seconds: null,
    timeout_seconds: null,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
    ...partial,
  } as Plan;
}

describe('groupPlansForSelect', () => {
  const plans = [
    plan({ id: 1, name: 'Alpha', updated_at: '2026-07-01T10:00:00Z' }),
    plan({ id: 2, name: 'Beta', updated_at: '2026-07-10T10:00:00Z' }),
    plan({ id: 3, name: 'Gamma', updated_at: '2026-07-05T10:00:00Z' }),
  ];

  it('puts recently executed plans first and excludes them from all', () => {
    const groups = groupPlansForSelect(
      plans,
      [
        { id: 100, plan_id: 3, started_at: '2026-07-20T12:00:00Z' },
        { id: 99, plan_id: 1, started_at: '2026-07-19T12:00:00Z' },
        { id: 98, plan_id: 3, started_at: '2026-07-18T12:00:00Z' },
      ],
      '',
      5,
    );
    expect(groups.recent.map((p) => p.id)).toEqual([3, 1]);
    expect(groups.all.map((p) => p.id)).toEqual([2]);
  });

  it('sorts remaining by updated_at desc', () => {
    const groups = groupPlansForSelect(plans, [], '');
    expect(groups.recent).toEqual([]);
    expect(groups.all.map((p) => p.id)).toEqual([2, 3, 1]);
  });

  it('applies keyword filter before grouping', () => {
    const groups = groupPlansForSelect(
      plans,
      [{ id: 1, plan_id: 1, started_at: '2026-07-20T00:00:00Z' }],
      'gam',
    );
    expect(groups.recent.map((p) => p.id)).toEqual([]);
    expect(groups.all.map((p) => p.name)).toEqual(['Gamma']);
  });

  it('B19 W2-U4: 按 specialty 与 project 筛选（项目态同时保留专属方案与通用方案，且专属优先）', () => {
    const richPlans = [
      plan({ id: 10, name: 'Generic Monkey', specialty_key: 'monkey', project_key: null, updated_at: '2026-07-12T10:00:00Z' }),
      plan({ id: 11, name: 'P525 Monkey', specialty_key: 'monkey', project_key: 'P525', updated_at: '2026-07-08T10:00:00Z' }),
      plan({ id: 12, name: 'A57 Monkey', specialty_key: 'monkey', project_key: 'A57', updated_at: '2026-07-15T10:00:00Z' }),
      plan({ id: 13, name: 'P525 MTBF', specialty_key: 'mtbf', project_key: 'P525', updated_at: '2026-07-16T10:00:00Z' }),
    ];

    const p525Monkey = groupPlansForSelect(richPlans, [], '', 5, {
      specialtyKey: 'monkey',
      projectKey: 'P525',
    });
    expect(p525Monkey.all.map((p) => p.id)).toEqual([11, 10]);

    const genericOnly = groupPlansForSelect(richPlans, [], '', 5, {
      projectKey: GENERIC_PROJECT_FILTER,
    });
    expect(genericOnly.all.map((p) => p.id)).toEqual([10]);
  });
});

describe('summarizeSelectionProjectAttribution (B19 W2-U4)', () => {
  it('通用方案 + 单项目设备（含剔除 #2649 冲突设备）判为 device_derived_ready', () => {
    const summary = summarizeSelectionProjectAttribution(
      [
        { id: 1, serial: 'D1', status: 'ONLINE', project_key: 'P525' },
        { id: 2, serial: 'D2', status: 'ONLINE', project_key: 'P525' },
        { id: 3, serial: '0123456789ABCDEF', status: 'ONLINE', project_key: 'A57', serial_suspect: true },
      ],
      null,
    );
    expect(summary).toEqual({
      outcome: 'device_derived_ready',
      isGenericPlan: true,
      boundProjectKey: null,
      derivedProjectKey: 'P525',
      mappedProjectKeys: ['P525'],
      evaluatedCount: 2,
      unmappedCount: 0,
      excludedSuspectCount: 1,
    });
  });

  it('通用方案跨项目混选或含未映射设备判为 mismatch_fallback', () => {
    const mixed = summarizeSelectionProjectAttribution(
      [
        { id: 1, serial: 'D1', status: 'ONLINE', project_key: 'P525' },
        { id: 2, serial: 'D2', status: 'ONLINE', project_key: 'A57' },
      ],
      null,
    );
    expect(mixed?.outcome).toBe('mismatch_fallback');
    expect(mixed?.mappedProjectKeys).toEqual(['A57', 'P525']);

    const unmapped = summarizeSelectionProjectAttribution(
      [{ id: 1, serial: 'D1', status: 'ONLINE', project_key: null }],
      null,
    );
    expect(unmapped?.outcome).toBe('mismatch_fallback');
    expect(unmapped?.unmappedCount).toBe(1);
  });

  it('全序列号冲突设备判为 all_serial_conflict；绑定方案区分匹配与失配', () => {
    const allSuspect = summarizeSelectionProjectAttribution(
      [{ id: 1, serial: '0123456789ABCDEF', status: 'ONLINE', project_key: 'P525', serial_suspect: true }],
      null,
    );
    expect(allSuspect?.outcome).toBe('all_serial_conflict');

    const boundMatch = summarizeSelectionProjectAttribution(
      [{ id: 1, serial: 'D1', status: 'ONLINE', project_key: 'P525' }],
      'P525',
    );
    expect(boundMatch?.outcome).toBe('plan_bound_match');

    const boundMismatch = summarizeSelectionProjectAttribution(
      [{ id: 1, serial: 'D1', status: 'ONLINE', project_key: 'A57' }],
      'P525',
    );
    expect(boundMismatch?.outcome).toBe('mismatch_fallback');
  });
});
