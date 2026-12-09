/**
 * Batch B19 / W2-U1（总纲 §3.2）—— 旧路由 `/results` 与 `/test-suites` 无损重定向测试。
 */
import { render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation, useParams } from 'react-router-dom';
import { describe, expect, it } from 'vitest';
import {
  buildLegacyResultsTarget,
  buildLegacyTestSuitesTarget,
} from './legacyRedirectTargets';
import {
  LegacyResultsRedirect,
  LegacyTestSuitesRedirect,
} from './legacyRedirects';

function LocationEcho() {
  const { pathname, search, hash } = useLocation();
  return <div data-testid="location-echo">{`${pathname}${search}${hash}`}</div>;
}

function SuiteDetailEcho() {
  const { suiteId } = useParams<{ suiteId: string }>();
  return <div data-testid="suite-detail-echo">{`suite:${suiteId}`}</div>;
}

function renderRoutes(initialEntry: string) {
  return render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <Routes>
        <Route path="/results" element={<LegacyResultsRedirect />} />
        <Route path="/test-suites" element={<LegacyTestSuitesRedirect />} />
        <Route path="/test-suites/:suiteId" element={<SuiteDetailEcho />} />
        <Route path="/issue-tracker" element={<LocationEcho />} />
        <Route path="/orchestration/plans" element={<LocationEcho />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe('legacyRedirects (Batch B19 / W2-U1)', () => {
  it('buildLegacyResultsTarget 写入 tab=overview 并保留已有查询串与 hash', () => {
    expect(buildLegacyResultsTarget('')).toBe('/issue-tracker?tab=overview');
    expect(buildLegacyResultsTarget('?project=P525', '#summary')).toBe(
      '/issue-tracker?project=P525&tab=overview#summary',
    );
    expect(buildLegacyResultsTarget('?tab=history&project=P525')).toBe(
      '/issue-tracker?tab=overview&project=P525',
    );
  });

  it('buildLegacyTestSuitesTarget 写入 specialty=mtbf&tab=suites 并保留已有查询串与 hash', () => {
    expect(buildLegacyTestSuitesTarget('')).toBe('/orchestration/plans?specialty=mtbf&tab=suites');
    expect(buildLegacyTestSuitesTarget('?project=V552AA&q=camera', '#list')).toBe(
      '/orchestration/plans?project=V552AA&q=camera&specialty=mtbf&tab=suites#list',
    );
  });

  it('/results 重定向至 /issue-tracker?tab=overview 且保留 ?project=', () => {
    renderRoutes('/results?project=P525');
    expect(screen.getByTestId('location-echo')).toHaveTextContent(
      '/issue-tracker?project=P525&tab=overview',
    );
  });

  it('/test-suites 重定向至 /orchestration/plans?specialty=mtbf&tab=suites 且保留 ?q=', () => {
    renderRoutes('/test-suites?q=camera');
    expect(screen.getByTestId('location-echo')).toHaveTextContent(
      '/orchestration/plans?q=camera&specialty=mtbf&tab=suites',
    );
  });

  it('/test-suites/:suiteId 保持直连访问不被重定向吞并', () => {
    renderRoutes('/test-suites/7');
    expect(screen.getByTestId('suite-detail-echo')).toHaveTextContent('suite:7');
  });
});
