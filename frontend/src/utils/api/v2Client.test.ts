import { beforeEach, describe, expect, it, vi } from 'vitest';
import apiClient from './client';
import {
  v2Api,
  type V2AdmissionEvaluateOut,
  type V2HostPresenceOut,
  type V2InfraHealthOut,
  type V2PresignDownloadOut,
  type V2PresignUploadOut,
} from './v2Client';

describe('v2Api (OpenAPI 3.1 generated client, ADR-0078 D1)', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it('calls /api/v2/artifacts/presign-upload with baseURL="" and unwraps ApiResponse', async () => {
    const sample: V2PresignUploadOut = {
      bucket: 'stp-evidence',
      expires_at: '2026-12-11T12:00:00Z',
      max_bytes: 4294967296,
      method: 'PUT',
      object_key: 'runs/42/log.tar.gz',
      ttl_seconds: 900,
      upload_url: 'http://198.51.100.10:9000/stp-evidence/runs/42/log.tar.gz?sig=1',
    };
    const spy = vi.spyOn(apiClient, 'request').mockResolvedValue({
      data: { data: sample, error: null },
    } as never);

    const out = await v2Api.artifacts.presignUpload({
      role: 'evidence',
      object_key: 'runs/42/log.tar.gz',
      expected_size_bytes: 1024,
      expected_sha256: 'a'.repeat(64),
      host_id: 'host-01',
    });

    expect(out).toEqual(sample);
    expect(spy).toHaveBeenCalledWith(
      expect.objectContaining({
        baseURL: '',
        method: 'POST',
        url: '/api/v2/artifacts/presign-upload',
      }),
    );
  });

  it('calls /api/v2/artifacts/presign-download as GET with query params and infraHealth as GET', async () => {
    const downloadSample: V2PresignDownloadOut = {
      bucket: 'stp-evidence',
      download_url: 'http://198.51.100.10:9000/stp-evidence/k?sig=2',
      expires_at: '2026-12-11T12:00:00Z',
      method: 'GET',
      object_key: 'runs/42/log.tar.gz',
      ttl_seconds: 300,
    };
    const spy = vi.spyOn(apiClient, 'request').mockResolvedValueOnce({
      data: { data: downloadSample, error: null },
    } as never);

    const dl = await v2Api.artifacts.presignDownload({
      role: 'evidence',
      object_key: 'runs/42/log.tar.gz',
      ttl_seconds: 300,
    });
    expect(dl.method).toBe('GET');
    expect(spy).toHaveBeenCalledWith(
      expect.objectContaining({
        baseURL: '',
        method: 'GET',
        url: '/api/v2/artifacts/presign-download',
        params: { role: 'evidence', object_key: 'runs/42/log.tar.gz', ttl_seconds: 300 },
      }),
    );

    const healthPayload: V2InfraHealthOut = {
      nats: { connected: true },
      nats_enabled: true,
      nats_ready: true,
      object_store: { ready: true },
      object_store_enabled: true,
      object_store_ready: true,
    };
    spy.mockResolvedValueOnce({
      data: { data: healthPayload, error: null },
    } as never);
    expect(await v2Api.artifacts.infraHealth()).toEqual(healthPayload);
  });

  it('encodes host_id on telemetry.hostPresence and passes publish_sync_commands on admission.evaluate', async () => {
    const presencePayload: V2HostPresenceOut = {
      active_jobs: 0,
      agent_instance_id: 'inst-1',
      cpu_percent: 12.5,
      devices: [],
      hdd_free_gb: 256.0,
      host_id: 'host/lab:1',
      memory_percent: 38.0,
      observed_at_unix_ms: 1733900000000,
      present: true,
    };
    const spy = vi.spyOn(apiClient, 'request').mockResolvedValueOnce({
      data: { data: presencePayload, error: null },
    } as never);

    const presence = await v2Api.telemetry.hostPresence('host/lab:1');
    expect(presence.present).toBe(true);
    expect(spy).toHaveBeenCalledWith(
      expect.objectContaining({
        baseURL: '',
        method: 'GET',
        url: '/api/v2/telemetry/hosts/host%2Flab%3A1/presence',
      }),
    );

    const evalPayload: V2AdmissionEvaluateOut = {
      blockers: [],
      elapsed_ms: 12.5,
      host_results: [],
      outcome: 'admitted',
      plan_run_id: 77,
      ready_to_admit: true,
    };
    spy.mockResolvedValueOnce({
      data: { data: evalPayload, error: null },
    } as never);

    const evalOut = await v2Api.admission.evaluate(77, { publishSyncCommands: true });
    expect(evalOut.ready_to_admit).toBe(true);
    expect(spy).toHaveBeenCalledWith(
      expect.objectContaining({
        baseURL: '',
        method: 'POST',
        url: '/api/v2/admission/evaluate/77',
        params: { publish_sync_commands: true },
      }),
    );

    // N1：未传 opts 时保留调用方 config.params，不得以 undefined 覆盖
    spy.mockResolvedValueOnce({
      data: { data: evalPayload, error: null },
    } as never);
    await v2Api.admission.evaluate(77, undefined, { params: { trace_id: 'abc' } });
    expect(spy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        baseURL: '',
        method: 'POST',
        url: '/api/v2/admission/evaluate/77',
        params: { trace_id: 'abc' },
      }),
    );
  });
});
