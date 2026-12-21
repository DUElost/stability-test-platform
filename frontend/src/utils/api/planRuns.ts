import apiClient from './client';
import { NO_TIMEOUT } from './timeouts';
import { unwrapApiResponse } from './client';
import type {
  PlanRun,
  PlanRunStatus,
  PlanRunListPage,
  PlanJobInstance,
  PlanRunSummary,
  JobArtifactEntry,
  PlanChain,
  PlanRunTimeline,
  PlanRunEventsPayload,
  PlanRunDevicesPayload,
  PlanRunDevicesMinimapPayload,
  PlanRunJobDetail,
  PlanRunJobTimelinePayload,
  PlanRunJobWatcherSignalsPayload,
  WatcherSummary,
  WatcherTimeScope,
  PlanRunLogEventsPayload,
  TestCaseResultsPayload,
  JobManualActionResult,
  PlanRunAbortInput,
  PlanRunAbortResult,
  ParameterProjection,
  PlanRunDispatchRetryResult,
  EventStage,
  EventSeverity,
  DeviceUiStatus,
  DeviceLinkStatus,
  CrashDetailEntry,
  DedupStatusPayload,
  DedupScanTriggerPayload,
  DedupMergeTriggerPayload,
  DedupExtractPayload,
  PlanRunTree,
  PlanRunTreeResolve,
  PlanRunDeriveChildInput,
  PlanRunAttachChildInput,
} from './types';

export interface ListPlanRunEventsParams {
  stage?: EventStage | 'all';
  severity?: EventSeverity | 'all';
  /** 关键字（大小写不敏感），匹配 title / description / device_serial。 */
  search?: string;
  limit?: number;
  offset?: number;
}

export type PlanRunDeviceSortBy =
  | 'device_id'
  | 'serial'
  | 'status'
  | 'link_status'
  | 'host_id'
  | 'log_signal_count'
  | 'patrol_cycle_count';

export interface ListPlanRunDevicesParams {
  /** 执行维度 — 过滤 `job_exec_status`（支持单值、逗号并集或 `lost_or_backoff`）。 */
  status?: DeviceUiStatus | 'all' | 'lost_or_backoff' | string;
  /** 连接维度 — 过滤 `device_link_status`（支持单值、逗号并集或 `abnormal` / `not_online`）。 */
  link_status?: DeviceLinkStatus | 'all' | 'abnormal' | 'not_online' | string;
  host_id?: string | 'all';
  /** 按设备串号字面子串过滤（大小写不敏感）。 */
  q?: string;
  sort_by?: PlanRunDeviceSortBy;
  sort_dir?: 'asc' | 'desc';
  skip?: number;
  limit?: number;
}

/**
 * 列表 status 筛选：持久化 PlanRunStatus，或投影态 `finishing`
 * （ADR-0065 / #4206 U2 catalog；U3 前端消费）。
 */
export type PlanRunListStatusFilter = PlanRunStatus | 'finishing';

export interface ListPlanRunsParams {
  skip?: number;
  limit?: number;
  planId?: number;
  /** 单值或多值（排队中 = QUEUED+PRECHECK；收尾中 = finishing） */
  status?: PlanRunListStatusFilter | PlanRunListStatusFilter[];
  projectKey?: string;
  /** Run ID / Plan 名 / 触发者 */
  q?: string;
  runType?: string;
  startedAfter?: string;
}

function buildPlanRunListParams(params: ListPlanRunsParams): URLSearchParams {
  const sp = new URLSearchParams();
  sp.set('skip', String(params.skip ?? 0));
  sp.set('limit', String(params.limit ?? 50));
  if (params.planId != null) sp.set('plan_id', String(params.planId));
  if (params.projectKey) sp.set('project_key', params.projectKey);
  if (params.q?.trim()) sp.set('q', params.q.trim());
  if (params.runType) sp.set('run_type', params.runType);
  if (params.startedAfter) sp.set('started_after', params.startedAfter);
  const statuses = params.status == null
    ? []
    : Array.isArray(params.status)
      ? params.status
      : [params.status];
  for (const s of statuses) {
    sp.append('status', s);
  }
  return sp;
}

export const planRuns = {
  /** 分页列表（含 total / stats）。 */
  listPage: (params: ListPlanRunsParams = {}) =>
    unwrapApiResponse<PlanRunListPage>(
      apiClient.get(`/plan-runs?${buildPlanRunListParams(params).toString()}`),
    ),

  /**
   * 兼容旧调用：返回当前页 items。
   * 新列表页请用 `listPage` 拿 total/stats。
   */
  list: async (
    skip = 0,
    limit = 50,
    planId?: number,
    status?: PlanRunListStatusFilter | PlanRunListStatusFilter[],
    projectKey?: string,
    q?: string,
  ) => {
    const page = await planRuns.listPage({ skip, limit, planId, status, projectKey, q });
    return page.items;
  },

  /**
   * PlanRun 详情。
   *
   * #2623：`includeJobs: false` 时不取内嵌 jobs（实测占响应 98.9%，且仓内零消费方）；
   * 省略该选项 = 保持既有契约（默认 True，仓外调用方不受影响）。
   */
  get: (id: number, opts?: { includeJobs?: boolean }) =>
    unwrapApiResponse<PlanRun>(
      apiClient.get(`/plan-runs/${id}`, {
        params: opts?.includeJobs === false ? { include_jobs: false } : undefined,
      }),
    ),

  listJobs: (runId: number) =>
    unwrapApiResponse<PlanJobInstance[]>(apiClient.get(`/plan-runs/${runId}/jobs`)),

  jobParameterProjection: (runId: number, jobId: number) =>
    unwrapApiResponse<ParameterProjection>(
      apiClient.get(`/plan-runs/${runId}/jobs/${jobId}/parameter-projection`),
    ),

  getSummary: (runId: number) =>
    unwrapApiResponse<PlanRunSummary>(apiClient.get(`/plan-runs/${runId}/summary`)),

  exportReport: async (runId: number, format: 'markdown' | 'json' = 'markdown') => {
    const response = await apiClient.get(`/plan-runs/${runId}/report/export`, {
      params: { format },
      responseType: 'blob',
      timeout: NO_TIMEOUT, // #1199：报表导出体量不可控，豁免应用层超时
    });
    return response.data as Blob;
  },

  // ── ADR-0021/0022 C5a₂ aggregation endpoints ──
  getChain: (runId: number) =>
    unwrapApiResponse<PlanChain>(apiClient.get(`/plan-runs/${runId}/chain`)),

  getTimeline: (runId: number) =>
    unwrapApiResponse<PlanRunTimeline>(apiClient.get(`/plan-runs/${runId}/timeline`)),

  getEvents: (runId: number, params: ListPlanRunEventsParams = {}) =>
    unwrapApiResponse<PlanRunEventsPayload>(
      apiClient.get(`/plan-runs/${runId}/events`, { params: cleanParams(params) }),
    ),

  getDevices: (runId: number, params: ListPlanRunDevicesParams = {}) =>
    unwrapApiResponse<PlanRunDevicesPayload>(
      apiClient.get(`/plan-runs/${runId}/devices`, { params: cleanParams(params) }),
    ),

  /** #83 / #4117 B2-3：独立轻量全集 Minimap（7 字段设备格子 + 全局 facets/hosts/stuck）。 */
  getDevicesMinimap: (runId: number) =>
    unwrapApiResponse<PlanRunDevicesMinimapPayload>(
      apiClient.get(`/plan-runs/${runId}/devices/minimap`),
    ),

  /** #83 / #4117 B2-3：单 Job 完整详情（含 `(runId, jobId)` 归属校验）。 */
  getJobDetail: (runId: number, jobId: number) =>
    unwrapApiResponse<PlanRunJobDetail>(
      apiClient.get(`/plan-runs/${runId}/jobs/${jobId}`),
    ),

  /** #83 / #4117 B2-3：单 Job 延迟加载有上限阶段时间线。 */
  getJobTimeline: (runId: number, jobId: number, params: { skip?: number; limit?: number } = {}) =>
    unwrapApiResponse<PlanRunJobTimelinePayload>(
      apiClient.get(`/plan-runs/${runId}/jobs/${jobId}/timeline`, { params: cleanParams(params) }),
    ),

  /** #83 / #4117 B2-3：单 Job 延迟加载有上限 Watcher 异常明细。 */
  getJobWatcherSignals: (
    runId: number,
    jobId: number,
    params: { skip?: number; limit?: number; category?: string } = {},
  ) =>
    unwrapApiResponse<PlanRunJobWatcherSignalsPayload>(
      apiClient.get(`/plan-runs/${runId}/jobs/${jobId}/watcher-signals`, {
        params: cleanParams(params),
      }),
    ),

  getWatcherSummary: (runId: number, timeScope: WatcherTimeScope = 'all') =>
    unwrapApiResponse<WatcherSummary>(
      apiClient.get(`/plan-runs/${runId}/watcher-summary`, {
        params: { time_scope: timeScope },
      }),
    ),

  getLogEvents: (
    runId: number,
    params: { skip?: number; limit?: number; state?: string; platform?: string } = {},
  ) =>
    unwrapApiResponse<PlanRunLogEventsPayload>(
      apiClient.get(`/plan-runs/${runId}/log-events`, { params: cleanParams(params) }),
    ),

  getTestCaseResults: (
    runId: number,
    params: { skip?: number; limit?: number; status?: string } = {},
  ) =>
    unwrapApiResponse<TestCaseResultsPayload>(
      apiClient.get(`/plan-runs/${runId}/test-case-results`, { params: cleanParams(params) }),
    ),

  // ── ADR-0021 D7 abort + ADR-0022 D7 manual intervention + ADR-0065 force ──
  abort: (runId: number, input?: string | PlanRunAbortInput) => {
    const body: PlanRunAbortInput =
      typeof input === 'string'
        ? (input ? { reason: input } : {})
        : (input ?? {});
    return unwrapApiResponse<PlanRunAbortResult>(
      apiClient.post(`/plan-runs/${runId}/abort`, body),
    );
  },

  retryDispatch: (runId: number) =>
    unwrapApiResponse<PlanRunDispatchRetryResult>(
      apiClient.post(`/plan-runs/${runId}/retry-dispatch`, {}),
    ),

  manualRetryJob: (runId: number, jobId: number, reason?: string) =>
    unwrapApiResponse<JobManualActionResult>(
      apiClient.post(
        `/plan-runs/${runId}/jobs/${jobId}/manual-retry`,
        reason ? { reason } : {},
      ),
    ),

  manualExitJob: (runId: number, jobId: number, reason?: string) =>
    unwrapApiResponse<JobManualActionResult>(
      apiClient.post(
        `/plan-runs/${runId}/jobs/${jobId}/manual-exit`,
        reason ? { reason } : {},
      ),
    ),

  listJobArtifacts: (runId: number, jobId: number) =>
    unwrapApiResponse<JobArtifactEntry[]>(
      apiClient.get(`/plan-runs/${runId}/jobs/${jobId}/artifacts`),
    ),

  artifactDownloadUrl: (runId: number, jobId: number, artifactId: number) =>
    `/api/v1/plan-runs/${runId}/jobs/${jobId}/artifacts/${artifactId}/download`,

  /** ADR-0033 Phase A3 / #3013：PlanRunArtifact（scan/merge/extract_bundle）下载。 */
  planRunArtifactDownloadUrl: (runId: number, artifactId: number) =>
    `/api/v1/plan-runs/${runId}/artifacts/${artifactId}/download`,

  /** #3013：DLE remote_path 下载（目录 zip / 单文件）。 */
  logEventDownloadUrl: (runId: number, eventId: string) =>
    `/api/v1/plan-runs/${runId}/log-events/${eventId}/download`,

  // ADR-0025 Sprint 3: crash 详情端点
  getCrashDetails: (runId: number, packageName?: string, timeScope?: WatcherTimeScope) =>
    unwrapApiResponse<CrashDetailEntry[]>(
      apiClient.get(`/plan-runs/${runId}/crash-details`, {
        params: {
          ...(packageName ? { package_name: packageName } : {}),
          ...(timeScope ? { time_scope: timeScope } : {}),
        },
      }),
    ),

  // ADR-0025 Sprint 4: 归档-2/3 scan/merge/extract
  getDedupStatus: (runId: number) =>
    unwrapApiResponse<DedupStatusPayload>(
      apiClient.get(`/plan-runs/${runId}/dedup/status`),
    ),

  triggerScan: (runId: number, isFinal: boolean = false, hostIds?: string[]) => {
    const normalizedHostIds = (hostIds ?? [])
      .map((h) => h.trim())
      .filter((h) => h.length > 0);
    if (normalizedHostIds.length === 0) {
      return unwrapApiResponse<DedupScanTriggerPayload>(
        apiClient.post(`/plan-runs/${runId}/dedup/scan`, null, {
          params: { is_final: isFinal },
        }),
      );
    }
    const sp = new URLSearchParams();
    sp.set('is_final', String(isFinal));
    for (const hostId of normalizedHostIds) {
      sp.append('host_ids', hostId);
    }
    return unwrapApiResponse<DedupScanTriggerPayload>(
      apiClient.post(`/plan-runs/${runId}/dedup/scan?${sp.toString()}`, null),
    );
  },

  triggerMerge: (runId: number) =>
    unwrapApiResponse<DedupMergeTriggerPayload>(
      apiClient.post(`/plan-runs/${runId}/dedup/merge`, {}),
    ),

  triggerExtract: (runId: number) =>
    unwrapApiResponse<DedupExtractPayload>(
      apiClient.post(`/plan-runs/${runId}/dedup/extract`, {}),
    ),

  // ── ADR-0070 / B15 U2: 子计划树聚合、派生与事后归并 ──
  getTree: (runId: number) =>
    unwrapApiResponse<PlanRunTree>(apiClient.get(`/plan-runs/${runId}/tree`)),

  getTreePlanRunIds: (runId: number) =>
    unwrapApiResponse<PlanRunTreeResolve>(
      apiClient.get(`/plan-runs/${runId}/tree/plan-run-ids`),
    ),

  deriveChild: (runId: number, payload: PlanRunDeriveChildInput) =>
    unwrapApiResponse<PlanRun>(
      apiClient.post(`/plan-runs/${runId}/children`, payload),
    ),

  attachChild: (runId: number, payload: PlanRunAttachChildInput) =>
    unwrapApiResponse<PlanRun>(
      apiClient.post(`/plan-runs/${runId}/attach-child`, payload),
    ),

  detachChild: (runId: number) =>
    unwrapApiResponse<PlanRun>(apiClient.post(`/plan-runs/${runId}/detach`, {})),
};

/**
 * 值域里含 `all`（= 不筛选）的**枚举**参数键。
 *
 * #2085：`all` 只在枚举参数上等价于「不筛选」。自由文本（`search`）必须原样保留
 * ——用户搜索词恰为 `all` 时被静默剥离，会返回未过滤数据，而 UI（输入框回显、
 * 查询键）与 CSV 导出都按「已应用搜索」呈现。新增枚举旋钮时在此登记。
 */
const ALL_AS_NO_FILTER_KEYS = new Set(['stage', 'severity', 'status', 'link_status', 'host_id']);

function cleanParams(p: object): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(p)) {
    if (v === undefined || v === null || v === '') continue;
    if (v === 'all' && ALL_AS_NO_FILTER_KEYS.has(k)) continue;
    out[k] = v;
  }
  return out;
}
