import { useState, type FormEvent } from 'react';
import { Loader2, Upload } from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { ALERT_BOX, FORM } from '@/design-system/tokens';
import { cn } from '@/lib/utils';
import { toApiError } from '@/utils/api/client';
import {
  v2Api,
  type V2DeliveryExportOut,
  type V2DeliveryExportRequestIn,
} from '@/utils/api/v2Client';

/**
 * V2-S4 U4：B 段受控导出弹窗（#4576 §1 I5/I6、#4575）。
 *
 * - 自动绑定冻结包不可变 `manifest_sha256`（只读展示，随请求强校验提交）；
 * - 操作者填写 `target_folder_name`（非空 + 禁路径穿越/内网 IP 提示与校验）、
 *   选择 `merge_strategy` 与可选 `vendor_path_prefix`，直调
 *   `v2Api.delivery.requestExport`；
 * - 后端 400/409 等结构化错误（`code`/`message` + 附加字段）在弹窗内清晰回显；
 * - 请求 `isPending` 期间拦截 Escape / `onOpenChange(false)` / 关闭按钮，禁止
 *   关闭弹窗、清零表单状态或二次提交；关闭后重开表单状态干净复位。
 */
export interface V2DeliveryExportDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  packageId: string;
  manifestSha256: string;
  onExported?: (result: V2DeliveryExportOut) => void;
  testIdPrefix?: string;
}

const MERGE_STRATEGY_OPTIONS: ReadonlyArray<{
  value: 'create_new' | 'merge_existing';
  label: string;
}> = [
  { value: 'create_new', label: '新建目录（create_new，目标已存在则拒绝）' },
  { value: 'merge_existing', label: '并入既有目录（merge_existing，不覆盖已有代表）' },
];

type MergeStrategy = (typeof MERGE_STRATEGY_OPTIONS)[number]['value'];

interface ExportErrorDetail {
  headline: string;
  lines: string[];
}

/** 校验目标目录名：非空、禁路径穿越、禁内网 IP。 */
function validateTargetFolderName(raw: string): string | null {
  const value = raw.trim();
  if (!value) return '目标目录名不能为空';
  if (/[\\/]/.test(value) || value.includes('..')) {
    return '禁止路径穿越：目标目录名不得包含 /、\\ 或 ..';
  }
  if (/^\d{1,3}(?:\.\d{1,3}){3}$/.test(value)) {
    return '目标目录名不得使用内网 IP 地址';
  }
  return null;
}

function describeExportRequestError(error: unknown): ExportErrorDetail {
  const api = toApiError(error);
  const details =
    api.details && typeof api.details === 'object'
      ? (api.details as Record<string, unknown>)
      : {};
  const detailCode =
    typeof details.code === 'string' && details.code.trim() ? details.code.trim() : null;
  const code = detailCode ?? (api.code || undefined);
  const statusLabel =
    api.status === 400
      ? '请求无效（400）'
      : api.status === 409
        ? '状态冲突（409）'
        : api.status !== undefined
          ? `请求失败（${api.status}）`
          : '请求失败';
  const headline = `${statusLabel}：${api.message}${code ? `（code=${code}）` : ''}`;
  const lines: string[] = [];
  for (const [key, value] of Object.entries(details)) {
    if (key === 'message' || key === 'code' || value == null) continue;
    lines.push(`${key}: ${typeof value === 'string' ? value : JSON.stringify(value)}`);
  }
  return { headline, lines };
}

export function V2DeliveryExportDialog({
  open,
  onOpenChange,
  packageId,
  manifestSha256,
  onExported,
  testIdPrefix = 'v2-delivery-export',
}: V2DeliveryExportDialogProps) {
  const [targetFolderName, setTargetFolderName] = useState('');
  const [mergeStrategy, setMergeStrategy] = useState<MergeStrategy>('create_new');
  const [vendorPathPrefix, setVendorPathPrefix] = useState('');
  const [touched, setTouched] = useState(false);
  const [isPending, setIsPending] = useState(false);
  const [error, setError] = useState<ExportErrorDetail | null>(null);

  const folderError = validateTargetFolderName(targetFolderName);
  const showFolderError = touched && folderError != null;

  const resetState = () => {
    setTargetFolderName('');
    setMergeStrategy('create_new');
    setVendorPathPrefix('');
    setTouched(false);
    setError(null);
  };

  const handleOpenChange = (next: boolean) => {
    if (!next && isPending) return;
    if (!next) resetState();
    onOpenChange(next);
  };

  const handleSubmit = async (event?: FormEvent<HTMLFormElement>) => {
    event?.preventDefault();
    if (isPending) return;
    setTouched(true);
    const validation = validateTargetFolderName(targetFolderName);
    if (validation) return;
    setIsPending(true);
    setError(null);
    const payload: V2DeliveryExportRequestIn = {
      manifest_sha256: manifestSha256,
      target_folder_name: targetFolderName.trim(),
      merge_strategy: mergeStrategy,
      vendor_path_prefix: vendorPathPrefix.trim() ? vendorPathPrefix.trim() : null,
    };
    try {
      const result = await v2Api.delivery.requestExport(packageId, payload);
      setIsPending(false);
      resetState();
      onExported?.(result);
      onOpenChange(false);
    } catch (err: unknown) {
      setIsPending(false);
      setError(describeExportRequestError(err));
    }
  };

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogContent
        data-testid={`${testIdPrefix}-dialog`}
        className="max-w-xl"
        onEscapeKeyDown={(event) => {
          if (isPending) event.preventDefault();
        }}
        onInteractOutside={(event) => {
          if (isPending) event.preventDefault();
        }}
      >
        <DialogHeader>
          <DialogTitle>B 段受控导出到 15.4</DialogTitle>
          <DialogDescription>
            按冻结 manifest 将各 Build 代表日志与终稿表单写入 15.4 共享根并校验 Path
            可达性。冻结包成功导出后将推进为 EXPORTED。
          </DialogDescription>
        </DialogHeader>

        <form className="space-y-3" onSubmit={(event) => void handleSubmit(event)}>
          <div className={cn('rounded-md px-3 py-2 text-xs', ALERT_BOX.warning)}>
            <div>
              冻结包：<span className="font-mono">{packageId}</span>
            </div>
            <div className="mt-0.5">提交时将再次强校验 manifest_sha256，防止版本错位。</div>
          </div>

          <label className="block space-y-1">
            <span className={FORM.label}>manifest_sha256（冻结包不可变摘要，自动绑定只读）</span>
            <input
              type="text"
              readOnly
              aria-readonly="true"
              data-testid={`${testIdPrefix}-manifest-sha256`}
              value={manifestSha256}
              className={cn(FORM.input, 'font-mono text-xs')}
            />
          </label>

          <label className="block space-y-1">
            <span className={FORM.label}>15.4 目标目录名（单个安全目录段）</span>
            <input
              type="text"
              data-testid={`${testIdPrefix}-target-folder`}
              value={targetFolderName}
              disabled={isPending}
              onChange={(event) => {
                setTargetFolderName(event.target.value);
                setTouched(true);
              }}
              placeholder="例如 MLY-LX2_16_261126V361_1218_MonkeyYloginfo"
              className={cn(
                FORM.input,
                showFolderError && FORM.inputInvalid,
                isPending && 'opacity-60',
              )}
            />
            <span
              data-testid={`${testIdPrefix}-target-folder-hint`}
              className={cn('block', FORM.hint)}
            >
              禁止路径穿越（不得包含 /、\ 或 ..），且不得使用内网 IP 地址。
            </span>
            {showFolderError && (
              <span
                data-testid={`${testIdPrefix}-target-folder-error`}
                className={cn('block', FORM.error)}
              >
                {folderError}
              </span>
            )}
          </label>

          <label className="block space-y-1">
            <span className={FORM.label}>目录写入策略（merge_strategy）</span>
            <select
              data-testid={`${testIdPrefix}-merge-strategy`}
              value={mergeStrategy}
              disabled={isPending}
              onChange={(event) => setMergeStrategy(event.target.value as MergeStrategy)}
              className={cn(FORM.input, isPending && 'opacity-60')}
            >
              {MERGE_STRATEGY_OPTIONS.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </label>

          <label className="block space-y-1">
            <span className={FORM.label}>厂商 Path 前缀（可选，vendor_path_prefix）</span>
            <input
              type="text"
              data-testid={`${testIdPrefix}-vendor-prefix`}
              value={vendorPathPrefix}
              disabled={isPending}
              onChange={(event) => setVendorPathPrefix(event.target.value)}
              placeholder="留空 = 后端默认 STP_V2_DELIVERY_EXPORT_VENDOR_PREFIX"
              className={cn(FORM.input, isPending && 'opacity-60')}
            />
          </label>

          {error && (
            <div
              role="alert"
              data-testid={`${testIdPrefix}-error`}
              className={cn('space-y-1 rounded-md px-3 py-2 text-xs', ALERT_BOX.destructive)}
            >
              <div className="font-semibold">导出请求失败</div>
              <div>{error.headline}</div>
              {error.lines.length > 0 && (
                <ul className="list-disc space-y-0.5 pl-4 font-mono text-[11px]">
                  {error.lines.map((line, index) => (
                    <li key={`${index}-${line}`}>{line}</li>
                  ))}
                </ul>
              )}
            </div>
          )}

          <DialogFooter className="gap-2">
            <Button
              type="button"
              variant="outline"
              size="sm"
              data-testid={`${testIdPrefix}-cancel-btn`}
              disabled={isPending}
              onClick={() => handleOpenChange(false)}
            >
              取消
            </Button>
            <Button
              type="submit"
              size="sm"
              data-testid={`${testIdPrefix}-confirm-btn`}
              disabled={isPending || folderError != null}
            >
              {isPending ? (
                <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
              ) : (
                <Upload className="mr-1.5 h-3.5 w-3.5" />
              )}
              {isPending ? '提交中…' : '确认导出到 15.4'}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
