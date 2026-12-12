import apiClient from './client';
import { unwrapApiResponse } from './client';
import type {
  ScriptEntry, ScriptScanOut, ScriptUsage, ToolPackageFamily,
} from './types';

export const scripts = {
  listCategories: () =>
    unwrapApiResponse<string[]>(apiClient.get('/scripts/categories')),
  list: (isActive?: boolean) =>
    unwrapApiResponse<ScriptEntry[]>(
      apiClient.get('/scripts', { params: isActive != null ? { is_active: isActive } : {} }),
    ),
  /** B20 W3-U4：ADR-0051 只读外置依赖包清单（tool_manifest.json kind=tool）。 */
  listToolPackages: () =>
    unwrapApiResponse<ToolPackageFamily[]>(apiClient.get('/scripts/tool-packages')),
  get: (id: number) =>
    unwrapApiResponse<ScriptEntry>(apiClient.get(`/scripts/${id}`)),
  create: (data: Omit<ScriptEntry, 'id' | 'created_at' | 'updated_at'>) =>
    unwrapApiResponse<ScriptEntry>(apiClient.post('/scripts', data)),
  update: (id: number, data: Partial<Omit<ScriptEntry, 'id' | 'created_at' | 'updated_at'>>) =>
    unwrapApiResponse<ScriptEntry>(apiClient.put(`/scripts/${id}`, data)),
  remove: (id: number) =>
    unwrapApiResponse<void>(apiClient.delete(`/scripts/${id}`)),
  scan: () =>
    unwrapApiResponse<ScriptScanOut>(apiClient.post('/scripts/scan')),
  /** ADR-0029 P2-10：脚本被哪些项目的 Plan 使用过（run 维度成功率）。 */
  usage: (scriptId: number, days = 30) =>
    unwrapApiResponse<ScriptUsage>(
      apiClient.get(`/scripts/${scriptId}/usage`, { params: { days } }),
    ),
};
