#!/usr/bin/env python3
"""设备租约 × 归还欠账 × 退役/复役 显式状态空间模型检查器（ADR-0019 / ADR-0057 / ADR-0061 D5）。

采用零外部依赖的广度优先全状态空间穷举（BFS Explicit-State Model Checking），
在有界范围内穷举全部并发动作交错顺序，验证 6 条核心安全不变量；违例时输出
最短反例路径。

v2 保真度升级（#4610）：
- 消除 I6 同义反复：`release_terminal_job_lease` 在正常路径下真实参与终态 JOB 释放转移，
  并对 DEBT 租约走显式拒绝分支；
- 如实建模 `has_host`（`device.host_id` 可为空）、`SCRIPT` 非欠账租约、租约过期回收
  （`reconcile_expired_job_lease`）与 stock 欠账初始化（`init_stock_debt`）；
- 7 组故障注入覆盖包含 `#4610` 证实的两处历史生产代码缺陷（`drop_unretire_host_id_guard`
  与 `bump_gen_before_active_lease_check`），确保模型对真实缺陷具备直接判别力。

覆盖真源代码（基线提交见 SYNC_COMMIT）：
- backend/services/lease_manager.py :: acquire_lease
- backend/services/device_lease_emergency_release.py :: release_terminal_job_lease
- backend/services/device_return.py :: handle_job_lease_release_sync, _acquire_debt_lease_sync,
  apply_discharge_sync, apply_override_sync, apply_late_confirmed_sync,
  init_device_return_sync, release_debt_lease_for_retirement_sync,
  restore_debt_lease_on_unretire_sync
- backend/services/device_retirement.py :: retire_device, unretire_device
"""
from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass
import sys

# 最后一次逐行核对上述真源代码与本模型语义一致的提交短 SHA（随本 PR 同步基线更新）
SYNC_COMMIT = "a6ce53e25"

COVERED_SOURCE_ANCHORS: dict[str, tuple[str, ...]] = {
    "backend/services/lease_manager.py": ("acquire_lease",),
    "backend/services/device_lease_emergency_release.py": ("release_terminal_job_lease",),
    "backend/services/device_return.py": (
        "handle_job_lease_release_sync",
        "_acquire_debt_lease_sync",
        "apply_discharge_sync",
        "apply_override_sync",
        "apply_late_confirmed_sync",
        "init_device_return_sync",
        "release_debt_lease_for_retirement_sync",
        "restore_debt_lease_on_unretire_sync",
    ),
    "backend/services/device_retirement.py": ("retire_device", "unretire_device"),
}

# 有界模型参数（覆盖完整两轮 Job + SCRIPT 占用 + stock 初始化 + 跨退役/断宿主/复役）
FAMILIES: tuple[str, ...] = ("f1", "f2")
MAX_JOBS = 2
MAX_GEN = 5

LEASE_NONE = "NONE"
LEASE_JOB = "JOB"
LEASE_SCRIPT = "SCRIPT"
LEASE_DEBT = "DEBT"


@dataclass(frozen=True)
class ModelState:
    retired: bool = False
    has_host: bool = True  # device.host_id is not None（DeviceLease.host_id 为 NOT NULL 外键）
    lease_kind: str = LEASE_NONE  # NONE | JOB | SCRIPT | DEBT
    lease_job_id: int | None = None
    lease_gen: int = 0
    device_gen: int = 0
    next_job_id: int = 1
    active_job_id: int | None = None
    job_terminal: bool = False
    # 元素为 (family, source_kind, source_job_id, source_token_gen)
    # stock 欠账 source_kind="stock", source_job_id=0, source_token_gen=0
    open_debts: frozenset[tuple[str, str, int, int]] = frozenset()
    stale_job_gens: frozenset[int] = frozenset()
    # 观测标志：仅由违反协议的转移置位
    stale_discharge_accepted: bool = False
    emergency_released_debt: bool = False


@dataclass(frozen=True)
class CheckResult:
    ok: bool
    states_explored: int
    transitions_explored: int
    violated_invariants: tuple[str, ...] = ()
    violation_details: tuple[str, ...] = ()
    counterexample: tuple[tuple[str, ModelState], ...] = ()


def check_invariants(state: ModelState) -> list[tuple[str, str]]:
    """检查单状态的 6 条安全不变量，返回所有命中的 (不变量 ID, 简明说明)。"""
    hits: list[tuple[str, str]] = []

    # I1: 租约字段内部一致性（单设备至多 1 条 ACTIVE 租约）
    if state.lease_kind == LEASE_NONE and (state.lease_job_id is not None or state.lease_gen != 0):
        hits.append(("I1", "无活跃租约时残留了 job_id 或 lease_gen"))
    if state.lease_kind in (LEASE_JOB, LEASE_SCRIPT) and state.lease_job_id is None:
        hits.append(("I1", f"ACTIVE {state.lease_kind} 租约缺少绑定 job_id"))
    if state.lease_kind == LEASE_DEBT and state.lease_job_id is not None:
        hits.append(("I1", "ACTIVE MAINTENANCE 欠账租约不得绑定 job_id"))
    if state.lease_kind != LEASE_NONE and not state.has_host:
        hits.append(("I1", "无宿主机绑定（host_id=None）时不得持有 ACTIVE 租约"))

    # I2: 已退役设备不得持有任何 ACTIVE 租约（ADR-0057 D2 + #3481 CAS）
    if state.retired and state.lease_kind != LEASE_NONE:
        hits.append(
            (
                "I2",
                f"已退役设备仍持有 ACTIVE 租约（kind={state.lease_kind}, gen={state.lease_gen}）",
            )
        )

    # I3: 在役且存在未关闭欠账时，若无活跃 JOB/SCRIPT 占用，必须持有 DEBT 租约保护（ADR-0061 D5）
    if not state.retired and state.open_debts and state.lease_kind == LEASE_NONE:
        hits.append(
            (
                "I3",
                f"在役设备存在 {len(state.open_debts)} 笔未关闭欠账却无租约保护（裸奔可被新 PlanRun 抢占）",
            )
        )

    # I4: 无未关闭欠账时不得残留幽灵 DEBT 租约
    if not state.open_debts and state.lease_kind == LEASE_DEBT:
        hits.append(("I4", "全部欠账已关闭但设备仍滞留 ACTIVE MAINTENANCE 欠账租约"))

    # I5: 令牌单调性与代际对齐（device.lease_generation == active lease.lease_generation）
    if state.lease_kind != LEASE_NONE:
        if state.lease_gen <= 0 or state.lease_gen != state.device_gen:
            hits.append(
                (
                    "I5",
                    f"活跃租约代次（{state.lease_gen}）与设备当前 lease_generation（{state.device_gen}）失配",
                )
            )
        if state.lease_kind == LEASE_DEBT and state.lease_gen in state.stale_job_gens:
            hits.append(
                (
                    "I5",
                    f"欠账租约复用了历史 JOB fencing generation={state.lease_gen}，旧 Agent 令牌未失效",
                )
            )
    if state.stale_discharge_accepted:
        hits.append(("I5", "历史失效 fencing_token 成功通过了 apply_discharge_sync 清偿校验"))

    # I6: 紧急释放绝不得释放欠账租约（ADR-0061 D5.4）
    if state.emergency_released_debt:
        hits.append(("I6", "release_terminal_job_lease 绕过保护释放了 MAINTENANCE 欠账租约"))

    return hits


def _release_job_or_convert(
    state: ModelState,
    *,
    entry_label: str,
    fault: str | None,
) -> list[tuple[str, ModelState]]:
    """共用统一释放入口 `handle_job_lease_release_sync`（completion / reconciler / emergency_release）。"""
    out: list[tuple[str, ModelState]] = []
    if not (state.lease_kind == LEASE_JOB and state.active_job_id == state.lease_job_id and state.job_terminal):
        return out

    # 干净收尾：若本就无存量欠账则释放租约；若已有未清欠账则原地转 DEBT
    if not state.open_debts:
        out.append(
            (
                f"{entry_label}_clean(job={state.active_job_id})",
                ModelState(
                    retired=state.retired,
                    has_host=state.has_host,
                    lease_kind=LEASE_NONE,
                    lease_job_id=None,
                    lease_gen=0,
                    device_gen=state.device_gen,
                    next_job_id=state.next_job_id,
                    active_job_id=None,
                    job_terminal=False,
                    open_debts=state.open_debts,
                    stale_job_gens=state.stale_job_gens | {state.lease_gen},
                ),
            )
        )

    # 产生单族或双族欠账 → 原地 JOB→DEBT 并递增 generation
    debt_family_sets: tuple[tuple[str, ...], ...] = (
        ("f1",),
        ("f2",),
        ("f1", "f2"),
    )
    for fam_set in debt_family_sets:
        bump = 0 if fault == "drop_convert_bump_gen" else 1
        if state.device_gen + bump <= MAX_GEN:
            old_job_gen = state.lease_gen
            new_gen = state.device_gen + bump
            new_debts = frozenset((fam, "job", state.active_job_id, old_job_gen) for fam in fam_set)
            fam_label = "+".join(fam_set)
            out.append(
                (
                    f"{entry_label}_with_debt(job={state.active_job_id}, families={fam_label}, gen={new_gen})",
                    ModelState(
                        retired=state.retired,
                        has_host=state.has_host,
                        lease_kind=LEASE_DEBT,
                        lease_job_id=None,
                        lease_gen=new_gen,
                        device_gen=new_gen,
                        next_job_id=state.next_job_id,
                        active_job_id=None,
                        job_terminal=False,
                        open_debts=state.open_debts | new_debts,
                        stale_job_gens=state.stale_job_gens | {old_job_gen},
                    ),
                )
            )
    return out


def _transitions(state: ModelState, *, fault: str | None = None) -> list[tuple[str, ModelState]]:
    """枚举当前状态下所有合法并发原子动作（对应真源代码事务边界）。"""
    nxt: list[tuple[str, ModelState]] = []

    # 1. lease_manager.py :: acquire_lease（JOB 或 SCRIPT 租约）
    can_acquire_retire_ok = True if fault == "drop_acquire_retire_cas" else (not state.retired)
    if (
        can_acquire_retire_ok
        and state.has_host
        and state.lease_kind == LEASE_NONE
        and state.active_job_id is None
        and state.next_job_id <= MAX_JOBS
        and state.device_gen < MAX_GEN
    ):
        jid = state.next_job_id
        new_gen = state.device_gen + 1
        nxt.append(
            (
                f"acquire_lease(type=JOB, job={jid}, gen={new_gen})",
                ModelState(
                    retired=state.retired,
                    has_host=state.has_host,
                    lease_kind=LEASE_JOB,
                    lease_job_id=jid,
                    lease_gen=new_gen,
                    device_gen=new_gen,
                    next_job_id=jid + 1,
                    active_job_id=jid,
                    job_terminal=False,
                    open_debts=state.open_debts,
                    stale_job_gens=state.stale_job_gens,
                ),
            )
        )
        # 非欠账 SCRIPT 租约（验证与 JOB/DEBT 互斥且阻塞退役）
        if not state.open_debts:
            nxt.append(
                (
                    f"acquire_lease(type=SCRIPT, job={jid}, gen={new_gen})",
                    ModelState(
                        retired=state.retired,
                        has_host=state.has_host,
                        lease_kind=LEASE_SCRIPT,
                        lease_job_id=jid,
                        lease_gen=new_gen,
                        device_gen=new_gen,
                        next_job_id=jid + 1,
                        active_job_id=jid,
                        job_terminal=False,
                        open_debts=state.open_debts,
                        stale_job_gens=state.stale_job_gens,
                    ),
                )
            )

    # 1b. SCRIPT 租约正常释放
    if state.lease_kind == LEASE_SCRIPT and state.active_job_id == state.lease_job_id:
        nxt.append(
            (
                f"release_script_lease(job={state.active_job_id})",
                ModelState(
                    retired=state.retired,
                    has_host=state.has_host,
                    lease_kind=LEASE_NONE,
                    lease_job_id=None,
                    lease_gen=0,
                    device_gen=state.device_gen,
                    next_job_id=state.next_job_id,
                    active_job_id=None,
                    job_terminal=False,
                    open_debts=state.open_debts,
                    stale_job_gens=state.stale_job_gens | {state.lease_gen},
                ),
            )
        )

    # 2. 活跃 JOB 进入终态（等待 completion / reconciler / emergency_release 释放租约）
    if state.lease_kind == LEASE_JOB and state.active_job_id is not None and not state.job_terminal:
        nxt.append(
            (
                f"job_reach_terminal(job={state.active_job_id})",
                ModelState(
                    retired=state.retired,
                    has_host=state.has_host,
                    lease_kind=state.lease_kind,
                    lease_job_id=state.lease_job_id,
                    lease_gen=state.lease_gen,
                    device_gen=state.device_gen,
                    next_job_id=state.next_job_id,
                    active_job_id=state.active_job_id,
                    job_terminal=True,
                    open_debts=state.open_debts,
                    stale_job_gens=state.stale_job_gens,
                ),
            )
        )

    # 3. completion / reconciler 正常调用 handle_job_lease_release_sync
    nxt.extend(_release_job_or_convert(state, entry_label="handle_job_lease_release", fault=fault))

    # 3b. device_lease_reconciler：运行中租约过期回收（先将 job 终态化再走统一释放，默认未执行 teardown → 产生欠账）
    if state.lease_kind == LEASE_JOB and state.active_job_id == state.lease_job_id and not state.job_terminal:
        bump = 0 if fault == "drop_convert_bump_gen" else 1
        if state.device_gen + bump <= MAX_GEN:
            old_job_gen = state.lease_gen
            new_gen = state.device_gen + bump
            nxt.append(
                (
                    f"reconcile_expired_job_lease(job={state.active_job_id}, gen={new_gen})",
                    ModelState(
                        retired=state.retired,
                        has_host=state.has_host,
                        lease_kind=LEASE_DEBT,
                        lease_job_id=None,
                        lease_gen=new_gen,
                        device_gen=new_gen,
                        next_job_id=state.next_job_id,
                        active_job_id=None,
                        job_terminal=False,
                        open_debts=state.open_debts | {("f1", "job", state.active_job_id, old_job_gen)},
                        stale_job_gens=state.stale_job_gens | {old_job_gen},
                    ),
                )
            )

    # 4. device_lease_emergency_release.py :: release_terminal_job_lease
    # 真实路径 A：终态 JOB 租约 → 委托 handle_job_lease_release_sync（干净释放或原地转 DEBT）
    nxt.extend(_release_job_or_convert(state, entry_label="emergency_release_job_lease", fault=fault))
    # 真实路径 B：DEBT 租约 → 正常代码 `if is_debt_lease(lease): raise Conflict` 拒绝（无转移）；
    # 仅故障注入 `drop_emergency_debt_guard` 时错误释放
    if state.lease_kind == LEASE_DEBT and fault == "drop_emergency_debt_guard":
        nxt.append(
            (
                "emergency_release_lease(DEBT_GUARD_DROPPED)",
                ModelState(
                    retired=state.retired,
                    has_host=state.has_host,
                    lease_kind=LEASE_NONE,
                    lease_job_id=None,
                    lease_gen=0,
                    device_gen=state.device_gen,
                    next_job_id=state.next_job_id,
                    active_job_id=None,
                    job_terminal=False,
                    open_debts=state.open_debts,
                    stale_job_gens=state.stale_job_gens,
                    emergency_released_debt=True,
                ),
            )
        )

    # 5. device_return.py :: init_device_return_sync（stock 欠账初始化 + _acquire_debt_lease_sync）
    # 关键保真度场景（#4610）：当设备已有 ACTIVE 租约（JOB/SCRIPT/DEBT）时初始化 stock 欠账：
    # - 修后正常代码：_acquire_debt_lease_sync 先查 _active_lease_sync 返回 None，不 bump device_gen；
    # - 修前缺陷（fault="bump_gen_before_active_lease_check"）：先 bump device_gen 再返回 None → I5 违例！
    stock_debt = ("f1", "stock", 0, 0)
    if not state.retired and state.has_host and stock_debt not in state.open_debts:
        if state.lease_kind == LEASE_NONE and state.device_gen < MAX_GEN:
            new_gen = state.device_gen + 1
            nxt.append(
                (
                    f"init_stock_debt(acquire_debt_lease=True, gen={new_gen})",
                    ModelState(
                        retired=state.retired,
                        has_host=state.has_host,
                        lease_kind=LEASE_DEBT,
                        lease_job_id=None,
                        lease_gen=new_gen,
                        device_gen=new_gen,
                        next_job_id=state.next_job_id,
                        active_job_id=state.active_job_id,
                        job_terminal=state.job_terminal,
                        open_debts=state.open_debts | {stock_debt},
                        stale_job_gens=state.stale_job_gens,
                    ),
                )
            )
        elif state.lease_kind in (LEASE_JOB, LEASE_SCRIPT, LEASE_DEBT):
            if fault == "bump_gen_before_active_lease_check" and state.device_gen < MAX_GEN:
                nxt.append(
                    (
                        f"init_stock_debt_buggy_prebump(existing={state.lease_kind}, dev_gen={state.device_gen + 1})",
                        ModelState(
                            retired=state.retired,
                            has_host=state.has_host,
                            lease_kind=state.lease_kind,
                            lease_job_id=state.lease_job_id,
                            lease_gen=state.lease_gen,
                            device_gen=state.device_gen + 1,
                            next_job_id=state.next_job_id,
                            active_job_id=state.active_job_id,
                            job_terminal=state.job_terminal,
                            open_debts=state.open_debts | {stock_debt},
                            stale_job_gens=state.stale_job_gens,
                        ),
                    )
                )
            else:
                # 正常（修后）：已有活跃租约时不 bump generation；保持原租约与代次一致
                if state.lease_kind == LEASE_DEBT:
                    nxt.append(
                        (
                            "init_stock_debt(reuse_existing_debt_lease)",
                            ModelState(
                                retired=state.retired,
                                has_host=state.has_host,
                                lease_kind=state.lease_kind,
                                lease_job_id=state.lease_job_id,
                                lease_gen=state.lease_gen,
                                device_gen=state.device_gen,
                                next_job_id=state.next_job_id,
                                active_job_id=state.active_job_id,
                                job_terminal=state.job_terminal,
                                open_debts=state.open_debts | {stock_debt},
                                stale_job_gens=state.stale_job_gens,
                            ),
                        )
                    )

    # 6. device_return.py :: apply_discharge_sync（合法当前 token 清偿 + 旧 token 攻击探测）
    if state.lease_kind == LEASE_DEBT:
        open_fams = sorted({f for f, _, _, _ in state.open_debts})
        for family in open_fams:
            remaining = frozenset(d for d in state.open_debts if d[0] != family)
            release_now = (not remaining) and (fault != "drop_release_debt_lease_on_clear")
            nxt.append(
                (
                    f"apply_discharge(family={family}, token_gen={state.lease_gen})",
                    ModelState(
                        retired=state.retired,
                        has_host=state.has_host,
                        lease_kind=LEASE_NONE if release_now else LEASE_DEBT,
                        lease_job_id=None,
                        lease_gen=0 if release_now else state.lease_gen,
                        device_gen=state.device_gen,
                        next_job_id=state.next_job_id,
                        active_job_id=state.active_job_id,
                        job_terminal=state.job_terminal,
                        open_debts=remaining,
                        stale_job_gens=state.stale_job_gens,
                    ),
                )
            )
        for stale_gen in sorted(state.stale_job_gens):
            if stale_gen == state.lease_gen:
                nxt.append(
                    (
                        f"apply_discharge_with_stale_token(token_gen={stale_gen})",
                        ModelState(
                            retired=state.retired,
                            has_host=state.has_host,
                            lease_kind=state.lease_kind,
                            lease_job_id=state.lease_job_id,
                            lease_gen=state.lease_gen,
                            device_gen=state.device_gen,
                            next_job_id=state.next_job_id,
                            active_job_id=state.active_job_id,
                            job_terminal=state.job_terminal,
                            open_debts=state.open_debts,
                            stale_job_gens=state.stale_job_gens,
                            stale_discharge_accepted=True,
                        ),
                    )
                )

    # 7. device_return.py :: apply_override_sync（管理员人工放行选定族）
    if state.open_debts:
        for family in sorted({f for f, _, _, _ in state.open_debts}):
            remaining = frozenset(d for d in state.open_debts if d[0] != family)
            release_now = (
                state.lease_kind == LEASE_DEBT
                and not remaining
                and fault != "drop_release_debt_lease_on_clear"
            )
            nxt.append(
                (
                    f"apply_override(family={family})",
                    ModelState(
                        retired=state.retired,
                        has_host=state.has_host,
                        lease_kind=LEASE_NONE if release_now else state.lease_kind,
                        lease_job_id=state.lease_job_id,
                        lease_gen=0 if release_now else state.lease_gen,
                        device_gen=state.device_gen,
                        next_job_id=state.next_job_id,
                        active_job_id=state.active_job_id,
                        job_terminal=state.job_terminal,
                        open_debts=remaining,
                        stale_job_gens=state.stale_job_gens,
                    ),
                )
            )

    # 8. device_return.py :: apply_late_confirmed_sync（仅同源 job 欠账可被迟到确认关闭）
    for debt in sorted(state.open_debts):
        fam, src_kind, src_job, src_gen = debt
        if src_kind != "job":
            continue
        remaining = state.open_debts - {debt}
        release_now = (
            state.lease_kind == LEASE_DEBT
            and not remaining
            and fault != "drop_release_debt_lease_on_clear"
        )
        nxt.append(
            (
                f"apply_late_confirmed(family={fam}, job={src_job}, src_gen={src_gen})",
                ModelState(
                    retired=state.retired,
                    has_host=state.has_host,
                    lease_kind=LEASE_NONE if release_now else state.lease_kind,
                    lease_job_id=state.lease_job_id,
                    lease_gen=0 if release_now else state.lease_gen,
                    device_gen=state.device_gen,
                    next_job_id=state.next_job_id,
                    active_job_id=state.active_job_id,
                    job_terminal=state.job_terminal,
                    open_debts=remaining,
                    stale_job_gens=state.stale_job_gens,
                ),
            )
        )

    # 9. device_retirement.py :: retire_device（无活跃 Job 且无非欠账 ACTIVE 租约）
    if (
        not state.retired
        and state.active_job_id is None
        and state.lease_kind in (LEASE_NONE, LEASE_DEBT)
    ):
        nxt.append(
            (
                "retire_device()",
                ModelState(
                    retired=True,
                    has_host=state.has_host,
                    lease_kind=LEASE_NONE,
                    lease_job_id=None,
                    lease_gen=0,
                    device_gen=state.device_gen,
                    next_job_id=state.next_job_id,
                    active_job_id=None,
                    job_terminal=False,
                    open_debts=state.open_debts,
                    stale_job_gens=state.stale_job_gens,
                ),
            )
        )

    # 9b. 退役后宿主机解绑/重新接入（Device.host_id 允许为 NULL）
    if state.retired and state.lease_kind == LEASE_NONE:
        if state.has_host:
            nxt.append(
                (
                    "detach_host()",
                    ModelState(
                        retired=True,
                        has_host=False,
                        lease_kind=LEASE_NONE,
                        lease_job_id=None,
                        lease_gen=0,
                        device_gen=state.device_gen,
                        next_job_id=state.next_job_id,
                        active_job_id=None,
                        job_terminal=False,
                        open_debts=state.open_debts,
                        stale_job_gens=state.stale_job_gens,
                    ),
                )
            )
        else:
            nxt.append(
                (
                    "attach_host()",
                    ModelState(
                        retired=True,
                        has_host=True,
                        lease_kind=LEASE_NONE,
                        lease_job_id=None,
                        lease_gen=0,
                        device_gen=state.device_gen,
                        next_job_id=state.next_job_id,
                        active_job_id=None,
                        job_terminal=False,
                        open_debts=state.open_debts,
                        stale_job_gens=state.stale_job_gens,
                    ),
                )
            )

    # 10. device_retirement.py :: unretire_device（D5.8 + #4610 host_id=None 守卫）
    if state.retired:
        if state.open_debts and not state.has_host:
            # 正常（修后）代码：raise Conflict 拒绝解除退役（无状态转移）；
            # 修前缺陷（fault="drop_unretire_host_id_guard"）：放行解除退役且无租约保护 → 命中 I3！
            if fault == "drop_unretire_host_id_guard":
                nxt.append(
                    (
                        "unretire_device(host_id=None, GUARD_DROPPED)",
                        ModelState(
                            retired=False,
                            has_host=False,
                            lease_kind=LEASE_NONE,
                            lease_job_id=None,
                            lease_gen=0,
                            device_gen=state.device_gen,
                            next_job_id=state.next_job_id,
                            active_job_id=None,
                            job_terminal=False,
                            open_debts=state.open_debts,
                            stale_job_gens=state.stale_job_gens,
                        ),
                    )
                )
        else:
            need_restore = bool(state.open_debts) and (fault != "drop_unretire_restore_debt_lease")
            if not need_restore:
                nxt.append(
                    (
                        "unretire_device(restore_debt=False)",
                        ModelState(
                            retired=False,
                            has_host=state.has_host,
                            lease_kind=LEASE_NONE,
                            lease_job_id=None,
                            lease_gen=0,
                            device_gen=state.device_gen,
                            next_job_id=state.next_job_id,
                            active_job_id=None,
                            job_terminal=False,
                            open_debts=state.open_debts,
                            stale_job_gens=state.stale_job_gens,
                        ),
                    )
                )
            elif state.device_gen < MAX_GEN:
                new_gen = state.device_gen + 1
                nxt.append(
                    (
                        f"unretire_device(restore_debt=True, gen={new_gen})",
                        ModelState(
                            retired=False,
                            has_host=state.has_host,
                            lease_kind=LEASE_DEBT,
                            lease_job_id=None,
                            lease_gen=new_gen,
                            device_gen=new_gen,
                            next_job_id=state.next_job_id,
                            active_job_id=None,
                            job_terminal=False,
                            open_debts=state.open_debts,
                            stale_job_gens=state.stale_job_gens,
                        ),
                    )
                )

    return nxt


def run_model_check(*, fault: str | None = None) -> CheckResult:
    """BFS 穷举全部可达状态；遇到首个不变量违例立即返回最短反例路径。"""
    init = ModelState()
    visited: set[ModelState] = {init}
    parent: dict[ModelState, tuple[ModelState | None, str]] = {init: (None, "<INIT>")}
    queue: deque[ModelState] = deque([init])
    transitions_explored = 0

    while queue:
        cur = queue.popleft()
        hits = check_invariants(cur)
        if hits:
            trace: list[tuple[str, ModelState]] = []
            node: ModelState | None = cur
            while node is not None:
                prev, act = parent[node]
                trace.append((act, node))
                node = prev
            trace.reverse()
            return CheckResult(
                ok=False,
                states_explored=len(visited),
                transitions_explored=transitions_explored,
                violated_invariants=tuple(dict.fromkeys(inv for inv, _ in hits)),
                violation_details=tuple(f"{inv}: {msg}" for inv, msg in hits),
                counterexample=tuple(trace),
            )

        for action, nxt_state in _transitions(cur, fault=fault):
            transitions_explored += 1
            if nxt_state not in visited:
                visited.add(nxt_state)
                parent[nxt_state] = (cur, action)
                queue.append(nxt_state)

    return CheckResult(
        ok=True,
        states_explored=len(visited),
        transitions_explored=transitions_explored,
    )


def _abstract_state_label(state: ModelState) -> str:
    ret = "RETIRED" if state.retired else "ACTIVE"
    debt = "DEBT" if state.open_debts else "CLEAN"
    host = "H1" if state.has_host else "H0"
    return f"{ret}_{host}_{state.lease_kind}_{debt}"


def render_mermaid_statechart() -> str:
    """将全量可达状态按 (retired, has_host, lease_kind, has_debt) 抽象投影为可读 Mermaid 状态图。"""
    init = ModelState()
    visited: set[ModelState] = {init}
    queue: deque[ModelState] = deque([init])
    edges: set[tuple[str, str, str]] = set()

    while queue:
        cur = queue.popleft()
        src = _abstract_state_label(cur)
        for action, nxt_state in _transitions(cur):
            dst = _abstract_state_label(nxt_state)
            short_act = action.split("(", 1)[0]
            if src != dst:
                edges.add((src, dst, short_act))
            if nxt_state not in visited:
                visited.add(nxt_state)
                queue.append(nxt_state)

    lines = ["stateDiagram-v2", f"    [*] --> {_abstract_state_label(init)}"]
    for src, dst, act in sorted(edges):
        lines.append(f"    {src} --> {dst}: {act}")
    return "\n".join(lines)


FAULT_EXPECTATIONS: dict[str, str] = {
    "drop_acquire_retire_cas": "I2",
    "drop_unretire_restore_debt_lease": "I3",
    "drop_unretire_host_id_guard": "I3",
    "drop_release_debt_lease_on_clear": "I4",
    "drop_convert_bump_gen": "I5",
    "bump_gen_before_active_lease_check": "I5",
    "drop_emergency_debt_guard": "I6",
}


def format_counterexample(res: CheckResult) -> str:
    inv_str = ", ".join(res.violated_invariants)
    details_str = "；".join(res.violation_details)
    lines = [
        f"[FAIL] 违反不变量 [{inv_str}]: {details_str}",
        f"  已探索状态={res.states_explored}，转移={res.transitions_explored}，最短反例路径：",
    ]
    for idx, (act, st) in enumerate(res.counterexample):
        lines.append(
            f"    {idx}. {act} -> retired={st.retired}, has_host={st.has_host}, "
            f"lease={st.lease_kind}(gen={st.lease_gen}), dev_gen={st.device_gen}, "
            f"open_debts={len(st.open_debts)}"
        )
    return "\n".join(lines)


def run_self_test() -> list[str]:
    """验证真实模型全绿 + 全部 7 组故障注入变异体确定性命中预期不变量。"""
    errors: list[str] = []
    clean = run_model_check()
    if not clean.ok:
        errors.append(f"基线模型异常失败：{format_counterexample(clean)}")
    for fault_name, expected_inv in FAULT_EXPECTATIONS.items():
        res = run_model_check(fault=fault_name)
        if res.ok:
            errors.append(f"变异体 {fault_name} 未触发失败（预期 {expected_inv}）")
        elif expected_inv not in res.violated_invariants:
            errors.append(
                f"变异体 {fault_name} 触发了 {res.violated_invariants} 而未命中预期 {expected_inv}"
            )
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="设备租约与归还欠账并发状态机模型检查器")
    parser.add_argument("--self-test", action="store_true", help="运行基线校验 + 7 组故障注入红绿自证")
    parser.add_argument("--mermaid", action="store_true", help="输出抽象状态转移 Mermaid 图")
    parser.add_argument("--fault", choices=sorted(FAULT_EXPECTATIONS), default=None, help="注入指定故障查看最短反例")
    args = parser.parse_args(argv)

    if args.mermaid:
        print(render_mermaid_statechart())
        return 0

    if args.self_test:
        errs = run_self_test()
        if errs:
            for e in errs:
                print(f"[FAIL] {e}", file=sys.stderr)
            return 1
        clean = run_model_check()
        print(
            f"[OK] self-test 通过：基线穷举 {clean.states_explored} 状态 / "
            f"{clean.transitions_explored} 转移零违例，{len(FAULT_EXPECTATIONS)} 组故障注入均命中预期不变量"
        )
        return 0

    res = run_model_check(fault=args.fault)
    if not res.ok:
        print(format_counterexample(res), file=sys.stderr)
        return 1

    print(
        f"[OK] 设备租约与归还欠账模型通过（SYNC_COMMIT={SYNC_COMMIT}）："
        f"穷举 {res.states_explored} 状态 / {res.transitions_explored} 转移，I1–I6 全满足"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
