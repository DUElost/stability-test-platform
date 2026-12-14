import { useMemo } from 'react';
import { PieChart, Pie, Cell, ResponsiveContainer, Tooltip, Legend } from 'recharts';
import { StableResponsiveContainer } from './StableResponsiveContainer';
import { buildRiskSeries, type RiskSeriesPoint } from './riskBuckets';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Skeleton } from '@/components/ui/skeleton';
import { ShieldAlert } from 'lucide-react';
import { CHART_SECTION } from '@/design-system/tokens';
import type { RiskDistribution } from '@/utils/api/types';

interface RiskDistributionChartProps {
  data: RiskDistribution;
  isLoading?: boolean;
}

export function RiskDistributionChart({ data, isLoading }: RiskDistributionChartProps) {
  const chartData = useMemo(() => buildRiskSeries(data), [data]);

  const total = useMemo(() =>
    data.s + data.a + data.b + data.unknown,
    [data]
  );

  if (isLoading) {
    return (
      <Card>
        <CardHeader className="pb-2">
          <Skeleton className="h-5 w-32" />
        </CardHeader>
        <CardContent>
          <Skeleton className="h-[200px] w-full" />
        </CardContent>
      </Card>
    );
  }

  if (total === 0) {
    return (
      <Card>
        <CardHeader className="pb-2">
          <CardTitle className="text-sm font-medium flex items-center gap-2">
            <ShieldAlert size={16} className="text-muted-foreground" />
            风险分布
          </CardTitle>
        </CardHeader>
        <CardContent>
          <div className="h-[200px] flex flex-col items-center justify-center text-muted-foreground">
            <ShieldAlert size={32} className="mb-2 opacity-50" />
            <span className="text-sm">暂无风险数据</span>
          </div>
        </CardContent>
      </Card>
    );
  }

  return (
    <Card>
      <CardHeader className="pb-2">
        <CardTitle className="text-sm font-medium flex items-center gap-2">
          <ShieldAlert size={16} className="text-muted-foreground" />
          风险分布
        </CardTitle>
      </CardHeader>
      <CardContent>
        <div className="h-[200px]">
          <StableResponsiveContainer>
            <ResponsiveContainer width="100%" height="100%">
              <PieChart>
                <Pie
                  data={chartData}
                  cx="50%"
                  cy="50%"
                  innerRadius={45}
                  outerRadius={70}
                  paddingAngle={2}
                  dataKey="value"
                  isAnimationActive={false}
                >
                {chartData.map((entry, index) => (
                  <Cell
                    key={`cell-${entry.level}-${index}`}
                    fill={entry.color}
                    strokeWidth={0}
                    style={{
                      filter: 'drop-shadow(0 2px 4px rgba(0,0,0,0.1))',
                    }}
                  />
                ))}
              </Pie>
              <Tooltip
                content={({ active, payload }) => {
                  if (active && payload && payload.length) {
                    const d = payload[0].payload as RiskSeriesPoint;
                    const pct = ((d.value / total) * 100).toFixed(1);
                    return (
                      <div className={CHART_SECTION.tooltip}>
                        <div className="flex items-center gap-2 mb-1">
                          <div
                            className="w-2 h-2 rounded-full"
                            style={{ backgroundColor: d.color }}
                          />
                          <span className="text-sm font-medium">{d.name}</span>
                        </div>
                        <div className="text-xs text-muted-foreground">
                          {d.value} 次 ({pct}%)
                        </div>
                      </div>
                    );
                  }
                  return null;
                }}
              />
              <Legend
                verticalAlign="bottom"
                height={30}
                iconType="circle"
                iconSize={8}
                formatter={(value: string) => (
                  <span className="text-xs text-muted-foreground">{value}</span>
                )}
              />
            </PieChart>
          </ResponsiveContainer>
          </StableResponsiveContainer>
        </div>
      </CardContent>
    </Card>
  );
}
