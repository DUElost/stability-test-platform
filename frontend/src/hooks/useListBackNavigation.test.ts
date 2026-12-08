import { describe, expect, it, beforeEach } from 'vitest';
import {
  buildFromState,
  getRememberedRouteSearch,
  rememberRouteSearch,
  resolveBackTarget,
  resolveNavLinkTarget,
} from './useListBackNavigation';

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

describe('sidebar route search memory helpers', () => {
  beforeEach(() => {
    window.sessionStorage.clear();
  });

  it('remembers and restores search query across route changes and clears on empty search', () => {
    rememberRouteSearch('/execution/plan-runs', '?project=P532AA');
    expect(getRememberedRouteSearch('/execution/plan-runs')).toBe('?project=P532AA');
    expect(
      resolveNavLinkTarget('/execution/plan-runs', {
        pathname: '/execution/plan-runs/123',
        search: '',
      }),
    ).toBe('/execution/plan-runs?project=P532AA');
    expect(
      resolveNavLinkTarget('/execution/plan-runs', {
        pathname: '/devices',
        search: '?status=offline',
      }),
    ).toBe('/execution/plan-runs?project=P532AA');

    rememberRouteSearch('/execution/plan-runs', '');
    expect(getRememberedRouteSearch('/execution/plan-runs')).toBe('');
    expect(
      resolveNavLinkTarget('/execution/plan-runs', {
        pathname: '/devices',
        search: '',
      }),
    ).toBe('/execution/plan-runs');
  });

  it('preserves current search when already on the target route', () => {
    expect(
      resolveNavLinkTarget('/execution/plan-runs', {
        pathname: '/execution/plan-runs',
        search: '?project=P532AA&page=2',
      }),
    ).toBe('/execution/plan-runs?project=P532AA&page=2');
  });
});
