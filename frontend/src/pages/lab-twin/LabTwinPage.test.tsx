import { fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { describe, expect, it, vi } from 'vitest';
import { ThemeProvider } from '@/contexts/ThemeContext';
import LabTwinPage from './LabTwinPage';

vi.mock('@/features/lab-twin/engine/LabSceneEngine', () => {
  class MockLabSceneEngine {
    setTheme = vi.fn();
    setPreset = vi.fn();
    focusRack = vi.fn();
    selectAsset = vi.fn();
    patchRealtimeStatus = vi.fn();
    applyIntentFilter = vi.fn();
    dispose = vi.fn();
  }
  return { LabSceneEngine: MockLabSceneEngine };
});

function renderLabTwin(initialEntry = '/lab-twin') {
  return render(
    <ThemeProvider>
      <MemoryRouter initialEntries={[initialEntry]}>
        <Routes>
          <Route path="/lab-twin" element={<LabTwinPage />} />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );
}

describe('LabTwinPage', () => {
  it('渲染顶部机位切换、意图筛选与 2D 战术小地图，支持双向机架聚焦与翻面', () => {
    renderLabTwin();

    expect(screen.getByText('2D 平面战术小地图')).toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: '双室全景' }).length).toBeGreaterThanOrEqual(1);
    expect(screen.getByRole('button', { name: '异常告警' })).toBeInTheDocument();

    // 点击双向机架 B-4 聚焦
    fireEvent.click(screen.getByRole('button', { name: /B-4/ }));
    expect(screen.getByText(/Lab-B · B-4 \(正面\)/)).toBeInTheDocument();

    // 翻转至背面
    fireEvent.click(screen.getByRole('button', { name: /切换至背面视角/ }));
    expect(screen.getByText(/Lab-B · B-4 \(背面\)/)).toBeInTheDocument();
  });

  it('支持 URL 深链直达指定机架与共享 Hub 端口矩阵交互', () => {
    renderLabTwin('/lab-twin?rack=B-4&side=front&host=B-4-L1-through-hub_32_shared-2');

    expect(screen.getByTestId('lab-twin-detail-panel')).toBeInTheDocument();
    expect(screen.getByText('CH-A (端口 01 - 16)')).toBeInTheDocument();
    expect(screen.getByText('CH-B (端口 17 - 32)')).toBeInTheDocument();

    // 点击异常端口 23 显示设备详情与跳转链接
    fireEvent.click(screen.getByRole('button', { name: '23' }));
    expect(screen.getByText('SN-ERR-023')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /前往物理设备页查看/ })).toHaveAttribute(
      'href',
      '/devices?q=SN-ERR-023',
    );

    // 关闭详情面板
    fireEvent.click(screen.getByRole('button', { name: '关闭详情' }));
    expect(screen.queryByTestId('lab-twin-detail-panel')).not.toBeInTheDocument();
  });

  it('支持按专项或 IP 搜索快速定位到对应主机与专项卡片', () => {
    renderLabTwin();

    const input = screen.getByLabelText('搜索机架、主机 IP 或测试专项');
    fireEvent.change(input, { target: { value: 'MTBF' } });
    fireEvent.click(screen.getByRole('button', { name: /lab-a-host-01/ }));

    expect(screen.getByTestId('lab-twin-detail-panel')).toBeInTheDocument();
    expect(screen.getByText('MTBF 长稳')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /打开主机集群/ })).toHaveAttribute(
      'href',
      '/hosts?q=10.10.1.11',
    );
  });
});
