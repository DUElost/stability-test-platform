import type { ProjectLogProfile } from '@/utils/api/types';

export const MOBILELOG_SIZE_MIN = 256;
export const MOBILELOG_SIZE_MAX = 20480;
export const YLOG_SIZE_MIN = 64;
export const YLOG_SIZE_MAX = 10240;

export const MTK_SUBLOG_CMD_RE = /^[A-Za-z0-9_.-]{1,64}$/;
export const AEE_MODE_RE = /^[0-9]{1,2}$/;

export const UNISOC_MANDATORY_STREAMS = ['android', 'kernel'] as const;
export const UNISOC_EXTRA_STREAMS = ['uboot', 'lastlog'] as const;
export type UnisocYlogStream = 'android' | 'kernel' | 'uboot' | 'lastlog';

export interface LogProfileFieldSpec {
  key: keyof ProjectLogProfile;
  label: string;
  description: string;
}

export const LOG_PROFILE_FIELD_SPECS: ReadonlyArray<LogProfileFieldSpec> = [
  {
    key: 'mobilelog_size_mb',
    label: 'MTK mobilelog 容量上限 (MB)',
    description: `${MOBILELOG_SIZE_MIN}–${MOBILELOG_SIZE_MAX} 整数；留空沿用脚本默认 (4096)`,
  },
  {
    key: 'mtk_auto_start',
    label: 'MTK mobilelog 开机自启',
    description: 'MTK mobilelog 服务自启开关',
  },
  {
    key: 'mtk_sublog_cmd',
    label: 'MTK 子日志指令',
    description: '例如 set_sublog_4_5_0；匹配 ^[A-Za-z0-9_.-]{1,64}$',
  },
  {
    key: 'aee_mode',
    label: 'MTK AEE 模式',
    description: '1–2 位数字（如 3）；留空保留设备当前值',
  },
  {
    key: 'ylog_size_mb',
    label: '展锐 ylog 容量上限 (MB)',
    description: `${YLOG_SIZE_MIN}–${YLOG_SIZE_MAX} 整数；留空沿用脚本默认 (4096)`,
  },
  {
    key: 'ylog_rotate',
    label: '展锐 ylog 循环覆盖',
    description: 'ylogctl rotatelog 开关',
  },
  {
    key: 'ylog_required_streams',
    label: '展锐 ylog 必开子流',
    description: '必须包含 android 与 kernel；可选追加 uboot、lastlog',
  },
];

/** 归一化为稀疏非 null 对象；全空则返回 null（对齐后端 normalize_log_profile）。 */
export function normalizeLogProfile(
  raw: ProjectLogProfile | null | undefined,
): ProjectLogProfile | null {
  if (!raw || typeof raw !== 'object') return null;
  const cleaned: ProjectLogProfile = {};
  if (raw.mobilelog_size_mb != null) cleaned.mobilelog_size_mb = raw.mobilelog_size_mb;
  if (raw.mtk_auto_start != null) cleaned.mtk_auto_start = raw.mtk_auto_start;
  if (raw.mtk_sublog_cmd != null && raw.mtk_sublog_cmd !== '') {
    cleaned.mtk_sublog_cmd = raw.mtk_sublog_cmd;
  }
  if (raw.aee_mode != null && raw.aee_mode !== '') cleaned.aee_mode = raw.aee_mode;
  if (raw.ylog_size_mb != null) cleaned.ylog_size_mb = raw.ylog_size_mb;
  if (raw.ylog_rotate != null) cleaned.ylog_rotate = raw.ylog_rotate;
  if (Array.isArray(raw.ylog_required_streams) && raw.ylog_required_streams.length > 0) {
    cleaned.ylog_required_streams = [...raw.ylog_required_streams];
  }
  return Object.keys(cleaned).length > 0 ? cleaned : null;
}

/** 格式化项目级日志预设单字段值，供项目详情卡片只读渲染。 */
export function formatLogProfileValue(
  key: keyof ProjectLogProfile,
  value: ProjectLogProfile[keyof ProjectLogProfile],
): string {
  if (value === null || value === undefined) return '未设置（沿用默认）';
  if (typeof value === 'boolean') return value ? '开启 (true)' : '关闭 (false)';
  if (Array.isArray(value)) return value.join(', ');
  if (key === 'mobilelog_size_mb' || key === 'ylog_size_mb') return `${value} MB`;
  return String(value);
}
