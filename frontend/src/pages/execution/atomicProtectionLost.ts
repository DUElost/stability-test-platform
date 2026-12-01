import { ApiError } from '@/utils/api';

/**
 * B12-U9：后端派发硬闸拒绝（atomic_protection_lost）时如实展示机读原因码与
 * 违规步骤/主机，不得折叠成泛化「预览失败」。
 */
export function formatAtomicProtectionLost(err: ApiError): string | null {
  if (err.code !== 'atomic_protection_lost') return null;
  const violations = Array.isArray(err.details?.violations)
    ? (err.details.violations as Array<Record<string, unknown>>)
    : [];
  const lines = violations
    .map((v) => {
      const step = typeof v.step_key === 'string' && v.step_key ? v.step_key : v.script_name;
      const host = typeof v.host_id === 'string' ? v.host_id : '';
      return host ? `${String(step)} @ ${host}` : String(step ?? '');
    })
    .filter(Boolean);
  const suffix = lines.length > 0 ? `：${lines.join('；')}` : '';
  return `原子保护已丢失 (atomic_protection_lost)：刷机步骤缺少 atomic_group，已拒绝无保护派发${suffix}。请在 Plan 编辑器中为刷机步骤配置原子组后重新预览。`;
}
