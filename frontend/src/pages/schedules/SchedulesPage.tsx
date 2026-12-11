import { useCallback, useMemo, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import {
  CheckCircle2,
  Clock,
  Edit2,
  ListChecks,
  PauseCircle,
  Play,
  Plus,
  Power,
  RefreshCw,
  SlidersHorizontal,
  Trash2,
} from 'lucide-react';
import { PageContainer, PageHeader } from '@/components/layout';
import { CronExpressionInput } from '@/components/schedule/CronExpressionInput';
import { DeviceMultiSelect } from '@/components/schedule/DeviceMultiSelect';
import { PlanSelect } from '@/components/schedule/PlanSelect';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { EmptyState, SearchEmptyState } from '@/components/ui/empty-state';
import { ErrorState } from '@/components/ui/error-state';
import {
  FilterSearchInput,
  FilterWorkbench,
  type QuickViewOption,
} from '@/components/ui/filter-bar';
import { PageSkeleton } from '@/components/ui/loading-skeleton';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import { ENTITY_LABELS } from '@/constants/entityLabels';
import { FORM, INTERACTIVE, LAYOUT, PANEL, STATUS_CHIP, TEXT } from '@/design-system';
import { useConfirm } from '@/hooks/useConfirm';
import { useToast } from '@/hooks/useToast';
import { useUrlFilterParams } from '@/hooks/useUrlFilterState';
import { cn } from '@/lib/utils';
import {
  api,
  fetchAllPlans,
  toApiError,
  type TaskSchedule,
  type TaskScheduleCreatePayload,
} from '@/utils/api';
import { fetchAllPages } from '@/utils/api/paginate';
import { planKeys, scheduleKeys } from '@/utils/api/queryKeys';
import { formatDateTimeFull } from '@/utils/format';

type ScheduleStatusFilter = 'all' | 'enabled' | 'disabled';

interface ScheduleForm {
  name: string;
  cron_expr: string;
  plan_id: string;
  deviceIds: number[];
  enabled: boolean;
}

const DEFAULT_FORM: ScheduleForm = {
  name: '',
  cron_expr: '0 2 * * *',
  plan_id: '',
  deviceIds: [],
  enabled: true,
};

export default function SchedulesPage() {
  const toast = useToast();
  const confirmDialog = useConfirm();
  const qc = useQueryClient();
  const { getString, updateParams, clearParams } = useUrlFilterParams();

  const search = getString('q', '');
  const rawStatus = getString('status', 'all');
  const statusFilter: ScheduleStatusFilter =
    rawStatus === 'enabled' || rawStatus === 'disabled' ? rawStatus : 'all';

  const [showForm, setShowForm] = useState(false);
  const [editing, setEditing] = useState<TaskSchedule | null>(null);
  const [form, setForm] = useState<ScheduleForm>(DEFAULT_FORM);
  const actionInFlight = useRef(false);
  const [actionBusy, setActionBusy] = useState(false);
  const [busyScheduleId, setBusyScheduleId] = useState<number | null>(null);

  const runGuarded = async (fn: () => Promise<void>, scheduleId?: number) => {
    if (actionInFlight.current) return;
    actionInFlight.current = true;
    setActionBusy(true);
    if (scheduleId != null) setBusyScheduleId(scheduleId);
    try {
      await fn();
    } finally {
      actionInFlight.current = false;
      setActionBusy(false);
      setBusyScheduleId(null);
    }
  };

  // C1：数据获取迁移 react-query（缓存/重试/去重与全站一致）
  // #3195（批次 B2 G3，规划单 #3497 §3）：按服务端 `total` 翻页取全量（页大小 = `le` 200）。
  const schedulesQ = useQuery({
    queryKey: scheduleKeys.list(),
    queryFn: () =>
      fetchAllPages((skip, limit) => api.schedules.list(skip, limit), 200).then((res) => res.items),
  });
  const plansQ = useQuery({
    queryKey: planKeys.list(200),
    // #3147：计划选择器要完整计划集——被 le 截断即静默少选项
    queryFn: () => fetchAllPlans(),
  });

  const schedules = useMemo(() => schedulesQ.data ?? [], [schedulesQ.data]);
  const plans = useMemo(() => plansQ.data ?? [], [plansQ.data]);
  const planNameById = useMemo(() => new Map(plans.map((p) => [p.id, p.name])), [plans]);
  const loading = schedulesQ.isLoading || plansQ.isLoading;
  const loadError = schedulesQ.isError
    ? ((schedulesQ.error as Error)?.message ?? '加载失败')
    : null;

  const loadAll = () => {
    void schedulesQ.refetch();
    void plansQ.refetch();
  };

  const enabledCount = useMemo(() => schedules.filter((s) => s.enabled).length, [schedules]);
  const disabledCount = schedules.length - enabledCount;

  const filteredSchedules = useMemo(() => {
    const q = search.trim().toLowerCase();
    return schedules.filter((s) => {
      if (statusFilter === 'enabled' && !s.enabled) return false;
      if (statusFilter === 'disabled' && s.enabled) return false;
      if (!q) return true;
      const planLabel = planNameById.get(s.plan_id) ?? `测试方案 #${s.plan_id}`;
      return (
        s.name.toLowerCase().includes(q) ||
        s.cron_expr.toLowerCase().includes(q) ||
        planLabel.toLowerCase().includes(q)
      );
    });
  }, [schedules, statusFilter, search, planNameById]);

  const hasAnyFilter = Boolean(search.trim() || statusFilter !== 'all');

  const quickViews = useMemo<QuickViewOption[]>(
    () => [
      {
        key: 'all',
        label: '全部',
        count: schedules.length,
        active: statusFilter === 'all',
        onClick: () => updateParams({ status: 'all' }, { defaults: { status: 'all' } }),
      },
      {
        key: 'enabled',
        label: '已启用',
        count: enabledCount,
        tone: 'success',
        active: statusFilter === 'enabled',
        onClick: () => updateParams({ status: 'enabled' }, { defaults: { status: 'all' } }),
      },
      {
        key: 'disabled',
        label: '已停用',
        count: disabledCount,
        active: statusFilter === 'disabled',
        onClick: () => updateParams({ status: 'disabled' }, { defaults: { status: 'all' } }),
      },
    ],
    [schedules.length, enabledCount, disabledCount, statusFilter, updateParams],
  );

  const handleSave = async () => {
    if (actionInFlight.current) return;
    if (!form.name.trim()) {
      toast.error('请填写调度名称');
      return;
    }
    if (!form.cron_expr.trim()) {
      toast.error('请填写 Cron 表达式');
      return;
    }
    const planId = Number(form.plan_id);
    if (!Number.isInteger(planId) || planId <= 0) {
      toast.error('请选择测试方案');
      return;
    }
    if (form.deviceIds.length === 0) {
      toast.error('请至少选择一台物理设备');
      return;
    }

    const payload: TaskScheduleCreatePayload = {
      name: form.name.trim(),
      cron_expr: form.cron_expr.trim(),
      enabled: form.enabled,
      plan_id: planId,
      device_ids: form.deviceIds,
    };

    await runGuarded(async () => {
      try {
        if (editing) {
          await api.schedules.update(editing.id, payload);
          toast.success('定时调度更新成功');
        } else {
          await api.schedules.create(payload);
          toast.success('定时调度创建成功');
        }
        setShowForm(false);
        setEditing(null);
        setForm(DEFAULT_FORM);
        void qc.invalidateQueries({ queryKey: scheduleKeys.list() });
      } catch (err: unknown) {
        toast.error(toApiError(err).message);
      }
    });
  };

  const handleDelete = async (id: number) => {
    if (actionInFlight.current) return;
    if (!(await confirmDialog({ description: '确定要删除此定时调度吗？', variant: 'destructive' }))) {
      return;
    }
    await runGuarded(async () => {
      try {
        await api.schedules.delete(id);
        void qc.invalidateQueries({ queryKey: scheduleKeys.list() });
      } catch (err: unknown) {
        toast.error(toApiError(err).message);
      }
    }, id);
  };

  const handleToggle = async (id: number) => {
    await runGuarded(async () => {
      try {
        await api.schedules.toggle(id);
        void qc.invalidateQueries({ queryKey: scheduleKeys.list() });
      } catch (err: unknown) {
        toast.error(toApiError(err).message);
      }
    }, id);
  };

  const handleRunNow = async (id: number) => {
    await runGuarded(async () => {
      try {
        const res = await api.schedules.runNow(id);
        const planRunId = res.plan_run_id;
        if (planRunId) {
          toast.success(`测试方案已触发，任务 ID: #${planRunId}`);
        } else {
          toast.success('测试方案已触发');
        }
      } catch (err: unknown) {
        toast.error(toApiError(err).message);
      }
    }, id);
  };

  const openEdit = (s: TaskSchedule) => {
    setEditing(s);
    setForm({
      name: s.name,
      cron_expr: s.cron_expr,
      plan_id: s.plan_id ? String(s.plan_id) : '',
      deviceIds: s.device_ids || [],
      enabled: s.enabled,
    });
    setShowForm(true);
  };

  const openCreate = () => {
    setEditing(null);
    setForm(DEFAULT_FORM);
    setShowForm(true);
  };

  const closeForm = useCallback(() => {
    setShowForm(false);
    setEditing(null);
    setForm(DEFAULT_FORM);
  }, []);

  if (loading) {
    return (
      <PageContainer width="content">
        <PageHeader title={ENTITY_LABELS.schedule} />
        <PageSkeleton>
          <PageSkeleton.Block size="md" />
          <PageSkeleton.Block size="lg" />
        </PageSkeleton>
      </PageContainer>
    );
  }

  if (loadError) {
    return (
      <PageContainer width="content">
        <PageHeader
          title={ENTITY_LABELS.schedule}
          action={
            <Button onClick={loadAll} size="sm">
              <RefreshCw className="mr-1.5 h-4 w-4" />
              重试
            </Button>
          }
        />
        <ErrorState
          title="加载定时调度失败"
          description={loadError}
          onRetry={loadAll}
        />
      </PageContainer>
    );
  }

  return (
    // #750：保留外层溢出兜底与表格 min-h-[240px]，保证窄屏（如 1024×600）下整页始终可达。
    <PageContainer
      width="content"
      scrollable={false}
      className={cn(LAYOUT.pageGap, 'min-h-0 overflow-auto')}
    >
      <PageHeader
        title={ENTITY_LABELS.schedule}
        action={
          <Button onClick={openCreate} size="sm" className="shrink-0">
            <Plus className="mr-1.5 h-4 w-4" />
            新建定时调度
          </Button>
        }
      />

      <Dialog
        open={showForm}
        onOpenChange={(open) => {
          if (!open) closeForm();
        }}
      >
        <DialogContent className="max-w-xl" data-testid="schedule-form-dialog">
          <DialogHeader>
            <DialogTitle>{editing ? '编辑定时调度' : '新建定时调度'}</DialogTitle>
            <DialogDescription>
              按 Cron 周期自动触发指定测试方案。
            </DialogDescription>
          </DialogHeader>

          <div className="space-y-4 py-1">
            <div>
              <label
                htmlFor="schedule-name"
                className={cn('mb-1 block text-sm font-medium', TEXT.body)}
              >
                调度名称
              </label>
              <input
                id="schedule-name"
                type="text"
                value={form.name}
                onChange={(e) => setForm({ ...form, name: e.target.value })}
                placeholder="例如：每日凌晨 Monkey 回归"
                className={FORM.input}
              />
            </div>

            <div>
              <label
                htmlFor="schedule-cron"
                className={cn('mb-1 block text-sm font-medium', TEXT.body)}
              >
                Cron 表达式
              </label>
              <CronExpressionInput
                value={form.cron_expr}
                onChange={(v) => setForm({ ...form, cron_expr: v })}
              />
            </div>

            <div>
              <label
                htmlFor="schedule-plan"
                className={cn('mb-1 block text-sm font-medium', TEXT.body)}
              >
                测试方案
              </label>
              {/* #627：原生 select 在方案数量上升后难定位，保持可搜索单选 */}
              <PlanSelect
                id="schedule-plan"
                plans={plans}
                selectedId={form.plan_id}
                onChange={(planId) => setForm({ ...form, plan_id: planId })}
                loading={plansQ.isLoading}
              />
            </div>

            {/* ADR-0055 选机模式声明：当前基线仅落库 fixed 固定名单，动态 selector 待 #2909 迁移接入 */}
            <div className="space-y-1.5">
              <span className={cn('block text-sm font-medium', TEXT.body)}>选机模式</span>
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                <div
                  data-testid="schedule-mode-fixed"
                  className="flex items-start gap-2 rounded-lg border border-primary/50 bg-primary/5 p-2.5 text-xs"
                >
                  <ListChecks className="mt-0.5 h-4 w-4 shrink-0 text-primary" />
                  <div className="min-w-0">
                    <div className="flex items-center gap-1.5 font-medium text-foreground">
                      <span>固定名单</span>
                      <span className={cn('rounded px-1 py-0.2 font-mono text-[10px]', STATUS_CHIP.primary)}>
                        fixed
                      </span>
                    </div>
                    <p className={cn('mt-0.5 leading-snug', TEXT.caption)}>
                      每次触发按已选物理设备 ID 集合派发。
                    </p>
                  </div>
                </div>
                <div
                  data-testid="schedule-mode-selector"
                  aria-disabled="true"
                  className="flex items-start gap-2 rounded-lg border border-border/70 bg-muted/30 p-2.5 text-xs opacity-75"
                >
                  <SlidersHorizontal className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" />
                  <div className="min-w-0">
                    <div className="flex items-center gap-1.5 font-medium text-muted-foreground">
                      <span>动态条件</span>
                      <span className={cn('rounded px-1 py-0.2 text-[10px]', STATUS_CHIP.muted)}>
                        待 #2909 接入
                      </span>
                    </div>
                    <p className={cn('mt-0.5 leading-snug', TEXT.caption)}>
                      按项目 / 型号 / 空闲态实时筛选（ADR-0055 依赖库表迁移）。
                    </p>
                  </div>
                </div>
              </div>
            </div>

            <div>
              <span className={cn('mb-1 block text-sm font-medium', TEXT.body)}>
                物理设备（固定名单，可多选）
              </span>
              <DeviceMultiSelect
                selectedIds={form.deviceIds}
                onChange={(ids) => setForm({ ...form, deviceIds: ids })}
              />
            </div>

            <div className="flex items-center gap-2 pt-1">
              <input
                id="schedule-enabled"
                type="checkbox"
                checked={form.enabled}
                onChange={(e) => setForm({ ...form, enabled: e.target.checked })}
                className="rounded"
              />
              <label htmlFor="schedule-enabled" className={cn('text-sm', TEXT.body)}>
                {editing ? '启用定时调度' : '创建后立即启用'}
              </label>
            </div>
          </div>

          <DialogFooter>
            <Button variant="outline" size="sm" onClick={closeForm}>
              取消
            </Button>
            <Button onClick={handleSave} size="sm" disabled={actionBusy}>
              保存
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <div className="shrink-0">
        <FilterWorkbench
          quickViews={quickViews}
          matchSummary={`共 ${filteredSchedules.length} / ${schedules.length} 条调度`}
          hasAnyActiveFilter={hasAnyFilter}
          onResetAll={() => clearParams(['q', 'status'])}
        >
          <FilterSearchInput
            id="schedule-search-input"
            value={search}
            onChange={(nextVal) => updateParams({ q: nextVal })}
            placeholder="搜索调度名称、测试方案或 Cron 表达式…"
            ariaLabel="搜索定时调度"
            testId="schedule-search"
          />
        </FilterWorkbench>
      </div>

      {schedules.length === 0 ? (
        <EmptyState
          title="还没有定时调度"
          description="创建定时调度以按 Cron 自动触发测试方案"
          action={
            <Button onClick={openCreate} size="sm">
              <Plus className="mr-1.5 h-4 w-4" />
              新建定时调度
            </Button>
          }
          icon={<Clock className="h-16 w-16" />}
        />
      ) : filteredSchedules.length === 0 ? (
        search.trim() ? (
          <SearchEmptyState keyword={search.trim()} />
        ) : (
          <EmptyState
            title="没有匹配的定时调度"
            description="当前状态筛选下暂无定时调度"
            action={
              <Button variant="outline" size="sm" onClick={() => clearParams(['q', 'status'])}>
                重置筛选
              </Button>
            }
            icon={<Clock className="h-16 w-16" />}
          />
        )
      ) : (
        // #750：min-h-[240px] 兜住塌缩，与 PageContainer overflow-auto 配合保证表格可达。
        <div className={cn(PANEL.root, 'min-h-[240px] flex-1 overflow-auto')}>
          <Table className="min-w-[820px]">
            <TableHeader>
              <TableRow className="border-b bg-muted/50 hover:bg-muted/50">
                <TableHead className={cn('px-4 py-3 text-left font-medium', TEXT.subtitle)}>
                  调度名称
                </TableHead>
                <TableHead className={cn('px-4 py-3 text-left font-medium', TEXT.subtitle)}>
                  测试方案
                </TableHead>
                <TableHead className={cn('px-4 py-3 text-left font-medium', TEXT.subtitle)}>
                  Cron
                </TableHead>
                <TableHead className={cn('px-4 py-3 text-left font-medium', TEXT.subtitle)}>
                  选机模式
                </TableHead>
                <TableHead className={cn('px-4 py-3 text-left font-medium', TEXT.subtitle)}>
                  调度对象
                </TableHead>
                <TableHead className={cn('px-4 py-3 text-left font-medium', TEXT.subtitle)}>
                  状态
                </TableHead>
                <TableHead className={cn('px-4 py-3 text-left font-medium', TEXT.subtitle)}>
                  下次执行
                </TableHead>
                <TableHead className={cn('px-4 py-3 text-right font-medium', TEXT.subtitle)}>
                  操作
                </TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {filteredSchedules.map((s) => {
                const rowBusy = busyScheduleId === s.id;
                const planLabel = planNameById.get(s.plan_id) ?? `测试方案 #${s.plan_id}`;
                return (
                  <TableRow key={s.id} className="border-b hover:bg-muted/30">
                    <TableCell className={cn('px-4 py-3 font-medium', TEXT.heading)}>
                      {s.name}
                    </TableCell>
                    <TableCell className={cn('max-w-[220px] truncate px-4 py-3', TEXT.body)}>
                      {planLabel}
                    </TableCell>
                    <TableCell className={cn('px-4 py-3 font-mono text-xs', TEXT.subtitle)}>
                      {s.cron_expr}
                    </TableCell>
                    <TableCell className="px-4 py-3">
                      <span
                        title="fixed：固定设备名单"
                        className={cn(
                          'inline-flex whitespace-nowrap rounded px-2 py-0.5 text-xs font-medium',
                          STATUS_CHIP.muted,
                        )}
                      >
                        固定名单
                      </span>
                    </TableCell>
                    <TableCell className={cn('px-4 py-3 text-xs tabular-nums', TEXT.subtitle)}>
                      {(s.device_ids || []).length} 台设备
                    </TableCell>
                    <TableCell className="px-4 py-3">
                      <Badge
                        variant={s.enabled ? 'success' : 'secondary'}
                        className="gap-1 whitespace-nowrap"
                      >
                        {s.enabled ? (
                          <CheckCircle2 className="h-3 w-3" aria-hidden />
                        ) : (
                          <PauseCircle className="h-3 w-3" aria-hidden />
                        )}
                        <span>{s.enabled ? '已启用' : '已停用'}</span>
                      </Badge>
                    </TableCell>
                    <TableCell className={cn('px-4 py-3 text-xs tabular-nums', TEXT.subtitle)}>
                      {s.next_run_at ? formatDateTimeFull(s.next_run_at) : '—'}
                    </TableCell>
                    <TableCell className="px-4 py-3 text-right">
                      <div className="flex items-center justify-end gap-1">
                        <button
                          type="button"
                          onClick={() => handleRunNow(s.id)}
                          disabled={rowBusy}
                          title="立即执行"
                          aria-label="立即执行"
                          className={cn(
                            'rounded p-1.5',
                            INTERACTIVE.iconButton,
                            'hover:text-primary',
                            rowBusy && 'pointer-events-none opacity-50',
                          )}
                        >
                          <Play className="h-4 w-4" />
                        </button>
                        <button
                          type="button"
                          onClick={() => handleToggle(s.id)}
                          disabled={rowBusy}
                          title="切换状态"
                          aria-label="切换状态"
                          className={cn(
                            'rounded p-1.5',
                            INTERACTIVE.iconButton,
                            'hover:text-warning',
                            rowBusy && 'pointer-events-none opacity-50',
                          )}
                        >
                          <Power className="h-4 w-4" />
                        </button>
                        <button
                          type="button"
                          onClick={() => openEdit(s)}
                          title="编辑"
                          aria-label="编辑"
                          className={cn('rounded p-1.5', INTERACTIVE.iconButton)}
                        >
                          <Edit2 className="h-4 w-4" />
                        </button>
                        <button
                          type="button"
                          onClick={() => handleDelete(s.id)}
                          disabled={rowBusy}
                          title="删除"
                          aria-label="删除"
                          className={cn(
                            'rounded p-1.5',
                            INTERACTIVE.iconDanger,
                            rowBusy && 'pointer-events-none opacity-50',
                          )}
                        >
                          <Trash2 className="h-4 w-4" />
                        </button>
                      </div>
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </div>
      )}
    </PageContainer>
  );
}
