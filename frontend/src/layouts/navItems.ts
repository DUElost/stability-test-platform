import type { ElementType } from 'react';
import {
  AlertCircle,
  CalendarClock,
  Code2,
  FileBox,
  FolderKanban,
  HardDrive,
  LayoutDashboard,
  ListTodo,
  Rocket,
  Server,
  Smartphone,
  Wifi,
} from 'lucide-react';
import { ENTITY_LABELS, NAV_GROUP_LABELS } from '@/constants/entityLabels';

export interface NavItem {
  path: string;
  label: string;
  icon: ElementType;
  /** 与 router AdminRoute 对齐，非 admin 不展示 */
  adminOnly?: boolean;
}

export interface NavGroup {
  label: string;
  items: NavItem[];
  /** 可选默认折叠标记；4 组 12 页导航下所有业务分组默认展开 */
  defaultCollapsed?: boolean;
}

/**
 * 4 组 12 页侧栏导航（Batch B19 / W2-U1，总纲 §3.1；AI 助手在 Sidebar 置顶）。
 * 路由 path 全部保持向后兼容，`/results` 与 `/test-suites` 由路由器无损重定向。
 */
export const navGroups: NavGroup[] = [
  {
    label: NAV_GROUP_LABELS.overviewAndProjects,
    items: [
      { path: '/', label: ENTITY_LABELS.dashboard, icon: LayoutDashboard },
      { path: '/projects', label: ENTITY_LABELS.project, icon: FolderKanban },
    ],
  },
  {
    label: NAV_GROUP_LABELS.testAndExecution,
    items: [
      { path: '/orchestration/plans', label: ENTITY_LABELS.plan, icon: FileBox },
      { path: '/execution/plan-execute', label: ENTITY_LABELS.planExecute, icon: Rocket },
      { path: '/execution/plan-runs', label: ENTITY_LABELS.planRun, icon: ListTodo },
      { path: '/schedules', label: ENTITY_LABELS.schedule, icon: CalendarClock },
    ],
  },
  {
    label: NAV_GROUP_LABELS.analyticsAndReports,
    items: [
      { path: '/issue-tracker', label: ENTITY_LABELS.issueTracker, icon: AlertCircle },
    ],
  },
  {
    label: NAV_GROUP_LABELS.resourceManagement,
    items: [
      { path: '/devices', label: ENTITY_LABELS.device, icon: Smartphone },
      { path: '/hosts', label: ENTITY_LABELS.host, icon: Server },
      { path: '/script-management', label: ENTITY_LABELS.script, icon: Code2 },
      // #2360 / ADR-0066 D7：页面全部接口 admin-only，入口对非 admin 隐藏——
      // /wifi 升级为 /network-supply，路由保留旧路径重定向。
      { path: '/network-supply', label: ENTITY_LABELS.networkSupply, icon: Wifi, adminOnly: true },
      { path: '/storage', label: ENTITY_LABELS.fileServer, icon: HardDrive, adminOnly: true },
    ],
  },
];
