/**
 * V2 FastAPI 原生 WebSocket / SSE 增量推流 Hook（ADR-0078 D2.3 & D2.4）。
 *
 * 与既有 `useSocketIO.ts` 通过 `VITE_V2_WS_ENABLED` 特性开关并存（默认关闭），
 * 完整继承线上验证过的连接生命周期纪律：
 * - 单例引用计数（StrictMode 双挂载 + 路由切换不反复断连）+ 30s 空闲断连；
 * - 登出 / 401 终态经 `disconnectRealtimeV2()` 强制清理；
 * - 401/握手拒绝触发有界 Cookie 刷新恢复（`refreshAccessToken()`，最多 2 次）+
 *   有界指数退避重连（`3s/6s/12s/24s`，不在此强制登出）；
 * - 断线恢复与浏览器 `online` 事件后自动重订全部活跃房间；
 * - `applyRealtimeDeltaPatch()` 直接按字段级 delta patch 更新 TanStack Query 缓存，
 *   消除 30s 全量列表重拉。
 */

import { useEffect, useRef, useState } from 'react';
import { useQueryClient, type QueryClient } from '@tanstack/react-query';
import { API_BASE_URL } from '@/config';
import { refreshAccessToken } from '@/utils/auth';
import { deviceKeys, planRunKeys, v2Keys } from '@/utils/api/queryKeys';
import { SOCKET_MESSAGE_TYPES } from '@/utils/socketEvents';
import type { ConnectionStatus } from './useSocketIO';

export interface RealtimeV2Message<T = Record<string, unknown>> {
  type: string;
  room?: string;
  payload: T;
  timestamp: string;
  seq?: number;
}

export interface UseRealtimeV2Options<T = Record<string, unknown>> {
  enabled?: boolean;
  onConnect?: () => void;
  onDisconnect?: () => void;
  onMessage?: (message: RealtimeV2Message<T>) => void;
  trackLastMessage?: boolean;
  /** 收到已知增量事件时自动按字段级 delta patch 更新 TanStack Query 缓存（默认 true）。 */
  autoPatchCache?: boolean;
  /** 传输协议：默认原生 WebSocket；代理阻断 WS 时可显式切为 `'sse'`。 */
  transport?: 'ws' | 'sse';
}

export interface UseRealtimeV2Return<T = Record<string, unknown>> {
  isConnected: boolean;
  connectionStatus: ConnectionStatus;
  lastMessage: RealtimeV2Message<T> | null;
  sendFrame: (frame: Record<string, unknown>) => boolean;
  reconnectAttempt: number;
  connect: () => void;
  disconnect: () => void;
}

const VALID_ROOM_PATTERNS: readonly RegExp[] = [
  /^global$/,
  /^fleet:devices$/,
  /^plan_run:[1-9]\d{0,17}$/,
  /^job:[1-9]\d{0,17}$/,
  /^host:[A-Za-z0-9_.-]{1,64}$/,
  /^device:[A-Za-z0-9_.:-]{1,64}$/,
  /^console:[A-Za-z0-9_-]{1,64}$/,
];

/** 判断前端是否启用 V2 原生 WebSocket 开关（默认 false，零影响现网 Socket.IO）。 */
export function isV2WsEnabled(): boolean {
  const raw = String(import.meta.env.VITE_V2_WS_ENABLED ?? '').trim().toLowerCase();
  return raw === '1' || raw === 'true' || raw === 'yes' || raw === 'on';
}

/** 构造 V2 原生 WebSocket 端点 URL（遵循 API_BASE_URL 同源约定）。 */
export function v2DashboardWsUrl(rooms?: string[]): string {
  const base = API_BASE_URL || window.location.origin;
  const wsBase = base.replace(/^https:/i, 'wss:').replace(/^http:/i, 'ws:').replace(/\/+$/, '');
  const query = rooms && rooms.length > 0 ? `?rooms=${encodeURIComponent(rooms.join(','))}` : '';
  return `${wsBase}/ws/v2/dashboard${query}`;
}

/** 构造 V2 代理兼容 SSE 端点 URL。 */
export function v2EventsStreamUrl(rooms?: string[]): string {
  const base = (API_BASE_URL || window.location.origin).replace(/\/+$/, '');
  const query = rooms && rooms.length > 0 ? `?rooms=${encodeURIComponent(rooms.join(','))}` : '';
  return `${base}/api/v2/events/stream${query}`;
}

/**
 * 将订阅描述符（兼容 `@/config` 既有常量与 V2 新房间）映射为 EventHub 规范房间名。
 */
export function parseV2Subscription(descriptor: string): string | null {
  const trimmed = (descriptor || '').trim();
  if (!trimmed) return null;
  const normalized = trimmed === 'dashboard' ? 'global' : trimmed;
  return VALID_ROOM_PATTERNS.some((re) => re.test(normalized)) ? normalized : null;
}

// ---------------------------------------------------------------------------
// TanStack Query 字段级 delta patch（ADR-0078 D2.3）
// ---------------------------------------------------------------------------

function isPlainRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function patchCollectionItem(
  existing: unknown,
  matcher: (row: Record<string, unknown>) => boolean,
  patch: Record<string, unknown>,
): unknown {
  if (Array.isArray(existing)) {
    let changed = false;
    const next = existing.map((item) => {
      if (isPlainRecord(item) && matcher(item)) {
        changed = true;
        return { ...item, ...patch };
      }
      return item;
    });
    return changed ? next : existing;
  }

  if (isPlainRecord(existing) && Array.isArray(existing.items)) {
    let changed = false;
    const nextItems = existing.items.map((item) => {
      if (isPlainRecord(item) && matcher(item)) {
        changed = true;
        return { ...item, ...patch };
      }
      return item;
    });
    return changed ? { ...existing, items: nextItems } : existing;
  }

  if (isPlainRecord(existing) && Array.isArray(existing.devices)) {
    let changed = false;
    const nextDevices = existing.devices.map((item) => {
      if (isPlainRecord(item) && matcher(item)) {
        changed = true;
        return { ...item, ...patch };
      }
      return item;
    });
    return changed ? { ...existing, devices: nextDevices } : existing;
  }

  return existing;
}

function parsePositiveInt(value: unknown): number | null {
  if (typeof value === 'number' && Number.isInteger(value) && value > 0) return value;
  if (typeof value === 'string' && /^[1-9]\d*$/.test(value)) return Number(value);
  return null;
}

/**
 * 按字段级 delta patch 原地更新 TanStack Query 缓存。
 *
 * 返回 true 表示命中已知增量事件并完成缓存更新；冷缓存或未知结构静默跳过不抛错。
 */


const V2_STAGE_PROTO_KEY_MAP: Record<string, string> = {
  WORKFLOW_STAGE_FLASH: 'FLASH',
  WORKFLOW_STAGE_PRE_TEST: 'PRE_TEST',
  WORKFLOW_STAGE_TEST_LAUNCH: 'TEST_LAUNCH',
  WORKFLOW_STAGE_LOOP_4A_MONITOR: 'LOOP',
  WORKFLOW_STAGE_LOOP_4B_LOG_FUNNEL: 'LOOP',
  WORKFLOW_STAGE_LOOP_4C_CUSTOM: 'LOOP',
  WORKFLOW_STAGE_POST_5A_DISARM: 'POST_TEST',
  WORKFLOW_STAGE_POST_5B_COLLECT: 'POST_TEST',
  WORKFLOW_STAGE_POST_5C_CLEANUP: 'POST_TEST',
};

function resolveV2StageKey(payload: Record<string, unknown>): string {
  const explicit = typeof payload.stage_key === 'string' ? payload.stage_key.trim() : '';
  if (explicit && explicit.toUpperCase() !== 'UNSPECIFIED') {
    return explicit;
  }
  const protoStage = typeof payload.stage === 'string' ? payload.stage.trim() : '';
  if (!protoStage) return '';
  const upper = protoStage.toUpperCase();
  if (V2_STAGE_PROTO_KEY_MAP[upper]) return V2_STAGE_PROTO_KEY_MAP[upper];
  const stripped = upper.replace(/^WORKFLOW_STAGE_/, '');
  return stripped === 'UNSPECIFIED' ? '' : stripped;
}

function normalizeV2StageOutcome(raw: unknown): { outcome: string; status: string } {
  const rawText = typeof raw === 'string' ? raw.trim() : '';
  const outcome = rawText.startsWith('STAGE_OUTCOME_')
    ? rawText.slice('STAGE_OUTCOME_'.length)
    : rawText;
  const status = outcome === '' || outcome === 'UNSPECIFIED' ? 'RUNNING' : outcome;
  return { outcome, status };
}

function planRunIdFromMessage(message: RealtimeV2Message<unknown>): number | null {
  return message.room?.startsWith('plan_run:')
    ? parsePositiveInt(message.room.slice('plan_run:'.length))
    : null;
}

function patchV2LiveStateJob(
  queryClient: QueryClient,
  planRunId: number,
  jobId: number,
  updater: (job: Record<string, unknown>) => Record<string, unknown>,
): void {
  queryClient.setQueryData(v2Keys.planRunLiveState(planRunId), (prev: unknown) => {
    if (!isPlainRecord(prev) || !Array.isArray(prev.jobs)) return prev;
    let changed = false;
    const jobs = prev.jobs.map((item) => {
      if (!isPlainRecord(item)) return item;
      const itemJobId = parsePositiveInt(item.job_id ?? item.id);
      if (itemJobId !== jobId) return item;
      changed = true;
      return updater(item);
    });
    return changed ? { ...prev, jobs } : prev;
  });
}

export function applyRealtimeDeltaPatch(
  queryClient: QueryClient,
  message: RealtimeV2Message<unknown>,
): boolean {
  if (!isPlainRecord(message.payload)) return false;
  const payload = message.payload;

  switch (message.type) {
    case SOCKET_MESSAGE_TYPES.DASHBOARD_SUMMARY: {
      queryClient.setQueryData(['dashboard-summary'], (prev: unknown) =>
        isPlainRecord(prev) ? { ...prev, ...payload } : payload,
      );
      return true;
    }

    case SOCKET_MESSAGE_TYPES.DEVICE_UPDATE: {
      const serial = typeof payload.serial === 'string' ? payload.serial : null;
      const deviceId = parsePositiveInt(payload.id ?? payload.device_id);
      if (!serial && deviceId === null) return false;

      const matcher = (row: Record<string, unknown>) =>
        (serial !== null && row.serial === serial)
        || (deviceId !== null && parsePositiveInt(row.id) === deviceId);

      queryClient.setQueriesData(
        {
          queryKey: deviceKeys.allLists(),
          predicate: (query) => {
            const key = query.queryKey;
            if (key.length >= 2 && key[1] === 'facets') return false;
            if (key.length >= 3 && (key[2] === 'return-debts' || key[2] === 'runs')) return false;
            return true;
          },
        },
        (existing) => patchCollectionItem(existing, matcher, payload),
      );

      if (deviceId !== null) {
        queryClient.setQueryData(deviceKeys.detail(deviceId), (prev: unknown) =>
          isPlainRecord(prev) ? { ...prev, ...payload } : prev,
        );
      }
      return true;
    }

    case SOCKET_MESSAGE_TYPES.PLAN_RUN_STATUS: {
      const roomRunId = message.room?.startsWith('plan_run:')
        ? parsePositiveInt(message.room.slice('plan_run:'.length))
        : null;
      const runId = parsePositiveInt(payload.run_id ?? payload.plan_run_id ?? payload.id) ?? roomRunId;
      if (runId === null) return false;

      const patch: Record<string, unknown> = { ...payload };
      delete patch.run_id;
      delete patch.plan_run_id;

      queryClient.setQueryData(planRunKeys.detail(runId), (prev: unknown) =>
        isPlainRecord(prev) ? { ...prev, ...patch } : prev,
      );
      queryClient.setQueryData(planRunKeys.summary(runId), (prev: unknown) =>
        isPlainRecord(prev) ? { ...prev, ...patch } : prev,
      );
      queryClient.setQueriesData({ queryKey: ['plan-runs-list'] }, (existing) =>
        patchCollectionItem(existing, (row) => parsePositiveInt(row.id) === runId, patch),
      );
      return true;
    }

    case SOCKET_MESSAGE_TYPES.JOB_STATUS: {
      const roomRunId = message.room?.startsWith('plan_run:')
        ? parsePositiveInt(message.room.slice('plan_run:'.length))
        : null;
      const runId = parsePositiveInt(payload.run_id ?? payload.plan_run_id) ?? roomRunId;
      const jobId = parsePositiveInt(payload.job_id ?? payload.id);
      if (jobId === null) return false;

      const patch: Record<string, unknown> = { ...payload };
      if (runId !== null) {
        queryClient.setQueryData(planRunKeys.jobDetail(runId, jobId), (prev: unknown) =>
          isPlainRecord(prev) ? { ...prev, ...patch } : prev,
        );
        queryClient.setQueriesData({ queryKey: planRunKeys.devicesByRun(runId) }, (existing) =>
          patchCollectionItem(
            existing,
            (row) => parsePositiveInt(row.job_id ?? row.id) === jobId,
            patch,
          ),
        );
      }
      return true;
    }

    // ── V2 房间 v2.* JSON 事件（I1，#4576 / #4573；4C 产物事件 #4767）──────────
    case 'v2.job.launch_receipt': {
      const runId =
        parsePositiveInt(payload.plan_run_id ?? payload.run_id) ?? planRunIdFromMessage(message);
      const jobId = parsePositiveInt(payload.job_id ?? payload.id);
      if (runId !== null && jobId !== null) {
        patchV2LiveStateJob(queryClient, runId, jobId, (job) => {
          const existingReceipt = isPlainRecord(job.launch_receipt) ? job.launch_receipt : {};
          return {
            ...job,
            status: job.status === 'PENDING' || job.status === undefined ? 'RUNNING' : job.status,
            execution_epoch: payload.execution_epoch ?? job.execution_epoch,
            launch_receipt: {
              ...existingReceipt,
              present: true,
              verified: Boolean(payload.verified),
              specialty_key: payload.specialty_key ?? existingReceipt.specialty_key ?? null,
              active_pid: payload.active_pid ?? existingReceipt.active_pid ?? null,
            },
          };
        });
      }
      return true;
    }

    case 'v2.job.stage_progress': {
      const runId = parsePositiveInt(payload.plan_run_id) ?? planRunIdFromMessage(message);
      const jobId = parsePositiveInt(payload.job_id);
      if (runId !== null && jobId !== null) {
        const stageKey = resolveV2StageKey(payload);
        if (stageKey) {
          const protoStage = typeof payload.stage === 'string' ? payload.stage : '';
          const stepId = typeof payload.step_id === 'string' ? payload.step_id : '';
          const { outcome, status } = normalizeV2StageOutcome(payload.outcome);
          const progressEntry: Record<string, unknown> = {
            stage: stageKey,
            status,
            proto_stage: protoStage,
            track: typeof payload.track === 'string' ? payload.track : '',
            step_id: stepId,
            outcome,
            message: typeof payload.message === 'string' ? payload.message : '',
            emitted_at_unix_ms:
              typeof payload.emitted_at_unix_ms === 'number' ? payload.emitted_at_unix_ms : 0,
            execution_epoch:
              typeof payload.execution_epoch === 'number' ? payload.execution_epoch : 0,
            lease_fencing_token:
              typeof payload.lease_fencing_token === 'number'
                ? payload.lease_fencing_token
                : 0,
            observed: true,
          };
          patchV2LiveStateJob(queryClient, runId, jobId, (job) => {
            const existing = Array.isArray(job.six_stage_progress)
              ? job.six_stage_progress
              : [];
            const nextProgress = existing.map((row) => {
              if (!isPlainRecord(row) || row.stage !== stageKey) return row;
              return { ...row, ...progressEntry };
            });
            return {
              ...job,
              execution_epoch: payload.execution_epoch ?? job.execution_epoch,
              lease_fencing_token: payload.lease_fencing_token ?? job.lease_fencing_token,
              current_stage: progressEntry,
              six_stage_progress: nextProgress,
            };
          });
          queryClient.setQueryData(v2Keys.planRunLiveState(runId), (prev: unknown) => {
            if (!isPlainRecord(prev) || !isPlainRecord(prev.stages)) return prev;
            return { ...prev, stages: { ...prev.stages, [stageKey]: status } };
          });
        }
      }
      return true;
    }

    case 'v2.collector.health_alert': {
      const runId = parsePositiveInt(payload.plan_run_id) ?? planRunIdFromMessage(message);
      const jobId = parsePositiveInt(payload.job_id);
      if (runId !== null && jobId !== null) {
        const status = typeof payload.status === 'string' ? payload.status : 'ERROR';
        patchV2LiveStateJob(queryClient, runId, jobId, (job) => {
          const prevHealth = isPlainRecord(job.collector_health) ? job.collector_health : {};
          return {
            ...job,
            execution_epoch: payload.execution_epoch ?? job.execution_epoch,
            collector_health: {
              ...prevHealth,
              status,
              alert_active: true,
              blind: status !== 'OK' && status !== 'UNSPECIFIED',
              detail: payload.detail ?? prevHealth.detail ?? null,
            },
          };
        });
        queryClient.invalidateQueries({ queryKey: v2Keys.planRunLogMonitor(runId) });
      }
      return true;
    }

    case 'v2.log.occurrence': {
      const runId = parsePositiveInt(payload.plan_run_id) ?? planRunIdFromMessage(message);
      if (runId !== null) {
        queryClient.invalidateQueries({ queryKey: v2Keys.planRunLogMonitor(runId) });
      }
      return true;
    }

    case 'v2.log.representative_verified': {
      const runId = parsePositiveInt(payload.plan_run_id) ?? planRunIdFromMessage(message);
      if (runId !== null) {
        queryClient.invalidateQueries({ queryKey: v2Keys.planRunLogMonitor(runId) });
      }
      return true;
    }

    case 'v2.job.completed': {
      const runId = parsePositiveInt(payload.plan_run_id) ?? planRunIdFromMessage(message);
      const jobId = parsePositiveInt(payload.job_id);
      if (runId !== null && jobId !== null) {
        patchV2LiveStateJob(queryClient, runId, jobId, (job) => {
          const prevStream = isPlainRecord(job.stream_state) ? job.stream_state : {};
          return {
            ...job,
            status: typeof payload.terminal_status === 'string' ? payload.terminal_status : job.status,
            stream_state: {
              ...prevStream,
              terminal_status:
                payload.terminal_status ?? prevStream.terminal_status ?? null,
              lease_disposition:
                payload.lease_disposition ?? prevStream.lease_disposition ?? null,
              log_stream_final_seq:
                payload.log_stream_final_seq ?? prevStream.log_stream_final_seq ?? null,
              log_occurrence_count:
                payload.log_occurrence_count ?? prevStream.log_occurrence_count ?? null,
              log_stream_complete:
                payload.log_stream_complete ?? prevStream.log_stream_complete ?? null,
            },
          };
        });
        queryClient.invalidateQueries({ queryKey: v2Keys.planRunLogMonitor(runId) });
        // 5B 排空与终态收尾会补齐 custom-artifacts 直传，同步失效 4C 产物列表（#4767 §3 U3）
        queryClient.invalidateQueries({
          queryKey: v2Keys.planRunCustomArtifactsAll(runId),
        });
      }
      return true;
    }

    case 'v2.custom_artifact.uploaded': {
      const runId = parsePositiveInt(payload.plan_run_id) ?? planRunIdFromMessage(message);
      if (runId !== null) {
        queryClient.invalidateQueries({
          queryKey: v2Keys.planRunCustomArtifactsAll(runId),
        });
        queryClient.invalidateQueries({ queryKey: v2Keys.planRunLiveState(runId) });
      }
      return true;
    }

    case 'v2.delivery.package_frozen': {
      const rootRunId = parsePositiveInt(payload.root_plan_run_id);
      const packageId = typeof payload.package_id === 'string' ? payload.package_id : null;
      const projectionRunIds = new Set<number>();
      if (rootRunId !== null) projectionRunIds.add(rootRunId);
      if (Array.isArray(payload.plan_run_ids)) {
        for (const rawId of payload.plan_run_ids) {
          const relatedRunId = parsePositiveInt(rawId);
          if (relatedRunId !== null) projectionRunIds.add(relatedRunId);
        }
      }
      const roomRunId = planRunIdFromMessage(message);
      if (roomRunId !== null) projectionRunIds.add(roomRunId);
      for (const relatedRunId of projectionRunIds) {
        queryClient.invalidateQueries({ queryKey: v2Keys.deliveryProjection(relatedRunId) });
      }
      if (packageId) {
        queryClient.invalidateQueries({ queryKey: v2Keys.freezePackage(packageId) });
      }
      queryClient.invalidateQueries({ queryKey: v2Keys.freezePackagesAll() });
      return true;
    }

    case 'v2.delivery.export_status': {
      const exportId = typeof payload.export_id === 'string' ? payload.export_id : null;
      const packageId = typeof payload.package_id === 'string' ? payload.package_id : null;
      const rootRunId = parsePositiveInt(payload.root_plan_run_id);
      if (exportId) {
        queryClient.setQueryData(v2Keys.deliveryExport(exportId), (prev: unknown) =>
          isPlainRecord(prev) ? { ...prev, ...payload } : prev,
        );
        queryClient.invalidateQueries({ queryKey: v2Keys.deliveryExport(exportId) });
      }
      if (packageId) {
        queryClient.invalidateQueries({ queryKey: v2Keys.deliveryExports(packageId) });
        queryClient.invalidateQueries({ queryKey: v2Keys.freezePackage(packageId) });
      }
      queryClient.invalidateQueries({ queryKey: v2Keys.freezePackagesAll() });
      if (rootRunId !== null) {
        queryClient.invalidateQueries({ queryKey: v2Keys.deliveryProjection(rootRunId) });
      }
      queryClient.invalidateQueries({ queryKey: v2Keys.deliveryProjectionAll() });
      return true;
    }

    case 'v2.host.telemetry_edge': {
      const hostId = typeof payload.host_id === 'string' ? payload.host_id : null;
      const offlineEdge = payload.status === 'OFFLINE';
      queryClient.setQueriesData({ queryKey: v2Keys.fleetLiveTelemetryAll() }, (existing) => {
        if (!isPlainRecord(existing) || !Array.isArray(existing.hosts) || !hostId) {
          return existing;
        }
        let changed = false;
        const hosts = existing.hosts.map((row) => {
          if (!isPlainRecord(row) || row.host_id !== hostId) return row;
          changed = true;
          return {
            ...row,
            present: !offlineEdge,
            ...(typeof payload.status === 'string' ? { status: payload.status } : {}),
            ...(typeof payload.agent_instance_id === 'string'
              ? { agent_instance_id: payload.agent_instance_id }
              : {}),
            ...(typeof payload.observed_at_unix_ms === 'number'
              ? { observed_at_unix_ms: payload.observed_at_unix_ms }
              : {}),
          };
        });
        return changed ? { ...existing, hosts } : existing;
      });
      queryClient.invalidateQueries({ queryKey: v2Keys.fleetLiveTelemetryAll() });
      return true;
    }

    case 'v2.device.offline_edge': {
      const serial = typeof payload.serial === 'string' ? payload.serial : null;
      if (serial) {
        queryClient.setQueriesData({ queryKey: v2Keys.fleetLiveTelemetryAll() }, (existing) =>
          patchCollectionItem(existing, (row) => row.serial === serial, { adb_state: 'offline' }),
        );
      }
      queryClient.invalidateQueries({ queryKey: v2Keys.fleetLiveTelemetryAll() });
      return true;
    }

    default:
      return false;
  }
}

// ---------------------------------------------------------------------------
// 单例原生 WebSocket 管理器（引用计数 + 空闲断连 + 有界刷新/退避重连）
// ---------------------------------------------------------------------------

const IDLE_DISCONNECT_MS = 30_000;
const MAX_AUTH_RECOVERY_ATTEMPTS = 2;
const AUTH_RETRY_DELAYS_MS = [3_000, 6_000, 12_000, 24_000] as const;
const RECONNECT_BASE_DELAY_MS = 1_000;
const RECONNECT_MAX_DELAY_MS = 30_000;

let _ws: WebSocket | null = null;
let _wsOpenedOnce = false;
let _manualClose = false;
let _status: ConnectionStatus = 'disconnected';
let _hookRefcount = 0;
let _idleTimer: ReturnType<typeof setTimeout> | null = null;
let _reconnectTimer: ReturnType<typeof setTimeout> | null = null;
let _reconnectAttempt = 0;
let _authRecoveryInFlight = false;
let _authRecoveryAttempts = 0;
let _authRetryAttempts = 0;
let _onlineListenerAttached = false;

const _statusListeners = new Set<(status: ConnectionStatus, attempt: number) => void>();
const _roomListeners = new Map<string, Set<(msg: RealtimeV2Message<unknown>) => void>>();
const _activeRooms = new Map<string, number>();
const _activeSseClosers = new Set<() => void>();

function _notifyStatus(status: ConnectionStatus): void {
  _status = status;
  _statusListeners.forEach((fn) => fn(status, _reconnectAttempt));
}

function _cancelIdleDisconnect(): void {
  if (_idleTimer !== null) {
    clearTimeout(_idleTimer);
    _idleTimer = null;
  }
}

function _cancelReconnectTimer(): void {
  if (_reconnectTimer !== null) {
    clearTimeout(_reconnectTimer);
    _reconnectTimer = null;
  }
}

function _scheduleIdleDisconnect(): void {
  _cancelIdleDisconnect();
  _idleTimer = setTimeout(() => {
    _idleTimer = null;
    if (_hookRefcount === 0) {
      disconnectRealtimeV2();
    }
  }, IDLE_DISCONNECT_MS);
}

function _sendRawFrame(frame: Record<string, unknown>): boolean {
  if (!_ws || _ws.readyState !== WebSocket.OPEN) {
    return false;
  }
  try {
    _ws.send(JSON.stringify(frame));
    return true;
  } catch {
    return false;
  }
}

function _scheduleBackoffReconnect(): void {
  if (_manualClose || _hookRefcount === 0 || _reconnectTimer !== null) return;
  _reconnectAttempt += 1;
  const delay = Math.min(
    RECONNECT_BASE_DELAY_MS * (2 ** Math.min(_reconnectAttempt - 1, 5)),
    RECONNECT_MAX_DELAY_MS,
  );
  _notifyStatus('connecting');
  _reconnectTimer = setTimeout(() => {
    _reconnectTimer = null;
    if (!_manualClose && _hookRefcount > 0) {
      _openWebSocket();
    }
  }, delay);
}

function _scheduleAuthRetry(): void {
  if (_manualClose || _hookRefcount === 0 || _reconnectTimer !== null) return;
  if (_authRetryAttempts >= AUTH_RETRY_DELAYS_MS.length) return;
  const delay = AUTH_RETRY_DELAYS_MS[_authRetryAttempts];
  _authRetryAttempts += 1;
  _reconnectAttempt += 1;
  _reconnectTimer = setTimeout(() => {
    _reconnectTimer = null;
    if (!_manualClose && _hookRefcount > 0) {
      _authRecoveryAttempts = 0;
      _openWebSocket();
    }
  }, delay);
}

function _handleOnline(): void {
  if (_hookRefcount === 0 || _manualClose) return;
  if (_ws && (_ws.readyState === WebSocket.OPEN || _ws.readyState === WebSocket.CONNECTING)) {
    return;
  }
  _cancelReconnectTimer();
  _reconnectAttempt = 0;
  _authRecoveryAttempts = 0;
  _authRetryAttempts = 0;
  _openWebSocket();
}

function _ensureOnlineListener(): void {
  if (_onlineListenerAttached || typeof window === 'undefined') return;
  window.addEventListener('online', _handleOnline);
  _onlineListenerAttached = true;
}

function _detachOnlineListener(): void {
  if (!_onlineListenerAttached || typeof window === 'undefined') return;
  window.removeEventListener('online', _handleOnline);
  _onlineListenerAttached = false;
}

function _handleAuthRecovery(): void {
  if (_authRecoveryInFlight || _manualClose) return;
  if (_authRecoveryAttempts >= MAX_AUTH_RECOVERY_ATTEMPTS) {
    _notifyStatus('error');
    _scheduleAuthRetry();
    return;
  }
  _authRecoveryInFlight = true;
  _authRecoveryAttempts += 1;
  void refreshAccessToken().then((result) => {
    _authRecoveryInFlight = false;
    if (_manualClose || _hookRefcount === 0) return;
    if (result === 'recovered') {
      // 仅在 ws.onopen 真正握手成功后才清零 _authRecoveryAttempts，
      // 防止 REST refresh 成功但 WS 仍被拒（如开关关闭/Origin 拒）时死循环。
      _openWebSocket();
    } else {
      // #703: rejected / transient 均不在此强制登出，页面跳转交由 REST 拦截器裁决
      _notifyStatus('error');
      _scheduleAuthRetry();
    }
  });
}

function _dispatchMessage(msg: RealtimeV2Message<unknown>): void {
  const room = msg.room;
  if (room) {
    const listeners = _roomListeners.get(room);
    if (listeners) {
      listeners.forEach((fn) => fn(msg));
    }
  }
}

function _openWebSocket(): WebSocket | null {
  if (typeof WebSocket === 'undefined') return null;
  if (_ws && (_ws.readyState === WebSocket.OPEN || _ws.readyState === WebSocket.CONNECTING)) {
    return _ws;
  }

  _manualClose = false;
  _wsOpenedOnce = false;
  _cancelReconnectTimer();
  _notifyStatus('connecting');

  const initialRooms = Array.from(_activeRooms.keys());
  const url = v2DashboardWsUrl(initialRooms.length > 0 ? initialRooms : undefined);
  const ws = new WebSocket(url);
  _ws = ws;

  ws.onopen = () => {
    if (_ws !== ws) return;
    _wsOpenedOnce = true;
    _reconnectAttempt = 0;
    _authRecoveryAttempts = 0;
    _authRetryAttempts = 0;
    _notifyStatus('connected');
    for (const room of _activeRooms.keys()) {
      _sendRawFrame({ action: 'subscribe', room });
    }
  };

  ws.onmessage = (event: MessageEvent) => {
    if (_ws !== ws || typeof event.data !== 'string') return;
    let parsed: unknown;
    try {
      parsed = JSON.parse(event.data);
    } catch {
      return;
    }
    if (!isPlainRecord(parsed) || typeof parsed.type !== 'string') return;

    if (parsed.type === 'PING') {
      _sendRawFrame({ action: 'ping', ts: Date.now() });
      return;
    }
    if (
      parsed.type === 'HELLO'
      || parsed.type === 'PONG'
      || parsed.type === 'SUBSCRIBED'
      || parsed.type === 'UNSUBSCRIBED'
      || parsed.type === 'ERROR'
    ) {
      return;
    }

    const msg: RealtimeV2Message<unknown> = {
      type: parsed.type,
      room: typeof parsed.room === 'string' ? parsed.room : undefined,
      payload: parsed.payload ?? {},
      timestamp: typeof parsed.timestamp === 'string' ? parsed.timestamp : new Date().toISOString(),
      seq: typeof parsed.seq === 'number' ? parsed.seq : undefined,
    };
    _dispatchMessage(msg);
  };

  ws.onclose = (event: CloseEvent) => {
    if (_ws !== ws) return;
    _ws = null;
    if (_manualClose || event.code === 1000) {
      _notifyStatus('disconnected');
      return;
    }
    const likelyAuthRejection =
      event.code === 4401
      || event.code === 1008
      || (!_wsOpenedOnce && event.code === 1006);
    if (likelyAuthRejection) {
      _handleAuthRecovery();
      return;
    }
    _notifyStatus('disconnected');
    _scheduleBackoffReconnect();
  };

  ws.onerror = () => {
    if (_ws !== ws) return;
    // onclose 将紧随触发并统一归口到认证恢复或退避重连
  };

  return ws;
}

function _subscribeRoom(room: string): void {
  const count = _activeRooms.get(room) ?? 0;
  _activeRooms.set(room, count + 1);
  if (count === 0) {
    _sendRawFrame({ action: 'subscribe', room });
  }
}

function _unsubscribeRoom(room: string): void {
  const count = _activeRooms.get(room) ?? 0;
  if (count <= 1) {
    _activeRooms.delete(room);
    _sendRawFrame({ action: 'unsubscribe', room });
  } else {
    _activeRooms.set(room, count - 1);
  }
}

function _addRoomListener(room: string, fn: (msg: RealtimeV2Message<unknown>) => void): void {
  let set = _roomListeners.get(room);
  if (!set) {
    set = new Set();
    _roomListeners.set(room, set);
  }
  set.add(fn);
}

function _removeRoomListener(room: string, fn: (msg: RealtimeV2Message<unknown>) => void): void {
  const set = _roomListeners.get(room);
  if (set) {
    set.delete(fn);
    if (set.size === 0) {
      _roomListeners.delete(room);
    }
  }
}

/** 登出 / 401 终态强制断开并清空全部定时器、SSE 流与会话恢复计数。 */
export function disconnectRealtimeV2(): void {
  _manualClose = true;
  _cancelIdleDisconnect();
  _cancelReconnectTimer();
  _detachOnlineListener();
  _authRecoveryInFlight = false;
  _authRecoveryAttempts = 0;
  _authRetryAttempts = 0;
  _reconnectAttempt = 0;
  if (_ws) {
    const closing = _ws;
    _ws = null;
    try {
      closing.close(1000, 'Client logout');
    } catch {
      // ignore close errors on already-closed sockets
    }
  }
  for (const closeSse of Array.from(_activeSseClosers)) {
    closeSse();
  }
  _activeSseClosers.clear();
  _notifyStatus('disconnected');
}

/** 仅供单测重置模块单例状态。 */
export function resetRealtimeV2ForTests(): void {
  disconnectRealtimeV2();
  _hookRefcount = 0;
  _activeRooms.clear();
  _roomListeners.clear();
  _statusListeners.clear();
  _manualClose = false;
}

/**
 * V2 原生 WebSocket / SSE 增量订阅 Hook。
 *
 * `descriptor` 接受与 `useSocketIO` 相同的订阅描述符（`dashboard` / `fleet:devices` /
 * `plan_run:<id>` / `console:<runId>`）以及 V2 细粒度房间（`host:<id>` / `device:<serial>` / `job:<id>`）。
 */
export function useRealtimeV2<T = Record<string, unknown>>(
  descriptor: string,
  options: UseRealtimeV2Options<T> = {},
): UseRealtimeV2Return<T> {
  const {
    enabled = true,
    onConnect,
    onDisconnect,
    onMessage,
    trackLastMessage = true,
    autoPatchCache = true,
    transport = 'ws',
  } = options;

  const queryClient = useQueryClient();
  const [connectionStatus, setConnectionStatus] = useState<ConnectionStatus>(_status);
  const [reconnectAttempt, setReconnectAttempt] = useState<number>(_reconnectAttempt);
  const [lastMessage, setLastMessage] = useState<RealtimeV2Message<T> | null>(null);
  const callbacksRef = useRef({ onConnect, onDisconnect, onMessage });

  useEffect(() => {
    callbacksRef.current = { onConnect, onDisconnect, onMessage };
  }, [onConnect, onDisconnect, onMessage]);

  // 1) WebSocket 房间登记与事件消费：必须早于下方建连 Effect，确保首次建连 URL
  //    携带 ?rooms=<room>，避免服务端隐式订阅 global 破坏房间隔离（R3 / #2369）。
  useEffect(() => {
    if (!enabled || transport !== 'ws') return;
    const room = parseV2Subscription(descriptor);
    if (!room) return;

    _subscribeRoom(room);

    const handler = (rawMsg: RealtimeV2Message<unknown>) => {
      if (autoPatchCache) {
        applyRealtimeDeltaPatch(queryClient, rawMsg);
      }
      const typed = rawMsg as RealtimeV2Message<T>;
      if (trackLastMessage) {
        setLastMessage(typed);
      }
      callbacksRef.current.onMessage?.(typed);
    };
    _addRoomListener(room, handler);

    return () => {
      _removeRoomListener(room, handler);
      _unsubscribeRoom(room);
    };
  }, [enabled, transport, descriptor, trackLastMessage, autoPatchCache, queryClient]);

  // 2) WebSocket 传输生命周期
  useEffect(() => {
    if (!enabled || transport !== 'ws') return;
    const room = parseV2Subscription(descriptor);
    if (!room) return;

    _hookRefcount += 1;
    _cancelIdleDisconnect();
    _ensureOnlineListener();

    const statusHandler = (nextStatus: ConnectionStatus, attempt: number) => {
      setConnectionStatus(nextStatus);
      setReconnectAttempt(attempt);
      if (nextStatus === 'connected') callbacksRef.current.onConnect?.();
      if (nextStatus === 'disconnected') callbacksRef.current.onDisconnect?.();
    };
    _statusListeners.add(statusHandler);

    _openWebSocket();
    // eslint-disable-next-line react-hooks/set-state-in-effect -- 同步当前共享连接态
    setConnectionStatus(_status);
    setReconnectAttempt(_reconnectAttempt);

    return () => {
      _statusListeners.delete(statusHandler);
      _hookRefcount = Math.max(0, _hookRefcount - 1);
      if (_hookRefcount === 0) {
        _detachOnlineListener();
        _scheduleIdleDisconnect();
      }
    };
  }, [enabled, transport, descriptor]);

  // 3) 代理兼容备选 SSE 传输（EventSource）：走默认 message 事件全量接收任意 type，
  //    并登记到 _activeSseClosers 以接受 disconnectRealtimeV2() / disconnect() 强制关闭（R4）。
  useEffect(() => {
    if (!enabled || transport !== 'sse') return;
    const room = parseV2Subscription(descriptor);
    if (!room || typeof EventSource === 'undefined') return;

    // eslint-disable-next-line react-hooks/set-state-in-effect -- 标记 SSE 连接中
    setConnectionStatus('connecting');
    const es = new EventSource(v2EventsStreamUrl([room]), { withCredentials: true });
    let closed = false;

    const closeSse = () => {
      if (closed) return;
      closed = true;
      _activeSseClosers.delete(closeSse);
      es.close();
      setConnectionStatus('disconnected');
      callbacksRef.current.onDisconnect?.();
    };
    _activeSseClosers.add(closeSse);

    const onEventPayload = (ev: MessageEvent) => {
      if (closed || typeof ev.data !== 'string') return;
      let parsed: unknown;
      try {
        parsed = JSON.parse(ev.data);
      } catch {
        return;
      }
      if (!isPlainRecord(parsed) || typeof parsed.type !== 'string') return;
      if (parsed.type === 'HELLO') return;
      const msg: RealtimeV2Message<unknown> = {
        type: parsed.type,
        room: typeof parsed.room === 'string' ? parsed.room : room,
        payload: parsed.payload ?? {},
        timestamp: typeof parsed.timestamp === 'string' ? parsed.timestamp : new Date().toISOString(),
        seq: typeof parsed.seq === 'number' ? parsed.seq : undefined,
      };
      if (autoPatchCache) {
        applyRealtimeDeltaPatch(queryClient, msg);
      }
      const typed = msg as RealtimeV2Message<T>;
      if (trackLastMessage) {
        setLastMessage(typed);
      }
      callbacksRef.current.onMessage?.(typed);
    };

    es.onopen = () => {
      if (closed) return;
      setConnectionStatus('connected');
      callbacksRef.current.onConnect?.();
    };
    es.onerror = () => {
      if (closed) return;
      setConnectionStatus('error');
    };
    es.onmessage = onEventPayload;

    return closeSse;
  }, [enabled, transport, descriptor, trackLastMessage, autoPatchCache, queryClient]);

  return {
    isConnected: connectionStatus === 'connected',
    connectionStatus,
    lastMessage,
    sendFrame: _sendRawFrame,
    reconnectAttempt,
    connect: () => {
      if (transport === 'ws') {
        _ensureOnlineListener();
        _openWebSocket();
      }
    },
    disconnect: disconnectRealtimeV2,
  };
}
