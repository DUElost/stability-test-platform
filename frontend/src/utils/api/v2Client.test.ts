import { beforeEach, describe, expect, it, vi } from 'vitest';
import apiClient from './client';
import {
  v2Api,
  type V2AdmissionEvaluateOut,
  type V2HostPresenceOut,
  type V2InfraHealthOut,
  type V2PresignDownloadOut,
  type V2PresignUploadOut,
  type V2TriggerCatalogOut,
  type V2TriggerDevicesOut,
  type V2TriggerDispatchIn,
  type V2TriggerDispatchOut,
  type V2TriggerPreviewIn,
  type V2TriggerPreviewOut,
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

  it('covers delivery_v2 projection/freeze package/export client methods', async () => {
    const spy = vi.spyOn(apiClient, 'request').mockResolvedValue({
      data: { data: {}, error: null },
    } as never);
    const projectionSample = { root_plan_run_id: 42, execution_state: 'COMPLETED' } as never;
    spy.mockResolvedValueOnce({ data: { data: projectionSample, error: null } } as never);
    expect(await v2Api.delivery.projection(42)).toEqual(projectionSample);
    expect(spy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        baseURL: '',
        method: 'GET',
        url: '/api/v2/delivery/plan-runs/42/projection',
      }),
    );

    spy.mockResolvedValueOnce({ data: { data: [], error: null } } as never);
    await v2Api.delivery.listFreezePackages({ root_plan_run_id: 42, limit: 10 });
    expect(spy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        baseURL: '',
        method: 'GET',
        url: '/api/v2/delivery/freeze-packages',
        params: { root_plan_run_id: 42, limit: 10 },
      }),
    );

    const freezeBody = { root_plan_run_id: 42, confirm_known_gaps: true };
    spy.mockResolvedValueOnce({ data: { data: {}, error: null } } as never);
    await v2Api.delivery.createFreezePackage(freezeBody);
    expect(spy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        baseURL: '',
        method: 'POST',
        url: '/api/v2/delivery/freeze-packages',
        data: freezeBody,
      }),
    );

    spy.mockResolvedValueOnce({ data: { data: {}, error: null } } as never);
    await v2Api.delivery.getFreezePackage('pkg/1');
    expect(spy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        baseURL: '',
        method: 'GET',
        url: '/api/v2/delivery/freeze-packages/pkg%2F1',
      }),
    );

    expect(
      v2Api.delivery.freezePackageFileUrl('pkg/1', 'manifest.json', { slice_key: 'mtk/v1' }),
    ).toBe(
      '/api/v2/delivery/freeze-packages/pkg%2F1/files/manifest.json?slice_key=mtk%2Fv1',
    );
    expect(v2Api.delivery.freezePackageFileUrl('pkg-1', 'manifest.json')).toBe(
      '/api/v2/delivery/freeze-packages/pkg-1/files/manifest.json',
    );

    spy.mockResolvedValueOnce({ data: { data: [], error: null } } as never);
    await v2Api.delivery.listExports('pkg/1', { limit: 5 });
    expect(spy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        baseURL: '',
        method: 'GET',
        url: '/api/v2/delivery/freeze-packages/pkg%2F1/exports',
        params: { limit: 5 },
      }),
    );

    const exportBody = {
      manifest_sha256: 'a'.repeat(64),
      target_folder_name: 'release-1',
      merge_strategy: 'create_new',
    };
    spy.mockResolvedValueOnce({ data: { data: {}, error: null } } as never);
    await v2Api.delivery.requestExport('pkg/1', exportBody);
    expect(spy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        baseURL: '',
        method: 'POST',
        url: '/api/v2/delivery/freeze-packages/pkg%2F1/exports',
        data: exportBody,
      }),
    );

    spy.mockResolvedValueOnce({ data: { data: {}, error: null } } as never);
    await v2Api.delivery.getExport('exp/1');
    expect(spy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        baseURL: '',
        method: 'GET',
        url: '/api/v2/delivery/exports/exp%2F1',
      }),
    );

    spy.mockResolvedValueOnce({ data: { data: {}, error: null } } as never);
    await v2Api.delivery.cancelExport('exp/1', { force: true, reason: 'stuck' });
    expect(spy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        baseURL: '',
        method: 'POST',
        url: '/api/v2/delivery/exports/exp%2F1/cancel',
        data: { force: true, reason: 'stuck' },
      }),
    );
    spy.mockResolvedValueOnce({ data: { data: {}, error: null } } as never);
    await v2Api.delivery.cancelExport('exp-1');
    expect(spy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        baseURL: '',
        method: 'POST',
        url: '/api/v2/delivery/exports/exp-1/cancel',
        data: {},
      }),
    );
  });

  it('covers monitoring_v2 and planRuns.abort client methods', async () => {
    const spy = vi.spyOn(apiClient, 'request').mockResolvedValue({
      data: { data: {}, error: null },
    } as never);

    spy.mockResolvedValueOnce({ data: { data: { v2_enabled: true }, error: null } } as never);
    await v2Api.monitoring.systemHealth();
    expect(spy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        baseURL: '',
        method: 'GET',
        url: '/api/v2/system/health',
      }),
    );

    spy.mockResolvedValueOnce({ data: { data: { v2_enabled: true }, error: null } } as never);
    await v2Api.monitoring.fleetLiveTelemetry({ host_ids: ['host-1'], serials: ['SN-1'] });
    expect(spy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        baseURL: '',
        method: 'GET',
        url: '/api/v2/fleet/live-telemetry',
        params: { host_ids: ['host-1'], serials: ['SN-1'] },
      }),
    );

    spy.mockResolvedValueOnce({ data: { data: { plan_run_id: 42 }, error: null } } as never);
    await v2Api.monitoring.planRunLiveState(42);
    expect(spy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        baseURL: '',
        method: 'GET',
        url: '/api/v2/plan-runs/42/live-state',
      }),
    );

    spy.mockResolvedValueOnce({ data: { data: { plan_run_id: 42 }, error: null } } as never);
    await v2Api.monitoring.planRunLogMonitor(42);
    expect(spy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        baseURL: '',
        method: 'GET',
        url: '/api/v2/plan-runs/42/log-monitor',
      }),
    );

    const abortBody = {
      force: true,
      skip_disarm: true,
      disarm_timeout_seconds: 10,
      reason: 'operator stop',
    };
    const abortSample = {
      plan_run_id: 42,
      status: 'RUNNING',
      delivery_status: 'ok',
    } as never;
    spy.mockResolvedValueOnce({ data: { data: abortSample, error: null } } as never);
    expect(await v2Api.planRuns.abort(42, abortBody)).toEqual(abortSample);
    expect(spy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        baseURL: '',
        method: 'POST',
        url: '/api/v2/plan-runs/42/abort',
        data: abortBody,
      }),
    );
  });

  it('covers triggers catalog/devices/preview/dispatch client methods', async () => {
    const spy = vi.spyOn(apiClient, 'request').mockResolvedValue({
      data: { data: {}, error: null },
    } as never);

    const catalogSample = {
      v2_enabled: true,
      degraded: false,
      projects: [],
      specialties: [],
      scripts: [],
      network_pools: [],
      mtbf_suites: [],
      builtin_actions: [],
    } as unknown as V2TriggerCatalogOut;
    spy.mockResolvedValueOnce({ data: { data: catalogSample, error: null } } as never);
    expect(await v2Api.triggers.catalog()).toEqual(catalogSample);
    expect(spy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        baseURL: '',
        method: 'GET',
        url: '/api/v2/triggers/catalog',
        paramsSerializer: { indexes: null },
      }),
    );

    const devicesSample = {
      v2_enabled: true,
      kv_available: false,
      degraded: false,
      total: 0,
      devices: [],
    } as unknown as V2TriggerDevicesOut;
    spy.mockResolvedValueOnce({ data: { data: devicesSample, error: null } } as never);
    expect(
      await v2Api.triggers.devices({
        device_ids: ['1', '2'],
        serials: ['SN-A', 'SN-B'],
      }),
    ).toEqual(devicesSample);
    expect(spy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        baseURL: '',
        method: 'GET',
        url: '/api/v2/triggers/devices',
        params: { device_ids: ['1', '2'], serials: ['SN-A', 'SN-B'] },
        paramsSerializer: { indexes: null },
      }),
    );

    const previewBody = {
      mode: 'declarative',
      specialty_key: 'monkey',
      device_ids: [7],
      steps: [
        {
          step_id: 'noop-1',
          stage: 'WORKFLOW_STAGE_TEST_LAUNCH',
          action: 'builtin:noop',
          params: {},
        },
      ],
    } as V2TriggerPreviewIn;
    const previewSample = {
      v2_enabled: true,
      mode: 'declarative',
      workflow_version: 2,
      specialty_key: 'monkey',
      timeout_seconds: 0,
      v2_steps: [],
      plan_snapshot: {},
      run_context: { execution_engine: 'v2' },
      resolved_devices: [],
      excluded_devices: [],
      host_readiness: [],
      fatal_blockers: [],
      queueable_blockers: [],
      warnings: [],
      confirmation_items: [],
      confirmation_fingerprint: 'stp-v2-trigger-v1:' + 'a'.repeat(64),
      monitor_url_template: '/execution/plan-runs/{plan_run_id}?section=monitoring',
      delivery_url_template: '/execution/plan-runs/{plan_run_id}?section=delivery',
    } as unknown as V2TriggerPreviewOut;
    spy.mockResolvedValueOnce({ data: { data: previewSample, error: null } } as never);
    expect(await v2Api.triggers.preview(previewBody)).toEqual(previewSample);
    expect(spy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        baseURL: '',
        method: 'POST',
        url: '/api/v2/triggers/preview',
        data: previewBody,
        paramsSerializer: { indexes: null },
      }),
    );

    const dispatchBody: V2TriggerDispatchIn = {
      ...previewBody,
      confirmation_fingerprint: 'stp-v2-trigger-v1:' + 'a'.repeat(64),
      idempotency_key: 'idem-1',
    };
    const dispatchSample = {
      v2_enabled: true,
      workflow_version: 2,
      specialty_key: 'monkey',
      plan_id: 3,
      plan_run_id: 42,
      root_plan_run_id: 42,
      status: 'QUEUED',
      idempotent_replay: false,
      confirmation_fingerprint: dispatchBody.confirmation_fingerprint,
      idempotency_key: 'idem-1',
      enqueued_at: '2026-12-29T00:00:00Z',
      monitor_url: '/execution/plan-runs/42?section=monitoring',
      delivery_url: '/execution/plan-runs/42?section=delivery',
    } as unknown as V2TriggerDispatchOut;
    spy.mockResolvedValueOnce({ data: { data: dispatchSample, error: null } } as never);
    expect(await v2Api.triggers.dispatch(dispatchBody)).toEqual(dispatchSample);
    expect(spy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        baseURL: '',
        method: 'POST',
        url: '/api/v2/triggers/dispatch',
        data: dispatchBody,
        paramsSerializer: { indexes: null },
      }),
    );

    // 调用方显式传入的 paramsSerializer 覆盖默认值
    const customSerializer = { indexes: null } as const;
    spy.mockResolvedValueOnce({ data: { data: catalogSample, error: null } } as never);
    await v2Api.triggers.catalog({ paramsSerializer: customSerializer });
    expect(spy).toHaveBeenLastCalledWith(
      expect.objectContaining({ paramsSerializer: customSerializer }),
    );
  });

  it('serializes trigger array query params without brackets via real axios getUri', () => {
    const uri = apiClient.getUri({
      method: 'GET',
      url: '/api/v2/triggers/devices',
      params: { device_ids: ['1', '2'], serials: ['SN-A', 'SN-B'] },
      paramsSerializer: { indexes: null },
    });
    expect(uri).toContain('device_ids=1&device_ids=2');
    expect(uri).toContain('serials=SN-A&serials=SN-B');
    expect(uri).not.toContain('[]');
    expect(uri).not.toContain('%5B%5D');
  });
});
