import { lazy } from 'react';
import {
  BrowserRouter,
  Routes,
  Route,
  Navigate,
  Outlet,
  useLocation,
  useParams,
} from 'react-router-dom';
import { Loader2 } from 'lucide-react';
import AppShell from '../layouts/AppShell';
import { RouteTitle } from '@/hooks/useDocumentTitle';
import { useAuthSession } from '@/hooks/useAuthSession';
import { InlineError } from '@/components/ui/error-state';
import { Skeleton } from '@/components/ui/skeleton';
import { resolveAuthGate } from './authGate';
import { LegacyResultsRedirect, LegacyTestSuitesRedirect } from './legacyRedirects';

// Auth pages stay as static imports (always needed on first load)
import LoginPage from '../pages/auth/LoginPage';
import RegisterPage from '../pages/auth/RegisterPage';

// All other pages use React.lazy for route-level code splitting
const Dashboard = lazy(() => import('../pages/Dashboard'));
const RunReportPage = lazy(() => import('../pages/runs/RunReportPage'));
const HostsPage = lazy(() => import('../pages/hosts/HostsPage'));
const DevicesPage = lazy(() => import('../pages/devices/DevicesPage'));
const NetworkSupplyPage = lazy(() => import('../pages/network-supply/NetworkSupplyPage'));
const UsersPage = lazy(() => import('../pages/users/UsersPage'));
const NotificationsPage = lazy(() => import('../pages/notifications/NotificationsPage'));
const SettingsPage = lazy(() => import('../pages/settings/SettingsPage'));
const ChangePasswordPage = lazy(() => import('../pages/account/ChangePasswordPage'));
const SchedulesPage = lazy(() => import('../pages/schedules/SchedulesPage'));
const AuditLogPage = lazy(() => import('../pages/audit/AuditLogPage'));
const NotFoundPage = lazy(() => import('../pages/NotFoundPage'));
const IssueTrackerPage = lazy(() => import('../pages/issues/IssueTrackerPage'));
const FileServerPage = lazy(() => import('../pages/storage/FileServerPage'));
// ADR-0020 Plan 层页面
const PlanListPage = lazy(() => import('../pages/orchestration/PlanListPage'));
const PlanEditPage = lazy(() => import('../pages/orchestration/PlanEditPage'));
const PlanExecutePage = lazy(() => import('../pages/execution/PlanExecutePage'));
const PlanRunListPage = lazy(() => import('../pages/execution/PlanRunListPage'));
const PlanRunDetailPage = lazy(() => import('../pages/execution/PlanRunDetailPage'));
const PlanRunLogsPage = lazy(() => import('../pages/execution/PlanRunLogsPage'));
const ScriptManagementPage = lazy(() => import('../pages/scripts/ScriptManagementPage'));
// ADR-0029 P2 项目管理
const ProjectsPage = lazy(() => import('../pages/projects/ProjectsPage'));
const ProjectDetailPage = lazy(() => import('../pages/projects/ProjectDetailPage'));
// ADR-0030 P2 用例套件详情（列表收口至 /orchestration/plans?specialty=mtbf&tab=suites）
const TestSuiteDetailPage = lazy(() => import('../pages/suites/TestSuiteDetailPage'));
// ADR-0031 平台 AI 助手
const AssistantPage = lazy(() => import('../pages/assistant/AssistantPage'));
const AssistantApprovalsPage = lazy(() => import('../pages/assistant/AssistantApprovalsPage'));
const AiAssistantSettingsPage = lazy(() => import('../pages/settings/AiAssistantSettingsPage'));

function AuthGateLoading() {
  return (
    <div
      className="flex min-h-screen flex-col bg-background"
      role="status"
      aria-label="校验登录状态中"
    >
      <div className="flex h-14 items-center justify-between border-b border-border px-6">
        <Skeleton className="h-5 w-32" />
        <div className="flex items-center gap-3">
          <Skeleton className="h-8 w-20 rounded-full" />
          <Skeleton className="h-8 w-8 rounded-full" />
        </div>
      </div>
      <div className="flex flex-1 gap-6 p-6">
        <div className="hidden w-52 shrink-0 space-y-3 md:block">
          <Skeleton className="h-8 w-full" />
          <Skeleton className="h-8 w-4/5" />
          <Skeleton className="h-8 w-3/4" />
        </div>
        <div className="flex-1 space-y-4">
          <div className="flex items-center gap-2 text-xs text-muted-foreground">
            <Loader2 className="h-3.5 w-3.5 animate-spin" />
            校验登录状态中...
          </div>
          <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
            <Skeleton className="h-24 rounded-lg" />
            <Skeleton className="h-24 rounded-lg" />
            <Skeleton className="h-24 rounded-lg" />
            <Skeleton className="h-24 rounded-lg" />
          </div>
          <Skeleton className="h-64 w-full rounded-xl" />
        </div>
      </div>
    </div>
  );
}

/** #3226：会话状态暂时无法确定时的门（不是登录页，也不丢深链）。 */
function AuthGateTransient({ onRetry }: { onRetry: () => void }) {
  return (
    <div className="flex min-h-screen items-center justify-center bg-background p-6">
      <div className="w-full max-w-md">
        <InlineError
          message="暂时无法确认登录状态（服务不可用或网络异常）。会话未失效，可稍后重试。"
          onRetry={onRetry}
        />
      </div>
    </div>
  );
}

// 未登录访问受保护路由 → /login 并携带来源（登录成功后回跳深链，GUI 评测 2026-09-14）
function loginRedirectState(location: { pathname: string; search: string; hash: string }) {
  return { from: location.pathname + location.search + location.hash };
}

// 受保护的路由组件
function ProtectedRoute() {
  const sessionQ = useAuthSession();
  const location = useLocation();
  const gate = resolveAuthGate(sessionQ);
  if (gate === 'loading') return <AuthGateLoading />;
  // #3226：探活瞬时失败（5xx/断网/超时）不得当成未登录——留在原地并给重试，
  // 否则控制面部署/抖动窗口里每个刷新都会被弹回登录页重填口令。
  if (gate === 'transient')
    return <AuthGateTransient onRetry={() => void sessionQ.refetch()} />;
  return gate === 'authorized' ? (
    <Outlet />
  ) : (
    <Navigate to="/login" replace state={loginRedirectState(location)} />
  );
}

// Admin-only route guard: admin 角色放行,非 admin 重定向首页
function AdminRoute() {
  const sessionQ = useAuthSession();
  const location = useLocation();
  const gate = resolveAuthGate(sessionQ);
  if (gate === 'loading') return <AuthGateLoading />;
  if (gate === 'transient')
    return <AuthGateTransient onRetry={() => void sessionQ.refetch()} />;
  if (gate !== 'authorized')
    return <Navigate to="/login" replace state={loginRedirectState(location)} />;
  return sessionQ.data?.role === 'admin' ? <Outlet /> : <Navigate to="/" replace />;
}

// 公开路由组件（已登录用户重定向到首页）
/**
 * #2420：`/runs/:runId/report` 里的 id 一直是 **JobInstance.id**（端点与
 * `RecentRun.run_id` 同口径），权威形状因此是 `/jobs/:jobId/report`。旧路径只作
 * **重定向**保留（书签/历史深链不 404），刻意不做"两条都能渲染"的第二权威——那正是
 * 本单第 4 项（产物下载双路由）批评的形态。查询串一并带过去（`?planRun=` 的归属校验
 * 不能因为换路径而丢掉）。
 */
function LegacyJobReportRedirect() {
  const { runId } = useParams<{ runId: string }>();
  const { search } = useLocation();
  return <Navigate to={`/jobs/${runId}/report${search}`} replace />;
}

function PublicRoute() {
  const sessionQ = useAuthSession();
  if (sessionQ.isLoading) return <AuthGateLoading />;
  return sessionQ.isSuccess ? <Navigate to="/" replace /> : <Outlet />;
}

export default function AppRouter() {
  return (
    <BrowserRouter>
      {/* #2363：路由级标题的**唯一**登记点——页面不需要（也不该）各自记得调 */}
      <RouteTitle />
      <Routes>
        {/* 公开路由 */}
        <Route element={<PublicRoute />}>
          <Route path="/login" element={<LoginPage />} />
          <Route path="/register" element={<RegisterPage />} />
        </Route>

        {/* 受保护的路由 */}
        <Route element={<ProtectedRoute />}>
          <Route path="/" element={<AppShell />}>
            <Route index element={<Dashboard />} />

            <Route path="jobs/:jobId/report" element={<RunReportPage />} />
            {/* 旧形状只重定向，不再是一条独立入口（#2420） */}
            <Route path="runs/:runId/report" element={<LegacyJobReportRedirect />} />

            <Route path="script-management" element={<ScriptManagementPage />} />
            {/* B19 / W2-U1：/test-suites 无损重定向至测试方案 MTBF 套件页签；详情页保持直连 */}
            <Route path="test-suites" element={<LegacyTestSuitesRedirect />} />
            <Route path="test-suites/:suiteId" element={<TestSuiteDetailPage />} />

            {/* ADR-0029 P2 项目管理（页面级筛选，无全局选择器） */}
            <Route path="projects" element={<ProjectsPage />} />
            <Route path="projects/:projectKey" element={<ProjectDetailPage />} />

            <Route path="hosts" element={<HostsPage />} />
            <Route path="devices" element={<DevicesPage />} />
            {/* B19 / W2-U1：/results 无损重定向至结果与问题「结果概览」页签 */}
            <Route path="results" element={<LegacyResultsRedirect />} />
            <Route path="account/password" element={<ChangePasswordPage />} />
            {/* #1196：通知记录是普通用户的日常读取（后端 logs 端点本就仅要求登录）；
                页面内部再按角色收窄——配置页签（渠道/规则）仅 admin 可见 */}
            <Route path="notifications" element={<NotificationsPage />} />
            <Route path="schedules" element={<SchedulesPage />} />
            <Route path="issue-tracker" element={<IssueTrackerPage />} />
            <Route path="assistant" element={<AssistantPage />} />

            {/* Admin-only routes */}
            <Route element={<AdminRoute />}>
              <Route path="users" element={<UsersPage />} />
              <Route path="assistant/approvals" element={<AssistantApprovalsPage />} />
              <Route path="settings" element={<SettingsPage />} />
              <Route path="settings/ai-assistant" element={<AiAssistantSettingsPage />} />
              <Route path="audit" element={<AuditLogPage />} />
              <Route path="storage" element={<FileServerPage />} />
              {/* #2360 / ADR-0066 D7.1：网络供给（/network-supply）全接口 admin-only，
                  入口隐藏之外直连 URL 也按 admin 门控；/wifi 保留重定向兼容旧链接。 */}
              <Route path="network-supply" element={<NetworkSupplyPage />} />
              <Route path="wifi" element={<Navigate to="/network-supply" replace />} />
            </Route>

            {/* ADR-0020 Plan 路由 */}
            <Route path="orchestration">
              <Route path="plans" element={<PlanListPage />} />
              <Route path="plans/:id" element={<PlanEditPage />} />
            </Route>
            <Route path="execution">
              <Route path="plan-execute" element={<PlanExecutePage />} />
              <Route path="plan-runs" element={<PlanRunListPage />} />
              <Route path="plan-runs/:runId" element={<PlanRunDetailPage />} />
              <Route path="plan-runs/:runId/logs" element={<PlanRunLogsPage />} />
            </Route>

            {/* 404 */}
            <Route path="*" element={<NotFoundPage />} />
          </Route>
        </Route>

        <Route path="*" element={<Navigate to="/login" replace />} />
      </Routes>
    </BrowserRouter>
  );
}
