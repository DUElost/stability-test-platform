"""ADR-0029 P2 — TestProject 对外 schema。

口径（F2）：对外一律 ``project_key``（URL / API / 日志 / 审计全链路），
数字 id 只留 DB 外键——本模块不暴露 ``id``。
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import List, Optional, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from backend.api.schemas.base import ORMBaseModel
from backend.api.schemas.project_log_profile import ProjectLogProfile

_PROJECT_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,62}$")

class ProjectOut(ORMBaseModel):
    project_key: str
    display_name: str
    jira_project_key: Optional[str] = None
    customer: Optional[str] = None
    # ADR-0029 v2.5 D12：platforms 派生（设备侧）；product_line/form_factor
    # 已删（判据：能改变某人的行为才值得存在——生产 5 行里 2 行 product_line
    # 是 customer 副本、1 行字符串 'None'；form_factor 除一个 TABLET 全 PHONE）
    platforms: List[str] = []
    status: str
    source: str = "USER"
    match_models: List[str] = []
    # ADR-0029 v2.7：PRODUCT 成员行（同机型运营商变体拆分，归属优先于 MODEL）
    match_products: List[str] = []
    # ADR-0067 D1（#4182 Phase 3）：受控白名单日志预设与单调递增版本号。
    log_profile: Optional[ProjectLogProfile] = None
    log_profile_version: int = 0
    created_at: datetime
    updated_at: datetime


class ProjectSummaryOut(ProjectOut):
    """列表卡片：项目行 + 设备数 / 在跑 Run 数聚合。"""

    device_count: int = 0
    running_run_count: int = 0


class SpecialtyOut(ORMBaseModel):
    """D6 专项字典行——Plan 编辑器下拉与列表分组用（#405 接线）。"""

    key: str
    display_name: str
    sort_order: int


class RecentProjectRunOut(ORMBaseModel):
    """详情页「最近结果」块的轻量行（明细列表走 plan-runs 接口带 project_key）。"""

    id: int
    status: str
    started_at: datetime
    ended_at: Optional[datetime] = None


class ProjectDetailOut(ProjectSummaryOut):
    """详情聚合：计数 + 最近 Run；设备 / Plan / Run 明细由前端带
    ``project_key`` 调对应列表接口（本项目不重复提供明细列表）。"""

    plan_count: int = 0
    total_run_count: int = 0
    recent_runs: List[RecentProjectRunOut] = []


class ProjectCreateIn(BaseModel):
    project_key: str = Field(min_length=1, max_length=64)
    display_name: str = Field(min_length=1, max_length=256)
    customer: Optional[str] = None
    jira_project_key: Optional[str] = None

    @field_validator("project_key")
    @classmethod
    def normalize_project_key(cls, value: str) -> str:
        key = value.strip()
        if not _PROJECT_KEY_RE.match(key):
            raise ValueError("project_key must match [A-Za-z0-9][A-Za-z0-9-]{0,62}")
        return key

    @field_validator("display_name")
    @classmethod
    def strip_display_name(cls, value: str) -> str:
        name = value.strip()
        if not name:
            raise ValueError("display_name must not be blank")
        return name

    @field_validator("jira_project_key")
    @classmethod
    def validate_jira_project_key(cls, value: Optional[str]) -> Optional[str]:
        """v2.5 D12：宽松校验——只挡空白与超长（生产值含中文/连字符，
        规范校验留详情页「未验证」标记与提单前探测）。"""
        if value is None:
            return None
        key = value.strip()
        if not key:
            return None
        if len(key) > 32:
            raise ValueError("jira_project_key must be at most 32 chars")
        if any(ch.isspace() for ch in key):
            raise ValueError("jira_project_key must not contain whitespace")
        return key


class ProjectUpdateIn(BaseModel):
    """Facet 修改入参——``project_key`` 改走独立 rename 端点（D2 复核）。

    未出现的字段不动；显式 ``null`` 清空可空 facet。

    #939：不可空列（display_name）显式 ``null`` 在 schema 层拒绝为 422——
    放行会在提交期 500；「未提供」语义不受影响（fields_set 判定）。
    长度上限与 DB 列对齐（display_name 256 / customer 64）。
    """

    display_name: Optional[str] = Field(default=None, max_length=256)
    customer: Optional[str] = Field(default=None, max_length=64)
    jira_project_key: Optional[str] = None
    log_profile: Optional[ProjectLogProfile] = None

    @model_validator(mode="after")
    def reject_explicit_null_on_nonnullable(self) -> "ProjectUpdateIn":
        if "display_name" in self.model_fields_set and self.display_name is None:
            raise ValueError("display_name cannot be null (NOT NULL column)")
        return self

    @field_validator("display_name")
    @classmethod
    def strip_display_name(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        name = value.strip()
        if not name:
            raise ValueError("display_name must not be blank")
        return name

    @field_validator("jira_project_key")
    @classmethod
    def validate_jira_project_key(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        key = value.strip()
        if not key:
            return None
        if len(key) > 32:
            raise ValueError("jira_project_key must be at most 32 chars")
        if any(ch.isspace() for ch in key):
            raise ValueError("jira_project_key must not contain whitespace")
        return key


class InventoryModelOut(ORMBaseModel):
    """一种 ``device.model`` 的 fleet 聚合。

    ``mapped_project_keys`` 只含人工 USER 项目（型号的活跃成员行）。
    SEED 回填标签不出现在此字段。
    """

    model: Optional[str] = None
    device_count: int
    platforms: List[str]
    mapped_project_keys: List[str] = []
    unassigned_device_count: int = 0


class InventorySummaryOut(ORMBaseModel):
    total_devices: int
    user_mapped_devices: int
    distinct_models: int
    unmapped_models: List[Optional[str]]
    # ADR-0029 P0：project_id IS NULL 口径（与 GET /devices?unassigned=true
    # 一致，区别于 inventory 的「非 USER 项目」宽口径）
    unassigned_devices: int = 0


class ProjectModelCoverageOut(ORMBaseModel):
    model: Optional[str] = None
    device_count: int
    platforms: List[str]


class ProjectMapIn(BaseModel):
    models: List[str] = Field(min_length=1)
    reassign_conflicts: bool = False
    # ADR-0029 v2.7：成员行类型。MODEL=按 ro.product.model 归一匹配；
    # PRODUCT=按 adb product 原值匹配（同机型运营商变体）。缺省 MODEL，
    # 既有调用不破。
    match_type: Literal["MODEL", "PRODUCT"] = "MODEL"


class ProjectMapConflictOut(BaseModel):
    device_id: int
    serial: str
    model: Optional[str] = None
    from_project_key: str


class ProjectMapPreviewOut(BaseModel):
    target_project_key: str
    models: List[str]
    will_assign: int
    already_in_target: int
    conflicts: List[ProjectMapConflictOut] = []
    unknown_models: List[str] = []


class ProjectRenameIn(BaseModel):
    """项目重命名入参（D2 复核：key 是用户指定标识，允许 admin 改名）。

    与 ProjectCreateIn 同格式校验；SEED 保留名在路由层拦截。
    """

    new_key: str = Field(min_length=1, max_length=64)

    @field_validator("new_key")
    @classmethod
    def normalize_new_key(cls, value: str) -> str:
        key = value.strip()
        if not _PROJECT_KEY_RE.match(key):
            raise ValueError("new_key must match [A-Za-z0-9][A-Za-z0-9-]{0,62}")
        return key


class ProjectMatrixSpecialtyColumnOut(BaseModel):
    """B16 W1-U4：项目覆盖矩阵的专项列定义（按规范顺序排列）。"""

    key: str
    display_name: str
    sort_order: int


class ProjectMatrixCellOut(BaseModel):
    """B16 W1-U4：``Build × 专项`` 矩阵中已存在根任务树的单元格摘要。"""

    specialty_key: str
    status: str
    latest_root_run_id: int
    latest_plan_id: int
    latest_plan_name: Optional[str] = None
    is_generic_plan: bool = False
    latest_started_at: datetime
    latest_ended_at: Optional[datetime] = None
    run_tree_count: int = 1
    latest_tree_node_count: int = 1
    latest_tree_device_count: int = 0
    build_versions: List[str] = Field(default_factory=list)


class ProjectMatrixBuildRowOut(BaseModel):
    """B16 W1-U4：矩阵按 Build 聚合行（显式区分单 Build、混 Build 与未上报 Build 桶）。"""

    build_key: str
    display_label: str
    bucket_kind: Literal["single", "mixed", "unknown"]
    build_versions: List[str] = Field(default_factory=list)
    latest_started_at: datetime
    run_tree_count: int = 0
    cells: List[ProjectMatrixCellOut] = Field(default_factory=list)


class ProjectCoverageMatrixOut(BaseModel):
    """B16 W1-U4：``GET /api/v1/projects/{project_key}/matrix`` 只读响应。"""

    project_key: str
    display_name: str
    specialties: List[ProjectMatrixSpecialtyColumnOut] = Field(default_factory=list)
    rows: List[ProjectMatrixBuildRowOut] = Field(default_factory=list)
    total_build_rows: int = 0
    total_root_trees: int = 0
    truncated: bool = False
