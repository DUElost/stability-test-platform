import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import {
  DEFAULT_SPECIALTY_VIEW,
  getSpecialtyViewConfig,
  resolvePlanRunSpecialtyKey,
  AgingDdrSummaryCard,
  AgingDdrDrawerSection,
  StepOutputPreviewToggle,
  AGING_DDR_TABLE_COLUMNS,
} from './index';
import { specialtyResultsApi, type AgingDdrRunSummary } from '@/utils/api/specialtyResults';
import type { DeviceMatrixItem } from '@/utils/api/types';

vi.mock('@/utils/api/specialtyResults', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/utils/api/specialtyResults')>();
  return {
    ...actual,
    specialtyResultsApi: {
      ...actual.specialtyResultsApi,
      getAgingDdrRunSummary: vi.fn(),
    },
  };
});

const SAMPLE_SUMMARY: AgingDdrRunSummary = {
  plan_run_id: 2188,
  specialty_key: 'aging-ddr',
  total_devices: 4,
  pass_count: 2,
  fail_count: 1,
  incomplete_count: 0,
  no_result_count: 1,
  target_rounds: 7,
  full_rounds_completed_count: 3,
  csv_available_count: 3,
  json_available_count: 3,
  round_distribution: { '7/7': 3, 未上报: 1 },
  devices: [
    {
      job_id: 215183,
      device_id: 2943,
      device_serial: '0008NX26C3000142',
      host_id: '172-21-15-64',
      job_status: 'COMPLETED',
      final_status: 'PASS',
      report_result: 'PASS',
      pipeline_status: 'COMPLETED',
      stage_status: 'DDR:DONE_PASS',
      current_module_pass: 7,
      module_pass_count: 7,
      current_reboot_count: 1,
      ddr_test_flag: 'ddr test flag = 1',
      last_error: null,
      csv_filename: 'ddr_report_2026-12-11_22:20:00.csv',
      csv_bytes: 6960,
      has_detail_json: true,
      has_csv: true,
      detail_artifact_id: null,
      csv_artifact_id: null,
      source: 'step_trace',
    },
    {
      job_id: 215189,
      device_id: 2944,
      device_serial: '0008NX26C3000113',
      host_id: '172-21-15-64',
      job_status: 'FAILED',
      final_status: 'FAIL',
      report_result: 'FAIL',
      pipeline_status: 'FAILED',
      stage_status: 'DDR:DONE_FAIL',
      current_module_pass: 7,
      module_pass_count: 7,
      current_reboot_count: 0,
      ddr_test_flag: '',
      last_error: 'Recovery flag check failed (/cache/ddr_test_flag):',
      csv_filename: 'ddr_report_2026-12-11_22:28:41.csv',
      csv_bytes: 6770,
      has_detail_json: true,
      has_csv: true,
      detail_artifact_id: null,
      csv_artifact_id: null,
      source: 'step_trace',
    },
  ],
};

function renderWithQuery(ui: React.ReactElement) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

describe('ADR-0079 SpecialtyViewRegistry & Aging DDR slots (#4467)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('resolves specialty_key with frozen snapshot fallback and safe default template', () => {
    expect(resolvePlanRunSpecialtyKey({ specialty_key: 'Aging-DDR' })).toBe('aging-ddr');
    expect(
      resolvePlanRunSpecialtyKey({
        specialty_key: null,
        plan_snapshot: { plan: { specialty_key: 'aging-ddr' } },
      }),
    ).toBe('aging-ddr');
    expect(resolvePlanRunSpecialtyKey(null)).toBeNull();

    const cfg = getSpecialtyViewConfig('aging-ddr');
    expect(cfg.key).toBe('aging-ddr');
    expect(cfg.hideEmptyCrashAndScanCards).toBe(true);
    expect(cfg.SummarySlot).toBeDefined();
    expect(cfg.DrawerSlot).toBeDefined();

    // Unknown / missing specialty falls back safely without throwing
    expect(getSpecialtyViewConfig('unknown-spec')).toBe(DEFAULT_SPECIALTY_VIEW);
    expect(getSpecialtyViewConfig(null)).toBe(DEFAULT_SPECIALTY_VIEW);
    expect(DEFAULT_SPECIALTY_VIEW.hideEmptyCrashAndScanCards).toBe(false);
  });

  it('renders AgingDdrSummaryCard via RoundProgressCard primitive (Slot 1)', async () => {
    vi.mocked(specialtyResultsApi.getAgingDdrRunSummary).mockResolvedValueOnce(SAMPLE_SUMMARY);
    renderWithQuery(<AgingDdrSummaryCard runId={2188} isTerminal />);

    await waitFor(() => {
      expect(screen.getByTestId('aging-ddr-summary-card')).toBeInTheDocument();
    });
    expect(screen.getByTestId('aging-ddr-summary-card-pass')).toHaveTextContent('2/4');
    expect(screen.getByTestId('aging-ddr-summary-card-fail')).toHaveTextContent('1/4');
    expect(screen.getByTestId('aging-ddr-summary-card-full-rounds')).toHaveTextContent('3/ 4 (75%)');
    expect(screen.getByTestId('aging-ddr-summary-card-artifacts')).toHaveTextContent('CSV 3');
    expect(screen.getByTestId('aging-ddr-summary-card-artifacts')).toHaveTextContent('JSON 3');
    expect(screen.getByTestId('aging-ddr-summary-card-distribution')).toHaveTextContent('7/7×3');
  });

  it('renders AgingDdrDrawerSection with rounds, flag, error, and CSV/JSON download links (Slot 3)', async () => {
    vi.mocked(specialtyResultsApi.getAgingDdrRunSummary).mockResolvedValueOnce(SAMPLE_SUMMARY);
    renderWithQuery(<AgingDdrDrawerSection runId={2188} jobId={215189} />);

    await waitFor(() => {
      expect(screen.getByTestId('aging-ddr-drawer-status')).toHaveTextContent('FAIL');
    });
    expect(screen.getByTestId('aging-ddr-drawer-rounds')).toHaveTextContent('7 / 7');
    expect(screen.getByTestId('aging-ddr-drawer-flag')).toHaveTextContent('（空）');
    expect(screen.getByTestId('aging-ddr-drawer-error')).toHaveTextContent('Recovery flag check failed');

    const csvLink = screen.getByTestId('aging-ddr-download-csv');
    expect(csvLink).toHaveAttribute(
      'href',
      '/api/v1/plan-runs/2188/jobs/215189/specialty-artifacts/csv/download',
    );
    const jsonLink = screen.getByTestId('aging-ddr-download-json');
    expect(jsonLink).toHaveAttribute(
      'href',
      '/api/v1/plan-runs/2188/jobs/215189/specialty-artifacts/json/download',
    );
  });

  it('renders Aging DDR table extension columns (Slot 2)', () => {
    const byJobId = new Map((SAMPLE_SUMMARY.devices ?? []).map((d) => [d.job_id, d]));
    const dev = { job_id: 215183, device_id: 2943 } as DeviceMatrixItem;
    const ctx = { runId: 2188, byJobId };

    render(
      <table>
        <tbody>
          <tr>
            {AGING_DDR_TABLE_COLUMNS.map((col) => (
              <td key={col.id}>{col.renderCell(dev, ctx)}</td>
            ))}
          </tr>
        </tbody>
      </table>,
    );

    expect(screen.getByTestId('ddr-col-verdict-215183')).toHaveTextContent('PASS');
    expect(screen.getByTestId('ddr-col-rounds-215183')).toHaveTextContent('7/7');
    expect(screen.getByTestId('ddr-col-csv-215183')).toHaveAttribute(
      'href',
      '/api/v1/plan-runs/2188/jobs/215183/specialty-artifacts/csv/download',
    );
  });

  it('toggles formatted step output preview on demand', async () => {
    const user = userEvent.setup();
    render(
      <StepOutputPreviewToggle
        traceId={42}
        outputPreview='{"success":true,"metrics":{"final_status":"PASS"}}'
      />,
    );

    expect(screen.queryByTestId('trace-output-body-42')).not.toBeInTheDocument();
    await user.click(screen.getByTestId('trace-output-toggle-42'));
    const body = screen.getByTestId('trace-output-body-42');
    expect(body).toBeInTheDocument();
    expect(body.textContent).toContain('"final_status": "PASS"');

    await user.click(screen.getByTestId('trace-output-toggle-42'));
    expect(screen.queryByTestId('trace-output-body-42')).not.toBeInTheDocument();
  });
});
