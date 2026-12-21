import { useState } from 'react';
import { useParams, useNavigate, useSearchParams } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { api, type RunRiskSummary } from '@/utils/api';
import { jobReportKeys, planRunKeys } from '@/utils/api/queryKeys';
import {
  getSpecialtyViewConfig,
  resolvePlanRunSpecialtyKey,
} from '@/components/plan-run/specialty-views';
import { StatusBadge } from '@/components/ui/status-badge';
import { Button } from '@/components/ui/button';
import { PageContainer, PageHeader } from '@/components/layout';
import { ENTITY_LABELS } from '@/constants/entityLabels';
import { ErrorState } from '@/components/ui/error-state';
import { PageSkeleton } from '@/components/ui/loading-skeleton';
import {
  ArrowLeft,
  Download,
  FileText,
  AlertTriangle,
  CheckCircle2,
  Info,
} from 'lucide-react';
import { format } from 'date-fns';
import { ENTITY_STATUS_COLORS } from '@/design-system/colors';
import { ALERT_BANNER, LAYOUT, PANEL, RISK_RATING_TEXT } from '@/design-system/tokens';
import { cn } from '@/lib/utils';

const severityIcons: Record<string, React.ReactNode> = {
  HIGH: <AlertTriangle className={cn('w-4 h-4', ENTITY_STATUS_COLORS.alert.high)} />,
  MEDIUM: <Info className={cn('w-4 h-4', ENTITY_STATUS_COLORS.alert.medium)} />,
  LOW: <CheckCircle2 className={cn('w-4 h-4', ENTITY_STATUS_COLORS.alert.low)} />,
};

export default function RunReportPage() {
  // #2420：路径参数改名成它一直是的东西——job id（旧 /runs/:runId/report 走重定向）
  const { jobId: jobIdParam } = useParams<{ jobId: string }>();
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const [showJira, setShowJira] = useState(false);

  const jobId = jobIdParam ? parseInt(jobIdParam, 10) : NaN;
  const enabled = !!jobIdParam && !Number.isNaN(jobId);

  /**
   * 从 PlanRun 详情进来时带上 `?planRun=`：报告端点过去不校验归属，错配 id 会返回
   * **另一个 run 的 job 报告**且页面只写 `Job #N`（#2420）。归属也要进 queryKey，
   * 否则同一 job 在两个 run 语境下会复用同一份缓存，校验形同虚设。
   */
  const planRunRaw = searchParams.get('planRun');
  const planRunId = planRunRaw != null && Number.isInteger(Number(planRunRaw))
    ? Number(planRunRaw)
    : undefined;

  const reportQ = useQuery({
    queryKey: [...jobReportKeys.report(jobId), planRunId ?? null],
    queryFn: () => api.runs.getCachedReport(jobId, { planRunId }),
    enabled,
    retry: false,
  });

  const planRunQ = useQuery({
    queryKey: planRunKeys.detail(planRunId ?? 0),
    queryFn: () => api.planRuns.get(planRunId as number),
    enabled: enabled && planRunId != null && planRunId > 0,
    staleTime: 30_000,
    retry: false,
  });

  const SpecialtyDrawerSlot = getSpecialtyViewConfig(
    resolvePlanRunSpecialtyKey(planRunQ.data),
  ).DrawerSlot;

  const jiraQ = useQuery({
    queryKey: jobReportKeys.jiraDraft(jobId),
    queryFn: async () => {
      try {
        return await api.runs.getCachedJiraDraft(jobId);
      } catch {
        return null;
      }
    },
    enabled: enabled && reportQ.isSuccess,
    retry: false,
  });

  if (!enabled) {
    return (
      <PageContainer width="content" className={LAYOUT.pageGap}>
        <ErrorState
          title="无效 Job ID"
          description="URL 中的 Job ID 无法解析"
          action={
            <Button variant="outline" onClick={() => navigate(-1)}>
              <ArrowLeft className="mr-2 h-4 w-4" />
              返回
            </Button>
          }
        />
      </PageContainer>
    );
  }

  if (reportQ.isLoading) {
    return (
      <PageContainer width="content" className={LAYOUT.pageGap}>
        <PageSkeleton>
          <PageSkeleton.Block size="md" />
          <PageSkeleton.Block size="lg" />
        </PageSkeleton>
      </PageContainer>
    );
  }

  if (reportQ.isError || !reportQ.data) {
    return (
      <PageContainer width="content" className={LAYOUT.pageGap}>
        <ErrorState
          title="报告加载失败"
          description="报告数据不存在或尚未生成"
          onRetry={() => reportQ.refetch()}
        />
        <Button variant="outline" className="mt-4" onClick={() => navigate(-1)}>
          <ArrowLeft className="mr-2 h-4 w-4" />
          返回
        </Button>
      </PageContainer>
    );
  }

  const report = reportQ.data;
  const jiraDraft = jiraQ.data ?? null;
  const risk: RunRiskSummary = report.risk_summary || {};
  const riskLevel = risk.risk_level || 'UNKNOWN';
  const counts = risk.counts || {};

  return (
    <PageContainer width="content" className={LAYOUT.pageGap}>
      <PageHeader
        title={`Job 运行报告 #${report.run.id}`}
        subtitle={`计划: ${report.task.name} (${report.task.type})`}
        breadcrumbs={
          planRunId != null
            ? [
                { label: '执行历史', path: '/execution' },
                { label: `PlanRun #${planRunId}`, path: `/execution/plan-runs/${planRunId}` },
                { label: `Job #${report.run.id}` },
              ]
            : [{ label: ENTITY_LABELS.issueTracker, path: '/issue-tracker?tab=overview' }, { label: `Job #${report.run.id}` }]
        }
        action={
          <div className="flex items-center gap-2">
            <Button variant="ghost" size="sm" onClick={() => navigate(-1)} aria-label="返回">
              <ArrowLeft className="h-4 w-4" />
            </Button>
            <Button variant="outline" size="sm" asChild>
              <a
                href={`/api/v1/runs/${jobId}/report/export?format=markdown`}
                download
              >
                <Download className="mr-2 h-4 w-4" />
                Markdown
              </a>
            </Button>
            <Button variant="outline" size="sm" asChild>
              <a
                href={`/api/v1/runs/${jobId}/report/export?format=json`}
                download
              >
                <Download className="mr-2 h-4 w-4" />
                JSON
              </a>
            </Button>
          </div>
        }
      />

      <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
        <div className={cn(PANEL.root, 'overflow-visible p-4 space-y-2')}>
          {/* #2707：本卡展示的是 **Plan**（`report.task` 是遗留命名，`type` 字面量至今
              为 "PLAN"），而页面标题/面包屑/状态是 **Job**——同一张卡混用两个实体时，
              用户会把「任务ID」当作被引用对象的标识（JIRA 建单场景直接抄错）。
              这里只做命名澄清：标题改「计划信息」、行名改 Plan ID，并显式补一行 Job ID
              （与标题同源 `report.run.id`，不新增请求）。「任务」一词的全局口径属
              #2546 的语义所有权裁决范围，本单不动。 */}
          <h3 className="text-sm font-medium text-muted-foreground">计划信息</h3>
          <div className="space-y-1 text-sm">
            <div className="flex justify-between">
              <span className="text-muted-foreground">Plan ID</span>
              <span>{report.task.id}</span>
            </div>
            <div className="flex justify-between">
              <span className="text-muted-foreground">Job ID</span>
              <span>{report.run.id}</span>
            </div>
            <div className="flex justify-between">
              <span className="text-muted-foreground">类型</span>
              <span>{report.task.type}</span>
            </div>
            <div className="flex justify-between">
              <span className="text-muted-foreground">状态</span>
              {/* report.run.status 是后端映射后的**对外**词表（FINISHED/CANCELED/QUEUED），
                  不是库内 JobStatus——用 kind="job" 会缺键落到「未知」（#2418）。
                  fallbackToRaw：未识别值回显原文，别让运维只看到「未知」。 */}
              <StatusBadge kind="job-result" status={report.run.status} size="sm" fallbackToRaw />
            </div>
          </div>
        </div>

        <div className={cn(PANEL.root, 'overflow-visible p-4 space-y-2')}>
          <h3 className="text-sm font-medium text-muted-foreground">执行环境</h3>
          <div className="space-y-1 text-sm">
            <div className="flex justify-between">
              <span className="text-muted-foreground">主机</span>
              <span>{report.host?.name || 'N/A'}</span>
            </div>
            <div className="flex justify-between">
              <span className="text-muted-foreground">设备</span>
              <span className="font-mono text-xs">{report.device?.serial || 'N/A'}</span>
            </div>
            <div className="flex justify-between">
              <span className="text-muted-foreground">生成时间</span>
              <span>{format(new Date(report.generated_at), 'yyyy-MM-dd HH:mm')}</span>
            </div>
            {/*
              #1082 的 UI 半边（#2420 补齐）：cached 报告是 **Job 完成时刻的快照**，
              不是最新重算。后端在响应体里给 `cached_at` 并要求「UI 标注截至时刻」，
              但前端一直没消费——于是「快照」与「重算」在界面上同形，而 #1082 当初
              关掉的前提正是「UI 已标注」。缺失时**整行不渲染**（不给出「—」，
              那会被读成「截至时间为空」而不是「这是实时重算」）。
            */}
            {report.cached_at && (
              <div className="flex justify-between" data-testid="report-cached-at">
                <span className="text-muted-foreground">快照截至</span>
                <span title={`缓存快照生成于该时刻（非最新重算）：${report.cached_at}`}>
                  {format(new Date(report.cached_at), 'yyyy-MM-dd HH:mm')}
                </span>
              </div>
            )}
          </div>
        </div>

        <div className={cn(PANEL.root, 'overflow-visible p-4 space-y-2')}>
          <h3 className="text-sm font-medium text-muted-foreground">风险摘要</h3>
          {report.report_status === 'pending_archive' && (
            <div className={cn('mb-2 rounded-md border px-3 py-2 text-xs', ALERT_BANNER.warning)}>
              归档进行中，风险摘要将在归档完成后可用
            </div>
          )}
          <div className="flex items-center gap-2 mb-2">
            {/* ADR-0045 D3 + #2418 同一判据：词表漂移时**回显原文**，不静默吞成「未知」 */}
            <StatusBadge kind="risk" status={riskLevel} size="sm" fallbackToRaw />
          </div>
          <div className="space-y-1 text-sm">
            <div className="flex justify-between">
              <span className="text-muted-foreground">事件总数(去重)</span>
              <span>{counts.events_total ?? 0}</span>
            </div>
            <div className="flex justify-between">
              <span className="text-muted-foreground">AEE 条目</span>
              <span>{counts.aee_entries ?? 0}</span>
            </div>
            {counts.by_severity && (
              <div className="flex justify-between">
                <span className="text-muted-foreground">S/A/B 分布</span>
                <span>
                  <span className={RISK_RATING_TEXT.S}>{counts.by_severity.S ?? 0}</span>/
                  <span className={RISK_RATING_TEXT.A}>{counts.by_severity.A ?? 0}</span>/
                  <span className={RISK_RATING_TEXT.B}>{counts.by_severity.B ?? 0}</span>
                </span>
              </div>
            )}
            {counts.by_type && Object.keys(counts.by_type).length > 0 && (
              <div className="mt-2 space-y-0.5 text-xs">
                {Object.entries(counts.by_type).map(([subtype, count]) => (
                  <div key={subtype} className="flex justify-between">
                    <span className="text-muted-foreground">{subtype}</span>
                    <span className="font-mono">{count}</span>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      </div>

      {SpecialtyDrawerSlot && planRunId != null && (
        <SpecialtyDrawerSlot runId={planRunId} jobId={report.run.id} />
      )}

      <div className="rounded-lg border p-4 space-y-3">
        <h3 className="text-sm font-medium text-muted-foreground">
          告警列表 ({report.alerts?.length ?? 0})
        </h3>
        {report.alerts && report.alerts.length > 0 ? (
          <div className="space-y-2">
            {report.alerts.map((alert, idx) => (
              <div
                key={idx}
                className="flex items-start gap-3 rounded-md border p-3 text-sm"
              >
                {severityIcons[alert.severity] || severityIcons.LOW}
                <div className="flex-1">
                  <div className="flex items-center gap-2">
                    <StatusBadge kind="risk" status={alert.severity} size="sm" />
                    <span className="font-medium">{alert.code}</span>
                  </div>
                  <p className="text-muted-foreground mt-1">{alert.message}</p>
                </div>
              </div>
            ))}
          </div>
        ) : (
          <p className="text-sm text-muted-foreground">无告警</p>
        )}
      </div>

      {jiraDraft && (
        <div className={cn(PANEL.root, 'overflow-visible p-4 space-y-3')}>
          <button
            className="flex items-center gap-2 text-sm font-medium text-muted-foreground hover:text-foreground transition-colors"
            onClick={() => setShowJira(!showJira)}
            aria-expanded={showJira}
            aria-controls="jira-draft-panel"
          >
            <FileText className="h-4 w-4" />
            JIRA 草稿 {showJira ? '(收起)' : '(展开)'}
          </button>
          {showJira && (
            <div id="jira-draft-panel" className="space-y-2 text-sm border-t pt-3">
              <div>
                <span className="text-muted-foreground">摘要: </span>
                <span className="font-medium">{jiraDraft.summary}</span>
              </div>
              <div>
                <span className="text-muted-foreground">优先级: </span>
                <StatusBadge kind="priority" status={jiraDraft.priority} size="sm" />
              </div>
              <div>
                <span className="text-muted-foreground">标签: </span>
                <span>{jiraDraft.labels?.join(', ') || 'N/A'}</span>
              </div>
              <div className="mt-2">
                <span className="text-muted-foreground">描述:</span>
                <pre className="mt-1 p-3 bg-muted rounded-md text-xs whitespace-pre-wrap overflow-auto max-h-64">
                  {jiraDraft.description}
                </pre>
              </div>
            </div>
          )}
        </div>
      )}
    </PageContainer>
  );
}
