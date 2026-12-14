/**
 * #1197 — 折叠分组内链接退出键盘焦点顺序（inert），展开后恢复。
 */
import { fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it, vi } from 'vitest';
import Sidebar from './Sidebar';

const mocks = vi.hoisted(() => ({ role: 'admin' }));

vi.mock('@/hooks/useAuthSession', () => ({
  useAuthSession: () => ({ data: { id: 1, username: 'tester', role: mocks.role } }),
}));

function renderSidebar() {
  return render(
    <MemoryRouter initialEntries={['/']}>
      <Sidebar onNavigate={vi.fn()} collapsed={false} />
    </MemoryRouter>,
  );
}

describe('Sidebar 折叠分组焦点顺序（#1197）', () => {
  it('手动折叠分组后内容容器带 inert，再展开后移除；链接仍在 DOM（不卸载）', () => {
    renderSidebar();

    const groupToggle = screen.getByRole('button', { name: '资源管理' });
    expect(groupToggle).toHaveAttribute('aria-expanded', 'true');

    const content = groupToggle.nextElementSibling as HTMLElement;
    expect(content).not.toHaveAttribute('inert');

    fireEvent.click(groupToggle);
    expect(groupToggle).toHaveAttribute('aria-expanded', 'false');
    expect(content).toHaveAttribute('inert');
    // 关键：链接仍是挂载状态（inert 只退焦点顺序，不卸载）——直接查 DOM 规避 jsdom 对 inert 的可见性推导差异
    expect(content.querySelectorAll('a').length).toBeGreaterThan(0);

    fireEvent.click(groupToggle);
    expect(groupToggle).toHaveAttribute('aria-expanded', 'true');
    expect(content).not.toHaveAttribute('inert');
  });
});

describe('admin-only 入口按角色隐藏（#2360）', () => {
  it('user 角色看不到网络供给与文件服务器；admin 看得到', () => {
    // 折叠分组的链接仍在 DOM（#1197 只退焦点顺序），所以直接按文案查即可
    mocks.role = 'user';
    const { unmount } = renderSidebar();
    expect(screen.queryByText('网络供给')).not.toBeInTheDocument();
    expect(screen.queryByText('文件服务器')).not.toBeInTheDocument();
    unmount();

    mocks.role = 'admin';
    renderSidebar();
    expect(screen.getByText('网络供给')).toBeInTheDocument();
    expect(screen.getByText('文件服务器')).toBeInTheDocument();
  });
});

describe('Sidebar AI 助手固定入口交互（#4117 U1-3）', () => {
  it('移动端点击 AI 助手触发 onNavigate 收起抽屉，桌面收起态提供 title 提示', () => {
    const onNavigate = vi.fn();
    const { rerender } = render(
      <MemoryRouter initialEntries={['/']}>
        <Sidebar onNavigate={onNavigate} collapsed={false} isMobile />
      </MemoryRouter>,
    );
    const link = screen.getByRole('link', { name: 'AI 助手' });
    fireEvent.click(link);
    expect(onNavigate).toHaveBeenCalledTimes(1);

    rerender(
      <MemoryRouter initialEntries={['/']}>
        <Sidebar onNavigate={onNavigate} collapsed isMobile={false} />
      </MemoryRouter>,
    );
    expect(screen.getByRole('link', { name: 'AI 助手' })).toHaveAttribute('title', 'AI 助手');
  });
});

describe('Sidebar 4 组 12 页全部默认展开（Batch B19 / W2-U1）', () => {
  it('首页挂载时 4 个中性业务分组均默认展开，不再存在「更多功能」且含 12 个导航入口', () => {
    mocks.role = 'admin';
    renderSidebar();
    expect(screen.getByRole('button', { name: '概览与项目' })).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByRole('button', { name: '测试与执行' })).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByRole('button', { name: '分析报告' })).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByRole('button', { name: '资源管理' })).toHaveAttribute('aria-expanded', 'true');
    expect(screen.queryByRole('button', { name: '更多功能' })).not.toBeInTheDocument();
    expect(screen.queryByText('测试结果')).not.toBeInTheDocument();
    expect(screen.queryByText('用例套件')).not.toBeInTheDocument();

    const nav = screen.getByRole('navigation');
    expect(nav.querySelectorAll('a')).toHaveLength(12);
  });
});

describe('Sidebar 保留列表路由最近筛选条件', () => {
  it('从筛选后的专项任务进入详情后，侧边栏「专项任务」链接仍保留原筛选参数', () => {
    window.sessionStorage.clear();
    const { rerender } = render(
      <MemoryRouter initialEntries={['/execution/plan-runs?project=P532AA']}>
        <Sidebar onNavigate={vi.fn()} collapsed={false} />
      </MemoryRouter>,
    );
    expect(screen.getByRole('link', { name: '专项任务' })).toHaveAttribute(
      'href',
      '/execution/plan-runs?project=P532AA',
    );

    rerender(
      <MemoryRouter initialEntries={['/execution/plan-runs/123']}>
        <Sidebar onNavigate={vi.fn()} collapsed={false} />
      </MemoryRouter>,
    );
    expect(screen.getByRole('link', { name: '专项任务' })).toHaveAttribute(
      'href',
      '/execution/plan-runs?project=P532AA',
    );
  });
});

describe('Sidebar 桌面收起态导航图标居中回归', () => {
  it('collapsed=true 且非移动端时导航链接透传居中样式，不再左偏错位', () => {
    mocks.role = 'admin';
    render(
      <MemoryRouter initialEntries={['/']}>
        <Sidebar onNavigate={vi.fn()} collapsed isMobile={false} />
      </MemoryRouter>,
    );
    const dashboardLink = screen.getByRole('link', { name: '运行概览' });
    const classes = dashboardLink.className.split(/\s+/);
    expect(classes).toContain('justify-center');
    expect(classes).toContain('gap-0');
  });
});
