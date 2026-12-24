import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { useState } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { planRunKeys, v2Keys } from '@/utils/api/queryKeys';
import type { PlanRun } from '@/utils/api/types';

const mocks = vi.hoisted(() => ({
  abort: vi.fn(),
  toast: {
    success: vi.fn(),
    error: vi.fn(),
    info: vi.fn(),
    action: vi.fn(),
    promise: vi.fn(),
  },
}));

vi.mock('@/utils/api/v2Client', () => ({
  v2Api: {
    planRuns: {
      abort: (...args: unknown[]) => mocks.abort(...args),
    },
  },
}));

vi.mock('@/hooks/useToast', () => ({
  useToast: () => mocks.toast,
}));

import { V2AbortDialogContent } from './V2AbortDialogContent';
import { PlanRunAbortDialog } from './PlanRunAbortDialog';

function makeRun(overrides: Partial<PlanRun> = {}): PlanRun {
  return {
    id: 42,
    plan_id: 1,
    status: 'RUNNING',
    run_type: 'MANUAL',
    started_at: '2026-12-22T00:00:00Z',
    ended_at: null,
    ...overrides,
  };
}

function abortResult(overrides: Record<string, unknown> = {}) {
  return {
    plan_run_id: 42,
    status: 'RUNNING',
    execution_engine: 'v2',
    aborted_jobs: [],
    abort_requested_jobs: [11],
    command_results: [],
    skipped_jobs: [],
    commands_published: 1,
    commands_failed: 0,
    delivery_status: 'published',
    delivery_error: null,
    force: false,
    skip_disarm: false,
    disarm_timeout_seconds: 30,
    reason: 'aborted_by_user',
    ...overrides,
  };
}

function renderContent(
  props: {
    run?: PlanRun;
    onOpenChange?: (open: boolean) => void;
    testIdPrefix?: string;
  } = {},
) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const onOpenChange = props.onOpenChange ?? vi.fn();
  const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries');
  const view = render(
    <QueryClientProvider client={queryClient}>
      <V2AbortDialogContent
        open
        onOpenChange={onOpenChange}
        run={props.run ?? makeRun()}
        testIdPrefix={props.testIdPrefix}
      />
    </QueryClientProvider>,
  );
  return { ...view, onOpenChange, queryClient, invalidateSpy };
}

describe('V2AbortDialogContent', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.abort.mockReset();
    mocks.abort.mockResolvedValue(abortResult());
  });

  it('offers three tiers, keeps tier-2 force preserving disarm, and requires explicit second confirmation for skip_disarm', async () => {
    renderContent();

    expect(screen.getByTestId('v2-abort-dialog')).toBeInTheDocument();
    expect(screen.getByTestId('v2-abort-graceful')).toBeInTheDocument();
    expect(screen.getByTestId('v2-abort-force')).toBeInTheDocument();
    expect(screen.getByTestId('v2-abort-kill-open')).toBeInTheDocument();
    expect(screen.getByTestId('v2-abort-dialog')).toHaveTextContent('force=true · skip_disarm=false');
    expect(screen.getByTestId('v2-abort-dialog')).toHaveTextContent('≤30s');

    fireEvent.click(screen.getByTestId('v2-abort-kill-open'));
    expect(screen.getByTestId('v2-abort-kill-warning')).toHaveTextContent(/MAINTENANCE 欠账/);
    const killConfirm = screen.getByTestId('v2-abort-kill-confirm');
    expect(killConfirm).toBeDisabled();
    fireEvent.click(killConfirm);
    expect(mocks.abort).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId('v2-abort-kill-ack'));
    expect(killConfirm).not.toBeDisabled();
    fireEvent.click(killConfirm);

    await waitFor(() =>
      expect(mocks.abort).toHaveBeenCalledWith(42, {
        reason: 'aborted_by_user',
        force: true,
        skip_disarm: true,
        disarm_timeout_seconds: 30,
      }),
    );
  });

  it('submits graceful abort with force=false and invalidates live-state, detail and list caches', async () => {
    const { onOpenChange, invalidateSpy } = renderContent();

    fireEvent.change(screen.getByTestId('v2-abort-reason'), {
      target: { value: '资源池整改' },
    });
    fireEvent.click(screen.getByTestId('v2-abort-graceful'));

    await waitFor(() =>
      expect(mocks.abort).toHaveBeenCalledWith(42, {
        reason: '资源池整改',
        force: false,
        skip_disarm: false,
        disarm_timeout_seconds: 30,
      }),
    );
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: v2Keys.planRunLiveState(42),
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: planRunKeys.detail(42),
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ['plan-runs-list'],
    });
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(mocks.toast.success).toHaveBeenCalled();
  });

  it('submits default force with skip_disarm=false and disarm_timeout_seconds=30', async () => {
    renderContent();

    fireEvent.click(screen.getByTestId('v2-abort-force'));

    await waitFor(() =>
      expect(mocks.abort).toHaveBeenCalledWith(42, {
        reason: 'aborted_by_user',
        force: true,
        skip_disarm: false,
        disarm_timeout_seconds: 30,
      }),
    );
  });

  it('keeps dialog open and shows inline error when abort fails', async () => {
    mocks.abort.mockRejectedValueOnce(new Error('409 conflict: not a v2 run'));
    const { onOpenChange } = renderContent();

    fireEvent.click(screen.getByTestId('v2-abort-graceful'));

    const error = await screen.findByTestId('v2-abort-error');
    expect(error).toHaveTextContent('409 conflict: not a v2 run');
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
    expect(mocks.toast.success).not.toHaveBeenCalled();
  });

  it('disables all actions and explains why for a terminal run', () => {
    renderContent({ run: makeRun({ status: 'SUCCESS' }) });

    expect(screen.getByTestId('v2-abort-terminal-note')).toHaveTextContent('已处于终态');
    expect(screen.getByTestId('v2-abort-graceful')).toBeDisabled();
    expect(screen.getByTestId('v2-abort-force')).toBeDisabled();
    expect(screen.getByTestId('v2-abort-kill-open')).toBeDisabled();
  });

  it('resets killStep, killAck and reason after cancel/close and reopen', () => {
    function ControlledDialog() {
      const [open, setOpen] = useState(true);
      return (
        <>
          <button type="button" data-testid="v2-abort-reopen" onClick={() => setOpen(true)}>
            重开
          </button>
          <V2AbortDialogContent
            open={open}
            onOpenChange={setOpen}
            run={makeRun()}
          />
        </>
      );
    }
    render(
      <QueryClientProvider client={new QueryClient()}>
        <ControlledDialog />
      </QueryClientProvider>,
    );

    fireEvent.click(screen.getByTestId('v2-abort-kill-open'));
    expect(screen.getByTestId('v2-abort-kill-ack-block')).toBeInTheDocument();
    fireEvent.click(screen.getByTestId('v2-abort-kill-ack'));
    expect(screen.getByTestId('v2-abort-kill-ack')).toBeChecked();
    fireEvent.change(screen.getByTestId('v2-abort-reason'), {
      target: { value: '临时原因' },
    });

    fireEvent.click(screen.getByTestId('v2-abort-cancel'));
    expect(screen.queryByTestId('v2-abort-dialog')).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('v2-abort-reopen'));
    expect(screen.getByTestId('v2-abort-dialog')).toBeInTheDocument();
    expect(screen.queryByTestId('v2-abort-kill-ack-block')).not.toBeInTheDocument();
    expect(screen.getByTestId('v2-abort-reason')).toHaveValue('');
    expect(screen.getByTestId('v2-abort-graceful')).not.toBeDisabled();
    expect(screen.getByTestId('v2-abort-graceful')).toHaveTextContent('优雅中止');
    fireEvent.click(screen.getByTestId('v2-abort-kill-open'));
    expect(screen.getByTestId('v2-abort-kill-ack')).not.toBeChecked();
  });

  it('blocks Escape and cancel while abort is pending, keeps pendingTier and never submits twice', async () => {
    let resolveAbort: ((value: unknown) => void) | null = null;
    mocks.abort.mockImplementationOnce(
      () => new Promise((resolve) => {
        resolveAbort = resolve;
      }),
    );
    const { onOpenChange } = renderContent();

    fireEvent.click(screen.getByTestId('v2-abort-graceful'));
    await waitFor(() => expect(mocks.abort).toHaveBeenCalledTimes(1));
    expect(screen.getByTestId('v2-abort-graceful')).toBeDisabled();
    expect(screen.getByTestId('v2-abort-graceful')).toHaveTextContent('提交中…');
    expect(screen.getByTestId('v2-abort-cancel')).toBeDisabled();

    fireEvent.keyDown(document, { key: 'Escape', code: 'Escape' });
    fireEvent.keyDown(screen.getByTestId('v2-abort-dialog'), { key: 'Escape', code: 'Escape' });
    fireEvent.click(screen.getByTestId('v2-abort-cancel'));
    fireEvent.click(screen.getByTestId('v2-abort-graceful'));
    fireEvent.click(screen.getByTestId('v2-abort-force'));
    fireEvent.click(screen.getByTestId('v2-abort-kill-open'));

    expect(screen.getByTestId('v2-abort-dialog')).toBeInTheDocument();
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
    expect(screen.getByTestId('v2-abort-graceful')).toBeDisabled();
    expect(screen.getByTestId('v2-abort-graceful')).toHaveTextContent('提交中…');
    expect(mocks.abort).toHaveBeenCalledTimes(1);

    await act(async () => {
      resolveAbort?.(abortResult());
      await Promise.resolve();
    });
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
  });

  it('routes PlanRunAbortDialog by run_context.execution_engine without touching V1 dialog', () => {
    const v2Run = makeRun({ run_context: { execution_engine: 'v2' } });
    const { unmount } = render(
      <QueryClientProvider client={new QueryClient()}>
        <PlanRunAbortDialog
          open
          onOpenChange={() => {}}
          run={v2Run}
          onConfirm={() => {}}
          testIdPrefix="plan-run-abort"
        />
      </QueryClientProvider>,
    );
    expect(screen.getByTestId('plan-run-abort-v2-dialog')).toBeInTheDocument();
    expect(screen.getByTestId('plan-run-abort-v2-graceful')).toBeInTheDocument();
    expect(screen.queryByTestId('plan-run-abort-confirm')).not.toBeInTheDocument();
    unmount();

    render(
      <QueryClientProvider client={new QueryClient()}>
        <PlanRunAbortDialog
          open
          onOpenChange={() => {}}
          run={makeRun({ run_context: { execution_engine: 'v1' } })}
          onConfirm={() => {}}
          testIdPrefix="plan-run-abort"
        />
      </QueryClientProvider>,
    );
    expect(screen.getByTestId('plan-run-abort-dialog')).toBeInTheDocument();
    expect(screen.getByTestId('plan-run-abort-confirm')).toBeInTheDocument();
    expect(screen.queryByTestId('plan-run-abort-v2-dialog')).not.toBeInTheDocument();
  });
});
