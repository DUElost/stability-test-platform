/**
 * 主机运维操作编排：单台/批量安装、能力前置收敛与热更新共用，前端并发闸门（默认 2）。
 * 闸门语义：同时最多 N 台在跑（存在 consoleRunId 时轮询至 RunConsole 终态才释放槽位，
 * 确保维护窗口释放与后处理落库完成后再推进下一台）。
 */
import { useCallback, useLayoutEffect, useRef, useState } from 'react';
import { api } from '@/utils/api';
import type { HotUpdateResult } from '@/utils/api/hosts';
import type { HostCapabilitiesMatrix, HostCapabilityOutcome } from '@/utils/api/types';
import {
  classifyImmediateHotUpdateResult,
  deriveOutcomesFromMatrix,
  formatHotUpdateCapabilityAlert,
} from '@/pages/hosts/bulkHotUpdate';

export type HostOpKind =
  | 'install'
  | 'reinstall'
  | 'hot_update'
  | 'capabilities_converge'
  | 'flash_prereqs';

export type HostOpStatus =
  | 'pending'
  | 'running'
  | 'success'
  | 'partial_failed'
  | 'pending_verify'
  | 'failed'
  /** #2255：显式取消（或运行记录丢失）是独立终态——取消 ≠ 失败 */
  | 'canceled'
  | 'skipped';

export interface HostOpItem {
  hostId: string;
  label: string;
  kind: HostOpKind;
  status: HostOpStatus;
  consoleRunId?: string | null;
  error?: string;
  capabilityStatus?: string;
  capabilityOutcomes?: Record<string, HostCapabilityOutcome>;
}

export interface HostOpTarget {
  hostId: string | number;
  label: string;
  agentInstalled?: boolean;
  abortRunningJobs?: boolean;
}

export interface HostOpTerminalEvent {
  hostId: string;
  label: string;
  kind: HostOpKind;
  ok: boolean;
  status: string;
  error?: string;
  /** 本次批次目标总数（单机为 1；多机批量 > 1，调用方可据此避免逐台全表重拉）。 */
  batchSize?: number;
}

export interface HotUpdateSkippedSeed {
  hostId: string | number;
  label: string;
  error: string;
}

export interface HotUpdateCapabilityIssueItem {
  hostId: string;
  label: string;
  error: string;
  capabilityStatus?: string;
  capabilityOutcomes?: Record<string, HostCapabilityOutcome>;
  result?: HotUpdateResult;
}

export interface HotUpdateBatchResult {
  succeeded: Array<{ hostId: string; label: string; result: HotUpdateResult }>;
  partialFailed: HotUpdateCapabilityIssueItem[];
  pendingVerify: HotUpdateCapabilityIssueItem[];
  failed: Array<{ hostId: string; label: string; error: string; httpStatus?: number }>;
  skipped: Array<{
    hostId: string;
    label: string;
    error: string;
    httpStatus?: number;
    retryAfterSeconds?: number;
    activeJobCount?: number;
  }>;
}

const DEFAULT_CONCURRENCY = 2;
const DEFAULT_POLL_MS = 2000;
const DEFAULT_TIMEOUT_MS = 900_000;
const DEFAULT_RATE_LIMIT_MAX_RETRIES = 2;
const DEFAULT_RATE_LIMIT_FALLBACK_SECONDS = 5;
const MAX_RATE_LIMIT_WAIT_SECONDS = 65;

interface ErrorLike {
  status?: number;
  message?: string;
  details?: Record<string, unknown>;
  responseData?: { detail?: unknown; error?: unknown };
  originalError?: {
    response?: {
      status?: number;
      headers?: Record<string, unknown>;
      data?: { detail?: unknown };
    };
  };
  response?: {
    status?: number;
    headers?: Record<string, unknown>;
    data?: { detail?: unknown };
  };
}

function extractRawDetail(err: unknown): unknown {
  const e = err as ErrorLike | undefined;
  return (
    e?.response?.data?.detail ??
    e?.originalError?.response?.data?.detail ??
    e?.responseData?.detail ??
    e?.details
  );
}

function extractErrorMessage(err: unknown): string {
  const e = err as ErrorLike | undefined;
  const detail = extractRawDetail(err);
  if (typeof detail === 'string') return detail;
  if (detail && typeof detail === 'object' && 'message' in detail) {
    return String((detail as { message?: string }).message);
  }
  return e?.message ?? '未知错误';
}

function extractHttpStatus(err: unknown): number | undefined {
  const e = err as ErrorLike | undefined;
  if (typeof e?.status === 'number') return e.status;
  if (typeof e?.response?.status === 'number') return e.response.status;
  if (typeof e?.originalError?.response?.status === 'number') {
    return e.originalError.response.status;
  }
  return undefined;
}

function extractRetryAfterSeconds(err: unknown): number | null {
  if (extractHttpStatus(err) !== 429) return null;
  const e = err as ErrorLike | undefined;
  const headers = e?.response?.headers ?? e?.originalError?.response?.headers;
  let parsed: number | null = null;
  if (headers && typeof headers === 'object') {
    for (const [key, val] of Object.entries(headers)) {
      if (key.toLowerCase() === 'retry-after' && val != null) {
        const n = Number(val);
        if (Number.isFinite(n) && n > 0) {
          parsed = Math.ceil(n);
          break;
        }
      }
    }
  }
  if (parsed === null) {
    const msg = extractErrorMessage(err);
    const match = /try again in\s+(\d+)\s*seconds?/i.exec(msg);
    if (match) {
      const n = Number(match[1]);
      if (Number.isFinite(n) && n > 0) parsed = Math.ceil(n);
    }
  }
  const resolved = parsed ?? DEFAULT_RATE_LIMIT_FALLBACK_SECONDS;
  return Math.min(MAX_RATE_LIMIT_WAIT_SECONDS, Math.max(1, resolved));
}

function extractHotUpdateConflict(err: unknown): {
  message: string;
  retryAfterSeconds?: number;
  activeJobCount?: number;
} | null {
  if (extractHttpStatus(err) !== 409) return null;
  const detail = extractRawDetail(err);
  if (typeof detail === 'string') {
    return { message: extractErrorMessage(err) };
  }
  if (detail && typeof detail === 'object' && detail !== null) {
    const d = detail as {
      message?: string;
      retry_after_seconds?: number;
      active_jobs?: unknown[];
    };
    return {
      message: typeof d.message === 'string' ? d.message : extractErrorMessage(err),
      retryAfterSeconds:
        typeof d.retry_after_seconds === 'number' ? d.retry_after_seconds : undefined,
      activeJobCount: Array.isArray(d.active_jobs) ? d.active_jobs.length : undefined,
    };
  }
  return { message: extractErrorMessage(err) };
}

function extract409ConsoleId(err: unknown): string | null {
  if (extractHttpStatus(err) !== 409) return null;
  const detail = extractRawDetail(err);
  if (
    detail &&
    typeof detail === 'object' &&
    detail !== null &&
    'console_run_id' in detail &&
    typeof (detail as { console_run_id?: string }).console_run_id === 'string'
  ) {
    return (detail as { console_run_id: string }).console_run_id;
  }
  return null;
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/**
 * console 摘要 → 调用方口径的终态（ADR-0044 D4：结果可能来自活动运行，也可能是 DB 回放）。
 */
const TERMINAL_BY_SUMMARY: Record<string, string> = {
  succeeded: 'SUCCESS',
  failed: 'FAILED',
  canceled: 'CANCELED',
};

/** 轮询至 RunConsole 终态；槽位占用直到返回。 */
export async function waitInstallTerminal(
  hostId: string,
  opts: { pollMs?: number; timeoutMs?: number } = {},
): Promise<{ ok: boolean; status: string; message?: string }> {
  const pollMs = opts.pollMs ?? DEFAULT_POLL_MS;
  const timeoutMs = opts.timeoutMs ?? DEFAULT_TIMEOUT_MS;
  const deadline = Date.now() + timeoutMs;

  while (Date.now() < deadline) {
    try {
      const st = await api.agentInstall.status(hostId);
      const cs = st.console_status;
      if (cs === 'SUCCESS') return { ok: true, status: cs };
      if (cs === 'FAILED' || cs === 'CANCELED') {
        return { ok: false, status: cs, message: cs };
      }
      // ADR-0044 D5：记录已丢失（控制面重启或终态保留期到期）按取消处理——
      // 那是生命周期边界，不是脚本失败，别让操作者去目标机找不存在的错误。
      if (st.status === 'lost') {
        return {
          ok: false,
          status: 'CANCELED',
          message: '安装运行记录已丢失（控制面重启或记录过期）',
        };
      }
      // 无活动运行但 DB 里有上一次结果：按 replay 收尾（重启后也能读到终态）。
      const replay = TERMINAL_BY_SUMMARY[st.status];
      if (replay) {
        return { ok: replay === 'SUCCESS', status: replay, message: st.status };
      }
    } catch {
      /* 短暂失败继续轮询 */
    }
    await sleep(pollMs);
  }
  return { ok: false, status: 'TIMEOUT', message: `等待安装超时（${Math.round(timeoutMs / 1000)}s）` };
}

/** 轮询至刷机前置 RunConsole 终态。 */
export async function waitFlashPrereqsTerminal(
  hostId: string,
  opts: { pollMs?: number; timeoutMs?: number } = {},
): Promise<{ ok: boolean; status: string; message?: string }> {
  const pollMs = opts.pollMs ?? DEFAULT_POLL_MS;
  const timeoutMs = opts.timeoutMs ?? DEFAULT_TIMEOUT_MS;
  const deadline = Date.now() + timeoutMs;

  while (Date.now() < deadline) {
    try {
      const st = await api.flashPrereqs.status(hostId);
      const cs = st.console_status;
      if (cs === 'SUCCESS') return { ok: true, status: cs };
      if (cs === 'FAILED' || cs === 'CANCELED') {
        return { ok: false, status: cs, message: cs };
      }
      if (st.status === 'lost') {
        return {
          ok: false,
          status: 'CANCELED',
          message: '刷机前置运行记录已丢失（控制面重启或记录过期）',
        };
      }
      const replay = TERMINAL_BY_SUMMARY[st.status];
      if (replay) {
        return { ok: replay === 'SUCCESS', status: replay, message: st.status };
      }
    } catch {
      /* 短暂失败继续轮询 */
    }
    await sleep(pollMs);
  }
  return {
    ok: false,
    status: 'TIMEOUT',
    message: `等待刷机前置超时（${Math.round(timeoutMs / 1000)}s）`,
  };
}

/** 轮询至统一能力前置 RunConsole 终态（含 on_complete 释放窗口）。 */
export async function waitCapabilitiesTerminal(
  hostId: string,
  opts: { pollMs?: number; timeoutMs?: number; expectedRunId?: string | null } = {},
): Promise<{ ok: boolean; status: string; message?: string }> {
  const pollMs = opts.pollMs ?? DEFAULT_POLL_MS;
  const timeoutMs = opts.timeoutMs ?? DEFAULT_TIMEOUT_MS;
  const deadline = Date.now() + timeoutMs;

  while (Date.now() < deadline) {
    try {
      const st = await api.hostCapabilities.status(hostId);
      const cs = st.console_status;
      const runMatches =
        !opts.expectedRunId || !st.console_run_id || st.console_run_id === opts.expectedRunId;
      if (runMatches) {
        if (cs === 'SUCCESS') return { ok: true, status: cs };
        if (cs === 'FAILED' || cs === 'CANCELED') {
          return { ok: false, status: cs, message: cs };
        }
        if (st.status === 'lost') {
          return {
            ok: false,
            status: 'CANCELED',
            message: '能力收敛运行记录已丢失（控制面重启或记录过期）',
          };
        }
        const replay = TERMINAL_BY_SUMMARY[st.status];
        if (replay) {
          return { ok: replay === 'SUCCESS', status: replay, message: st.status };
        }
      }
    } catch {
      /* 短暂失败继续轮询 */
    }
    await sleep(pollMs);
  }
  return {
    ok: false,
    status: 'TIMEOUT',
    message: `等待能力前置超时（${Math.round(timeoutMs / 1000)}s）`,
  };
}

async function fetchCapabilityMatrixSafe(hostId: string): Promise<HostCapabilitiesMatrix | null> {
  if (typeof api.hostCapabilities?.get !== 'function') return null;
  try {
    return await api.hostCapabilities.get(hostId);
  } catch {
    return null;
  }
}

async function mapPool<T, R>(
  items: T[],
  concurrency: number,
  worker: (item: T, index: number) => Promise<R>,
): Promise<R[]> {
  const results: R[] = new Array(items.length);
  let next = 0;
  const runners = Array.from({ length: Math.min(concurrency, items.length) }, async () => {
    while (true) {
      const i = next++;
      if (i >= items.length) return;
      results[i] = await worker(items[i], i);
    }
  });
  await Promise.all(runners);
  return results;
}

export function useHostOperations(opts?: {
  concurrency?: number;
  pollMs?: number;
  onTerminal?: (ev: HostOpTerminalEvent) => void;
}) {
  const concurrency = opts?.concurrency ?? DEFAULT_CONCURRENCY;
  const pollMs = opts?.pollMs ?? DEFAULT_POLL_MS;
  const onTerminalRef = useRef(opts?.onTerminal);
  useLayoutEffect(() => {
    onTerminalRef.current = opts?.onTerminal;
  }, [opts?.onTerminal]);

  const [ops, setOps] = useState<HostOpItem[]>([]);
  const [panelOpen, setPanelOpen] = useState(false);
  const runningRef = useRef(false);
  const terminalNotifiedRef = useRef<Set<string>>(new Set());

  const updateOp = useCallback((hostId: string, patch: Partial<HostOpItem>) => {
    setOps((prev) =>
      prev.map((op) => (op.hostId === hostId ? { ...op, ...patch } : op)),
    );
  }, []);

  const emitTerminal = useCallback(
    (
      item: HostOpItem,
      ok: boolean,
      status: string,
      error?: string,
      batchSize?: number,
    ) => {
      const key = `${item.hostId}:${status}`;
      if (terminalNotifiedRef.current.has(key)) return;
      terminalNotifiedRef.current.add(key);
      onTerminalRef.current?.({
        hostId: item.hostId,
        label: item.label,
        kind: item.kind,
        ok,
        status,
        error,
        batchSize,
      });
    },
    [],
  );

  const opsRef = useRef(ops);
  useLayoutEffect(() => {
    opsRef.current = ops;
  }, [ops]);

  const markTerminal = useCallback(
    (
      hostId: string,
      status: 'success' | 'failed' | 'canceled' | 'skipped',
      error?: string,
    ) => {
      const prev = opsRef.current.find((o) => o.hostId === hostId);
      if (
        prev &&
        (prev.status === 'success' ||
          prev.status === 'failed' ||
          prev.status === 'partial_failed' ||
          prev.status === 'pending_verify')
      ) {
        return;
      }
      if (prev && prev.status === 'canceled') {
        // #2255：取消是终态，但允许另一通道补上说明（如「运行记录已丢失」），不改状态
        if (error && !prev.error) updateOp(hostId, { error });
        return;
      }
      // 热更新与统一能力收敛由 status 轮询结合矩阵决定终态，不因 LiveConsole 事件提前覆写终态
      if (
        prev &&
        (prev.kind === 'hot_update' || prev.kind === 'capabilities_converge') &&
        prev.consoleRunId
      ) {
        return;
      }
      updateOp(hostId, { status, error });
      const item = prev ?? {
        hostId,
        label: hostId,
        kind: 'install' as const,
        status,
      };
      emitTerminal(
        { ...item, status },
        status === 'success',
        status === 'success' ? 'SUCCESS' : status === 'canceled' ? 'CANCELED' : 'FAILED',
        error,
      );
    },
    [emitTerminal, updateOp],
  );

  const startInstallBatch = useCallback(
    async (targets: HostOpTarget[]) => {
      if (!targets.length || runningRef.current) return;
      runningRef.current = true;
      terminalNotifiedRef.current = new Set();

      const initial: HostOpItem[] = targets.map((t) => ({
        hostId: String(t.hostId),
        label: t.label,
        kind: t.agentInstalled ? 'reinstall' : 'install',
        status: 'pending',
        consoleRunId: null,
      }));
      setOps(initial);
      setPanelOpen(true);

      try {
        await mapPool(initial, concurrency, async (item) => {
          updateOp(item.hostId, { status: 'running' });
          let consoleRunId: string | null;
          try {
            const res = await api.agentInstall.trigger(item.hostId);
            consoleRunId = res.console_run_id;
            updateOp(item.hostId, {
              status: 'running',
              consoleRunId,
            });
          } catch (err) {
            const cid = extract409ConsoleId(err);
            if (cid) {
              consoleRunId = cid;
              updateOp(item.hostId, {
                status: 'running',
                consoleRunId: cid,
              });
            } else {
              const message = extractErrorMessage(err);
              updateOp(item.hostId, { status: 'failed', error: message });
              emitTerminal(item, false, 'FAILED', message);
              return;
            }
          }

          // 占用并发槽直至该主机安装终态（真正限制同时跑的 ansible 数）
          const terminal = await waitInstallTerminal(item.hostId, { pollMs });
          if (terminal.ok) {
            updateOp(item.hostId, {
              status: 'success',
              consoleRunId: consoleRunId,
            });
            emitTerminal(item, true, terminal.status);
          } else if (terminal.status === 'CANCELED') {
            // #2255 现场验证：控制台已按「取消 ≠ 失败」报 CANCELED（S5 同口径），
            // UI 不能又落回「失败」——那会让显式取消的操作者以为脚本坏了。
            // 仅「运行记录丢失」这类非操作者取消的说明仍带在 error 上。
            const note =
              terminal.message && terminal.message !== 'CANCELED'
                ? terminal.message
                : undefined;
            updateOp(item.hostId, {
              status: 'canceled',
              consoleRunId: consoleRunId,
              error: note,
            });
            emitTerminal(item, false, 'CANCELED', note);
          } else {
            updateOp(item.hostId, {
              status: 'failed',
              consoleRunId: consoleRunId,
              error: terminal.message ?? terminal.status,
            });
            emitTerminal(item, false, terminal.status, terminal.message);
          }
        });
      } finally {
        runningRef.current = false;
      }
    },
    [concurrency, emitTerminal, pollMs, updateOp],
  );

  const startHotUpdateBatch = useCallback(
    async (
      targets: HostOpTarget[],
      opts?: {
        skipped?: HotUpdateSkippedSeed[];
        onProgress?: (completed: number, total: number) => void;
        rateLimitMaxRetries?: number;
        rateLimitWaitFn?: (waitMs: number) => Promise<void>;
      },
    ): Promise<HotUpdateBatchResult | null> => {
      if (runningRef.current) return null;
      if (!targets.length && !opts?.skipped?.length) {
        return { succeeded: [], partialFailed: [], pendingVerify: [], failed: [], skipped: [] };
      }
      runningRef.current = true;
      terminalNotifiedRef.current = new Set();

      const skippedSeed: HostOpItem[] = (opts?.skipped ?? []).map((s) => ({
        hostId: String(s.hostId),
        label: s.label,
        kind: 'hot_update',
        status: 'skipped',
        error: s.error,
      }));
      const initial: HostOpItem[] = [
        ...skippedSeed,
        ...targets.map((t) => ({
          hostId: String(t.hostId),
          label: t.label,
          kind: 'hot_update' as const,
          status: 'pending' as const,
        })),
      ];
      setOps(initial);
      setPanelOpen(true);

      const succeeded: HotUpdateBatchResult['succeeded'] = [];
      const partialFailed: HotUpdateBatchResult['partialFailed'] = [];
      const pendingVerify: HotUpdateBatchResult['pendingVerify'] = [];
      const failed: HotUpdateBatchResult['failed'] = [];
      const skipped: HotUpdateBatchResult['skipped'] = skippedSeed.map((s) => ({
        hostId: s.hostId,
        label: s.label,
        error: s.error ?? '',
      }));
      let completed = 0;
      const batchSize = targets.length;
      const maxRateLimitRetries = Math.max(
        0,
        opts?.rateLimitMaxRetries ?? DEFAULT_RATE_LIMIT_MAX_RETRIES,
      );
      const waitRateLimit = opts?.rateLimitWaitFn ?? sleep;
      let rateLimitGate: Promise<void> | null = null;
      let rateLimitUntilMs = 0;
      let rateLimitCursorMs = 0;

      const scheduleRateLimitWait = (waitMs: number): Promise<void> => {
        const clampedMs = Math.max(0, waitMs);
        const now = rateLimitGate ? Math.max(Date.now(), rateLimitCursorMs) : Date.now();
        const desiredUntil = now + clampedMs;
        if (desiredUntil > rateLimitUntilMs) {
          rateLimitUntilMs = desiredUntil;
        }
        if (!rateLimitGate) {
          if (rateLimitUntilMs <= now) {
            return Promise.resolve();
          }
          rateLimitCursorMs = now;
          let gatePromise: Promise<void> | null = null;
          gatePromise = (async () => {
            try {
              while (true) {
                const remaining = rateLimitUntilMs - rateLimitCursorMs;
                if (remaining <= 0) break;
                await waitRateLimit(remaining);
                rateLimitCursorMs = Math.max(Date.now(), rateLimitCursorMs + remaining);
              }
            } finally {
              if (rateLimitGate === gatePromise) {
                rateLimitGate = null;
                rateLimitUntilMs = 0;
                rateLimitCursorMs = 0;
              }
            }
          })();
          rateLimitGate = gatePromise;
        }
        return rateLimitGate;
      };

      const triggerWithRateLimitBackoff = async (
        target: HostOpTarget,
      ): Promise<HotUpdateResult> => {
        for (let attempt = 0; ; attempt += 1) {
          while (rateLimitGate) {
            await rateLimitGate;
          }
          try {
            return await api.hotUpdate.trigger(target.hostId, {
              abortRunningJobs: Boolean(target.abortRunningJobs),
            });
          } catch (err) {
            const retryAfterSec = extractRetryAfterSeconds(err);
            if (retryAfterSec !== null && attempt < maxRateLimitRetries) {
              await scheduleRateLimitWait(retryAfterSec * 1000);
              continue;
            }
            throw err;
          }
        }
      };

      try {
        if (targets.length === 0) {
          return { succeeded, partialFailed, pendingVerify, failed, skipped };
        }

        await mapPool(targets, concurrency, async (target) => {
          const hostId = String(target.hostId);
          const item: HostOpItem = {
            hostId,
            label: target.label,
            kind: 'hot_update',
            status: 'running',
          };
          updateOp(hostId, { status: 'running' });
          try {
            const result = await triggerWithRateLimitBackoff(target);
            const classified = classifyImmediateHotUpdateResult(result);

            if (classified.bucket === 'wait_console' && result.capability_console_run_id) {
              const capRunId = result.capability_console_run_id;
              updateOp(hostId, {
                status: 'running',
                consoleRunId: capRunId,
                capabilityStatus: result.capability_status,
                capabilityOutcomes: result.capability_outcomes,
              });

              const terminal = await waitCapabilitiesTerminal(hostId, {
                pollMs,
                expectedRunId: capRunId,
              });
              const matrix = await fetchCapabilityMatrixSafe(hostId);
              const derived = deriveOutcomesFromMatrix(
                matrix,
                result.capability_outcomes,
                terminal.status,
              );
              const capStatus =
                terminal.status === 'TIMEOUT' ? 'partial_failed' : derived.capabilityStatus;
              const outcomes = derived.outcomes;
              const finalResult: HotUpdateResult = {
                ...result,
                capability_status: capStatus as HotUpdateResult['capability_status'],
                capability_outcomes: outcomes,
                converged: capStatus === 'converged' || capStatus === 'disabled_by_policy',
              };

              if (terminal.status === 'CANCELED') {
                const note =
                  terminal.message && terminal.message !== 'CANCELED'
                    ? terminal.message
                    : '能力前置收敛已取消';
                updateOp(hostId, {
                  status: 'canceled',
                  consoleRunId: capRunId,
                  error: note,
                  capabilityStatus: capStatus,
                  capabilityOutcomes: outcomes,
                });
                partialFailed.push({
                  hostId,
                  label: target.label,
                  error: note,
                  capabilityStatus: capStatus,
                  capabilityOutcomes: outcomes,
                  result: finalResult,
                });
                emitTerminal({ ...item, status: 'canceled' }, false, 'CANCELED', note, batchSize);
              } else if (
                !terminal.ok ||
                capStatus === 'partial_failed' ||
                capStatus === 'blocked'
              ) {
                const errText =
                  terminal.status === 'TIMEOUT'
                    ? terminal.message ?? '能力前置等待超时'
                    : formatHotUpdateCapabilityAlert(capStatus, outcomes, result.message);
                updateOp(hostId, {
                  status: 'partial_failed',
                  consoleRunId: capRunId,
                  error: errText,
                  capabilityStatus: capStatus,
                  capabilityOutcomes: outcomes,
                });
                partialFailed.push({
                  hostId,
                  label: target.label,
                  error: errText,
                  capabilityStatus: capStatus,
                  capabilityOutcomes: outcomes,
                  result: finalResult,
                });
                emitTerminal(
                  { ...item, status: 'partial_failed' },
                  false,
                  'PARTIAL_FAILED',
                  errText,
                  batchSize,
                );
              } else if (capStatus === 'pending_verify') {
                const pvText = formatHotUpdateCapabilityAlert(capStatus, outcomes, result.message);
                updateOp(hostId, {
                  status: 'pending_verify',
                  consoleRunId: capRunId,
                  error: pvText,
                  capabilityStatus: capStatus,
                  capabilityOutcomes: outcomes,
                });
                pendingVerify.push({
                  hostId,
                  label: target.label,
                  error: pvText,
                  capabilityStatus: capStatus,
                  capabilityOutcomes: outcomes,
                  result: finalResult,
                });
                emitTerminal(
                  { ...item, status: 'pending_verify' },
                  true,
                  'PENDING_VERIFY',
                  pvText,
                  batchSize,
                );
              } else {
                updateOp(hostId, {
                  status: 'success',
                  consoleRunId: capRunId,
                  capabilityStatus: capStatus,
                  capabilityOutcomes: outcomes,
                });
                succeeded.push({ hostId, label: target.label, result: finalResult });
                emitTerminal({ ...item, status: 'success' }, true, 'SUCCESS', undefined, batchSize);
              }
            } else if (classified.bucket === 'partial_failed') {
              const errText = classified.detailMessage || '代码已对齐，主机能力未就绪';
              updateOp(hostId, {
                status: 'partial_failed',
                error: errText,
                capabilityStatus: classified.capabilityStatus,
                capabilityOutcomes: classified.outcomes,
              });
              partialFailed.push({
                hostId,
                label: target.label,
                error: errText,
                capabilityStatus: classified.capabilityStatus,
                capabilityOutcomes: classified.outcomes,
                result,
              });
              emitTerminal(
                { ...item, status: 'partial_failed' },
                false,
                'PARTIAL_FAILED',
                errText,
                batchSize,
              );
            } else if (classified.bucket === 'pending_verify') {
              const pvText = classified.detailMessage || '代码已对齐，主机能力待心跳核验';
              updateOp(hostId, {
                status: 'pending_verify',
                error: pvText,
                capabilityStatus: classified.capabilityStatus,
                capabilityOutcomes: classified.outcomes,
              });
              pendingVerify.push({
                hostId,
                label: target.label,
                error: pvText,
                capabilityStatus: classified.capabilityStatus,
                capabilityOutcomes: classified.outcomes,
                result,
              });
              emitTerminal(
                { ...item, status: 'pending_verify' },
                true,
                'PENDING_VERIFY',
                pvText,
                batchSize,
              );
            } else {
              updateOp(hostId, {
                status: 'success',
                capabilityStatus: classified.capabilityStatus,
                capabilityOutcomes: classified.outcomes,
              });
              succeeded.push({ hostId, label: target.label, result });
              emitTerminal({ ...item, status: 'success' }, true, 'SUCCESS', undefined, batchSize);
            }
          } catch (err) {
            const conflict = extractHotUpdateConflict(err);
            if (conflict) {
              updateOp(hostId, { status: 'skipped', error: conflict.message });
              skipped.push({
                hostId,
                label: target.label,
                error: conflict.message,
                httpStatus: 409,
                retryAfterSeconds: conflict.retryAfterSeconds,
                activeJobCount: conflict.activeJobCount,
              });
              emitTerminal(
                { ...item, status: 'skipped' },
                false,
                'SKIPPED',
                conflict.message,
                batchSize,
              );
            } else {
              const message = extractErrorMessage(err);
              updateOp(hostId, { status: 'failed', error: message });
              failed.push({
                hostId,
                label: target.label,
                error: message,
                httpStatus: extractHttpStatus(err),
              });
              emitTerminal({ ...item, status: 'failed' }, false, 'FAILED', message, batchSize);
            }
          } finally {
            completed += 1;
            opts?.onProgress?.(completed, targets.length);
          }
        });
      } finally {
        runningRef.current = false;
      }

      return { succeeded, partialFailed, pendingVerify, failed, skipped };
    },
    [concurrency, emitTerminal, pollMs, updateOp],
  );

  const startCapabilityConvergeBatch = useCallback(
    async (targets: HostOpTarget[], capabilities: string[]) => {
      if (!targets.length || runningRef.current) return;
      runningRef.current = true;
      terminalNotifiedRef.current = new Set();

      const initial: HostOpItem[] = targets.map((t) => ({
        hostId: String(t.hostId),
        label: t.label,
        kind: 'capabilities_converge',
        status: 'pending',
        consoleRunId: null,
      }));
      setOps(initial);
      setPanelOpen(true);

      try {
        await mapPool(initial, concurrency, async (item) => {
          updateOp(item.hostId, { status: 'running' });
          let consoleRunId: string | null;
          let initialOutcomes: Record<string, HostCapabilityOutcome> | undefined;

          try {
            const res = await api.hostCapabilities.converge(item.hostId, { capabilities });
            initialOutcomes = res.capability_outcomes;
            if (!res.console_run_id) {
              if (res.capability_status === 'pending_verify') {
                const msg = formatHotUpdateCapabilityAlert(res.capability_status, initialOutcomes);
                updateOp(item.hostId, {
                  status: 'pending_verify',
                  error: msg,
                  capabilityStatus: res.capability_status,
                  capabilityOutcomes: initialOutcomes,
                });
                emitTerminal(item, true, 'PENDING_VERIFY', msg);
                return;
              }
              if (res.converged || res.capability_status === 'converged' || res.capability_status === 'disabled_by_policy') {
                updateOp(item.hostId, {
                  status: 'success',
                  capabilityStatus: res.capability_status,
                  capabilityOutcomes: initialOutcomes,
                });
                emitTerminal(item, true, 'SUCCESS');
                return;
              }
              const msg = formatHotUpdateCapabilityAlert(
                res.capability_status,
                initialOutcomes,
                res.message,
              );
              updateOp(item.hostId, {
                status: 'partial_failed',
                error: msg,
                capabilityStatus: res.capability_status,
                capabilityOutcomes: initialOutcomes,
              });
              emitTerminal(item, false, 'PARTIAL_FAILED', msg);
              return;
            }
            consoleRunId = res.console_run_id;
            updateOp(item.hostId, {
              status: 'running',
              consoleRunId,
              capabilityStatus: res.capability_status,
              capabilityOutcomes: initialOutcomes,
            });
          } catch (err) {
            const cid = extract409ConsoleId(err);
            if (cid) {
              consoleRunId = cid;
              updateOp(item.hostId, { status: 'running', consoleRunId: cid });
            } else {
              const message = extractErrorMessage(err);
              updateOp(item.hostId, { status: 'failed', error: message });
              emitTerminal(item, false, 'FAILED', message);
              return;
            }
          }

          const terminal = await waitCapabilitiesTerminal(item.hostId, {
            pollMs,
            expectedRunId: consoleRunId,
          });
          const matrix = await fetchCapabilityMatrixSafe(item.hostId);
          const derived = deriveOutcomesFromMatrix(matrix, initialOutcomes, terminal.status);

          if (terminal.status === 'CANCELED') {
            const note =
              terminal.message && terminal.message !== 'CANCELED'
                ? terminal.message
                : undefined;
            updateOp(item.hostId, {
              status: 'canceled',
              consoleRunId,
              error: note,
              capabilityStatus: derived.capabilityStatus,
              capabilityOutcomes: derived.outcomes,
            });
            emitTerminal(item, false, 'CANCELED', note);
          } else if (!terminal.ok || derived.capabilityStatus === 'partial_failed' || derived.capabilityStatus === 'blocked') {
            const msg =
              terminal.status === 'TIMEOUT'
                ? terminal.message ?? '能力收敛超时'
                : formatHotUpdateCapabilityAlert(derived.capabilityStatus, derived.outcomes) ||
                  terminal.message ||
                  terminal.status;
            updateOp(item.hostId, {
              status: 'failed',
              consoleRunId,
              error: msg,
              capabilityStatus: derived.capabilityStatus,
              capabilityOutcomes: derived.outcomes,
            });
            emitTerminal(item, false, terminal.status, msg);
          } else if (derived.capabilityStatus === 'pending_verify') {
            const msg = formatHotUpdateCapabilityAlert('pending_verify', derived.outcomes);
            updateOp(item.hostId, {
              status: 'pending_verify',
              consoleRunId,
              error: msg,
              capabilityStatus: 'pending_verify',
              capabilityOutcomes: derived.outcomes,
            });
            emitTerminal(item, true, 'PENDING_VERIFY', msg);
          } else {
            updateOp(item.hostId, {
              status: 'success',
              consoleRunId,
              capabilityStatus: derived.capabilityStatus,
              capabilityOutcomes: derived.outcomes,
            });
            emitTerminal(item, true, 'SUCCESS');
          }
        });
      } finally {
        runningRef.current = false;
      }
    },
    [concurrency, emitTerminal, pollMs, updateOp],
  );

  const closePanel = useCallback(() => {
    setPanelOpen(false);
  }, []);

  const clearOps = useCallback(() => {
    setOps([]);
    setPanelOpen(false);
    terminalNotifiedRef.current = new Set();
  }, []);

  const isHostBusy = useCallback(
    (hostId: string | number) => {
      const id = String(hostId);
      return ops.some(
        (op) => op.hostId === id && (op.status === 'pending' || op.status === 'running'),
      );
    },
    [ops],
  );

  const isHostOpBusy = useCallback(
    (hostId: string | number, kind: HostOpKind | HostOpKind[]) => {
      const id = String(hostId);
      const kinds = Array.isArray(kind) ? kind : [kind];
      return ops.some(
        (op) =>
          op.hostId === id &&
          kinds.includes(op.kind) &&
          (op.status === 'pending' || op.status === 'running'),
      );
    },
    [ops],
  );

  /**
   * 取消主机上正在跑的安装（#2255）：返回 null 表示已受理，否则返回可展示的原因。
   * 终态仍由 console 落库（`install_agent` 审计 status=CANCELED），本函数不推断结果。
   */
  const cancelInstall = useCallback(async (hostId: string): Promise<string | null> => {
    try {
      const res = await api.agentInstall.cancel(hostId);
      if (res.canceled) return null;
      // #2255 残余：未受理的两种成因（已终态 / owner 不可达）给中文口径——
      // 后端 message 是英文，直接落进行内红字会被读成"操作失败"。
      const message = '取消未生效：该运行可能已结束，终态会自动刷新';
      setOps((prev) =>
        prev.map((op) => (op.hostId === hostId ? { ...op, error: message } : op)),
      );
      return message;
    } catch (error) {
      // 409 = 当前没有在跑的安装（按钮只出现在 running 行，这是竞态：点下去时刚好结束）
      const message =
        extractHttpStatus(error) === 409
          ? '该主机当前没有在跑的安装（可能刚结束，终态会自动刷新）'
          : `取消请求失败：${extractErrorMessage(error)}`;
      setOps((prev) =>
        prev.map((op) => (op.hostId === hostId ? { ...op, error: message } : op)),
      );
      return message;
    }
  }, []);

  const startFlashPrereqsBatch = useCallback(
    async (targets: HostOpTarget[]) => {
      if (!targets.length || runningRef.current) return;
      runningRef.current = true;
      terminalNotifiedRef.current = new Set();

      const initial: HostOpItem[] = targets.map((t) => ({
        hostId: String(t.hostId),
        label: t.label,
        kind: 'flash_prereqs',
        status: 'pending',
        consoleRunId: null,
      }));
      setOps(initial);
      setPanelOpen(true);

      try {
        await mapPool(initial, concurrency, async (item) => {
          updateOp(item.hostId, { status: 'running' });
          let consoleRunId: string | null;
          try {
            const res = await api.flashPrereqs.ensure(item.hostId);
            consoleRunId = res.console_run_id;
            updateOp(item.hostId, { status: 'running', consoleRunId });
          } catch (err) {
            const cid = extract409ConsoleId(err);
            if (cid) {
              consoleRunId = cid;
              updateOp(item.hostId, { status: 'running', consoleRunId: cid });
            } else {
              const message = extractErrorMessage(err);
              updateOp(item.hostId, { status: 'failed', error: message });
              emitTerminal(item, false, 'FAILED', message);
              return;
            }
          }

          const terminal = await waitFlashPrereqsTerminal(item.hostId, { pollMs });
          if (terminal.ok) {
            updateOp(item.hostId, { status: 'success', consoleRunId });
            emitTerminal(item, true, terminal.status);
          } else if (terminal.status === 'CANCELED') {
            // #3193：与 install 批次（#2255）同口径——显式取消或运行记录丢失是独立终态，不得落成 failed。
            const note =
              terminal.message && terminal.message !== 'CANCELED'
                ? terminal.message
                : undefined;
            updateOp(item.hostId, {
              status: 'canceled',
              consoleRunId,
              error: note,
            });
            emitTerminal(item, false, 'CANCELED', note);
          } else {
            updateOp(item.hostId, {
              status: 'failed',
              consoleRunId,
              error: terminal.message ?? terminal.status,
            });
            emitTerminal(item, false, terminal.status, terminal.message);
          }
        });
      } finally {
        runningRef.current = false;
      }
    },
    [concurrency, emitTerminal, pollMs, updateOp],
  );

  return {
    ops,
    panelOpen,
    setPanelOpen,
    startInstallBatch,
    startHotUpdateBatch,
    startCapabilityConvergeBatch,
    startFlashPrereqsBatch,
    markTerminal,
    closePanel,
    clearOps,
    isHostBusy,
    isHostOpBusy,
    cancelInstall,
  };
}
