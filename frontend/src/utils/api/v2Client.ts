/**
 * V2 强类型轻客户端（ADR-0078 D1.1 & D1.2）。
 *
 * 全部请求/响应类型均直接从 `openapi-typescript` 自动生成的 `./generated/schema` 派生，
 * 严禁在 `types.ts` 中手写 V2 契约副本；底层复用 `apiClient`（继承 HttpOnly Cookie、
 * 跨标签 Web Locks 401 刷新、CSRF 与 `ApiError` 统一分类），通过 `baseURL: ''` 避开
 * V1 `/api/v1` 前缀。
 */

import type { AxiosRequestConfig } from 'axios';
import apiClient, { unwrapApiResponse } from './client';
import type { components, paths } from './generated/schema';

export type V2OpenApiPaths = paths;
export type V2SchemaComponents = components['schemas'];

export type V2ObjectRole = V2SchemaComponents['ObjectRole'];
export type V2PresignUploadRequest = V2SchemaComponents['PresignUploadRequest'];
export type V2PresignUploadOut = V2SchemaComponents['PresignUploadOut'];
export type V2CompleteUploadRequest = V2SchemaComponents['CompleteUploadRequest'];
export type V2CompleteUploadOut = V2SchemaComponents['CompleteUploadOut'];
export type V2PresignDownloadQuery =
  paths['/api/v2/artifacts/presign-download']['get']['parameters']['query'];
export type V2PresignDownloadOut = V2SchemaComponents['PresignDownloadOut'];
export type V2InfraHealthOut = V2SchemaComponents['V2InfraHealthOut'];
export type V2HostPresenceOut = V2SchemaComponents['HostPresenceOut'];
export type V2AdmissionEvaluateOut = V2SchemaComponents['AdmissionEvaluateOut'];

function v2Request<T>(config: AxiosRequestConfig): Promise<T> {
  return unwrapApiResponse<T>(
    apiClient.request({
      ...config,
      // 覆盖 apiClient 默认 baseURL='/api/v1'，使 /api/v2/* 经同源根路径路由
      baseURL: '',
    }),
  );
}

export const v2Api = {
  artifacts: {
    presignUpload: (
      body: V2PresignUploadRequest,
      config?: AxiosRequestConfig,
    ): Promise<V2PresignUploadOut> =>
      v2Request<V2PresignUploadOut>({
        ...config,
        method: 'POST',
        url: '/api/v2/artifacts/presign-upload',
        data: body,
      }),

    completeUpload: (
      body: V2CompleteUploadRequest,
      config?: AxiosRequestConfig,
    ): Promise<V2CompleteUploadOut> =>
      v2Request<V2CompleteUploadOut>({
        ...config,
        method: 'POST',
        url: '/api/v2/artifacts/complete-upload',
        data: body,
      }),

    presignDownload: (
      query: V2PresignDownloadQuery,
      config?: AxiosRequestConfig,
    ): Promise<V2PresignDownloadOut> =>
      v2Request<V2PresignDownloadOut>({
        ...config,
        method: 'GET',
        url: '/api/v2/artifacts/presign-download',
        params: query,
      }),

    infraHealth: (config?: AxiosRequestConfig): Promise<V2InfraHealthOut> =>
      v2Request<V2InfraHealthOut>({
        ...config,
        method: 'GET',
        url: '/api/v2/artifacts/infra-health',
      }),
  },

  telemetry: {
    hostPresence: (
      hostId: string,
      config?: AxiosRequestConfig,
    ): Promise<V2HostPresenceOut> =>
      v2Request<V2HostPresenceOut>({
        ...config,
        method: 'GET',
        url: `/api/v2/telemetry/hosts/${encodeURIComponent(hostId)}/presence`,
      }),
  },

  admission: {
    evaluate: (
      planRunId: number,
      opts?: { publishSyncCommands?: boolean },
      config?: AxiosRequestConfig,
    ): Promise<V2AdmissionEvaluateOut> =>
      v2Request<V2AdmissionEvaluateOut>({
        ...config,
        method: 'POST',
        url: `/api/v2/admission/evaluate/${planRunId}`,
        params:
          opts?.publishSyncCommands !== undefined
            ? { ...(config?.params ?? {}), publish_sync_commands: opts.publishSyncCommands }
            : config?.params,
      }),
  },
} as const;
