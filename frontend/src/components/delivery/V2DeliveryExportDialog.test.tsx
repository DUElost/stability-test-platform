import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { useState } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '@/utils/api/client';
import { V2DeliveryExportDialog } from './V2DeliveryExportDialog';

const mocks = vi.hoisted(() => ({
  requestExport: vi.fn(),
}));

vi.mock('@/utils/api/v2Client', () => ({
  v2Api: {
    delivery: {
      requestExport: (...args: unknown[]) => mocks.requestExport(...args),
    },
  },
}));

const PACKAGE_ID = 'dlv_20261222_010203_abcdef12';
const MANIFEST_SHA =
  '0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef';

function exportResult(overrides: Record<string, unknown> = {}) {
  return {
    export_id: 'exp_001',
    package_id: PACKAGE_ID,
    root_plan_run_id: 100,
    manifest_sha256: MANIFEST_SHA,
    target_folder_name: 'Target_Folder_01',
    merge_strategy: 'create_new',
    vendor_path_prefix: null,
    attempt: 1,
    status: 'PENDING',
    created_at: '2026-12-22T01:03:00Z',
    started_at: null,
    completed_at: null,
    claim_expires_at: null,
    exporter_host_id: null,
    requested_by: 'tester',
    error_code: null,
    error_detail: null,
    receipt: null,
    ...overrides,
  };
}

function renderDialog(overrides: {
  onOpenChange?: (open: boolean) => void;
  onExported?: (result: unknown) => void;
} = {}) {
  const onOpenChange = overrides.onOpenChange ?? vi.fn();
  const onExported = overrides.onExported ?? vi.fn();
  const view = render(
    <V2DeliveryExportDialog
      open
      onOpenChange={onOpenChange}
      packageId={PACKAGE_ID}
      manifestSha256={MANIFEST_SHA}
      onExported={onExported}
    />,
  );
  return { ...view, onOpenChange, onExported };
}

describe('V2DeliveryExportDialog', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.requestExport.mockReset();
    mocks.requestExport.mockResolvedValue(exportResult());
  });

  it('binds readonly manifest_sha256, shows guidance and blocks submit until folder is valid', () => {
    renderDialog();

    const manifest = screen.getByTestId('v2-delivery-export-manifest-sha256');
    expect(manifest).toHaveValue(MANIFEST_SHA);
    expect(manifest).toHaveAttribute('readonly');

    const folder = screen.getByTestId('v2-delivery-export-target-folder');
    const confirm = screen.getByTestId('v2-delivery-export-confirm-btn');
    expect(confirm).toBeDisabled();
    expect(screen.getByTestId('v2-delivery-export-target-folder-hint').textContent).toContain(
      '路径穿越',
    );
    expect(screen.getByTestId('v2-delivery-export-target-folder-hint').textContent).toContain(
      '内网 IP',
    );

    fireEvent.change(folder, { target: { value: '../escape' } });
    expect(screen.getByTestId('v2-delivery-export-target-folder-error').textContent).toContain(
      '禁止路径穿越',
    );
    expect(confirm).toBeDisabled();

    fireEvent.change(folder, { target: { value: '10.0.0.5' } });
    expect(screen.getByTestId('v2-delivery-export-target-folder-error').textContent).toContain(
      '内网 IP',
    );
    expect(confirm).toBeDisabled();

    fireEvent.change(folder, { target: { value: 'Target_Folder_01' } });
    expect(screen.queryByTestId('v2-delivery-export-target-folder-error')).not.toBeInTheDocument();
    expect(confirm).toBeEnabled();
  });

  it('submits manifest_sha256, trimmed target folder, merge strategy and optional vendor prefix', async () => {
    const { onExported, onOpenChange } = renderDialog();

    fireEvent.change(screen.getByTestId('v2-delivery-export-target-folder'), {
      target: { value: '  Target_Folder_01  ' },
    });
    fireEvent.change(screen.getByTestId('v2-delivery-export-merge-strategy'), {
      target: { value: 'merge_existing' },
    });
    fireEvent.change(screen.getByTestId('v2-delivery-export-vendor-prefix'), {
      target: { value: '  /home/vendor/prefix  ' },
    });
    fireEvent.click(screen.getByTestId('v2-delivery-export-confirm-btn'));

    await waitFor(() =>
      expect(mocks.requestExport).toHaveBeenCalledWith(PACKAGE_ID, {
        manifest_sha256: MANIFEST_SHA,
        target_folder_name: 'Target_Folder_01',
        merge_strategy: 'merge_existing',
        vendor_path_prefix: '/home/vendor/prefix',
      }),
    );
    await waitFor(() => expect(onExported).toHaveBeenCalledWith(exportResult()));
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(screen.getByTestId('v2-delivery-export-target-folder')).toHaveValue('');
  });

  it('renders backend 400/409 structured errors inline and keeps form values', async () => {
    mocks.requestExport.mockRejectedValueOnce(
      new ApiError('delivery_export_slot_busy', '已有在途导出任务', {
        status: 409,
        details: {
          code: 'delivery_export_slot_busy',
          message: '已有在途导出任务',
          active_export_id: 'exp_009',
        },
      }),
    );
    const { onOpenChange } = renderDialog();

    fireEvent.change(screen.getByTestId('v2-delivery-export-target-folder'), {
      target: { value: 'Target_Folder_01' },
    });
    fireEvent.click(screen.getByTestId('v2-delivery-export-confirm-btn'));

    const errorBox = await screen.findByTestId('v2-delivery-export-error');
    expect(errorBox.textContent).toContain('状态冲突（409）');
    expect(errorBox.textContent).toContain('code=delivery_export_slot_busy');
    expect(errorBox.textContent).toContain('已有在途导出任务');
    expect(errorBox.textContent).toContain('active_export_id: exp_009');
    expect(screen.getByTestId('v2-delivery-export-dialog')).toBeInTheDocument();
    expect(screen.getByTestId('v2-delivery-export-target-folder')).toHaveValue(
      'Target_Folder_01',
    );
    expect(onOpenChange).not.toHaveBeenCalledWith(false);

    mocks.requestExport.mockRejectedValueOnce(
      new ApiError('invalid_target_folder', '目标目录名非法', {
        status: 400,
        details: { code: 'invalid_target_folder', message: '目标目录名非法' },
      }),
    );
    fireEvent.click(screen.getByTestId('v2-delivery-export-confirm-btn'));
    await waitFor(() =>
      expect(screen.getByTestId('v2-delivery-export-error').textContent).toContain(
        '请求无效（400）',
      ),
    );
  });

  it('blocks Escape, cancel and duplicate submit while pending without clearing form state', async () => {
    let resolveExport: ((value: unknown) => void) | null = null;
    mocks.requestExport.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveExport = resolve;
        }),
    );
    const { onOpenChange } = renderDialog();

    const folder = screen.getByTestId('v2-delivery-export-target-folder');
    fireEvent.change(folder, { target: { value: 'Target_Folder_01' } });
    fireEvent.click(screen.getByTestId('v2-delivery-export-confirm-btn'));

    await waitFor(() => expect(mocks.requestExport).toHaveBeenCalledTimes(1));
    const confirm = screen.getByTestId('v2-delivery-export-confirm-btn');
    const cancel = screen.getByTestId('v2-delivery-export-cancel-btn');
    expect(confirm).toBeDisabled();
    expect(confirm).toHaveTextContent('提交中…');
    expect(cancel).toBeDisabled();
    expect(folder).toBeDisabled();

    fireEvent.keyDown(document, { key: 'Escape', code: 'Escape' });
    fireEvent.keyDown(screen.getByTestId('v2-delivery-export-dialog'), {
      key: 'Escape',
      code: 'Escape',
    });
    fireEvent.click(cancel);
    fireEvent.click(confirm);
    fireEvent.submit(screen.getByTestId('v2-delivery-export-dialog').querySelector('form')!);

    expect(screen.getByTestId('v2-delivery-export-dialog')).toBeInTheDocument();
    expect(folder).toHaveValue('Target_Folder_01');
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
    expect(mocks.requestExport).toHaveBeenCalledTimes(1);

    await act(async () => {
      resolveExport?.(exportResult());
      await Promise.resolve();
    });
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
  });

  it('resets form state cleanly after cancel/close and reopen', () => {
    function Harness() {
      const [open, setOpen] = useState(true);
      return (
        <>
          <button type="button" data-testid="dialog-reopen" onClick={() => setOpen(true)}>
            重开
          </button>
          <V2DeliveryExportDialog
            open={open}
            onOpenChange={setOpen}
            packageId={PACKAGE_ID}
            manifestSha256={MANIFEST_SHA}
          />
        </>
      );
    }
    render(<Harness />);

    fireEvent.change(screen.getByTestId('v2-delivery-export-target-folder'), {
      target: { value: 'Target_Folder_01' },
    });
    fireEvent.change(screen.getByTestId('v2-delivery-export-merge-strategy'), {
      target: { value: 'merge_existing' },
    });
    fireEvent.change(screen.getByTestId('v2-delivery-export-vendor-prefix'), {
      target: { value: '/prefix' },
    });
    fireEvent.click(screen.getByTestId('v2-delivery-export-cancel-btn'));
    expect(screen.queryByTestId('v2-delivery-export-dialog')).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('dialog-reopen'));
    expect(screen.getByTestId('v2-delivery-export-target-folder')).toHaveValue('');
    expect(screen.getByTestId('v2-delivery-export-merge-strategy')).toHaveValue('create_new');
    expect(screen.getByTestId('v2-delivery-export-vendor-prefix')).toHaveValue('');
    expect(screen.getByTestId('v2-delivery-export-confirm-btn')).toBeDisabled();
    expect(screen.queryByTestId('v2-delivery-export-error')).not.toBeInTheDocument();
  });
});
