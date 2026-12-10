import { useState } from 'react';
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, within } from '@testing-library/react';
import PlanCanvas from './PlanCanvas';
import type {
  DraftPrestepChange,
  ParameterProjection,
  PipelineDef,
  PipelineStep,
  PlanContractWarning,
  ScriptEntry,
  Specialty,
} from '@/utils/api/types';

// PlanCanvas 是纯受控组件：所有编辑都以「新 lifecycle 对象」回吐给父级。
// 断言因此打在 onLifecycleChange 的入参上，而不是 DOM 顺序 —— DOM 只能证明
// 渲染了什么，证明不了写回父级的形状（patrol 键删没删、copy 号撞没撞）。

function makeStep(overrides: Partial<PipelineStep> & { step_id: string }): PipelineStep {
  return {
    action: `script:${overrides.step_id}`,
    version: '1.0',
    params: {},
    timeout_seconds: 30,
    retry: 0,
    enabled: true,
    ...overrides,
  };
}

function makeScript(overrides: Partial<ScriptEntry> & { name: string }): ScriptEntry {
  return {
    id: 1,
    script_type: 'python',
    version: '1.0',
    nfs_path: `/scripts/${overrides.name}/v1.0`,
    content_sha256: 'sha',
    param_schema: {},
    default_params: {},
    is_active: true,
    ...overrides,
  };
}

const SCRIPTS: ScriptEntry[] = [
  makeScript({ id: 1, name: 'retired_one', is_active: false }),
  makeScript({ id: 2, name: 'chosen_one', version: '2.3' }),
  makeScript({ id: 3, name: 'other_one', version: '9.9' }),
];

const BASE_LIFECYCLE: PipelineDef = {
  lifecycle: {
    init: [makeStep({ step_id: 'init_a' }), makeStep({ step_id: 'init_b' })],
    patrol: {
      // 刻意与 Harness 传入的 patrolIntervalSeconds(120) 取不同值：副标题读的是 prop，
      // 两边同值的话组件读错了源也照样绿。
      interval_seconds: 999,
      steps: [makeStep({ step_id: 'patrol_a' })],
    },
    teardown: [makeStep({ step_id: 'td_a' })],
  },
};

/**
 * 契约里 step.timeout_seconds 是 **required integer / minimum 0**
 * （`backend/schemas/pipeline_schema.json` §step），null 不合法 ——「不限」编码为 0。
 * 但 StepRow 对 null 有兜底渲染，覆盖的是 schema 收紧前落库的老 Plan（pipeline_def
 * 是 JSONB，历史行不会被回填）。这里用一次断言构造那种老数据。
 *
 * 不要据此把 types.ts 放宽成 `number | null`：编辑器一旦能产出 null，
 * 保存时会被后端 schema 直接拒收。
 */
const LEGACY_NULL_TIMEOUT = null as unknown as number;

interface HarnessProps {
  lifecycle?: PipelineDef;
  scripts?: ScriptEntry[];
  readOnly?: boolean;
  nextPlanName?: string | null;
  isCurrentEditing?: boolean;
  initialSelected?: string | null;
  onLifecycleChange?: (next: PipelineDef) => void;
  onSelectStep?: (key: string | null) => void;
  onPatrolIntervalChange?: (next: number | null) => void;
  onTimeoutChange?: (next: number | null) => void;
  suiteName?: string;
  onSuiteNameChange?: (next: string) => void;
  specialtyKey?: string;
  specialties?: Specialty[];
  contractWarnings?: PlanContractWarning[];
  syncingPresteps?: boolean;
  onSyncStandardPresteps?: () => void;
  lastPrestepSyncChanges?: DraftPrestepChange[] | null;
  onDismissPrestepSync?: () => void;
}

/** 把受控 props 接回本地 state，让多步交互（改完再点）能像真页面一样连续。 */
function Harness({
  lifecycle: initialLifecycle = BASE_LIFECYCLE,
  scripts = SCRIPTS,
  readOnly,
  nextPlanName = null,
  isCurrentEditing = false,
  initialSelected = null,
  onLifecycleChange,
  onSelectStep,
  onPatrolIntervalChange,
  onTimeoutChange,
  suiteName,
  onSuiteNameChange,
  specialtyKey,
  specialties,
  contractWarnings,
  syncingPresteps,
  onSyncStandardPresteps,
  lastPrestepSyncChanges,
  onDismissPrestepSync,
}: HarnessProps) {
  const [lifecycle, setLifecycle] = useState(initialLifecycle);
  const [selected, setSelected] = useState<string | null>(initialSelected);
  const [planName, setPlanName] = useState('冒烟计划');
  const [description, setDescription] = useState('');
  const [patrolInterval, setPatrolInterval] = useState<number | null>(120);
  const [timeout, setTimeoutSeconds] = useState<number | null>(3600);

  return (
    <PlanCanvas
      projection={{ layer: 'L1', context: { read_at: '', authority: '测试服务端' }, steps: [],
        plan_settings: [{ path: ['timeout_seconds'], label: '巡检时长', meaning: '各设备 init 完成后开始计时，轮前到点则正常完成，然后再 teardown。没有 patrol 时不适用。', fallback_chain: '未设：不限。没有环境变量回落。', value: timeout, state: 'explicit', sensitive: false, is_set: true },
          { path: ['patrol_interval_seconds'], label: '巡检间隔', meaning: '轮间等待', state: 'explicit', value: patrolInterval, sensitive: false, is_set: true }],
        watcher_policy: { note: '', items: [] }, dispatch_decisions: [], safe_debug: { steps: [], plan_settings: {}, watcher_policy: {} },
      } as ParameterProjection}
      planName={planName}
      onPlanNameChange={setPlanName}
      description={description}
      onDescriptionChange={setDescription}
      patrolIntervalSeconds={patrolInterval}
      onPatrolIntervalChange={(n) => {
        onPatrolIntervalChange?.(n);
        setPatrolInterval(n);
      }}
      timeoutSeconds={timeout}
      onTimeoutChange={(n) => {
        onTimeoutChange?.(n);
        setTimeoutSeconds(n);
      }}
      suiteName={suiteName}
      onSuiteNameChange={onSuiteNameChange}
      specialtyKey={specialtyKey}
      specialties={specialties}
      contractWarnings={contractWarnings}
      syncingPresteps={syncingPresteps}
      onSyncStandardPresteps={onSyncStandardPresteps}
      lastPrestepSyncChanges={lastPrestepSyncChanges}
      onDismissPrestepSync={onDismissPrestepSync}
      nextPlanName={nextPlanName}
      isCurrentEditing={isCurrentEditing}
      lifecycle={lifecycle}
      onLifecycleChange={(next) => {
        onLifecycleChange?.(next);
        setLifecycle(next);
      }}
      selectedStepKey={selected}
      onSelectStep={(key) => {
        onSelectStep?.(key);
        setSelected(key);
      }}
      scripts={scripts}
      readOnly={readOnly}
    />
  );
}

/**
 * 步骤行没有 testid，靠脚本名定位到最近的 role="button" 容器。
 * 副本与原步骤同名，nth 用来区分（默认取第一行）。
 */
function rowOf(scriptName: string, nth = 0): HTMLElement {
  const el = screen.getAllByText(scriptName)[nth]?.closest('[role="button"]');
  if (!el) throw new Error(`step row not found: ${scriptName}#${nth}`);
  return el as HTMLElement;
}

function lastLifecycle(spy: ReturnType<typeof vi.fn>): PipelineDef {
  return spy.mock.calls[spy.mock.calls.length - 1][0] as PipelineDef;
}

describe('PlanCanvas', () => {
  describe('页眉巡检间隔/时长整数校验（#3653 U6 C2）', () => {
    it('接受正整数 1；空清空为 null；拒绝 0/小数/负值且不截断', () => {
      const onPatrol = vi.fn();
      const onTimeout = vi.fn();
      render(
        <Harness onPatrolIntervalChange={onPatrol} onTimeoutChange={onTimeout} />,
      );
      const patrolInput = screen.getByTestId('plan-header-patrol-interval');
      const timeoutInput = screen.getByTestId('plan-header-timeout');

      fireEvent.change(patrolInput, { target: { value: '1' } });
      expect(onPatrol).toHaveBeenLastCalledWith(1);

      onPatrol.mockClear();
      fireEvent.change(patrolInput, { target: { value: '' } });
      expect(onPatrol).toHaveBeenLastCalledWith(null);

      onPatrol.mockClear();
      fireEvent.change(patrolInput, { target: { value: '0' } });
      expect(onPatrol).not.toHaveBeenCalled();

      fireEvent.change(patrolInput, { target: { value: '1.5' } });
      expect(onPatrol).not.toHaveBeenCalled();

      fireEvent.change(patrolInput, { target: { value: '-2' } });
      expect(onPatrol).not.toHaveBeenCalled();

      onTimeout.mockClear();
      fireEvent.change(timeoutInput, { target: { value: '1' } });
      expect(onTimeout).toHaveBeenLastCalledWith(1);

      onTimeout.mockClear();
      fireEvent.change(timeoutInput, { target: { value: '' } });
      expect(onTimeout).toHaveBeenLastCalledWith(null);

      onTimeout.mockClear();
      fireEvent.change(timeoutInput, { target: { value: '0' } });
      expect(onTimeout).not.toHaveBeenCalled();
      fireEvent.change(timeoutInput, { target: { value: '2.5' } });
      expect(onTimeout).not.toHaveBeenCalled();
      fireEvent.change(timeoutInput, { target: { value: '-1' } });
      expect(onTimeout).not.toHaveBeenCalled();
    });
  });

  describe('归属 / 套件元数据（#405 / #430）', () => {
    it('渲染套件下拉并用 suite_name 回写', () => {
      const onSuiteNameChange = vi.fn();
      render(
        <PlanCanvas
          planName="p"
          onPlanNameChange={() => {}}
          description=""
          onDescriptionChange={() => {}}
          patrolIntervalSeconds={null}
          onPatrolIntervalChange={() => {}}
          timeoutSeconds={null}
          onTimeoutChange={() => {}}
          nextPlanName={null}
          isCurrentEditing
          lifecycle={{ lifecycle: { init: [], teardown: [] } }}
          onLifecycleChange={() => {}}
          selectedStepKey={null}
          onSelectStep={() => {}}
          scripts={[]}
          suiteName=""
          onSuiteNameChange={onSuiteNameChange}
          suites={[
            {
              id: 1,
              name: 'mtbf-default',
              display_name: 'MTBF Default',
              case_count: 3,
              enabled_case_count: 3,
              is_active: true,
              export_stale: false,
              created_at: '2026-01-01T00:00:00Z',
              updated_at: '2026-01-01T00:00:00Z',
            },
          ]}
        />,
      );

      const select = screen.getByTestId('plan-suite-select') as HTMLSelectElement;
      expect(select.value).toBe('');
      fireEvent.change(select, { target: { value: 'mtbf-default' } });
      expect(onSuiteNameChange).toHaveBeenCalledWith('mtbf-default');
    });
  });

  describe('渲染', () => {
    it('三个 phase 各自带标题与步骤计数', () => {
      render(<Harness />);
      expect(screen.getByText('Init')).toBeInTheDocument();
      expect(screen.getByText('Patrol')).toBeInTheDocument();
      expect(screen.getByText('Teardown')).toBeInTheDocument();
      expect(screen.getByText('一次性初始化 · 2 Steps')).toBeInTheDocument();
      // patrol 副标题用的是 props 上的间隔，不是 lifecycle.patrol.interval_seconds(999)
      expect(screen.getByText('↻ 每 120s 循环 · 1 Step')).toBeInTheDocument();
      expect(screen.getByText('收尾清理 · 1 Step')).toBeInTheDocument();
    });

    it('总步骤数把 patrol.steps 一起算进去', () => {
      render(<Harness />);
      const meta = screen.getByText('总步骤').parentElement!;
      expect(within(meta).getByText('4')).toBeInTheDocument();
    });

    it('单数步骤用 Step、复数用 Steps', () => {
      render(
        <Harness
          lifecycle={{ lifecycle: { init: [makeStep({ step_id: 'only' })], teardown: [] } }}
        />,
      );
      expect(screen.getByText('一次性初始化 · 1 Step')).toBeInTheDocument();
      expect(screen.getByText('收尾清理 · 0 Steps')).toBeInTheDocument();
    });

    it('step 行剥掉 script: 前缀、归一化 v 前缀、标注禁用与缺省超时', () => {
      render(
        <Harness
          lifecycle={{
            lifecycle: {
              init: [
                makeStep({
                  step_id: 'x',
                  action: 'script:install_apk',
                  version: 'v3.1',
                  enabled: false,
                  timeout_seconds: LEGACY_NULL_TIMEOUT,
                }),
              ],
              teardown: [],
            },
          }}
        />,
      );
      const row = rowOf('install_apk');
      // 标题只显示脚本名，原始 action 仍在副行保留
      expect(within(row).getByText('script:install_apk')).toBeInTheDocument();
      // version 已带 v 时不再重复成 vv3.1
      expect(within(row).getByText('v3.1')).toBeInTheDocument();
      expect(within(row).getByText('已禁用')).toBeInTheDocument();
      // 缺省 ≠ 不限：引擎会回落到 300s，显示成 ∞ 是读反了
      expect(within(row).getByText('默认')).toBeInTheDocument();
      expect(within(row).queryByText('∞')).not.toBeInTheDocument();
    });

    it('超时 0 显示为 ∞（契约里 0 = 不限）', () => {
      render(
        <Harness
          lifecycle={{
            lifecycle: {
              init: [makeStep({ step_id: 'x', action: 'script:soak', timeout_seconds: 0 })],
              teardown: [],
            },
          }}
        />,
      );
      const row = rowOf('soak');
      expect(within(row).getByText('∞')).toBeInTheDocument();
      expect(within(row).queryByText('0s')).not.toBeInTheDocument();
    });

    it('正数超时按秒展示', () => {
      render(
        <Harness
          lifecycle={{
            lifecycle: {
              init: [makeStep({ step_id: 'x', action: 'script:soak', timeout_seconds: 600 })],
              teardown: [],
            },
          }}
        />,
      );
      expect(within(rowOf('soak')).getByText('600s')).toBeInTheDocument();
    });

    it('nextPlanName 存在时展示链式提示，isCurrentEditing 展示当前编辑徽标', () => {
      render(<Harness nextPlanName="回归计划" isCurrentEditing />);
      expect(screen.getByText('回归计划')).toBeInTheDocument();
      expect(screen.getByText('当前编辑')).toBeInTheDocument();
    });

    it('无链式 Plan 且非当前编辑时不渲染这两块', () => {
      render(<Harness />);
      expect(screen.queryByText('当前编辑')).not.toBeInTheDocument();
      expect(screen.queryByText(/自动执行/)).not.toBeInTheDocument();
    });
  });

  describe('添加步骤', () => {
    it('追加到末尾并选中新步骤，脚本取第一个 is_active 的', () => {
      const onLifecycleChange = vi.fn();
      const onSelectStep = vi.fn();
      render(<Harness onLifecycleChange={onLifecycleChange} onSelectStep={onSelectStep} />);

      fireEvent.click(screen.getByText('+ 添加 Init 步骤'));

      const init = lastLifecycle(onLifecycleChange).lifecycle.init;
      expect(init).toHaveLength(3);
      // 跳过 is_active=false 的 retired_one
      expect(init[2].action).toBe('script:chosen_one');
      expect(init[2].version).toBe('2.3');
      expect(init[2].timeout_seconds).toBe(30);
      expect(init[2].enabled).toBe(true);
      expect(onSelectStep).toHaveBeenCalledWith(init[2].step_id);
    });

    it('脚本目录为空时留下占位 action，交给 Inspector 补全', () => {
      const onLifecycleChange = vi.fn();
      render(<Harness scripts={[]} onLifecycleChange={onLifecycleChange} />);

      fireEvent.click(screen.getByText('+ 添加 Teardown 步骤'));

      const teardown = lastLifecycle(onLifecycleChange).lifecycle.teardown;
      expect(teardown[teardown.length - 1].action).toBe('script:');
      expect(teardown[teardown.length - 1].version).toBe('');
    });

    it('往空的 patrol 里加步骤会补出默认 60s 间隔', () => {
      const onLifecycleChange = vi.fn();
      render(
        <Harness
          lifecycle={{ lifecycle: { init: [], teardown: [] } }}
          onLifecycleChange={onLifecycleChange}
        />,
      );

      fireEvent.click(screen.getByText('+ 添加 Patrol 步骤'));

      const patrol = lastLifecycle(onLifecycleChange).lifecycle.patrol;
      expect(patrol?.interval_seconds).toBe(60);
      expect(patrol?.steps).toHaveLength(1);
    });

    it('已有 patrol 时保留 lifecycle 里的原间隔，不被 prop 覆盖', () => {
      const onLifecycleChange = vi.fn();
      render(<Harness onLifecycleChange={onLifecycleChange} />);

      fireEvent.click(screen.getByText('+ 添加 Patrol 步骤'));

      expect(lastLifecycle(onLifecycleChange).lifecycle.patrol?.interval_seconds).toBe(999);
    });
  });

  describe('移动步骤', () => {
    it('上移与相邻步骤交换', () => {
      const onLifecycleChange = vi.fn();
      render(<Harness onLifecycleChange={onLifecycleChange} />);

      fireEvent.click(within(rowOf('init_b')).getByLabelText('上移'));

      expect(lastLifecycle(onLifecycleChange).lifecycle.init.map((s) => s.step_id)).toEqual([
        'init_b',
        'init_a',
      ]);
    });

    it('下移与相邻步骤交换', () => {
      const onLifecycleChange = vi.fn();
      render(<Harness onLifecycleChange={onLifecycleChange} />);

      fireEvent.click(within(rowOf('init_a')).getByLabelText('下移'));

      expect(lastLifecycle(onLifecycleChange).lifecycle.init.map((s) => s.step_id)).toEqual([
        'init_b',
        'init_a',
      ]);
    });

    it('首尾步骤的越界方向按钮被禁用', () => {
      render(<Harness />);
      expect(within(rowOf('init_a')).getByLabelText('上移')).toBeDisabled();
      expect(within(rowOf('init_b')).getByLabelText('下移')).toBeDisabled();
      // 单步骤 phase 两个方向都禁用
      expect(within(rowOf('td_a')).getByLabelText('上移')).toBeDisabled();
      expect(within(rowOf('td_a')).getByLabelText('下移')).toBeDisabled();
    });
  });

  describe('复制步骤', () => {
    it('副本插在原步骤之后并被选中', () => {
      const onLifecycleChange = vi.fn();
      const onSelectStep = vi.fn();
      render(<Harness onLifecycleChange={onLifecycleChange} onSelectStep={onSelectStep} />);

      fireEvent.click(within(rowOf('init_a')).getByLabelText('复制'));

      expect(lastLifecycle(onLifecycleChange).lifecycle.init.map((s) => s.step_id)).toEqual([
        'init_a',
        'init_a_copy_1',
        'init_b',
      ]);
      expect(onSelectStep).toHaveBeenCalledWith('init_a_copy_1');
    });

    it('副本沿用原步骤的全部字段', () => {
      const onLifecycleChange = vi.fn();
      render(
        <Harness
          lifecycle={{
            lifecycle: {
              init: [
                makeStep({
                  step_id: 'src',
                  action: 'script:reboot',
                  version: '4.2',
                  params: { mode: 'fast' },
                  timeout_seconds: 900,
                  retry: 3,
                  enabled: false,
                }),
              ],
              teardown: [],
            },
          }}
          onLifecycleChange={onLifecycleChange}
        />,
      );

      fireEvent.click(within(rowOf('reboot')).getByLabelText('复制'));

      const copy = lastLifecycle(onLifecycleChange).lifecycle.init[1];
      expect(copy).toEqual({
        step_id: 'src_copy_1',
        action: 'script:reboot',
        version: '4.2',
        params: { mode: 'fast' },
        timeout_seconds: 900,
        retry: 3,
        enabled: false,
      });
    });

    it('副本号跨 phase 递增，不与其它 phase 的既有 ID 相撞', () => {
      const onLifecycleChange = vi.fn();
      render(
        <Harness
          lifecycle={{
            lifecycle: {
              init: [makeStep({ step_id: 'shared', action: 'script:shared' })],
              // 占位副本落在另一个 phase：只扫本 phase 的实现会在这里撞 ID
              teardown: [makeStep({ step_id: 'shared_copy_1', action: 'script:placeholder' })],
            },
          }}
          onLifecycleChange={onLifecycleChange}
        />,
      );

      fireEvent.click(within(rowOf('shared')).getByLabelText('复制'));

      expect(lastLifecycle(onLifecycleChange).lifecycle.init[1].step_id).toBe('shared_copy_2');
    });

    it('连续复制时副本号继续递增', () => {
      const onLifecycleChange = vi.fn();
      render(
        <Harness
          lifecycle={{
            lifecycle: {
              init: [makeStep({ step_id: 'base', action: 'script:base' })],
              teardown: [],
            },
          }}
          onLifecycleChange={onLifecycleChange}
        />,
      );

      fireEvent.click(within(rowOf('base')).getByLabelText('复制'));
      fireEvent.click(within(rowOf('base')).getByLabelText('复制'));

      expect(lastLifecycle(onLifecycleChange).lifecycle.init.map((s) => s.step_id)).toEqual([
        'base',
        'base_copy_2',
        'base_copy_1',
      ]);
    });
  });

  describe('删除步骤', () => {
    it('删除未选中的步骤不影响当前选中项', () => {
      const onLifecycleChange = vi.fn();
      const onSelectStep = vi.fn();
      render(
        <Harness
          initialSelected="init_a"
          onLifecycleChange={onLifecycleChange}
          onSelectStep={onSelectStep}
        />,
      );

      fireEvent.click(within(rowOf('init_b')).getByLabelText('删除'));

      expect(lastLifecycle(onLifecycleChange).lifecycle.init.map((s) => s.step_id)).toEqual([
        'init_a',
      ]);
      expect(onSelectStep).not.toHaveBeenCalled();
    });

    it('删除当前选中的步骤会清空选中，避免 Inspector 指向幽灵步骤', () => {
      const onSelectStep = vi.fn();
      render(<Harness initialSelected="init_a" onSelectStep={onSelectStep} />);

      fireEvent.click(within(rowOf('init_a')).getByLabelText('删除'));

      expect(onSelectStep).toHaveBeenCalledWith(null);
    });

    it('删掉最后一个 patrol 步骤会摘掉整个 patrol 键', () => {
      const onLifecycleChange = vi.fn();
      render(<Harness onLifecycleChange={onLifecycleChange} />);

      fireEvent.click(within(rowOf('patrol_a')).getByLabelText('删除'));

      // 后端 pipeline schema 只认「有 patrol 就必须有 steps」，留空对象会 422
      expect(lastLifecycle(onLifecycleChange).lifecycle).not.toHaveProperty('patrol');
    });
  });

  describe('选中', () => {
    it('点击步骤行选中它', () => {
      const onSelectStep = vi.fn();
      render(<Harness onSelectStep={onSelectStep} />);

      fireEvent.click(rowOf('init_b'));

      expect(onSelectStep).toHaveBeenCalledWith('init_b');
    });

    it('Enter / 空格键盘选中', () => {
      const onSelectStep = vi.fn();
      render(<Harness onSelectStep={onSelectStep} />);

      fireEvent.keyDown(rowOf('init_a'), { key: 'Enter' });
      fireEvent.keyDown(rowOf('init_b'), { key: ' ' });

      expect(onSelectStep).toHaveBeenNthCalledWith(1, 'init_a');
      expect(onSelectStep).toHaveBeenNthCalledWith(2, 'init_b');
    });

    it('点击行内操作按钮不会顺带触发选中', () => {
      const onSelectStep = vi.fn();
      render(<Harness onSelectStep={onSelectStep} />);

      fireEvent.click(within(rowOf('init_a')).getByLabelText('下移'));

      expect(onSelectStep).not.toHaveBeenCalled();
    });
  });

  describe('meta 输入', () => {
    it('patrol 间隔留空视为不开启', () => {
      const onPatrolIntervalChange = vi.fn();
      render(<Harness onPatrolIntervalChange={onPatrolIntervalChange} />);

      const input = screen.getByPlaceholderText('不开启');
      fireEvent.change(input, { target: { value: '' } });

      expect(onPatrolIntervalChange).toHaveBeenCalledWith(null);
    });

    it('patrol 间隔允许 ≥1 的整数（#3653 §3.4）', () => {
      const onPatrolIntervalChange = vi.fn();
      render(<Harness onPatrolIntervalChange={onPatrolIntervalChange} />);

      fireEvent.change(screen.getByPlaceholderText('不开启'), { target: { value: '3' } });

      expect(onPatrolIntervalChange).toHaveBeenCalledWith(3);
    });

    it('patrol 间隔填 0/小数拒绝截断；仅空串清空为 null（#3653 U6 C2）', () => {
      const onPatrolIntervalChange = vi.fn();
      render(<Harness onPatrolIntervalChange={onPatrolIntervalChange} />);

      fireEvent.change(screen.getByPlaceholderText('不开启'), { target: { value: '0' } });
      expect(onPatrolIntervalChange).not.toHaveBeenCalled();

      fireEvent.change(screen.getByPlaceholderText('不开启'), { target: { value: '1.5' } });
      expect(onPatrolIntervalChange).not.toHaveBeenCalled();

      fireEvent.change(screen.getByPlaceholderText('不开启'), { target: { value: '' } });
      expect(onPatrolIntervalChange).toHaveBeenCalledWith(null);
    });

    it('巡检时长：正数原样；空→null；0/小数/负值拒绝截断（与 Editor 一致）', () => {
      const onTimeoutChange = vi.fn();
      render(<Harness onTimeoutChange={onTimeoutChange} />);
      const input = screen.getByLabelText('巡检时长');
      expect(input).toHaveValue('3600');

      fireEvent.change(input, { target: { value: '-5' } });
      expect(onTimeoutChange).not.toHaveBeenCalled();

      fireEvent.change(input, { target: { value: '7200' } });
      expect(onTimeoutChange).toHaveBeenLastCalledWith(7200);

      onTimeoutChange.mockClear();
      fireEvent.change(input, { target: { value: '0' } });
      expect(onTimeoutChange).not.toHaveBeenCalled();

      fireEvent.change(input, { target: { value: '2.5' } });
      expect(onTimeoutChange).not.toHaveBeenCalled();

      fireEvent.change(input, { target: { value: '' } });
      expect(onTimeoutChange).toHaveBeenLastCalledWith(null);
    });

    it('巡检时长不再叫「全局超时」，说明行写明自 init 完成起计、到点算成功', () => {
      render(<Harness />);
      expect(screen.queryByText('全局超时')).not.toBeInTheDocument();
      const summary = screen.getByTestId('plan-patrol-duration-summary');
      expect(summary).toHaveTextContent('各设备 init 完成后开始计时，轮前到点则正常完成，然后再 teardown。');
      expect(screen.getByLabelText('巡检时长')).toHaveAttribute('aria-describedby', summary.id);

      fireEvent.change(screen.getByLabelText('巡检时长'), { target: { value: '' } });
      expect(summary).toHaveTextContent('未设：不限。没有环境变量回落。');
    });

    it('没有启用的巡检步骤时说明巡检时长不生效', () => {
      const noPatrol: PipelineDef = {
        lifecycle: {
          init: [makeStep({ step_id: 'init_a' })],
          patrol: { interval_seconds: 60, steps: [makeStep({ step_id: 'patrol_off', enabled: false })] },
          teardown: [],
        },
      };
      render(<Harness lifecycle={noPatrol} />);
      expect(screen.getByTestId('plan-patrol-duration-summary')).toHaveTextContent(
        '没有 patrol 时不适用。',
      );
    });
  });

  describe('只读模式', () => {
    it('不渲染任何添加按钮', () => {
      render(<Harness readOnly />);
      expect(screen.queryByText(/\+ 添加/)).not.toBeInTheDocument();
    });

    it('行内操作按钮全部禁用', () => {
      render(<Harness readOnly />);
      const row = within(rowOf('init_a'));
      for (const label of ['上移', '下移', '复制', '删除']) {
        expect(row.getByLabelText(label)).toBeDisabled();
      }
    });

    it('名称与 meta 输入不可编辑', () => {
      render(<Harness readOnly />);
      expect(screen.getByDisplayValue('冒烟计划')).toHaveAttribute('readonly');
      expect(screen.getByPlaceholderText('Plan 描述（可选）')).toHaveAttribute('readonly');
      expect(screen.getByPlaceholderText('不开启')).toBeDisabled();
      expect(screen.getByPlaceholderText('不限')).toBeDisabled();
    });

    it('仍可点击步骤查看详情', () => {
      const onSelectStep = vi.fn();
      render(<Harness readOnly onSelectStep={onSelectStep} />);

      fireEvent.click(rowOf('init_b'));

      expect(onSelectStep).toHaveBeenCalledWith('init_b');
    });
  });

  describe('MTBF 套件绑定提示 (#4182)', () => {
    const mtbfLifecycle: PipelineDef = {
      lifecycle: {
        init: [
          { step_id: 'mtbf_setup', action: 'script:mtbf_setup', version: '1.4.2', params: {}, timeout_seconds: 900, retry: 1, enabled: true },
        ],
        teardown: [],
      },
    };

    it('包含 MTBF 步骤且未绑定套件时展示提醒', () => {
      render(<Harness lifecycle={mtbfLifecycle} suiteName="" onSuiteNameChange={vi.fn()} />);
      expect(screen.getByTestId('mtbf-suite-required-notice')).toBeInTheDocument();
    });

    it('已绑定套件后隐藏提醒', () => {
      render(<Harness lifecycle={mtbfLifecycle} suiteName="MTBF-legacy" onSuiteNameChange={vi.fn()} />);
      expect(screen.queryByTestId('mtbf-suite-required-notice')).not.toBeInTheDocument();
    });
  });

  describe('B19 W2-U3: Init 标准前置默认收起、软契约提示与一键补齐', () => {
    const SPECIALTIES: Specialty[] = [
      {
        key: 'monkey',
        display_name: 'MONKEY',
        sort_order: 3,
        contract: {
          offline_expected: false,
          default_abnormal_offline_seconds: 1800,
          requires_standard_presteps: true,
          default_template: 'monkey',
          standard_presteps: [
            {
              stage: 'init',
              script_name: 'check_device',
              recommended_min_version: '1.0.2',
              default_timeout_seconds: 180,
              default_retry: 1,
              default_params: {},
            },
            {
              stage: 'init',
              script_name: 'log_prepare',
              recommended_min_version: '1.2.0',
              default_timeout_seconds: 120,
              default_retry: 1,
              default_params: {},
            },
          ],
        },
      },
      {
        key: 'flash',
        display_name: '刷机',
        sort_order: 7,
        contract: {
          offline_expected: true,
          default_abnormal_offline_seconds: 0,
          requires_standard_presteps: false,
          default_template: 'flash_unisoc',
          standard_presteps: [],
        },
      },
    ];

    const splitLifecycle: PipelineDef = {
      lifecycle: {
        init: [
          makeStep({ step_id: 's_check', action: 'script:check_device', version: '1.0.2' }),
          makeStep({ step_id: 's_clean', action: 'script:clean_env', version: '1.0.0' }),
          makeStep({ step_id: 's_log', action: 'script:log_prepare', version: '1.2.0' }),
          makeStep({ step_id: 's_monkey', action: 'script:monkey_launch', version: '5.2.0' }),
        ],
        teardown: [],
      },
    };

    it('稳定性专项将 Init 拆为默认收起的标准前置与核心步骤，并保持真实执行顺序索引', () => {
      const onLifecycleChange = vi.fn();
      render(
        <Harness
          lifecycle={splitLifecycle}
          specialtyKey="monkey"
          specialties={SPECIALTIES}
          onLifecycleChange={onLifecycleChange}
        />,
      );

      const standardSection = screen.getByTestId('standard-presteps-section');
      const coreSection = screen.getByTestId('core-init-steps-section');

      // 默认收起：核心步骤可见，标准前置行未渲染（仅展示摘要）
      expect(screen.getByTestId('toggle-standard-presteps-btn')).toHaveAttribute('aria-expanded', 'false');
      expect(standardSection).toHaveTextContent('check_device@1.0.2 · log_prepare@1.2.0');
      expect(within(standardSection).queryByText('script:check_device')).not.toBeInTheDocument();
      expect(within(coreSection).getByText('script:clean_env')).toBeInTheDocument();
      expect(within(coreSection).getByText('script:monkey_launch')).toBeInTheDocument();

      // 展开后可见标准前置行，且上移 log_prepare（真实索引 2）与 clean_env（索引 1）交换
      fireEvent.click(screen.getByTestId('toggle-standard-presteps-btn'));
      expect(screen.getByTestId('toggle-standard-presteps-btn')).toHaveAttribute('aria-expanded', 'true');
      expect(within(standardSection).getByText('script:log_prepare')).toBeInTheDocument();

      fireEvent.click(within(rowOf('log_prepare')).getByLabelText('上移'));
      expect(lastLifecycle(onLifecycleChange).lifecycle.init.map((s) => s.step_id)).toEqual([
        's_check',
        's_log',
        's_clean',
        's_monkey',
      ]);
    });

    it('选中标准前置步骤时自动展开收起区块', () => {
      render(
        <Harness
          lifecycle={splitLifecycle}
          specialtyKey="monkey"
          specialties={SPECIALTIES}
          initialSelected="s_check"
        />,
      );
      expect(screen.getByTestId('toggle-standard-presteps-btn')).toHaveAttribute('aria-expanded', 'true');
      expect(within(screen.getByTestId('standard-presteps-section')).getByText('script:check_device')).toBeInTheDocument();
    });

    it('flash 等免标准前置专项保持平铺 Init 渲染，不渲染标准前置折叠区', () => {
      render(
        <Harness
          lifecycle={splitLifecycle}
          specialtyKey="flash"
          specialties={SPECIALTIES}
          onSyncStandardPresteps={vi.fn()}
        />,
      );
      expect(screen.queryByTestId('standard-presteps-section')).not.toBeInTheDocument();
      expect(screen.queryByTestId('core-init-steps-section')).not.toBeInTheDocument();
      expect(screen.getByText('script:check_device')).toBeInTheDocument();
    });

    it('展示非阻断软契约提示、触发一键补齐回调并展示草稿变更摘要', () => {
      const onSync = vi.fn();
      const onDismiss = vi.fn();
      render(
        <Harness
          lifecycle={splitLifecycle}
          specialtyKey="monkey"
          specialties={SPECIALTIES}
          contractWarnings={[
            {
              code: 'missing_standard_prestep',
              severity: 'warning',
              script_name: 'sync_device_time',
              stage: 'init',
              recommended_min_version: '1.0.1',
              message: '稳定性专项「MONKEY」建议配置 sync_device_time（推荐 >= 1.0.1）',
            },
          ]}
          onSyncStandardPresteps={onSync}
          lastPrestepSyncChanges={[
            {
              action: 'added',
              script_name: 'sync_device_time',
              step_key: 'sync_device_time',
              from_version: null,
              to_version: '1.0.1',
              reason: '补齐缺失的标准前置步骤 sync_device_time@1.0.1',
            },
          ]}
          onDismissPrestepSync={onDismiss}
        />,
      );

      const banner = screen.getByTestId('plan-contract-warnings');
      expect(banner).toHaveTextContent('不阻断保存');
      expect(banner).toHaveTextContent('sync_device_time');

      fireEvent.click(screen.getByTestId('sync-standard-presteps-btn'));
      expect(onSync).toHaveBeenCalledTimes(1);

      const diffBanner = screen.getByTestId('prestep-sync-changes-banner');
      expect(diffBanner).toHaveTextContent('新增');
      expect(diffBanner).toHaveTextContent('零数据库写入');
      fireEvent.click(screen.getByTestId('dismiss-prestep-sync-btn'));
      expect(onDismiss).toHaveBeenCalledTimes(1);
    });
  });
});
