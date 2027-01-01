/**
 * Query key factories for consistent react-query cache management.
 *
 * Each factory produces query keys with the same structure that react-query
 * uses for deep equality matching.  Components that subscribe to the same
 * data with different query parameters use distinct keys to prevent
 * cross-consumer cache collisions.
 */

export const planKeys = {
  /** Plan list queries — scoped by limit to avoid cache collision between
   *  PlanListPage (limit=100) and PlanExecutePage (limit=100).
   *  ADR-0029：projectKey / specialtyKey 维度（页面级筛选）。
   */
  list: (limit: number, projectKey?: string | null, specialtyKey?: string | null) =>
    ['plans', { limit, projectKey: projectKey ?? null, specialtyKey: specialtyKey ?? null }] as const,

  /** Invalidation key that matches ALL plan list queries regardless of limit.
   *  react-query partial matching: ['plans'] matches ['plans', {limit: X}].
   */
  allLists: () => ['plans'] as const,
  detail: (id: number) => ['plan', id] as const,
  parameterProjection: (id: number) => ['plan', id, 'parameter-projection'] as const,
  templates: (specialtyKey?: string | null) => ['pipeline-templates', specialtyKey ?? null] as const,
} as const;

export const hostKeys = {
  /** queryFn 一律 fetchAllHosts()/fetchHostList()（#3152）——cache 必须存 Host[]，
   *  不是 PaginatedResponse envelope；全量消费方用前者，limit=1 存在性探针用后者。 */
  list: () => ['hosts'] as const,
  /**
   * ADR-0038 D5：含退役主机的列表（与 `list()` 同前缀，`invalidateQueries({queryKey:
   * ['hosts']})` 的前缀匹配同时覆盖两者；分键避免「显示退役」开关污染三页共享缓存）。
   */
  retiredList: () => ['hosts', { includeRetired: true }] as const,
  /**
   * #2362：空态判「有没有主机（含退役）」的存在性探针（`include_retired=true, limit=1`）。
   * 独立分键是必须的——复用 `retiredList` 会把 limit=1 的结果写进「显示已退役」那份
   * 列表（打开开关时只剩 1 行）。与 `list()` 同前缀，失效语义不变。
   */
  retiredPeek: () => ['hosts', { retiredPeek: true }] as const,
  /** Host 详情（含 active_jobs 占用明细，仅 GET /hosts/{id} 返回）。 */
  detail: (id: string | number) => ['host', String(id)] as const,
  /** #496 / #4117 B2-2：主机服务端分页列表键（独立分键，不得把 PaginatedResponse 写入 ['hosts']）。 */
  page: (params: Record<string, unknown>) => ['hosts', 'page', params] as const,
  /** #496 / #4117 B2-2：主机独立 Facets 键（仅含 includeRetired，不受页码/排序/搜索影响）。 */
  facets: (includeRetired = false) => ['hosts', 'facets', { includeRetired }] as const,
} as const;

/** Bulk active-job occupancy (GET /jobs/active-by-device). */
export const jobKeys = {
  activeByDevice: () => ['jobs', 'active-by-device'] as const,
} as const;

export const deviceKeys = {
  /** ADR-0029：projectKey 维度——设备页项目筛选走后端（未知 key 404 语义）。
   *  #2962：includeStale / includeRetired 是服务端过滤维度，必须进键——否则
   *  切换「显示陈旧/已退役」会命中旧缓存（REST 返回不同集合、键相同）。 */
  list: (
    projectKey?: string | null,
    unassigned = false,
    includeStale = false,
    includeRetired = false,
    product?: string,
  ) =>
    ['devices', { projectKey: projectKey ?? null, unassigned, includeStale, includeRetired, ...(product ? { product } : {}) }] as const,
  /** 任意筛选态的设备列表（前缀）——写后失效用；用 list() 的无参形态会因对象深比较
   *  与筛选态键不匹配而失效为空（#823）。 */
  allLists: () => ['devices'] as const,
  /** ADR-0061 D5.9 / #3723 U6：设备未关闭欠账条目（展开行按需拉）。 */
  returnDebts: (deviceId: number) => ['devices', deviceId, 'return-debts'] as const,
  /** 全量设备（fetchAllDevices 分页拉全）— PlanExecutePage 等需要完整设备视图的页面用。
   *
   *  #2068：**必须挂在 `['devices']` 前缀下**——React Query 的失效是按元素逐段前缀
   *  匹配的，`['devices-all']` 与 `['devices']` 互不覆盖，于是写后失效（新增设备/
   *  改标签/归入项目）永远打不到全量缓存，计划执行设备矩阵与排程选择器长期陈旧。
   *  放在前缀下之后，`allLists()` 的失效天然覆盖它。 */
  all: () => ['devices', 'all'] as const,
  /** #496 / #4117 B2-1：服务端分页列表键（含全部筛选、页码与排序）。 */
  page: (params: Record<string, unknown>) => ['devices', 'page', params] as const,
  /** #496 / #4117 B2-1：独立 Facets 键（不含页码与排序，避免翻页/排序重复拉取）。 */
  facets: (params: Record<string, unknown>) => ['devices', 'facets', params] as const,
  /** #496 / #4117 B2-1：单台物理设备详情键（?drawer= 深链独立加载）。 */
  detail: (deviceId: number) => ['devices', 'detail', deviceId] as const,
  /** B16 W1-U4：单台设备近期历史专项任务键（按 limit 分键）。 */
  recentRuns: (deviceId: number, limit = 5) =>
    ['devices', deviceId, 'runs', { limit }] as const,
} as const;

export const planRunKeys = {
  detail: (id: number) => ['plan-run', id] as const,
  parameterProjection: (id: number) => ['plan-run', id, 'parameter-projection'] as const,
  jobParameterProjection: (runId: number, jobId: number) =>
    ['plan-run', runId, 'job-parameter-projection', jobId] as const,
  /** #2623：轻量聚合端点（不含 jobs）。刻意用独立键——与 detail 同键会让两个
   *  形状不同的响应互相覆盖缓存。 */
  summary: (id: number) => ['plan-run-summary', id] as const,
  timeline: (id: number) => ['plan-run-timeline', id] as const,
  devices: (
    id: number,
    status?: string,
    hostId?: number | string | null,
    linkStatus?: string,
  ) => ['plan-run-devices', id, status, hostId, linkStatus] as const,
  /** #83 / #4117 B2-3：Minimap 轻量全集键（独立于表格分页键，挂在 devicesByRun 前缀下同步失效）。 */
  devicesMinimap: (id: number) => ['plan-run-devices', id, 'minimap'] as const,
  /** #83 / #4117 B2-3：表格真分页键（含筛选、搜索、页码与排序）。 */
  devicesPage: (id: number, params: Record<string, unknown>) =>
    ['plan-run-devices', id, 'page', params] as const,
  /** #83 / #4117 B2-3：单 Job 详情与延迟子查询键（按 (runId, jobId) 严格隔离）。 */
  jobDetail: (runId: number, jobId: number) => ['plan-run-job', runId, jobId, 'detail'] as const,
  jobTimeline: (runId: number, jobId: number, opts?: { skip?: number; limit?: number }) =>
    ['plan-run-job', runId, jobId, 'timeline', opts?.skip ?? 0, opts?.limit ?? 100] as const,
  jobWatcherSignals: (
    runId: number,
    jobId: number,
    opts?: { skip?: number; limit?: number; category?: string },
  ) =>
    [
      'plan-run-job',
      runId,
      jobId,
      'watcher-signals',
      opts?.skip ?? 0,
      opts?.limit ?? 100,
      opts?.category ?? null,
    ] as const,
  /** Partial key — invalidates all device queries for a PlanRun. */
  devicesByRun: (id: number) => ['plan-run-devices', id] as const,
  watcher: (id: number, scope?: string) => ['plan-run-watcher', id, scope] as const,
  watcherByRun: (id: number) => ['plan-run-watcher', id] as const,
  /** #529 终态 DLE 事件视图（log-events 端点）；#1194：分页参数纳入查询键；
   *  #2184：平台筛选同样入键（否则切平台会命中上一平台的缓存）。 */
  logEvents: (id: number, opts?: { limit?: number; platform?: string }) =>
    ['plan-run-log-events', id, {
      limit: opts?.limit ?? 200,
      platform: opts?.platform ?? null,
    }] as const,
  /** ADR-0030 P2 逐条用例结果；#1194：分页参数纳入查询键。 */
  testCaseResults: (id: number, opts?: { limit?: number }) =>
    ['plan-run-test-case-results', id, { limit: opts?.limit ?? 500 }] as const,
  /** ADR-0079 / #4467：Aging DDR 专项结构化结果聚合与单机明细。 */
  agingDdrResults: (id: number) => ['plan-run-specialty-aging-ddr', id] as const,
  chain: (id: number) => ['plan-run-chain', id] as const,
  /** ADR-0070 / B19 W2-U5：根级主/子 PlanRun 树聚合键。 */
  tree: (id: number) => ['plan-runs', 'tree', id] as const,
  logs: (id: number, stage: string, severity: string, page: number, search = '') =>
    ['plan-run-logs', id, stage, severity, page, search] as const,
  /** Partial key — invalidates all log queries for a PlanRun. */
  logsByRun: (id: number) => ['plan-run-logs', id] as const,
  /**
   * #2288：DLE 卡片按 run 的**前缀**键（与 `logsByRun` 同形）。
   *
   * `logEvents(id, opts)` 是含参数对象的精确键，React Query 的部分匹配只能命中仍在
   * 默认值（`limit: 200, platform: null`）的那条缓存；#2184 把 `platform` 扩进键之后
   * 命中面进一步缩小 → 选过平台 chip 或点过「加载更多」后，头部「刷新」不再覆盖该卡片。
   */
  logEventsByRun: (id: number) => ['plan-run-log-events', id] as const,
  /** ADR-0029：projectKey + 分页/筛选项（页面级）。前缀仍为 ['plan-runs-list']。 */
  list: (
    projectKey?: string | null,
    opts?: {
      page?: number;
      pageSize?: number;
      status?: string | string[] | null;
      q?: string | null;
    },
  ) =>
    [
      'plan-runs-list',
      {
        projectKey: projectKey ?? null,
        page: opts?.page ?? 1,
        pageSize: opts?.pageSize ?? 50,
        status: opts?.status ?? null,
        q: opts?.q ?? null,
      },
    ] as const,
} as const;

export const dedupKeys = {
  status: (runId: number) => ['dedup-status', runId] as const,
} as const;

export const notificationKeys = {
  channels: () => ['notifications', 'channels'] as const,
  rules: () => ['notifications', 'rules'] as const,
} as const;

export const scheduleKeys = {
  list: () => ['schedules'] as const,
} as const;

/** Job report keys — `jobId` is Job.id, not PlanRun.id. */
export const jobReportKeys = {
  report: (jobId: number) => ['job-report', jobId] as const,
  jiraDraft: (jobId: number) => ['job-jira-draft', jobId] as const,
} as const;

/** ADR-0029 项目登记簿 — 页面级独立筛选（无全局选择器，D8 挂起）。 */
export const projectKeys = {
  list: () => ['projects'] as const,
  /**
   * #2052：仅 ACTIVE 的项目集（选择器/指派弹窗用）。必须与 `list()`（全状态，
   * 项目页用）**分开缓存**：两者曾共用 `list()` 键却用不同 queryFn，React Query
   * 按 key 建条目 → 先访问设备/计划页会把 ACTIVE-only 数据写进 `['projects']`，
   * 项目页的「已归档」tab 因此渲染 0 张卡；反向则会把归档项目灌回选择器。
   */
  active: () => ['projects', 'active'] as const,
  /** ADR-0029 P0：SEED 回填标签（待转正队列），与 list 分开缓存 */
  seed: () => ['projects', 'seed'] as const,
  detail: (key: string) => ['project', key] as const,
  inventoryModels: () => ['projects', 'inventory-models'] as const,
  inventorySummary: () => ['projects', 'inventory-summary'] as const,
  modelsOf: (key: string) => ['project-models', key] as const,
  /** B16 W1-U4：项目 Build × 专项 覆盖矩阵键。 */
  matrix: (key: string, limitBuilds = 20) =>
    ['project-matrix', key, { limitBuilds }] as const,
  /** 某项目下的设备（设备页筛选/详情页设备块共用；key 空 = 全量） */
  devicesOf: (key: string | null | undefined) => ['project-devices', key ?? '*'] as const,
  plansOf: (key: string | null | undefined) => ['project-plans', key ?? '*'] as const,
  summaryOf: (key: string | null | undefined) => ['project-summary', key ?? '*'] as const,
} as const;

/** ADR-0030 用例套件管理。 */
export const suiteKeys = {
  list: (projectKey?: string | null, q?: string | null) =>
    ['test-suites', { projectKey: projectKey ?? null, q: q ?? null }] as const,
  allLists: () => ['test-suites'] as const,
  detail: (id: number) => ['test-suite', id] as const,
  cases: (id: number, q?: string | null) =>
    ['test-suite-cases', id, { q: q ?? null }] as const,
  /** Plan 编辑器下拉缓存（usePlanEditForm）。 */
  planEditor: () => ['suites-for-plan-editor'] as const,
} as const;

/** #2958 第五道闸：脚本在位矩阵。逐台矩阵在展开行内按需拉（不进缓存键体系）。 */
export const scriptPresenceKeys = {
  summary: () => ['script-presence', 'summary'] as const,
} as const;

/** ADR-0031 平台 AI 助手。 */
export const aiAssistantKeys = {
  config: () => ['ai-assistant-config'] as const,
  sessions: () => ['ai-assistant-sessions'] as const,
  messages: (sessionId: number) => ['ai-assistant-messages', sessionId] as const,
  action: (actionId: number) => ['ai-assistant-action', actionId] as const,
  /** 管理员待审批动作队列（跨会话，仅摘要）。 */
  pendingActions: () => ['ai-assistant-pending-actions'] as const,
  /** 长命令日志——running 时由调用方开 refetchInterval 轮询。 */
  actionLog: (actionId: number) => ['ai-assistant-action-log', actionId] as const,
} as const;

/**
 * V2 控制面规范 Query Key 工厂（#4576 / #4573，供 useRealtimeV2 与 U3/U4 共用）。
 * 统一挂在 ['v2'] 前缀下，便于按域精细失效而不触碰 V1 缓存命名空间。
 */
export const v2Keys = {
  all: () => ['v2'] as const,
  systemHealth: () => ['v2', 'system-health'] as const,
  fleetLiveTelemetry: (params: Record<string, unknown> = {}) =>
    ['v2', 'fleet-live-telemetry', params] as const,
  fleetLiveTelemetryAll: () => ['v2', 'fleet-live-telemetry'] as const,
  planRunLiveState: (planRunId: number) =>
    ['v2', 'plan-run-live-state', planRunId] as const,
  planRunLogMonitor: (planRunId: number) =>
    ['v2', 'plan-run-log-monitor', planRunId] as const,
  planRunCustomArtifactsAll: (planRunId: number) => ['v2', 'plan-run-custom-artifacts', planRunId] as const,
  planRunCustomArtifacts: (planRunId: number, params: Record<string, unknown> = {}) => ['v2', 'plan-run-custom-artifacts', planRunId, params] as const,
  deliveryProjection: (planRunId: number) =>
    ['v2', 'delivery-projection', planRunId] as const,
  deliveryProjectionAll: () => ['v2', 'delivery-projection'] as const,
  freezePackages: (rootPlanRunId?: number | null) =>
    ['v2', 'delivery-freeze-packages', rootPlanRunId ?? null] as const,
  freezePackagesAll: () => ['v2', 'delivery-freeze-packages'] as const,
  freezePackage: (packageId: string) =>
    ['v2', 'delivery-freeze-package', packageId] as const,
  deliveryExports: (packageId: string) =>
    ['v2', 'delivery-exports', packageId] as const,
  deliveryExport: (exportId: string) =>
    ['v2', 'delivery-export', exportId] as const,
} as const;
