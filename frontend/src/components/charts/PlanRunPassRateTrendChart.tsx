import { useMemo } from 'react';
import { LineChart, Line, XAxis, YAxis, ResponsiveContainer, Tooltip } from 'recharts';
import { StableResponsiveContainer } from './StableResponsiveContainer';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Skeleton } from '@/components/ui/skeleton';
import { TrendingUp } from 'lucide-react';
import { CHART_COLORS } from '@/design-system/colors';
import { CHART_SECTION } from '@/design-system/tokens';
import type { PlanRunPassRatePoint } from '@/utils/api/types';

/** ADR-0048 v1.1（#2982）：通过率作为纯展示指标回归，与「失败设备数趋势」双口径并存。 */
export type PlanRunPassRateTrendPoint = PlanRunPassRatePoint;

interface PlanRunPassRateTrendChartProps {
  data?: PlanRunPassRateTrendPoint[];
  isLoading?: boolean;
}

export function PlanRunPassRateTrendChart({
  data,
  isLoading,
}: PlanRunPassRateTrendChartProps) {
  const chartData = useMemo(() => {
    if (!data || data.length === 0) return [];
    return data.map((p) => ({
      ...p,
      label: p.date.slice(5),
      // #3186：后端零填充日 run_count=0 时分母为 0，avg_pass_rate 无真值——置 null 断线，不得画成 0%（与全失败不可分）。
      ratePct: p.run_count === 0 ? null : parseFloat((p.avg_pass_rate * 100).toFixed(1)),
    }));
  }, [data]);

  if (isLoading) {
    return (
      <Card>
        <CardHeader className="pb-2">
          <Skeleton className="h-5 w-40" />
        </CardHeader>
        <CardContent>
          <Skeleton className="h-[200px] w-full" />
        </CardContent>
      </Card>
    );
  }

  if (chartData.length === 0) {
    return (
      <Card>
        <CardHeader className="pb-2">
          <CardTitle className="text-sm font-medium flex items-center gap-2">
            <TrendingUp size={16} className="text-muted-foreground" />
            运行通过率趋势 (30d)
          </CardTitle>
        </CardHeader>
        <CardContent>
          <div className="h-[200px] flex items-center justify-center text-sm text-muted-foreground">
            暂无数据
          </div>
        </CardContent>
      </Card>
    );
  }

  return (
    <Card>
      <CardHeader className="pb-2">
        <CardTitle className="text-sm font-medium flex items-center gap-2">
          <TrendingUp size={16} className="text-muted-foreground" />
          运行通过率趋势 (30d)
        </CardTitle>
      </CardHeader>
      <CardContent>
        <StableResponsiveContainer>
          <ResponsiveContainer width="100%" height="100%">
            <LineChart data={chartData} margin={{ top: 5, right: 5, left: -20, bottom: 5 }}>
              <XAxis
                dataKey="label"
                axisLine={false}
                tickLine={false}
                tick={{ fontSize: 11, fill: 'hsl(var(--muted-foreground))' }}
              />
              <YAxis
                domain={[0, 100]}
                tickFormatter={(v: number) => `${v}%`}
                axisLine={false}
                tickLine={false}
                tick={{ fontSize: 11, fill: 'hsl(var(--muted-foreground))' }}
              />
              <Tooltip
                content={({ active, payload }) => {
                  if (active && payload && payload.length) {
                    const item = payload[0]?.payload as PlanRunPassRateTrendPoint & { label: string; ratePct: number | null };
                    return (
                      <div className={CHART_SECTION.tooltip}>
                        <div className="text-muted-foreground mb-1">{item.date}</div>
                        <div className="flex items-center gap-2">
                          <span
                            className="w-2 h-2 rounded-full"
                            style={{ backgroundColor: CHART_COLORS.primary }}
                          />
                          <span className="text-muted-foreground">平均通过率:</span>
                          <span className="font-medium">{item.ratePct === null ? '—' : `${item.ratePct}%`}</span>
                        </div>
                        <div className="flex items-center gap-2">
                          <span className="text-muted-foreground">终态运行数:</span>
                          <span className="font-medium">{item.run_count}</span>
                        </div>
                      </div>
                    );
                  }
                  return null;
                }}
              />
              <Line
                type="monotone"
                dataKey="ratePct"
                stroke={CHART_COLORS.primary}
                strokeWidth={2}
                dot={{ r: 3, fill: CHART_COLORS.primary }}
                activeDot={{ r: 5 }}
                isAnimationActive={false}
              />
            </LineChart>
          </ResponsiveContainer>
        </StableResponsiveContainer>
      </CardContent>
    </Card>
  );
}
