/**
 * 前端专项结果视图插槽契约（ADR-0079 D1–D3 / #4467）。
 *
 * 统一平台底座（Shell）通过本契约按 `specialty_key` 装配 3 个标准插槽：
 * - 插槽 1：专项 KPI 与有效性摘要区（SummarySlot）
 * - 插槽 2：设备表专项扩展列（tableColumns，每专项 2–4 列）
 * - 插槽 3：单机抽屉专项详情与产物区（DrawerSlot）
 */

import type { ComponentType, ReactNode } from 'react';
import type { DeviceMatrixItem } from '@/utils/api/types';

export interface SpecialtyTableColumn<TContext = unknown> {
  /** 列唯一标识 */
  id: string;
  /** 表头文案 */
  header: string;
  /** 表头对齐 */
  align?: 'left' | 'right';
  /** 单元格渲染 */
  renderCell: (device: DeviceMatrixItem, context: TContext) => ReactNode;
}

export interface SpecialtySummarySlotProps {
  runId: number;
  isTerminal: boolean;
}

export interface SpecialtyDrawerSlotProps {
  runId: number;
  jobId: number;
  deviceSerial?: string | null;
}

export interface SpecialtyViewConfig {
  /** 规范化专项键（对齐 ADR-0072 SPECIALTY_REGISTRY，通用回退为 'default'） */
  key: string;
  /** 展示名称 */
  displayName: string;
  /**
   * 为 true 时表示该专项不走 AEE/Scan-Result-GT 报表主链（如 aging-ddr / flash）：
   * - 无实时异常事件（watcherTotal === 0）时，不将空置 AEE 面板与 scan_failed 告警作为主视图展示；
   * - 若实际采集到异常事件（如 UNIVIEW Reboot），仍照常展示异常与 DLE 卡片，绝不静默吞异常。
   */
  hideEmptyCrashAndScanCards: boolean;
  /** 不适用日志扫描合并链时，在交付区显示的轻量提示文案 */
  nonScanDeliveryHint?: string;
  /** 插槽 1：PlanRun 级专项 KPI 与有效性摘要组件 */
  SummarySlot?: ComponentType<SpecialtySummarySlotProps>;
  /** 插槽 3：单机抽屉专项详情与产物下载组件 */
  DrawerSlot?: ComponentType<SpecialtyDrawerSlotProps>;
}
