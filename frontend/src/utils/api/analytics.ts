import apiClient from './client';
import type {
  ResultsSummary,
  IssueLedgerPage,
  IssueLedgerQueryParams,
  ActivityResponse,
  CompletionTrendResponse,
  DashboardSummary,
  FileServerOverview,
  HostFailureRateResponse,
  PlanFailedDevicesResponse,
  PlanRunFailedDeviceTrendResponse,
  PlanRunPassRateTrendResponse,
  RiskTrend,
} from './types';

export const results = {
  summary: (limit?: number, projectKey?: string) =>
    apiClient.get<ResultsSummary>('/results/summary', {
      params: {
        ...(limit ? { limit } : {}),
        ...(projectKey ? { project_key: projectKey } : {}),
      },
    }).then(r => r.data),
  /** ADR-0029 P2：项目级风险趋势（按天 S/A/B，run 级 DLE 权威聚合）。 */
  riskTrend: (projectKey?: string, days: number = 30) =>
    apiClient.get<RiskTrend>('/results/risk-trend', {
      params: {
        days,
        ...(projectKey ? { project_key: projectKey } : {}),
      },
    }).then(r => r.data),
  /** B20 W3-U3：终态问题台账只读聚合查询（issue_signature / issue_occurrence）。 */
  issues: (params: IssueLedgerQueryParams = {}) => {
    const clean: Record<string, string | number> = {};
    if (params.project_key?.trim()) clean.project_key = params.project_key.trim();
    if (params.specialty_key?.trim()) clean.specialty_key = params.specialty_key.trim();
    if (params.build_version?.trim()) clean.build_version = params.build_version.trim();
    if (params.platform?.trim()) clean.platform = params.platform.trim();
    if (params.risk_level?.trim()) clean.risk_level = params.risk_level.trim();
    if (params.root_plan_run_id != null) clean.root_plan_run_id = params.root_plan_run_id;
    if (params.q?.trim()) clean.q = params.q.trim();
    if (params.skip != null) clean.skip = params.skip;
    if (params.limit != null) clean.limit = params.limit;
    return apiClient.get<IssueLedgerPage>('/results/issues', { params: clean }).then(r => r.data);
  },
};

export const stats = {
  activity: (hours: number = 24) =>
    apiClient.get<ActivityResponse>('/stats/activity', { params: { hours } }).then(r => r.data),
  completionTrend: (days: number = 7) =>
    apiClient.get<CompletionTrendResponse>('/stats/completion-trend', { params: { days } }).then(r => r.data),
  dashboardSummary: () =>
    apiClient.get<DashboardSummary>('/stats/dashboard-summary').then(r => r.data),
  fileServer: (hours: number = 6) =>
    apiClient.get<FileServerOverview>('/stats/file-server', { params: { hours } }).then(r => r.data),
  hostFailureRate: (days: number = 30, limit: number = 10) =>
    apiClient.get<HostFailureRateResponse>('/stats/host-failure-rate', { params: { days, limit } }).then(r => r.data),
  planFailedDevices: (days: number = 30, limit: number = 10) =>
    apiClient.get<PlanFailedDevicesResponse>('/stats/plan-failed-devices', { params: { days, limit } }).then(r => r.data),
  planRunFailedDeviceTrend: (days: number = 30) =>
    apiClient.get<PlanRunFailedDeviceTrendResponse>('/stats/plan-run-failed-device-trend', { params: { days } }).then(r => r.data),
  /** ADR-0048 v1.1（#2982）：运行通过率趋势，纯展示指标，与失败设备数趋势双口径并存。 */
  planRunPassRateTrend: (days: number = 30) =>
    apiClient.get<PlanRunPassRateTrendResponse>('/stats/plan-run-pass-rate-trend', { params: { days } }).then(r => r.data),
};
