export { default } from './client';
export {
  ApiError,
  classifyApiError,
  loadErrorCopy,
  toApiError,
  unwrapApiResponse,
  registerAuthFailureHandler,
} from './client';
export { auth } from './auth';
export { hosts, scriptPresence, heartbeat, hotUpdate, agentInstall, flashPrereqs, hostCapabilities, fetchHostList, fetchAllHosts, coerceHostList } from './hosts';
export { jobs } from './jobs';
export { devices, fetchAllDevices, fetchAllDevicePages, type DeviceListFilters } from './devices';
export { projects, assignDevicesToProject } from './projects';
export { logs } from './logs';
export { pipeline } from './pipeline';
export { scripts } from './tools';
export { resourcePools } from './resourcePools';
export { networkSupply } from './networkSupply';
export { results, stats } from './analytics';
export { users, notifications, schedules, audit } from './management';
export { plans, fetchAllPlans, fetchAllPlanPages } from './plans';
export { planRuns } from './planRuns';
export { runs } from './runs';
export { suites } from './suites';
export { settings } from './settings';
export { aiAssistant } from './aiAssistant';
export { jiraHandoff } from './jiraHandoff';
export {
  v2Api,
  type V2OpenApiPaths,
  type V2SchemaComponents,
  type V2ObjectRole,
  type V2PresignUploadRequest,
  type V2PresignUploadOut,
  type V2CompleteUploadRequest,
  type V2CompleteUploadOut,
  type V2PresignDownloadQuery,
  type V2PresignDownloadOut,
  type V2InfraHealthOut,
  type V2HostPresenceOut,
  type V2AdmissionEvaluateOut,
} from './v2Client';

export type {
  Host, Device, Task, RunStep, TaskRun,
  RuntimeLogEntry, RuntimeLogQueryResponse, LogArtifact,
  RunRiskSummary, RunRiskAlert, RunReport, JiraDraft,
  JiraDraftListItem,
  JiraRunRecord,
  PipelineTemplate, AgentLogOut, User,
  RunsByStatus, TestTypeStat, RiskDistribution, RecentRun, ResultsSummary,
  IssueLedgerItem, IssueLedgerPage, IssueLedgerQueryParams,
  ActivityPoint, ActivityResponse,
  CompletionTrendPoint, CompletionTrendResponse, FileServerOverview, FileServerMetricPoint, FileServerNodeHistory,
  NotificationChannel, AlertRule, NotificationLog, NotificationLogsResponse, UnreadCountResponse,
  TaskSchedule, TaskScheduleCreatePayload, TaskScheduleUpdatePayload, ScheduleRunNowResult,
  PaginatedResponse,
  Project, ProjectSummary, ProjectDetail, RecentProjectRun,
  InventoryModel, InventorySummary, ProjectModelCoverage,
  ProjectCreateInput, ProjectMapPreview, ProjectMapConflict,
  ScriptEntry, ToolPackageVersion, ToolPackageFamily,
  PipelineStep, PipelinePhase, PipelinePatrol, PipelineDef,
  JobStatus, StepTrace, JobArtifactEntry,
  ResourcePool, ResourcePoolLoad, ResourcePoolCreatePayload,
  NetworkResourceType, NetworkEgressType, NetworkSessionStatus, NetworkSessionSource,
  NetworkSession, ManualNetworkEnablePayload, NetworkSessionAuditOverridePayload,
  NetworkSessionAuditOverrideResult,
  Plan, PlanStep, PlanStepCreate, PlanCreate, PlanUpdate,
  PlanRunStatus, PlanRunType, PlanRun, PlanRunCreate, PlanRunPreview,
  PlanRunListPage, PlanRunListStats,
  PlanJobInstance, PlanRunSummary, PlanSnapshot, PlanSnapshotStep,
  PlanRunAbortRequest, PlanRunAbortResult, PlanRunCapabilities,
  JobActionCapabilities, StructuredApiError, ApiErrorCapabilities,
  HostActiveJob,
  HostCapabilitySummary,
  HostCapabilityTargetState,
  HostCapabilityStatus,
  HostCapabilitiesMatrix,
  HostCapabilityOutcome,
  HostCapabilityPolicyPutPayload,
  HostCapabilitiesConvergePayload,
  HostCapabilityRollbackPayload,
  TestSuiteSummary,
  SystemSettings,
  AiMessageRole, AiMessageStatus, AiActionStatus,
  AiAssistantConfig, AiAssistantConfigUpdate, AiConnectionTestResult,
  AiChatSession, AiToolCallInfo, AiChatMessageMeta, AiChatMessage,
  AiAssistantAction, AiActionLogEntry,
  ScriptPresenceState, ScriptPresenceCounts, ScriptPresenceItem,
  HostScriptPresence, ScriptPresenceSummary, ScriptPresenceRefreshResult,
  HandoffPreflightIn, HandoffPreflightOut, HandoffBundleCreateIn,
  HandoffBundleOut, HandoffBundleSummaryOut, HandoffBuildBundleOut,
  HandoffGatesOut, HandoffUnboundRowOut, HandoffArtifactKind, HandoffBundleStatus,
} from './types';

import { auth } from './auth';
import { hosts, scriptPresence, heartbeat, hotUpdate, agentInstall, flashPrereqs, hostCapabilities } from './hosts';
import { jobs } from './jobs';
import { devices } from './devices';
import { projects, assignDevicesToProject } from './projects';
import { logs } from './logs';
import { pipeline } from './pipeline';
import { scripts } from './tools';
import { resourcePools } from './resourcePools';
import { networkSupply } from './networkSupply';
import { results, stats } from './analytics';
import { users, notifications, schedules, audit } from './management';
import { plans } from './plans';
import { planRuns } from './planRuns';
import { runs } from './runs';
import { suites } from './suites';
import { settings } from './settings';
import { aiAssistant } from './aiAssistant';
import { jiraHandoff } from './jiraHandoff';
import { v2Api } from './v2Client';

export const api = {
  auth,
  hosts,
  scriptPresence,
  jobs,
  heartbeat,
  hotUpdate,
  agentInstall,
  flashPrereqs,
  hostCapabilities,
  devices,
  projects,
  assignDevicesToProject,
  logs,
  pipeline,
  results,
  stats,
  users,
  notifications,
  schedules,
  audit,
  scripts,
  resourcePools,
  networkSupply,
  plans,
  planRuns,
  runs,
  suites,
  settings,
  aiAssistant,
  jiraHandoff,
  v2: v2Api,
};
