import { useMemo } from 'react';
import { BarChart, Bar, XAxis, YAxis, ResponsiveContainer, Tooltip, Legend } from 'recharts';
import { StableResponsiveContainer } from './StableResponsiveContainer';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Skeleton } from '@/components/ui/skeleton';
import { BarChart3 } from 'lucide-react';
import { CHART_COLORS } from '@/design-system/colors';
import { CHART_SECTION } from '@/design-system/tokens';

interface TestTypeStat {
  type: string;
  finished: number;
  failed: number;
  total: number;
}

interface TestTypePassFailChartProps {
  data: TestTypeStat[];
  isLoading?: boolean;
}

export function TestTypePassFailChart({ data, isLoading }: TestTypePassFailChartProps) {
  const chartData = useMemo(() => {
    return data.map(item => ({
      name: item.type,
      finished: item.finished,
      failed: item.failed,
    }));
  }, [data]);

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

  if (chartData.length === 0) {
    return (
      <Card>
        <CardHeader className="pb-2">
          <CardTitle className="text-sm font-medium flex items-center gap-2">
            <BarChart3 size={16} className="text-muted-foreground" />
            按测试类型统计通过/失败
          </CardTitle>
        </CardHeader>
        <CardContent>
          <div className="h-[200px] flex flex-col items-center justify-center text-muted-foreground">
            <BarChart3 size={32} className="mb-2 opacity-50" />
            <span className="text-sm">暂无测试数据</span>
          </div>
        </CardContent>
      </Card>
    );
  }

  return (
    <Card>
      <CardHeader className="pb-2">
        <CardTitle className="text-sm font-medium flex items-center gap-2">
          <BarChart3 size={16} className="text-muted-foreground" />
          按测试类型统计通过/失败
        </CardTitle>
      </CardHeader>
      <CardContent>
        <div className="h-[200px]">
          <StableResponsiveContainer>
            <ResponsiveContainer width="100%" height="100%">
            <BarChart data={chartData} margin={{ top: 5, right: 5, left: -20, bottom: 5 }}>
              <XAxis
                dataKey="name"
                axisLine={false}
                tickLine={false}
                tick={{ fontSize: 11, fill: 'hsl(var(--muted-foreground))' }}
              />
              <YAxis
                axisLine={false}
                tickLine={false}
                tick={{ fontSize: 11, fill: 'hsl(var(--muted-foreground))' }}
                allowDecimals={false}
              />
              <Tooltip
                content={({ active, payload, label }) => {
                  if (active && payload && payload.length) {
                    return (
                      <div className={CHART_SECTION.tooltip}>
                        <div className="text-sm font-medium mb-1">{label}</div>
                        {payload.map((entry) => (
                          <div key={entry.name} className="flex items-center gap-2 text-xs">
                            <div
                              className="w-2 h-2 rounded-full"
                              style={{ backgroundColor: entry.color as string }}
                            />
                            <span className="capitalize">{entry.name}:</span>
                            <span className="font-medium">{entry.value}</span>
                          </div>
                        ))}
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
                  <span className="text-xs text-muted-foreground capitalize">{value}</span>
                )}
              />
              <Bar
                dataKey="finished"
                name="通过"
                stackId="a"
                fill={CHART_COLORS.success}
                radius={[0, 0, 0, 0]}
                maxBarSize={40}
                isAnimationActive={false}
              />
              <Bar
                dataKey="failed"
                name="失败"
                stackId="a"
                fill={CHART_COLORS.error}
                radius={[4, 4, 0, 0]}
                maxBarSize={40}
                isAnimationActive={false}
              />
            </BarChart>
          </ResponsiveContainer>
          </StableResponsiveContainer>
        </div>
      </CardContent>
    </Card>
  );
}
