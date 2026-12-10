import { useMemo, useState } from 'react';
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
import { ALERT_BANNER, FORM } from '@/design-system/tokens';
import { cn } from '@/lib/utils';
import type {
  PlanRunAttachChildInput,
  PlanRunDeriveChildInput,
  PlanRunMinimapDevice,
  PlanRunTargetDeviceScope,
} from '@/utils/api/types';

interface DeriveDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  currentRunId: number;
  devices: PlanRunMinimapDevice[];
  initialDeviceIds?: number[];
  isDeriving?: boolean;
  onDeriveChild: (payload: PlanRunDeriveChildInput) => Promise<unknown>;
}

function DeriveChildDialogBody({
  currentRunId,
  devices,
  initialDeviceIds,
  isDeriving = false,
  onClose,
  onDeriveChild,
}: {
  currentRunId: number;
  devices: PlanRunMinimapDevice[];
  initialDeviceIds?: number[];
  isDeriving?: boolean;
  onClose: () => void;
  onDeriveChild: (payload: PlanRunDeriveChildInput) => Promise<unknown>;
}) {
  const failedDeviceIds = useMemo(
    () =>
      devices
        .filter((d) => {
          const s = (d.job_exec_status ?? '').toUpperCase();
          return s === 'FAILED' || s === 'ABORTED' || s === 'UNKNOWN';
        })
        .map((d) => d.device_id),
    [devices],
  );

  const [deriveRole, setDeriveRole] = useState<'catchup' | 'append'>('catchup');
  const [deriveScope, setDeriveScope] = useState<PlanRunTargetDeviceScope>('failed_only');
  const [selectedDeviceIds, setSelectedDeviceIds] = useState<number[]>(
    () => (initialDeviceIds && initialDeviceIds.length > 0 ? initialDeviceIds : failedDeviceIds),
  );
  const [manualDeviceIds, setManualDeviceIds] = useState('');
  const [useRootRemaining, setUseRootRemaining] = useState(true);
  const [customTimeout, setCustomTimeout] = useState('3600');
  const [deriveError, setDeriveError] = useState<string | null>(null);

  const toggleDeviceId = (deviceId: number) => {
    setSelectedDeviceIds((prev) =>
      prev.includes(deviceId) ? prev.filter((id) => id !== deviceId) : [...prev, deviceId],
    );
  };

  const resolvedDeviceIds = useMemo(() => {
    const manual = manualDeviceIds
      .split(/[,\s]+/)
      .map((part) => Number.parseInt(part.trim(), 10))
      .filter((num) => Number.isInteger(num) && num > 0);
    return Array.from(new Set([...selectedDeviceIds, ...manual]));
  }, [selectedDeviceIds, manualDeviceIds]);

  const handleSubmit = async () => {
    setDeriveError(null);
    if (resolvedDeviceIds.length === 0) {
      setDeriveError('请至少选择或输入 1 台目标设备 ID');
      return;
    }
    let timeoutSeconds: number | null = null;
    if (!useRootRemaining) {
      const parsed = Number.parseInt(customTimeout, 10);
      if (!Number.isInteger(parsed) || parsed <= 0) {
        setDeriveError('自定义超时时长必须为正整数（> 0 秒）');
        return;
      }
      timeoutSeconds = parsed;
    }
    try {
      await onDeriveChild({
        chain_role: deriveRole,
        device_ids: resolvedDeviceIds,
        target_device_scope: deriveScope,
        use_root_remaining_timeout: useRootRemaining,
        ...(timeoutSeconds != null ? { timeout_seconds: timeoutSeconds } : {}),
      });
      onClose();
    } catch (err: unknown) {
      setDeriveError(err instanceof Error ? err.message : String(err));
    }
  };

  return (
    <DialogContent>
      <DialogHeader>
        <DialogTitle>派生子计划（Catch-up / Append）</DialogTitle>
        <DialogDescription>
          基于当前 PlanRun #{currentRunId} 派生独立子 PlanRun（run_type=MANUAL），不修改原 Run 的 JobInstance。
        </DialogDescription>
      </DialogHeader>
      <div className="space-y-3 text-xs">
        <div className="grid grid-cols-2 gap-2">
          <label className="space-y-1">
            <span className="font-medium">子计划角色</span>
            <select
              aria-label="子计划角色"
              value={deriveRole}
              onChange={(e) => setDeriveRole(e.target.value as 'catchup' | 'append')}
              className={cn(FORM.select, 'w-full px-2 py-1.5 text-xs')}
            >
              <option value="catchup">catchup（掉队补跑）</option>
              <option value="append">append（追加测试）</option>
            </select>
          </label>
          <label className="space-y-1">
            <span className="font-medium">目标设备范围</span>
            <select
              aria-label="目标设备范围"
              value={deriveScope}
              onChange={(e) => setDeriveScope(e.target.value as PlanRunTargetDeviceScope)}
              className={cn(FORM.select, 'w-full px-2 py-1.5 text-xs')}
            >
              <option value="failed_only">failed_only（仅失败设备）</option>
              <option value="manual_subset">manual_subset（手工子集）</option>
              <option value="survivors">survivors（存活设备）</option>
              <option value="all">all（全量设备）</option>
              <option value="succeeded_only">succeeded_only（仅成功设备）</option>
            </select>
          </label>
        </div>

        {devices.length > 0 && (
          <div className="space-y-1">
            <div className="flex items-center justify-between">
              <span className="font-medium">选择设备（已选 {selectedDeviceIds.length} 台）</span>
              <div className="flex gap-2">
                <button
                  type="button"
                  className="text-primary hover:underline"
                  onClick={() => setSelectedDeviceIds(failedDeviceIds)}
                >
                  选失败设备
                </button>
                <button
                  type="button"
                  className="text-primary hover:underline"
                  onClick={() => setSelectedDeviceIds(devices.map((d) => d.device_id))}
                >
                  全选
                </button>
              </div>
            </div>
            <div className="max-h-28 space-y-1 overflow-y-auto rounded-md border border-border p-2">
              {devices.map((d) => (
                <label key={d.device_id} className="flex cursor-pointer items-center gap-2">
                  <input
                    type="checkbox"
                    checked={selectedDeviceIds.includes(d.device_id)}
                    onChange={() => toggleDeviceId(d.device_id)}
                  />
                  <span>
                    #{d.device_id} {d.device_serial ?? ''} ({d.job_exec_status})
                  </span>
                </label>
              ))}
            </div>
          </div>
        )}

        <label className="block space-y-1">
          <span className="font-medium">补充设备 ID（逗号分隔，可选）</span>
          <Input
            value={manualDeviceIds}
            onChange={(e) => setManualDeviceIds(e.target.value)}
            placeholder="例如：101, 102"
          />
        </label>

        <div className="space-y-1.5">
          <label className="flex cursor-pointer items-center gap-2">
            <input
              type="checkbox"
              checked={useRootRemaining}
              onChange={(e) => setUseRootRemaining(e.target.checked)}
            />
            <span>沿用主计划剩余时长（若剩余 &lt;= 0 后端将拒绝）</span>
          </label>
          {!useRootRemaining && (
            <label className="block space-y-1">
              <span className="font-medium">自定义超时时长（秒）</span>
              <Input
                type="number"
                min={1}
                value={customTimeout}
                onChange={(e) => setCustomTimeout(e.target.value)}
              />
            </label>
          )}
        </div>

        {deriveError && (
          <div
            data-testid="derive-child-error"
            className={cn('rounded-md px-2.5 py-2 text-xs', ALERT_BANNER.destructive)}
          >
            {deriveError}
          </div>
        )}
      </div>
      <DialogFooter>
        <Button type="button" variant="outline" onClick={onClose}>
          取消
        </Button>
        <Button
          type="button"
          data-testid="derive-child-submit"
          disabled={isDeriving}
          onClick={() => void handleSubmit()}
        >
          {isDeriving ? '派生中…' : '确认派生'}
        </Button>
      </DialogFooter>
    </DialogContent>
  );
}

export function DeriveChildDialog({
  open,
  onOpenChange,
  currentRunId,
  devices,
  initialDeviceIds,
  isDeriving = false,
  onDeriveChild,
}: DeriveDialogProps) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      {open && (
        <DeriveChildDialogBody
          currentRunId={currentRunId}
          devices={devices}
          initialDeviceIds={initialDeviceIds}
          isDeriving={isDeriving}
          onClose={() => onOpenChange(false)}
          onDeriveChild={onDeriveChild}
        />
      )}
    </Dialog>
  );
}

interface AttachDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  currentRunId: number;
  isAttaching?: boolean;
  onAttachChild: (payload: PlanRunAttachChildInput) => Promise<unknown>;
}

function AttachChildDialogBody({
  currentRunId,
  isAttaching = false,
  onClose,
  onAttachChild,
}: {
  currentRunId: number;
  isAttaching?: boolean;
  onClose: () => void;
  onAttachChild: (payload: PlanRunAttachChildInput) => Promise<unknown>;
}) {
  const [attachChildId, setAttachChildId] = useState('');
  const [attachError, setAttachError] = useState<string | null>(null);

  const handleSubmit = async () => {
    setAttachError(null);
    const parsed = Number.parseInt(attachChildId.trim(), 10);
    if (!Number.isInteger(parsed) || parsed <= 0) {
      setAttachError('请输入有效的子 PlanRun ID（正整数）');
      return;
    }
    if (parsed === currentRunId) {
      setAttachError('不能将当前 PlanRun 挂载到自身');
      return;
    }
    try {
      await onAttachChild({ child_plan_run_id: parsed });
      onClose();
    } catch (err: unknown) {
      setAttachError(err instanceof Error ? err.message : String(err));
    }
  };

  return (
    <DialogContent>
      <DialogHeader>
        <DialogTitle>事后归并挂载子计划</DialogTitle>
        <DialogDescription>
          仅限终态、无子节点且尚未归属其他树的孤立 PlanRun；挂载后保留其原 run_type，不搬迁物理日志目录。
        </DialogDescription>
      </DialogHeader>
      <div className="space-y-3 text-xs">
        <label className="block space-y-1">
          <span className="font-medium">待挂载 PlanRun ID</span>
          <Input
            type="number"
            min={1}
            data-testid="attach-child-id-input"
            value={attachChildId}
            onChange={(e) => setAttachChildId(e.target.value)}
            placeholder="输入孤立终态 PlanRun ID"
          />
        </label>
        {attachError && (
          <div
            data-testid="attach-child-error"
            className={cn('rounded-md px-2.5 py-2 text-xs', ALERT_BANNER.destructive)}
          >
            {attachError}
          </div>
        )}
      </div>
      <DialogFooter>
        <Button type="button" variant="outline" onClick={onClose}>
          取消
        </Button>
        <Button
          type="button"
          data-testid="attach-child-submit"
          disabled={isAttaching}
          onClick={() => void handleSubmit()}
        >
          {isAttaching ? '挂载中…' : '确认挂载'}
        </Button>
      </DialogFooter>
    </DialogContent>
  );
}

export function AttachChildDialog({
  open,
  onOpenChange,
  currentRunId,
  isAttaching = false,
  onAttachChild,
}: AttachDialogProps) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      {open && (
        <AttachChildDialogBody
          currentRunId={currentRunId}
          isAttaching={isAttaching}
          onClose={() => onOpenChange(false)}
          onAttachChild={onAttachChild}
        />
      )}
    </Dialog>
  );
}
