import type {
  Plan,
  PipelineDef,
  PipelinePhase,
  PipelineStep,
  PipelineTemplate,
  PlanStepCreate,
} from '@/utils/api';
import type {
  PlanContractWarning,
  Specialty,
  WatcherPolicy,
  WatcherUnavailableAction,
} from '@/utils/api/types';

export const EMPTY_LIFECYCLE: PipelineDef = {
  lifecycle: {
    init: [
      {
        // 与 8 个种子模板同值（check_device 1.0.2 / 180s / retry 1）。
        // 编辑器新建的 Plan 直接提交本对象，所以这里就是**第二个生产者**：
        // 曾钉 check_device 1.0.0 + 30s + retry 0，用编辑器建的 Plan 拿不到
        // v1.0.1 的诊断修复与 v1.0.2 的 boot 门/150s 预算（#3109）。
        // 守卫：tests/test_plan_editor_empty_lifecycle_3109.py 同时解析本文件。
        step_id: 'step_init_1',
        action: 'script:check_device',
        version: '1.0.2',
        params: {},
        timeout_seconds: 180,
        retry: 1,
        enabled: true,
      },
    ],
    teardown: [],
  },
};

/** Watcher 四可编辑子键（#3653 §3.4）；其余子键只读保留。 */
export const WATCHER_EDITABLE_KEYS = [
  'enabled',
  'on_unavailable',
  'paths',
  'required_categories',
] as const;

export const WATCHER_PATH_CATEGORIES = ['AEE', 'VENDOR_AEE', 'MOBILELOG'] as const;
export type WatcherPathCategory = (typeof WATCHER_PATH_CATEGORIES)[number];

export const WATCHER_ON_UNAVAILABLE_VALUES = ['fail', 'degraded', 'skip'] as const;

export function snapshot(value: unknown): string {
  return JSON.stringify(value);
}

export function findStepInLifecycle(lc: PipelineDef, stepKey: string | null) {
  if (!stepKey) return { phase: null as PipelinePhase | null, index: -1 as number };
  const lifecycle = lc.lifecycle;
  const sources: Array<[PipelinePhase, PipelineStep[]]> = [
    ['init', lifecycle.init ?? []],
    ['patrol', lifecycle.patrol?.steps ?? []],
    ['teardown', lifecycle.teardown ?? []],
  ];
  for (const [phase, steps] of sources) {
    const idx = steps.findIndex((s) => s.step_id === stepKey);
    if (idx >= 0) return { phase, index: idx };
  }
  return { phase: null as PipelinePhase | null, index: -1 };
}

export function rebuildLifecycleFromPlan(plan: Plan): PipelineDef {
  const init: PipelineStep[] = [];
  const patrol: PipelineStep[] = [];
  const teardown: PipelineStep[] = [];

  const sorted = [...(plan.steps || [])].sort(
    (a, b) => a.stage.localeCompare(b.stage) || a.sort_order - b.sort_order,
  );

  for (const s of sorted) {
    const stepDef: PipelineStep = {
      step_id: s.step_key,
      action: `script:${s.script_name}`,
      version: s.script_version,
      // #508 步骤级 params：读回（null/缺省 → 空对象，保持 snapshot() 脏检查稳定）
      params: s.params ?? {},
      // #2454：与下面 stall_seconds 同一条规则——**无值就不写键**。此前读回把 NULL
      // 折成 30，而保存是整体替换 PlanStep 行，于是「打开 + 保存」一次就把「未配置」
      // 钉死成 30，压掉后端 `STP_STEP_WALL_CLOCK_SECONDS` → 300s 的回落链
      // （契约三态见 `components/pipeline/stepTiming.ts`）。
      ...(s.timeout_seconds != null ? { timeout_seconds: s.timeout_seconds } : {}),
      retry: s.retry ?? 0,
      enabled: s.enabled !== false,
      // 编辑器没有停滞钟输入框，但保存是整体替换 PlanStep 行：这里不读回来、
      // buildStepsForApi 不发回去，打开 Plan 点一次保存就把它清成 NULL。
      // 只在有值时写键，保持无停滞钟的 Plan 的 snapshot() 结果不变（脏检查依赖它）。
      ...(s.stall_seconds != null ? { stall_seconds: s.stall_seconds } : {}),
      // B12-U9：原子组同规则——后端已返回的组名/履约标记必须读回 lifecycle，
      // 否则「打开 Plan → 保存」整体替换会把刷机临界区保护静默清掉。
      // 只在已配置时写键，保持无原子组 Plan 的 snapshot() 脏检查稳定。
      ...(s.atomic_group ? { atomic_group: s.atomic_group } : {}),
      ...(s.skip_satisfies_delivery ? { skip_satisfies_delivery: true } : {}),
    };
    if (s.stage === 'init') init.push(stepDef);
    else if (s.stage === 'patrol') patrol.push(stepDef);
    else teardown.push(stepDef);
  }

  return {
    lifecycle: {
      init,
      patrol: patrol.length
        ? {
            // 结构上 PipelinePatrol.interval_seconds 是 number；真实 Plan 可能为 null。
            // 计划级间隔以 PlanFormDraft.patrolIntervalSeconds 为准，这里只保结构。
            interval_seconds: plan.patrol_interval_seconds ?? 60,
            steps: patrol,
          }
        : undefined,
      teardown,
      timeout_seconds: plan.timeout_seconds ?? undefined,
    },
  };
}

/** 仅步骤图（不含计划级巡检间隔/时长），用于判断是否需要 PUT steps。 */
export function lifecycleStepsOnlySnapshot(lifecycle: PipelineDef): string {
  return snapshot({
    init: lifecycle.lifecycle.init ?? [],
    patrolSteps: lifecycle.lifecycle.patrol?.steps ?? [],
    teardown: lifecycle.lifecycle.teardown ?? [],
  });
}

export function cloneWatcherPolicy(
  policy: WatcherPolicy | Record<string, unknown> | null | undefined,
): Record<string, unknown> | null {
  if (policy == null) return null;
  return structuredClone(policy) as Record<string, unknown>;
}

/** 从完整 watcher 草稿取出 UI 四键；未知子键不进入编辑面。 */
export function watcherEditableSlice(policy: Record<string, unknown> | null): {
  enabled?: boolean;
  on_unavailable?: WatcherUnavailableAction;
  paths?: Record<string, string[]>;
  required_categories?: string[];
} {
  if (!policy) return {};
  const out: {
    enabled?: boolean;
    on_unavailable?: WatcherUnavailableAction;
    paths?: Record<string, string[]>;
    required_categories?: string[];
  } = {};
  if ('enabled' in policy) out.enabled = Boolean(policy.enabled);
  if (
    typeof policy.on_unavailable === 'string' &&
    (WATCHER_ON_UNAVAILABLE_VALUES as readonly string[]).includes(policy.on_unavailable)
  ) {
    out.on_unavailable = policy.on_unavailable as WatcherUnavailableAction;
  }
  if (policy.paths && typeof policy.paths === 'object' && !Array.isArray(policy.paths)) {
    out.paths = policy.paths as Record<string, string[]>;
  }
  if (Array.isArray(policy.required_categories)) {
    out.required_categories = policy.required_categories.filter((x): x is string => typeof x === 'string');
  }
  return out;
}

/** 未知（非四可编辑）子键列表，供只读展示并在保存时随对象保留。 */
export function watcherUnknownKeys(policy: Record<string, unknown> | null): string[] {
  if (!policy) return [];
  const editable = new Set<string>(WATCHER_EDITABLE_KEYS);
  return Object.keys(policy).filter((k) => !editable.has(k)).sort();
}

/**
 * 解析计划级正整数设置：空 → null（继承/未设）；非法小数/负值/0 → invalid。
 * barrier 硬顶清空必须是 null（继承主机），不得预填回落链默认数字。
 */
export function parsePlanPositiveIntInput(raw: string): number | null | 'invalid' {
  if (raw.trim() === '') return null;
  if (!/^\d+$/.test(raw.trim())) return 'invalid';
  const n = Number(raw.trim());
  if (!Number.isInteger(n) || n < 1) return 'invalid';
  return n;
}

export function parseStepNonNegativeIntInput(raw: string): number | null | 'invalid' {
  if (raw.trim() === '') return null;
  if (!/^\d+$/.test(raw.trim())) return 'invalid';
  const n = Number(raw.trim());
  if (!Number.isInteger(n) || n < 0) return 'invalid';
  return n;
}

export function isWatcherOnUnavailable(value: unknown): value is WatcherUnavailableAction {
  return typeof value === 'string' && (WATCHER_ON_UNAVAILABLE_VALUES as readonly string[]).includes(value);
}

/** 编辑表单草稿的统一快照形状（isDirty 与远端变更比对共用，键序固定）。 */
export interface PlanFormDraft {
  name: string;
  description: string;
  nextPlanId: number | null;
  projectKey: string;
  specialtyKey: string;
  suiteName: string;
  lifecycle: PipelineDef;
  /** 计划级设置：从真实 Plan 加载，不用登记默认数字回填（#3653 U6）。 */
  patrolIntervalSeconds: number | null;
  timeoutSeconds: number | null;
  barrierTimeoutSeconds: number | null;
  barrierMaxWaitSeconds: number | null;
  autoArchiveIntervalSeconds: number | null;
  /** 完整 watcher 对象（含未知子键）；null=未设；{}=显式清空。 */
  watcherPolicy: Record<string, unknown> | null;
}

/**
 * 草稿快照：所有可编辑业务字段（含归属项目/专项/套件绑定，#966；含 U6 计划设置）。
 * orig 与 current 必须走同一函数，保证键序一致、脏检查稳定。
 */
export function draftSnapshot(draft: PlanFormDraft): string {
  return snapshot({
    name: draft.name,
    description: draft.description,
    nextPlanId: draft.nextPlanId,
    projectKey: draft.projectKey,
    specialtyKey: draft.specialtyKey,
    suiteName: draft.suiteName,
    steps: lifecycleStepsOnlySnapshot(draft.lifecycle),
    patrolIntervalSeconds: draft.patrolIntervalSeconds,
    timeoutSeconds: draft.timeoutSeconds,
    barrierTimeoutSeconds: draft.barrierTimeoutSeconds,
    barrierMaxWaitSeconds: draft.barrierMaxWaitSeconds,
    autoArchiveIntervalSeconds: draft.autoArchiveIntervalSeconds,
    watcherPolicy: draft.watcherPolicy,
  });
}

/** 由远端 Plan 行构造同形状草稿快照（远端变更比对，#967）。 */
export function planDraftSnapshot(plan: Plan): string {
  return draftSnapshot({
    name: plan.name,
    description: plan.description || '',
    nextPlanId: plan.next_plan_id ?? null,
    projectKey: plan.project_key || '',
    specialtyKey: plan.specialty_key || '',
    suiteName: plan.suite_name || '',
    lifecycle: rebuildLifecycleFromPlan(plan),
    patrolIntervalSeconds: plan.patrol_interval_seconds ?? null,
    timeoutSeconds: plan.timeout_seconds ?? null,
    barrierTimeoutSeconds: plan.barrier_timeout_seconds ?? null,
    barrierMaxWaitSeconds: plan.barrier_max_wait_seconds ?? null,
    autoArchiveIntervalSeconds: plan.auto_archive_interval_seconds ?? null,
    watcherPolicy: cloneWatcherPolicy(plan.watcher_policy),
  });
}

export function buildStepsForApi(lifecycle: PipelineDef): PlanStepCreate[] {
  const out: PlanStepCreate[] = [];
  const lc = lifecycle.lifecycle;
  const append = (phase: 'init' | 'patrol' | 'teardown', steps: PipelineStep[]) => {
    steps.forEach((s, i) => {
      const action = s.action || '';
      const scriptName = action.startsWith('script:') ? action.slice(7) : '';
      out.push({
        step_key: s.step_id || `step_${phase}_${i}`,
        script_name: scriptName,
        script_version: s.version || '',
        stage: phase,
        sort_order: i,
        timeout_seconds: s.timeout_seconds ?? null,
        stall_seconds: s.stall_seconds ?? null,
        // #508 步骤级 params：空对象不写键，避免既有 Plan 保存后多出
        // ``params: {}``（后端 NULL 语义 = 纯 default_params）。
        ...(s.params && Object.keys(s.params).length > 0 ? { params: s.params } : {}),
        // B12-U9：原子组必须发回后端；未配置时不写键（后端缺省=false/NULL），
        // 与后端 apply_atomic_step_fields 的「未写=未配置」语义一致。
        ...(s.atomic_group ? { atomic_group: s.atomic_group } : {}),
        ...(s.skip_satisfies_delivery ? { skip_satisfies_delivery: true } : {}),
        retry: s.retry ?? 0,
        enabled: s.enabled !== false,
      });
    });
  };
  if (lc.init) append('init', lc.init);
  if (lc.patrol?.steps) append('patrol', lc.patrol.steps);
  if (lc.teardown) append('teardown', lc.teardown);
  return out;
}

/** 是否存在启用中的 patrol 步骤（与巡检间隔互相约束）。 */
export function hasEnabledPatrolSteps(lifecycle: PipelineDef): boolean {
  return (lifecycle.lifecycle.patrol?.steps ?? []).some((s) => s.enabled !== false);
}

export function validatePlanSettingsDraft(draft: {
  patrolIntervalSeconds: number | null;
  timeoutSeconds: number | null;
  barrierTimeoutSeconds: number | null;
  barrierMaxWaitSeconds: number | null;
  autoArchiveIntervalSeconds: number | null;
  watcherPolicy: Record<string, unknown> | null;
  lifecycle: PipelineDef;
}): string | null {
  const ints: Array<[string, number | null]> = [
    ['巡检间隔', draft.patrolIntervalSeconds],
    ['巡检时长', draft.timeoutSeconds],
    ['初始化同步等待预算', draft.barrierTimeoutSeconds],
    ['初始化同步累计等待硬顶', draft.barrierMaxWaitSeconds],
    ['自动归档间隔', draft.autoArchiveIntervalSeconds],
  ];
  for (const [label, value] of ints) {
    if (value != null && (!Number.isInteger(value) || value < 1)) {
      return `${label}必须是 ≥1 的整数，或留空`;
    }
  }
  if (hasEnabledPatrolSteps(draft.lifecycle) && draft.patrolIntervalSeconds == null) {
    return '存在启用的巡检步骤时，巡检间隔必须填写（≥1 秒）';
  }
  const wp = draft.watcherPolicy;
  if (wp) {
    if ('on_unavailable' in wp && wp.on_unavailable != null && !isWatcherOnUnavailable(wp.on_unavailable)) {
      return '采集不可用时只接受 fail / degraded / skip';
    }
    if ('paths' in wp && wp.paths != null) {
      if (typeof wp.paths !== 'object' || Array.isArray(wp.paths)) {
        return '采集路径必须是分类到路径数组的对象';
      }
      // 只校验三类获准编辑分类；未知分类原样保留，不得因存量 CUSTOM 等拒存。
      for (const [cat, paths] of Object.entries(wp.paths as Record<string, unknown>)) {
        if (!(WATCHER_PATH_CATEGORIES as readonly string[]).includes(cat)) continue;
        if (!Array.isArray(paths) || paths.some((p) => typeof p !== 'string')) {
          return `${cat} 路径必须是字符串数组`;
        }
      }
    }
    if ('required_categories' in wp && wp.required_categories != null) {
      if (!Array.isArray(wp.required_categories)) {
        return '必需日志分类必须是字符串数组';
      }
      // 只要求元素为字符串；未知分类（如 CUSTOM）原样保留，不按三分类白名单拒存。
      // 获准编辑的三类若出现，仍须是字符串（已由上式覆盖）。
      if (wp.required_categories.some((c) => typeof c !== 'string')) {
        return '必需日志分类必须是字符串数组';
      }
    }
  }
  return null;
}

export function validateStepRuntimeDraft(
  step: PipelineStep,
  scriptCapabilities: string[] | undefined,
): string | null {
  const retry = step.retry ?? 0;
  if (!Number.isInteger(retry) || retry < 0 || retry > 5) {
    return '重试次数必须是 0..5 的整数';
  }
  const timeout = step.timeout_seconds;
  const stall = step.stall_seconds;
  if (timeout != null && (!Number.isInteger(timeout) || timeout < 0)) {
    return '步骤超时必须是 ≥0 的整数，或留空继承主机';
  }
  if (stall != null && (!Number.isInteger(stall) || stall < 0)) {
    return '步骤停滞上限必须是 ≥0 的整数，或留空';
  }
  if (timeout === 0) {
    if (stall == null || stall < 1) {
      return '超时=0（不限）时必须同时配置停滞上限 ≥1 秒';
    }
    if (!scriptCapabilities?.includes('progress_stamps')) {
      return '超时=0 且配置停滞钟时，脚本版本必须声明 progress_stamps 能力';
    }
  }
  if (stall != null && stall > 0 && !scriptCapabilities?.includes('progress_stamps')) {
    return '停滞上限 >0 要求脚本版本已接入 PROGRESS（progress_stamps）';
  }
  return null;
}

function normalizeTemplateSteps(steps: PipelineStep[] | undefined, phase: PipelinePhase): PipelineStep[] {
  return (steps ?? []).map((step, index) => ({
    step_id: step.step_id || `${phase}_${index + 1}`,
    action: step.action,
    version: step.version,
    params: step.params ? (structuredClone(step.params) as Record<string, unknown>) : {},
    ...(step.timeout_seconds != null ? { timeout_seconds: step.timeout_seconds } : {}),
    ...(step.stall_seconds != null ? { stall_seconds: step.stall_seconds } : {}),
    // B12-U9：模板自带的原子组/履约标记必须进入草稿，否则「应用模板 → 保存」
    // 第一步就丢组，后续派发硬闸（atomic_protection_lost）也无从满足。
    ...(step.atomic_group ? { atomic_group: step.atomic_group } : {}),
    ...(step.skip_satisfies_delivery ? { skip_satisfies_delivery: true } : {}),
    retry: step.retry ?? 0,
    enabled: step.enabled !== false,
  }));
}

/**
 * #4182 Phase 2：把内置 JSON 模板展开为可编辑的新建 Plan 草稿。
 * 保留模板步骤的脚本版本、参数、超时与重试，并带出专项归属与可选 plan_defaults。
 */
export function buildDraftFromTemplate(
  template: PipelineTemplate,
  options?: { existingName?: string; existingProjectKey?: string },
): PlanFormDraft {
  const rawLc = template.pipeline_def?.lifecycle;
  const init = normalizeTemplateSteps(rawLc?.init, 'init');
  const patrolSteps = normalizeTemplateSteps(rawLc?.patrol?.steps, 'patrol');
  const teardown = normalizeTemplateSteps(rawLc?.teardown, 'teardown');
  const patrolIntervalSeconds =
    patrolSteps.length > 0 && rawLc?.patrol?.interval_seconds != null
      ? rawLc.patrol.interval_seconds
      : null;
  const timeoutSeconds = rawLc?.timeout_seconds ?? null;
  const defaults = template.plan_defaults ?? null;

  const lifecycle: PipelineDef = {
    lifecycle: {
      init,
      ...(patrolSteps.length > 0
        ? {
            patrol: {
              interval_seconds: patrolIntervalSeconds ?? 300,
              steps: patrolSteps,
            },
          }
        : {}),
      teardown,
      ...(timeoutSeconds != null ? { timeout_seconds: timeoutSeconds } : {}),
    },
  };

  return {
    name: options?.existingName ?? '',
    description: template.description || '',
    nextPlanId: null,
    projectKey: options?.existingProjectKey ?? '',
    specialtyKey: template.specialty_key || '',
    suiteName: '',
    lifecycle,
    patrolIntervalSeconds,
    timeoutSeconds,
    barrierTimeoutSeconds: defaults?.barrier_timeout_seconds ?? null,
    barrierMaxWaitSeconds: defaults?.barrier_max_wait_seconds ?? null,
    autoArchiveIntervalSeconds: defaults?.auto_archive_interval_seconds ?? null,
    watcherPolicy: cloneWatcherPolicy(defaults?.watcher_policy ?? null),
  };
}

/**
 * #4182 Phase 2：把已有 Plan 复制为独立新建草稿（不继承 next_plan_id 与乐观锁基准）。
 */
export function buildDraftFromClonePlan(source: Plan): PlanFormDraft {
  return {
    name: `${source.name}（副本）`,
    description: source.description || '',
    nextPlanId: null,
    projectKey: source.project_key || '',
    specialtyKey: source.specialty_key || '',
    suiteName: source.suite_name || '',
    lifecycle: rebuildLifecycleFromPlan(source),
    patrolIntervalSeconds: source.patrol_interval_seconds ?? null,
    timeoutSeconds: source.timeout_seconds ?? null,
    barrierTimeoutSeconds: source.barrier_timeout_seconds ?? null,
    barrierMaxWaitSeconds: source.barrier_max_wait_seconds ?? null,
    autoArchiveIntervalSeconds: source.auto_archive_interval_seconds ?? null,
    watcherPolicy: cloneWatcherPolicy(source.watcher_policy),
  };
}

/** 判断草稿中是否包含启用中的 MTBF 步骤（ADR-0030 v1.8 要求必须绑定套件）。 */
export function hasEnabledMtbfSteps(lifecycle: PipelineDef): boolean {
  const lc = lifecycle.lifecycle;
  const all = [
    ...(lc.init ?? []),
    ...(lc.patrol?.steps ?? []),
    ...(lc.teardown ?? []),
  ];
  return all.some((s) => s.enabled !== false && (s.action ?? '').startsWith('script:mtbf_'));
}

const LOG_CLEANUP_INIT_SCRIPTS = new Set(['clean_env', 'monkey_setup', 'gpu_setup']);

function parseSemverTuple(version: string | null | undefined): number[] | null {
  if (!version) return null;
  const raw = version.trim();
  if (!raw) return null;
  const tokens = raw.split('.');
  const out: number[] = [];
  for (const token of tokens) {
    if (!/^\d+$/.test(token)) return null;
    out.push(Number(token));
  }
  return out.length > 0 ? out : null;
}

function compareSemverTuples(a: number[], b: number[]): number {
  const len = Math.max(a.length, b.length);
  for (let i = 0; i < len; i += 1) {
    const av = a[i] ?? 0;
    const bv = b[i] ?? 0;
    if (av !== bv) return av < bv ? -1 : 1;
  }
  return 0;
}

function pickHigherVersion(a: string, b: string): string {
  const ta = parseSemverTuple(a);
  const tb = parseSemverTuple(b);
  if (!ta && !tb) return a;
  if (!ta) return b;
  if (!tb) return a;
  return compareSemverTuples(tb, ta) > 0 ? b : a;
}

function isVersionLower(current: string | null | undefined, target: string): boolean {
  const cur = parseSemverTuple(current);
  const tgt = parseSemverTuple(target);
  if (!cur || !tgt) return false;
  return compareSemverTuples(cur, tgt) < 0;
}

/** ADR-0072：返回当前专项声明的标准公共前置脚本名集合（flash/ops 返回空集）。 */
export function standardPrestepScriptNames(specialty: Specialty | undefined): Set<string> {
  if (!specialty?.contract?.requires_standard_presteps) return new Set();
  return new Set(specialty.contract.standard_presteps.map((p) => p.script_name));
}

/**
 * ADR-0072 D3.3：将无状态草稿前置合成接口返回的 PlanStepCreate[] 还原为编辑态 PipelineDef。
 * 保留计划级 patrol 间隔与 timeout_seconds，字段缺省规则与 rebuildLifecycleFromPlan 对齐。
 */
export function rebuildLifecycleFromStepInputs(
  steps: PlanStepCreate[],
  baseLifecycle: PipelineDef,
): PipelineDef {
  const init: PipelineStep[] = [];
  const patrol: PipelineStep[] = [];
  const teardown: PipelineStep[] = [];

  const indexed = steps.map((step, originalIndex) => ({ step, originalIndex }));
  indexed.sort(
    (a, b) =>
      a.step.stage.localeCompare(b.step.stage) ||
      (a.step.sort_order ?? 0) - (b.step.sort_order ?? 0) ||
      a.originalIndex - b.originalIndex,
  );

  for (const { step: s } of indexed) {
    const stepDef: PipelineStep = {
      step_id: s.step_key,
      action: `script:${s.script_name}`,
      version: s.script_version,
      params: s.params ? (structuredClone(s.params) as Record<string, unknown>) : {},
      ...(s.timeout_seconds != null ? { timeout_seconds: s.timeout_seconds } : {}),
      retry: s.retry ?? 0,
      enabled: s.enabled !== false,
      ...(s.stall_seconds != null ? { stall_seconds: s.stall_seconds } : {}),
      ...(s.atomic_group ? { atomic_group: s.atomic_group } : {}),
      ...(s.skip_satisfies_delivery ? { skip_satisfies_delivery: true } : {}),
    };
    if (s.stage === 'init') init.push(stepDef);
    else if (s.stage === 'patrol') patrol.push(stepDef);
    else teardown.push(stepDef);
  }

  return {
    lifecycle: {
      init,
      ...(patrol.length > 0
        ? {
            patrol: {
              interval_seconds: baseLifecycle.lifecycle.patrol?.interval_seconds ?? 60,
              steps: patrol,
            },
          }
        : {}),
      teardown,
      ...(baseLifecycle.lifecycle.timeout_seconds != null
        ? { timeout_seconds: baseLifecycle.lifecycle.timeout_seconds }
        : {}),
    },
  };
}

/**
 * ADR-0072 D3.2：客户端草稿态软契约警告实时预览（非阻断，镜像 backend/services/plan_contract.py）。
 * 仅用于编辑期间的实时软提示；落库事实与权威校验仍以服务端返回为准。
 */
export function evaluateDraftContractWarnings(
  specialty: Specialty | undefined,
  lifecycle: PipelineDef,
): PlanContractWarning[] {
  const contract = specialty?.contract;
  if (!specialty || !contract?.requires_standard_presteps) return [];

  const enabledInit = (lifecycle.lifecycle.init ?? []).filter((s) => s.enabled !== false);
  const warnings: PlanContractWarning[] = [];

  for (const prestep of contract.standard_presteps) {
    const matches = enabledInit.filter((st) => {
      const name = st.action?.startsWith('script:') ? st.action.slice(7).trim() : (st.action ?? '').trim();
      return name === prestep.script_name;
    });
    if (matches.length === 0) {
      warnings.push({
        code: 'missing_standard_prestep',
        severity: 'warning',
        script_name: prestep.script_name,
        stage: prestep.stage,
        current_version: null,
        recommended_min_version: prestep.recommended_min_version,
        message: `稳定性专项「${specialty.display_name}」建议在 init 阶段配置标准前置步骤 ${prestep.script_name}（推荐 >= ${prestep.recommended_min_version}）`,
      });
      continue;
    }

    let bestVer = (matches[0].version ?? '').trim();
    for (let i = 1; i < matches.length; i += 1) {
      bestVer = pickHigherVersion(bestVer, (matches[i].version ?? '').trim());
    }
    if (isVersionLower(bestVer, prestep.recommended_min_version)) {
      warnings.push({
        code: 'outdated_standard_prestep',
        severity: 'warning',
        script_name: prestep.script_name,
        stage: prestep.stage,
        current_version: bestVer,
        recommended_min_version: prestep.recommended_min_version,
        message: `标准前置步骤 ${prestep.script_name}@${bestVer} 低于推荐版本 ${prestep.recommended_min_version}`,
      });
    }
  }

  const cleanupIndices: number[] = [];
  const logPrepareIndices: number[] = [];
  enabledInit.forEach((st, idx) => {
    const name = st.action?.startsWith('script:') ? st.action.slice(7).trim() : (st.action ?? '').trim();
    if (LOG_CLEANUP_INIT_SCRIPTS.has(name)) cleanupIndices.push(idx);
    if (name === 'log_prepare') logPrepareIndices.push(idx);
  });

  if (cleanupIndices.length > 0 && logPrepareIndices.length > 0) {
    const lastCleanupIdx = cleanupIndices[cleanupIndices.length - 1];
    const firstLogIdx = logPrepareIndices[0];
    if (firstLogIdx < lastCleanupIdx) {
      warnings.push({
        code: 'standard_prestep_order',
        severity: 'warning',
        script_name: 'log_prepare',
        stage: 'init',
        current_version: null,
        recommended_min_version: null,
        message: '建议将 log_prepare 排布在 clean_env / 日志清理步骤之后，避免日志开启后被后续清理步骤清除',
      });
    }
  }

  return warnings;
}
