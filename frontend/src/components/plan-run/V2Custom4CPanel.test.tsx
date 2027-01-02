import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type {
  V2CustomArtifactDownloadUrlOut,
  V2CustomArtifactItemOut,
  V2CustomArtifactListOut,
  V2Custom4CJobSummaryOut,
  V2PlanRunLiveStateOut,
  V2PlanRunCustomArtifactsQuery,
} from '@/utils/api/v2Client';
import { formatBytes, formatDateTimeFull } from '@/utils/format';

const mocks = vi.hoisted(() => ({
  customArtifacts: vi.fn(),
  downloadUrl: vi.fn(),
  liveState: vi.fn(),
  logMonitor: vi.fn(),
  agentPresignDownload: vi.fn(),
}));

vi.mock('@/utils/api/v2Client', () => ({
  v2Api: {
    artifacts: {
      presignDownload: (...args: unknown[]) => mocks.agentPresignDownload(...args),
    },
    monitoring: {
      planRunCustomArtifacts: (...args: unknown[]) => mocks.customArtifacts(...args),
      planRunCustomArtifactDownloadUrl: (...args: unknown[]) =>
        mocks.downloadUrl(...args),
      planRunLiveState: (...args: unknown[]) => mocks.liveState(...args),
      planRunLogMonitor: (...args: unknown[]) => mocks.logMonitor(...args),
    },
  },
}));

import { V2Custom4CPanel } from './V2Custom4CPanel';

const SHARED_DOWNLOAD_URL =
  'http://minio.example.test:9000/stp-custom-artifacts/custom-artifacts/8/jobs/101/meminfo_heap.txt?X-Amz-Signature=abc123';

function custom4cSummaryFixture(
  overrides: Partial<V2Custom4CJobSummaryOut> = {},
): V2Custom4CJobSummaryOut {
  return {
    job_id: 101,
    execution_epoch: 1,
    updated_at_unix_ms: 1767225600000,
    ticks: 3,
    errors: 0,
    upload_ok: 2,
    upload_errors: 0,
    steps: {
      's4c-freeze': {
        step_key: 's4c-freeze_4cc7f758',
        action_name: 'custom_freeze_recovery',
        action_version: '1.0.0',
        ticks: 3,
        errors: 0,
        last_outcome: 'SUCCEEDED',
        last_message: 'ok',
        last_tick_unix_ms: 1767225600000,
        last_metrics: { recovery_count: 1 },
      },
      's4c-memleak': {
        step_key: 's4c-memleak_9ab31c02',
        action_name: 'custom_memleak_monitor',
        action_version: '1.0.0',
        ticks: 2,
        errors: 0,
        last_outcome: 'RUNNING',
        last_message: '',
        last_tick_unix_ms: 1767225601000,
        last_metrics: { decision: 'below_threshold' },
      },
    },
    events: [
      {
        ts_unix_ms: 1767225590000,
        step_id: 's4c-freeze',
        event: 'systemui_restarted',
        detail: '1760->4032',
      },
    ],
    ...overrides,
  };
}

function liveFixture(
  overrides: Partial<V2PlanRunLiveStateOut> = {},
): V2PlanRunLiveStateOut {
  return {
    plan_run_id: 8,
    v2_enabled: true,
    kv_available: true,
    execution_engine: 'v2',
    status: 'RUNNING',
    blind_job_count: 0,
    collector_health_blind: false,
    launch_receipt_count: 1,
    generated_at: '2027-01-01T00:00:00Z',
    jobs: [
      {
        job_id: 101,
        host_id: 'host-a',
        device_serial: 'SN-A',
        status: 'RUNNING',
        execution_epoch: 1,
        lease_fencing_token: 1,
        custom_4c: custom4cSummaryFixture(),
      },
      {
        job_id: 202,
        host_id: 'host-b',
        device_serial: 'SN-B',
        status: 'RUNNING',
        execution_epoch: 1,
        lease_fencing_token: 2,
      },
    ],
    ...overrides,
  };
}

function artifactItem(
  overrides: Partial<V2CustomArtifactItemOut> = {},
): V2CustomArtifactItemOut {
  return {
    object_key: 'custom-artifacts/8/jobs/101/steps/s4c-freeze_4cc7f758/meminfo_heap.txt',
    filename: 'meminfo_heap.txt',
    job_id: 101,
    step_key: 's4c-freeze_4cc7f758',
    rel_path: 'meminfo_heap.txt',
    size_bytes: 2048,
    last_modified: '2027-01-01T00:00:00Z',
    etag: 'etag-1',
    ...overrides,
  };
}

function listFixture(
  overrides: Partial<V2CustomArtifactListOut> = {},
): V2CustomArtifactListOut {
  return {
    v2_enabled: true,
    plan_run_id: 8,
    items: [artifactItem()],
    truncated: false,
    next_cursor: null,
    degraded: false,
    degraded_code: null,
    ...overrides,
  };
}

function downloadUrlOut(
  url = SHARED_DOWNLOAD_URL,
): V2CustomArtifactDownloadUrlOut {
  return {
    download_url: url,
    object_key: 'custom-artifacts/8/jobs/101/steps/s4c-freeze_4cc7f758/meminfo_heap.txt',
    filename: 'meminfo_heap.txt',
    size_bytes: 2048,
    expires_at: '2027-01-01T00:05:00Z',
    ttl_seconds: 300,
  };
}

function renderWithLive(
  runId: number,
  live: V2PlanRunLiveStateOut | null | undefined,
) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <V2Custom4CPanel runId={runId} live={live} />
    </QueryClientProvider>,
  );
}

function renderPanel(runId = 8, overrides?: Partial<V2PlanRunLiveStateOut>) {
  return renderWithLive(runId, overrides === undefined ? liveFixture() : liveFixture(overrides));
}

function spyAnchorClicks() {
  const clicks: Array<{ href: string; rel: string; attached: boolean }> = [];
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(
    function (this: HTMLAnchorElement) {
      clicks.push({
        href: this.getAttribute('href') ?? '',
        rel: this.getAttribute('rel') ?? '',
        attached: document.body.contains(this),
      });
    },
  );
  return clicks;
}

describe('V2Custom4CPanel', () => {
  beforeEach(() => {
    mocks.customArtifacts.mockReset();
    mocks.downloadUrl.mockReset();
    mocks.liveState.mockReset();
    mocks.logMonitor.mockReset();
    mocks.agentPresignDownload.mockReset();
    mocks.customArtifacts.mockImplementation(async () => listFixture());
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('纯 V1 / v2_enabled=false / 无 live 时 enabled=false 且返回 null，零请求；mixed 正向启用', async () => {
    for (const live of [
      liveFixture({ execution_engine: 'v1', v2_enabled: true }),
      liveFixture({ execution_engine: 'v2', v2_enabled: false }),
      liveFixture({ execution_engine: 'mixed', v2_enabled: false }),
      null,
      undefined,
    ]) {
      const { container, unmount } = renderWithLive(8, live);
      await act(async () => {
        await new Promise((resolveTick) => setTimeout(resolveTick, 10));
      });
      expect(container).toBeEmptyDOMElement();
      expect(mocks.customArtifacts).not.toHaveBeenCalled();
      expect(mocks.liveState).not.toHaveBeenCalled();
      unmount();
    }

    // 正向对照：mixed + v2_enabled !== false 启用列表查询并渲染面板
    renderPanel(8, liveFixture({ execution_engine: 'mixed', v2_enabled: true }));
    expect(await screen.findByTestId('v2-custom-4c-panel')).toBeInTheDocument();
    await waitFor(() => expect(mocks.customArtifacts).toHaveBeenCalledTimes(1));
    expect(mocks.customArtifacts).toHaveBeenCalledWith(
      8,
      expect.objectContaining({ limit: expect.any(Number) }),
    );
  });

  it('渲染 #4767 §2.3 共享向量：4C 指标、step_key、指标摘要、自愈事件与产物列表', async () => {
    renderPanel();

    const jobCard = await screen.findByTestId('v2-custom-4c-job-101');
    expect(jobCard).toHaveTextContent('SN-A');
    expect(screen.getByTestId('v2-custom-4c-ticks-101')).toHaveTextContent('ticks 3');
    expect(screen.getByTestId('v2-custom-4c-errors-101')).toHaveTextContent('errors 0');
    expect(screen.getByTestId('v2-custom-4c-upload-ok-101')).toHaveTextContent('upload_ok 2');
    expect(screen.getByTestId('v2-custom-4c-upload-errors-101')).toHaveTextContent(
      'upload_errors 0',
    );

    const step = screen.getByTestId('v2-custom-4c-step-s4c-freeze_4cc7f758');
    expect(step).toHaveTextContent('custom_freeze_recovery@1.0.0');
    expect(step).toHaveTextContent('s4c-freeze_4cc7f758');
    expect(screen.getByTestId('v2-custom-4c-outcome-s4c-freeze_4cc7f758')).toHaveTextContent(
      'SUCCEEDED',
    );
    expect(step).toHaveTextContent('recovery_count=1');
    expect(step.querySelector('[data-last-tick-ms="1767225600000"]')).not.toBeNull();
    expect(screen.getByTestId('v2-custom-4c-step-s4c-memleak_9ab31c02')).toHaveTextContent(
      'decision=below_threshold',
    );

    const events = screen.getByTestId('v2-custom-4c-events');
    expect(events).toHaveTextContent('systemui_restarted');
    expect(events).toHaveTextContent('1760->4032');
    expect(events).toHaveTextContent('s4c-freeze');
    const firstEvent = screen.getByTestId('v2-custom-4c-event-0');
    expect(firstEvent).toHaveAttribute('data-recovery', 'true');
    expect(firstEvent).toHaveTextContent('自愈');
    expect(firstEvent.querySelector('[data-ts-unix-ms="1767225590000"]')).not.toBeNull();

    const row = await screen.findByTestId('v2-custom-4c-artifact-row');
    expect(row).toHaveTextContent('meminfo_heap.txt');
    expect(row).toHaveTextContent('#101');
    expect(row).toHaveTextContent('s4c-freeze_4cc7f758');
    expect(row).toHaveTextContent(formatBytes(2048));
    expect(row.querySelector('[data-size-bytes="2048"]')).not.toBeNull();
    expect(
      row.querySelector('[data-last-modified="2027-01-01T00:00:00Z"]'),
    ).toHaveTextContent(formatDateTimeFull('2027-01-01T00:00:00Z'));

    // 复用父 live，不自行拉取 live-state，也不触碰 agent-secret 预签名
    expect(mocks.liveState).not.toHaveBeenCalled();
    expect(mocks.agentPresignDownload).not.toHaveBeenCalled();
  });

  it('degraded=true 展示脱敏降级横幅，且不透传含内网 IP/端口的 degraded_code', async () => {
    mocks.customArtifacts.mockImplementation(async () =>
      listFixture({
        items: [],
        degraded: true,
        degraded_code: 'V2_OBJECT_STORE_UNAVAILABLE',
      }),
    );
    const first = renderPanel();
    const banner = await screen.findByTestId('v2-custom-4c-degraded');
    expect(banner).toHaveTextContent('V2_OBJECT_STORE_UNAVAILABLE');
    expect(banner).toHaveTextContent('对象存储');
    expect(screen.getByTestId('v2-custom-4c-job-101')).toBeInTheDocument();
    first.unmount();

    mocks.customArtifacts.mockImplementation(async () =>
      listFixture({
        items: [],
        degraded: true,
        degraded_code: 'connect 192.0.2.123:9000 refused',
      }),
    );
    renderPanel();
    const hostileBanner = await screen.findByTestId('v2-custom-4c-degraded');
    expect(hostileBanner).toHaveTextContent('DEGRADED');
    expect(hostileBanner).not.toHaveTextContent('192.0.2.123');
    expect(hostileBanner).not.toHaveTextContent('9000');
    expect(hostileBanner).not.toHaveTextContent('refused');
  });

  it('支持 truncated && next_cursor 加载更多、job_id 筛选及切回全部作业的往返', async () => {
    const itemA = artifactItem({
      object_key: 'custom-artifacts/8/jobs/101/steps/k/a.txt',
      filename: 'a.txt',
      rel_path: 'a.txt',
      job_id: 101,
    });
    const itemB = artifactItem({
      object_key: 'custom-artifacts/8/jobs/202/steps/k/b.txt',
      filename: 'b.txt',
      rel_path: 'b.txt',
      job_id: 202,
    });
    const itemB2 = artifactItem({
      object_key: 'custom-artifacts/8/jobs/202/steps/k/b2.txt',
      filename: 'b2.txt',
      rel_path: 'b2.txt',
      job_id: 202,
    });

    mocks.customArtifacts.mockImplementation(
      async (_runId: number, query?: V2PlanRunCustomArtifactsQuery) => {
        if (query?.job_id === 202) {
          return listFixture({ items: [itemB, itemB2], truncated: false, next_cursor: null });
        }
        if (query?.cursor === 'cursor-page-2') {
          return listFixture({ items: [itemB], truncated: false, next_cursor: null });
        }
        return listFixture({
          items: [itemA],
          truncated: true,
          next_cursor: 'cursor-page-2',
        });
      },
    );

    renderPanel();

    expect(
      await screen.findByRole('button', { name: '下载 a.txt' }),
    ).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '下载 b.txt' })).not.toBeInTheDocument();

    // 加载更多：带 next_cursor 请求第二页并追加
    fireEvent.click(screen.getByTestId('v2-custom-4c-load-more'));
    expect(
      await screen.findByRole('button', { name: '下载 b.txt' }),
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '下载 a.txt' })).toBeInTheDocument();
    expect(screen.queryByTestId('v2-custom-4c-load-more')).not.toBeInTheDocument();
    expect(mocks.customArtifacts).toHaveBeenLastCalledWith(
      8,
      expect.objectContaining({ cursor: 'cursor-page-2' }),
    );

    // 按 job_id=202 筛选：开启全新游标序列，不带上一页 cursor
    fireEvent.click(screen.getByTestId('v2-custom-4c-job-filter'));
    const option202 = await screen.findByRole('option', { name: /#202/ });
    fireEvent.click(option202);
    await waitFor(() =>
      expect(mocks.customArtifacts).toHaveBeenCalledWith(
        8,
        expect.objectContaining({ job_id: 202 }),
      ),
    );
    const filteredPage1 = mocks.customArtifacts.mock.calls.some(
      ([, q]) =>
        Boolean(q) && q?.job_id === 202 && !('cursor' in (q as Record<string, unknown>)),
    );
    expect(filteredPage1).toBe(true);
    expect(
      await screen.findByRole('button', { name: '下载 b2.txt' }),
    ).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '下载 a.txt' })).not.toBeInTheDocument();

    // 往返切回「全部作业」：恢复全量且不残留 job_id/cursor
    fireEvent.click(screen.getByTestId('v2-custom-4c-job-filter'));
    fireEvent.click(await screen.findByRole('option', { name: '全部作业' }));
    await waitFor(() =>
      expect(
        mocks.customArtifacts.mock.calls.some(
          ([, q]) =>
            Boolean(q) &&
            !('job_id' in (q as Record<string, unknown>)) &&
            !('cursor' in (q as Record<string, unknown>)),
        ),
      ).toBe(true),
    );
    expect(
      await screen.findByRole('button', { name: '下载 a.txt' }),
    ).toBeInTheDocument();
  });

  it('点击下载走用户态 download-url，经临时 <a href rel> 原生点击且立即移除，不发 fetch，不碰 presignDownload', async () => {
    const clicks = spyAnchorClicks();
    const fetchSpy = vi.fn();
    vi.stubGlobal('fetch', fetchSpy);
    mocks.downloadUrl.mockResolvedValue(downloadUrlOut());

    renderPanel();

    const btn = await screen.findByRole('button', { name: '下载 meminfo_heap.txt' });
    fireEvent.click(btn);

    await waitFor(() => expect(clicks).toHaveLength(1));
    expect(mocks.downloadUrl).toHaveBeenCalledWith(8, {
      object_key: 'custom-artifacts/8/jobs/101/steps/s4c-freeze_4cc7f758/meminfo_heap.txt',
    });
    expect(clicks[0]).toEqual({
      href: SHARED_DOWNLOAD_URL,
      rel: 'noopener noreferrer',
      attached: true,
    });
    // 临时节点立即移除，不残留 DOM
    expect(document.body.querySelectorAll('a[rel="noopener noreferrer"]')).toHaveLength(0);
    expect(fetchSpy).not.toHaveBeenCalled();
    expect(mocks.agentPresignDownload).not.toHaveBeenCalled();
    await waitFor(() => expect(btn).not.toBeDisabled());
  });

  it('拒绝非 http(s) download_url（javascript:/data:/file:/协议相对），展示脱敏错误且不触发导航', async () => {
    const clicks = spyAnchorClicks();
    const badUrls = [
      'javascript:alert(1)',
      'data:text/html;base64,PHNjcmlwdD4=',
      'file:///etc/passwd',
      '//minio.example.test/bucket/a.txt',
    ];
    mocks.downloadUrl.mockImplementation(async () => {
      const url = badUrls.shift() ?? 'javascript:alert(2)';
      return downloadUrlOut(url);
    });

    renderPanel();

    for (let i = 0; i < 4; i += 1) {
      const btn = await screen.findByRole('button', { name: '下载 meminfo_heap.txt' });
      fireEvent.click(btn);
      const err = await screen.findByTestId('v2-custom-4c-download-error');
      expect(err).toHaveTextContent('请稍后重试');
      expect(err).not.toHaveTextContent('javascript');
      expect(err).not.toHaveTextContent('minio.example.test');
      expect(clicks).toHaveLength(0);
      await waitFor(() => expect(btn).not.toBeDisabled());
      fireEvent.click(screen.getByRole('button', { name: '关闭下载错误提示' }));
      await waitFor(() =>
        expect(screen.queryByTestId('v2-custom-4c-download-error')).not.toBeInTheDocument(),
      );
    }
  });

  it('防双击并发只发一次请求、不阻塞其他行下载；失败展示脱敏提示并可恢复重试', async () => {
    const clicks = spyAnchorClicks();
    const itemB = artifactItem({
      object_key: 'custom-artifacts/8/jobs/202/steps/k/b.txt',
      filename: 'b.txt',
      rel_path: 'b.txt',
      job_id: 202,
    });
    mocks.customArtifacts.mockImplementation(async () =>
      listFixture({ items: [artifactItem(), itemB] }),
    );

    let rejectFirst: ((reason?: unknown) => void) | undefined;
    const firstPromise = new Promise<V2CustomArtifactDownloadUrlOut>((_resolve, reject) => {
      rejectFirst = reject;
    });
    mocks.downloadUrl
      .mockImplementationOnce(() => firstPromise)
      .mockResolvedValueOnce(downloadUrlOut('http://minio.example.test/b.txt'));

    renderPanel();

    const btnA = await screen.findByRole('button', { name: '下载 meminfo_heap.txt' });
    const btnB = screen.getByRole('button', { name: '下载 b.txt' });

    // 同一拍内连续点击两次：防双击守卫立即拦截第二次
    fireEvent.click(btnA);
    fireEvent.click(btnA);
    expect(mocks.downloadUrl).toHaveBeenCalledTimes(1);
    expect(btnA).toBeDisabled();
    expect(btnB).not.toBeDisabled();

    // A 未完成不阻塞 B 下载
    fireEvent.click(btnB);
    await waitFor(() => expect(mocks.downloadUrl).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(clicks).toHaveLength(1));
    expect(clicks[0].href).toBe('http://minio.example.test/b.txt');

    // A 失败：组件内脱敏错误提示（不泄露 err.message 中的 IP/原始串），A 恢复可点击
    await act(async () => {
      rejectFirst?.(new Error('S3 unavailable at 192.0.2.88:9000'));
      await firstPromise.catch(() => undefined);
    });
    const errorBanner = await screen.findByTestId('v2-custom-4c-download-error');
    expect(errorBanner).toHaveTextContent('请稍后重试');
    expect(errorBanner).not.toHaveTextContent('192.0.2.88');
    expect(errorBanner).not.toHaveTextContent('S3 unavailable');
    await waitFor(() => expect(btnA).not.toBeDisabled());

    // 重试 A 成功：错误横幅消除并触发下载
    mocks.downloadUrl.mockResolvedValueOnce(
      downloadUrlOut('http://minio.example.test/a-retry.txt'),
    );
    fireEvent.click(btnA);
    await waitFor(() => expect(clicks).toHaveLength(2));
    expect(clicks[1].href).toBe('http://minio.example.test/a-retry.txt');
    await waitFor(() =>
      expect(screen.queryByTestId('v2-custom-4c-download-error')).not.toBeInTheDocument(),
    );
    expect(mocks.agentPresignDownload).not.toHaveBeenCalled();
  });

  it('静态断言：面板与新增客户端方法零引用 agent-secret 预签名下载、零 XHR 拉预签名内容', () => {
    const forbiddenMethod = ['presign', 'Download'].join('');
    const panelSrc = readFileSync(resolve(__dirname, 'V2Custom4CPanel.tsx'), 'utf-8');
    const parentSrc = readFileSync(resolve(__dirname, 'V2RunMonitoringPanel.tsx'), 'utf-8');
    const clientSrc = readFileSync(
      resolve(__dirname, '../../utils/api/v2Client.ts'),
      'utf-8',
    );

    for (const src of [panelSrc, parentSrc]) {
      expect(src).not.toContain(forbiddenMethod);
      expect(src).not.toContain('presign-download');
      expect(src).not.toContain('/api/v2/artifacts/presign-download');
    }
    expect(/\bfetch\s*\(/.test(panelSrc)).toBe(false);
    expect(/\baxios\b/.test(panelSrc)).toBe(false);
    expect(panelSrc).not.toContain('.request(');
    expect(panelSrc).toContain('planRunCustomArtifactDownloadUrl');
    expect(panelSrc).toContain('planRunCustomArtifacts');

    const startIdx = clientSrc.indexOf('planRunCustomArtifacts: (');
    expect(startIdx).toBeGreaterThan(0);
    const newMethodsSlice = clientSrc.slice(startIdx, startIdx + 1600);
    expect(newMethodsSlice).toContain('/custom-artifacts');
    expect(newMethodsSlice).toContain('/custom-artifacts/download-url');
    expect(newMethodsSlice).not.toContain(forbiddenMethod);
    expect(newMethodsSlice).not.toContain('presign-download');
  });
});
