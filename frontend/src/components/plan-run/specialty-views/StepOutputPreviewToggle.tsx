/**
 * 步骤时间线单步输出按需展开组件（#4467 / ADR-0079）。
 *
 * 默认折叠不占高度；用户点击「查看输出」时按需渲染有界截断的 `output_preview`
 *（若是合法 JSON 则自动格式化缩进，便于人工快速读出 metrics / uri）。
 */

import { useMemo, useState } from 'react';
import { ChevronDown, ChevronRight, Code2 } from 'lucide-react';
import { TEXT } from '@/design-system';
import { cn } from '@/lib/utils';

interface Props {
  traceId: number;
  outputPreview?: string | null;
}

function formatPreview(raw: string): string {
  const trimmed = raw.trim();
  if (trimmed.startsWith('{') && trimmed.endsWith('}')) {
    try {
      return JSON.stringify(JSON.parse(trimmed), null, 2);
    } catch {
      return trimmed;
    }
  }
  return trimmed;
}

export default function StepOutputPreviewToggle({ traceId, outputPreview }: Props) {
  const [open, setOpen] = useState(false);

  const formatted = useMemo(
    () => (open && outputPreview ? formatPreview(outputPreview) : ''),
    [open, outputPreview],
  );

  if (!outputPreview) return null;

  return (
    <div className="mt-1">
      <button
        type="button"
        data-testid={`trace-output-toggle-${traceId}`}
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className={cn(
          'inline-flex items-center gap-1 text-[10px] font-medium text-primary hover:underline',
        )}
      >
        {open ? (
          <ChevronDown className="h-3 w-3" />
        ) : (
          <ChevronRight className="h-3 w-3" />
        )}
        <Code2 className="h-3 w-3" />
        {open ? '收起输出' : '查看输出'}
      </button>
      {open && (
        <pre
          data-testid={`trace-output-body-${traceId}`}
          className={cn(
            'mt-1 max-h-48 overflow-auto rounded border border-border/60 bg-muted/40 p-2 font-mono text-[10px] leading-relaxed whitespace-pre-wrap break-all',
            TEXT.body,
          )}
        >
          {formatted}
        </pre>
      )}
    </div>
  );
}
