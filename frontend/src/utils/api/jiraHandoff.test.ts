import { beforeEach, describe, expect, it, vi } from 'vitest';

const get = vi.fn();
const post = vi.fn();

vi.mock('./client', () => ({
  default: {
    get: (...args: unknown[]) => get(...args),
    post: (...args: unknown[]) => post(...args),
  },
  unwrapApiResponse: async <T>(promise: Promise<{ data: { data: T } }>) => {
    const res = await promise;
    return res.data.data;
  },
}));

import { jiraHandoff } from './jiraHandoff';

describe('jiraHandoff client', () => {
  beforeEach(() => {
    get.mockReset();
    post.mockReset();
  });

  it('artifactDownloadUrl 仅允许白名单 kind，preview 必须带 build', () => {
    expect(jiraHandoff.artifactDownloadUrl('ho-1', 'manifest')).toBe(
      '/api/v1/jira/handoff/bundles/ho-1/files/manifest',
    );
    expect(jiraHandoff.artifactDownloadUrl('ho-1', 'preview_xls', 'V78')).toBe(
      '/api/v1/jira/handoff/bundles/ho-1/files/preview_xls?build=V78',
    );
    expect(() => jiraHandoff.artifactDownloadUrl('ho-1', 'preview_xls')).toThrow(/build is required/);
    expect(() =>
      jiraHandoff.artifactDownloadUrl('ho-1', 'not_a_kind' as 'manifest'),
    ).toThrow(/unsupported handoff artifact_kind/);
  });

  it('downloadArtifact 请求白名单路径', async () => {
    get.mockResolvedValue({
      data: new Blob(['{}']),
      headers: { 'content-disposition': 'attachment; filename="manifest.json"' },
    });
    const createObjectURL = vi.fn(() => 'blob:mock');
    const revokeObjectURL = vi.fn();
    vi.stubGlobal('URL', { createObjectURL, revokeObjectURL });
    const click = vi.fn();
    vi.spyOn(document, 'createElement').mockReturnValue({
      click,
      href: '',
      download: '',
    } as unknown as HTMLAnchorElement);

    await jiraHandoff.downloadArtifact('ho-1', 'manifest');
    expect(get).toHaveBeenCalledWith('/jira/handoff/bundles/ho-1/files/manifest', {
      params: undefined,
      responseType: 'blob',
      timeout: 0,
    });

    get.mockResolvedValue({
      data: new Blob(['xls']),
      headers: {},
    });
    await jiraHandoff.downloadArtifact('ho-1', 'preview_xls', { build: 'V78' });
    expect(get).toHaveBeenLastCalledWith('/jira/handoff/bundles/ho-1/files/preview_xls', {
      params: { build: 'V78' },
      responseType: 'blob',
      timeout: 0,
    });
  });

  it('exportBundle 提交 B 段受控导出请求并禁用超时', async () => {
    const receipt = {
      schema: 'stp.jira_handoff_export_receipt',
      schema_version: '1.0',
      handoff_id: 'ho-1',
      status: 'EXPORTED',
      exported_at: '2026-12-18T03:00:00Z',
      exported_by: 'qa',
      manifest_sha256: 'a'.repeat(64),
      export_root: '/mnt/jxtinno-sonic',
      vendor_path_prefix: '/home/jxtinno/sonic_tinno',
      builds: [],
    };
    post.mockResolvedValue({ data: { data: receipt } });
    const body = {
      manifest_sha256: 'a'.repeat(64),
      builds: [
        {
          build: 'MLY-LX2-16-261126V361',
          target_folder_name: 'MLY-LX2-16-261126V361_1218_MonkeyYloginfo',
          merge_strategy: 'create_new' as const,
        },
      ],
    };
    const out = await jiraHandoff.exportBundle('ho-1', body);
    expect(out.status).toBe('EXPORTED');
    expect(post).toHaveBeenCalledWith('/jira/handoff/bundles/ho-1/export', body, {
      timeout: 0,
    });
  });
});
