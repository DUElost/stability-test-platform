import apiClient, { unwrapApiResponse } from './client';
import type {
  ApiResponseEnvelope,
  CustomerDict,
  Device,
  InventoryModel,
  InventorySummary,
  ProjectCoverageMatrix,
  ProjectCreateInput,
  ProjectDetail,
  ProjectMapPreview,
  ProjectMatchType,
  ProjectModelCoverage,
  ProjectSummary,
  ProjectUpdateInput,
} from './types';

/** ADR-0029 P2.5 — 人工项目登记簿 + Fleet 事实 + 型号映射。 */
export const projects = {
  /** 列出人工项目；可选 `status` 过滤（#709：筛选/选择场景默认只看 ACTIVE）。 */
  list: (status?: 'ACTIVE' | 'ARCHIVED') =>
    unwrapApiResponse(
      apiClient.get<ApiResponseEnvelope<ProjectSummary[]>>('/projects', {
        params: status ? { status } : undefined,
      }),
    ),
  /** #709：仅 ACTIVE 项目（筛选下拉与选择器排除归档）。 */
  listActive: () =>
    unwrapApiResponse(
      apiClient.get<ApiResponseEnvelope<ProjectSummary[]>>('/projects', {
        params: { status: 'ACTIVE' },
      }),
    ),
  /** ADR-0029 P0：SEED 回填标签（待转正队列） */
  listSeed: () =>
    unwrapApiResponse(
      apiClient.get<ApiResponseEnvelope<ProjectSummary[]>>('/projects', {
        params: { source: 'seed' },
      }),
    ),
  /** ADR-0029 P0：SEED 标签就地转正为人工项目（admin）。 */
  promoteSeed: (projectKey: string) =>
    unwrapApiResponse(
      apiClient.post<ApiResponseEnvelope<ProjectSummary>>(
        `/projects/seed/${projectKey}/promote`,
      ),
    ),
  get: (projectKey: string) =>
    unwrapApiResponse(
      apiClient.get<ApiResponseEnvelope<ProjectDetail>>(`/projects/${projectKey}`),
    ),
  /** ADR-0029 D12：customer 字典（编辑下拉数据源）。 */
  customers: () =>
    unwrapApiResponse(
      apiClient.get<ApiResponseEnvelope<CustomerDict[]>>('/projects/customers'),
    ),
  create: (payload: ProjectCreateInput) =>
    unwrapApiResponse(
      apiClient.post<ApiResponseEnvelope<ProjectSummary>>('/projects', payload),
    ),
  update: (projectKey: string, payload: ProjectUpdateInput) =>
    unwrapApiResponse(
      apiClient.put<ApiResponseEnvelope<ProjectSummary>>(
        `/projects/${projectKey}`,
        payload,
      ),
    ),
  archive: (projectKey: string) =>
    unwrapApiResponse(
      apiClient.post<ApiResponseEnvelope<ProjectSummary>>(
        `/projects/${projectKey}/archive`,
      ),
    ),
  /** #644 P1-4：解档（ARCHIVED → ACTIVE，admin）。 */
  unarchive: (projectKey: string) =>
    unwrapApiResponse(
      apiClient.post<ApiResponseEnvelope<ProjectSummary>>(
        `/projects/${projectKey}/unarchive`,
      ),
    ),
  inventoryModels: () =>
    unwrapApiResponse(
      apiClient.get<ApiResponseEnvelope<InventoryModel[]>>('/projects/inventory/models'),
    ),
  inventorySummary: () =>
    unwrapApiResponse(
      apiClient.get<ApiResponseEnvelope<InventorySummary>>('/projects/inventory/summary'),
    ),
  modelsOf: (projectKey: string) =>
    unwrapApiResponse(
      apiClient.get<ApiResponseEnvelope<ProjectModelCoverage[]>>(
        `/projects/${projectKey}/models`,
      ),
    ),
  /** B16 W1-U4：项目 Build × 专项 覆盖矩阵（按冻结 PlanRun.project_id 与根树聚合）。 */
  matrix: (projectKey: string, limitBuilds?: number) =>
    unwrapApiResponse(
      apiClient.get<ApiResponseEnvelope<ProjectCoverageMatrix>>(
        `/projects/${projectKey}/matrix`,
        { params: limitBuilds !== undefined ? { limit_builds: limitBuilds } : undefined },
      ),
    ),
  mapPreview: (
    projectKey: string,
    models: string[],
    reassignConflicts = false,
    matchType: ProjectMatchType = 'MODEL',
  ) =>
    unwrapApiResponse(
      apiClient.post<ApiResponseEnvelope<ProjectMapPreview>>(
        `/projects/${projectKey}/map/preview`,
        { models, reassign_conflicts: reassignConflicts, match_type: matchType },
      ),
    ),
  mapApply: (
    projectKey: string,
    models: string[],
    reassignConflicts = false,
    matchType: ProjectMatchType = 'MODEL',
  ) =>
    unwrapApiResponse(
      apiClient.post<ApiResponseEnvelope<ProjectMapPreview>>(
        `/projects/${projectKey}/map/apply`,
        { models, reassign_conflicts: reassignConflicts, match_type: matchType },
      ),
    ),
  /** ADR-0029 复盘：删除一条型号规则（admin）。 */
  /** ADR-0029 D2 复核：项目重命名（admin）。 */
  rename: (projectKey: string, newKey: string) =>
    unwrapApiResponse(
      apiClient.put<ApiResponseEnvelope<ProjectSummary>>(
        `/projects/${projectKey}/rename`,
        { new_key: newKey },
      ),
    ),
  removeRule: (projectKey: string, model: string, matchType: ProjectMatchType = 'MODEL') =>
    unwrapApiResponse(
      apiClient.delete<ApiResponseEnvelope<{ project_key: string; model: string }>>(
        `/projects/${projectKey}/rules/${encodeURIComponent(model)}?match_type=${matchType}`,
      ),
    ),
};

/** 设备批量归入项目（admin 动作）。返回更新后的设备列表。 */
export async function assignDevicesToProject(
  projectKey: string,
  deviceIds: number[],
): Promise<Device[]> {
  return unwrapApiResponse(
    apiClient.post<ApiResponseEnvelope<Device[]>>('/devices/bulk-project', {
      project_key: projectKey,
      device_ids: deviceIds,
    }),
  );
}
