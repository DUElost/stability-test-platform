import { useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { ArrowUpRight, AlertTriangle, ChevronLeft, ChevronRight, X } from 'lucide-react';
import type {
  PipelinePhase,
  PipelineStep,
  ScriptEntry,
  ParameterProjection,
  ParameterItem,
  ProjectLogProfile,
} from '@/utils/api/types';
import { ALERT_BANNER, DRAWER, PIPELINE_EDITOR, STATUS_CHIP, TEXT } from '@/design-system/tokens';
import { cn } from '@/lib/utils';
import { mergeDraftParameters } from '@/components/parameters/draftParameterMerge';
import { MeaningHelpTooltip } from '@/components/parameters/MeaningHelpTooltip';
import { ParameterProjectionList } from '@/components/parameters/ParameterProjectionList';
import { SearchableSelect } from '@/components/ui/searchable-select';
import { SheetDescription, SheetTitle } from '@/components/ui/sheet';
import { formatStepTimeout, stepTimeoutHint } from './stepTiming';

/* ── param_schema field descriptor ───────────────────────────────────────── */

interface ParamFieldSchema {
  type: 'string' | 'integer' | 'boolean' | 'number' | 'array';
  required?: boolean;
  nullable?: boolean;
  label?: string;
  description?: string;
  enum?: string[];
  default?: unknown;
  minimum?: number;
  maximum?: number;
  items?: { type?: string; enum?: string[] };
  required_items?: string[];
}

const PHASE_BADGE_LABEL: Record<PipelinePhase, string> = {
  init: 'Init',
  patrol: 'Patrol',
  teardown: 'Teardown',
};

interface PlanStepInspectorProps {
  projection?: ParameterProjection;
  editableProjection?: ParameterProjection;
  projectionUnavailable?: boolean;
  projectionIsDraft?: boolean;
  step: PipelineStep | null;
  phase: PipelinePhase | null;
  index: number | null;
  specialtyKey?: string;
  /** 绑定项目的日志预设，供 log_prepare 步骤在服务端草稿防抖期间本地即时回显。 */
  projectPreset?: ProjectLogProfile | null;
  scripts: ScriptEntry[];
  onUpdateStep: (next: PipelineStep) => void;
  readOnly?: boolean;
  /** U5-4：嵌入右侧标准 Sheet 抽屉时渲染 Sheet 语义标题、切步器与关闭按钮 */
  embeddedInSheet?: boolean;
  stepPosition?: number;
  totalSteps?: number;
  onPrevStep?: () => void;
  onNextStep?: () => void;
  onClose?: () => void;
}

export default function PlanStepInspector({
  projection,
  editableProjection,
  projectionUnavailable = false,
  projectionIsDraft = false,
  step,
  phase,
  index,
  specialtyKey,
  projectPreset,
  scripts,
  onUpdateStep,
  readOnly,
  embeddedInSheet = false,
  stepPosition,
  totalSteps,
  onPrevStep,
  onNextStep,
  onClose,
}: PlanStepInspectorProps) {
  const scriptName = step?.action?.startsWith('script:') ? step.action.slice(7) : (step?.action ?? '');
  const matchedScript = scripts.find(s => s.name === scriptName && s.version === step?.version) ?? null;

  const versionsForName = useMemo(
    () => scripts.filter(s => s.name === scriptName).sort((a, b) => b.version.localeCompare(a.version)),
    [scripts, scriptName],
  );

  const stepMetaLine = step
    ? `${scriptName || '—'} / v${(step.version || '').replace(/^v/, '') || '—'}`
    : '未选择步骤';

  const Container = embeddedInSheet ? 'div' : 'aside';

  return (
    <Container
      className={cn(
        'flex flex-col min-h-0 overflow-hidden bg-card',
        embeddedInSheet ? 'h-full' : 'border-border border-l',
      )}
    >
      <header className={cn('flex items-center justify-between gap-3 px-4 py-3', PIPELINE_EDITOR.panelHeader)}>
        <div className="min-w-0 flex-1">
          {embeddedInSheet ? (
            <>
              <div className="flex items-center gap-2">
                <SheetTitle className={cn('text-base font-bold', TEXT.heading)}>
                  步骤属性
                </SheetTitle>
                {step && phase && (
                  <span className={cn('inline-flex items-center rounded-full px-2 py-0.5 text-[11px] font-semibold', STATUS_CHIP.primary)}>
                    {PHASE_BADGE_LABEL[phase]} #{(index ?? 0) + 1}
                  </span>
                )}
              </div>
              <SheetDescription className={cn('mt-0.5 break-all font-mono text-[11px]', TEXT.subtitle)}>
                {stepMetaLine}
              </SheetDescription>
            </>
          ) : (
            <>
              <div className={cn('text-sm font-bold', TEXT.heading)}>步骤属性</div>
              <div className={cn('text-[11px] mt-0.5 font-mono truncate', TEXT.subtitle)}>
                {stepMetaLine}
              </div>
            </>
          )}
        </div>
        {embeddedInSheet && (
          <div className="flex shrink-0 items-center gap-1.5">
            {totalSteps != null && totalSteps > 1 && stepPosition != null && (
              <div
                className="inline-flex items-center rounded-md border border-border bg-background"
                aria-label="切换步骤"
              >
                <button
                  type="button"
                  onClick={onPrevStep}
                  disabled={!onPrevStep}
                  aria-label="上一步骤"
                  title="上一步骤"
                  className="px-1.5 py-1 text-muted-foreground transition-colors hover:bg-muted hover:text-foreground disabled:opacity-35"
                >
                  <ChevronLeft className="h-3.5 w-3.5" />
                </button>
                <span className="border-x border-border px-2 text-xs font-mono tabular-nums text-muted-foreground">
                  {stepPosition}/{totalSteps}
                </span>
                <button
                  type="button"
                  onClick={onNextStep}
                  disabled={!onNextStep}
                  aria-label="下一步骤"
                  title="下一步骤"
                  className="px-1.5 py-1 text-muted-foreground transition-colors hover:bg-muted hover:text-foreground disabled:opacity-35"
                >
                  <ChevronRight className="h-3.5 w-3.5" />
                </button>
              </div>
            )}
            {onClose && (
              <button
                type="button"
                onClick={onClose}
                className={DRAWER.closeBtn}
                aria-label="关闭步骤属性"
              >
                <X className="h-4 w-4" />
              </button>
            )}
          </div>
        )}
      </header>

      <div className={cn(
        'flex-1 min-h-0 overflow-y-auto flex flex-col gap-2.5 [&>*]:shrink-0 custom-scrollbar',
        embeddedInSheet ? 'p-4' : 'p-2.5',
      )}>
        {!step ? (
          <StepEmptyState />
        ) : (
          <>
            <ScriptInfoCard
              step={step}
              phase={phase}
              specialtyKey={specialtyKey}
              scriptName={scriptName}
              matchedScript={matchedScript}
              scripts={scripts}
              versionsForName={versionsForName}
              onPickScript={(name, version) => {
                if (readOnly) return;
                const sameScript = name === scriptName;
                let params: Record<string, unknown> = {};
                if (sameScript && step.params && Object.keys(step.params).length > 0) {
                  const newScript = scripts.find(s => s.name === name && s.version === version);
                  const schemaKeys = Object.keys(newScript?.param_schema ?? {});
                  const defaultKeys = Object.keys(newScript?.default_params ?? {});
                  // #508 自由键模式：无 schema 且无 default_params 时，步骤级
                  // params 是用户自定义自由键（如 apk_path），切换版本应保留，
                  // 不能按 validKeys（空集）把已有自定义参数清空。
                  const hasKnownKeys = schemaKeys.length > 0 || defaultKeys.length > 0;
                  if (hasKnownKeys) {
                    const validKeys = new Set([...schemaKeys, ...defaultKeys]);
                    params = Object.fromEntries(
                      Object.entries(step.params).filter(([k]) => validKeys.has(k)),
                    );
                  } else {
                    params = { ...step.params };
                  }
                }
                onUpdateStep({
                  ...step,
                  action: `script:${name}`,
                  version,
                  params,
                });
              }}
              readOnly={readOnly}
            />

            <ParamFormCard
              key={`${step.step_id}:${step.action}:${step.version}`}
              step={step}
              projection={projection}
              editableProjection={editableProjection}
              matchedScript={matchedScript}
              projectPreset={projectPreset}
              projectionUnavailable={projectionUnavailable}
              projectionIsDraft={projectionIsDraft}
              onUpdateStep={onUpdateStep}
              readOnly={readOnly}
            />

            <RuntimeConfigCard
              step={step}
              onUpdateStep={onUpdateStep}
              readOnly={readOnly}
              scriptSupportsProgress={matchedScript?.capabilities?.includes('progress_stamps')}
            />

            {scriptName && (
              <Link
                // 路由是 `/script-management`（`/scripts` 不存在，曾落 404）；带 `version` 与
                // 快照抽屉的深链同形（#3350），脚本库页据此展开该版本。
                to={`/script-management?name=${encodeURIComponent(scriptName)}${
                  step.version ? `&version=${encodeURIComponent(step.version)}` : ''
                }`}
                className={cn(
                  'inline-flex items-center justify-center gap-1.5 px-2.5 py-2 text-[11px] font-bold rounded-md transition',
                  PIPELINE_EDITOR.linkBtn,
                )}
              >
                在脚本库中编辑参数
                <ArrowUpRight className="w-3.5 h-3.5" />
              </Link>
            )}
          </>
        )}
      </div>

      {/* 空态引导只在 StepEmptyState 卡里说一次；无步骤时不再渲染脚注 */}
      {step && (
        <footer className={cn('px-3 py-2 text-[11px] leading-relaxed', PIPELINE_EDITOR.panelHeader, TEXT.subtitle)}>
          {`位于 ${phase ?? '—'} #${(index ?? 0) + 1}。脚本的参数和默认值在脚本库页面维护。`}
        </footer>
      )}
    </Container>
  );
}

function StepEmptyState() {
  return (
    <div className={cn('m-1 px-3 py-6 rounded-md', PIPELINE_EDITOR.emptyState)}>
      <div className={cn('font-medium mb-1', TEXT.body)}>未选择步骤</div>
      <div className={cn('text-[11px]', TEXT.subtitle)}>在中央画布点击任意步骤以查看其属性。</div>
    </div>
  );
}

type ScriptTagFilter = 'all' | 'recommended' | 'common_init' | 'specialty' | 'ops';

const SCRIPT_ROLE_LABEL: Record<string, string> = {
  common_init: '公共前置',
  specialty_init: '专项初始化',
  patrol: '巡检',
  teardown: '收尾',
  ops: '运维/工具',
};

interface ScriptInfoCardProps {
  step: PipelineStep;
  phase: PipelinePhase | null;
  specialtyKey?: string;
  scriptName: string;
  matchedScript: ScriptEntry | null;
  scripts: ScriptEntry[];
  versionsForName: ScriptEntry[];
  onPickScript: (name: string, version: string) => void;
  readOnly?: boolean;
}

function ScriptInfoCard({
  step,
  phase,
  specialtyKey,
  scriptName,
  matchedScript,
  scripts,
  versionsForName,
  onPickScript,
  readOnly,
}: ScriptInfoCardProps) {
  const [tagFilter, setTagFilter] = useState<ScriptTagFilter>('all');
  const allActive = scripts.filter(s => s.is_active);
  const hasAnyTags = useMemo(() => allActive.some(s => Boolean(s.tags)), [allActive]);
  const tagsByName = useMemo(() => {
    const map = new Map<string, NonNullable<ScriptEntry['tags']>>();
    for (const s of allActive) {
      if (s.tags && !map.has(s.name)) map.set(s.name, s.tags);
    }
    return map;
  }, [allActive]);

  const knownNames = useMemo(() => {
    const names = Array.from(new Set(allActive.map(s => s.name))).sort();
    if (!hasAnyTags || tagFilter === 'all') return names;
    return names.filter((name) => {
      const tags = tagsByName.get(name);
      if (!tags) return false;
      if (tagFilter === 'common_init') return tags.role === 'common_init';
      if (tagFilter === 'ops') return tags.role === 'ops';
      if (tagFilter === 'specialty') {
        return Boolean(specialtyKey) && tags.specialties.includes(specialtyKey!);
      }
      // recommended: matches current phase role and specialty (or cross-specialty)
      const phaseMatches =
        phase === 'init'
          ? tags.role === 'common_init' || tags.role === 'specialty_init'
          : phase === 'patrol'
            ? tags.role === 'patrol'
            : phase === 'teardown'
              ? tags.role === 'teardown'
              : true;
      const specialtyMatches =
        !specialtyKey || tags.specialties.length === 0 || tags.specialties.includes(specialtyKey);
      return phaseMatches && specialtyMatches;
    });
  }, [allActive, hasAnyTags, tagFilter, tagsByName, specialtyKey, phase]);

  // matchedScript 不过滤 is_active（参数表单仍需要停用版本的 schema 才能显示已填的值），
  // 所以「异常」判定必须自己补上 is_active——只写 !matchedScript 的话，停用版本会被
  // 当成正常匹配，下面 deactivatedMatch 是它的严格子集，那条提示永远不会出现。
  const isUnknown = !!scriptName && (!matchedScript || !matchedScript.is_active);

  // Distinguish: version deactivated vs. completely unknown
  const deactivatedMatch = isUnknown
    ? scripts.find(s => s.name === scriptName && s.version === step.version && !s.is_active)
    : null;
  const warningMessage = deactivatedMatch
    ? <>当前脚本 <code className="font-mono">{scriptName}@{step.version}</code> 版本已停用，请选择已激活版本后再执行调度。</>
    : <>当前脚本 <code className="font-mono">{scriptName}@{step.version || '?'}</code> 未在已激活脚本中找到，请重新选择。</>;

  const selectCls = cn('max-w-[60%] h-7 px-1.5', PIPELINE_EDITOR.inputInline, 'text-[12px]');
  const scriptOptions = useMemo(() => {
    const opts = knownNames.map((n) => ({ value: n, label: n }));
    if (scriptName && !knownNames.includes(scriptName)) {
      const inAllActive = allActive.some((s) => s.name === scriptName);
      opts.push({
        value: scriptName,
        label: inAllActive ? scriptName : `${scriptName} (未匹配)`,
      });
    }
    return opts;
  }, [knownNames, scriptName, allActive]);

  const filterChips: Array<{ id: ScriptTagFilter; label: string }> = [
    { id: 'all', label: '全部' },
    { id: 'recommended', label: '推荐' },
    { id: 'common_init', label: '公共前置' },
    ...(specialtyKey ? [{ id: 'specialty' as const, label: '当前专项' }] : []),
    { id: 'ops', label: '运维/刷机' },
  ];

  return (
    <Card>
      <CardHead>
        <span>脚本信息</span>
        <span className={cn('inline-flex items-center px-1.5 py-px rounded-full text-[11px] font-bold', STATUS_CHIP.primary)}>
          来自脚本库
        </span>
      </CardHead>
      <CardBody>
        {isUnknown && (
          <div className={cn('flex items-start gap-1.5 px-2 py-1.5 rounded-md text-[11px]', ALERT_BANNER.warning)}>
            <AlertTriangle className="w-3.5 h-3.5 mt-0.5 shrink-0" />
            <span>
              {warningMessage}
            </span>
          </div>
        )}

        {hasAnyTags && !readOnly && (
          <div className="flex flex-wrap items-center gap-1" role="group" aria-label="按标签筛选脚本">
            {filterChips.map((chip) => (
              <button
                key={chip.id}
                type="button"
                data-testid={`script-tag-filter-${chip.id}`}
                onClick={() => setTagFilter(chip.id)}
                className={cn(
                  'rounded-full border px-2 py-0.5 text-[10px] font-medium transition-colors',
                  tagFilter === chip.id
                    ? 'border-primary bg-primary text-primary-foreground'
                    : 'border-border bg-background text-muted-foreground hover:bg-muted hover:text-foreground',
                )}
              >
                {chip.label}
              </button>
            ))}
          </div>
        )}

        <Row label="脚本名">
          <SearchableSelect
            disabled={readOnly}
            value={scriptName}
            onChange={(newName) => {
              const firstVersion = scripts.find(s => s.name === newName && s.is_active);
              if (firstVersion) onPickScript(newName, firstVersion.version);
              else onPickScript(newName, '');
            }}
            options={scriptOptions}
            allValue=""
            allLabel="— 选择脚本 —"
            searchPlaceholder="搜索脚本名..."
            ariaLabel="脚本名"
            className="w-[60%] max-w-[60%]"
            triggerClassName="h-7 px-2 text-[12px] sm:text-[12px]"
          />
        </Row>

        <Row label="版本">
          <select
            disabled={readOnly || !scriptName}
            value={step.version || ''}
            onChange={e => onPickScript(scriptName, e.target.value)}
            className={selectCls}
          >
            <option value="">—</option>
            {versionsForName.map(s => (
              <option key={s.version} value={s.version}>
                {s.version}
                {!s.is_active ? ' (已停用)' : ''}
              </option>
            ))}
            {step.version && !versionsForName.find(s => s.version === step.version) && (
              <option value={step.version}>{step.version} (未匹配)</option>
            )}
          </select>
        </Row>

        <Row label="类型 / 分类">
          <span className={cn('font-semibold', TEXT.body)}>
            {matchedScript ? `${matchedScript.script_type} / ${matchedScript.category ?? '—'}` : '—'}
          </span>
        </Row>

        {matchedScript?.tags && (
          <Row label="标签">
            <span className="flex flex-wrap justify-end gap-1 text-[10px]">
              <span className={cn('rounded-full px-1.5 py-0.5 font-medium', STATUS_CHIP.muted)}>
                {SCRIPT_ROLE_LABEL[matchedScript.tags.role] ?? matchedScript.tags.role}
              </span>
              {matchedScript.tags.platforms.map((plat) => (
                <span key={plat} className={cn('rounded-full px-1.5 py-0.5 font-mono uppercase', STATUS_CHIP.primary)}>
                  {plat}
                </span>
              ))}
            </span>
          </Row>
        )}
      </CardBody>
    </Card>
  );
}

/* ── ParamFormCard: structured parameter form driven by param_schema ─────── */

interface ParamFormCardProps {
  matchedScript: ScriptEntry | null;
  projectPreset?: ProjectLogProfile | null;
  step: PipelineStep;
  projection?: ParameterProjection;
  editableProjection?: ParameterProjection;
  projectionUnavailable: boolean;
  projectionIsDraft: boolean;
  onUpdateStep: (next: PipelineStep) => void;
  readOnly?: boolean;
}

function schemaAtPath(schema: Record<string, unknown>, path: ParameterItem['path']): ParamFieldSchema | undefined {
  let field: unknown = schema[path[0]];
  for (const segment of path.slice(1)) {
    if (!field || typeof field !== 'object') return undefined;
    const object = field as Record<string, unknown>;
    field = typeof segment === 'number'
      ? object.items
      : (object.properties as Record<string, unknown> | undefined)?.[segment];
  }
  return field && typeof field === 'object' ? field as ParamFieldSchema : undefined;
}

/** Clone only the edited path. Untouched siblings retain their original save facts. */
function updateParamPath(original: Record<string, unknown>, path: ParameterItem['path'], value: unknown): Record<string, unknown> {
  const next = { ...original };
  let target: Record<string | number, unknown> = next;
  let source: unknown = original;
  for (let i = 0; i < path.length - 1; i++) {
    const key = path[i];
    const old = source && typeof source === 'object' ? (source as Record<string | number, unknown>)[key] : undefined;
    const child = Array.isArray(old) ? [...old] : old && typeof old === 'object' ? { ...old } : {};
    Object.defineProperty(target, key, { value: child, enumerable: true, writable: true, configurable: true });
    target = child as Record<string | number, unknown>;
    source = old;
  }
  Object.defineProperty(target, path[path.length - 1], { value, enumerable: true, writable: true, configurable: true });
  return next;
}

function ParamFormCard({ step, projection, editableProjection, matchedScript, projectPreset, projectionUnavailable, projectionIsDraft, onUpdateStep, readOnly }: ParamFormCardProps) {
  const scriptName = step.action.replace(/^script:/, '');
  const activePreset = (
    scriptName === 'log_prepare' && projectPreset
      ? (projectPreset as Record<string, unknown>)
      : null
  );
  const projectedStep = projection?.steps.find(s => s.step_key === step.step_id
    && s.script_name === scriptName && s.script_version === step.version);
  const controlsProjection = projection ?? editableProjection;
  const controlStep = controlsProjection?.steps.find(s => s.step_key === step.step_id
    && s.script_name === scriptName && s.script_version === step.version);
  const debug = controlsProjection?.safe_debug.steps.find(s => s.step_key === step.step_id);
  const schema = (debug?.param_schema ?? {}) as Record<string, unknown>;
  const single = projectedStep && projection ? {
    ...projection, steps: [projectedStep], plan_settings: [],
    watcher_policy: { note: '', items: [] }, dispatch_decisions: [],
  } : undefined;
  const params = step.params ?? {};
  // ADR-0067 D3.5：当服务端投影处于防抖等待（projection 暂为 undefined）时，
  // 对 log_prepare 使用与后端同源的静态四层合并做本地即时回显，避免切项目或清覆写时闪现旧值。
  const rawControlItems = controlStep?.params ?? [];
  const localMerged = (!projection && controlStep && scriptName === 'log_prepare')
    ? mergeDraftParameters(
        matchedScript?.param_schema ?? schema,
        matchedScript?.default_params ?? (debug?.default_params as Record<string, unknown> | undefined),
        params,
        activePreset,
      )
    : null;
  const editableItems = localMerged
    ? rawControlItems.map((item) => {
        if (item.sensitive || item.path.length !== 1) return item;
        const k = String(item.path[0]);
        if (!Object.prototype.hasOwnProperty.call(localMerged, k)) {
          return { ...item, value: undefined, is_set: false };
        }
        const val = localMerged[k];
        return { ...item, value: val, is_set: val != null };
      })
    : rawControlItems;

  const clearParamKey = (key: string | number) => {
    if (readOnly || !Object.prototype.hasOwnProperty.call(params, key)) return;
    const next = { ...params };
    delete next[key];
    onUpdateStep({ ...step, params: next });
  };

  const setParam = (item: ParameterItem, value: unknown) => {
    if (readOnly || item.sensitive || !controlStep) return;
    // Only an explicit edit may copy an inherited object into the internal
    // write facts. Safe projection nulls never enter the write payload.
    const internal = item.path.length > 1 && !Object.prototype.hasOwnProperty.call(params, item.path[0])
      ? { ...params, [item.path[0]]: mergeDraftParameters(matchedScript?.param_schema,
        matchedScript?.default_params, params, activePreset)[item.path[0]] }
      : params;
    let next = updateParamPath(internal, item.path, value);
    const defaults = (debug?.default_params ?? {}) as Record<string, unknown>;
    const topKey = item.path[0];
    const hasPresetKey = activePreset != null && activePreset[String(topKey)] != null;
    if (item.path.length === 1 && (value === undefined || (!hasPresetKey && value === defaults[topKey]))) {
      next = { ...params };
      delete next[topKey];
    }
    onUpdateStep({ ...step, params: next });
  };
  const canEdit = (item: ParameterItem) => !item.sensitive && !readOnly;

  return (
    <Card>
      <CardHead><span>脚本参数</span><span>{projectionIsDraft ? 'L1草稿，未保存' : 'L1 已保存计划基线'}</span></CardHead>
      <CardBody>
        {controlStep && !readOnly && Object.keys(schema).filter(key =>
          !editableItems.some(item => item.path[0] === key)).map(key => (
          <button key={key} type="button" className={cn('px-2 py-1 text-xs rounded', PIPELINE_EDITOR.linkBtn)}
            onClick={() => onUpdateStep({ ...step, params: updateParamPath(params, [key], '') })}>
            添加未设置参数 {key}
          </button>
        ))}
        {controlStep && Object.keys(schema).length === 0 && <p className={TEXT.subtitle}>自由键值：可手动添加自定义参数。</p>}
        <div className="[&_[data-testid=parameter-watcher]]:hidden [&_[data-testid=parameter-dispatch-decisions]]:hidden">
          <ParameterProjectionList projection={single} unavailable={projectionUnavailable || (!!projection && !projectedStep)} />
        </div>
        {!projection && controlStep && <p className={TEXT.subtitle}>正在更新参数清单，可继续编辑。</p>}
        {controlStep && editableItems.map(item => {
          if (item.sensitive) return null;
          const field = schemaAtPath(schema, item.path);
          const key = JSON.stringify(item.path);
          const name = item.path.join('.');
          const topKey = item.path[0];
          const hasExplicitOverride = item.path.length === 1 && Object.prototype.hasOwnProperty.call(params, topKey);
          const hasPresetKey = activePreset != null && activePreset[String(topKey)] != null;
          if (field) return (
            <ParamFieldRow
              key={key}
              fieldKey={name}
              field={{ ...field, label: item.label, description: item.meaning }}
              value={item.value}
              onChange={value => setParam(item, value)}
              disabled={!canEdit(item)}
              hasOverride={hasExplicitOverride}
              onClearOverride={!readOnly && hasExplicitOverride ? () => clearParamKey(topKey) : undefined}
              clearLabel={hasPresetKey ? '清除覆写（回落项目预设）' : '清除覆写'}
              onSetNull={
                !readOnly && canEdit(item) && field.nullable && field.type === 'string' && item.value !== null
                  ? () => setParam(item, null)
                  : undefined
              }
            />
          );
          return <FreeformParamRow key={key} paramKey={item.label} value={item.value}
            onChange={value => setParam(item, value)}
            onRemove={() => clearParamKey(topKey)} disabled={!canEdit(item) || item.path.length !== 1} />;
        })}
        {controlStep && !readOnly && (
          <FreeformParamAdder existingKeys={new Set(editableItems.map(item => String(item.path[0])))}
            onAdd={key => onUpdateStep({ ...step, params: updateParamPath(params, [key], '') })} />
        )}
      </CardBody>
    </Card>
  );
}

interface FreeformParamRowProps {
  paramKey: string;
  value: unknown;
  onChange: (v: unknown) => void;
  onRemove: () => void;
  disabled: boolean;
}

function FreeformParamRow({ paramKey, value: projectedValue, onChange: commit, onRemove, disabled }: FreeformParamRowProps) {
  const [value, setValue] = useState(projectedValue);
  const [previousValue, setPreviousValue] = useState(projectedValue);
  if (previousValue !== projectedValue) {
    setPreviousValue(projectedValue);
    setValue(projectedValue);
  }
  const onChange = (next: unknown) => { setValue(next); commit(next); };
  const inputCls = cn('max-w-[60%] h-7 px-2 text-[12px] font-mono', PIPELINE_EDITOR.inputInline);
  // 无 schema 无法声明类型：按当前值推断输入控件，新增键默认字符串。
  if (typeof value === 'boolean') {
    return (
      <Row label={paramKey}>
        <button
          type="button"
          disabled={disabled}
          onClick={() => onChange(!value)}
          className={cn(
            'relative w-8 h-[18px] rounded-full transition',
            value ? 'bg-success' : 'bg-muted-foreground/40',
            disabled ? 'opacity-50 cursor-not-allowed' : 'cursor-pointer',
          )}
          aria-pressed={value}
          aria-label={`${paramKey}: ${value ? '是' : '否'}`}
        >
          <span className={cn(
            'absolute top-0.5 left-0.5 w-3.5 h-3.5 rounded-full bg-background shadow transition-transform',
            value ? 'translate-x-[14px]' : 'translate-x-0',
          )} />
        </button>
      </Row>
    );
  }
  if (typeof value === 'number') {
    return (
      <Row label={paramKey}>
        <input
          type="number"
          disabled={disabled}
          value={value != null ? Number(value) : ''}
          onChange={e => {
            const raw = e.target.value;
            if (raw === '') { onChange(undefined); return; }
            const num = parseFloat(raw);
            if (!isNaN(num)) onChange(num);
          }}
          className={inputCls}
        />
      </Row>
    );
  }
  return (
    <Row label={paramKey} align="start">
      <div className="flex items-center gap-1">
        <input
          type="text"
          disabled={disabled}
          value={String(value ?? '')}
          onChange={e => onChange(e.target.value || undefined)}
          className={inputCls}
        />
        {!disabled && (
          <button
            type="button"
            onClick={onRemove}
            aria-label={`移除参数 ${paramKey}`}
            className={cn('text-[11px] px-1 py-0.5 rounded', STATUS_CHIP.muted)}
            title="移除该参数"
          >
            ✕
          </button>
        )}
      </div>
    </Row>
  );
}

interface FreeformParamAdderProps {
  existingKeys: Set<string>;
  onAdd: (key: string) => void;
}

function FreeformParamAdder({ existingKeys, onAdd }: FreeformParamAdderProps) {
  const [draftKey, setDraftKey] = useState('');
  const [error, setError] = useState<string | null>(null);

  const submit = () => {
    const key = draftKey.trim();
    if (!key) return;
    if (existingKeys.has(key)) {
      setError('参数已存在');
      return;
    }
    onAdd(key);
    setDraftKey('');
    setError(null);
  };

  return (
    <div className="mt-2 pt-2 border-t border-border">
      <div className="flex items-center gap-1.5">
        <input
          value={draftKey}
          onChange={e => { setDraftKey(e.target.value); setError(null); }}
          onKeyDown={e => { if (e.key === 'Enter') { e.preventDefault(); submit(); } }}
          placeholder="新参数名，如 apk_path"
          className={cn('h-7 px-2 text-[11px] font-mono flex-1', PIPELINE_EDITOR.inputInline)}
          aria-label="新参数名"
        />
        <button
          type="button"
          onClick={submit}
          className={cn('h-7 px-2 text-[11px] font-medium rounded-md', PIPELINE_EDITOR.linkBtn)}
        >
          添加
        </button>
      </div>
      {error && <p className={cn('mt-1 text-[11px] text-destructive')}>{error}</p>}
    </div>
  );
}

/* ── Single parameter field row ──────────────────────────────────────────── */

interface ParamFieldRowProps {
  fieldKey: string;
  field: ParamFieldSchema;
  value: unknown;
  onChange: (v: unknown) => void;
  disabled: boolean;
  hasOverride?: boolean;
  onClearOverride?: () => void;
  clearLabel?: string;
  onSetNull?: () => void;
}

function ParamFieldRow({
  fieldKey,
  field,
  value: projectedValue,
  onChange: commit,
  disabled,
  hasOverride = false,
  onClearOverride,
  clearLabel = '清除覆写',
  onSetNull,
}: ParamFieldRowProps) {
  const [value, setValue] = useState(projectedValue);
  const [previousValue, setPreviousValue] = useState(projectedValue);
  if (previousValue !== projectedValue) {
    setPreviousValue(projectedValue);
    setValue(projectedValue);
  }
  const onChange = (next: unknown) => { setValue(next); commit(next); };
  const label = field.label || fieldKey;
  const isRequired = !!field.required;
  const displayLabel = isRequired ? `${label} *` : label;
  const inputCls = cn('max-w-[60%] h-7 px-2 text-[12px]', PIPELINE_EDITOR.inputInline);
  // 长释义挂标签旁帮助图标；控件不再依赖常显段落 / aria-describedby。
  const description = typeof field.description === 'string' ? field.description.trim() : '';
  const actions = (onSetNull || onClearOverride) ? (
    <div className="flex flex-wrap items-center justify-end gap-2 text-[11px]">
      {value === null && (
        <span className="text-muted-foreground" data-testid={`param-null-badge-${fieldKey}`}>
          保留设备当前值 (null)
        </span>
      )}
      {onSetNull ? (
        <button
          type="button"
          onClick={onSetNull}
          data-testid={`set-null-${fieldKey}`}
          className={cn('px-1.5 py-0.5 rounded', PIPELINE_EDITOR.linkBtn)}
          title="显式写入 null（覆盖项目预设并保留设备当前值）"
        >
          设为保留设备值
        </button>
      ) : null}
      {hasOverride && onClearOverride ? (
        <button
          type="button"
          onClick={onClearOverride}
          data-testid={`clear-override-${fieldKey}`}
          className={cn('px-1.5 py-0.5 rounded', PIPELINE_EDITOR.linkBtn)}
          title="清除步骤覆写，回落到项目预设或脚本默认"
        >
          {clearLabel}
        </button>
      ) : null}
    </div>
  ) : null;
  const shell = (control: React.ReactNode) => (
    <ParamFieldShell label={displayLabel} helpLabel={label} description={description} actions={actions}>
      {control}
    </ParamFieldShell>
  );

  // array with enum items → multi-checkbox group (e.g. ylog_required_streams)
  if (field.type === 'array' && field.items?.enum && field.items.enum.length > 0) {
    const options = field.items.enum;
    const locked = new Set(field.required_items ?? []);
    const selected = Array.isArray(value)
      ? value.map((v) => String(v))
      : Array.isArray(field.default)
        ? field.default.map((v) => String(v))
        : [];
    const selectedSet = new Set([...locked, ...selected]);
    return shell(
      <div className="flex flex-wrap items-center justify-end gap-2.5 text-[11px]" data-testid={`param-array-${fieldKey}`}>
        {options.map((opt) => {
          const isLocked = locked.has(opt);
          const isChecked = selectedSet.has(opt);
          return (
            <label key={opt} className="inline-flex items-center gap-1 font-mono">
              <input
                type="checkbox"
                checked={isChecked}
                disabled={disabled || isLocked}
                aria-label={`${label}: ${opt}`}
                onChange={(e) => {
                  const nextSet = new Set(selectedSet);
                  if (e.target.checked) nextSet.add(opt);
                  else if (!isLocked) nextSet.delete(opt);
                  onChange(options.filter((item) => nextSet.has(item)));
                }}
              />
              <span>{opt}</span>
            </label>
          );
        })}
      </div>,
    );
  }

  // string with enum → <select>
  if (field.type === 'string' && field.enum && field.enum.length > 0) {
    return shell(
      <select
        disabled={disabled}
        value={String(value ?? '')}
        onChange={e => onChange(e.target.value || undefined)}
        className={inputCls}
        aria-label={label}
      >
        <option value="">—</option>
        {field.enum.map(opt => (
          <option key={opt} value={opt}>{opt}</option>
        ))}
      </select>,
    );
  }

  // boolean → toggle switch
  if (field.type === 'boolean') {
    const checked = value === true || value === 'true';
    return shell(
      <button
        type="button"
        disabled={disabled}
        onClick={() => onChange(!checked)}
        className={cn(
          'relative w-8 h-[18px] rounded-full transition',
          checked ? 'bg-success' : 'bg-muted-foreground/40',
          disabled ? 'opacity-50 cursor-not-allowed' : 'cursor-pointer',
        )}
        aria-pressed={checked}
        aria-label={`${label}: ${checked ? '是' : '否'}`}
      >
        <span
          className={cn(
            'absolute top-0.5 left-0.5 w-3.5 h-3.5 rounded-full bg-background shadow transition-transform',
            checked ? 'translate-x-[14px]' : 'translate-x-0',
          )}
        />
      </button>,
    );
  }

  // integer / number → numeric input
  if (field.type === 'integer' || field.type === 'number') {
    return shell(
      <input
        type="number"
        min={field.minimum}
        max={field.maximum}
        value={value != null ? Number(value) : ''}
        placeholder={String(field.default ?? '')}
        disabled={disabled}
        onChange={e => {
          const raw = e.target.value;
          if (raw === '') { onChange(undefined); return; }
          const num = field.type === 'integer'
            ? parseInt(raw, 10)
            : parseFloat(raw);
          if (!isNaN(num)) onChange(num);
        }}
        className={inputCls}
        aria-label={label}
      />,
    );
  }

  // string (no enum) → text input；placeholder 取 schema 默认
  return shell(
    <input
      type="text"
      value={value === null ? '' : String(value ?? '')}
      placeholder={value === null ? '保留设备当前值 (null)' : String(field.default ?? '')}
      disabled={disabled}
      onChange={e => onChange(e.target.value || undefined)}
      className={cn(inputCls, 'min-w-[50%]')}
      aria-label={label}
    />,
  );
}

/** 参数行；长释义挂在标签旁帮助图标 Tooltip 中（无说明时不渲染图标）。 */
function ParamFieldShell({
  label,
  helpLabel,
  description,
  actions,
  children,
}: {
  label: string;
  helpLabel?: string;
  description: string;
  actions?: React.ReactNode;
  children: React.ReactNode;
}) {
  return (
    <div className="grid gap-0.5">
      <Row label={label} helpLabel={helpLabel} meaning={description}>{children}</Row>
      {actions}
    </div>
  );
}

/**
 * 超时输入框：编辑期允许「空」与「0（不限）」。
 *
 * - 空 → 未配置（省略键，回落 STP_STEP_WALL_CLOCK_SECONDS → 300s）
 * - 0 → 不限，必须同时配 stall_seconds ≥ 1 且脚本声明 progress_stamps（#3653 §3.4）
 * - ≥1 → 显式墙钟
 *
 * 用 draft 承接编辑中的原始文本，避免清空后立刻被默认值回填导致连输错位。
 */
function TimeoutInput({
  step,
  onUpdateStep,
  readOnly,
  className,
}: {
  step: PipelineStep;
  onUpdateStep: (next: PipelineStep) => void;
  readOnly?: boolean;
  className?: string;
}) {
  const [draft, setDraft] = useState<string | null>(null);

  return (
    <input
      type="number"
      min={0}
      value={draft ?? step.timeout_seconds ?? ''}
      placeholder="默认"
      disabled={readOnly}
      onChange={e => {
        const raw = e.target.value;
        setDraft(raw);
        if (raw === '') {
          // #2513：清空 = 回到「未配置」并**提交**（不是只清本地草稿）。
          onUpdateStep({ ...step, timeout_seconds: undefined });
          return;
        }
        if (!/^\d+$/.test(raw.trim())) return;
        const n = Number(raw.trim());
        if (!Number.isInteger(n) || n < 0) return;
        onUpdateStep({ ...step, timeout_seconds: n });
      }}
      onBlur={() => setDraft(null)}
      className={className}
    />
  );
}

function StallInput({
  step,
  onUpdateStep,
  readOnly,
  className,
}: {
  step: PipelineStep;
  onUpdateStep: (next: PipelineStep) => void;
  readOnly?: boolean;
  className?: string;
}) {
  const [draft, setDraft] = useState<string | null>(null);

  return (
    <input
      type="number"
      min={0}
      value={draft ?? step.stall_seconds ?? ''}
      placeholder="关闭"
      disabled={readOnly}
      aria-label="停滞上限 (秒)"
      data-testid="step-stall-input"
      onChange={e => {
        const raw = e.target.value;
        setDraft(raw);
        if (raw === '') {
          const next = { ...step };
          delete next.stall_seconds;
          onUpdateStep(next);
          return;
        }
        if (!/^\d+$/.test(raw.trim())) return;
        const n = Number(raw.trim());
        if (!Number.isInteger(n) || n < 0) return;
        onUpdateStep({ ...step, stall_seconds: n });
      }}
      onBlur={() => setDraft(null)}
      className={className}
    />
  );
}

interface RuntimeConfigCardProps {
  step: PipelineStep;
  onUpdateStep: (next: PipelineStep) => void;
  readOnly?: boolean;
  scriptSupportsProgress?: boolean;
}

function RuntimeConfigCard({
  step,
  onUpdateStep,
  readOnly,
  scriptSupportsProgress,
}: RuntimeConfigCardProps) {
  const inputCls = cn('h-7 px-2 text-[12px]', PIPELINE_EDITOR.inputInline);
  // 0 与 null 两个非常规取值光看输入框读不出语义（0 像"零秒"，空像"没设"），
  // 各自的实际行为差 300 秒起步，所以显式把结论写在字段下面。
  const timeoutIsSpecial = step.timeout_seconds === 0 || step.timeout_seconds == null;
  const stall = step.stall_seconds;
  const timeoutZeroNeedsStall = step.timeout_seconds === 0 && (stall == null || stall < 1);
  const stallNeedsProgress = stall != null && stall > 0 && !scriptSupportsProgress;

  return (
    <Card>
      <CardHead>
        <span>执行配置</span>
      </CardHead>
      <CardBody>
        <div className="grid grid-cols-2 gap-1.5">
          <FieldGroup label="超时 (秒)">
            <TimeoutInput
              key={`timeout-${step.step_id}`}
              step={step}
              onUpdateStep={onUpdateStep}
              readOnly={readOnly}
              className={inputCls}
            />
          </FieldGroup>
          <FieldGroup label="停滞上限 (秒)">
            <StallInput
              key={`stall-${step.step_id}`}
              step={step}
              onUpdateStep={onUpdateStep}
              readOnly={readOnly}
              className={inputCls}
            />
          </FieldGroup>
          <FieldGroup label="重试次数">
            <input
              type="number"
              min={0}
              max={5}
              value={step.retry ?? 0}
              disabled={readOnly}
              onChange={e => {
                const raw = e.target.value;
                const n = parseInt(raw, 10);
                if (Number.isNaN(n)) return;
                const next = Math.min(5, Math.max(0, n));
                onUpdateStep({ ...step, retry: next });
              }}
              className={inputCls}
            />
          </FieldGroup>
        </div>

        {timeoutIsSpecial && (
          <div
            data-testid="step-timeout-hint"
            className={cn(
              'flex items-start gap-1.5 px-2 py-1.5 rounded-md text-[11px]',
              ALERT_BANNER.warning,
            )}
          >
            <AlertTriangle className="w-3.5 h-3.5 mt-0.5 shrink-0" />
            <span>
              超时 = <strong className="font-mono">{formatStepTimeout(step.timeout_seconds)}</strong>
              ：{stepTimeoutHint(step.timeout_seconds)}
              {step.timeout_seconds === 0 && (
                <>。必须同时配置停滞上限 ≥1 秒，且脚本声明 progress_stamps。</>
              )}
            </span>
          </div>
        )}

        {(timeoutZeroNeedsStall || stallNeedsProgress) && (
          <div
            data-testid="step-runtime-validation"
            className={cn(
              'flex items-start gap-1.5 px-2 py-1.5 rounded-md text-[11px]',
              ALERT_BANNER.warning,
            )}
          >
            <AlertTriangle className="w-3.5 h-3.5 mt-0.5 shrink-0" />
            <span>
              {timeoutZeroNeedsStall
                ? '超时=0（不限）时必须配置停滞上限 ≥1 秒。'
                : '停滞上限 >0 要求当前脚本版本已接入 PROGRESS（progress_stamps）。'}
            </span>
          </div>
        )}

        <div className="flex items-center justify-between py-1">
          <span className={cn('text-[11px] font-bold uppercase tracking-wide', TEXT.subtitle)}>启用步骤</span>
          <button
            type="button"
            disabled={readOnly}
            onClick={() => onUpdateStep({ ...step, enabled: !(step.enabled !== false) })}
            className={cn(
              'relative w-8 h-[18px] rounded-full transition',
              step.enabled !== false ? 'bg-success' : 'bg-muted-foreground/40',
              readOnly ? 'opacity-50 cursor-not-allowed' : 'cursor-pointer',
            )}
            aria-pressed={step.enabled !== false}
            aria-label={step.enabled !== false ? '禁用步骤' : '启用步骤'}
          >
            <span
              className={cn(
                'absolute top-0.5 left-0.5 w-3.5 h-3.5 rounded-full bg-background shadow transition-transform',
                step.enabled !== false ? 'translate-x-[14px]' : 'translate-x-0',
              )}
            />
          </button>
        </div>

        <Row label="step_id">
          <input
            type="text"
            value={step.step_id}
            disabled={readOnly}
            onChange={e => onUpdateStep({ ...step, step_id: e.target.value })}
            className={cn('max-w-[60%] h-7 px-2 text-[11px] font-mono', PIPELINE_EDITOR.inputInline)}
          />
        </Row>
      </CardBody>
    </Card>
  );
}

function Card({ children }: { children: React.ReactNode }) {
  return <div className={cn('min-w-0 overflow-hidden', PIPELINE_EDITOR.cardInner)}>{children}</div>;
}

function CardHead({ children }: { children: React.ReactNode }) {
  return <div className={PIPELINE_EDITOR.cardHead}>{children}</div>;
}

function CardBody({ children }: { children: React.ReactNode }) {
  return <div className="px-2.5 py-2 grid min-w-0 gap-1.5 [&>*]:min-w-0">{children}</div>;
}

function Row({
  label,
  helpLabel,
  meaning,
  children,
  align,
}: {
  label: string;
  helpLabel?: string;
  meaning?: string;
  children: React.ReactNode;
  align?: 'start';
}) {
  return (
    <div
      className={cn(
        'flex justify-between text-[11px] gap-2.5',
        align === 'start' ? 'items-start' : 'items-center',
      )}
    >
      <span className={cn('inline-flex items-center gap-1 whitespace-nowrap', TEXT.subtitle)}>
        {label}
        {meaning ? <MeaningHelpTooltip label={helpLabel ?? label} meaning={meaning} /> : null}
      </span>
      <div className={cn('text-right text-[12px] font-medium flex-1 flex justify-end items-center gap-1.5', TEXT.body)}>
        {children}
      </div>
    </div>
  );
}

function FieldGroup({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="grid gap-1">
      <span className={cn('text-[11px] font-bold tracking-wide', TEXT.subtitle)}>{label}</span>
      {children}
    </div>
  );
}
