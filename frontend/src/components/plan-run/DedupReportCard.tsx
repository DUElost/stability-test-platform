/**
 * DedupReportCard — ADR-0025 Sprint 4: 去重报告区（scan/merge/extract 状态 + 产物下载）。
 */
import { useState } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { useNavigate } from 'react-router-dom';
import { Scan, Merge, FileDown, Loader2, FileSpreadsheet } from 'lucide-react';
import { api } from '@/utils/api';
import { dedupKeys } from '@/utils/api/queryKeys';
import { useToast } from '@/hooks/useToast';
import { SLOW_REFETCH_MS } from '@/hooks/plan-run/planRunDetailUtils';
import { PANEL, TEXT, TOOL_BTN } from '@/design-system';
import { cn } from '@/lib/utils';
import type {
  DedupArtifact,
  DedupPartition,
  DedupScanArchive,
  RunContextExtractSummary,
  RunContextMergePlatforms,
  RunContextUploadSummary,
} from '@/utils/api/types';

interface Props {
  runId: number;
  /** #300 P3-2: PlanRun.run_context.upload_summary（merge_task 落盘）。 */
  uploadSummary?: RunContextUploadSummary | null;
  /** #300 P3-4: PlanRun.run_context.extract（run_extract_sync 落盘）。 */
  extractSummary?: RunContextExtractSummary | null;
  /** #2185 收尾：`run_context.merge_platforms`（逐平台 merge 结果，#2174 后端落盘）。
   *  类型未登记（`utils/api` 在窗被其他 Execution 声明），故为 `unknown` 并就地校验。 */
  mergePlatforms?: unknown;
}

/** merge_task 写入的 `upload_summary.incomplete_reason` → 人话后缀（I-7：原因要可见）。 */
const REASON_SUFFIX: Record<string, string> = {
  upload_mark_timeout: '（上送标记未确认）',
  upload_events_pending: '（事件仍在途）',
  merge_skipped_failed_plan_run: '（PlanRun 未成功，跳过合并）',
};

const TYPE_LABELS: Record<string, string> = {
  scan_result_xls: 'Scan',
  merge_result_xls: 'Merge',
  extract_bundle: 'Extract / Jira 包',
};

function formatSize(bytes?: number | null): string {
  if (!bytes) return '—';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

/** 未就绪原因的可读后缀；**未知代码原样露出**（不静默吞掉后端新加的原因）。 */
function formatReason(reason?: string): string {
  if (!reason) return '（原因未记录）';
  return REASON_SUFFIX[reason] ?? `（${reason}）`;
}

/**
 * #2288：`run_context.extract` 的缺口两键（#2186）已正式登记进 `types.ts`——此前
 * 因目标目录被在窗 Execution 声明而**就地收窄**，那段"声明释放后正式登记"的收尾
 * 项到此结清。下面的收窄**保留**：它挡的不是 TS 形状，而是 `run_context` 这个
 * 无形状担保的 JSONB 里的**历史行**（缺键、旧键、类型漂移都可能真实存在）。
 */
function readMissingItems(extract?: RunContextExtractSummary | null): {
  items: string[];
  total: number | null;
} {
  const items = Array.isArray(extract?.missing_items)
    ? extract.missing_items.filter((x): x is string => typeof x === 'string')
    : [];
  const total = typeof extract?.missing_total === 'number' ? extract.missing_total : null;
  return { items, total };
}

/**
 * `run_context.merge_platforms`（#2174 后端落盘：逐平台 merge 结果）。
 *
 * #2288：键形状已登记进 `types.ts`（`RunContextMergePlatforms`），但本函数的入参是
 * props 上抛的 `unknown`（`run_context` 整段都没有形状担保，见 #2032 的跟踪），故
 * 保留运行时校验；未知结果码**原样露出**，不静默吞掉后端新加的结果类型。
 */

/** 结果码 → 悬停解释。`no_input` 要明确写"不是失败"——它表示该平台本轮没有输入。 */
const MERGE_PLATFORM_TITLE: Record<string, string> = {
  ok: '该平台合并成功',
  no_input: '该平台本轮无输入（无工具或无 org 文件）——不是失败',
  skipped_failed: 'PlanRun 未成功，自动链跳过该平台合并',
};

function readMergePlatforms(raw: unknown): StagePart[] {
  const platforms = (raw as RunContextMergePlatforms | null | undefined)?.platforms;
  if (!platforms || typeof platforms !== 'object' || Array.isArray(platforms)) return [];
  return Object.entries(platforms)
    .filter((entry): entry is [string, string] => typeof entry[1] === 'string')
    .sort((a, b) => a[0].localeCompare(b[0]))
    .map(([platform, value]) => ({
      text: `${platform}=${value}`,
      testid: `merge-platform-${platform}`,
      title: MERGE_PLATFORM_TITLE[value],
      tone: value === 'ok' ? 'ok' : value === 'skipped_failed' ? 'warn' : 'muted',
    }));
}

/**
 * 流水线阶段状态（#2185）：ok=已过 / warn=进行中或有缺口 / fail=失败 /
 * unknown=**无记录**（明说缺什么，而不是显示成 0——0 与"不知道"是两件事，
 * 前者会让人以为该阶段已空跑完）。
 */
type StageState = 'ok' | 'warn' | 'fail' | 'unknown';

const STAGE_DOT: Record<StageState, string> = {
  ok: 'bg-success',
  warn: 'bg-warning',
  fail: 'bg-destructive',
  unknown: 'bg-muted-foreground/40',
};

interface StagePart {
  text: string;
  testid?: string;
  title?: string;
  /** 独立着色（不随行状态）：逐平台结果里"一个平台 ok、另一个 no_input"不应同色。 */
  tone?: 'ok' | 'warn' | 'muted';
}

/** 逐段着色（仅 `tone` 存在时套用；否则继承行状态色）。 */
const PART_TONE: Record<'ok' | 'warn' | 'muted', string> = {
  ok: 'text-success-text',
  warn: 'text-warning-text',
  muted: 'text-muted-foreground/70',
};

interface Stage {
  key: 'scan' | 'upload' | 'merge' | 'extract';
  label: string;
  state: StageState;
  parts: StagePart[];
}

/**
 * 归档流水线四阶段（#2185）：把原先散在「去重报告 / 存储运维概览 / DLE 卡」里的
 * "走到哪一步、卡在哪"收拢成一处（scan → upload → merge → extract）。
 *
 * 数据来源全部是**本卡已有**的输入：`dedup/status`（archive / scan_failed / 产物）
 * 与 `run_context`（upload_summary / extract）。retention 阶段不在其中——它没有
 * per-run 状态（只有 host 级 ops 指标，仍在「存储运维概览」卡里）。
 */
function buildStages(args: {
  archive?: DedupScanArchive | null;
  scanFailed?: boolean;
  scanArtifactCount: number;
  mergeArtifactCount: number;
  upload?: RunContextUploadSummary | null;
  extract?: RunContextExtractSummary | null;
  statusError: boolean;
  /** 逐平台 merge 结果（#2185 收尾）：作为「合并」阶段的附加段渲染。 */
  mergePlatformParts: StagePart[];
}): Stage[] {
  const {
    archive, scanFailed, scanArtifactCount, mergeArtifactCount, upload, extract, statusError,
    mergePlatformParts,
  } = args;
  const stages: Stage[] = [];

  if (statusError) {
    // 不重复下方错误块的措辞（同一屏说两遍同一件事）；这里只说"这一阶段未知"。
    stages.push({
      key: 'scan', label: '扫描', state: 'unknown',
      parts: [{ text: '未知（状态查询失败）' }],
    });
  } else if (!archive || (archive.hosts_triggered ?? 0) <= 0) {
    stages.push({
      key: 'scan', label: '扫描', state: 'unknown',
      parts: [{ text: '未开始（无本轮 host 计数）' }],
    });
  } else {
    // #2271：优先 (host, 平台) 对口径——host 级数字在「期望 2 平台只交付 1」时会
    // 显示 ok（假绿）。老数据没有 unit 字段时回落 host 口径（hosts_expected 是
    // triggered 的真子集口径，优先用它做分母，避免永远追不上）。
    const unitsExpected = archive.units_expected ?? 0;
    const byUnits = unitsExpected > 0;
    const triggered = byUnits
      ? unitsExpected
      : (archive.hosts_expected ?? archive.hosts_triggered ?? 0);
    const done = byUnits ? (archive.units_satisfied ?? 0) : (archive.hosts_with_artifacts ?? 0);
    const notAcked = archive.hosts_not_acked ?? 0;
    const parts: StagePart[] = [
      { text: byUnits ? `平台完成度 ${done}/${triggered}` : `host 完成度 ${done}/${triggered}` },
    ];
    if (notAcked > 0) parts.push({ text: `未回执 ${notAcked} 台` });
    if (scanFailed) parts.push({ text: '扫描未产生任何报表' });
    stages.push({
      key: 'scan', label: '扫描',
      state: scanFailed ? 'fail' : done >= triggered ? 'ok' : 'warn',
      parts,
    });
  }

  if (!upload) {
    stages.push({
      key: 'upload', label: '上送', state: 'unknown',
      parts: [{ text: '无进度记录（run_context.upload_summary 缺失）' }],
    });
  } else {
    const parts: StagePart[] = [
      { text: `待上送 ${upload.pending}` },
      { text: `失败 ${upload.failed}` },
      { text: `已完成 ${upload.remote}` },
    ];
    if (upload.ready === false) {
      parts.push({
        text: `未等齐${formatReason(upload.incomplete_reason)}`,
        testid: 'upload-not-ready',
        title: upload.incomplete_reason,
      });
    }
    stages.push({
      key: 'upload', label: '上送',
      state: upload.failed > 0 ? 'fail' : upload.ready === false ? 'warn' : 'ok',
      parts,
    });
  }

  // 逐平台结果挂在「合并」阶段：有平台被 skip → 整行降为 warn（否则平台级异常会被"有产物"盖住）。
  const platformSkipped = mergePlatformParts.some((p) => p.tone === 'warn');
  if (mergeArtifactCount > 0) {
    stages.push({
      key: 'merge', label: '合并',
      state: platformSkipped ? 'warn' : 'ok',
      parts: [{ text: `产物 ${mergeArtifactCount} 份` }, ...mergePlatformParts],
    });
  } else if (scanArtifactCount > 0) {
    stages.push({
      key: 'merge', label: '合并', state: 'warn',
      parts: [{ text: `未合并（本轮 scan 产物 ${scanArtifactCount} 份）` }, ...mergePlatformParts],
    });
  } else {
    stages.push({
      key: 'merge', label: '合并', state: 'unknown',
      parts: [{ text: '本轮无 merge 产物' }, ...mergePlatformParts],
    });
  }

  if (!extract) {
    stages.push({
      key: 'extract', label: '提取', state: 'unknown',
      parts: [{ text: '未执行（run_context.extract 缺失）' }],
    });
  } else {
    stages.push({
      key: 'extract', label: '提取',
      state: extract.missing > 0 ? 'fail' : extract.copied >= extract.targets ? 'ok' : 'warn',
      parts: [
        { text: `已拷贝 ${extract.copied}/${extract.targets}` },
        { text: `缺失 ${extract.missing}` },
        { text: `已归档 ${extract.archived}` },
      ],
    });
  }

  return stages;
}

/** 分区交付状态 → 人话（未知代码原样露出，不静默吞掉）。 */
const DELIVERY_STATUS_LABEL: Record<string, string> = {
  READY: '就绪',
  READY_WITH_GAPS: '就绪但有缺口',
  NOT_READY: '未就绪',
  SCOPE_ONLY: '仅范围（未接回执）',
};

function deliveryLabel(status: string): string {
  return DELIVERY_STATUS_LABEL[status] ?? status;
}

/** 分区行（B8 G7）：模式、覆盖、交付与缺口；现行分区只给观察口径。 */
function PartitionRow({ partition }: { partition: DedupPartition }) {
  const delivery = partition.delivery;
  return (
    <div
      className="flex flex-wrap items-center gap-x-2 text-[11px]"
      data-testid={`partition-${partition.platform}`}
    >
      <span className={cn('w-12 shrink-0 font-mono uppercase', TEXT.subtitle)}>
        {partition.platform}
      </span>
      <span className={delivery ? 'text-warning-text' : 'text-muted-foreground/70'}>
        {delivery ? '先去重' : '现行'}
      </span>
      {delivery ? (
        <>
          <span data-testid={`partition-${partition.platform}-delivery`}>
            {deliveryLabel(delivery.status)}
          </span>
          <span>{'覆盖 ' + delivery.coverage.covered + '/' + delivery.coverage.expected}</span>
          <span title="发生数按 issue_occurrence 去重">{'发生 ' + delivery.occurrences}</span>
          <span>{'设备 ' + delivery.machines}</span>
          <span title="已校验 / 已选代表">{'代表 ' + delivery.representatives.published + '/' + delivery.representatives.selected}</span>
          {delivery.representatives.pending > 0 && (
            <span className="text-warning-text">{'重试中 ' + delivery.representatives.pending}</span>
          )}
          {delivery.gaps.length > 0 && (
            <span className="text-destructive-text" data-testid={`partition-${partition.platform}-gaps`}>
              {'缺口 ' + delivery.gaps.length}
            </span>
          )}
        </>
      ) : (
        <span>
          {'观察 ' + (partition.observed_events ?? '—') + ' 条 / 设备 ' + (partition.machines ?? '—')}
        </span>
      )}
    </div>
  );
}

export default function DedupReportCard({
  runId, uploadSummary, extractSummary, mergePlatforms,
}: Props) {
  const qc = useQueryClient();
  const toast = useToast();
  const navigate = useNavigate();
  /** #2185：手动扫描此前固定 `is_final=false`——操作者想让本轮"收口"时没有入口。 */
  const [isFinalScan, setIsFinalScan] = useState(false);

  const statusQ = useQuery({
    queryKey: dedupKeys.status(runId),
    queryFn: () => api.planRuns.getDedupStatus(runId),
    staleTime: 15_000,
    // #1193：scan/upload/merge/extract 产物终态后仍可能陆续上送；慢轮询保持可见
    // （标签页失焦时 React Query 默认暂停轮询）。
    refetchInterval: SLOW_REFETCH_MS,
  });
  const { isError: statusError, refetch: refetchStatus } = statusQ;

  const scanMut = useMutation({
    mutationFn: (isFinal: boolean) => api.planRuns.triggerScan(runId, isFinal),
    onSuccess: () => {
      toast.success('已触发扫描');
      qc.invalidateQueries({ queryKey: dedupKeys.status(runId) });
    },
    onError: (e: unknown) => {
      const msg = e instanceof Error ? e.message : String(e);
      toast.error(`扫描触发失败: ${msg}`);
    },
  });

  const mergeMut = useMutation({
    mutationFn: () => api.planRuns.triggerMerge(runId),
    onSuccess: () => {
      toast.success('合并完成');
      qc.invalidateQueries({ queryKey: dedupKeys.status(runId) });
    },
    onError: (e: unknown) => {
      const msg = e instanceof Error ? e.message : String(e);
      toast.error(`合并失败: ${msg}`);
    },
  });

  const extractMut = useMutation({
    mutationFn: () => api.planRuns.triggerExtract(runId),
    onSuccess: () => {
      toast.success('已提取日志到提单目录');
      qc.invalidateQueries({ queryKey: dedupKeys.status(runId) });
    },
    onError: (e: unknown) => {
      const msg = e instanceof Error ? e.message : String(e);
      toast.error(`提取失败: ${msg}`);
    },
  });

  const artifacts: DedupArtifact[] = statusQ.data?.artifacts ?? [];
  // B8 G7：分区视图。无分区记录（存量运行）时保持既有 extract 能力。
  const partitions: DedupPartition[] = statusQ.data?.partitions ?? [];
  const canExtract =
    partitions.length === 0 || partitions.some((p) => p.capabilities?.extract);
  // #2186：缺口清单（有界，后端已截断）+ 总数；总数缺失时回落既有 `missing` 计数。
  const { items: missingItems, total: missingTotal } = readMissingItems(extractSummary);
  const missingCount = missingTotal ?? extractSummary?.missing ?? missingItems.length;
  const stages = buildStages({
    archive: statusQ.data?.archive,
    scanFailed: statusQ.data?.scan_failed,
    scanArtifactCount: artifacts.filter((a) => a.artifact_type === 'scan_result_xls').length,
    mergeArtifactCount: artifacts.filter((a) => a.artifact_type === 'merge_result_xls').length,
    upload: uploadSummary,
    extract: extractSummary,
    statusError,
    mergePlatformParts: readMergePlatforms(mergePlatforms),
  });

  return (
    <section className={PANEL.root} data-testid="dedup-report-card">
      <div className="flex items-center justify-between border-b px-4 py-2">
        <span className={cn('text-sm font-semibold', TEXT.heading)}>去重报告</span>
        <div className="flex items-center gap-1.5">
          <label
            className="flex items-center gap-1 text-[11px] text-muted-foreground"
            title="最终轮：按「本轮之后不再有新产物」收口（自动链在终态也会走最终轮）。"
          >
            <input
              type="checkbox"
              checked={isFinalScan}
              onChange={(e) => setIsFinalScan(e.target.checked)}
              data-testid="dedup-scan-final"
              className="h-3 w-3 accent-primary"
            />
            最终轮
          </label>
          <button
            type="button"
            onClick={() => scanMut.mutate(isFinalScan)}
            disabled={scanMut.isPending}
            className={TOOL_BTN}
            data-testid="dedup-scan-btn"
            title={
              isFinalScan
                ? '扫描归档目录产 Result_*.xls 并作为最终轮（is_final=true）'
                : '扫描归档目录产 Result_*.xls（非最终轮）'
            }
          >
            {scanMut.isPending ? <Loader2 className="h-3 w-3 animate-spin" /> : <Scan className="h-3 w-3" />}
            扫描
          </button>
          <button
            type="button"
            onClick={() => mergeMut.mutate()}
            disabled={mergeMut.isPending}
            className={TOOL_BTN}
            data-testid="dedup-merge-btn"
            title="集中合并各 agent _org.xls"
          >
            {mergeMut.isPending ? <Loader2 className="h-3 w-3 animate-spin" /> : <Merge className="h-3 w-3" />}
            合并
          </button>
          <button
            type="button"
            onClick={() => extractMut.mutate()}
            disabled={extractMut.isPending || !canExtract}
            className={TOOL_BTN}
            data-testid="dedup-extract-btn"
            title={
              canExtract
                ? '按去重结果提取事件日志到提单目录'
                : '本次运行只有先去重分区：交付物按登记下载，不再执行 extract'
            }
          >
            {extractMut.isPending ? <Loader2 className="h-3 w-3 animate-spin" /> : <FileDown className="h-3 w-3" />}
            提取
          </button>
          <button
            type="button"
            onClick={() =>
              navigate(`/issue-tracker?tab=handoff&planRunIds=${encodeURIComponent(String(runId))}`)
            }
            className={TOOL_BTN}
            data-testid="dedup-handoff-btn"
            title="跳转问题追踪「提单表单生成」工作台，预填本 PlanRun"
          >
            <FileSpreadsheet className="h-3 w-3" />
            生成提单表单
          </button>
        </div>
      </div>

      <div className="space-y-2 px-3 py-2.5">
        {statusQ.isLoading ? (
          <div className={cn('flex items-center gap-1.5 text-xs', TEXT.subtitle)}>
            <Loader2 className="h-3 w-3 animate-spin" /> 加载去重状态...
          </div>
        ) : (
          <>
            {/* #2185：四个阶段在一处读完；状态缺失时明说缺什么，不静默消失。 */}
            {partitions.length > 0 && (
              <div className="space-y-1" data-testid="partition-status">
                {partitions.map((partition) => (
                  <PartitionRow key={partition.platform} partition={partition} />
                ))}
              </div>
            )}

            <div className="space-y-1" data-testid="archive-pipeline">
              {stages.map((s) => (
                <div
                  key={s.key}
                  className="flex items-start gap-2 text-[11px]"
                  data-testid={`pipeline-${s.key}`}
                >
                  <span className={cn('w-8 shrink-0', TEXT.subtitle)}>{s.label}</span>
                  <span
                    className={cn('mt-[5px] h-1.5 w-1.5 shrink-0 rounded-full', STAGE_DOT[s.state])}
                    aria-hidden
                  />
                  <span
                    className={cn(
                      'flex flex-wrap gap-x-2',
                      s.state === 'fail' ? 'text-destructive-text' : 'text-muted-foreground/70',
                    )}
                  >
                    {s.parts.map((p) => (
                      <span
                        key={p.text}
                        data-testid={p.testid}
                        title={p.title}
                        className={p.tone ? PART_TONE[p.tone] : undefined}
                      >
                        {p.text}
                      </span>
                    ))}
                  </span>
                </div>
              ))}
            </div>

            {/* #2186：缺口要能下钻——「缺失 3」说不出缺的是哪 3 个，现场只能回中心存储手工比对。 */}
            {missingCount > 0 && (
              <div
                className="space-y-0.5 rounded border border-destructive/30 px-2 py-1"
                data-testid="extract-missing-items"
              >
                <div className="text-[11px] text-destructive-text">提取缺失 {missingCount} 项</div>
                {missingItems.length === 0 ? (
                  <div className="text-[11px] text-muted-foreground/70">
                    该次运行未记录清单（旧数据）
                  </div>
                ) : (
                  <>
                    {missingItems.map((p) => (
                      <div
                        key={p}
                        className="truncate font-mono text-[11px] text-muted-foreground/70"
                        title={p}
                      >
                        {p}
                      </div>
                    ))}
                    {missingCount > missingItems.length && (
                      <div
                        className="text-[11px] text-muted-foreground/70"
                        data-testid="extract-missing-more"
                      >
                        还有 {missingCount - missingItems.length} 条未列出（仅列前 {missingItems.length} 条）
                      </div>
                    )}
                  </>
                )}
              </div>
            )}

            {statusError ? (
              // #1195: 查询失败不得展示「暂无产物」空态 CTA——那是成功空结果
              // 的语义，会误导用户重复扫描。
              <div className={cn('flex items-center justify-between gap-2 text-xs', TEXT.destructive)}>
                <span>去重状态加载失败，暂无法判断产物。</span>
                <button
                  type="button"
                  onClick={() => void refetchStatus()}
                  className="underline underline-offset-2"
                >
                  重试
                </button>
              </div>
            ) : artifacts.length === 0 ? (
              <p className={cn('text-xs', TEXT.subtitle)}>暂无去重产物。归档完成后点击「扫描」开始。</p>
            ) : (
              <div className="space-y-1" data-testid="dedup-artifacts">
                {artifacts.map((a) => (
                  <div key={a.id} className="flex items-center gap-2 rounded border px-2 py-1 text-[11px]">
                    <span className={cn('font-mono', TEXT.subtitle)}>
                      {TYPE_LABELS[a.artifact_type] || a.artifact_type}
                    </span>
                    {a.host_id && <span className="text-muted-foreground/70">{a.host_id}</span>}
                    <span className="text-muted-foreground/70">{formatSize(a.size_bytes)}</span>
                    <span className="flex-1 truncate font-mono text-muted-foreground/70" title={a.storage_uri}>
                      {a.storage_uri}
                    </span>
                    <a
                      href={api.planRuns.planRunArtifactDownloadUrl(runId, a.id)}
                      className="shrink-0 underline underline-offset-2 text-muted-foreground hover:text-foreground"
                      data-testid={`dedup-artifact-download-${a.id}`}
                    >
                      下载
                    </a>
                  </div>
                ))}
              </div>
            )}
          </>
        )}
      </div>
    </section>
  );
}
