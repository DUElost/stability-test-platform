import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { PlanRunAbortDialog } from './PlanRunAbortDialog';
import type { PlanRun } from '@/utils/api/types';

function finishingRun(): PlanRun {
  return {
    id: 42,
    plan_id: 1,
    status: 'RUNNING',
    run_type: 'MANUAL',
    started_at: '2026-11-30T00:00:00Z',
    ui_status: 'finishing',
    finishing_kind_counts: { atomic_commit: 3 },
  };
}

describe('PlanRunAbortDialog', () => {
  it('keeps default graceful abort while finishing is present', () => {
    const onConfirm = vi.fn();
    render(
      <PlanRunAbortDialog
        open
        onOpenChange={() => {}}
        run={finishingRun()}
        onConfirm={onConfirm}
      />,
    );

    expect(screen.getByTestId('plan-run-abort-finishing-hint')).toBeInTheDocument();
    expect(screen.getByTestId('plan-run-abort-force-open')).toBeInTheDocument();
    fireEvent.click(screen.getByTestId('plan-run-abort-confirm'));
    expect(onConfirm).toHaveBeenCalledWith({ reason: 'aborted_by_user' });
  });

  it('requires ack checkbox before force=true can be submitted', () => {
    const onConfirm = vi.fn();
    render(
      <PlanRunAbortDialog
        open
        onOpenChange={() => {}}
        run={finishingRun()}
        onConfirm={onConfirm}
      />,
    );

    fireEvent.click(screen.getByTestId('plan-run-abort-force-open'));
    expect(screen.getByTestId('plan-run-abort-force-warning')).toHaveTextContent(
      /flash_integrity|变砖/,
    );
    expect(screen.getByTestId('plan-run-abort-force-ack-block')).toBeInTheDocument();
    const confirm = screen.getByTestId('plan-run-abort-force-confirm');
    expect(confirm).toBeDisabled();
    fireEvent.click(confirm);
    expect(onConfirm).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId('plan-run-abort-force-ack'));
    expect(confirm).not.toBeDisabled();
    fireEvent.click(confirm);
    expect(onConfirm).toHaveBeenCalledWith({ reason: 'aborted_by_user', force: true });
  });

  it('hides force entry when run is not finishing', () => {
    render(
      <PlanRunAbortDialog
        open
        onOpenChange={() => {}}
        run={{
          id: 1,
          plan_id: 1,
          status: 'RUNNING',
          run_type: 'MANUAL',
          started_at: '2026-11-30T00:00:00Z',
          ui_status: 'running',
        }}
        onConfirm={() => {}}
      />,
    );
    expect(screen.queryByTestId('plan-run-abort-force-open')).not.toBeInTheDocument();
  });
});
