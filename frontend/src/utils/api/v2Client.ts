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

// delivery_v2（A 段冻结预览 + B 段受控导出，ADR-0077）
export type V2DeliveryProjectionOut = V2SchemaComponents['DeliveryV2ProjectionOut'];
export type V2DeliveryFreezePackageIn = V2SchemaComponents['DeliveryV2FreezePackageIn'];
export type V2DeliveryPackageOut = V2SchemaComponents['DeliveryV2PackageOut'];
export type V2DeliveryPackageListItemOut =
  V2SchemaComponents['DeliveryV2PackageListItemOut'];
export type V2DeliveryExportRequestIn = V2SchemaComponents['DeliveryV2ExportRequestIn'];
export type V2DeliveryExportOut = V2SchemaComponents['DeliveryV2ExportOut'];
export type V2DeliveryExportCancelIn = V2SchemaComponents['DeliveryV2ExportCancelIn'];
export type V2ListFreezePackagesQuery = NonNullable<
  paths['/api/v2/delivery/freeze-packages']['get']['parameters']['query']
>;
export type V2ListDeliveryExportsQuery = NonNullable<
  paths['/api/v2/delivery/freeze-packages/{package_id}/exports']['get']['parameters']['query']
>;

// monitoring_v2（U1 高频监控与健康读面）
export type V2SystemHealthOut = V2SchemaComponents['V2SystemHealthOut'];
export type V2FleetLiveTelemetryOut = V2SchemaComponents['FleetLiveTelemetryOut'];
export type V2FleetLiveTelemetryQuery = NonNullable<
  paths['/api/v2/fleet/live-telemetry']['get']['parameters']['query']
>;
export type V2PlanRunLiveStateOut = V2SchemaComponents['PlanRunLiveStateOut'];
export type V2PlanRunLogMonitorOut = V2SchemaComponents['PlanRunLogMonitorOut'];
export type V2Custom4CEventOut = V2SchemaComponents['Custom4CEventOut'];
export type V2Custom4CStepSummaryOut = V2SchemaComponents['Custom4CStepSummaryOut'];
export type V2Custom4CJobSummaryOut = V2SchemaComponents['Custom4CJobSummaryOut'];
export type V2CustomArtifactItemOut = V2SchemaComponents['CustomArtifactItemOut'];
export type V2CustomArtifactListOut = V2SchemaComponents['CustomArtifactListOut'];
export type V2CustomArtifactDownloadUrlOut =
  V2SchemaComponents['CustomArtifactDownloadUrlOut'];
export type V2PlanRunCustomArtifactsQuery =
  paths['/api/v2/plan-runs/{plan_run_id}/custom-artifacts']['get']['parameters']['query'];
export type V2PlanRunCustomArtifactDownloadUrlQuery =
  paths['/api/v2/plan-runs/{plan_run_id}/custom-artifacts/download-url']['get']['parameters']['query'];

// U2 分级 force 中止
export type V2AbortRequest = V2SchemaComponents['V2AbortRequest'];
export type V2AbortPlanRunOut = V2SchemaComponents['V2AbortPlanRunOut'];

// V2-S5 U2/U3 triggers（catalog / devices / preview / dispatch）
export type V2TriggerCatalogOut = V2SchemaComponents['TriggerCatalogOut'];
export type V2TriggerDevicesOut = V2SchemaComponents['TriggerDevicesOut'];
export type V2TriggerDevicesQuery = NonNullable<
  paths['/api/v2/triggers/devices']['get']['parameters']['query']
>;
export type V2TriggerPreviewIn = V2SchemaComponents['TriggerV2PreviewIn'];
export type V2TriggerPreviewOut = V2SchemaComponents['TriggerV2PreviewOut'];
export type V2TriggerDispatchIn = V2SchemaComponents['TriggerDispatchIn'];
export type V2TriggerDispatchOut = V2SchemaComponents['TriggerDispatchOut'];

function v2Request<T>(config: AxiosRequestConfig): Promise<T> {
  const { paramsSerializer, ...rest } = config;
  return unwrapApiResponse<T>(
    apiClient.request({
      ...rest,
      // 覆盖 apiClient 默认 baseURL='/api/v1'，使 /api/v2/* 经同源根路径路由
      baseURL: '',
      // 默认取消数组下标编码（?ids=1&ids=2 而非 ?ids[]=1），调用方可显式覆盖
      paramsSerializer: paramsSerializer ?? { indexes: null },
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

  delivery: {
    projection: (
      planRunId: number,
      config?: AxiosRequestConfig,
    ): Promise<V2DeliveryProjectionOut> =>
      v2Request<V2DeliveryProjectionOut>({
        ...config,
        method: 'GET',
        url: `/api/v2/delivery/plan-runs/${planRunId}/projection`,
      }),

    listFreezePackages: (
      query?: V2ListFreezePackagesQuery,
      config?: AxiosRequestConfig,
    ): Promise<V2DeliveryPackageListItemOut[]> =>
      v2Request<V2DeliveryPackageListItemOut[]>({
        ...config,
        method: 'GET',
        url: '/api/v2/delivery/freeze-packages',
        params: query,
      }),

    createFreezePackage: (
      body: V2DeliveryFreezePackageIn,
      config?: AxiosRequestConfig,
    ): Promise<V2DeliveryPackageOut> =>
      v2Request<V2DeliveryPackageOut>({
        ...config,
        method: 'POST',
        url: '/api/v2/delivery/freeze-packages',
        data: body,
      }),

    getFreezePackage: (
      packageId: string,
      config?: AxiosRequestConfig,
    ): Promise<V2DeliveryPackageOut> =>
      v2Request<V2DeliveryPackageOut>({
        ...config,
        method: 'GET',
        url: `/api/v2/delivery/freeze-packages/${encodeURIComponent(packageId)}`,
      }),

    /** 冻结产物下载地址（白名单 artifact_kind + 可选 slice_key，供 <a href> 直链下载）。 */
    freezePackageFileUrl: (
      packageId: string,
      artifactKind: string,
      opts?: { slice_key?: string | null },
    ): string => {
      const base = `/api/v2/delivery/freeze-packages/${encodeURIComponent(packageId)}/files/${encodeURIComponent(artifactKind)}`;
      return opts?.slice_key
        ? `${base}?slice_key=${encodeURIComponent(opts.slice_key)}`
        : base;
    },

    listExports: (
      packageId: string,
      opts?: V2ListDeliveryExportsQuery,
      config?: AxiosRequestConfig,
    ): Promise<V2DeliveryExportOut[]> =>
      v2Request<V2DeliveryExportOut[]>({
        ...config,
        method: 'GET',
        url: `/api/v2/delivery/freeze-packages/${encodeURIComponent(packageId)}/exports`,
        params: opts,
      }),

    requestExport: (
      packageId: string,
      body: V2DeliveryExportRequestIn,
      config?: AxiosRequestConfig,
    ): Promise<V2DeliveryExportOut> =>
      v2Request<V2DeliveryExportOut>({
        ...config,
        method: 'POST',
        url: `/api/v2/delivery/freeze-packages/${encodeURIComponent(packageId)}/exports`,
        data: body,
      }),

    getExport: (
      exportId: string,
      config?: AxiosRequestConfig,
    ): Promise<V2DeliveryExportOut> =>
      v2Request<V2DeliveryExportOut>({
        ...config,
        method: 'GET',
        url: `/api/v2/delivery/exports/${encodeURIComponent(exportId)}`,
      }),

    cancelExport: (
      exportId: string,
      body?: V2DeliveryExportCancelIn,
      config?: AxiosRequestConfig,
    ): Promise<V2DeliveryExportOut> =>
      v2Request<V2DeliveryExportOut>({
        ...config,
        method: 'POST',
        url: `/api/v2/delivery/exports/${encodeURIComponent(exportId)}/cancel`,
        data: body ?? {},
      }),
  },

  monitoring: {
    systemHealth: (config?: AxiosRequestConfig): Promise<V2SystemHealthOut> =>
      v2Request<V2SystemHealthOut>({
        ...config,
        method: 'GET',
        url: '/api/v2/system/health',
      }),

    fleetLiveTelemetry: (
      query: V2FleetLiveTelemetryQuery,
      config?: AxiosRequestConfig,
    ): Promise<V2FleetLiveTelemetryOut> =>
      v2Request<V2FleetLiveTelemetryOut>({
        ...config,
        method: 'GET',
        url: '/api/v2/fleet/live-telemetry',
        params: query,
      }),

    planRunLiveState: (
      planRunId: number,
      config?: AxiosRequestConfig,
    ): Promise<V2PlanRunLiveStateOut> =>
      v2Request<V2PlanRunLiveStateOut>({
        ...config,
        method: 'GET',
        url: `/api/v2/plan-runs/${planRunId}/live-state`,
      }),

    planRunLogMonitor: (
      planRunId: number,
      config?: AxiosRequestConfig,
    ): Promise<V2PlanRunLogMonitorOut> =>
      v2Request<V2PlanRunLogMonitorOut>({
        ...config,
        method: 'GET',
        url: `/api/v2/plan-runs/${planRunId}/log-monitor`,
      }),

    /** 4C 自定义产物用户态只读列举（登录态含非 admin，plan_run_id 围栏 + 脱敏降级）。 */
    planRunCustomArtifacts: (
      planRunId: number,
      query?: V2PlanRunCustomArtifactsQuery,
      config?: AxiosRequestConfig,
    ): Promise<V2CustomArtifactListOut> =>
      v2Request<V2CustomArtifactListOut>({
        ...config,
        method: 'GET',
        url: `/api/v2/plan-runs/${planRunId}/custom-artifacts`,
        params: query,
      }),

    /** 4C 自定义产物用户态下载 URL 签发（登录态含非 admin，禁止复用 agent-secret 端点）。 */
    planRunCustomArtifactDownloadUrl: (
      planRunId: number,
      query: V2PlanRunCustomArtifactDownloadUrlQuery,
      config?: AxiosRequestConfig,
    ): Promise<V2CustomArtifactDownloadUrlOut> =>
      v2Request<V2CustomArtifactDownloadUrlOut>({
        ...config,
        method: 'GET',
        url: `/api/v2/plan-runs/${planRunId}/custom-artifacts/download-url`,
        params: query,
      }),
  },

  planRuns: {
    abort: (
      planRunId: number,
      body: Partial<V2AbortRequest> = {},
      config?: AxiosRequestConfig,
    ): Promise<V2AbortPlanRunOut> =>
      v2Request<V2AbortPlanRunOut>({
        ...config,
        method: 'POST',
        url: `/api/v2/plan-runs/${planRunId}/abort`,
        data: body,
      }),
  },

  triggers: {
    catalog: (config?: AxiosRequestConfig): Promise<V2TriggerCatalogOut> =>
      v2Request<V2TriggerCatalogOut>({
        ...config,
        method: 'GET',
        url: '/api/v2/triggers/catalog',
      }),

    devices: (
      query?: V2TriggerDevicesQuery,
      config?: AxiosRequestConfig,
    ): Promise<V2TriggerDevicesOut> =>
      v2Request<V2TriggerDevicesOut>({
        ...config,
        method: 'GET',
        url: '/api/v2/triggers/devices',
        params: query,
      }),

    preview: (
      body: V2TriggerPreviewIn,
      config?: AxiosRequestConfig,
    ): Promise<V2TriggerPreviewOut> =>
      v2Request<V2TriggerPreviewOut>({
        ...config,
        method: 'POST',
        url: '/api/v2/triggers/preview',
        data: body,
      }),

    dispatch: (
      body: V2TriggerDispatchIn,
      config?: AxiosRequestConfig,
    ): Promise<V2TriggerDispatchOut> =>
      v2Request<V2TriggerDispatchOut>({
        ...config,
        method: 'POST',
        url: '/api/v2/triggers/dispatch',
        data: body,
      }),
  },
} as const;
