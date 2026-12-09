import apiClient, { unwrapApiResponse } from './client';
import { fetchAllPages, type PagedResult } from './paginate';
import { NO_TIMEOUT } from './timeouts';
import type {
  ApiResponseEnvelope,
  BulkShutdownResult,
  BulkSilenceResult,
  BulkSkipOobeResult,
  BulkSwipeTrailResult,
  BulkUsbNetResult,
  Device,
  DeviceFacets,
  DeviceFilterQueryParams,
  DeviceLeaseReleaseResult,
  DeviceListItem,
  DeviceListPageQueryParams,
  DeviceRecentRuns,
  DeviceReturnDebtItem,
  DeviceReturnOverrideRequest,
  DeviceReturnOverrideResult,
  DeviceRetireBatchResponse,
  DeviceRebindRequest,
  DeviceSelectionPreview,
  DeviceSelectionPreviewRequest,
  PaginatedResponse,
} from './types';

function compactDeviceFilterParams(
  params: DeviceFilterQueryParams,
): Record<string, string | number | boolean> {
  const out: Record<string, string | number | boolean> = {};
  if (params.q && params.q.trim()) out.q = params.q.trim();
  if (params.status && params.status !== 'all') out.status = params.status;
  if (params.host_id && params.host_id !== 'all') out.host_id = params.host_id;
  if (params.model && params.model !== 'all') out.model = params.model;
  if (params.product && params.product !== 'all') out.product = params.product;
  if (params.version && params.version !== 'all') out.version = params.version;
  if (params.plan_run_id !== undefined && params.plan_run_id > 0) {
    out.plan_run_id = params.plan_run_id;
  }
  if (params.tags && params.tags.trim()) out.tags = params.tags.trim();
  if (params.has_tags !== undefined) out.has_tags = params.has_tags;
  if (params.project_key) out.project_key = params.project_key;
  if (params.unassigned) out.unassigned = true;
  if (params.include_stale) out.include_stale = true;
  if (params.include_retired) out.include_retired = true;
  return out;
}

export const devices = {
  list: (
    skip = 0,
    limit = 50,
    status?: string,
    tags?: string,
    projectKey?: string,
    unassigned = false,
    includeStale = false,
    includeRetired = false,
    product?: string,
  ) =>
    apiClient.get<PaginatedResponse<Device>>('/devices', {
      params: {
        skip,
        limit,
        ...(status ? { status } : {}),
        ...(product ? { product } : {}),
        ...(tags ? { tags } : {}),
        ...(projectKey ? { project_key: projectKey } : {}),
        ...(unassigned ? { unassigned: true } : {}),
        // #2962 A / ADR-0057 D4：默认隐藏陈旧与退役设备，显式置 true 才显示
        ...(includeStale ? { include_stale: true } : {}),
        ...(includeRetired ? { include_retired: true } : {}),
      },
    }).then(r => r.data),
  get: (id: number) => apiClient.get<Device>(`/devices/${id}`).then(r => r.data),
  create: (data: { serial: string; model?: string; host_id?: string; tags?: string[] }) =>
    apiClient.post<Device>('/devices', data).then(r => r.data),
  updateTags: (id: number, tags: string[]) =>
    apiClient.put<Device>(`/devices/${id}/tags`, tags).then(r => r.data),
  /** #3646：释放一条终态 job 的 ACTIVE JOB 租约（admin）。无页面入口。 */
  releaseLease: (deviceId: number, leaseId: number, reason: string) =>
    unwrapApiResponse(
      apiClient.post<ApiResponseEnvelope<DeviceLeaseReleaseResult>>(
        `/devices/${deviceId}/leases/${leaseId}/release`,
        { reason },
      ),
    ),
  /** ADR-0057 D2（#2962 B）：退役 / 解除退役（admin；409=E2 前置不满足）。 */
  /** ADR-0061 D5.9 / #3723 U6：未关闭欠账条目（登录可读；按建立时间升序）。 */
  returnDebts: (deviceId: number) =>
    unwrapApiResponse(
      apiClient.get<ApiResponseEnvelope<DeviceReturnDebtItem[]>>(
        `/devices/${deviceId}/return-debts`,
      ),
    ),
  /** B16 W1-U4：单台设备近期历史专项任务（默认 5 条；在跑占用复用 jobs/active-by-device）。 */
  recentRuns: (deviceId: number, limit = 5) =>
    unwrapApiResponse(
      apiClient.get<ApiResponseEnvelope<DeviceRecentRuns>>(
        `/devices/${deviceId}/runs`,
        { params: { limit } },
      ),
    ),
  /** ADR-0061 D5.7 / #3723 U3：人工放行归还欠账（admin）。 */
  returnOverride: (deviceId: number, body: DeviceReturnOverrideRequest) =>
    unwrapApiResponse(
      apiClient.post<ApiResponseEnvelope<DeviceReturnOverrideResult>>(
        `/devices/${deviceId}/return-override`,
        body,
      ),
    ),
  retire: (id: number, retireReason: string) =>
    apiClient.post<Device>(`/devices/${id}/retire`, { retire_reason: retireReason }).then(r => r.data),
  unretire: (id: number, retireReason: string) =>
    apiClient.post<Device>(`/devices/${id}/unretire`, { retire_reason: retireReason }).then(r => r.data),
  /** #3892：设备改绑（admin + 审计；409=前置不满足，404=设备/主机不存在）。 */
  rebind: (id: number, body: DeviceRebindRequest) =>
    unwrapApiResponse(
      apiClient.post<ApiResponseEnvelope<Device>>(`/devices/${id}/rebind`, body),
    ),
  /** E3：批量退役（逐台独立事务，逐台结果）；清单由陈旧度视图导出后人工确认。 */
  retireBatch: (deviceIds: number[], retireReason: string) =>
    unwrapApiResponse(
      apiClient.post<ApiResponseEnvelope<DeviceRetireBatchResponse>>('/devices/retire', {
        device_ids: deviceIds,
        retire_reason: retireReason,
      }),
    ),
  bulkSwipeTrail: (deviceIds: number[], enabled: boolean) =>
    unwrapApiResponse(
      apiClient.post<ApiResponseEnvelope<BulkSwipeTrailResult>>('/devices/bulk-swipe-trail', {
        device_ids: deviceIds,
        enabled,
      }),
    ),
  bulkSkipOobe: (deviceIds: number[]) =>
    unwrapApiResponse(
      apiClient.post<ApiResponseEnvelope<BulkSkipOobeResult>>(
        '/devices/bulk-skip-oobe',
        { device_ids: deviceIds },
        { timeout: NO_TIMEOUT },
      ),
    ),
  bulkShutdown: (deviceIds: number[]) =>
    unwrapApiResponse(
      apiClient.post<ApiResponseEnvelope<BulkShutdownResult>>(
        '/devices/bulk-shutdown',
        { device_ids: deviceIds },
        { timeout: NO_TIMEOUT },
      ),
    ),
  bulkSilence: (deviceIds: number[], enabled: boolean) =>
    unwrapApiResponse(
      apiClient.post<ApiResponseEnvelope<BulkSilenceResult>>(
        '/devices/bulk-silence',
        { device_ids: deviceIds, enabled },
        { timeout: NO_TIMEOUT },
      ),
    ),
  bulkUsbNet: (deviceIds: number[], action: 'enable' | 'disable') =>
    unwrapApiResponse(
      apiClient.post<ApiResponseEnvelope<BulkUsbNetResult>>(
        '/devices/bulk-usb-net',
        { device_ids: deviceIds, action },
        { timeout: NO_TIMEOUT },
      ),
    ),
  /** #496 / #4117 B2-1：服务端分页有界设备列表（`projection=list`）。 */
  listPage: (params: DeviceListPageQueryParams = {}) => {
    const queryParams: Record<string, string | number | boolean> = {
      ...compactDeviceFilterParams(params),
      skip: params.skip ?? 0,
      limit: params.limit ?? 50,
      projection: params.projection ?? 'list',
    };
    if (params.sort_by) queryParams.sort_by = params.sort_by;
    if (params.sort_dir) queryParams.sort_dir = params.sort_dir;
    return apiClient
      .get<PaginatedResponse<DeviceListItem>>('/devices', { params: queryParams })
      .then(r => r.data);
  },
  /** #496 / #4117 B2-1：独立只读三级 Facets（状态计数与主机/型号/Product/版本候选）。 */
  facets: (params: DeviceFilterQueryParams = {}) =>
    unwrapApiResponse(
      apiClient.get<ApiResponseEnvelope<DeviceFacets>>('/devices/facets', {
        params: compactDeviceFilterParams(params),
      }),
    ),
  /** #496 / #4117 B2-1：跨页批量选择预览（冻结匹配 ID + 写操作影响摘要）。 */
  selectionPreview: (body: DeviceSelectionPreviewRequest) =>
    unwrapApiResponse(
      apiClient.post<ApiResponseEnvelope<DeviceSelectionPreview>>(
        '/devices/selection-preview',
        body,
      ),
    ),
};

/**
 * 单次请求的页大小。**这是性能选择，不是正确性约束**——`limit` 是服务端单次响应
 * 护栏（`backend/api/routes/devices.py` 的 `le=`），设备数越过它时单次请求会被静默
 * 截断；拿全量靠 `fetchAllPages` 翻页，改这个值只影响请求次数。取值只需 ≤ 后端 `le`。
 */
const DEVICE_PAGE_LIMIT = 1200;

/** GET /devices 的筛选维度（与 `devices.list` 的查询参数一一对应）。 */
export interface DeviceListFilters {
  product?: string;
  status?: string;
  projectKey?: string;
  unassigned?: boolean;
  /** #2962 A：默认隐藏陈旧设备（OFFLINE 且 7 天未见）；显式 true 才显示 */
  includeStale?: boolean;
  /** ADR-0057 D4：默认隐藏已退役设备（与退役主机同一开关语义） */
  includeRetired?: boolean;
}

/**
 * 设备全量（按服务端 `total` 翻页）——`limit` 是单次响应护栏、不是 fleet 总量
 * （按 25 台/主机，48 host 满挂 = 1200 已压满上限；ADR-0026 目标是 60+ host /
 * 1000+ device，见 #3131），所以卡内/选择器一律走本函数，不能单次请求当全量。
 *
 * 通用判据（为什么要翻页、为什么依赖服务端全序）见 `fetchAllPages`。
 */
export async function fetchAllDevicePages(
  filters: DeviceListFilters = {},
): Promise<PagedResult<Device>> {
  return fetchAllPages(
    (skip, limit) =>
      devices.list(
        skip,
        limit,
        filters.status,
        undefined,
        filters.projectKey,
        filters.unassigned ?? false,
        filters.includeStale ?? false,
        filters.includeRetired ?? false,
        filters.product,
      ),
    DEVICE_PAGE_LIMIT,
  );
}

/** 只要设备数组的便捷形态（PlanExecutePage / 排程设备选择器用）。 */
export async function fetchAllDevices(status?: string): Promise<Device[]> {
  return (await fetchAllDevicePages({ status })).items;
}
