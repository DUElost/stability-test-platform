import type { HotUpdateResult } from '@/utils/api/hosts';
import type {
  HostCapabilitiesMatrix,
  HostCapabilityOutcome,
} from '@/utils/api/types';

/** 后端 POST /api/v1/hosts/hot-update-precheck 单请求 host_ids 上限（max_length=500）。 */
export const HOT_UPDATE_PRECHECK_CHUNK_SIZE = 500;

export function chunkItems<T>(
  items: readonly T[],
  chunkSize: number = HOT_UPDATE_PRECHECK_CHUNK_SIZE,
): T[][] {
  const size = Math.max(1, Math.floor(chunkSize));
  const chunks: T[][] = [];
  for (let i = 0; i < items.length; i += size) {
    chunks.push(items.slice(i, i + size));
  }
  return chunks;
}

export interface BulkHotUpdateTarget {
  id: string | number;
  label: string;
}

export type BulkHotUpdateSkipReason =
  | 'offline'
  | 'not_installed'
  | 'active_jobs'
  | 'manual_network_session'
  | 'precheck_failed'
  | 'state_changed'
  | 'retired';

export interface BulkHotUpdateSkipped extends BulkHotUpdateTarget {
  reason: BulkHotUpdateSkipReason;
}

export const BULK_HOT_UPDATE_SKIP_LABEL: Record<BulkHotUpdateSkipReason, string> = {
  offline: '主机离线',
  not_installed: '未安装 Agent',
  active_jobs: '存在活跃 Job',
  // #4605 / #4662：后端沿用 manual_network_session 枚举以保 API 兼容，
  // 实际拦截全源未释放供网会话（含 manual / device / job 残留，ADR-0071 v1.1 §4.2）
  manual_network_session: '存在未释放供网会话（含手动/Job 残留）',
  precheck_failed: '预检失败',
  state_changed: '执行期间状态已变化',
  // ADR-0038 D5：退役主机不接受控制面动作（仅 unretire 除外）
  retired: '主机已退役',
};

export const CAPABILITY_DISPLAY_NAMES: Record<string, string> = {
  usb_net: 'USB 反向供网 (usb_net)',
  flash: '刷机前置 (flash)',
};

export const CAPABILITY_ERROR_LABELS: Record<string, string> = {
  MISSING_MANAGEMENT_CREDS: '缺少管理通道凭据/工具',
  MISSING_POLICY: '缺少主机策略配置',
  USBNET_GRANT_KEY_NOT_CONFIGURED: '控制面供网签名公钥未配置',
  DEFERRED_MANUAL_SESSION: '存在手动供网会话',
  PENDING_HEARTBEAT_VERIFY: '等待变更后心跳确认',
  WRAPPER_DOWNGRADE_BLOCKED: '禁止降级提权包装器',
};

export function formatCapabilityOutcomesSummary(
  outcomes?: Record<string, HostCapabilityOutcome> | null,
): string {
  if (!outcomes) return '';
  const parts: string[] = [];
  for (const [capId, item] of Object.entries(outcomes)) {
    if (!item || item.status === 'converged' || item.status === 'disabled_by_policy') {
      continue;
    }
    const label = CAPABILITY_DISPLAY_NAMES[capId] ?? capId;
    const errText = item.error_code
      ? `${CAPABILITY_ERROR_LABELS[item.error_code] ?? item.error_code} (${item.error_code})`
      : item.status;
    const missingText =
      item.missing_items && item.missing_items.length > 0
        ? ` [缺项: ${item.missing_items.join(', ')}]`
        : '';
    parts.push(`${label}: ${errText}${missingText}`);
  }
  return parts.join('；');
}

export function deriveOutcomesFromMatrix(
  matrix: HostCapabilitiesMatrix | null | undefined,
  initialOutcomes?: Record<string, HostCapabilityOutcome> | null,
  consoleStatus?: string | null,
): {
  capabilityStatus: string;
  outcomes: Record<string, HostCapabilityOutcome>;
} {
  const outcomes: Record<string, HostCapabilityOutcome> = {
    ...(initialOutcomes ?? {}),
  };

  if (matrix?.capabilities?.length) {
    for (const item of matrix.capabilities) {
      const prior = outcomes[item.capability_id];
      let status: string;
      let errorCode = prior?.error_code ?? null;
      if (item.target_state === 'unconfigured') {
        status = 'converged';
        errorCode = null;
      } else if (item.target_state === 'enabled') {
        if (item.ready) {
          status = 'converged';
          errorCode = null;
        } else if (item.convergence_stage === 'pending_verify') {
          status = 'pending_verify';
          errorCode = errorCode ?? 'PENDING_HEARTBEAT_VERIFY';
        } else if (item.convergence_stage === 'blocked') {
          status = 'blocked';
          if (!errorCode && item.last_error?.includes('MISSING_MANAGEMENT_CREDS')) {
            errorCode = 'MISSING_MANAGEMENT_CREDS';
          }
        } else if (
          item.convergence_stage === 'failed' ||
          item.convergence_stage === 'conflict' ||
          item.convergence_stage === 'manual_required' ||
          item.convergence_stage === 'missing'
        ) {
          status = 'failed';
        } else {
          status = consoleStatus === 'SUCCESS' ? 'pending_verify' : 'failed';
        }
      } else {
        if (item.ready || item.convergence_stage === 'disabled_by_policy') {
          status = 'disabled_by_policy';
          errorCode = null;
        } else if (item.convergence_stage === 'pending_verify') {
          status = 'pending_verify';
          errorCode = errorCode ?? 'PENDING_HEARTBEAT_VERIFY';
        } else if (item.convergence_stage === 'blocked') {
          status = 'blocked';
        } else {
          status = 'failed';
        }
      }

      outcomes[item.capability_id] = {
        capability_id: item.capability_id,
        target_state: item.target_state,
        status,
        error_code: errorCode,
        missing_items: item.missing_items ?? [],
        message: item.last_error ?? prior?.message ?? null,
      };
    }
  }

  const values = Object.values(outcomes);
  const statuses = values.map((v) => v.status);
  const nonNoop = values.filter((v) => v.target_state !== 'unconfigured');
  const nonNoopStatuses = nonNoop.map((v) => v.status);

  let capabilityStatus = 'converged';
  if (consoleStatus === 'FAILED' || consoleStatus === 'CANCELED') {
    capabilityStatus =
      nonNoopStatuses.length > 0 && nonNoopStatuses.every((s) => s === 'blocked')
        ? 'blocked'
        : 'partial_failed';
  } else if (nonNoopStatuses.length > 0 && nonNoopStatuses.every((s) => s === 'blocked')) {
    capabilityStatus = 'blocked';
  } else if (statuses.some((s) => s === 'blocked' || s === 'failed' || s === 'partial_failed')) {
    capabilityStatus = 'partial_failed';
  } else if (statuses.some((s) => s === 'pending_verify')) {
    capabilityStatus = 'pending_verify';
  } else if (
    nonNoopStatuses.length > 0 &&
    nonNoopStatuses.every((s) => s === 'disabled_by_policy')
  ) {
    capabilityStatus = 'disabled_by_policy';
  } else if (!matrix && consoleStatus === 'SUCCESS') {
    capabilityStatus = 'pending_verify';
  }

  return { capabilityStatus, outcomes };
}

export function formatHotUpdateCapabilityAlert(
  capabilityStatus: string | undefined,
  outcomes?: Record<string, HostCapabilityOutcome> | null,
  fallbackMessage?: string,
): string {
  const detail = formatCapabilityOutcomesSummary(outcomes);
  if (capabilityStatus === 'pending_verify') {
    return detail
      ? `代码已对齐，主机能力待心跳核验：${detail}`
      : '代码已对齐，主机能力待心跳核验（等待 Agent 新心跳确认）';
  }
  if (capabilityStatus === 'blocked' || capabilityStatus === 'partial_failed') {
    return detail
      ? `代码已对齐，主机能力未就绪：${detail}`
      : `代码已对齐，主机能力未就绪${fallbackMessage ? `（${fallbackMessage}）` : ''}`;
  }
  return detail || fallbackMessage || '';
}

export function classifyImmediateHotUpdateResult(result: HotUpdateResult): {
  bucket: 'succeeded' | 'partial_failed' | 'pending_verify' | 'wait_console';
  capabilityStatus: string;
  outcomes: Record<string, HostCapabilityOutcome>;
  detailMessage?: string;
} {
  const outcomes = result.capability_outcomes ?? {};
  if (result.capability_console_run_id) {
    return {
      bucket: 'wait_console',
      capabilityStatus: result.capability_status ?? 'in_progress',
      outcomes,
    };
  }
  const capStatus = result.capability_status;
  if (capStatus === 'partial_failed' || capStatus === 'blocked') {
    return {
      bucket: 'partial_failed',
      capabilityStatus: capStatus,
      outcomes,
      detailMessage: formatHotUpdateCapabilityAlert(capStatus, outcomes, result.message),
    };
  }
  if (capStatus === 'pending_verify') {
    return {
      bucket: 'pending_verify',
      capabilityStatus: capStatus,
      outcomes,
      detailMessage: formatHotUpdateCapabilityAlert(capStatus, outcomes, result.message),
    };
  }
  return {
    bucket: 'succeeded',
    capabilityStatus: capStatus ?? 'converged',
    outcomes,
  };
}
