import { useState } from 'react';
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { mergeDraftParameters } from '@/components/parameters/draftParameterMerge';
import PlanStepInspector from './PlanStepInspector';
import type { PipelinePhase, PipelineStep, ScriptEntry, ParameterProjection } from '@/utils/api/types';

// Inspector 是受控组件：每次编辑都整体回吐 PipelineStep。
// 断言主要打在 onUpdateStep 的入参上——参数表单的核心语义（三层取值、等于
// 默认值就删键）只在回吐的 params 里看得见，DOM 上看不出来。

function makeStep(overrides: Partial<PipelineStep> = {}): PipelineStep {
  return {
    step_id: 'init_1',
    action: 'script:install_apk',
    version: '2.0',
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
    category: 'setup',
    version: '1.0',
    nfs_path: `/scripts/${overrides.name}`,
    content_sha256: 'sha',
    param_schema: {},
    default_params: {},
    is_active: true,
    ...overrides,
  };
}

const INSTALL_V2 = makeScript({
  id: 1,
  name: 'install_apk',
  version: '2.0',
  category: 'setup',
  param_schema: {
    // 故意把 required 项放在非首位，验证排序把它提前
    retries: { type: 'integer', minimum: 0, default: 2 },
    package: { type: 'string', required: true, label: '目标包名', description: 'com.example' },
    mode: { type: 'string', enum: ['fast', 'safe'] },
    verbose: { type: 'boolean' },
  },
  default_params: { retries: 5 },
});

const INSTALL_V1 = makeScript({
  id: 2,
  name: 'install_apk',
  version: '1.0',
  param_schema: { package: { type: 'string' } },
  default_params: {},
});

const REBOOT = makeScript({
  id: 3,
  name: 'reboot_device',
  version: '3.0',
  category: 'utility',
  param_schema: { wait: { type: 'integer' } },
  default_params: { wait: 10 },
});

const SCRIPTS: ScriptEntry[] = [INSTALL_V2, INSTALL_V1, REBOOT];

function fakeProjection(step: PipelineStep | null, scripts: ScriptEntry[]): ParameterProjection {
  const script = scripts.find(s => s.name === step?.action.slice(7) && s.version === step?.version);
  const schema = script?.param_schema ?? {};
  const merged = mergeDraftParameters(schema, script?.default_params, step?.params);
  const keys = [...new Set([...Object.keys(schema), ...Object.keys(merged)])].sort((a, b) =>
    Number(!!(schema[b] as { required?: boolean })?.required) - Number(!!(schema[a] as { required?: boolean })?.required));
  return {
    layer: 'L1', context: { read_at: '2026-10-11T00:00:00Z', authority: '测试服务端' },
    steps: step ? [{ step_key: step.step_id, script_name: step.action.slice(7), script_version: step.version,
      sort_order: 0, enabled: true, executes: true, metadata_missing: false, settings: [],
      params: keys.map(key => ({ path: [key], label: (schema[key] as { label?: string })?.label || key,
        meaning: (schema[key] as { description?: string })?.description || '', value: merged[key],
        state: 'explicit', source: 'step_override', sensitive: false, is_set: merged[key] != null })) }]: [],
    plan_settings: [], watcher_policy: { note: '', items: [] }, dispatch_decisions: [],
    safe_debug: { steps: [{ step_key: step?.step_id, param_schema: schema, default_params: script?.default_params }], plan_settings: {}, watcher_policy: {} },
  };
}

interface HarnessProps {
  step?: PipelineStep | null;
  phase?: PipelinePhase | null;
  index?: number | null;
  scripts?: ScriptEntry[];
  readOnly?: boolean;
  onUpdateStep?: (next: PipelineStep) => void;
}

function Harness({
  step: initialStep = makeStep(),
  phase = 'init',
  index = 0,
  scripts = SCRIPTS,
  readOnly,
  onUpdateStep,
}: HarnessProps) {
  const [step, setStep] = useState<PipelineStep | null>(initialStep);
  return (
    <MemoryRouter>
      <PlanStepInspector
        projection={fakeProjection(step, scripts)}
        step={step}
        phase={phase}
        index={index}
        scripts={scripts}
        onUpdateStep={(next) => {
          onUpdateStep?.(next);
          setStep(next);
        }}
        readOnly={readOnly}
      />
    </MemoryRouter>
  );
}

/** Row / FieldGroup 都是「label span + 控件」的兄弟结构，没有 htmlFor。 */
function rowHasEditableControl(row: Element | null | undefined): boolean {
  if (!row) return false;
  if (row.querySelector('input,select,textarea')) return true;
  return [...row.querySelectorAll('button')].some(
    (b) => b.getAttribute('data-testid') !== 'meaning-help',
  );
}

/** 投影清单标签行：仅有释义帮助图标，无编辑控件。 */
function isGlossaryHelpOnlyRow(row: Element | null | undefined): boolean {
  if (!row) return true;
  if (row.querySelector('input,select,textarea')) return false;
  const buttons = [...row.querySelectorAll('button')];
  return buttons.length > 0 && buttons.every((b) => b.getAttribute('data-testid') === 'meaning-help');
}

function fieldOf(label: string): HTMLElement {
  const candidates = screen.getAllByText(label);
  // 优先编辑行；否则接受只读展示行；跳过投影清单的帮助图标行。
  const match =
    candidates.find((el) => rowHasEditableControl(el.parentElement)) ??
    candidates.find((el) => !isGlossaryHelpOnlyRow(el.parentElement));
  const el = match?.parentElement;
  if (!el) throw new Error(`field not found: ${label}`);
  return el;
}

function lastStep(spy: ReturnType<typeof vi.fn>): PipelineStep {
  return spy.mock.calls[spy.mock.calls.length - 1][0] as PipelineStep;
}

describe('PlanStepInspector', () => {
  describe('空态', () => {
    it('未选择步骤时只渲染占位，不渲染任何编辑卡片', () => {
      render(<Harness step={null} phase={null} index={null} />);
      expect(screen.getAllByText('未选择步骤').length).toBeGreaterThan(0);
      expect(screen.getByText('在中央画布点击任意步骤以查看其属性。')).toBeInTheDocument();
      expect(screen.queryByText('脚本信息')).not.toBeInTheDocument();
      expect(screen.queryByText('执行配置')).not.toBeInTheDocument();
    });
  });

  describe('头尾信息', () => {
    it('标题剥掉 script: 前缀并归一化 v 前缀', () => {
      render(<Harness step={makeStep({ version: 'v2.0' })} />);
      expect(screen.getByText('install_apk / v2.0')).toBeInTheDocument();
    });

    it('缺版本时标题降级为占位符', () => {
      render(<Harness step={makeStep({ action: 'script:', version: '' })} />);
      expect(screen.getByText('— / v—')).toBeInTheDocument();
    });

    it('脚注给出步骤在 pipeline 中的位置（下标从 1 起）', () => {
      render(<Harness phase="patrol" index={2} />);
      expect(
        screen.getByText('位于 patrol #3。脚本的参数和默认值在脚本库页面维护。'),
      ).toBeInTheDocument();
    });
  });

  describe('脚本选择', () => {
    it('脚本名下拉只列已激活脚本、去重并按名排序', () => {
      render(
        <Harness
          scripts={[
            ...SCRIPTS,
            makeScript({ id: 9, name: 'zz_retired', is_active: false }),
          ]}
        />,
      );
      fireEvent.click(within(fieldOf('脚本名')).getByRole('combobox'));
      const options = within(screen.getByRole('listbox', { name: '脚本名' }))
        .getAllByRole('option')
        .map((o) => o.textContent);
      expect(options).toEqual(['— 选择脚本 —', 'install_apk', 'reboot_device']);
    });

    it('版本下拉按版本号倒序，并标出已停用版本', () => {
      render(
        <Harness
          scripts={[
            INSTALL_V1,
            INSTALL_V2,
            makeScript({ id: 4, name: 'install_apk', version: '1.5', is_active: false }),
          ]}
        />,
      );
      const options = within(fieldOf('版本'))
        .getAllByRole('option')
        .map((o) => o.textContent);
      expect(options).toEqual(['—', '2.0', '1.5 (已停用)', '1.0']);
    });

    it('展示匹配脚本的类型与分类', () => {
      render(<Harness />);
      expect(within(fieldOf('类型 / 分类')).getByText('python / setup')).toBeInTheDocument();
    });

    it('换脚本时丢弃旧参数（新脚本的 schema 与旧的无关）', () => {
      const onUpdateStep = vi.fn();
      render(
        <Harness step={makeStep({ params: { package: 'com.a' } })} onUpdateStep={onUpdateStep} />,
      );

      fireEvent.click(within(fieldOf('脚本名')).getByRole('combobox'));
      fireEvent.click(screen.getByRole('option', { name: 'reboot_device' }));

      expect(lastStep(onUpdateStep)).toMatchObject({
        action: 'script:reboot_device',
        version: '3.0',
        params: {},
      });
    });

    it('同脚本换版本时保留新版仍认识的参数键、丢掉不认识的', () => {
      const onUpdateStep = vi.fn();
      render(
        <Harness
          step={makeStep({ params: { package: 'com.a', mode: 'fast' } })}
          onUpdateStep={onUpdateStep}
        />,
      );

      // v1.0 的 schema 只有 package，mode 应被剔除
      fireEvent.change(within(fieldOf('版本')).getByRole('combobox'), {
        target: { value: '1.0' },
      });

      expect(lastStep(onUpdateStep).version).toBe('1.0');
      expect(lastStep(onUpdateStep).params).toEqual({ package: 'com.a' });
    });

    it('选中的脚本名无任何激活版本时版本置空，交由使用者补选', () => {
      const onUpdateStep = vi.fn();
      render(
        <Harness
          scripts={[INSTALL_V2, makeScript({ id: 7, name: 'legacy', is_active: false })]}
          step={makeStep({ action: 'script:legacy', version: '' })}
          onUpdateStep={onUpdateStep}
        />,
      );

      fireEvent.click(within(fieldOf('脚本名')).getByRole('combobox'));
      fireEvent.click(screen.getByRole('option', { name: 'legacy (未匹配)' }));

      expect(lastStep(onUpdateStep).version).toBe('');
    });
  });

  describe('脚本异常告警', () => {
    it('脚本目录里找不到时提示重新选择', () => {
      render(<Harness step={makeStep({ action: 'script:ghost', version: '1.0' })} />);
      expect(screen.getByText(/未在已激活脚本中找到/)).toBeInTheDocument();
      expect(screen.getByText('ghost@1.0')).toBeInTheDocument();
      // 未匹配的名字仍留在下拉里，避免静默改写用户已保存的 Plan
      expect(screen.getByText('ghost (未匹配)')).toBeInTheDocument();
    });

    it('版本存在但已停用时提示换激活版本，而不是报"找不到"', () => {
      render(
        <Harness
          scripts={[INSTALL_V2, makeScript({ id: 5, name: 'install_apk', version: '0.9', is_active: false })]}
          step={makeStep({ version: '0.9' })}
        />,
      );
      expect(screen.getByText(/版本已停用/)).toBeInTheDocument();
      expect(screen.queryByText(/未在已激活脚本中找到/)).not.toBeInTheDocument();
    });

    it('脚本与版本都匹配且激活时不出告警', () => {
      render(<Harness />);
      expect(screen.queryByText(/未在已激活脚本中找到/)).not.toBeInTheDocument();
      expect(screen.queryByText(/版本已停用/)).not.toBeInTheDocument();
    });
  });

  describe('参数表单', () => {
    it('必填项排在前面并带 * 标记', () => {
      render(<Harness />);
      const labels = screen
        .getAllByText(/^(目标包名|retries|mode|verbose)( \*)?$/)
        .filter((el) => rowHasEditableControl(el.parentElement))
        .map((el) => el.textContent?.replace(/\s+/g, ' ').trim());
      expect(labels[0]).toBe('目标包名 *');
    });

    it('取值优先级：step.params > default_params > schema.default', () => {
      const { unmount } = render(<Harness step={makeStep({ params: { retries: 9 } })} />);
      expect(within(fieldOf('retries')).getByRole('spinbutton')).toHaveValue(9);
      unmount();

      // step.params 无此键 → 落到 default_params 的 5，而不是 schema 的 2
      render(<Harness />);
      expect(within(fieldOf('retries')).getByRole('spinbutton')).toHaveValue(5);
    });

    it('三层都没值时留空；说明挂标签旁帮助图标，不常显为段落', () => {
      render(<Harness />);
      const row = fieldOf('目标包名 *');
      const input = within(row).getByRole('textbox');
      expect(input).toHaveValue('');
      // 说明不再塞进 placeholder（字段一有值就被遮住），placeholder 与数字字段同口径取 schema 默认
      expect(input).toHaveAttribute('placeholder', '');
      expect(input).not.toHaveAttribute('aria-describedby');
      expect(within(row).queryByText('com.example')).not.toBeInTheDocument();
      expect(within(row).getByRole('button', { name: '目标包名的说明' })).toBeInTheDocument();
    });

    it('改成与 default_params 相同的值会把键删掉，保持 payload 最小', () => {
      const onUpdateStep = vi.fn();
      render(<Harness step={makeStep({ params: { retries: 9 } })} onUpdateStep={onUpdateStep} />);

      fireEvent.change(within(fieldOf('retries')).getByRole('spinbutton'), {
        target: { value: '5' },
      });

      expect(lastStep(onUpdateStep).params).toEqual({});
    });

    it('与默认值不同的值会写进 params', () => {
      const onUpdateStep = vi.fn();
      render(<Harness onUpdateStep={onUpdateStep} />);

      fireEvent.change(within(fieldOf('retries')).getByRole('spinbutton'), {
        target: { value: '7' },
      });

      expect(lastStep(onUpdateStep).params).toEqual({ retries: 7 });
    });

    it('enum 字段渲染为下拉，清空会删键', () => {
      const onUpdateStep = vi.fn();
      render(<Harness step={makeStep({ params: { mode: 'fast' } })} onUpdateStep={onUpdateStep} />);
      const select = within(fieldOf('mode')).getByRole('combobox');
      expect(select).toHaveValue('fast');

      fireEvent.change(select, { target: { value: 'safe' } });
      expect(lastStep(onUpdateStep).params).toEqual({ mode: 'safe' });

      fireEvent.change(within(fieldOf('mode')).getByRole('combobox'), { target: { value: '' } });
      expect(lastStep(onUpdateStep).params).toEqual({});
    });

    it('boolean 字段渲染为开关并回写真布尔值', () => {
      const onUpdateStep = vi.fn();
      render(<Harness onUpdateStep={onUpdateStep} />);
      const toggle = screen.getByLabelText('verbose: 否');
      expect(toggle).toHaveAttribute('aria-pressed', 'false');

      fireEvent.click(toggle);

      expect(lastStep(onUpdateStep).params).toEqual({ verbose: true });
      expect(screen.getByLabelText('verbose: 是')).toHaveAttribute('aria-pressed', 'true');
    });

    it('string 字段清空即删键', () => {
      const onUpdateStep = vi.fn();
      render(
        <Harness step={makeStep({ params: { package: 'com.a' } })} onUpdateStep={onUpdateStep} />,
      );

      fireEvent.change(within(fieldOf('目标包名 *')).getByRole('textbox'), {
        target: { value: '' },
      });

      expect(lastStep(onUpdateStep).params).toEqual({});
    });

    it('无 schema 但有 default_params 时渲染自由键可编辑输入', () => {
      const onUpdateStep = vi.fn();
      render(
        <Harness
          scripts={[makeScript({ id: 8, name: 'legacy', version: '1.0', default_params: { host: 'x', port: 22 } })]}
          step={makeStep({ action: 'script:legacy', version: '1.0' })}
          onUpdateStep={onUpdateStep}
        />,
      );
      expect(screen.getByText(/自由键值/)).toBeInTheDocument();
      // default_params 键渲染为可编辑输入（字符串 → textbox，数字 → spinbutton）
      expect(within(fieldOf('host')).getByRole('textbox')).toHaveValue('x');
      expect(within(fieldOf('port')).getByRole('spinbutton')).toHaveValue(22);
      // 修改会写进 step.params
      fireEvent.change(within(fieldOf('host')).getByRole('textbox'), {
        target: { value: 'y' },
      });
      expect(lastStep(onUpdateStep).params).toEqual({ host: 'y' });
    });

    it('无 schema 且 default_params 为空时可新增自由键（如 apk_path）', () => {
      const onUpdateStep = vi.fn();
      render(
        <Harness
          scripts={[makeScript({ id: 8, name: 'bare', version: '1.0' })]}
          step={makeStep({ action: 'script:bare', version: '1.0' })}
          onUpdateStep={onUpdateStep}
        />,
      );
      expect(screen.getByText(/自由键值/)).toBeInTheDocument();
      expect(screen.getByText(/可手动添加自定义参数/)).toBeInTheDocument();

      fireEvent.change(screen.getByLabelText('新参数名'), {
        target: { value: 'apk_path' },
      });
      fireEvent.click(screen.getByRole('button', { name: '添加' }));
      expect(lastStep(onUpdateStep).params).toEqual({ apk_path: '' });
    });

    it('新增自由键与已存在键重名时报错', () => {
      const onUpdateStep = vi.fn();
      render(
        <Harness
          scripts={[makeScript({ id: 8, name: 'legacy', version: '1.0', default_params: { host: 'x' } })]}
          step={makeStep({ action: 'script:legacy', version: '1.0' })}
          onUpdateStep={onUpdateStep}
        />,
      );
      fireEvent.change(screen.getByLabelText('新参数名'), {
        target: { value: 'host' },
      });
      fireEvent.click(screen.getByRole('button', { name: '添加' }));
      expect(screen.getByText('参数已存在')).toBeInTheDocument();
      expect(onUpdateStep).not.toHaveBeenCalled();
    });

    it('自由键移除：非默认键从 step.params 删除', () => {
      const onUpdateStep = vi.fn();
      render(
        <Harness
          scripts={[makeScript({ id: 8, name: 'bare', version: '1.0' })]}
          step={makeStep({ action: 'script:bare', version: '1.0', params: { extra: 'v' } })}
          onUpdateStep={onUpdateStep}
        />,
      );
      fireEvent.click(screen.getByRole('button', { name: '移除参数 extra' }));
      expect(lastStep(onUpdateStep).params).toEqual({});
    });
  });

  describe('执行配置', () => {
    it('超时负数不提交', () => {
      const onUpdateStep = vi.fn();
      render(<Harness onUpdateStep={onUpdateStep} />);

      fireEvent.change(within(fieldOf('超时 (秒)')).getByRole('spinbutton'), {
        target: { value: '-5' },
      });
      expect(onUpdateStep).not.toHaveBeenCalled();
    });

    it('清空超时 = 回到「未配置」并提交（#2513）', () => {
      const onUpdateStep = vi.fn();
      render(<Harness step={makeStep({ timeout_seconds: 45 })} onUpdateStep={onUpdateStep} />);
      const input = within(fieldOf('超时 (秒)')).getByRole('spinbutton');

      fireEvent.change(input, { target: { value: '' } });

      // #2382 之后「未配置」可落库（组装侧对 None 省略键 → Agent 回落
      // STP_STEP_WALL_CLOCK_SECONDS → 300s），#2454 又让读回不再折成 30——
      // 所以清空必须**提交** undefined，而不是只清本地草稿（旧行为失焦会弹回旧值）。
      expect(onUpdateStep).toHaveBeenCalledTimes(1);
      expect(lastStep(onUpdateStep).timeout_seconds).toBeUndefined();
    });

    it('清空后重新输入按新值提交', () => {
      const onUpdateStep = vi.fn();
      render(<Harness onUpdateStep={onUpdateStep} />);
      const input = within(fieldOf('超时 (秒)')).getByRole('spinbutton');

      fireEvent.change(input, { target: { value: '' } });
      fireEvent.change(input, { target: { value: '600' } });

      expect(lastStep(onUpdateStep).timeout_seconds).toBe(600);
    });

    it('清空后失焦保持空（placeholder 表示「默认」），不弹回旧值', () => {
      const onUpdateStep = vi.fn();
      render(<Harness step={makeStep({ timeout_seconds: 45 })} onUpdateStep={onUpdateStep} />);
      const input = within(fieldOf('超时 (秒)')).getByRole('spinbutton');

      fireEvent.change(input, { target: { value: '' } });
      fireEvent.blur(input);

      // 受控值来自 step.timeout_seconds（已提交为 undefined）→ 空 + placeholder
      expect(input).toHaveValue(null);
      expect(input).toHaveAttribute('placeholder', '默认');
    });

    it('超时填 0 表示不限，并要求配套停滞钟（#3653 §3.4）', () => {
      const onUpdateStep = vi.fn();
      render(<Harness onUpdateStep={onUpdateStep} />);

      fireEvent.change(within(fieldOf('超时 (秒)')).getByRole('spinbutton'), {
        target: { value: '0' },
      });

      expect(lastStep(onUpdateStep).timeout_seconds).toBe(0);
      expect(screen.getByTestId('step-runtime-validation')).toHaveTextContent('停滞上限');
    });

    it('停滞上限可编辑并提交', () => {
      const onUpdateStep = vi.fn();
      render(<Harness onUpdateStep={onUpdateStep} />);
      fireEvent.change(screen.getByTestId('step-stall-input'), { target: { value: '120' } });
      expect(lastStep(onUpdateStep).stall_seconds).toBe(120);
    });

    it('超时=0 且 stall≥1 且脚本具备 progress_stamps 时无校验条', () => {
      render(
        <Harness
          step={makeStep({ timeout_seconds: 0, stall_seconds: 30 })}
          scripts={[makeScript({ id: 9, name: 'install_apk', version: '2.0', capabilities: ['progress_stamps'] })]}
        />,
      );
      expect(screen.queryByTestId('step-runtime-validation')).not.toBeInTheDocument();
    });

    it('小数点开头的输入（如 .5）parseInt 为 NaN，不提交、失焦回落原值', () => {
      const onUpdateStep = vi.fn();
      render(<Harness step={makeStep({ timeout_seconds: 45 })} onUpdateStep={onUpdateStep} />);
      const input = within(fieldOf('超时 (秒)')).getByRole('spinbutton');

      // ".5" 是 number input 的合法浮点文本，能到达 onChange；
      // 旧实现 parseInt('.5') || 1 会把手滑改写成 1 秒超时落库
      fireEvent.change(input, { target: { value: '.5' } });

      expect(onUpdateStep).not.toHaveBeenCalled();
      fireEvent.blur(input);
      expect(input).toHaveValue(45);
    });

    it('切换步骤后 TimeoutInput 草稿不跨步骤残留', () => {
      const stepA = makeStep({ step_id: 'step_a', timeout_seconds: 30 });
      const stepB = makeStep({ step_id: 'step_b', timeout_seconds: 600 });
      const { rerender } = render(
        <MemoryRouter>
          <PlanStepInspector
            step={stepA}
            phase="init"
            index={0}
            scripts={SCRIPTS}
            onUpdateStep={() => {}}
          />
        </MemoryRouter>,
      );

      const input = within(fieldOf('超时 (秒)')).getByRole('spinbutton');
      fireEvent.change(input, { target: { value: '123' } });
      expect(input).toHaveValue(123);

      // 模拟 PlanEditPage 切换选中步骤：step_id 变化 → TimeoutInput 重挂载
      rerender(
        <MemoryRouter>
          <PlanStepInspector
            step={stepB}
            phase="init"
            index={0}
            scripts={SCRIPTS}
            onUpdateStep={() => {}}
          />
        </MemoryRouter>,
      );

      expect(within(fieldOf('超时 (秒)')).getByRole('spinbutton')).toHaveValue(600);
    });

    it('重试次数夹在 0..5', () => {
      const onUpdateStep = vi.fn();
      render(<Harness onUpdateStep={onUpdateStep} />);

      fireEvent.change(within(fieldOf('重试次数')).getByRole('spinbutton'), {
        target: { value: '9' },
      });
      expect(lastStep(onUpdateStep).retry).toBe(5);

      fireEvent.change(within(fieldOf('重试次数')).getByRole('spinbutton'), {
        target: { value: '-2' },
      });
      expect(lastStep(onUpdateStep).retry).toBe(0);
    });

    it('启用开关在 enabled 缺省时视为已启用', () => {
      const onUpdateStep = vi.fn();
      render(<Harness step={makeStep({ enabled: undefined })} onUpdateStep={onUpdateStep} />);

      fireEvent.click(screen.getByLabelText('禁用步骤'));

      expect(lastStep(onUpdateStep).enabled).toBe(false);
      expect(screen.getByLabelText('启用步骤')).toBeInTheDocument();
    });

    it('step_id 可直接编辑', () => {
      const onUpdateStep = vi.fn();
      render(<Harness onUpdateStep={onUpdateStep} />);

      fireEvent.change(within(fieldOf('step_id')).getByRole('textbox'), {
        target: { value: 'init_renamed' },
      });

      expect(lastStep(onUpdateStep).step_id).toBe('init_renamed');
    });

    it('编辑执行配置不会丢掉编辑器不暴露的停滞钟', () => {
      const onUpdateStep = vi.fn();
      render(<Harness step={makeStep({ stall_seconds: 120 })} onUpdateStep={onUpdateStep} />);

      fireEvent.change(within(fieldOf('重试次数')).getByRole('spinbutton'), {
        target: { value: '2' },
      });

      expect(lastStep(onUpdateStep).stall_seconds).toBe(120);
    });
  });

  describe('超时语义提示', () => {
    it('常规正数超时不出提示', () => {
      render(<Harness step={makeStep({ timeout_seconds: 600 })} />);
      expect(screen.queryByTestId('step-timeout-hint')).not.toBeInTheDocument();
    });

    it('0 提示为不限，并说明需配套停滞钟与 progress_stamps', () => {
      render(<Harness step={makeStep({ timeout_seconds: 0 })} />);
      const hint = screen.getByTestId('step-timeout-hint');
      expect(within(hint).getByText('∞')).toBeInTheDocument();
      expect(hint).toHaveTextContent('不限');
      expect(hint).toHaveTextContent('progress_stamps');
    });

    it('缺省提示为回落默认，而不是不限', () => {
      render(
        <Harness step={makeStep({ timeout_seconds: undefined as unknown as number })} />,
      );
      const hint = screen.getByTestId('step-timeout-hint');
      expect(within(hint).getByText('默认')).toBeInTheDocument();
      expect(hint).toHaveTextContent('STP_STEP_WALL_CLOCK_SECONDS');
      expect(hint).not.toHaveTextContent('progress_stamps');
    });
  });

  describe('跳转链接', () => {
    it('有脚本名时给出脚本库页深链（定位到当前版本）', () => {
      render(<Harness />);
      // 路由注册的是 `/script-management`（router/index.tsx）；`/scripts` 不存在、会落 404。
      // `&version=` 与快照抽屉同形（#3350）：脚本库页据此展开该版本的参数详情。
      expect(screen.getByText('在脚本库中编辑参数').closest('a')).toHaveAttribute(
        'href',
        '/script-management?name=install_apk&version=2.0',
      );
    });

    it('步骤未选版本时只带脚本名', () => {
      render(<Harness step={makeStep({ version: '' })} />);
      expect(screen.getByText('在脚本库中编辑参数').closest('a')).toHaveAttribute(
        'href',
        '/script-management?name=install_apk',
      );
    });

    it('没有脚本名时不渲染链接', () => {
      render(<Harness step={makeStep({ action: 'script:', version: '' })} />);
      expect(screen.queryByText('在脚本库中编辑参数')).not.toBeInTheDocument();
    });
  });

  describe('参数说明', () => {
    // 形如生产 flash_firmware 的种子 param_schema：label + description 写的是含义，不是示例值
    const DESCRIBED = makeScript({
      id: 4,
      name: 'flash_firmware',
      version: '1.3',
      param_schema: {
        firmware_dir: { type: 'string', label: '固件目录', description: 'NFS 相对或绝对路径。缺省走指纹路由' },
        retries: { type: 'integer', label: '刷机重试上限', description: '刷机失败后最多重试几次' },
        family: { type: 'string', label: '机型族', enum: ['MLD', 'ELA'], description: '缺省按设备指纹判定' },
        wipe: { type: 'boolean', label: '清除数据', description: '刷机前清除 userdata' },
        channel: { type: 'string', label: '通道' },
      },
      default_params: { firmware_dir: '/nfs/fw', retries: 2 },
    });
    const flashStep = () => makeStep({ action: 'script:flash_firmware', version: '1.3' });

    it('字段已有值时说明仍可通过帮助图标到达（不依赖 placeholder）', async () => {
      const user = userEvent.setup();
      render(<Harness step={flashStep()} scripts={[DESCRIBED]} />);
      const row = fieldOf('固件目录');
      expect(within(row).getByRole('textbox')).toHaveValue('/nfs/fw');
      const meaning = 'NFS 相对或绝对路径。缺省走指纹路由';
      expect(within(row).queryByText(meaning)).not.toBeInTheDocument();
      await user.hover(within(row).getByRole('button', { name: '固件目录的说明' }));
      expect(await screen.findByRole('tooltip')).toHaveTextContent(meaning);
    });

    it('数字、枚举、布尔字段同样提供帮助图标释义', () => {
      render(<Harness step={flashStep()} scripts={[DESCRIBED]} />);
      const cases: Array<[string, 'spinbutton' | 'combobox' | 'button', string]> = [
        ['刷机重试上限', 'spinbutton', '刷机失败后最多重试几次'],
        ['机型族', 'combobox', '缺省按设备指纹判定'],
        ['清除数据', 'button', '刷机前清除 userdata'],
      ];
      for (const [label, role, text] of cases) {
        const row = fieldOf(label);
        const control =
          role === 'button'
            ? within(row).getByRole('button', { name: new RegExp(`^${label}:`) })
            : within(row).getByRole(role);
        expect(control).not.toHaveAttribute('aria-describedby');
        expect(within(row).queryByText(text)).not.toBeInTheDocument();
        expect(within(row).getByRole('button', { name: `${label}的说明` })).toBeInTheDocument();
      }
    });

    it('没有说明的字段不渲染帮助图标、不挂 aria-describedby', () => {
      render(<Harness step={flashStep()} scripts={[DESCRIBED]} />);
      const row = fieldOf('通道');
      expect(within(row).getByRole('textbox')).not.toHaveAttribute('aria-describedby');
      expect(within(row).queryByTestId('meaning-help')).not.toBeInTheDocument();
      expect(row.nextElementSibling).toBeNull();
    });
  });

  describe('只读模式', () => {
    it('所有输入控件禁用', () => {
      render(<Harness readOnly />);
      expect(within(fieldOf('脚本名')).getByRole('combobox')).toBeDisabled();
      expect(within(fieldOf('版本')).getByRole('combobox')).toBeDisabled();
      expect(within(fieldOf('retries')).getByRole('spinbutton')).toBeDisabled();
      expect(within(fieldOf('超时 (秒)')).getByRole('spinbutton')).toBeDisabled();
      expect(within(fieldOf('step_id')).getByRole('textbox')).toBeDisabled();
      expect(screen.getByLabelText('禁用步骤')).toBeDisabled();
    });
  });
});

describe('B5 U3 服务端投影边界', () => {
  const rawSecret = 'SYNTHETIC_RAW_PASSWORD_3656';
  const script = makeScript({ name: 'connect_wifi', version: '1.0.2',
    default_params: { password: rawSecret, ssid: 'RAW_DEFAULT' },
    param_schema: { password: { type: 'string', default: rawSecret, enum: [rawSecret] }, ssid: { type: 'string' } },
  });
  function savedProjection(): ParameterProjection {
    const projection = fakeProjection(makeStep({ action: 'script:connect_wifi', version: '1.0.2' }), [script]);
    projection.steps[0].params = [
      { path: ['password'], label: '密码', meaning: '连接凭据', value: null, sensitive: true, is_set: true, state: 'explicit' },
      { path: ['ssid'], label: '网络名称', meaning: '服务端说明', value: 'SERVER_VALUE', sensitive: false, is_set: true, state: 'explicit', source: 'script_default' },
    ];
    projection.safe_debug.steps = [{ step_key: 'init_1', params: { password: null, ssid: 'SERVER_VALUE' },
      param_schema: { password: { type: 'string', default: null }, ssid: { type: 'string' } } }];
    return projection;
  }
  it('保存态和控件只读服务端值；raw schema/default/step 哨兵不进 DOM 或 placeholder', () => {
    const spy = vi.fn();
    const step = makeStep({ action: 'script:connect_wifi', version: '1.0.2', params: { password: rawSecret, ssid: 'RAW_STEP' } });
    const { container } = render(<MemoryRouter><PlanStepInspector step={step} phase="init" index={0} scripts={[script]}
      projection={savedProjection()} onUpdateStep={spy} /></MemoryRouter>);
    expect(screen.getByLabelText('网络名称')).toHaveValue('SERVER_VALUE');
    expect(container.innerHTML).not.toContain(rawSecret);
    expect(container.innerHTML).not.toContain('RAW_STEP');
    expect(container.innerHTML).not.toContain('RAW_DEFAULT');
    expect(screen.getByText('已设置')).toBeVisible();
    expect(screen.queryByRole('textbox', { name: '密码' })).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('网络名称'), { target: { value: 'NEW_SSID' } });
    expect(spy.mock.calls[0][0].params).toEqual({ password: rawSecret, ssid: 'NEW_SSID' });
    expect(step.params?.ssid).toBe('RAW_STEP');
  });
  it('投影失败时不回退 raw 或展示新自由键', () => {
    const { container } = render(<MemoryRouter><PlanStepInspector step={makeStep({ params: { token: rawSecret, extra: 'RAW_EXTRA' } })}
      phase="init" index={0} scripts={SCRIPTS} onUpdateStep={vi.fn()} projectionUnavailable /></MemoryRouter>);
    expect(screen.getByTestId('parameter-projection-unavailable')).toHaveTextContent('不可用');
    expect(container.innerHTML).not.toContain(rawSecret);
    expect(container.innerHTML).not.toContain('RAW_EXTRA');
  });
  it('新自由键只有经过安全投影才展示值', () => {
    const step = makeStep({ params: { free_key: 'RAW_NEW_FREE' } });
    const projection = fakeProjection(step, SCRIPTS);
    projection.steps[0].params = [];
    const { rerender } = render(<MemoryRouter><PlanStepInspector step={step} phase="init" index={0}
      scripts={SCRIPTS} projection={projection} onUpdateStep={vi.fn()} /></MemoryRouter>);
    expect(document.body.innerHTML).not.toContain('RAW_NEW_FREE');
    projection.steps[0].params = [{ path: ['free_key'], label: 'free_key', meaning: '投影返回', value: 'SAFE_SERVER_FREE', state: 'explicit', sensitive: false, is_set: true }];
    rerender(<MemoryRouter><PlanStepInspector step={step} phase="init" index={0}
      scripts={SCRIPTS} projection={projection} projectionIsDraft onUpdateStep={vi.fn()} /></MemoryRouter>);
    expect(screen.getByText('L1草稿，未保存')).toBeInTheDocument();
    expect(screen.getByDisplayValue('SAFE_SERVER_FREE')).toBeInTheDocument();
  });
  it('嵌套非敏感编辑保留内部 secret，不回写安全 null', () => {
    const step = makeStep({ params: { wifi: { ssid: 'old', password: rawSecret }, keep: false } });
    const projection = fakeProjection(step, SCRIPTS);
    projection.steps[0].params = [
      { path: ['wifi','ssid'], label: '网络', meaning: '', value: 'old', state: 'explicit', sensitive: false, is_set: true },
      { path: ['wifi','password'], label: '密码', meaning: '', value: null, state: 'explicit', sensitive: true, is_set: true },
    ];
    projection.safe_debug.steps[0].param_schema = { wifi: { type: 'object', properties: { ssid: { type: 'string' }, password: { type: 'string' } } } };
    const spy = vi.fn();
    render(<MemoryRouter><PlanStepInspector step={step} phase="init" index={0} scripts={SCRIPTS}
      projection={projection} onUpdateStep={spy} /></MemoryRouter>);
    fireEvent.change(screen.getByLabelText('网络'), { target: { value: 'new' } });
    expect(spy.mock.calls[0][0].params).toEqual({ wifi: { ssid: 'new', password: rawSecret }, keep: false });
    expect(step.params?.wifi).toEqual({ ssid: 'old', password: rawSecret });
  });
});

it('嵌套默认对象进入编辑草稿时复制内部事实，敏感兄弟保持原值', () => {
  const secret = 'SYNTHETIC_DEFAULT_SECRET_3656';
  const script = makeScript({ name: 'monkey_setup', version: '2.3.13',
    default_params: { wifi: { ssid: 'default-ssid', password: secret } },
    param_schema: { wifi: { type: 'object', properties: { ssid: { type: 'string' } } } },
  });
  const step = makeStep({ action: 'script:monkey_setup', version: '2.3.13', params: { untouched: 0 } });
  const projection = fakeProjection(step, [script]);
  projection.steps[0].params = [
    { path: ['wifi','ssid'], label: '网络', meaning: '', value: 'default-ssid', state: 'explicit', sensitive: false, is_set: true },
    { path: ['wifi','password'], label: '密码', meaning: '', value: null, state: 'explicit', sensitive: true, is_set: true },
  ];
  projection.safe_debug.steps[0].default_params = { wifi: { ssid: 'default-ssid', password: null } };
  const spy = vi.fn();
  render(<MemoryRouter><PlanStepInspector step={step} phase="init" index={0} scripts={[script]}
    projection={projection} onUpdateStep={spy} /></MemoryRouter>);
  expect(document.body.innerHTML).not.toContain(secret);
  fireEvent.change(screen.getByLabelText('网络'), { target: { value: 'new-ssid' } });
  expect(spy.mock.calls[0][0].params).toEqual({ untouched: 0, wifi: { ssid: 'new-ssid', password: secret } });
  expect(step.params).toEqual({ untouched: 0 });
  expect(script.default_params?.wifi).toEqual({ ssid: 'default-ssid', password: secret });
});

it('按脚本轻标签筛选下拉选项并支持往返切回全部 (#4182)', () => {
  const scripts = [
    makeScript({ id: 1, name: 'check_device', version: '1.0.2', tags: { role: 'common_init', specialties: [], platforms: [] } }),
    makeScript({ id: 2, name: 'monkey_setup', version: '2.3.13', tags: { role: 'specialty_init', specialties: ['monkey'], platforms: [] } }),
    makeScript({ id: 3, name: 'mtbf_setup', version: '1.4.2', tags: { role: 'specialty_init', specialties: ['mtbf'], platforms: [] } }),
    makeScript({ id: 4, name: 'flash_firmware_unisoc', version: '1.0.7', tags: { role: 'ops', specialties: ['ops'], platforms: ['unisoc'] } }),
  ];
  const step = makeStep({ action: 'script:check_device', version: '1.0.2' });

  render(
    <MemoryRouter>
      <PlanStepInspector
        step={step}
        phase="init"
        index={0}
        specialtyKey="monkey"
        scripts={scripts}
        onUpdateStep={vi.fn()}
      />
    </MemoryRouter>,
  );

  // 切到「当前专项」(monkey)：mtbf_setup 与 flash_firmware_unisoc 互斥被过滤掉
  fireEvent.click(screen.getByTestId('script-tag-filter-specialty'));
  fireEvent.click(screen.getByRole('combobox', { name: '脚本名' }));
  expect(screen.getByRole('option', { name: 'monkey_setup' })).toBeInTheDocument();
  expect(screen.queryByRole('option', { name: 'mtbf_setup' })).not.toBeInTheDocument();
  expect(screen.queryByRole('option', { name: 'flash_firmware_unisoc' })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('combobox', { name: '脚本名' }));

  // 切到「运维/刷机」，再往返切回「全部」
  fireEvent.click(screen.getByTestId('script-tag-filter-ops'));
  fireEvent.click(screen.getByRole('combobox', { name: '脚本名' }));
  expect(screen.getByRole('option', { name: 'flash_firmware_unisoc' })).toBeInTheDocument();
  expect(screen.queryByRole('option', { name: 'monkey_setup' })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('combobox', { name: '脚本名' }));

  fireEvent.click(screen.getByTestId('script-tag-filter-all'));
  fireEvent.click(screen.getByRole('combobox', { name: '脚本名' }));
  expect(screen.getByRole('option', { name: 'monkey_setup' })).toBeInTheDocument();
  expect(screen.getByRole('option', { name: 'mtbf_setup' })).toBeInTheDocument();
  expect(screen.getByRole('option', { name: 'flash_firmware_unisoc' })).toBeInTheDocument();
});

it('ADR-0067 U3: supports log_prepare projectPreset echo, explicit null override, clear override, and ylog streams', () => {
  const logPrepareScript = makeScript({
    id: 99,
    name: 'log_prepare',
    version: '1.1.0',
    category: 'setup',
    param_schema: {
      mobilelog_size_mb: { type: 'integer', minimum: 256, maximum: 20480, default: 4096, label: 'MobileLog 容量' },
      aee_mode: { type: 'string', nullable: true, label: 'AEE 模式' },
      ylog_required_streams: {
        type: 'array',
        default: ['android', 'kernel'],
        items: { type: 'string', enum: ['android', 'kernel', 'uboot', 'lastlog'] },
        required_items: ['android', 'kernel'],
        label: 'YLog 必开子流',
      },
    },
    default_params: {
      mobilelog_size_mb: 4096,
      ylog_required_streams: ['android', 'kernel'],
    },
  });

  const step = makeStep({
    step_id: 'log_prepare',
    action: 'script:log_prepare',
    version: '1.1.0',
    params: {},
  });

  const preset = {
    mobilelog_size_mb: 2048,
    aee_mode: '3',
    ylog_required_streams: ['android', 'kernel', 'uboot'] as Array<'android' | 'kernel' | 'uboot'>,
  };

  // 服务端草稿投影还在防抖等待（projection === undefined），通过 editableProjection + projectPreset 即时回显四层合并值
  const baseProjection = fakeProjection(step, [logPrepareScript]);
  const onUpdateStep = vi.fn();

  function U3Harness() {
    const [curStep, setCurStep] = useState<PipelineStep>(step);
    return (
      <MemoryRouter>
        <PlanStepInspector
          editableProjection={baseProjection}
          step={curStep}
          phase="init"
          index={0}
          projectPreset={preset}
          scripts={[logPrepareScript]}
          onUpdateStep={(next) => {
            onUpdateStep(next);
            setCurStep(next);
          }}
        />
      </MemoryRouter>
    );
  }

  render(<U3Harness />);

  // 1) 即时回显读取 projectPreset（mobilelog_size_mb=2048, aee_mode=3, ylog_required_streams含uboot）
  const mobInput = screen.getByLabelText('MobileLog 容量') as HTMLInputElement;
  expect(mobInput.value).toBe('2048');
  expect(screen.getByLabelText('AEE 模式')).toHaveValue('3');
  expect(screen.getByLabelText('YLog 必开子流: android')).toBeDisabled();
  expect(screen.getByLabelText('YLog 必开子流: kernel')).toBeDisabled();
  expect(screen.getByLabelText('YLog 必开子流: uboot')).toBeChecked();
  expect(screen.getByLabelText('YLog 必开子流: lastlog')).not.toBeChecked();

  // 2) 当 projectPreset 设了 2048 时，用户显式改成与脚本默认相同的 4096 必须写入 step.params（不可被误删！）
  fireEvent.change(mobInput, { target: { value: '4096' } });
  expect(lastStep(onUpdateStep).params).toEqual({ mobilelog_size_mb: 4096 });

  // 3) 一键清除步骤覆写，回落到项目预设 2048
  fireEvent.click(screen.getByTestId('clear-override-mobilelog_size_mb'));
  expect(lastStep(onUpdateStep).params).toEqual({});
  expect((screen.getByLabelText('MobileLog 容量') as HTMLInputElement).value).toBe('2048');

  // 4) 反例 3：显式置为 null 覆盖项目预设 aee_mode="3" 并保留设备当前值
  fireEvent.click(screen.getByTestId('set-null-aee_mode'));
  expect(lastStep(onUpdateStep).params).toEqual({ aee_mode: null });
  expect(screen.getByTestId('param-null-badge-aee_mode')).toHaveTextContent('保留设备当前值 (null)');

  // 5) 勾选 lastlog 写入扩展子流清单
  fireEvent.click(screen.getByLabelText('YLog 必开子流: lastlog'));
  expect(lastStep(onUpdateStep).params).toEqual({
    aee_mode: null,
    ylog_required_streams: ['android', 'kernel', 'uboot', 'lastlog'],
  });
});
