"""首次分区模式写入（ADR-0062 v1.2 D3 第 1 条、D13；#3800 §2.1 第 1 项；#4043）。

「运行模式」的作用域是**实际 PlanRun × 平台**，而决定它的地方只有本模块的
:func:`fixate_partition_mode`。控制面必须在该分区**第一个受运行模式影响的动作之前**调用它
（D3 第 1 条）：判定结果一旦落库就永久固定，之后的所有入口只读这条记录分流（D13 第 2 条），
不再各自问「开关现在是开还是关」。

判据（Owner 裁定 6975368043 + #3800 §2.1 第 1 项）：

1. 只有 MTK 分区可以是「先去重」（D13 第 3 条）。其它平台**不写记录**，由消费方按 D13 第 2 条
   读作「现行」——顺带避免给展锐分区凭空造一条 CURRENT 记录。
2. 已有记录 → 原样返回，永不改写。已固定 DEDUP_FIRST 的分区在运行中失去 Agent 能力时同样
   不回退（记缺口与补充轮恢复属 #4044）。
3. 阶段二开关默认关闭；关闭开关只阻止**之后**的入场（D13 第 5 条），不影响已固定分区的回执、
   读取、下载与回收。
4. Owner 白名单按**实际 PlanRun id** 指定，**不按 Plan 扩展**：同一 Plan 的兄弟 run 各自判定。
5. 白名单命中后仍要核验该分区**全部**预期 MTK host 的能力证据。证据只有**一个**来源：
   #4044 的 :func:`backend.services.agent_capabilities.partition_capability_evidence`
   （当前心跳显式上报的 ``scan_round_v1``，期望 host 集合与影子下发守卫的 ``_expected_units``
   同源，逐台原因码同一套）——本模块**不**再自行派生 host 集合，也不保留任何制品摘要
   （digest）过渡判据。任一未证实 → **硬阻断**：不写 ``DEDUP_FIRST``。能力是瞬时事实（一次
   心跳抖动、一次 Agent 回退），不能据此把 run 永久锁死在旧链上，因此阻断本身**不写记录**；
   期间消费方按 D13 第 2 条走现行，旧链若真的发生副作用，下一次入场会按第 6 条固化为 CURRENT。
   **空期望集按 fail-closed 处理**：``partition_capability_evidence`` 对空期望集给出
   ``admitted=True``（它不替调用方判断「无 host 可扫」是否异常），而本单要的恰是那个判断——
   没有任何可核验的 host 就等于能力不可证明，因此**不得**写入 ``DEDUP_FIRST``，本次入场以
   :data:`REASON_NO_EXPECTED_HOSTS` 不固化，并由入口按「候选等待」停住本分区动作。
6. 写 ``DEDUP_FIRST`` 前必须确认旧链还没在本分区留下事实（在途旧 run 沿用 D13）。判定信号是
   旧链**专有且可归因到本分区**的库内痕迹：本分区（MTK，或归属无法确认）的 scan/merge 报表
   产物、含 MTK 的 ``run_context.merge_platforms``，以及候选旧链扫描下发之前由
   :func:`mark_legacy_scan_dispatched` 写下的 ``legacy_scan_dispatch`` 痕迹段。发现任一信号 →
   固化为 CURRENT 并记原因，绝不两套链混跑。「归属不可确认」按 MTK 计（fail-closed）：路径段
   缺失时宁可拒绝入场，也不把可能的旧链 MTK 产物当作与本分区无关；展锐产物（路径含
   ``/unisoc/``）与纯展锐的 merge 记录都不算本分区副作用——否则混合试点会被展锐侧的正常动作
   打回旧链，违反裁决第 2 项「同一 Run 的现行展锐分区继续处理」。

**落库范围**（D13 第 2 条：不得因开关当前值的回读改写没有记录的存量分区）：

- 获批（白名单命中）的分区：无论最终是 ``DEDUP_FIRST`` 还是被拒的 ``CURRENT``，都在第一个受
  影响动作处落库——被拒原因（旧链已有副作用、阶段一未开）必须留下决定，之后该 run 继续在或
  离开白名单都不会翻转它。
- 未获批 / 开关关闭的分区：**只有**影子轮入口（``record_current_fallback=True``）写 CURRENT。
  这不是「按开关值改写历史」，而是主干既有行为：#3875 的影子 settled 出口把
  ``shadow_settled_at`` 记在 ``partition_mode`` 行上，取消这次写入会让已观察分区失去影子终态、
  每个检查周期重复处理。其余入口（scan/upload/merge/extract）在这种情况下不落库，消费方继续
  按 D13 第 2 条解释为现行。

并发与幂等：首写在 ``plan_run`` 行锁（与影子轮同口径：先 PlanRun，再按 round_no 锁
``scan_round``）内完成，落库走 ``uq_partition_mode_run_platform`` 的 ON CONFLICT DO NOTHING 再
回读。同一分区并发入场只留下**一条**记录，任务重试与进程重建读到同一决定。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Optional
from typing import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.database import SessionLocal
from backend.core.dedup_platform import (
    DEDUP_PLATFORMS,
    DEDUP_PLATFORM_MTK,
    DEDUP_PLATFORM_UNISOC,
)
from backend.core.settings.scheduler import SchedulerSettings, get_scheduler_settings
from backend.models.plan_run import PlanRun
from backend.models.plan_run_artifact import PlanRunArtifact
from backend.services import issue_fact_store as facts
from backend.services.agent_capabilities import partition_capability_evidence
from backend.services.plan_run_context import write_run_context_section
from backend.services.partition_scope import (
    current_platforms,
    normalize_platform,
    run_platforms,
)

logger = logging.getLogger(__name__)

SUPPORTED_DEDUP_FIRST_PLATFORMS = frozenset({
    DEDUP_PLATFORM_MTK,
    DEDUP_PLATFORM_UNISOC,
})

# ── 入口标识（写进日志，供「哪个入口先固化了模式」可核对）──
ENTRY_SHADOW_SWEEP = "shadow_scan_rounds._advance_run"
ENTRY_SHADOW_PREPARE = "shadow_scan_rounds.prepare_shadow_scan"
ENTRY_SCAN_TASK = "saq_tasks.scan_task"
ENTRY_UPLOAD_TASK = "saq_tasks.upload_task"
ENTRY_MERGE = "dedup_scan.merge"
ENTRY_EXTRACT = "dedup_extract.extract"
ENTRY_MERGE_ROUTE = "dedup.trigger_merge_route"

# ── 决定原因码 ──
REASON_ALREADY_RECORDED = "already_recorded"
REASON_NON_MTK_PARTITION = "non_mtk_partition"
REASON_UNSUPPORTED_PARTITION = "unsupported_partition"
REASON_PLAN_RUN_MISSING = "plan_run_missing"
REASON_SWITCH_DISABLED = "dedup_first_switch_disabled"
REASON_NOT_WHITELISTED = "not_in_owner_whitelist"
REASON_BELOW_ROLLOUT_FLOOR = "below_rollout_min_plan_run_id"
REASON_PHASE_ONE_DISABLED = "shadow_phase_disabled"
REASON_NO_EXPECTED_HOSTS = "no_expected_mtk_hosts"
#: 与 #4044 影子侧（``shadow_scan_rounds`` 的 coverage ``reason``）逐字同值：入场被挡与
#: 发送被拒必须是同一个原因码，否则台账里会出现两套「能力未证实」的写法。
REASON_CAPABILITY_UNVERIFIED = "capability_unverified"
REASON_OLD_CHAIN_EFFECTS = "old_chain_side_effects"
REASON_OWNER_ADMITTED = "owner_admitted"

#: 白名单候选在「旧链扫描已下发或正在执行」时留下的库内痕迹段（#4043 规划裁决第 1 项）。
#: 只给**未固化且在白名单里**的候选写：非候选分区永远不可能被准入，写它只是无谓的 churn；
#: 而候选一旦有了这条痕迹，后续入场必须按「已进入现行链」处理，即使报表还没登记。
LEGACY_SCAN_DISPATCH_SECTION = "legacy_scan_dispatch"

#: 旧链在 run_context 里留下的段。**只有能归因到本分区的段才算失格证据**（规划裁决第 1、2 项
#: 的合取）：混合运行的展锐现行侧本来就会写 run 级段，把它们一律当作「MTK 已进入现行链」会把
#: 每个混合试点在第一次上传后就打回旧链，与「同一 Run 的现行展锐分区继续处理」直接冲突。
#: 因此这里只保留能按平台归因的 ``merge_platforms``；``upload_mark`` / ``archive`` / ``extract``
#: 不需要单独判定——它们成立的前提就是已有报表登记（extract 无 merge 产物直接返回 -1，
#: marked>0 的前提是本轮有可上传的事件目录），那条证据已经在报表产物里覆盖。
_OLD_CHAIN_PLATFORM_AWARE_SECTIONS = ("merge_platforms",)
#: 候选旧链扫描已下发/在途的专用痕迹段（本单新增，见 :func:`mark_legacy_scan_dispatched`）。
_OLD_CHAIN_RUN_LEVEL_SECTIONS = (LEGACY_SCAN_DISPATCH_SECTION,)
#: 旧链按 PlanRun 产物登记的报表类型（与 D10 的既有报表入口同源）。
_OLD_CHAIN_REPORT_ARTIFACT_TYPES = ("scan_result_xls", "merge_result_xls")


@dataclass(frozen=True)
class PartitionModeDecision:
    """一次准入判定。``mode=None`` 表示**本次不固化**（条件瞬时成立，留待下一次入场）。"""

    mode: Optional[str]
    reason: str
    detail: Mapping[str, Any] = field(default_factory=dict)

    @property
    def defers(self) -> bool:
        return self.mode is None


@dataclass(frozen=True)
class PartitionAction:
    """入口在分流前要拿到的完整结论：模式 + 该分区是否处于「候选等待能力证据」。

    ``mode`` 是已提交（或本次刚提交）的模式；``None`` 表示库里仍没有记录。
    ``held=True`` 只在**白名单候选**等待能力证据时成立：该分区此刻既不能走新链，也不能被旧链
    消费（规划裁决第 2 项），入口必须跳过本分区的动作，而不是按「无记录=现行」继续。
    ``held=False`` 且 ``mode=None`` 就是裁决要求区分的第二种形态：存量 / 未获批 / 开关关闭，
    消费方继续按 D13 第 2 条读作现行，行为与改动前一致。
    """

    mode: Optional[str]
    held: bool
    reason: str
    detail: Mapping[str, Any] = field(default_factory=dict)

    @property
    def dedup_first(self) -> bool:
        return self.mode == facts.PARTITION_MODE_DEDUP_FIRST

    @property
    def legacy_allowed(self) -> bool:
        """旧链（现行）动作是否可以作用于本分区。"""
        return not self.held and self.mode != facts.PARTITION_MODE_DEDUP_FIRST


def _partition_report_artifact_count(
    db: Session, plan_run_id: int, *, platform: str = DEDUP_PLATFORM_MTK,
) -> int:
    """本分区可确认或无法确认归属的旧链报表产物数（跨平台严格隔离）。"""
    scope = normalize_platform(platform)
    rows = db.execute(
        select(PlanRunArtifact.storage_uri).where(
            PlanRunArtifact.plan_run_id == plan_run_id,
            PlanRunArtifact.artifact_type.in_(_OLD_CHAIN_REPORT_ARTIFACT_TYPES),
        )
    ).scalars()
    count = 0
    for uri in rows:
        norm = (uri or "").replace("\\", "/").lower()
        is_unisoc = f"/{DEDUP_PLATFORM_UNISOC}/" in norm
        if scope == DEDUP_PLATFORM_UNISOC:
            if is_unisoc:
                count += 1
        else:
            if not is_unisoc:
                count += 1
    return count


def _legacy_dispatch_matches_platform(section_value: Any, scope: str) -> bool:
    if isinstance(section_value, dict):
        by_plat = section_value.get("platforms")
        if isinstance(by_plat, dict):
            return scope in {normalize_platform(k) for k in by_plat}
        recorded_plat = normalize_platform(section_value.get("platform"))
        if recorded_plat:
            return recorded_plat == scope
    return scope == DEDUP_PLATFORM_MTK


def _old_chain_context_sections(
    db: Session, plan_run_id: int, *, platform: str = DEDUP_PLATFORM_MTK,
) -> list[str]:
    """返回能**归因到本分区**的旧链 run_context 痕迹段名（跨平台隔离）。"""
    scope = normalize_platform(platform)
    run = db.get(PlanRun, plan_run_id)
    context = getattr(run, "run_context", None) if run is not None else None
    if not isinstance(context, dict):
        return []
    sections: list[str] = []
    for section in _OLD_CHAIN_RUN_LEVEL_SECTIONS:
        if section in context and _legacy_dispatch_matches_platform(context.get(section), scope):
            sections.append(section)
    for section in _OLD_CHAIN_PLATFORM_AWARE_SECTIONS:
        value = context.get(section)
        platforms = value.get("platforms") if isinstance(value, dict) else None
        if not isinstance(platforms, dict):
            continue
        names = {normalize_platform(key) for key in platforms}
        if scope == DEDUP_PLATFORM_UNISOC:
            if DEDUP_PLATFORM_UNISOC in names:
                sections.append(section)
        elif DEDUP_PLATFORM_MTK in names or not (names & set(DEDUP_PLATFORMS)):
            sections.append(section)
    return sections


def old_chain_effects(
    db: Session, plan_run_id: int, *, platform: str = DEDUP_PLATFORM_MTK,
) -> dict[str, Any]:
    """旧链在本分区已留下的库内痕迹；空 dict 表示还没有任何副作用发生过。"""
    scope = normalize_platform(platform)
    artifacts = _partition_report_artifact_count(db, plan_run_id, platform=scope)
    sections = _old_chain_context_sections(db, plan_run_id, platform=scope)
    effects: dict[str, Any] = {}
    if artifacts:
        key = "mtk_report_artifacts" if scope == DEDUP_PLATFORM_MTK else f"{scope}_report_artifacts"
        effects[key] = artifacts
    if sections:
        effects["run_context_sections"] = sections
    if LEGACY_SCAN_DISPATCH_SECTION in sections:
        # 单独报出来：这是「已下发 / 正在执行但报表还没登记」的痕迹（规划裁决第 1 项），
        # 与既有报表产物不同，它不需要等 scan 结果落库就能否定准入。
        effects["legacy_scan_dispatched"] = True
    return effects


def is_dedup_candidate(db: Session, plan_run_id: int, *, platform: str,
                       settings: Optional[SchedulerSettings] = None) -> bool:
    """该分区是不是获批的准入候选（受支持平台 + 对应平台开关开启 + 命中白名单或全量切量下界）。

    候选与非候选的区别决定「无模式记录」怎么解释：候选 = 等待能力证据，必须停住本分区动作；
    非候选 = 存量/未获批/开关关闭，继续按 D13 第 2 条读作现行。
    """
    scope = normalize_platform(platform)
    if scope not in SUPPORTED_DEDUP_FIRST_PLATFORMS:
        return False
    conf = settings or get_scheduler_settings()
    if not conf.is_dedup_first_enabled(scope) or not conf.stp_scan_round_shadow_enabled:
        return False
    return conf.is_dedup_first_run_approved(int(plan_run_id), platform=scope)


def mark_legacy_scan_dispatched(
    plan_run_id: int,
    *,
    entrypoint: str,
    host_ids: Sequence[str] = (),
    platform: str = DEDUP_PLATFORM_MTK,
    settings: Optional[SchedulerSettings] = None,
) -> bool:
    """在下发旧链扫描**之前**把「本候选分区的旧扫描已下发/在途」写成库内事实。

    只在候选且尚未固化时写：非候选分区不可能被翻转成 ``DEDUP_FIRST``，写它毫无意义；候选一旦
    有这条痕迹，任何后续入场都必须按「已进入现行链」固化为 ``CURRENT``，即使报表还没登记
    （规划裁决第 1 项）。单独事务 + 立即提交，避免「先发扫描、后记痕迹」的窗口。
    """
    scope = normalize_platform(platform)
    db = SessionLocal()
    try:
        if not is_dedup_candidate(db, plan_run_id, platform=scope, settings=settings):
            return False
        if _recorded_mode(db, plan_run_id, scope) is not None:
            return False
        entry = {
            "platform": scope,
            "dispatched_at": datetime.now(timezone.utc).isoformat(),
            "entrypoint": entrypoint,
            "hosts": sorted({str(host) for host in host_ids if host}),
        }
        run = db.get(PlanRun, int(plan_run_id))
        existing_ctx = getattr(run, "run_context", None) if run is not None else None
        existing_sec = (
            existing_ctx.get(LEGACY_SCAN_DISPATCH_SECTION)
            if isinstance(existing_ctx, dict)
            else None
        )
        payload: dict[str, Any] = dict(entry)
        if isinstance(existing_sec, dict):
            existing_platforms = existing_sec.get("platforms")
            merged: dict[str, Any] = {}
            if isinstance(existing_platforms, dict):
                merged.update(existing_platforms)
            elif existing_sec.get("platform"):
                prev_plat = normalize_platform(existing_sec.get("platform"))
                if prev_plat:
                    merged[prev_plat] = dict(existing_sec)
            if merged and set(merged) != {scope}:
                merged[scope] = entry
                payload = {"platform": scope, "platforms": merged, **entry}
        written = write_run_context_section(
            db, int(plan_run_id), LEGACY_SCAN_DISPATCH_SECTION, payload,
        )
        return bool(written)
    finally:
        db.close()


def other_current_partitions(
    plan_run_id: int,
    *,
    exclude_platforms: Sequence[str] | frozenset[str] | set[str] | None = None,
) -> set[str]:
    """除指定平台外、仍需旧链（现行）服务的平台集合（默认排除 MTK 保持兼容）。"""
    excluded = (
        {normalize_platform(p) for p in exclude_platforms if p}
        if exclude_platforms is not None
        else {DEDUP_PLATFORM_MTK}
    )
    db = SessionLocal()
    try:
        return set(current_platforms(db, int(plan_run_id))) - excluded
    finally:
        db.close()


def _recorded_mode(db: Session, plan_run_id: int, platform: str):
    """分区已记录的模式（只读既有事实，不做任何写入）。"""
    return facts.get_partition_mode(db, plan_run_id=plan_run_id, platform=platform)


def decide_partition_mode(
    db: Session,
    plan_run_id: int,
    *,
    platform: str = DEDUP_PLATFORM_MTK,
    settings: Optional[SchedulerSettings] = None,
    record_current_fallback: bool = False,
) -> PartitionModeDecision:
    """**只判定、不落库**：给出该分区应有的模式与原因。

    ``record_current_fallback=True`` 只用于影子轮入口（保留 #3875 settled 记账所需的 CURRENT
    行）；其余入口对未获批分区不写记录。已固定分区永远返回它自己的模式，因此本函数同时是
    「开关翻转后仍按既有模式处理回执 / 读取 / 下载 / 回收」这条判据的读接口。
    """
    scope = normalize_platform(platform)
    recorded = _recorded_mode(db, plan_run_id, scope)
    if recorded is not None:
        return PartitionModeDecision(recorded.mode, REASON_ALREADY_RECORDED, {"platform": scope})
    if scope not in SUPPORTED_DEDUP_FIRST_PLATFORMS:
        return PartitionModeDecision(None, REASON_UNSUPPORTED_PARTITION, {"platform": scope})
    if db.get(PlanRun, plan_run_id) is None:
        return PartitionModeDecision(None, REASON_PLAN_RUN_MISSING, {"platform": scope})

    conf = settings or get_scheduler_settings()
    if not conf.is_dedup_first_enabled(scope):
        return PartitionModeDecision(
            facts.PARTITION_MODE_CURRENT if record_current_fallback else None,
            REASON_SWITCH_DISABLED,
            {"platform": scope},
        )
    if scope == DEDUP_PLATFORM_UNISOC:
        whitelist = conf.dedup_first_unisoc_plan_run_whitelist
        all_runs = conf.stp_dedup_first_unisoc_all_runs
        min_run_id = conf.stp_dedup_first_unisoc_min_plan_run_id
        rollout_source = "unisoc_all_runs"
    else:
        whitelist = conf.dedup_first_plan_run_whitelist
        all_runs = conf.stp_dedup_first_mtk_all_runs
        min_run_id = conf.stp_dedup_first_min_plan_run_id
        rollout_source = "mtk_all_runs"
    in_whitelist = int(plan_run_id) in whitelist
    in_rollout = bool(all_runs and min_run_id > 0 and int(plan_run_id) >= min_run_id)
    if not in_whitelist and not in_rollout:
        if all_runs:
            return PartitionModeDecision(
                facts.PARTITION_MODE_CURRENT if record_current_fallback else None,
                REASON_BELOW_ROLLOUT_FLOOR,
                {
                    "platform": scope,
                    "min_plan_run_id": min_run_id,
                    "whitelist": sorted(whitelist),
                },
            )
        return PartitionModeDecision(
            facts.PARTITION_MODE_CURRENT if record_current_fallback else None,
            REASON_NOT_WHITELISTED,
            {"platform": scope, "whitelist": sorted(whitelist)},
        )
    if not conf.stp_scan_round_shadow_enabled:
        # 获批分区在阶段一未开时也必须落库为 CURRENT：这是 Owner 点名 run 的拒绝记录。
        return PartitionModeDecision(
            facts.PARTITION_MODE_CURRENT, REASON_PHASE_ONE_DISABLED, {"platform": scope},
        )

    # 顺序有意义：**先判旧链是否已经动手，再判能力**。
    effects = old_chain_effects(db, plan_run_id, platform=scope)
    if effects:
        return PartitionModeDecision(
            facts.PARTITION_MODE_CURRENT, REASON_OLD_CHAIN_EFFECTS,
            {"platform": scope, **effects},
        )

    evidence = partition_capability_evidence(db, plan_run_id=int(plan_run_id), platform=scope)
    hosts = sorted(item.host_id for item in evidence.hosts)
    if not hosts:
        return PartitionModeDecision(
            None, REASON_NO_EXPECTED_HOSTS,
            {"platform": scope, "expected_hosts": [], "capability_evidence": evidence.as_dict()},
        )
    rejected = sorted(item.host_id for item in evidence.unverified)
    if rejected:
        logger.info(
            "partition_capability_unverified plan_run=%d platform=%s reasons=%s",
            plan_run_id, scope,
            ",".join(f"{item.host_id}:{item.reason}" for item in evidence.unverified),
        )
        return PartitionModeDecision(
            None,
            REASON_CAPABILITY_UNVERIFIED,
            {
                "platform": scope,
                "unverified_hosts": rejected,
                "reasons": {item.host_id: item.reason for item in evidence.unverified},
                "expected_hosts": hosts,
                "capability_evidence": evidence.as_dict(),
            },
        )
    return PartitionModeDecision(
        facts.PARTITION_MODE_DEDUP_FIRST, REASON_OWNER_ADMITTED,
        {
            "platform": scope, "expected_hosts": hosts,
            "admission_source": "whitelist" if in_whitelist else rollout_source,
            "capability_evidence": evidence.as_dict(),
        },
    )


def fixate_partition_mode(
    db: Session,
    plan_run_id: int,
    *,
    entrypoint: str,
    platform: str = DEDUP_PLATFORM_MTK,
    settings: Optional[SchedulerSettings] = None,
    record_current_fallback: bool = False,
) -> Optional[str]:
    """在分区第一个受模式影响的动作前固化模式，返回该分区**已提交**的模式。

    ``None`` 表示本次没有可固化的决定（非 MTK、run 不存在、能力未证实、期望集为空，或未获批
    且调用方不需要 CURRENT 兜底记录）：调用方继续按「无模式记录」处理，消费侧读作现行。
    """
    scope = normalize_platform(platform)
    locked = db.execute(
        select(PlanRun).where(PlanRun.id == plan_run_id).with_for_update()
    ).scalar_one_or_none()
    if locked is None:
        _log_decision(plan_run_id, scope, None, REASON_PLAN_RUN_MISSING, entrypoint, {})
        return None

    decision = decide_partition_mode(
        db, plan_run_id, platform=scope, settings=settings,
        record_current_fallback=record_current_fallback,
    )
    if decision.mode is None:
        _log_decision(plan_run_id, scope, None, decision.reason, entrypoint, decision.detail)
        return None

    row, created = facts.insert_partition_mode_if_absent(
        db, plan_run_id=plan_run_id, platform=scope, mode=decision.mode,
    )
    _log_decision(
        plan_run_id, scope, row.mode,
        decision.reason if created else REASON_ALREADY_RECORDED,
        entrypoint, decision.detail,
    )
    return row.mode


def partition_action(
    db: Session,
    plan_run_id: int,
    *,
    entrypoint: str,
    platform: str = DEDUP_PLATFORM_MTK,
    settings: Optional[SchedulerSettings] = None,
    record_current_fallback: bool = False,
) -> PartitionAction:
    """入口在分流前必须消费的结论：模式（可能刚提交）+ 该分区是否被候选等待挡住。

    :func:`fixate_partition_mode` 只返回模式，调用方拿到 ``None`` 时分不清「存量按现行」与
    「候选等待能力证据」——规划裁决第 2 项要求二者行为不同，故入口改用本函数。
    """
    scope = normalize_platform(platform)
    locked = db.execute(
        select(PlanRun).where(PlanRun.id == plan_run_id).with_for_update()
    ).scalar_one_or_none()
    if locked is None:
        return PartitionAction(None, False, REASON_PLAN_RUN_MISSING, {"platform": scope})

    decision = decide_partition_mode(
        db, plan_run_id, platform=scope, settings=settings,
        record_current_fallback=record_current_fallback,
    )
    if decision.mode is None:
        candidate = is_dedup_candidate(db, plan_run_id, platform=scope, settings=settings)
        held = candidate and decision.reason in (
            REASON_CAPABILITY_UNVERIFIED, REASON_NO_EXPECTED_HOSTS,
        )
        _log_action(plan_run_id, scope, None, held, decision, entrypoint)
        return PartitionAction(None, held, decision.reason, decision.detail)

    row, created = facts.insert_partition_mode_if_absent(
        db, plan_run_id=plan_run_id, platform=scope, mode=decision.mode,
    )
    reason = decision.reason if created else REASON_ALREADY_RECORDED
    _log_action(plan_run_id, scope, row.mode, False, decision, entrypoint, created=created)
    return PartitionAction(row.mode, False, reason, decision.detail)


def fixate_partition_mode_at_entry(
    plan_run_id: int,
    *,
    entrypoint: str,
    platform: str = DEDUP_PLATFORM_MTK,
    settings: Optional[SchedulerSettings] = None,
    record_current_fallback: bool = False,
) -> Optional[str]:
    """自开会话的入口版：任务 / 服务入口在动作前把决定**独立提交**。

    单独一个短事务并立即 commit，保证「模式已提交」先于分流；不把决定绑在调用方的事务里，
    调用方后续失败也不会让已提交的模式回滚成未固化状态。
    """
    return partition_action_at_entry(
        plan_run_id, entrypoint=entrypoint, platform=platform, settings=settings,
        record_current_fallback=record_current_fallback,
    ).mode


def partition_action_at_entry(
    plan_run_id: int,
    *,
    entrypoint: str,
    platform: str = DEDUP_PLATFORM_MTK,
    settings: Optional[SchedulerSettings] = None,
    record_current_fallback: bool = False,
) -> PartitionAction:
    """:func:`partition_action` 的自开会话版本（短事务 + 立即提交）。"""
    db = SessionLocal()
    try:
        action = partition_action(
            db, plan_run_id, platform=platform, entrypoint=entrypoint, settings=settings,
            record_current_fallback=record_current_fallback,
        )
        db.commit()
        return action
    except Exception:
        db.rollback()
        logger.exception(
            "partition_mode_admission_failed plan_run=%s platform=%s entrypoint=%s",
            plan_run_id, normalize_platform(platform), entrypoint,
        )
        raise
    finally:
        db.close()


def partition_actions_at_entry(
    plan_run_id: int,
    *,
    entrypoint: str,
    platforms: Sequence[str] | None = None,
    settings: Optional[SchedulerSettings] = None,
    record_current_fallback: bool = False,
) -> dict[str, PartitionAction]:
    """一次短事务为本运行涉及的所有受支持平台独立完成准入判定与固化（双平台隔离）。"""
    db = SessionLocal()
    try:
        if platforms is not None:
            targets = sorted({
                normalize_platform(p)
                for p in platforms
                if normalize_platform(p) in SUPPORTED_DEDUP_FIRST_PLATFORMS
            })
        else:
            targets = sorted(
                p for p in run_platforms(db, int(plan_run_id))
                if p in SUPPORTED_DEDUP_FIRST_PLATFORMS
            )
            if not targets:
                targets = [DEDUP_PLATFORM_MTK]
        results = {
            platform: partition_action(
                db,
                plan_run_id,
                platform=platform,
                entrypoint=entrypoint,
                settings=settings,
                record_current_fallback=record_current_fallback,
            )
            for platform in targets
        }
        db.commit()
        return results
    except Exception:
        db.rollback()
        logger.exception(
            "partition_mode_admission_batch_failed plan_run=%s entrypoint=%s",
            plan_run_id, entrypoint,
        )
        raise
    finally:
        db.close()


def _log_decision(
    plan_run_id: int,
    platform: str,
    mode: Optional[str],
    reason: str,
    entrypoint: str,
    detail: Mapping[str, Any],
) -> None:
    """决定必须可从日志回溯：哪个入口、什么模式、因为什么（或为什么没写）。"""
    unverified = detail.get("unverified_hosts") if isinstance(detail, Mapping) else None
    if reason == REASON_CAPABILITY_UNVERIFIED:
        logger.warning(
            "dedup_first_entry_blocked plan_run=%s platform=%s reason=%s entrypoint=%s "
            "unverified_hosts=%s",
            plan_run_id, platform, reason, entrypoint, ",".join(unverified or []),
        )
        return
    if reason == REASON_OLD_CHAIN_EFFECTS:
        logger.warning(
            "dedup_first_admission_denied plan_run=%s platform=%s reason=%s entrypoint=%s "
            "mtk_report_artifacts=%s run_context_sections=%s",
            plan_run_id, platform, reason, entrypoint,
            detail.get("mtk_report_artifacts", 0),
            ",".join(detail.get("run_context_sections", []) or []),
        )
        return
    logger.info(
        "partition_mode_fixated plan_run=%s platform=%s mode=%s reason=%s entrypoint=%s",
        plan_run_id, platform, mode or "-", reason, entrypoint,
    )


def _log_action(
    plan_run_id: int,
    platform: str,
    mode: Optional[str],
    held: bool,
    decision: PartitionModeDecision,
    entrypoint: str,
    *,
    created: bool = True,
) -> None:
    """把「本分区这次能做什么」写成可核对的日志：固化、等待能力、还是按现行读取。

    候选等待（held）与存量按现行（mode=None、held=False）必须在日志里可区分——二者在库里
    都是「没有模式记录」，但入口行为不同（规划裁决第 2 项）。
    """
    if held:
        logger.warning(
            "partition_action_held plan_run=%s platform=%s reason=%s entrypoint=%s "
            "unverified_hosts=%s",
            plan_run_id, platform, decision.reason, entrypoint,
            ",".join(decision.detail.get("unverified_hosts", []) or []),
        )
        return
    if mode is None:
        logger.info(
            "partition_action_legacy plan_run=%s platform=%s mode=- held=false reason=%s "
            "entrypoint=%s",
            plan_run_id, platform, decision.reason, entrypoint,
        )
        return
    _log_decision(
        plan_run_id, platform, mode,
        decision.reason if created else REASON_ALREADY_RECORDED, entrypoint, decision.detail,
    )


__all__ = [
    "LEGACY_SCAN_DISPATCH_SECTION",
    "ENTRY_EXTRACT",
    "ENTRY_MERGE",
    "ENTRY_SCAN_TASK",
    "ENTRY_SHADOW_PREPARE",
    "ENTRY_SHADOW_SWEEP",
    "ENTRY_UPLOAD_TASK",
    "PartitionModeDecision",
    "PartitionAction",
    "REASON_ALREADY_RECORDED",
    "REASON_CAPABILITY_UNVERIFIED",
    "REASON_NOT_WHITELISTED",
    "REASON_OLD_CHAIN_EFFECTS",
    "REASON_OWNER_ADMITTED",
    "REASON_PHASE_ONE_DISABLED",
    "REASON_PLAN_RUN_MISSING",
    "REASON_SWITCH_DISABLED",
    "REASON_UNSUPPORTED_PARTITION",
    "SUPPORTED_DEDUP_FIRST_PLATFORMS",
    "decide_partition_mode",
    "is_dedup_candidate",
    "mark_legacy_scan_dispatched",
    "partition_action",
    "partition_action_at_entry",
    "partition_actions_at_entry",
    "fixate_partition_mode",
    "fixate_partition_mode_at_entry",
    "old_chain_effects",
    "other_current_partitions",
]
