import { useState, useMemo, useCallback, useEffect, useRef } from 'react';
import { useNavigate, useBeforeUnload, useSearchParams } from 'react-router-dom';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useToast } from '@/hooks/useToast';
import {
  api,
  ApiError,
  fetchAllPlans,
  type Plan,
  type PlanCreate,
  type PlanUpdate,
  type PipelineDef,
  type PipelineStep,
  type PipelineTemplate,
  type ScriptEntry,
} from '@/utils/api';
import type {
  DraftPrestepChange,
  DraftParameterProjectionRequest,
  ParameterProjection,
  PlanContractWarning,
  Specialty,
} from '@/utils/api/types';
import { projectKeys } from '@/utils/api/queryKeys';
import { planKeys } from '@/utils/api/queryKeys';
import {
  EMPTY_LIFECYCLE,
  buildDraftFromClonePlan,
  buildDraftFromTemplate,
  buildStepsForApi,
  cloneWatcherPolicy,
  draftSnapshot,
  evaluateDraftContractWarnings,
  findStepInLifecycle,
  lifecycleStepsOnlySnapshot,
  planDraftSnapshot,
  rebuildLifecycleFromPlan,
  rebuildLifecycleFromStepInputs,
  validatePlanSettingsDraft,
  validateStepRuntimeDraft,
  type PlanFormDraft,
} from './planEditUtils';

export type ConfirmLeaveState = null | { type: 'switch' | 'execute'; targetPlanId?: number };

/** 空表单的草稿快照基线：首帧 isDirty=false，新建 Plan 与「远端变更守卫」共用。 */
const EMPTY_DRAFT_SNAPSHOT = draftSnapshot({
  name: '',
  description: '',
  nextPlanId: null,
  projectKey: '',
  specialtyKey: '',
  suiteName: '',
  lifecycle: EMPTY_LIFECYCLE,
  patrolIntervalSeconds: null,
  timeoutSeconds: null,
  barrierTimeoutSeconds: null,
  barrierMaxWaitSeconds: null,
  autoArchiveIntervalSeconds: null,
  watcherPolicy: null,
});

function scriptCapabilitiesForStep(
  step: PipelineStep,
  scripts: ScriptEntry[] | undefined,
): string[] | undefined {
  const scriptName = step.action?.startsWith('script:') ? step.action.slice(7) : step.action;
  const matched = scripts?.find((s) => s.name === scriptName && s.version === step.version);
  return matched?.capabilities;
}

export function usePlanEditForm(planId: number | null) {
  const isNew = planId == null;
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const toast = useToast();
  const queryClient = useQueryClient();

  const templateParam = isNew ? (searchParams.get('template') || '').trim() || null : null;
  const specialtyParam = isNew ? (searchParams.get('specialty') || '').trim() || null : null;
  const projectParam = isNew ? (searchParams.get('project') || '').trim() || null : null;
  const rawCloneParam = isNew ? searchParams.get('clone') : null;
  const parsedCloneId = rawCloneParam != null && rawCloneParam.trim() !== '' ? Number(rawCloneParam) : Number.NaN;
  const clonePlanId = isNew && Number.isInteger(parsedCloneId) && parsedCloneId > 0 ? parsedCloneId : null;

  const [templatePickerOpen, setTemplatePickerOpen] = useState(false);
  const [pendingTemplate, setPendingTemplate] = useState<PipelineTemplate | null>(null);
  const [appliedSeedKey, setAppliedSeedKey] = useState<string | null>(null);
  const [syncingPresteps, setSyncingPresteps] = useState(false);
  const [lastPrestepSync, setLastPrestepSync] = useState<{
    specialtyKey: string;
    stepsSnapshot: string;
    changes: DraftPrestepChange[];
    contractWarnings: PlanContractWarning[];
  } | null>(null);

  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [nextPlanId, setNextPlanId] = useState<number | null>(null);
  // ADR-0029（#405）：归属项目/专项；orig* 用于「仅变更字段进 update payload」
  const [projectKey, setProjectKey] = useState('');
  const [specialtyKey, setSpecialtyKeyRaw] = useState('');
  const [origProjectKey, setOrigProjectKey] = useState('');
  const [origSpecialtyKey, setOrigSpecialtyKey] = useState('');
  // ADR-0030 v1.4（#430）：套件绑定；空 = P0 文件真源模式
  const [suiteName, setSuiteName] = useState('');
  const [origSuiteName, setOrigSuiteName] = useState('');
  const [lifecycle, setLifecycleRaw] = useState<PipelineDef>(EMPTY_LIFECYCLE);
  const [patrolIntervalSeconds, setPatrolIntervalSeconds] = useState<number | null>(null);
  const [timeoutSeconds, setTimeoutSeconds] = useState<number | null>(null);
  const [barrierTimeoutSeconds, setBarrierTimeoutSeconds] = useState<number | null>(null);
  const [barrierMaxWaitSeconds, setBarrierMaxWaitSeconds] = useState<number | null>(null);
  const [autoArchiveIntervalSeconds, setAutoArchiveIntervalSeconds] = useState<number | null>(null);
  const [watcherPolicy, setWatcherPolicy] = useState<Record<string, unknown> | null>(null);
  const [selectedStepKey, setSelectedStepKey] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [showJson, setShowJson] = useState(false);
  const [confirmLeave, setConfirmLeave] = useState<ConfirmLeaveState>(null);
  const [chainAppendDialog, setChainAppendDialog] = useState<'confirm-save' | 'name' | null>(null);
  const [chainAppendName, setChainAppendName] = useState('');
  const [basePlan, setBasePlan] = useState<Plan | null>(null);
  const [origSnapshot, setOrigSnapshot] = useState(EMPTY_DRAFT_SNAPSHOT);
  const [origStepsSnapshot, setOrigStepsSnapshot] = useState(lifecycleStepsOnlySnapshot(EMPTY_LIFECYCLE));

  const {
    data: plan,
    isLoading: planLoading,
    isError: planIsError,
    error: planError,
    refetch: refetchPlan,
  } = useQuery({
    queryKey: planKeys.detail(planId!),
    queryFn: () => api.plans.get(planId!),
    enabled: planId != null,
  });

  const {
    data: allPlans,
    isError: allPlansIsError,
    error: allPlansError,
    refetch: refetchAllPlans,
  } = useQuery({
    queryKey: planKeys.list(200),
    // #3147：链尾下拉与 next_plan_id 名称解析需要**完整**计划集，不能单次请求当全量
    queryFn: () => fetchAllPlans(),
  });

  const {
    data: scripts,
    isError: scriptsIsError,
    error: scriptsError,
    refetch: refetchScripts,
  } = useQuery({
    queryKey: ['scripts-active'],
    queryFn: () => api.scripts.list(true),
    staleTime: 60_000,
  });

  // ADR-0029（#405）：归属选择的数据源。字典失败不阻塞编辑（非依赖项）。
  const { data: projects } = useQuery({
    // #2052：与选择器/指派弹窗共用同一数据集（仅 ACTIVE），归口到 `active()`；
    // 原先用私有键 `['projects-for-plan-editor']` 的副作用是项目增删改后的
    // `invalidateQueries(['projects'])` 覆盖不到它（编辑器会拿到陈旧列表）。
    queryKey: projectKeys.active(),
    queryFn: () => api.projects.listActive(),
    staleTime: 60_000,
  });
  const { data: specialties } = useQuery({
    queryKey: ['specialties'],
    queryFn: () => api.plans.listSpecialties(),
    staleTime: 300_000,
  });
  // ADR-0030（#430）：套件下拉；失败不阻塞编辑（与 projects/specialties 同口径）
  const { data: suites } = useQuery({
    queryKey: ['suites-for-plan-editor'],
    queryFn: () => api.suites.list({ is_active: true }),
    staleTime: 60_000,
  });

  // #4182 Phase 2：新建态按需拉取模板列表、?template=<name> 与 ?clone=<id> 种子。
  const {
    data: templates,
    isLoading: templatesLoading,
    isError: templatesIsError,
    error: templatesError,
    refetch: refetchTemplates,
  } = useQuery({
    queryKey: planKeys.templates(),
    queryFn: () => api.pipeline.listTemplates(),
    enabled: templatePickerOpen,
    staleTime: 60_000,
  });

  const {
    data: templateSeed,
    isLoading: templateSeedLoading,
    isError: templateSeedIsError,
    error: templateSeedError,
  } = useQuery({
    queryKey: ['pipeline-template', templateParam],
    queryFn: () => api.pipeline.getTemplate(templateParam!),
    enabled: isNew && Boolean(templateParam),
    staleTime: 60_000,
    retry: false,
  });

  const {
    data: cloneSeed,
    isLoading: cloneSeedLoading,
    isError: cloneSeedIsError,
    error: cloneSeedError,
  } = useQuery({
    queryKey: planKeys.detail(clonePlanId!),
    queryFn: () => api.plans.get(clonePlanId!),
    enabled: isNew && clonePlanId != null,
    retry: false,
  });

  const [prevPlanState, setPrevPlanState] = useState<{ plan: typeof plan; isNew: boolean } | null>(null);
  // #967：用户已选择「继续编辑」的远端版本快照；同版本的重复刷新不再提示。
  const [dismissedRemote, setDismissedRemote] = useState<string | null>(null);
  // 乐观锁基准：跟随「草稿所基于的版本」。远端变更被挂起时不推进——继续编辑后
  // 保存仍以旧版本提交，由后端 409 拒绝互相覆盖（#967 验收）。
  const [baseUpdatedAt, setBaseUpdatedAt] = useState<string | undefined>(undefined);

  // #966/#3653 U6：脏状态覆盖全部可编辑业务字段（含计划设置与 watcher）。
  const currentSnapshot = useMemo(
    () =>
      draftSnapshot({
        name,
        description,
        nextPlanId,
        projectKey,
        specialtyKey,
        suiteName,
        lifecycle,
        patrolIntervalSeconds,
        timeoutSeconds,
        barrierTimeoutSeconds,
        barrierMaxWaitSeconds,
        autoArchiveIntervalSeconds,
        watcherPolicy,
      }),
    [
      name,
      description,
      nextPlanId,
      projectKey,
      specialtyKey,
      suiteName,
      lifecycle,
      patrolIntervalSeconds,
      timeoutSeconds,
      barrierTimeoutSeconds,
      barrierMaxWaitSeconds,
      autoArchiveIntervalSeconds,
      watcherPolicy,
    ],
  );
  const isDirty = currentSnapshot !== origSnapshot;

  const applyPlanToForm = (next: Plan) => {
    setBasePlan(next);
    setName(next.name);
    setDescription(next.description || '');
    setNextPlanId(next.next_plan_id ?? null);
    setProjectKey(next.project_key || '');
    setSpecialtyKeyRaw(next.specialty_key || '');
    setSuiteName(next.suite_name || '');
    setOrigProjectKey(next.project_key || '');
    setOrigSpecialtyKey(next.specialty_key || '');
    setOrigSuiteName(next.suite_name || '');
    const lc = rebuildLifecycleFromPlan(next);
    setLifecycleRaw(lc);
    // 计划级设置从真实 Plan 加载，不用登记默认数字回填（#3653 §3.5 U6）。
    setPatrolIntervalSeconds(next.patrol_interval_seconds ?? null);
    setTimeoutSeconds(next.timeout_seconds ?? null);
    setBarrierTimeoutSeconds(next.barrier_timeout_seconds ?? null);
    setBarrierMaxWaitSeconds(next.barrier_max_wait_seconds ?? null);
    setAutoArchiveIntervalSeconds(next.auto_archive_interval_seconds ?? null);
    setWatcherPolicy(cloneWatcherPolicy(next.watcher_policy));
    setSelectedStepKey(null);
    setLastPrestepSync(null);
    setOrigSnapshot(planDraftSnapshot(next));
    setOrigStepsSnapshot(lifecycleStepsOnlySnapshot(lc));
    setBaseUpdatedAt(next.updated_at);
  };

  const applyDraftToNewForm = (draft: PlanFormDraft) => {
    setName(draft.name);
    setDescription(draft.description);
    setNextPlanId(draft.nextPlanId);
    setProjectKey(draft.projectKey);
    setSpecialtyKeyRaw(draft.specialtyKey);
    setSuiteName(draft.suiteName);
    setLifecycleRaw(draft.lifecycle);
    setPatrolIntervalSeconds(draft.patrolIntervalSeconds);
    setTimeoutSeconds(draft.timeoutSeconds);
    setBarrierTimeoutSeconds(draft.barrierTimeoutSeconds);
    setBarrierMaxWaitSeconds(draft.barrierMaxWaitSeconds);
    setAutoArchiveIntervalSeconds(draft.autoArchiveIntervalSeconds);
    setWatcherPolicy(cloneWatcherPolicy(draft.watcherPolicy));
    setSelectedStepKey(null);
    setLastPrestepSync(null);
  };

  if (prevPlanState?.plan !== plan || prevPlanState?.isNew !== isNew) {
    setPrevPlanState({ plan, isNew });
    if (plan && !isNew) {
      // #967：本地草稿优先——dirty 时不重置任何草稿字段；远端内容确有变化时由
      // 提示条给「重新加载/继续编辑」两个出口，用户已选择的远端版本不重复提示。
      if (!isDirty) applyPlanToForm(plan);
    }
    if (isNew) {
      setOrigSnapshot(EMPTY_DRAFT_SNAPSHOT);
      setOrigStepsSnapshot(lifecycleStepsOnlySnapshot(EMPTY_LIFECYCLE));
      setBaseUpdatedAt(undefined);
      setDismissedRemote(null);
      setAppliedSeedKey(null);
      setLastPrestepSync(null);
    }
  }

  // #4182 Phase 2 + W2-U3：URL 种子（?template= / ?clone= / ?specialty=&project=）只应用一次，避免覆盖用户后续编辑。
  const currentSeedKey = isNew
    ? templateParam && templateSeed
      ? `template:${templateParam}:${projectParam ?? ''}`
      : clonePlanId != null && cloneSeed
        ? `clone:${clonePlanId}`
        : !templateParam && clonePlanId == null && (specialtyParam || projectParam)
          ? `query:${projectParam ?? ''}:${specialtyParam ?? ''}`
          : null
    : null;

  if (currentSeedKey && appliedSeedKey !== currentSeedKey) {
    setAppliedSeedKey(currentSeedKey);
    if (templateParam && templateSeed) {
      applyDraftToNewForm(
        buildDraftFromTemplate(templateSeed, {
          existingProjectKey: projectParam ?? undefined,
        }),
      );
    } else if (clonePlanId != null && cloneSeed) {
      applyDraftToNewForm(buildDraftFromClonePlan(cloneSeed));
    } else if (!templateParam && clonePlanId == null) {
      if (specialtyParam) setSpecialtyKeyRaw(specialtyParam);
      if (projectParam) setProjectKey(projectParam);
    }
  }

  const reportedSeedErrorRef = useRef<string | null>(null);
  useEffect(() => {
    if (isNew && templateParam && templateSeedIsError) {
      const key = `template:${templateParam}`;
      if (reportedSeedErrorRef.current !== key) {
        reportedSeedErrorRef.current = key;
        toast.error(`加载模板「${templateParam}」失败：${(templateSeedError as Error)?.message || '模板不存在'}`);
      }
    } else if (isNew && clonePlanId != null && cloneSeedIsError) {
      const key = `clone:${clonePlanId}`;
      if (reportedSeedErrorRef.current !== key) {
        reportedSeedErrorRef.current = key;
        toast.error(`加载源 Plan #${clonePlanId} 失败：${(cloneSeedError as Error)?.message || '请稍后重试'}`);
      }
    }
  }, [isNew, templateParam, templateSeedIsError, templateSeedError, clonePlanId, cloneSeedIsError, cloneSeedError, toast]);

  // B19 W2-U3 (R1-B1)：保护无状态补齐免受迟到响应覆盖。
  // 任何步骤/参数/专项/模板/重载/切换 Plan 变更均推进代次并失效在途补齐结果。
  const prestepMutationEpochRef = useRef(0);
  const prestepSyncReqSeqRef = useRef(0);
  const prestepDraftSnapshotRef = useRef({
    planId,
    isNew,
    specialtyKey,
    stepsSnapshot: lifecycleStepsOnlySnapshot(EMPTY_LIFECYCLE),
    lifecycle: EMPTY_LIFECYCLE,
    unmounted: false,
  });

  const invalidateInFlightPrestepSync = () => {
    prestepMutationEpochRef.current += 1;
    prestepSyncReqSeqRef.current += 1;
    setSyncingPresteps(false);
  };

  const setSpecialtyKey = (next: string | ((prev: string) => string)) => {
    invalidateInFlightPrestepSync();
    setSpecialtyKeyRaw(next);
  };

  const setLifecycle = (next: PipelineDef | ((prev: PipelineDef) => PipelineDef)) => {
    invalidateInFlightPrestepSync();
    setLifecycleRaw(next);
  };

  const applyTemplateNow = (tpl: PipelineTemplate) => {
    invalidateInFlightPrestepSync();
    const draft = buildDraftFromTemplate(tpl, {
      existingName: name,
      existingProjectKey: projectKey,
    });
    applyDraftToNewForm(draft);
    toast.success(`已导入模板「${tpl.display_name}」`);
  };

  const handleSelectTemplate = (tpl: PipelineTemplate) => {
    if (isDirty) {
      setPendingTemplate(tpl);
      return;
    }
    applyTemplateNow(tpl);
  };

  const confirmApplyPendingTemplate = () => {
    if (!pendingTemplate) return;
    const target = pendingTemplate;
    setPendingTemplate(null);
    applyTemplateNow(target);
  };

  const handleCloneCurrent = () => {
    if (planId == null) return;
    navigate(`/orchestration/plans/new?clone=${planId}`);
  };

  // 远端版本与本地草稿基准不同且用户尚未「继续编辑」该版本 → 展示提示条。
  const remoteSnapshot = useMemo(
    () => (plan && !isNew ? planDraftSnapshot(plan) : null),
    [plan, isNew],
  );
  const remoteChange =
    remoteSnapshot != null && remoteSnapshot !== origSnapshot && remoteSnapshot !== dismissedRemote;

  const reloadFromRemote = () => {
    if (!plan || isNew) return;
    invalidateInFlightPrestepSync();
    applyPlanToForm(plan);
    setDismissedRemote(null);
  };

  const dismissRemoteChange = () => {
    if (remoteSnapshot != null) setDismissedRemote(remoteSnapshot);
  };

  const draftStepCounts = useMemo(() => {
    const lc = lifecycle.lifecycle;
    return {
      init: lc.init?.length ?? 0,
      patrol: lc.patrol?.steps?.length ?? 0,
      teardown: lc.teardown?.length ?? 0,
    };
  }, [lifecycle]);

  // ADR-0072（W2-U3）：当前选中专项元数据、非阻断软契约警告与无状态草稿前置补齐。
  const selectedSpecialty = useMemo<Specialty | undefined>(
    () => (specialties ?? []).find((s) => s.key === specialtyKey),
    [specialties, specialtyKey],
  );

  const currentStepsSnapshot = useMemo(
    () => lifecycleStepsOnlySnapshot(lifecycle),
    [lifecycle],
  );

  useEffect(() => {
    const prev = prestepDraftSnapshotRef.current;
    if (
      prev.planId !== planId ||
      prev.isNew !== isNew ||
      prev.specialtyKey !== specialtyKey ||
      prev.stepsSnapshot !== currentStepsSnapshot ||
      prev.lifecycle !== lifecycle
    ) {
      prestepMutationEpochRef.current += 1;
      prestepDraftSnapshotRef.current = {
        planId,
        isNew,
        specialtyKey,
        stepsSnapshot: currentStepsSnapshot,
        lifecycle,
        unmounted: false,
      };
    }
  }, [planId, isNew, specialtyKey, currentStepsSnapshot, lifecycle]);

  useEffect(() => {
    prestepDraftSnapshotRef.current.unmounted = false;
    return () => {
      prestepDraftSnapshotRef.current.unmounted = true;
      prestepMutationEpochRef.current += 1;
      prestepSyncReqSeqRef.current += 1;
    };
  }, []);

  const contractWarnings = useMemo<PlanContractWarning[]>(() => {
    if (
      lastPrestepSync &&
      lastPrestepSync.specialtyKey === specialtyKey &&
      lastPrestepSync.stepsSnapshot === currentStepsSnapshot
    ) {
      return lastPrestepSync.contractWarnings;
    }
    if (
      !isNew &&
      !isDirty &&
      plan &&
      (plan.specialty_key || '') === specialtyKey &&
      plan.contract_warnings != null
    ) {
      return plan.contract_warnings;
    }
    return evaluateDraftContractWarnings(selectedSpecialty, lifecycle);
  }, [lastPrestepSync, specialtyKey, currentStepsSnapshot, isNew, isDirty, plan, selectedSpecialty, lifecycle]);

  const lastPrestepSyncChanges = useMemo<DraftPrestepChange[] | null>(() => {
    if (
      !lastPrestepSync ||
      lastPrestepSync.specialtyKey !== specialtyKey ||
      lastPrestepSync.changes.length === 0
    ) {
      return null;
    }
    return lastPrestepSync.changes;
  }, [lastPrestepSync, specialtyKey]);

  const dismissPrestepSyncSummary = () => setLastPrestepSync(null);

  const nextPlanName = useMemo(() => {
    if (nextPlanId == null) return null;
    const target = (allPlans || []).find((p) => p.id === nextPlanId);
    return target?.name ?? `Plan #${nextPlanId}`;
  }, [nextPlanId, allPlans]);

  const selectedRef = useMemo(
    () => findStepInLifecycle(lifecycle, selectedStepKey),
    [lifecycle, selectedStepKey],
  );

  const selectedStep: PipelineStep | null = useMemo(() => {
    if (!selectedStepKey || selectedRef.phase == null) return null;
    const lc = lifecycle.lifecycle;
    const arr =
      selectedRef.phase === 'patrol'
        ? lc.patrol?.steps
        : (lc as { init?: PipelineStep[]; teardown?: PipelineStep[] })[selectedRef.phase];
    return arr?.[selectedRef.index] ?? null;
  }, [lifecycle, selectedRef, selectedStepKey]);

  useBeforeUnload(
    useCallback(
      (event) => {
        if (!isDirty) return;
        event.preventDefault();
        event.returnValue = '';
      },
      [isDirty],
    ),
  );

  const handleStepUpdate = (next: PipelineStep) => {
    if (!selectedStep || selectedRef.phase == null) return;
    const phase = selectedRef.phase;
    const lc = { ...lifecycle.lifecycle };
    if (phase === 'patrol') {
      const steps = [...(lc.patrol?.steps ?? [])];
      steps[selectedRef.index] = next;
      lc.patrol = {
        interval_seconds: patrolIntervalSeconds ?? lc.patrol?.interval_seconds ?? 60,
        steps,
      };
    } else {
      const phaseKey = phase as 'init' | 'teardown';
      const steps = [...(lc[phaseKey] ?? [])];
      steps[selectedRef.index] = next;
      lc[phaseKey] = steps;
    }
    setLifecycle({ lifecycle: lc });
    if (next.step_id !== selectedStep.step_id) setSelectedStepKey(next.step_id);
  };

  const handlePatrolIntervalChange = (seconds: number | null) => {
    setPatrolIntervalSeconds(seconds);
    const lc = { ...lifecycle.lifecycle };
    if (lc.patrol) {
      lc.patrol = {
        ...lc.patrol,
        // 结构占位：真正 PUT 用 patrolIntervalSeconds；null 时不把回落默认写成显式值
        interval_seconds: seconds ?? lc.patrol.interval_seconds,
      };
      setLifecycle({ lifecycle: lc });
    }
  };

  const handleTimeoutChange = (seconds: number | null) => {
    setTimeoutSeconds(seconds);
    setLifecycle({
      lifecycle: {
        ...lifecycle.lifecycle,
        timeout_seconds: seconds ?? undefined,
      },
    });
  };

  const handlePlanSettingsChange = (next: {
    patrolIntervalSeconds: number | null;
    timeoutSeconds: number | null;
    barrierTimeoutSeconds: number | null;
    barrierMaxWaitSeconds: number | null;
    autoArchiveIntervalSeconds: number | null;
    watcherPolicy: Record<string, unknown> | null;
  }) => {
    setPatrolIntervalSeconds(next.patrolIntervalSeconds);
    setTimeoutSeconds(next.timeoutSeconds);
    setBarrierTimeoutSeconds(next.barrierTimeoutSeconds);
    setBarrierMaxWaitSeconds(next.barrierMaxWaitSeconds);
    setAutoArchiveIntervalSeconds(next.autoArchiveIntervalSeconds);
    setWatcherPolicy(next.watcherPolicy);
    setLifecycle({
      lifecycle: {
        ...lifecycle.lifecycle,
        timeout_seconds: next.timeoutSeconds ?? undefined,
        ...(lifecycle.lifecycle.patrol
          ? {
              patrol: {
                ...lifecycle.lifecycle.patrol,
                interval_seconds:
                  next.patrolIntervalSeconds ?? lifecycle.lifecycle.patrol.interval_seconds,
              },
            }
          : {}),
      },
    });
  };

  const projectionRequest = useMemo<DraftParameterProjectionRequest>(() => ({
    patrol_interval_seconds: patrolIntervalSeconds,
    timeout_seconds: timeoutSeconds,
    barrier_timeout_seconds: barrierTimeoutSeconds,
    barrier_max_wait_seconds: barrierMaxWaitSeconds,
    auto_archive_interval_seconds: autoArchiveIntervalSeconds,
    watcher_policy: watcherPolicy ? { ...watcherPolicy } : undefined,
    project_key: projectKey.trim() || null,
    steps: buildStepsForApi(lifecycle),
  }), [
    lifecycle,
    projectKey,
    patrolIntervalSeconds,
    timeoutSeconds,
    barrierTimeoutSeconds,
    barrierMaxWaitSeconds,
    autoArchiveIntervalSeconds,
    watcherPolicy,
  ]);
  const projectionIsDraft = isNew || isDirty;
  // Identity is internal only: never put raw parameters in a query key or DOM.
  const projectionIdentity = useMemo(() => ({ projectionRequest, projectionIsDraft, planId, baseUpdatedAt }), [projectionRequest, projectionIsDraft, planId, baseUpdatedAt]);
  const [projectionResult, setProjectionResult] = useState<{
    identity: object; planId: number | null; data?: ParameterProjection; unavailable: boolean;
  } | null>(null);
  const hasFetchedDraftRef = useRef(false);
  useEffect(() => {
    let current = true;
    if (!isNew && (planLoading || !basePlan)) return;
    const runFetch = () => {
      const request = projectionIsDraft
        ? api.plans.draftParameterProjection(projectionRequest)
        : api.plans.parameterProjection(planId!);
      void request.then(
        data => { if (current) setProjectionResult({ identity: projectionIdentity, planId, data, unavailable: false }); },
        () => { if (current) setProjectionResult({ identity: projectionIdentity, planId, unavailable: true }); },
      );
    };
    if (!projectionIsDraft || !hasFetchedDraftRef.current) {
      if (projectionIsDraft) hasFetchedDraftRef.current = true;
      runFetch();
      return () => { current = false; };
    }
    // 后续草稿态编辑 200ms 防抖：编辑步骤/设置期间避免每次击键触发一次服务端草稿投影请求
    const timer = window.setTimeout(runFetch, 200);
    return () => {
      current = false;
      window.clearTimeout(timer);
    };
  }, [projectionIdentity, projectionIsDraft, projectionRequest, planId, isNew, planLoading, basePlan]);
  const projection = projectionResult?.identity === projectionIdentity ? projectionResult.data : undefined;
  const projectionUnavailable = projectionResult?.identity === projectionIdentity && projectionResult.unavailable;

  const handleSyncStandardPresteps = async () => {
    if (syncingPresteps) return;
    if (!specialtyKey) {
      toast.error('请先选择专项');
      return;
    }
    const reqSeq = prestepSyncReqSeqRef.current + 1;
    prestepSyncReqSeqRef.current = reqSeq;
    const baseEpoch = prestepMutationEpochRef.current;
    const basePlanId = planId;
    const baseIsNew = isNew;
    const baseSpecialtyKey = specialtyKey;
    const baseLifecycle = lifecycle;
    const baseStepsSnapshot = currentStepsSnapshot;

    const isStaleSync = () => {
      const latest = prestepDraftSnapshotRef.current;
      return (
        latest.unmounted ||
        prestepSyncReqSeqRef.current !== reqSeq ||
        prestepMutationEpochRef.current !== baseEpoch ||
        latest.planId !== basePlanId ||
        latest.isNew !== baseIsNew ||
        latest.specialtyKey !== baseSpecialtyKey ||
        latest.stepsSnapshot !== baseStepsSnapshot ||
        latest.lifecycle !== baseLifecycle
      );
    };

    setSyncingPresteps(true);
    try {
      const res = await api.plans.syncStandardPrestepsDraft({
        specialty_key: baseSpecialtyKey,
        steps: buildStepsForApi(baseLifecycle),
      });
      if (isStaleSync()) {
        if (!prestepDraftSnapshotRef.current.unmounted) {
          toast.info('草稿或专项已变更，已忽略过期的标准前置补齐结果');
        }
        return;
      }
      const nextLifecycle = res.changed
        ? rebuildLifecycleFromStepInputs(res.steps, baseLifecycle)
        : baseLifecycle;
      if (res.changed) {
        setLifecycleRaw((prev) => (prev === baseLifecycle ? nextLifecycle : prev));
      }
      setLastPrestepSync({
        specialtyKey: baseSpecialtyKey,
        stepsSnapshot: lifecycleStepsOnlySnapshot(nextLifecycle),
        changes: res.changes,
        contractWarnings: res.contract_warnings,
      });
      if (!res.applied) {
        toast.info('当前专项无需补齐标准公共前置步骤');
      } else if (!res.changed) {
        toast.info('标准前置步骤已符合当前专项契约，无需调整');
      } else {
        toast.success(`已在草稿中同步 ${res.changes.length} 项标准前置变更，请核对后保存`);
      }
    } catch (err: unknown) {
      if (isStaleSync()) return;
      const msg = err instanceof Error && err.message ? err.message : '请稍后重试';
      toast.error(`补齐标准前置失败：${msg}`);
    } finally {
      if (!prestepDraftSnapshotRef.current.unmounted && prestepSyncReqSeqRef.current === reqSeq) {
        setSyncingPresteps(false);
      }
    }
  };

  const handleSave = async (): Promise<Plan | null> => {
    if (!name.trim()) {
      toast.error('请输入 Plan 名称');
      return null;
    }
    // ADR-0029 P1-B：项目 + 专项双必填（后端 schema 也强制；GENERIC = 显式「不限」）
    if (!specialtyKey) {
      toast.error('请选择专项');
      return null;
    }

    const settingsError = validatePlanSettingsDraft({
      patrolIntervalSeconds,
      timeoutSeconds,
      barrierTimeoutSeconds,
      barrierMaxWaitSeconds,
      autoArchiveIntervalSeconds,
      watcherPolicy,
      lifecycle,
    });
    if (settingsError) {
      toast.error(settingsError);
      return null;
    }

    for (const step of buildStepsForApi(lifecycle)) {
      const pipelineStep: PipelineStep = {
        step_id: step.step_key,
        action: `script:${step.script_name}`,
        version: step.script_version,
        params: step.params ?? undefined,
        timeout_seconds: step.timeout_seconds ?? undefined,
        stall_seconds: step.stall_seconds ?? undefined,
        retry: step.retry,
        enabled: step.enabled,
      };
      const stepError = validateStepRuntimeDraft(
        pipelineStep,
        scriptCapabilitiesForStep(pipelineStep, scripts),
      );
      if (stepError) {
        toast.error(`${step.step_key}: ${stepError}`);
        return null;
      }
    }

    setSaving(true);
    try {
      const payload: PlanUpdate = {
        name: name.trim(),
        next_plan_id: nextPlanId,
        // 乐观锁令牌:后端据此拒绝"基于旧版本的保存"(409),防跨端互相覆盖。
        // #967：用草稿基准版本而非最新 plan.updated_at——远端变更被挂起后继续
        // 编辑时仍以旧基准提交，锁必须照常生效。
        expected_updated_at: baseUpdatedAt,
      };

      const sameNumber = (a: number | null | undefined, b: number | null | undefined) =>
        (a ?? null) === (b ?? null);

      if (isNew) {
        payload.patrol_interval_seconds = patrolIntervalSeconds;
        payload.timeout_seconds = timeoutSeconds;
        payload.barrier_timeout_seconds = barrierTimeoutSeconds;
        payload.barrier_max_wait_seconds = barrierMaxWaitSeconds;
        payload.auto_archive_interval_seconds = autoArchiveIntervalSeconds;
        if (watcherPolicy != null) payload.watcher_policy = watcherPolicy;
        payload.steps = buildStepsForApi(lifecycle);
      } else {
        const base = basePlan;
        if (!sameNumber(patrolIntervalSeconds, base?.patrol_interval_seconds)) {
          payload.patrol_interval_seconds = patrolIntervalSeconds;
        }
        if (!sameNumber(timeoutSeconds, base?.timeout_seconds)) {
          payload.timeout_seconds = timeoutSeconds;
        }
        if (!sameNumber(barrierTimeoutSeconds, base?.barrier_timeout_seconds)) {
          payload.barrier_timeout_seconds = barrierTimeoutSeconds;
        }
        if (!sameNumber(barrierMaxWaitSeconds, base?.barrier_max_wait_seconds)) {
          payload.barrier_max_wait_seconds = barrierMaxWaitSeconds;
        }
        if (!sameNumber(autoArchiveIntervalSeconds, base?.auto_archive_interval_seconds)) {
          payload.auto_archive_interval_seconds = autoArchiveIntervalSeconds;
        }
        const baseWatcher = cloneWatcherPolicy(base?.watcher_policy);
        if (JSON.stringify(watcherPolicy) !== JSON.stringify(baseWatcher)) {
          // 清空发 {}；未改省略；改动则发送完整对象（含未知子键保留）
          payload.watcher_policy = watcherPolicy ?? {};
        }
        // 只改 Plan 设置时省略 steps，避免不必要的全量 DELETE+INSERT
        if (lifecycleStepsOnlySnapshot(lifecycle) !== origStepsSnapshot) {
          payload.steps = buildStepsForApi(lifecycle);
        }
      }

      // #1198：描述区分「未修改」（省略——不写、也不 trim 掉原值空白）与「明确清空」
      // （提交空串：后端 `if payload.description is not None` 只跳过 None，空串才会落库）。
      const trimmedDescription = description.trim();
      // #405：归属字段只在变更时进 payload——后端 update 语义按 fields_set，
      // 恒发会让每次无关保存都在审计里记归属变更。新建则恒带。
      if (isNew) {
        // 新建：空描述仍省略（后端默认 NULL），语义不变
        payload.description = trimmedDescription || undefined;
        // v2.5 D11：归属可选——空 = 显式「不限」（NULL），提交 null
        (payload as PlanCreate).project_key = projectKey || null;
        (payload as PlanCreate).specialty_key = specialtyKey;
        (payload as PlanCreate).suite_name = suiteName || undefined;
      } else {
        // 未改动（逐字符比对原始输入，含首尾空白）→ 省略，避免把库中原值 trim 后回写
        if (description !== (plan?.description ?? '')) {
          payload.description = trimmedDescription;
        }
        if (projectKey !== origProjectKey) {
          payload.project_key = projectKey || null;
        }
        if (specialtyKey !== origSpecialtyKey) {
          payload.specialty_key = specialtyKey;
        }
        if (suiteName !== origSuiteName) {
          payload.suite_name = suiteName || null;
        }
      }
      let saved: Plan;
      if (isNew) {
        saved = await api.plans.create(payload as PlanCreate);
        toast.success('Plan 已创建');
      } else {
        saved = await api.plans.update(planId!, payload);
        toast.success('已保存');
      }
      queryClient.invalidateQueries({ queryKey: planKeys.allLists() });
      queryClient.setQueryData(planKeys.detail(saved.id), saved);
      // 回读以服务端保存结果为基准，避免把草稿中的安全投影写回事实
      invalidateInFlightPrestepSync();
      applyPlanToForm(saved);
      setDismissedRemote(null);
      if (isNew) {
        navigate(`/orchestration/plans/${saved.id}`, { replace: true });
      }
      return saved;
    } catch (err: unknown) {
      const ax = err as { response?: { data?: { detail?: unknown } }; message?: string };
      const detail = err instanceof ApiError
        ? err.details
        : ax.response?.data?.detail;
      // 422/409：保留草稿并展示错误（#3653 §3.5）
      if (err instanceof ApiError && err.status === 409) {
        toast.error(
          typeof detail === 'object' && detail && 'message' in detail
            ? String((detail as { message: string }).message)
            : '保存冲突：远端已更新，本地草稿已保留',
        );
        return null;
      }
      if (Array.isArray(detail)) {
        toast.error(
          detail.map((d: { loc?: unknown[]; msg?: string }) => `${(d.loc || []).join('.')} ${d.msg}`).join('; '),
        );
      } else if (typeof detail === 'string') {
        toast.error(detail);
      } else if (detail && typeof detail === 'object' && 'message' in detail) {
        toast.error(String((detail as { message: string }).message));
      } else if (detail && typeof detail === 'object' && 'errors' in detail) {
        toast.error(`校验失败: ${(detail as { errors: string[] }).errors.join('; ')}`);
      } else {
        toast.error(ax.message || '保存失败');
      }
      return null;
    } finally {
      setSaving(false);
    }
  };

  const createChainTailPlan = async (proposedName: string) => {
    try {
      // 链尾追加改走后端原子接口(#281 P1):单事务内锁定链尾、校验版本、
      // 创建新 Plan、更新 next_plan_id,冲突整体回滚——不再产生孤立 Plan。
      // 链尾在最近 200 条内时携带其版本令牌;链尾不可见/超出窗口时省略,
      // 服务端仍以行锁保证原子追加(旧实现此时会静默跳过连接)。
      // #3147：形状改为 {items,…}；**窗口语义刻意不变**——这里只看最近 200 条，
      // 链尾超出窗口时省略版本令牌（服务端行锁仍保证原子追加，见上行注释）。
      const plansList = (await api.plans.list(0, 200)).items;
      const byId = new Map(plansList.map((p) => [p.id, p]));
      let cursor: Plan | undefined = byId.get(planId!);
      const seen = new Set<number>();
      while (cursor && cursor.next_plan_id != null && !seen.has(cursor.id)) {
        seen.add(cursor.id);
        const nextNode = byId.get(cursor.next_plan_id);
        if (!nextNode) break;
        cursor = nextNode;
      }
      const reachedTail = cursor != null && cursor.next_plan_id == null;

      const tail = await api.plans.appendChainTail(planId!, {
        name: proposedName.trim(),
        description: '',
        steps: [
          {
            step_key: 'step_init_1',
            script_name: 'check_device',
            script_version: '1.0.0',
            stage: 'init',
            sort_order: 0,
            timeout_seconds: 30,
            retry: 0,
            enabled: true,
          },
        ],
        expected_updated_at: reachedTail && cursor ? cursor.updated_at : null,
      });

      queryClient.invalidateQueries({ queryKey: planKeys.allLists() });
      toast.success('已追加新 Plan');
      navigate(`/orchestration/plans/${tail.id}`);
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : '追加失败';
      toast.error(msg);
    }
  };

  const handleAppendChainPlan = () => {
    if (planId == null) {
      toast.info('保存当前 Plan 后再追加链尾');
      return;
    }
    if (isDirty) {
      setChainAppendDialog('confirm-save');
      return;
    }
    setChainAppendName(`${name || 'Plan'} - 后续`);
    setChainAppendDialog('name');
  };

  const onChainAppendSaveConfirm = async () => {
    const saved = await handleSave();
    if (!saved) return;
    setChainAppendName(`${name || 'Plan'} - 后续`);
    setChainAppendDialog('name');
  };

  const onChainAppendNameConfirm = async () => {
    const trimmed = chainAppendName.trim();
    if (!trimmed) return;
    setChainAppendDialog(null);
    await createChainTailPlan(trimmed);
  };

  const handleSelectChainPlan = (targetId: number) => {
    if (targetId === planId) return;
    if (isDirty) {
      setConfirmLeave({ type: 'switch', targetPlanId: targetId });
      return;
    }
    navigate(`/orchestration/plans/${targetId}`);
  };

  const handleExecute = async () => {
    if (planId == null) {
      const saved = await handleSave();
      if (!saved) return;
      navigate(`/execution/plan-execute?plan=${saved.id}`);
      return;
    }
    if (isDirty) {
      setConfirmLeave({ type: 'execute' });
      return;
    }
    navigate(`/execution/plan-execute?plan=${planId}`);
  };

  const confirmAndProceed = async () => {
    const target = confirmLeave;
    setConfirmLeave(null);
    if (!target) return;
    const saved = await handleSave();
    if (!saved) return;
    if (target.type === 'switch' && target.targetPlanId != null) {
      navigate(`/orchestration/plans/${target.targetPlanId}`);
    } else if (target.type === 'execute') {
      navigate(`/execution/plan-execute?plan=${saved.id}`);
    }
  };

  return {
    isNew,
    projection,
    editableProjection: projectionResult?.planId === planId ? projectionResult.data : undefined,
    projectionUnavailable,
    projectionIsDraft,
    planId,
    planLoading: planLoading || (isNew && (templateSeedLoading || cloneSeedLoading)),
    planIsError,
    planError,
    refetchPlan,
    templates,
    templatesLoading,
    templatesIsError,
    templatesError,
    refetchTemplates,
    templatePickerOpen,
    setTemplatePickerOpen,
    pendingTemplate,
    setPendingTemplate,
    handleSelectTemplate,
    confirmApplyPendingTemplate,
    handleCloneCurrent,
    dependenciesError: allPlansError ?? scriptsError,
    dependenciesIsError: allPlansIsError || scriptsIsError,
    refetchDependencies: () => {
      void refetchAllPlans();
      void refetchScripts();
    },
    name,
    setName,
    description,
    setDescription,
    projectKey,
    setProjectKey,
    specialtyKey,
    setSpecialtyKey,
    suiteName,
    setSuiteName,
    projects,
    specialties,
    suites,
    lifecycle,
    setLifecycle,
    patrolIntervalSeconds,
    timeoutSeconds,
    barrierTimeoutSeconds,
    barrierMaxWaitSeconds,
    autoArchiveIntervalSeconds,
    watcherPolicy,
    handlePlanSettingsChange,
    selectedStepKey,
    setSelectedStepKey,
    saving,
    showJson,
    setShowJson,
    confirmLeave,
    setConfirmLeave,
    chainAppendDialog,
    setChainAppendDialog,
    chainAppendName,
    setChainAppendName,
    isDirty,
    remoteChange,
    reloadFromRemote,
    dismissRemoteChange,
    draftStepCounts,
    selectedSpecialty,
    contractWarnings,
    syncingPresteps,
    lastPrestepSyncChanges,
    dismissPrestepSyncSummary,
    handleSyncStandardPresteps,
    nextPlanName,
    selectedRef,
    selectedStep,
    allPlans,
    scripts,
    handleStepUpdate,
    handlePatrolIntervalChange,
    handleTimeoutChange,
    handleSave,
    handleAppendChainPlan,
    onChainAppendSaveConfirm,
    onChainAppendNameConfirm,
    handleSelectChainPlan,
    handleExecute,
    confirmAndProceed,
  };
}
