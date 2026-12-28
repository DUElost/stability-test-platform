import { describe, expect, it } from 'vitest';
import {
  BULK_HOT_UPDATE_SKIP_LABEL,
  HOT_UPDATE_PRECHECK_CHUNK_SIZE,
  chunkItems,
  classifyImmediateHotUpdateResult,
} from './bulkHotUpdate';

describe('bulk hot update helpers', () => {
  it('exposes Chinese skip labels for the progress panel including retired and all-source network sessions', () => {
    expect(BULK_HOT_UPDATE_SKIP_LABEL.active_jobs).toBe('存在活跃 Job');
    expect(BULK_HOT_UPDATE_SKIP_LABEL.offline).toBe('主机离线');
    expect(BULK_HOT_UPDATE_SKIP_LABEL.retired).toBe('主机已退役');
    expect(BULK_HOT_UPDATE_SKIP_LABEL.manual_network_session).toContain('未释放供网会话');
    expect(BULK_HOT_UPDATE_SKIP_LABEL.manual_network_session).not.toBe('存在手动供网会话');
  });

  it('chunks precheck targets at backend max_length=500 boundary (#4605)', () => {
    expect(HOT_UPDATE_PRECHECK_CHUNK_SIZE).toBe(500);

    const exact = Array.from({ length: 500 }, (_, i) => i + 1);
    expect(chunkItems(exact).map((c) => c.length)).toEqual([500]);

    const overOne = Array.from({ length: 501 }, (_, i) => i + 1);
    expect(chunkItems(overOne).map((c) => c.length)).toEqual([500, 1]);

    const large = Array.from({ length: 1005 }, (_, i) => i + 1);
    const chunks = chunkItems(large);
    expect(chunks.map((c) => c.length)).toEqual([500, 500, 5]);
    expect(chunks.flat()).toEqual(large);
  });

  it('classifies no-ID blocked capability outcomes cleanly', () => {
    const blocked = classifyImmediateHotUpdateResult({
      ok: true,
      host_id: '1',
      converged: false,
      code_status: 'matched',
      capability_status: 'blocked',
      capability_console_run_id: null,
      capability_outcomes: {
        usb_net: {
          capability_id: 'usb_net',
          target_state: 'enabled',
          status: 'blocked',
          error_code: 'MISSING_MANAGEMENT_CREDS',
          missing_items: ['ansible-playbook', 'sshpass'],
        },
      },
      message: 'missing creds',
    });
    expect(blocked.bucket).toBe('partial_failed');
    expect(blocked.detailMessage).toContain('代码已对齐，主机能力未就绪');
    expect(blocked.detailMessage).toContain('MISSING_MANAGEMENT_CREDS');
  });
});
