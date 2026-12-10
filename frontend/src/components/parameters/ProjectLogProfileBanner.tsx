import { ALERT_BOX, TEXT } from '@/design-system/tokens';
import { cn } from '@/lib/utils';
import type { ProjectLogProfileProjection, ProjectLogProfileStatus } from '@/utils/api/types';

const STATUS_BADGE_LABEL: Record<ProjectLogProfileStatus, string> = {
  applied: '项目预设已应用',
  not_applicable: '无 log_prepare 步骤',
  skipped_unbound_plan: '未绑定项目 · 回退默认',
  skipped_project_inactive: '项目未激活 · 回退默认',
  skipped_empty_profile: '项目预设为空 · 回退默认',
  skipped_device_mismatch: '设备项目不一致 · 安全回退',
  pending_devices: '待定目标设备预估',
};

export interface ProjectLogProfileBannerProps {
  profile: ProjectLogProfileProjection | null | undefined;
  compact?: boolean;
}

function formatEffectiveProfileValue(value: unknown): string {
  if (Array.isArray(value)) return value.join(',');
  if (typeof value === 'boolean') return value ? 'true' : 'false';
  if (value == null) return 'null';
  return String(value);
}

export function ProjectLogProfileBanner({ profile, compact = false }: ProjectLogProfileBannerProps) {
  if (!profile || profile.status === 'not_applicable') return null;

  const isMismatch = profile.status === 'skipped_device_mismatch';
  const isInactive = profile.status === 'skipped_project_inactive';
  const isApplied = profile.status === 'applied';
  const isDeviceDerived = profile.resolution_source === 'device_derived';
  const projectLabel = profile.project_key
    ? `${profile.project_key}${profile.log_profile_version != null ? `@v${profile.log_profile_version}` : ''}`
    : null;
  const effectiveKeys = Object.keys(profile.effective_profile ?? {});
  const mismatch = profile.mismatch_summary;
  const excludedIds = profile.excluded_serial_conflict_device_ids ?? [];
  const evaluatedIds = profile.evaluated_device_ids ?? [];

  const boxClass = isMismatch || isInactive
    ? ALERT_BOX.warning
    : isApplied
      ? 'border border-info/40 bg-info/10 text-foreground'
      : 'border bg-muted/30 text-foreground';

  return (
    <div
      data-testid={isMismatch ? 'project-log-profile-mismatch' : 'project-log-profile-banner'}
      data-status={profile.status}
      data-resolution-source={profile.resolution_source ?? ''}
      className={cn(
        'min-w-0 break-words rounded-lg px-3 text-xs',
        compact ? 'py-1.5' : 'py-2',
        boxClass,
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-2 font-medium">
        <span className="flex flex-wrap items-center gap-1.5">
          <span>{STATUS_BADGE_LABEL[profile.status] ?? profile.status}</span>
          {isApplied && profile.resolution_source ? (
            <span
              className="rounded border border-info/30 bg-info/15 px-1.5 py-0.5 text-[10px] font-normal"
              data-testid="project-log-profile-source"
            >
              {isDeviceDerived ? '来源：设备推导' : '来源：方案绑定'}
            </span>
          ) : null}
        </span>
        {projectLabel ? (
          <span className="break-all font-mono text-[11px]" data-testid="project-log-profile-authority">
            {projectLabel}
          </span>
        ) : null}
      </div>

      {isApplied ? (
        <div className="mt-1 space-y-1">
          <p className={cn('text-[11px]', TEXT.subtitle)}>
            {isDeviceDerived ? '通用方案按设备归属自动推导 · ' : ''}
            生效键：{effectiveKeys.length > 0 ? effectiveKeys.join(', ') : '无'}
            {evaluatedIds.length > 0 ? ` · 校验设备 ${evaluatedIds.length} 台` : ''}
          </p>
          {!compact && effectiveKeys.length > 0 ? (
            <div
              className="flex flex-wrap items-center gap-1.5"
              data-testid="project-log-profile-effective-kv"
            >
              {effectiveKeys.map((key) => (
                <span
                  key={key}
                  className="rounded border border-info/30 bg-background/70 px-1.5 py-0.5 font-mono text-[10px] text-foreground"
                >
                  {key}={formatEffectiveProfileValue(profile.effective_profile[key])}
                </span>
              ))}
            </div>
          ) : null}
        </div>
      ) : null}

      {profile.status === 'pending_devices' ? (
        <p className={cn('mt-1 text-[11px]', TEXT.subtitle)}>
          仅在全部有效目标设备均归属 {profile.project_key ?? '绑定项目'} 时生效；混跑或含未映射设备时回退脚本默认与步骤覆写。
        </p>
      ) : null}

      {isMismatch ? (
        <div className="mt-1 space-y-0.5 text-[11px]">
          {profile.project_key ? (
            <p>
              已安全回退为脚本默认与步骤覆写，不应用 {profile.project_key} 日志预设：
              {mismatch ? (
                <>
                  {mismatch.unmapped_count > 0
                    ? ` 未映射设备 ${mismatch.unmapped_count} 台${mismatch.other_project_keys.length === 0 ? '（无可用项目预设）' : ''}`
                    : ''}
                  {mismatch.other_project_device_count > 0
                    ? ` 归属其他项目设备 ${mismatch.other_project_device_count} 台（${mismatch.other_project_keys.join(', ') || '未知'}）`
                    : ''}
                </>
              ) : ' 存在未映射或跨项目设备'}
            </p>
          ) : (
            <p>
              通用方案目标设备未唯一归属同一项目，已安全回退为脚本默认与步骤覆写：
              {mismatch ? (
                <>
                  {mismatch.unmapped_count > 0
                    ? ` 未映射设备 ${mismatch.unmapped_count} 台${mismatch.other_project_keys.length === 0 ? '（无可用项目预设）' : ''}`
                    : ''}
                  {mismatch.other_project_keys.length > 1
                    ? ` 涉及多个项目（${mismatch.other_project_keys.join(', ')}，共 ${mismatch.other_project_device_count} 台）`
                    : mismatch.other_project_keys.length === 1
                      ? ` 已映射项目 ${mismatch.other_project_keys[0]}（${mismatch.other_project_device_count} 台）`
                      : ''}
                </>
              ) : ' 存在未映射或跨项目设备'}
            </p>
          )}
        </div>
      ) : null}

      {profile.status === 'skipped_unbound_plan' ? (
        <p className={cn('mt-1 text-[11px]', TEXT.subtitle)}>
          通用方案未绑定项目（静态预估沿用脚本默认与步骤覆写；发起执行时若全部有效目标设备归属同一活跃项目将自动推导应用）。
        </p>
      ) : null}

      {isInactive ? (
        <p className="mt-1 text-[11px]">
          {isDeviceDerived
            ? `按设备推导的项目（${profile.project_key ?? '未知'}）非 ACTIVE USER 状态，项目日志预设未生效，已回退为脚本默认与步骤覆写。`
            : '绑定项目非 ACTIVE USER 状态，项目日志预设未生效，已回退为脚本默认与步骤覆写。'}
        </p>
      ) : null}

      {profile.status === 'skipped_empty_profile' ? (
        <p className={cn('mt-1 text-[11px]', TEXT.subtitle)}>
          {isDeviceDerived
            ? `按设备推导的项目 ${profile.project_key ?? ''} 尚未配置非空日志预设键，沿用脚本默认与步骤覆写。`
            : `${profile.project_key ?? '绑定项目'} 尚未配置非空日志预设键，沿用脚本默认与步骤覆写。`}
        </p>
      ) : null}

      {excludedIds.length > 0 ? (
        <p
          className={cn('mt-1 text-[11px]', TEXT.subtitle)}
          data-testid="project-log-profile-excluded"
        >
          已剔除 #2649 序列号冲突设备 {excludedIds.length} 台（device_id: {excludedIds.join(', ')}），仅按其余 {evaluatedIds.length} 台有效设备判定项目一致性。
        </p>
      ) : null}
    </div>
  );
}
