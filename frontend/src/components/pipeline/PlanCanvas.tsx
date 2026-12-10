import { useId, useState } from 'react';
import type {
  DraftPrestepChange,
  ParameterProjection,
  PipelineDef,
  PipelinePhase,
  PipelineStep,
  PlanContractWarning,
  ProjectSummary,
  ScriptEntry,
  Specialty,
  TestSuiteSummary,
} from '@/utils/api/types';
import {
  AlertTriangle,
  ArrowDown,
  ArrowUp,
  ChevronDown,
  ChevronRight,
  Copy,
  Layers,
  Loader2,
  Sparkles,
  Trash2,
  X,
} from 'lucide-react';
import {
  ALERT_BANNER,
  ALERT_BOX,
  PIPELINE_EDITOR,
  PIPELINE_PHASE_HEAD,
  STATUS_CHIP,
  TEXT,
} from '@/design-system/tokens';
import { Button } from '@/components/ui/button';
import { cn } from '@/lib/utils';
import { formatStepTimeout, stepTimeoutHint } from './stepTiming';
import {
  PlanSettingsEditor,
  type PlanSettingsValues,
} from '@/components/parameters/PlanSettingsEditor';
import {
  hasEnabledMtbfSteps,
  parsePlanPositiveIntInput,
  standardPrestepScriptNames,
} from '@/pages/orchestration/planEditUtils';

const CHANGE_ACTION_LABELS: Record<DraftPrestepChange['action'], string> = {
  added: '新增',
  upgraded: '升级',
  reordered: '重排',
  enabled: '启用',
};

function stepScriptName(step: PipelineStep): string {
  const action = step.action ?? '';
  return action.startsWith('script:') ? action.slice(7).trim() : action.trim();
}

const PHASE_LABELS: Record<PipelinePhase, string> = {
  init: 'Init',
  patrol: 'Patrol',
  teardown: 'Teardown',
};

interface PlanCanvasProps {
  settingsMetadata?: ParameterProjection;
  projection?: ParameterProjection;
  projectionUnavailable?: boolean;
  projectionIsDraft?: boolean;
  planName: string;
  onPlanNameChange: (next: string) => void;
  description: string;
  onDescriptionChange: (next: string) => void;
  patrolIntervalSeconds: number | null;
  onPatrolIntervalChange: (next: number | null) => void;
  timeoutSeconds: number | null;
  onTimeoutChange: (next: number | null) => void;
  planSettings?: PlanSettingsValues;
  onPlanSettingsChange?: (next: PlanSettingsValues) => void;
  nextPlanName: string | null;
  isCurrentEditing: boolean;
  lifecycle: PipelineDef;
  onLifecycleChange: (next: PipelineDef) => void;
  selectedStepKey: string | null;
  onSelectStep: (key: string | null) => void;
  scripts: ScriptEntry[];
  /** ADR-0029（#405）：归属项目/专项选择 */
  projectKey?: string;
  onProjectKeyChange?: (next: string) => void;
  specialtyKey?: string;
  onSpecialtyKeyChange?: (next: string) => void;
  projects?: ProjectSummary[];
  specialties?: Specialty[];
  /** ADR-0030 v1.4（#430）：套件绑定（空 = P0 文件真源） */
  suiteName?: string;
  onSuiteNameChange?: (next: string) => void;
  suites?: TestSuiteSummary[];
  /** ADR-0072（W2-U3）：非阻断软契约警告与无状态草稿前置补齐 */
  contractWarnings?: PlanContractWarning[];
  syncingPresteps?: boolean;
  onSyncStandardPresteps?: () => void;
  lastPrestepSyncChanges?: DraftPrestepChange[] | null;
  onDismissPrestepSync?: () => void;
  readOnly?: boolean;
}

function createEmptyStep(scripts: ScriptEntry[], phase: PipelinePhase, index: number): PipelineStep {
  const firstScript = scripts.find(s => s.is_active);
  return {
    step_id: `${phase}_${index + 1}_${Math.random().toString(36).slice(2, 6)}`,
    action: firstScript ? `script:${firstScript.name}` : 'script:',
    version: firstScript?.version ?? '',
    params: {},
    timeout_seconds: 30,
    retry: 0,
    enabled: true,
  };
}

function getPhaseSteps(lifecycle: PipelineDef, phase: PipelinePhase): PipelineStep[] {
  const lc = lifecycle.lifecycle;
  if (phase === 'patrol') return lc.patrol?.steps ?? [];
  return lc[phase] ?? [];
}

function setPhaseSteps(lifecycle: PipelineDef, phase: PipelinePhase, steps: PipelineStep[]): PipelineDef {
  const lc = { ...lifecycle.lifecycle };
  if (phase === 'patrol') {
    if (steps.length === 0) {
      delete (lc as { patrol?: unknown }).patrol;
    } else {
      lc.patrol = {
        interval_seconds: lc.patrol?.interval_seconds ?? 60,
        steps,
      };
    }
  } else {
    if (phase === 'init') lc.init = steps;
    else lc.teardown = steps;
  }
  return { lifecycle: lc };
}

export default function PlanCanvas({
  settingsMetadata,
  projection,
  projectionUnavailable,
  projectionIsDraft,
  planName,
  onPlanNameChange,
  description,
  onDescriptionChange,
  patrolIntervalSeconds,
  onPatrolIntervalChange,
  timeoutSeconds,
  onTimeoutChange,
  planSettings,
  onPlanSettingsChange,
  nextPlanName,
  isCurrentEditing,
  lifecycle,
  onLifecycleChange,
  selectedStepKey,
  onSelectStep,
  scripts,
  projectKey,
  onProjectKeyChange,
  specialtyKey,
  onSpecialtyKeyChange,
  projects,
  specialties,
  suiteName,
  onSuiteNameChange,
  suites,
  contractWarnings,
  syncingPresteps = false,
  onSyncStandardPresteps,
  lastPrestepSyncChanges,
  onDismissPrestepSync,
  readOnly,
}: PlanCanvasProps) {
  const totalSteps =
    (lifecycle.lifecycle.init?.length ?? 0) +
    (lifecycle.lifecycle.patrol?.steps?.length ?? 0) +
    (lifecycle.lifecycle.teardown?.length ?? 0);

  const selectedSpecialty = (specialties ?? []).find((s) => s.key === specialtyKey);
  const standardPrestepNames = standardPrestepScriptNames(selectedSpecialty);
  const hasStandardPrestepContract = Boolean(
    selectedSpecialty?.contract?.requires_standard_presteps && standardPrestepNames.size > 0,
  );
  const warnings = contractWarnings ?? [];
  const syncChanges = lastPrestepSyncChanges ?? [];

  const handleAddStep = (phase: PipelinePhase) => {
    if (readOnly) return;
    const current = getPhaseSteps(lifecycle, phase);
    const newStep = createEmptyStep(scripts, phase, current.length);
    const next = setPhaseSteps(lifecycle, phase, [...current, newStep]);
    onLifecycleChange(next);
    onSelectStep(newStep.step_id);
  };

  const handleMoveStep = (phase: PipelinePhase, index: number, delta: -1 | 1) => {
    if (readOnly) return;
    const steps = [...getPhaseSteps(lifecycle, phase)];
    const target = index + delta;
    if (target < 0 || target >= steps.length) return;
    const tmp = steps[index];
    steps[index] = steps[target];
    steps[target] = tmp;
    onLifecycleChange(setPhaseSteps(lifecycle, phase, steps));
  };

  const handleDuplicateStep = (phase: PipelinePhase, index: number) => {
    if (readOnly) return;
    const steps = [...getPhaseSteps(lifecycle, phase)];
    const base = steps[index];
    if (!base) return;
    const baseId = base.step_id || `${phase}_${index}`;
    // 扫描全部 phase 的既有 step_id，副本号递增直到未占用（remount 不撞旧 ID）。
    const existingIds = new Set(
      (['init', 'patrol', 'teardown'] as PipelinePhase[]).flatMap((p) =>
        getPhaseSteps(lifecycle, p)
          .map((s) => s.step_id)
          .filter((id): id is string => Boolean(id)),
      ),
    );
    let copySeq = 1;
    while (existingIds.has(`${baseId}_copy_${copySeq}`)) copySeq += 1;
    const copy: PipelineStep = {
      ...base,
      step_id: `${baseId}_copy_${copySeq}`,
    };
    steps.splice(index + 1, 0, copy);
    onLifecycleChange(setPhaseSteps(lifecycle, phase, steps));
    onSelectStep(copy.step_id);
  };

  const handleRemoveStep = (phase: PipelinePhase, index: number) => {
    if (readOnly) return;
    const steps = [...getPhaseSteps(lifecycle, phase)];
    const removed = steps[index];
    steps.splice(index, 1);
    onLifecycleChange(setPhaseSteps(lifecycle, phase, steps));
    if (selectedStepKey && removed?.step_id === selectedStepKey) {
      onSelectStep(null);
    }
  };

  return (
    <section className={cn('flex-1 min-h-0 min-w-0 overflow-y-auto custom-scrollbar', PIPELINE_EDITOR.canvasBg)}>
      <div className="p-3.5 grid gap-3">
        <PlanHeader
          projection={projection ?? settingsMetadata}
          planName={planName}
          onPlanNameChange={onPlanNameChange}
          description={description}
          onDescriptionChange={onDescriptionChange}
          patrolIntervalSeconds={patrolIntervalSeconds}
          onPatrolIntervalChange={onPatrolIntervalChange}
          timeoutSeconds={timeoutSeconds}
          onTimeoutChange={onTimeoutChange}
          totalSteps={totalSteps}
          nextPlanName={nextPlanName}
          isCurrentEditing={isCurrentEditing}
          projectKey={projectKey}
          onProjectKeyChange={onProjectKeyChange}
          specialtyKey={specialtyKey}
          onSpecialtyKeyChange={onSpecialtyKeyChange}
          projects={projects}
          specialties={specialties}
          suiteName={suiteName}
          onSuiteNameChange={onSuiteNameChange}
          suites={suites}
          mtbfSuiteRequired={hasEnabledMtbfSteps(lifecycle) && !suiteName}
          readOnly={readOnly}
        />

        {planSettings && onPlanSettingsChange ? (
          <PlanSettingsEditor
            values={planSettings}
            onChange={onPlanSettingsChange}
            projection={projection ?? settingsMetadata}
            unavailable={projectionUnavailable}
            isDraft={projectionIsDraft}
            readOnly={readOnly}
            defaultCollapsed
            hideTimingInputs
          />
        ) : null}

        {warnings.length > 0 && (
          <div
            role="status"
            data-testid="plan-contract-warnings"
            className={cn('rounded-[10px] px-3.5 py-2.5 text-xs', ALERT_BOX.warning)}
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2 font-semibold">
                <AlertTriangle className="h-4 w-4 shrink-0" />
                <span>
                  专项标准前置提示（{warnings.length} 项 · 软提示，不阻断保存）
                </span>
              </div>
              {!readOnly && onSyncStandardPresteps && hasStandardPrestepContract && (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  data-testid="sync-standard-presteps-btn"
                  disabled={syncingPresteps}
                  onClick={onSyncStandardPresteps}
                  className="h-7 bg-card text-foreground hover:bg-accent"
                >
                  {syncingPresteps ? (
                    <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
                  ) : (
                    <Sparkles className="mr-1.5 h-3.5 w-3.5 text-primary" />
                  )}
                  一键补齐标准前置（草稿）
                </Button>
              )}
            </div>
            <ul className="mt-1.5 list-disc space-y-0.5 pl-5 text-[11px] leading-relaxed">
              {warnings.map((w, idx) => (
                <li key={`${w.code}:${w.script_name}:${idx}`}>{w.message}</li>
              ))}
            </ul>
          </div>
        )}

        {syncChanges.length > 0 && (
          <div
            role="status"
            data-testid="prestep-sync-changes-banner"
            className={cn('rounded-[10px] px-3.5 py-2.5 text-xs', ALERT_BOX.info)}
          >
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-1.5 font-semibold">
                <Sparkles className="h-3.5 w-3.5 shrink-0" />
                <span>草稿前置已同步（{syncChanges.length} 项变更 · 未写库）</span>
              </div>
              {onDismissPrestepSync && (
                <button
                  type="button"
                  data-testid="dismiss-prestep-sync-btn"
                  aria-label="关闭同步摘要"
                  onClick={onDismissPrestepSync}
                  className="rounded p-0.5 opacity-80 transition hover:bg-muted/50 hover:opacity-100"
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              )}
            </div>
            <ul className="mt-1.5 space-y-0.5 text-[11px] leading-relaxed">
              {syncChanges.map((change, idx) => (
                <li key={`${change.action}:${change.step_key}:${idx}`} className="flex flex-wrap items-center gap-1.5">
                  <span className={cn('rounded px-1.5 py-px text-[10px] font-semibold', STATUS_CHIP.primary)}>
                    {CHANGE_ACTION_LABELS[change.action] ?? change.action}
                  </span>
                  <span className="font-mono font-medium">{change.script_name}</span>
                  {change.from_version && change.to_version && change.from_version !== change.to_version ? (
                    <span className="font-mono opacity-80">
                      v{change.from_version} → v{change.to_version}
                    </span>
                  ) : change.to_version ? (
                    <span className="font-mono opacity-80">v{change.to_version}</span>
                  ) : null}
                  <span className="opacity-90">— {change.reason}</span>
                </li>
              ))}
            </ul>
            <p className="mt-1.5 text-[11px] opacity-85">
              仅更新当前编辑器草稿（零数据库写入）；确认步骤与参数无误后，请点击顶栏「保存修改 / 创建」落库。
            </p>
          </div>
        )}

        {(['init', 'patrol', 'teardown'] as PipelinePhase[]).map(phase => {
          const steps = getPhaseSteps(lifecycle, phase);
          return (
            <PhaseSection
              key={phase}
              phase={phase}
              steps={steps}
              selectedStepKey={selectedStepKey}
              onSelectStep={onSelectStep}
              onAddStep={() => handleAddStep(phase)}
              onMoveStep={(idx, delta) => handleMoveStep(phase, idx, delta)}
              onDuplicateStep={idx => handleDuplicateStep(phase, idx)}
              onRemoveStep={idx => handleRemoveStep(phase, idx)}
              patrolIntervalSeconds={phase === 'patrol' ? patrolIntervalSeconds : null}
              standardPrestepNames={phase === 'init' ? standardPrestepNames : undefined}
              hasStandardPrestepContract={phase === 'init' && hasStandardPrestepContract}
              syncingPresteps={syncingPresteps}
              onSyncStandardPresteps={phase === 'init' ? onSyncStandardPresteps : undefined}
              readOnly={readOnly}
            />
          );
        })}
      </div>
    </section>
  );
}

interface PlanHeaderProps {
  projection?: ParameterProjection;
  planName: string;
  onPlanNameChange: (next: string) => void;
  description: string;
  onDescriptionChange: (next: string) => void;
  patrolIntervalSeconds: number | null;
  onPatrolIntervalChange: (next: number | null) => void;
  timeoutSeconds: number | null;
  onTimeoutChange: (next: number | null) => void;
  totalSteps: number;
  nextPlanName: string | null;
  isCurrentEditing: boolean;
  projectKey?: string;
  onProjectKeyChange?: (next: string) => void;
  specialtyKey?: string;
  onSpecialtyKeyChange?: (next: string) => void;
  projects?: ProjectSummary[];
  specialties?: Specialty[];
  suiteName?: string;
  onSuiteNameChange?: (next: string) => void;
  suites?: TestSuiteSummary[];
  mtbfSuiteRequired?: boolean;
  readOnly?: boolean;
}

function PlanHeader({
  projection,
  planName,
  onPlanNameChange,
  description,
  onDescriptionChange,
  patrolIntervalSeconds,
  onPatrolIntervalChange,
  timeoutSeconds,
  onTimeoutChange,
  totalSteps,
  nextPlanName,
  isCurrentEditing,
  projectKey,
  onProjectKeyChange,
  specialtyKey,
  onSpecialtyKeyChange,
  projects,
  specialties,
  suiteName,
  onSuiteNameChange,
  suites,
  mtbfSuiteRequired,
  readOnly,
}: PlanHeaderProps) {
  const metaInputCls = cn('h-6 px-2 text-xs', PIPELINE_EDITOR.inputInline);
  const patrolDurationSummaryId = useId();
  const duration = projection?.plan_settings.find(item => item.path.length === 1 && item.path[0] === 'timeout_seconds');
  const interval = projection?.plan_settings.find(item => item.path.length === 1 && item.path[0] === 'patrol_interval_seconds');
  const suiteOptions = suites ?? [];
  // 当前绑定若不在活跃列表（已归档），仍展示一项以免下拉空白。
  const suiteOptionsWithCurrent =
    suiteName && !suiteOptions.some((s) => s.name === suiteName)
      ? [{ name: suiteName, display_name: suiteName, id: -1 } as TestSuiteSummary, ...suiteOptions]
      : suiteOptions;

  return (
    <div className={cn('px-4 py-3.5 grid gap-2.5', PIPELINE_EDITOR.card)}>
      <div className="flex items-center justify-between gap-4">
        <input
          type="text"
          value={planName}
          onChange={e => onPlanNameChange(e.target.value)}
          placeholder="Plan 名称"
          readOnly={readOnly}
          className={cn(
            'flex-1 min-w-0 text-lg font-extrabold tracking-[-0.02em]',
            PIPELINE_EDITOR.inputTitle,
          )}
        />
        {isCurrentEditing && (
          <span className={cn('shrink-0 inline-flex items-center px-2 py-0.5 rounded-full text-[11px] font-bold', STATUS_CHIP.primary)}>
            当前编辑
          </span>
        )}
      </div>

      <input
        type="text"
        value={description}
        onChange={e => onDescriptionChange(e.target.value)}
        placeholder="Plan 描述（可选）"
        readOnly={readOnly}
        className={cn('text-[12px]', PIPELINE_EDITOR.inputTitle, TEXT.subtitle)}
      />

      {(onProjectKeyChange || onSpecialtyKeyChange || onSuiteNameChange) && (
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2 text-xs">
          {onProjectKeyChange && (
            <MetaItem label="归属项目">
              <select
                value={projectKey ?? ''}
                disabled={readOnly}
                onChange={e => onProjectKeyChange(e.target.value)}
                className={cn('w-36', metaInputCls, 'bg-transparent')}
                aria-label="归属项目"
                data-testid="plan-project-select"
                title="必填；影响后续派发，不影响已有历史 Run（快照语义）。运维型 Plan 选「通用（不限项目）」"
              >
                <option value="">不限（运维/验证）</option>
                {(projects ?? []).map(p => (
                  <option key={p.project_key} value={p.project_key}>
                    {p.display_name}（{p.project_key}）
                  </option>
                ))}
              </select>
            </MetaItem>
          )}

          {onSpecialtyKeyChange && (
            <MetaItem label="专项">
              <select
                value={specialtyKey ?? ''}
                disabled={readOnly}
                onChange={e => onSpecialtyKeyChange(e.target.value)}
                className={cn('w-28', metaInputCls, 'bg-transparent')}
                aria-label="专项"
                data-testid="plan-specialty-select"
                title="必填；mtbf / power-cycle / monkey / ops（运维型）"
              >
                <option value="">请选择</option>
                {(specialties ?? []).map(s => (
                  <option key={s.key} value={s.key}>{s.display_name}</option>
                ))}
              </select>
            </MetaItem>
          )}

          {onSuiteNameChange && (
            <MetaItem label="套件">
              <select
                value={suiteName ?? ''}
                disabled={readOnly}
                onChange={e => onSuiteNameChange(e.target.value)}
                className={cn('w-40', metaInputCls, 'bg-transparent')}
                aria-label="绑定套件"
                data-testid="plan-suite-select"
                title="未选 = P0 文件真源；选中后启用托管模式五步门禁"
              >
                <option value="">未绑定（文件真源）</option>
                {suiteOptionsWithCurrent.map(s => (
                  <option key={s.name} value={s.name}>
                    {s.display_name || s.name}
                    {s.export_stale ? ' · 导出过期' : ''}
                  </option>
                ))}
              </select>
            </MetaItem>
          )}
        </div>
      )}

      {mtbfSuiteRequired && (
        <div
          role="status"
          data-testid="mtbf-suite-required-notice"
          className={cn('flex items-center gap-2 rounded-md px-2.5 py-1.5 text-xs', ALERT_BANNER.warning)}
        >
          <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
          <span>当前步骤包含 MTBF 脚本，保存并干跑预览前请在上方绑定「套件」。</span>
        </div>
      )}

      <div className={cn('flex flex-wrap items-center gap-x-4 gap-y-2 text-xs', TEXT.subtitle)}>
        <MetaItem label={interval?.label ?? "patrol_interval_seconds"}>
          <input
            type="text"
            inputMode="numeric"
            data-testid="plan-header-patrol-interval"
            value={patrolIntervalSeconds ?? ''}
            placeholder="不开启"
            disabled={readOnly}
            aria-label={interval?.label ?? '巡检间隔'}
            onChange={e => {
              const raw = e.target.value;
              const parsed = parsePlanPositiveIntInput(raw);
              // 与 PlanSettingsEditor 一致：空→null；非法小数/0/负值拒绝截断，不提交。
              if (parsed === 'invalid') return;
              onPatrolIntervalChange(parsed);
            }}
            className={cn('w-24', metaInputCls)}
          />
          <span className="text-[11px]">秒</span>
        </MetaItem>


        <MetaItem label={duration?.label ?? "timeout_seconds"}>
          <input
            type="text"
            inputMode="numeric"
            data-testid="plan-header-timeout"
            value={timeoutSeconds ?? ''}
            placeholder="不限"
            disabled={readOnly}
            title={duration?.meaning}
            aria-label={duration?.label ?? "timeout_seconds"}
            aria-describedby={patrolDurationSummaryId}
            onChange={e => {
              const parsed = parsePlanPositiveIntInput(e.target.value);
              // 与 Editor 同解析：空→null（不限）；0/小数/负值拒绝，不得 parseInt 截断。
              if (parsed === 'invalid') return;
              onTimeoutChange(parsed);
            }}
            className={cn('w-24', metaInputCls)}
          />
          <span className="text-[11px]">秒</span>
        </MetaItem>

        <MetaItem label="总步骤">
          <span className={cn('text-[12px] font-semibold', TEXT.body)}>{totalSteps}</span>
        </MetaItem>
      </div>

      <p
        id={patrolDurationSummaryId}
        data-testid="plan-patrol-duration-summary"
        className={cn('text-[11px] leading-snug', TEXT.subtitle)}
      >
        {duration ? `${duration.meaning} ${duration.fallback_chain ?? ''}` : '正在读取设置说明'}
      </p>

      {nextPlanName && (
        <div className={cn('flex items-center gap-1.5 text-[11px] px-2.5 py-1.5 rounded-md', STATUS_CHIP.primary)}>
          完成 <strong className="font-semibold">{planName || '当前 Plan'}</strong> 后 → 自动执行{' '}
          <strong className="font-semibold">{nextPlanName}</strong>
        </div>
      )}
    </div>
  );
}

function MetaItem({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex items-center gap-1.5">
      <span className={cn('text-[11px] font-bold uppercase tracking-wide', TEXT.subtitle)}>{label}</span>
      {children}
    </div>
  );
}


interface PhaseSectionProps {
  phase: PipelinePhase;
  steps: PipelineStep[];
  selectedStepKey: string | null;
  onSelectStep: (key: string | null) => void;
  onAddStep: () => void;
  onMoveStep: (idx: number, delta: -1 | 1) => void;
  onDuplicateStep: (idx: number) => void;
  onRemoveStep: (idx: number) => void;
  patrolIntervalSeconds: number | null;
  standardPrestepNames?: Set<string>;
  hasStandardPrestepContract?: boolean;
  syncingPresteps?: boolean;
  onSyncStandardPresteps?: () => void;
  readOnly?: boolean;
}

function PhaseSection({
  phase,
  steps,
  selectedStepKey,
  onSelectStep,
  onAddStep,
  onMoveStep,
  onDuplicateStep,
  onRemoveStep,
  patrolIntervalSeconds,
  standardPrestepNames,
  hasStandardPrestepContract = false,
  syncingPresteps = false,
  onSyncStandardPresteps,
  readOnly,
}: PhaseSectionProps) {
  const [standardExpanded, setStandardExpanded] = useState(false);
  const [autoExpandedForKey, setAutoExpandedForKey] = useState<string | null>(null);

  const subTitle =
    phase === 'init'
      ? `一次性初始化 · ${steps.length} ${steps.length === 1 ? 'Step' : 'Steps'}`
      : phase === 'patrol'
      ? `↻ 每 ${patrolIntervalSeconds ?? 60}s 循环 · ${steps.length} ${steps.length === 1 ? 'Step' : 'Steps'}`
      : `收尾清理 · ${steps.length} ${steps.length === 1 ? 'Step' : 'Steps'}`;

  const shouldSplitInit =
    phase === 'init' &&
    hasStandardPrestepContract &&
    standardPrestepNames != null &&
    standardPrestepNames.size > 0;

  const indexedSteps = steps.map((step, origIndex) => ({ step, origIndex }));
  const standardItems = shouldSplitInit
    ? indexedSteps.filter(({ step }) => standardPrestepNames.has(stepScriptName(step)))
    : [];
  const coreItems = shouldSplitInit
    ? indexedSteps.filter(({ step }) => !standardPrestepNames.has(stepScriptName(step)))
    : indexedSteps;

  const selectedInStandard =
    shouldSplitInit &&
    standardItems.some(({ step }) => Boolean(step.step_id) && step.step_id === selectedStepKey);
  if (selectedInStandard && selectedStepKey && autoExpandedForKey !== selectedStepKey) {
    setAutoExpandedForKey(selectedStepKey);
    setStandardExpanded(true);
  }
  const isStandardOpen = standardExpanded;

  const renderStepRow = (step: PipelineStep, origIndex: number) => (
    <StepRow
      key={step.step_id || `${phase}_${origIndex}`}
      phase={phase}
      step={step}
      index={origIndex}
      total={steps.length}
      selected={!!step.step_id && step.step_id === selectedStepKey}
      onSelect={() => onSelectStep(step.step_id)}
      onMove={delta => onMoveStep(origIndex, delta)}
      onDuplicate={() => onDuplicateStep(origIndex)}
      onRemove={() => onRemoveStep(origIndex)}
      readOnly={readOnly}
    />
  );

  return (
    <div className={cn('overflow-hidden', PIPELINE_EDITOR.card)}>
      <div
        className={cn(
          'px-4 py-2.5 flex items-center justify-between gap-2.5 text-sm font-bold border-b border-border',
          PIPELINE_PHASE_HEAD[phase],
        )}
      >
        <span>{PHASE_LABELS[phase]}</span>
        <span className="text-[12px] font-medium opacity-70">{subTitle}</span>
      </div>
      <div className="px-4 py-2.5 grid gap-2">
        {shouldSplitInit ? (
          <>
            <div
              data-testid="standard-presteps-section"
              className="rounded-lg border border-border bg-muted/25"
            >
              <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-2">
                <button
                  type="button"
                  data-testid="toggle-standard-presteps-btn"
                  aria-expanded={isStandardOpen}
                  onClick={() => setStandardExpanded((prev) => !prev)}
                  className="flex min-w-0 flex-1 items-center gap-2 text-left text-xs font-semibold text-foreground transition hover:text-primary"
                >
                  {isStandardOpen ? (
                    <ChevronDown className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                  ) : (
                    <ChevronRight className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                  )}
                  <Layers className="h-3.5 w-3.5 shrink-0 text-primary" />
                  <span className="shrink-0">标准前置步骤</span>
                  <span className={cn('shrink-0 rounded-full px-1.5 py-px text-[10px] font-semibold', STATUS_CHIP.muted)}>
                    {standardItems.length} 步
                  </span>
                  {!isStandardOpen && standardItems.length > 0 && (
                    <span className={cn('truncate font-mono text-[11px] font-normal', TEXT.caption)}>
                      {standardItems
                        .map(({ step }) => {
                          const sname = stepScriptName(step);
                          const ver = step.version ? `@${step.version.replace(/^v/, '')}` : '';
                          return `${sname}${ver}`;
                        })
                        .join(' · ')}
                    </span>
                  )}
                  {!isStandardOpen && standardItems.length === 0 && (
                    <span className={cn('truncate text-[11px] font-normal', TEXT.caption)}>
                      未配置标准前置 · 展开查看或点击右侧一键补齐
                    </span>
                  )}
                </button>
                {!readOnly && onSyncStandardPresteps && (
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    data-testid="init-sync-standard-presteps-btn"
                    disabled={syncingPresteps}
                    onClick={onSyncStandardPresteps}
                    className="h-6 shrink-0 px-2 text-[11px] text-primary hover:bg-primary/10 hover:text-primary"
                  >
                    {syncingPresteps ? (
                      <Loader2 className="mr-1 h-3 w-3 animate-spin" />
                    ) : (
                      <Sparkles className="mr-1 h-3 w-3" />
                    )}
                    一键补齐
                  </Button>
                )}
              </div>

              {isStandardOpen && (
                <div className="grid gap-1.5 border-t border-border px-2.5 py-2">
                  {standardItems.length === 0 ? (
                    <p className={cn('px-1 py-1 text-[11px]', TEXT.caption)}>
                      当前 Init 尚未包含标准公共前置步骤；仍按显式 PlanStep 落库，可点击上方「一键补齐」生成草稿。
                    </p>
                  ) : (
                    standardItems.map(({ step, origIndex }) => renderStepRow(step, origIndex))
                  )}
                </div>
              )}
            </div>

            <div data-testid="core-init-steps-section" className="grid gap-1.5">
              <div className="flex items-center justify-between px-0.5 text-[11px]">
                <span className={cn('font-semibold uppercase tracking-wide', TEXT.subtitle)}>
                  专项核心步骤
                </span>
                <span className={TEXT.caption}>{coreItems.length} 步</span>
              </div>
              {coreItems.length === 0 ? (
                <p className={cn('rounded-md border border-dashed border-border px-3 py-2 text-center text-[11px]', TEXT.caption)}>
                  暂无专项核心步骤，点击下方按钮添加。
                </p>
              ) : (
                coreItems.map(({ step, origIndex }) => renderStepRow(step, origIndex))
              )}
            </div>
          </>
        ) : (
          steps.map((step, idx) => renderStepRow(step, idx))
        )}
        {!readOnly && (
          <button
            type="button"
            onClick={onAddStep}
            className={cn(
              'w-full min-h-[34px] px-2 grid place-items-center text-[11px] rounded-md border transition',
              PIPELINE_EDITOR.addStepBtn,
            )}
          >
            + 添加 {PHASE_LABELS[phase]} 步骤
          </button>
        )}
      </div>
    </div>
  );
}

interface StepRowProps {
  phase: PipelinePhase;
  step: PipelineStep;
  index: number;
  total: number;
  selected: boolean;
  onSelect: () => void;
  onMove: (delta: -1 | 1) => void;
  onDuplicate: () => void;
  onRemove: () => void;
  readOnly?: boolean;
}

function StepRow({
  phase,
  step,
  index,
  total,
  selected,
  onSelect,
  onMove,
  onDuplicate,
  onRemove,
  readOnly,
}: StepRowProps) {
  const scriptName = step.action?.startsWith('script:') ? step.action.slice(7) : step.action || '—';

  return (
    <div
      role="button"
      tabIndex={0}
      onClick={onSelect}
      onKeyDown={e => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          onSelect();
        }
      }}
      className={cn(
        'grid grid-cols-[24px_1fr_auto] gap-2.5 items-center px-2.5 py-2 rounded-md border transition cursor-pointer',
        selected ? PIPELINE_EDITOR.stepSelected : PIPELINE_EDITOR.stepIdle,
      )}
    >
      <div
        title={`${phase} #${index + 1}`}
        className={cn(
          'w-6 h-6 rounded-[5px] grid place-items-center text-[11px] font-extrabold',
          PIPELINE_EDITOR.stepIndex,
        )}
      >
        {index + 1}
      </div>

      <div className="min-w-0">
        <div className={cn('flex items-center gap-1.5 text-[13px] font-bold', TEXT.heading)}>
          <span className="truncate">{scriptName}</span>
          {step.version && (
            <span className={cn('text-[11px] font-mono', TEXT.subtitle)}>v{step.version.replace(/^v/, '')}</span>
          )}
          {step.enabled === false && (
            <span className={cn('ml-1 inline-flex items-center px-1.5 py-px rounded-full text-[11px] font-bold', STATUS_CHIP.muted)}>
              已禁用
            </span>
          )}
        </div>
        <div className={cn('mt-0.5 flex flex-wrap items-center gap-x-2.5 gap-y-0.5 text-[11px]', TEXT.subtitle)}>
          <span className="font-mono">{step.action || '—'}</span>
          <span title={stepTimeoutHint(step.timeout_seconds)}>
            {formatStepTimeout(step.timeout_seconds)}
          </span>
          <span>retry {step.retry ?? 0}</span>
        </div>
      </div>

      <div className="flex items-center gap-1" onClick={e => e.stopPropagation()}>
        <IconBtn label="上移" disabled={readOnly || index === 0} onClick={() => onMove(-1)}>
          <ArrowUp className="w-3.5 h-3.5" />
        </IconBtn>
        <IconBtn label="下移" disabled={readOnly || index === total - 1} onClick={() => onMove(1)}>
          <ArrowDown className="w-3.5 h-3.5" />
        </IconBtn>
        <IconBtn label="复制" disabled={readOnly} onClick={onDuplicate}>
          <Copy className="w-3.5 h-3.5" />
        </IconBtn>
        <IconBtn label="删除" tone="danger" disabled={readOnly} onClick={onRemove}>
          <Trash2 className="w-3.5 h-3.5" />
        </IconBtn>
      </div>
    </div>
  );
}

function IconBtn({
  label,
  onClick,
  disabled,
  tone,
  children,
}: {
  label: string;
  onClick: () => void;
  disabled?: boolean;
  tone?: 'danger';
  children: React.ReactNode;
}) {
  return (
    <button
      type="button"
      title={label}
      aria-label={label}
      disabled={disabled}
      onClick={onClick}
      className={cn(
        'w-6 h-6 grid place-items-center rounded-[5px] transition',
        PIPELINE_EDITOR.iconBtn,
        tone === 'danger' && PIPELINE_EDITOR.iconBtnDanger,
      )}
    >
      {children}
    </button>
  );
}
