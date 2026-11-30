import { useEffect, useState } from 'react';
import { Pencil } from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { FORM } from '@/design-system';
import { api } from '@/utils/api';
import type {
  CustomerDict,
  ProjectDetail,
  ProjectLogProfile,
  ProjectUpdateInput,
} from '@/utils/api/types';
import {
  AEE_MODE_RE,
  MOBILELOG_SIZE_MAX,
  MOBILELOG_SIZE_MIN,
  MTK_SUBLOG_CMD_RE,
  UNISOC_EXTRA_STREAMS,
  UNISOC_MANDATORY_STREAMS,
  YLOG_SIZE_MAX,
  YLOG_SIZE_MIN,
  normalizeLogProfile,
  type UnisocYlogStream,
} from '../logProfileFields';

type TriStateBool = 'inherit' | 'true' | 'false';

interface LogProfileDraft {
  mobilelog_size_mb: string;
  mtk_auto_start: TriStateBool;
  mtk_sublog_cmd: string;
  aee_mode: string;
  ylog_size_mb: string;
  ylog_rotate: TriStateBool;
  ylog_streams_enabled: boolean;
  ylog_extra_streams: Array<'uboot' | 'lastlog'>;
}

function toTriState(val: boolean | null | undefined): TriStateBool {
  if (val === true) return 'true';
  if (val === false) return 'false';
  return 'inherit';
}

function draftFromProfile(profile: ProjectLogProfile | null | undefined): LogProfileDraft {
  const streams = Array.isArray(profile?.ylog_required_streams)
    ? profile.ylog_required_streams
    : null;
  const extras = (streams ?? []).filter(
    (s): s is 'uboot' | 'lastlog' => s === 'uboot' || s === 'lastlog',
  );
  return {
    mobilelog_size_mb: profile?.mobilelog_size_mb != null ? String(profile.mobilelog_size_mb) : '',
    mtk_auto_start: toTriState(profile?.mtk_auto_start),
    mtk_sublog_cmd: profile?.mtk_sublog_cmd ?? '',
    aee_mode: profile?.aee_mode ?? '',
    ylog_size_mb: profile?.ylog_size_mb != null ? String(profile.ylog_size_mb) : '',
    ylog_rotate: toTriState(profile?.ylog_rotate),
    ylog_streams_enabled: Boolean(streams && streams.length > 0),
    ylog_extra_streams: extras,
  };
}

function parseBoundedInt(
  raw: string,
  min: number,
  max: number,
  label: string,
): { value: number | undefined; error?: string } {
  const trimmed = raw.trim();
  if (!trimmed) return { value: undefined };
  if (!/^-?\d+$/.test(trimmed)) {
    return { value: undefined, error: `${label}必须为 ${min}–${max} 的整数` };
  }
  const num = Number(trimmed);
  if (!Number.isSafeInteger(num) || num < min || num > max) {
    return { value: undefined, error: `${label}必须为 ${min}–${max} 的整数` };
  }
  return { value: num };
}

function buildValidatedProfile(
  draft: LogProfileDraft,
): { profile: ProjectLogProfile | null; error?: string } {
  const mob = parseBoundedInt(
    draft.mobilelog_size_mb,
    MOBILELOG_SIZE_MIN,
    MOBILELOG_SIZE_MAX,
    'MTK mobilelog 容量上限',
  );
  if (mob.error) return { profile: null, error: mob.error };

  const ylog = parseBoundedInt(
    draft.ylog_size_mb,
    YLOG_SIZE_MIN,
    YLOG_SIZE_MAX,
    '展锐 ylog 容量上限',
  );
  if (ylog.error) return { profile: null, error: ylog.error };

  const sublogCmd = draft.mtk_sublog_cmd.trim();
  if (sublogCmd && !MTK_SUBLOG_CMD_RE.test(sublogCmd)) {
    return {
      profile: null,
      error: 'MTK 子日志指令须为 1–64 位字母、数字、下划线、点或连字符',
    };
  }

  const aeeMode = draft.aee_mode.trim();
  if (aeeMode && !AEE_MODE_RE.test(aeeMode)) {
    return { profile: null, error: 'MTK AEE 模式须为 1–2 位数字' };
  }

  const next: ProjectLogProfile = {};
  if (mob.value !== undefined) next.mobilelog_size_mb = mob.value;
  if (draft.mtk_auto_start !== 'inherit') next.mtk_auto_start = draft.mtk_auto_start === 'true';
  if (sublogCmd) next.mtk_sublog_cmd = sublogCmd;
  if (aeeMode) next.aee_mode = aeeMode;
  if (ylog.value !== undefined) next.ylog_size_mb = ylog.value;
  if (draft.ylog_rotate !== 'inherit') next.ylog_rotate = draft.ylog_rotate === 'true';
  if (draft.ylog_streams_enabled) {
    const streams: UnisocYlogStream[] = [
      ...UNISOC_MANDATORY_STREAMS,
      ...UNISOC_EXTRA_STREAMS.filter((s) => draft.ylog_extra_streams.includes(s)),
    ];
    next.ylog_required_streams = streams;
  }
  return { profile: normalizeLogProfile(next) };
}

type Props = {
  isOpen: boolean;
  isSubmitting?: boolean;
  /** 打开时用于预填；提交只回传后端 _UPDATABLE_FIELDS 覆盖的六个字段 */
  project: ProjectDetail;
  onClose: () => void;
  /**
   * 一次性回传本次编辑的全部意图：字段 payload + key 变更（未改 key 时 undefined）。
   * #1708：父级必须**串行**提交两者（rename 成功后再用新 key update）——拆成两个
   * 回调会在同一 tick 发两个独立请求，rename 先落地则 update 打到旧 key 上 404。
   */
  onSubmit: (payload: ProjectUpdateInput, newKey?: string) => void;
  /** ADR-0029 D2 复核：项目重命名（true 时显示 key 输入框，仅 admin）。 */
  canRename?: boolean;
};

const EDITABLE_TEXT_FIELDS = [
  ['customer', '客户'],
] as const;

export default function EditProjectDialog({
  isOpen,
  isSubmitting = false,
  project,
  onClose,
  onSubmit,
  canRename = false,
}: Props) {
  const [form, setForm] = useState<ProjectUpdateInput>({});
  const [logDraft, setLogDraft] = useState<LogProfileDraft>(() =>
    draftFromProfile(project.log_profile),
  );
  const [projectKey, setProjectKey] = useState('');
  const [error, setError] = useState('');
  const isSeedProject = project.source === 'SEED';
  // ADR-0029 D12：customer 字典下拉建议（静态数据，挂载时取一次；
  // 失败降级纯输入框，不阻断编辑）
  const [customers, setCustomers] = useState<CustomerDict[]>([]);

  useEffect(() => {
    let cancelled = false;
    api.projects
      .customers()
      .then((rows) => {
        if (!cancelled) setCustomers(rows);
      })
      .catch(() => {
        /* 字典不可用 = 保持自由文本输入 */
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const [prevOpen, setPrevOpen] = useState(isOpen);
  if (prevOpen !== isOpen) {
    setPrevOpen(isOpen);
    if (isOpen) {
      setProjectKey(project.project_key);
      setForm({
        display_name: project.display_name,
        customer: project.customer ?? '',
        jira_project_key: project.jira_project_key ?? '',
      });
      setLogDraft(draftFromProfile(project.log_profile));
      setError('');
    }
  }

  const setField = (key: keyof ProjectUpdateInput, value: string) => {
    setForm((prev) => ({ ...prev, [key]: value }));
    setError('');
  };

  const handleSubmit = (event: React.FormEvent) => {
    event.preventDefault();
    const displayName = (form.display_name ?? '').trim();
    if (!displayName) {
      setError('显示名不能为空');
      return;
    }
    // 空串 → null：与后端 PUT fields_set 语义一致（显式清空 facet / jira 键）
    const blankToNull = (value?: string | null) => {
      const trimmed = value?.trim();
      return trimmed ? trimmed : null;
    };
    const payload: ProjectUpdateInput = {
      display_name: displayName,
      customer: blankToNull(form.customer),
      jira_project_key: blankToNull(form.jira_project_key),
    };
    if (!isSeedProject) {
      const validated = buildValidatedProfile(logDraft);
      if (validated.error) {
        setError(validated.error);
        return;
      }
      const baseline = normalizeLogProfile(project.log_profile);
      if (JSON.stringify(validated.profile) !== JSON.stringify(baseline)) {
        payload.log_profile = validated.profile;
      }
    }
    // #1708：字段与 key 一次回传，由父级串行提交；未改 key 时传 undefined。
    const trimmedKey = projectKey.trim();
    onSubmit(
      payload,
      canRename && trimmedKey && trimmedKey !== project.project_key ? trimmedKey : undefined,
    );
  };

  return (
    <Dialog open={isOpen} onOpenChange={(open) => !open && !isSubmitting && onClose()}>
      <DialogContent className="max-w-xl max-h-[85vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <Pencil className="h-5 w-5 text-primary" />
            编辑项目
          </DialogTitle>
          <DialogDescription>
            {canRename
              ? '字段变更与标识改名逐项落审计（仅管理员可操作），JIRA 项目键将在 plan_run 源提单时自动带出。'
              : '项目标识不可修改。字段变更逐项落审计（仅管理员可操作），JIRA 项目键将在 plan_run 源提单时自动带出。'}
          </DialogDescription>
        </DialogHeader>
        <form noValidate onSubmit={handleSubmit} className="space-y-3">
          {canRename ? (
            <div>
              <label className={FORM.label} htmlFor="edit-project-key">
                项目标识（key）
              </label>
              <Input
                id="edit-project-key"
                data-testid="edit-project-key"
                value={projectKey}
                onChange={(event) => setProjectKey(event.target.value)}
                className="font-mono"
              />
              <p className="mt-1 text-[11px] text-muted-foreground">
                改名后旧链接失效（外键不受影响），审计记录新旧 key
              </p>
            </div>
          ) : null}
          <div>
            <label className={FORM.label} htmlFor="edit-project-name">
              显示名
            </label>
            <Input
              id="edit-project-name"
              data-testid="edit-project-name"
              value={form.display_name ?? ''}
              onChange={(event) => setField('display_name', event.target.value)}
            />
          </div>
          <div className="grid grid-cols-2 gap-3">
            {EDITABLE_TEXT_FIELDS.map(([field, label]) => (
              <div key={field}>
                <label className={FORM.label} htmlFor={`edit-project-${field}`}>
                  {label}
                </label>
                <Input
                  id={`edit-project-${field}`}
                  data-testid={`edit-project-${field}`}
                  value={form[field] ?? ''}
                  onChange={(event) => setField(field, event.target.value)}
                  list={field === 'customer' ? 'edit-project-customer-options' : undefined}
                />
                {field === 'customer' ? (
                  <datalist id="edit-project-customer-options">
                    {customers.map((c) => (
                      <option key={c.key} value={c.display_name} />
                    ))}
                  </datalist>
                ) : null}
              </div>
            ))}
          </div>
          <div>
            <label className={FORM.label} htmlFor="edit-project-jira">
              JIRA 项目键
            </label>
            <Input
              id="edit-project-jira"
              data-testid="edit-project-jira"
              value={form.jira_project_key ?? ''}
              onChange={(event) => setField('jira_project_key', event.target.value)}
              placeholder="如 VFFCA；留空表示未配置"
              className="font-mono"
            />
          </div>

          <fieldset
            className="space-y-2.5 rounded-md border p-3"
            data-testid="edit-project-log-profile"
            disabled={isSeedProject}
          >
            <div className="flex items-center justify-between gap-2">
              <legend className="px-1 text-xs font-medium text-foreground">
                项目日志预设（log_profile，v{project.log_profile_version ?? 0}）
              </legend>
              {!isSeedProject ? (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="h-6 px-2 text-xs"
                  data-testid="clear-log-profile-btn"
                  onClick={() => {
                    setLogDraft(draftFromProfile(null));
                    setError('');
                  }}
                >
                  清空全部预设
                </Button>
              ) : null}
            </div>
            {isSeedProject ? (
              <p className="text-xs text-muted-foreground" data-testid="seed-log-profile-disabled">
                系统回填（SEED）项目不支持配置日志预设，请先在项目登记簿创建 USER 项目。
              </p>
            ) : (
              <>
                <p className="text-[11px] text-muted-foreground">
                  仅在 Plan 绑定本项目且全部有效目标设备均归属本项目时生效（ADR-0067）；留空字段沿用脚本默认。
                </p>
                <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                  <div>
                    <label className={FORM.label} htmlFor="edit-lp-mobilelog-size">
                      MTK mobilelog 容量上限 (MB)
                    </label>
                    <Input
                      id="edit-lp-mobilelog-size"
                      data-testid="edit-lp-mobilelog-size"
                      type="number"
                      min={MOBILELOG_SIZE_MIN}
                      max={MOBILELOG_SIZE_MAX}
                      step={1}
                      value={logDraft.mobilelog_size_mb}
                      onChange={(event) => {
                        setLogDraft((p) => ({ ...p, mobilelog_size_mb: event.target.value }));
                        setError('');
                      }}
                      placeholder={`${MOBILELOG_SIZE_MIN}–${MOBILELOG_SIZE_MAX}（留空=4096）`}
                    />
                  </div>
                  <div>
                    <label className={FORM.label} htmlFor="edit-lp-ylog-size">
                      展锐 ylog 容量上限 (MB)
                    </label>
                    <Input
                      id="edit-lp-ylog-size"
                      data-testid="edit-lp-ylog-size"
                      type="number"
                      min={YLOG_SIZE_MIN}
                      max={YLOG_SIZE_MAX}
                      step={1}
                      value={logDraft.ylog_size_mb}
                      onChange={(event) => {
                        setLogDraft((p) => ({ ...p, ylog_size_mb: event.target.value }));
                        setError('');
                      }}
                      placeholder={`${YLOG_SIZE_MIN}–${YLOG_SIZE_MAX}（留空=4096）`}
                    />
                  </div>
                  <div>
                    <label className={FORM.label} htmlFor="edit-lp-mtk-auto-start">
                      MTK mobilelog 开机自启
                    </label>
                    <select
                      id="edit-lp-mtk-auto-start"
                      data-testid="edit-lp-mtk-auto-start"
                      value={logDraft.mtk_auto_start}
                      onChange={(event) => {
                        setLogDraft((p) => ({
                          ...p,
                          mtk_auto_start: event.target.value as TriStateBool,
                        }));
                        setError('');
                      }}
                      className="h-9 w-full rounded-md border border-input bg-background px-2.5 text-sm"
                    >
                      <option value="inherit">不指定（沿用脚本默认）</option>
                      <option value="true">开启 (true)</option>
                      <option value="false">关闭 (false)</option>
                    </select>
                  </div>
                  <div>
                    <label className={FORM.label} htmlFor="edit-lp-ylog-rotate">
                      展锐 ylog 循环覆盖
                    </label>
                    <select
                      id="edit-lp-ylog-rotate"
                      data-testid="edit-lp-ylog-rotate"
                      value={logDraft.ylog_rotate}
                      onChange={(event) => {
                        setLogDraft((p) => ({
                          ...p,
                          ylog_rotate: event.target.value as TriStateBool,
                        }));
                        setError('');
                      }}
                      className="h-9 w-full rounded-md border border-input bg-background px-2.5 text-sm"
                    >
                      <option value="inherit">不指定（沿用脚本默认）</option>
                      <option value="true">开启 (true)</option>
                      <option value="false">关闭 (false)</option>
                    </select>
                  </div>
                  <div>
                    <label className={FORM.label} htmlFor="edit-lp-aee-mode">
                      MTK AEE 模式
                    </label>
                    <Input
                      id="edit-lp-aee-mode"
                      data-testid="edit-lp-aee-mode"
                      value={logDraft.aee_mode}
                      onChange={(event) => {
                        setLogDraft((p) => ({ ...p, aee_mode: event.target.value }));
                        setError('');
                      }}
                      placeholder="1–2 位数字（如 3）；留空保留设备值"
                      className="font-mono"
                    />
                  </div>
                  <div>
                    <label className={FORM.label} htmlFor="edit-lp-mtk-sublog-cmd">
                      MTK 子日志指令
                    </label>
                    <Input
                      id="edit-lp-mtk-sublog-cmd"
                      data-testid="edit-lp-mtk-sublog-cmd"
                      value={logDraft.mtk_sublog_cmd}
                      onChange={(event) => {
                        setLogDraft((p) => ({ ...p, mtk_sublog_cmd: event.target.value }));
                        setError('');
                      }}
                      placeholder="如 set_sublog_4_5_0"
                      className="font-mono"
                    />
                  </div>
                </div>
                <div className="space-y-1.5 pt-1">
                  <label className="flex items-center gap-2 text-xs font-medium text-foreground">
                    <input
                      type="checkbox"
                      data-testid="edit-lp-ylog-streams-enabled"
                      checked={logDraft.ylog_streams_enabled}
                      onChange={(event) => {
                        setLogDraft((p) => ({
                          ...p,
                          ylog_streams_enabled: event.target.checked,
                        }));
                        setError('');
                      }}
                    />
                    限制展锐 ylog 必开子流（仅勾选所需子流时覆盖脚本默认）
                  </label>
                  {logDraft.ylog_streams_enabled ? (
                    <div
                      className="flex flex-wrap items-center gap-3 pl-5 text-xs"
                      data-testid="edit-lp-ylog-streams-group"
                    >
                      {UNISOC_MANDATORY_STREAMS.map((stream) => (
                        <label key={stream} className="flex items-center gap-1 text-muted-foreground">
                          <input type="checkbox" checked disabled readOnly />
                          <span className="font-mono">{stream}</span>
                          <span>(必选)</span>
                        </label>
                      ))}
                      {UNISOC_EXTRA_STREAMS.map((stream) => {
                        const checked = logDraft.ylog_extra_streams.includes(stream);
                        return (
                          <label key={stream} className="flex items-center gap-1">
                            <input
                              type="checkbox"
                              data-testid={`edit-lp-stream-${stream}`}
                              checked={checked}
                              onChange={(event) => {
                                setLogDraft((p) => ({
                                  ...p,
                                  ylog_extra_streams: event.target.checked
                                    ? [...p.ylog_extra_streams, stream]
                                    : p.ylog_extra_streams.filter((x) => x !== stream),
                                }));
                                setError('');
                              }}
                            />
                            <span className="font-mono">{stream}</span>
                          </label>
                        );
                      })}
                    </div>
                  ) : null}
                </div>
              </>
            )}
          </fieldset>
          {error ? (
            <p className="text-sm text-destructive" role="alert">
              {error}
            </p>
          ) : null}
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              disabled={isSubmitting}
              onClick={() => onClose()}
            >
              取消
            </Button>
            <Button type="submit" disabled={isSubmitting}>
              {isSubmitting ? '保存中…' : '保存'}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
