/**
 * #2363 —— 路由级标题表：缺口路由有标题、名字与侧栏同源、深路径赢过前缀。
 */
import { describe, expect, it } from 'vitest';

import { navGroups } from '@/layouts/navItems';
import { resolveRouteTitle } from './routeTitles';

describe('resolveRouteTitle (#2363 / B19 W2-U1)', () => {
  it('issue 点名的三条缺口路由都有中性化同源标题', () => {
    expect(resolveRouteTitle('/execution/plan-execute')).toBe('发起测试');
    expect(resolveRouteTitle('/issue-tracker')).toBe('结果与问题');
    expect(resolveRouteTitle('/hosts')).toBe('主机集群');
  });

  it('侧栏 4 组 12 页每一条导航路径都能解析出同名标题（新增路由不会再漏）', () => {
    expect(navGroups).toHaveLength(4);
    const items = navGroups.flatMap((group) => group.items);
    expect(items).toHaveLength(12);
    for (const item of items) {
      expect(resolveRouteTitle(item.path), `路由 ${item.path} 无标题`).toBe(item.label);
    }
  });

  it('更深的路由赢过前缀（/settings/ai-assistant 不被 /settings 抢走）', () => {
    expect(resolveRouteTitle('/settings/ai-assistant')).toBe('AI 助手设置');
    expect(resolveRouteTitle('/settings')).toBe('系统设置');
    expect(resolveRouteTitle('/assistant/approvals')).toBe('AI 助手审批');
    expect(resolveRouteTitle('/assistant')).toBe('AI 助手');
    expect(resolveRouteTitle('/')).toBe('运行概览');
  });

  it('参数段匹配详情页与重定向过渡标题；未登记路径返回 null（留给页面 claim）', () => {
    expect(resolveRouteTitle('/execution/plan-runs/409/logs')).toBe('专项任务日志');
    expect(resolveRouteTitle('/execution/plan-runs/409')).toBe('专项任务详情');
    expect(resolveRouteTitle('/orchestration/plans/12')).toBe('测试方案编辑');
    expect(resolveRouteTitle('/test-suites/7')).toBe('用例套件详情');
    expect(resolveRouteTitle('/projects/STP')).toBe('项目详情');
    // 旧重定向路由仍登记过渡标题
    expect(resolveRouteTitle('/results')).toBe('结果概览');
    expect(resolveRouteTitle('/test-suites')).toBe('用例套件');
    // #2660：权威形状是 jobs/:jobId/report（旧 runs/:runId/report 只剩重定向，
    // 仍登记一份给跳转过程用）
    expect(resolveRouteTitle('/jobs/abc/report')).toBe('单机作业报告');
    expect(resolveRouteTitle('/runs/abc/report')).toBe('单机作业报告');
    expect(resolveRouteTitle('/totally-unknown/deep/x')).toBeNull();
  });
});
