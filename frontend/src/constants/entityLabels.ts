/**
 * 全站界面实体与导航文案单一真源（Batch B19 / W2-U1）。
 *
 * 对齐 `docs/design/05-data-model.md` 界面术语对照表与
 * `docs/design/2026-12-07-domain-and-frontend-ia-redesign.md` §3.1 4 组 12 页导航：
 * 侧栏、`RouteTitle`、页头与跨页面包屑共用此表，避免同一概念多处命名漂移。
 */

export const NAV_GROUP_LABELS = {
  overviewAndProjects: '概览与项目',
  testAndExecution: '测试与执行',
  analyticsAndReports: '分析报告',
  resourceManagement: '资源管理',
} as const;

export const ENTITY_LABELS = {
  aiAssistant: 'AI 助手',
  dashboard: '运行概览',
  project: '项目管理',
  plan: '测试方案',
  planExecute: '发起测试',
  planRun: '专项任务',
  job: '单机作业',
  schedule: '定时调度',
  issueTracker: '结果与问题',
  resultsOverview: '结果概览',
  device: '物理设备',
  host: '主机集群',
  script: '脚本库',
  testSuite: '用例套件',
  networkSupply: '网络供给',
  fileServer: '文件服务器',
} as const;

export const ROUTE_DETAIL_TITLES = {
  jobReport: '单机作业报告',
  planRunLogs: '专项任务日志',
  planRunDetail: '专项任务详情',
  planEdit: '测试方案编辑',
  testSuiteDetail: '用例套件详情',
  projectDetail: '项目详情',
  assistantApprovals: 'AI 助手审批',
  assistantSettings: 'AI 助手设置',
  changePassword: '修改密码',
  users: '用户管理',
  notifications: '通知管理',
  audit: '审计日志',
  settings: '系统设置',
  login: '登录',
  register: '注册',
} as const;
