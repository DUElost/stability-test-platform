/**
 * 专项结果结构化读取与受控下载 API 客户端（ADR-0079 / ADR-0078 D1 / #4467）。
 *
 * 所有新端点响应类型均直接从 `openapi-typescript` 自动生成的 `./generated/schema` 派生，
 * 不在 `types.ts` 中新增手写类型副本。
 */

import apiClient, { unwrapApiResponse } from './client';
import type { components } from './generated/schema';

type GeneratedSchemas = components['schemas'];

export type AgingDdrDeviceResult = GeneratedSchemas['AgingDdrDeviceResultOut'];
export type AgingDdrRunSummary = GeneratedSchemas['AgingDdrRunSummaryOut'];
export type AgingDdrArtifactKind = 'csv' | 'json';

export const specialtyResultsApi = {
  getAgingDdrRunSummary: (runId: number): Promise<AgingDdrRunSummary> =>
    unwrapApiResponse<AgingDdrRunSummary>(
      apiClient.get(`/plan-runs/${runId}/specialty-results/aging-ddr`),
    ),

  agingDdrArtifactDownloadUrl: (
    runId: number,
    jobId: number,
    kind: AgingDdrArtifactKind,
  ): string =>
    `/api/v1/plan-runs/${runId}/jobs/${jobId}/specialty-artifacts/${kind}/download`,
};
