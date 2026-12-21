import apiClient, { unwrapApiResponse } from './client';
import type { components } from './generated/schema';
import { fetchAllPages } from './paginate';
import type {
  ApiResponseEnvelope,
  Host,
  HostCapabilitiesConvergePayload,
  HostCapabilitiesMatrix,
  HostCapabilityOutcome,
  HostCapabilityPolicyPutPayload,
  HostCapabilityRollbackPayload,
  HostCapabilityStatus,
  HostFacets,
  HostFilterQueryParams,
  HostListPageQueryParams,
  HostScriptPresence,
  HostSelectionPreview,
  HostSelectionPreviewRequest,
  PaginatedResponse,
  ScriptPresenceRefreshResult,
  ScriptPresenceSummary,
} from './types';

function compactHostFilterParams(
  params: HostFilterQueryParams,
): Record<string, string | number | boolean> {
  const out: Record<string, string | number | boolean> = {};
  if (params.include_retired) out.include_retired = true;
  if (params.status && params.status !== 'all') out.status = params.status;
  if (params.health_status && params.health_status !== 'all') out.health_status = params.health_status;
  if (params.sync_status && params.sync_status !== 'all') out.sync_status = params.sync_status;
  if (params.usb_anomaly !== undefined) out.usb_anomaly = params.usb_anomaly;
  if (params.mount_anomaly !== undefined) out.mount_anomaly = params.mount_anomaly;
  if (params.q && params.q.trim()) out.q = params.q.trim();
  return out;
}

type GeneratedSchemas = components['schemas'];

/** ADR-0078 D1：安全批量热更新预检请求/响应类型直接从 OpenAPI 生成物派生。 */
export type HostHotUpdatePrecheckRequest = GeneratedSchemas['HostHotUpdatePrecheckIn'];
export type HostHotUpdatePrecheckEligibleItem =
  GeneratedSchemas['HostHotUpdatePrecheckEligibleItem'];
export type HostHotUpdatePrecheckSkippedItem =
  GeneratedSchemas['HostHotUpdatePrecheckSkippedItem'];
export type HostHotUpdatePrecheckResponse = GeneratedSchemas['HostHotUpdatePrecheckOut'];

export interface HostMutationInput {
  name: string;
  ip: string;
  ssh_port?: number;
  ssh_user?: string;
  ssh_password?: string | null;
  ssh_auth_type?: string;
  ssh_key_path?: string | null;
}

export const hosts = {
  list: (skip = 0, limit = 50, includeRetired = false) =>
    apiClient.get<PaginatedResponse<Host>>('/hosts', {
      // ADR-0038 D5：默认排除退役主机（后端同口径）；显式置 true 才显示
      params: { skip, limit, include_retired: includeRetired },
    }).then(r => r.data),
  /** ADR-0038 D2：退役（admin；reason 必填，审计 who/when/reason）。 */
  retire: (id: number | string, reason: string) =>
    apiClient.post<Host>(`/hosts/${id}/retire`, { retire_reason: reason }).then(r => r.data),
  /** ADR-0038 D2：解除退役（admin；reason 必填）。 */
  unretire: (id: number | string, reason: string) =>
    apiClient.post<Host>(`/hosts/${id}/unretire`, { retire_reason: reason }).then(r => r.data),
  /** ADR-0038 v0.3 D9.4：置位设备面意图（admin；reason 必填，豁免设备面告警）。 */
  setDeviceIntent: (id: number | string, reason: string) =>
    apiClient.post<Host>(`/hosts/${id}/device-intent`, { reason }).then(r => r.data),
  /** ADR-0038 v0.3 D9.4：清除设备面意图（admin；清除即解除豁免）。 */
  clearDeviceIntent: (id: number | string, reason?: string) =>
    apiClient.delete<Host>(`/hosts/${id}/device-intent`, {
      params: reason ? { reason } : undefined,
    }).then(r => r.data),
  get: (id: number | string) => apiClient.get<Host>(`/hosts/${id}`).then(r => r.data),
  getDetail: (id: number | string) =>
    apiClient.get<Host>(`/hosts/${id}`).then(r => r.data),
  create: (data: HostMutationInput) =>
    apiClient.post<Host>('/hosts', data).then(r => r.data),
  update: (id: number | string, data: HostMutationInput) =>
    apiClient.put<Host>(`/hosts/${id}`, data).then(r => r.data),
  delete: (id: number | string) =>
    apiClient.delete<{ ok: boolean; host_id: string; message: string }>(`/hosts/${id}`).then(r => r.data),
  updateWatcherAdminState: (
    id: number | string,
    data: { watcher_admin_active: boolean },
  ) => apiClient.patch<Host>(`/hosts/${id}/watcher-admin-state`, data).then(r => r.data),
  /** #496 / #4117 B2-2 / Q4：服务端分页主机列表（默认 projection=list 裁剪挂载明细，透传动态排序快照令牌）。 */
  listPage: (params: HostListPageQueryParams = {}) => {
    const queryParams: Record<string, string | number | boolean> = {
      ...compactHostFilterParams(params),
      skip: params.skip ?? 0,
      limit: params.limit ?? 50,
      projection: params.projection ?? 'list',
    };
    if (params.sort_by) queryParams.sort_by = params.sort_by;
    if (params.sort_dir) queryParams.sort_dir = params.sort_dir;
    if (params.snapshot_id) queryParams.snapshot_id = params.snapshot_id;
    return apiClient
      .get<PaginatedResponse<Host>>('/hosts', { params: queryParams })
      .then(r => r.data);
  },
  /** #496 / #4117 B2-2：独立只读 10 项主机 Facets（不受搜索与翻页影响）。 */
  facets: (includeRetired = false) =>
    unwrapApiResponse(
      apiClient.get<ApiResponseEnvelope<HostFacets>>('/hosts/facets', {
        params: includeRetired ? { include_retired: true } : undefined,
      }),
    ),
  /** #496 / #4117 B2-2：跨页主机批量选择预览（冻结匹配 host_id 与操作计数摘要）。 */
  selectionPreview: (body: HostSelectionPreviewRequest = {}) =>
    unwrapApiResponse(
      apiClient.post<ApiResponseEnvelope<HostSelectionPreview>>(
        '/hosts/selection-preview',
        body,
      ),
    ),
  /** 安全批量热更新单请求预检（替代前端逐台 2N GET 扇出）。 */
  hotUpdatePrecheck: (hostIds: Array<string | number>) =>
    unwrapApiResponse(
      apiClient.post<ApiResponseEnvelope<HostHotUpdatePrecheckResponse>>(
        '/hosts/hot-update-precheck',
        { host_ids: hostIds.map((id) => String(id)) },
      ),
    ),
};

/**
 * Shared react-query fetcher — always returns Host[], never the paginated envelope.
 * 取「一页」的原底：`#3152` 后全量消费方一律走 `fetchAllHosts`，本函数只留给
 * 刻意取一页的调用方（如 `HostsPage` 的 retiredPeek 存在性探针 `limit=1`）。
 */
export const fetchHostList = (skip = 0, limit = 200, includeRetired = false) =>
  hosts.list(skip, limit, includeRetired).then((res) => res.items);

/**
 * 主机全量（#3152）——`limit=200` 是 `GET /hosts` 的**单次响应护栏**（`hosts.py` 的
 * `le=200`），不是 fleet 总量：四个按"一页=全部"消费的调用方，越界后果分别是
 * HostsPage 上第 201 台起从管理页消失、设备/计划视图的 host 归属静默变「-」。
 * 含退役视图尤其会撞线：退役主机不删除（ADR-0038 D5），换机世代单调累积。
 * 与 devices（#3131）、plans（#3147）同族，走同一个 `fetchAllPages` 原语；
 * offset 翻页的全序前提由 `/hosts` 的 `order_by(Host.id)`（主键）满足。
 * 返回 `Host[]` 而非 envelope——维持 `hostKeys` 的缓存形状契约（queryKeys.ts:26）。
 */
export const fetchAllHosts = async (includeRetired = false): Promise<Host[]> =>
  (await fetchAllPages((skip, limit) => hosts.list(skip, limit, includeRetired), 200)).items;

/** Normalize react-query cache to Host[] (tolerates legacy PaginatedResponse pollution). */
export function coerceHostList(data: unknown): Host[] {
  if (Array.isArray(data)) return data;
  if (
    data &&
    typeof data === 'object' &&
    Array.isArray((data as PaginatedResponse<Host>).items)
  ) {
    return (data as PaginatedResponse<Host>).items;
  }
  return [];
}

/**
 * #2958 第五道闸：host 脚本在位矩阵（`ok()` 信封，故走 `unwrapApiResponse`）。
 *
 * 单机矩阵按需拉（展开某台时一次），fleet 汇总只有聚合计数——逐台缺口要走 `host()`。
 */
export const scriptPresence = {
  summary: () =>
    unwrapApiResponse(
      apiClient.get<ApiResponseEnvelope<ScriptPresenceSummary>>('/script-presence/summary'),
    ),
  host: (hostId: number | string) =>
    unwrapApiResponse(
      apiClient.get<ApiResponseEnvelope<HostScriptPresence>>(`/script-presence/hosts/${hostId}`),
    ),
  /** 单机按需重核（未知 host 404；全 fleet 刷新由每日 sweep 承担）。 */
  refresh: (hostId: number | string) =>
    unwrapApiResponse(
      apiClient.post<ApiResponseEnvelope<ScriptPresenceRefreshResult>>(
        '/script-presence/refresh',
        undefined,
        { params: { host_id: hostId } },
      ),
    ),
};

export const heartbeat = {
  send: (hostId: number, data: { status: string; mount_status?: Record<string, unknown> }) =>
    apiClient.post('/heartbeat', { host_id: hostId, ...data }).then(r => r.data),
};

export interface HotUpdateResult {
  ok: boolean;
  host_id: string | number;
  message: string;
  duration_ms?: number;
  deps_refreshed?: boolean;
  code_version?: string;
  // ADR-0040 D3/D5 (#1907): digest no-op gate — converged means nothing was
  // deployed (desired == current); reason explains the outcome.
  converged?: boolean;
  reason?: string;
  artifact_digest?: string;
  // ADR-0071 §2.1: frozen code vs capability layer fields.
  code_status?: 'matched' | 'updated' | 'failed';
  capability_status?:
    | 'converged'
    | 'disabled_by_policy'
    | 'in_progress'
    | 'partial_failed'
    | 'blocked'
    | 'pending_verify'
    | 'skipped';
  capability_console_run_id?: string | null;
  capability_room?: string | null;
  capability_outcomes?: Record<string, HostCapabilityOutcome>;
  env_keys_synced?: string[];
  env_paths_missing?: Record<string, unknown>;
  env_keys_retired?: string[];
  priv_mode?: string;
  abort_summary?: {
    plan_runs?: number[];
    aborted_jobs?: number[];
    drained_lingering_jobs?: number[];
  } | null;
  // Present when the request was issued with abort_running_jobs=true (legacy alias).
  aborted?: {
    plan_runs?: number[];
    aborted_jobs?: number[];
    drained_lingering_jobs?: number[];
  };
}

/** v3: 409 response detail shape for hot-update gate errors. */
export interface HotUpdateConflictDetail {
  code: 'HOST_HAS_ACTIVE_JOBS' | 'HOST_ABORT_PENDING';
  message: string;
  active_jobs?: Array<{
    id: number;
    plan_run_id?: number | null;
    plan_id?: number | null;
    device_id: number;
    status: string;
    abort_pending?: boolean;
  }>;
  retry_after_seconds?: number;  // present when code=HOST_ABORT_PENDING
}

export const hotUpdate = {
  /**
   * Trigger a hot-update.  When `abortRunningJobs=true`, the backend will
   * abort any active Jobs on the host first (release leases, wait ≤45s for
   * the Agent to drain), then run the hot-update.
   *
   * Without that flag and with active Jobs present, the backend returns 409
   * with `detail.active_jobs` populated — the caller should pop the confirm
   * dialog and ask the user to opt into the abort path.
   */
  trigger: (
    hostId: number | string,
    opts: { abortRunningJobs?: boolean; force?: boolean; codeOnly?: boolean } = {},
  ) => {
    const params: Record<string, boolean> = {};
    if (opts.abortRunningJobs) params.abort_running_jobs = true;
    if (opts.force) params.force = true;
    if (opts.codeOnly) params.code_only = true;
    return apiClient.post<HotUpdateResult>(
      `/hosts/${hostId}/hot-update`,
      undefined,
      Object.keys(params).length > 0 ? { params } : undefined,
    ).then(r => r.data);
  },
};

// ADR-0044：安装由 RunConsole 自持——不再有 SAQ 作业面（saq_key/作业状态已移除）。
export interface AgentInstallTriggerResult {
  ok: boolean;
  host_id: string;
  console_run_id: string;
  room: string;
  status: string;
  log_path?: string | null;
  message: string;
}

export interface AgentInstallStatus {
  host_id: string;
  /** console 派生摘要：idle | running | succeeded | failed | canceled | lost */
  status: string;
  console_run_id?: string | null;
  /** console 终态：RUNNING | SUCCESS | FAILED | CANCELED（lost/idle 时为 null） */
  console_status?: string | null;
  /** false = 无活动运行；结果可能来自 DB 回放（见 last_install）或已丢失 */
  console_found: boolean;
  exit_code?: number | null;
  room?: string | null;
  log_path?: string | null;
}

export interface AgentInstallCancelResult {
  ok: boolean;
  host_id: string;
  console_run_id: string;
  canceled: boolean;
  status: string;
  message: string;
}

export const agentInstall = {
  trigger: (hostId: number | string) =>
    apiClient
      .post<AgentInstallTriggerResult>(`/hosts/${hostId}/install`)
      .then(r => r.data),
  status: (hostId: number | string) =>
    apiClient.get<AgentInstallStatus>(`/hosts/${hostId}/install/status`).then(r => r.data),
  // #2255：卡住时取消在跑的安装（此前只能重启控制面收尾）
  cancel: (hostId: number | string) =>
    apiClient.post<AgentInstallCancelResult>(`/hosts/${hostId}/install/cancel`).then(r => r.data),
};

/** 刷机前置归位（主机页；ADR-0037 D5）— dialout + udev + Qt 五库。 */
export type FlashPrereqsTriggerResult = AgentInstallTriggerResult;
export type FlashPrereqsStatus = AgentInstallStatus;

export const flashPrereqs = {
  ensure: (hostId: number | string) =>
    apiClient
      .post<FlashPrereqsTriggerResult>(`/hosts/${hostId}/flash-prereqs/ensure`)
      .then((r) => r.data),
  status: (hostId: number | string) =>
    apiClient
      .get<FlashPrereqsStatus>(`/hosts/${hostId}/flash-prereqs/status`)
      .then((r) => r.data),
};

export interface HostCapabilitiesConvergeResult {
  ok: boolean;
  host_id: string;
  dry_run?: boolean;
  needs_converge?: boolean;
  converged?: boolean;
  capability_status: string;
  console_run_id?: string | null;
  room?: string | null;
  status?: string;
  capability_outcomes: Record<string, HostCapabilityOutcome>;
  message?: string;
}

export type HostCapabilitiesStatus = AgentInstallStatus;

export interface HostCapabilityRollbackResult {
  ok: boolean;
  host_id: string;
  capability_id: string;
  status: string;
  console_run_id: string;
  room: string;
  message: string;
}

/** 统一主机能力前置接口（ADR-0071 / B17-U2+U3）。 */
export const hostCapabilities = {
  get: (hostId: number | string) =>
    apiClient
      .get<HostCapabilitiesMatrix>(`/hosts/${hostId}/capabilities`)
      .then((r) => r.data),
  updatePolicy: (
    hostId: number | string,
    capId: string,
    payload: HostCapabilityPolicyPutPayload,
  ) =>
    apiClient
      .put<HostCapabilityStatus>(`/hosts/${hostId}/capabilities/${capId}/policy`, payload)
      .then((r) => r.data),
  converge: (
    hostId: number | string,
    payload: HostCapabilitiesConvergePayload = {},
  ) =>
    apiClient
      .post<HostCapabilitiesConvergeResult>(`/hosts/${hostId}/capabilities/converge`, payload)
      .then((r) => r.data),
  status: (hostId: number | string) =>
    apiClient
      .get<HostCapabilitiesStatus>(`/hosts/${hostId}/capabilities/status`)
      .then((r) => r.data),
  rollback: (
    hostId: number | string,
    capId: string,
    payload: HostCapabilityRollbackPayload = {},
  ) =>
    apiClient
      .post<HostCapabilityRollbackResult>(`/hosts/${hostId}/capabilities/${capId}/rollback`, payload)
      .then((r) => r.data),
};
