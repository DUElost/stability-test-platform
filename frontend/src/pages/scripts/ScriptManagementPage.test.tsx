import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import ScriptManagementPage from './ScriptManagementPage';
import { api, type ScriptEntry, type ToolPackageFamily } from '@/utils/api';
import type { ScriptUsage } from '@/utils/api/types';

const SCRIPTS: ScriptEntry[] = [
  {
    id: 1,
    name: 'monkey_test',
    version: '5.2.0',
    category: 'device',
    script_type: 'python',
    nfs_path: '/nfs/monkey_test/5.2.0',
    display_name: 'Monkey 启动',
    content_sha256: 'a'.repeat(64),
    package_sha256: '1'.repeat(64),
    is_active: true,
    default_params: { cycles: 10 },
    param_schema: {},
    tags: { role: 'specialty_init', specialties: ['monkey'], platforms: [] },
    parameter_projection: {
      script_name: 'monkey_test',
      script_version: '5.2.0',
      params: [],
      safe_debug: { steps: [{ params: { cycles: 10 } }], plan_settings: {}, watcher_policy: {} },
    },
  },
  {
    id: 10,
    name: 'monkey_test',
    version: '5.1.0',
    category: 'device',
    script_type: 'python',
    nfs_path: '/nfs/monkey_test/5.1.0',
    display_name: 'Monkey 启动',
    content_sha256: 'c'.repeat(64),
    package_sha256: '2'.repeat(64),
    is_active: true,
    default_params: { cycles: 5 },
    param_schema: {},
    tags: { role: 'specialty_init', specialties: ['monkey'], platforms: [] },
    parameter_projection: {
      script_name: 'monkey_test',
      script_version: '5.1.0',
      params: [],
      safe_debug: { steps: [{ params: { cycles: 5 } }], plan_settings: {}, watcher_policy: {} },
    },
  },
  {
    id: 2,
    name: 'device_prepare',
    version: '1.2.3',
    category: 'device',
    script_type: 'python',
    nfs_path: '/nfs/device_prepare/1.2.3',
    display_name: '环境准备',
    content_sha256: 'b'.repeat(64),
    package_sha256: null,
    is_active: true,
    default_params: {},
    param_schema: {},
    tags: { role: 'common_init', specialties: [], platforms: [] },
  },
  {
    id: 3,
    name: 'flash_firmware_unisoc',
    version: '2.0.0',
    category: 'host',
    script_type: 'python',
    nfs_path: '/nfs/flash_firmware_unisoc/2.0.0',
    display_name: '展锐刷机',
    content_sha256: 'd'.repeat(64),
    package_sha256: '3'.repeat(64),
    is_active: true,
    default_params: {},
    param_schema: {},
    tags: { role: 'ops', specialties: ['flash'], platforms: ['unisoc'] },
  },
];

const TOOL_PACKAGES: ToolPackageFamily[] = [
  {
    name: 'Scan-Result-GT',
    kind: 'tool',
    latest_version: '2026.12.01',
    active_version_count: 1,
    versions: [
      {
        version: '2026.12.01',
        artifact: 'Scan-Result-GT-2026.12.01.tar.gz',
        package_sha256: 'f'.repeat(64),
        script: 'scan_result_gt.py',
        python: '3.11',
        retired: false,
      },
      {
        version: '2026.10.01',
        artifact: 'Scan-Result-GT-2026.10.01.tar.gz',
        package_sha256: 'e'.repeat(64),
        script: 'scan_result_gt.py',
        python: '3.11',
        retired: true,
      },
    ],
  },
];

const authMock = vi.hoisted(() => ({ role: 'admin' }));

vi.mock('@/hooks/useAuthSession', () => ({
  useAuthSession: () => ({ data: { role: authMock.role } }),
}));

vi.mock('@/utils/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/utils/api')>();
  return {
    ...actual,
    api: {
      ...actual.api,
      scripts: {
        list: vi.fn(async () => SCRIPTS),
        listToolPackages: vi.fn(async () => TOOL_PACKAGES),
        usage: vi.fn(async () => ({ script_id: 1, days: 30, projects: [], versions: [] })),
        scan: vi.fn(),
      },
    },
  };
});

function renderAt(path: string) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[path]}>
        <ScriptManagementPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe('ScriptManagementPage 深链与族折叠（#3350 / W3-U4）', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.scripts.list).mockResolvedValue(SCRIPTS);
    vi.mocked(api.scripts.listToolPackages).mockResolvedValue(TOOL_PACKAGES);
    vi.mocked(api.scripts.usage).mockResolvedValue({
      script_id: 1,
      days: 30,
      projects: [],
      versions: [],
    });
  });

  it('?name=&version= 定位到指定脚本族并在抽屉内选中对应版本', async () => {
    renderAt('/script-management?name=monkey_test&version=5.1.0');

    await waitFor(() =>
      expect(screen.getByTestId('script-search')).toHaveValue('monkey_test'),
    );
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('安全参数 JSON')).toBeInTheDocument();
    expect(within(dialog).getByText('"cycles": 5', { exact: false })).toBeInTheDocument();
    expect(screen.queryByText('device_prepare')).not.toBeInTheDocument();

    // 在抽屉内切换到最新版本 5.2.0
    fireEvent.click(within(dialog).getByRole('button', { name: /5\.2\.0/ }));
    await waitFor(() =>
      expect(within(dialog).getByText('"cycles": 10', { exact: false })).toBeInTheDocument(),
    );
  });

  it('只给 ?name= 时只筛选，不自动打开详情抽屉', async () => {
    renderAt('/script-management?name=device_prepare');

    await waitFor(() =>
      expect(screen.getByTestId('script-search')).toHaveValue('device_prepare'),
    );
    await waitFor(() => expect(screen.getByText('1.2.3')).toBeInTheDocument());
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.queryByText('安全参数 JSON')).not.toBeInTheDocument();
  });

  it('按脚本族折叠多版本并移除 ADR-0051 手动新建版本按钮', async () => {
    renderAt('/script-management');

    // monkey_test 两个版本折叠为 1 行，展示最新版本 5.2.0 与「2 版本」标识
    expect(await screen.findByText('monkey_test')).toBeInTheDocument();
    expect(screen.getAllByText('monkey_test')).toHaveLength(1);
    expect(screen.getByText('2 版本')).toBeInTheDocument();
    expect(screen.getByText('5.2.0')).toBeInTheDocument();
    expect(screen.queryByText('5.1.0')).not.toBeInTheDocument();

    // ADR-0051：即便是 admin 也不存在手动「新建版本」按钮
    expect(screen.queryByRole('button', { name: '新建版本' })).not.toBeInTheDocument();
  });

  it('支持按角色 / 专项 / 平台筛选脚本族并可一键重置', async () => {
    renderAt('/script-management');
    expect(await screen.findByText('monkey_test')).toBeInTheDocument();

    // 按平台筛选「展锐 (UNISOC)」→ 仅留 flash_firmware_unisoc
    fireEvent.click(screen.getByTestId('script-filter-platform'));
    fireEvent.click(screen.getByRole('option', { name: /展锐 \(UNISOC\)/ }));

    await waitFor(() => {
      expect(screen.getByText('flash_firmware_unisoc')).toBeInTheDocument();
      expect(screen.queryByText('monkey_test')).not.toBeInTheDocument();
      expect(screen.queryByText('device_prepare')).not.toBeInTheDocument();
    });

    // 重置筛选恢复全部 3 族
    fireEvent.click(screen.getByRole('button', { name: /重置筛选/ }));
    await waitFor(() => {
      expect(screen.getByText('monkey_test')).toBeInTheDocument();
      expect(screen.getByText('device_prepare')).toBeInTheDocument();
    });
  });

  it('切换至「依赖包」页签消费 listToolPackages 并展示版本抽屉与失败态', async () => {
    renderAt('/script-management');
    await screen.findByText('monkey_test');

    // 未切到依赖包页签时不请求 tool-packages
    expect(api.scripts.listToolPackages).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId('scripts-tab-packages'));
    expect(await screen.findByText('Scan-Result-GT')).toBeInTheDocument();
    expect(screen.getByText('2026.12.01')).toBeInTheDocument();
    expect(screen.getByText('1 / 2')).toBeInTheDocument();

    // 点击「版本清单」打开只读抽屉，含活跃与已退役版本
    fireEvent.click(screen.getByRole('button', { name: '版本清单' }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('2026.10.01')).toBeInTheDocument();
    expect(within(dialog).getByText('已退役')).toBeInTheDocument();
  });

  it('全退役依赖包族展示「全部已退役」且不会以活跃态误标已退役版本（PR #4450 R1）', async () => {
    vi.mocked(api.scripts.listToolPackages).mockResolvedValueOnce([
      {
        name: 'Retired-Tool',
        kind: 'tool',
        latest_version: null,
        active_version_count: 0,
        versions: [
          {
            version: '1.1.0',
            artifact: 'Retired-Tool-1.1.0.tar.gz',
            package_sha256: 'd'.repeat(64),
            script: 'old.py',
            python: null,
            retired: true,
          },
        ],
      },
      {
        // 防卫性测试：即便后端旧缓存仍带 latest_version，active_version_count=0 也不得按活跃版渲染
        name: 'Stale-Retired-Tool',
        kind: 'tool',
        latest_version: '0.9.0',
        active_version_count: 0,
        versions: [
          {
            version: '0.9.0',
            artifact: 'Stale-Retired-Tool-0.9.0.tar.gz',
            package_sha256: 'c'.repeat(64),
            script: 'legacy.py',
            python: null,
            retired: true,
          },
        ],
      },
    ]);
    renderAt('/script-management?tab=packages');

    expect(await screen.findByText('Retired-Tool')).toBeInTheDocument();
    expect(screen.getByText('Stale-Retired-Tool')).toBeInTheDocument();
    expect(screen.getAllByText('全部已退役')).toHaveLength(2);
    expect(screen.queryByText('0.9.0')).not.toBeInTheDocument();
  });

  it('依赖包接口失败时显示错误态而非空表', async () => {
    vi.mocked(api.scripts.listToolPackages).mockRejectedValueOnce(new Error('manifest unreadable'));
    renderAt('/script-management?tab=packages');

    expect(await screen.findByText('加载依赖包清单失败')).toBeInTheDocument();
    expect(screen.queryByText('暂无外置依赖包')).not.toBeInTheDocument();
  });
});

/** 打开第一行脚本族（按字母排序第一行 = device_prepare 或指定行）的详情抽屉。 */
async function openScriptDetail(name: string) {
  const cell = await screen.findByText(name);
  const row = cell.closest('tr');
  expect(row).not.toBeNull();
  fireEvent.click(within(row as HTMLElement).getByRole('button', { name: '参数详情' }));
}

const usageResponse = (): ScriptUsage => ({ script_id: 1, days: 30, projects: [], versions: [] });

// #3496（B2-G8）：用量是版本退役的判断依据，失败不得呈现为「近 30 天无 Plan 使用记录」。
describe('ScriptManagementPage 用量空态（#3496）', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.scripts.list).mockResolvedValue(SCRIPTS);
    vi.mocked(api.scripts.usage).mockResolvedValue(usageResponse());
  });

  it('用量查询失败显示加载失败与重试，不显示「近 30 天无 Plan 使用记录」', async () => {
    vi.mocked(api.scripts.usage).mockRejectedValueOnce(new Error('usage down'));
    renderAt('/script-management');
    await openScriptDetail('monkey_test');

    expect(
      await screen.findByText('使用统计加载失败，暂无法判断近 30 天使用记录。'),
    ).toBeInTheDocument();
    expect(screen.queryByText('近 30 天无 Plan 使用记录')).not.toBeInTheDocument();

    // 重试入口真的重新取数（恢复后可见成功空态）
    vi.mocked(api.scripts.usage).mockResolvedValueOnce(usageResponse());
    fireEvent.click(screen.getByRole('button', { name: '重试' }));
    expect(await screen.findByText('近 30 天无 Plan 使用记录')).toBeInTheDocument();
  });

  it('用量查询成功且为空显示「近 30 天无 Plan 使用记录」（原空态语义不变）', async () => {
    renderAt('/script-management');
    await openScriptDetail('monkey_test');

    expect(await screen.findByText('近 30 天无 Plan 使用记录')).toBeInTheDocument();
  });
});

const secret = 'SYNTHETIC_SCRIPT_LIBRARY_SECRET_3656';
const secretScript: ScriptEntry = {
  id: 1,
  name: 'connect_wifi',
  version: '1.0.2',
  script_type: 'python',
  is_active: true,
  nfs_path: '/synthetic/connect_wifi/v1.0.2',
  content_sha256: 'sha',
  default_params: { password: secret },
  param_schema: { password: { default: secret, examples: [secret] } },
  parameter_projection: {
    script_name: 'connect_wifi',
    script_version: '1.0.2',
    params: [],
    safe_debug: {
      steps: [{ params: { password: null }, marker: 'SAFE_SERVER_LIBRARY' }],
      plan_settings: {},
      watcher_policy: {},
    },
  },
};

describe('B5 U3 安全脚本元数据', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.scripts.list).mockResolvedValue([secretScript]);
    vi.mocked(api.scripts.usage).mockResolvedValue({ projects: [] } as never);
  });

  it('展开抽屉只显示 safe_debug；保持 name/version 深链', async () => {
    renderAt('/script-management?name=connect_wifi&version=1.0.2');
    await screen.findByText('安全参数 JSON');
    expect(document.querySelector('pre')).toHaveTextContent('SAFE_SERVER_LIBRARY');
    expect(document.body.innerHTML).not.toContain(secret);
    expect(
      screen.getByRole('button', { name: '参数详情', hidden: true }),
    ).toHaveAttribute('aria-expanded', 'true');
  });

  it('缺少安全投影时不回退 raw schema/default', async () => {
    vi.mocked(api.scripts.list).mockResolvedValue([
      { ...secretScript, parameter_projection: undefined },
    ]);
    renderAt('/script-management');
    fireEvent.click(await screen.findByRole('button', { name: '参数详情' }));
    expect(await screen.findByText('安全投影不可用')).toBeVisible();
    expect(document.querySelector('pre')).toBeNull();
    expect(document.body.innerHTML).not.toContain(secret);
  });

  it('不再提供手动新建版本弹窗，避免暴露或回填原始敏感参数（ADR-0051）', async () => {
    renderAt('/script-management');
    await screen.findByText('connect_wifi');
    expect(screen.queryByRole('button', { name: '新建版本' })).not.toBeInTheDocument();
    expect(document.body.innerHTML).not.toContain(secret);
  });
});
