import { describe, expect, it } from 'vitest';
import { buildFromState, resolveBackTarget } from './useListBackNavigation';

describe('useListBackNavigation helpers', () => {
  it('buildFromState preserves pathname and search', () => {
    expect(buildFromState({ pathname: '/execution/plan-runs', search: '?project=P532AA&page=2' })).toEqual({
      from: '/execution/plan-runs?project=P532AA&page=2',
    });
    expect(buildFromState({ pathname: '/projects', search: '' })).toEqual({
      from: '/projects',
    });
  });

  it('resolveBackTarget restores matching list route with query or hash', () => {
    expect(
      resolveBackTarget({ from: '/execution/plan-runs?project=P532AA' }, '/execution/plan-runs'),
    ).toBe('/execution/plan-runs?project=P532AA');
    expect(
      resolveBackTarget({ from: '/execution/plan-runs#top' }, '/execution/plan-runs'),
    ).toBe('/execution/plan-runs#top');
    expect(
      resolveBackTarget({ from: '/execution/plan-runs' }, '/execution/plan-runs'),
    ).toBe('/execution/plan-runs');
  });

  it('resolveBackTarget falls back when state is missing, unrelated, or unsafe', () => {
    expect(resolveBackTarget(null, '/execution/plan-runs')).toBe('/execution/plan-runs');
    expect(resolveBackTarget({}, '/execution/plan-runs')).toBe('/execution/plan-runs');
    expect(resolveBackTarget({ from: 123 }, '/execution/plan-runs')).toBe('/execution/plan-runs');
    expect(resolveBackTarget({ from: '/devices?project=P532AA' }, '/execution/plan-runs')).toBe(
      '/execution/plan-runs',
    );
    expect(resolveBackTarget({ from: '/execution/plan-runs-extra' }, '/execution/plan-runs')).toBe(
      '/execution/plan-runs',
    );
    expect(resolveBackTarget({ from: '//evil.example.com/execution/plan-runs' }, '/execution/plan-runs')).toBe(
      '/execution/plan-runs',
    );
    expect(resolveBackTarget({ from: 'https://evil.example.com' }, '/execution/plan-runs')).toBe(
      '/execution/plan-runs',
    );
  });
});
