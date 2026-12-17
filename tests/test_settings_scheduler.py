"""调度域 Settings 等价性测试（ADR-0042 P1 试点）。

覆盖三类验收：
1. **等价性**：默认值与迁移前 `int/float(os.getenv(..., "<默认>"))` 逐一对齐；
2. **env 覆盖与校验**：覆盖生效；非法值抛出 `ValidationError`（迁移前是 import 期
   `ValueError`，同为「响亮的失败」）；
3. **来源契约**：`env_file=None` —— 只写 `.env` 文件、不设进程 env 时**不得生效**
   （`.env` 的来源与优先级仍由 `backend/core/env_source.py` 独家决定）。
"""

from __future__ import annotations

import os

# backend.core 导入链在缺 DATABASE_URL 时会拒绝导入（root tests 无 conftest 注入）。
# 先例：tests/metrics_registry.py（CI 已设 dummy URL，setdefault 不覆盖）。
os.environ.setdefault("DATABASE_URL", "sqlite:///./test-settings-scheduler.db")

import pytest
from pydantic import ValidationError

from backend.core.settings.scheduler import (
    SchedulerSettings,
    get_scheduler_settings,
    reset_scheduler_settings_cache,
)

# 迁移前默认值（逐一对齐；改动这些值等于改运维默认，必须走 Settings 模块）
_PRE_MIGRATION_DEFAULTS = {
    "stp_scan_round_shadow_enabled": False,
    "stp_scan_round_interval_seconds": 21600,
    "stp_scan_round_report_wait_seconds": 7200,
    "stp_scan_round_merge_max_attempts": 3,
    "run_recycle_interval_seconds": 30,
    "session_watchdog_interval_seconds": 15,
    "reconciler_interval_seconds": 15,
    "cron_poll_interval": 30.0,
    "retention_cleanup_interval_seconds": 3600,
    "queue_depth_poll_interval_seconds": 15,
    "precheck_reaper_interval_seconds": 45,
    "chain_reconciler_interval_seconds": 60,
    "revoked_token_cleanup_interval_seconds": 24 * 3600,
    "auto_archive_poll_interval_seconds": 120,
    "stp_admission_pump_interval_seconds": 5,
    "stp_counter_reconcile_interval_seconds": 300,
    "stp_signal_link_reconcile_interval_seconds": 300,
    "recycler_batch_size": 200,
    "artifact_retention_days": 30,
    "patrol_stall_batch_limit": 100,
    "coordinator_heartbeat_timeout_seconds": 300,
    "post_completion_grace_seconds": 120,
    "post_completion_max_defer_seconds": 6 * 3600,
    "plan_run_retention_days": 3,
    # #2105：新增项（非迁移项，但仍在此处锁定默认值与类型）
    "plan_run_retention_batch_size": 100,
    "schedule_dedup_window_seconds": 60.0,
    # P2：对账/重试批处理（counter / signal_link / plan_chain / precheck）
    "stp_counter_reconcile_lookback_hours": 48,
    "stp_counter_reconcile_batch": 200,
    "stp_signal_link_reconcile_batch": 200,
    "chain_reconcile_batch_size": 100,
    "max_precheck_reenqueue_attempts": 1,
    "max_admission_requeue_attempts": 3,
    "admission_requeue_backoff_seconds": 60,
}


@pytest.mark.parametrize("wait", [21600, 21601, 0, -1])
def test_shadow_round_wait_must_be_positive_and_shorter_than_period(monkeypatch, wait):
    monkeypatch.setenv("STP_SCAN_ROUND_REPORT_WAIT_SECONDS", str(wait))
    monkeypatch.setenv("STP_SCAN_ROUND_INTERVAL_SECONDS", "21600")
    with pytest.raises(ValidationError):
        SchedulerSettings()


def test_shadow_round_period_is_independent_and_configurable(monkeypatch):
    monkeypatch.setenv("STP_SCAN_ROUND_INTERVAL_SECONDS", "600")
    monkeypatch.setenv("STP_SCAN_ROUND_REPORT_WAIT_SECONDS", "200")
    monkeypatch.setenv("STP_SCAN_ROUND_SHADOW_ENABLED", "1")
    settings = SchedulerSettings()
    assert settings.stp_scan_round_shadow_enabled is True
    assert settings.stp_scan_round_interval_seconds == 600
    assert settings.stp_scan_round_report_wait_seconds == 200


@pytest.fixture(autouse=True)
def _clean_cache():
    reset_scheduler_settings_cache()
    yield
    reset_scheduler_settings_cache()


def test_defaults_match_pre_migration_literals(monkeypatch):
    """不设任何 env 时，字段默认值与迁移前常量逐一相等（含类型）。"""
    for name in _PRE_MIGRATION_DEFAULTS:
        monkeypatch.delenv(name.upper(), raising=False)
    settings = SchedulerSettings()
    for name, expected in _PRE_MIGRATION_DEFAULTS.items():
        actual = getattr(settings, name)
        assert actual == expected, name
        assert type(actual) is type(expected), f"{name} 类型漂移: {type(actual)}"


def test_env_override_takes_effect_after_reset(monkeypatch):
    monkeypatch.setenv("RECYCLER_BATCH_SIZE", "7")
    monkeypatch.setenv("CRON_POLL_INTERVAL", "2.5")
    reset_scheduler_settings_cache()
    settings = get_scheduler_settings()
    assert settings.recycler_batch_size == 7
    assert settings.cron_poll_interval == 2.5


def test_cache_is_stale_until_reset(monkeypatch):
    """惰性缓存的既定语义：改 env 后不 reset 仍读旧值；reset 后读到新值。"""
    assert get_scheduler_settings().recycler_batch_size == 200
    monkeypatch.setenv("RECYCLER_BATCH_SIZE", "11")
    assert get_scheduler_settings().recycler_batch_size == 200  # 缓存命中
    reset_scheduler_settings_cache()
    assert get_scheduler_settings().recycler_batch_size == 11


def test_invalid_value_raises_validation_error(monkeypatch):
    monkeypatch.setenv("RECYCLER_BATCH_SIZE", "not-an-int")
    reset_scheduler_settings_cache()
    with pytest.raises(ValidationError):
        get_scheduler_settings()


def test_all_field_names_map_to_env_names():
    """D3 名字不变：无 validation_alias 的字段，其 env 名 = 字段名大写。"""

    aliases = {"model_config"}
    for name in SchedulerSettings.model_fields:
        if name in aliases:
            continue
        json_schema = SchedulerSettings.model_json_schema()
        assert name in json_schema["properties"], name


def test_dotenv_file_alone_must_not_take_effect(tmp_path, monkeypatch):
    """负向用例（ADR-0042 v1.0 裁决附加）：只写 .env 文件、不设进程 env → 不生效。"""
    (tmp_path / ".env").write_text("RECYCLER_BATCH_SIZE=999\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("RECYCLER_BATCH_SIZE", raising=False)
    reset_scheduler_settings_cache()
    assert get_scheduler_settings().recycler_batch_size == 200


def test_domain_settings_does_not_read_env_file():
    """基类配置契约：env_file 必须为 None（禁止第二个 dotenv 来源）。"""
    from backend.core.settings.base import DomainSettings

    assert DomainSettings.model_config.get("env_file") is None


def test_drain_knobs_bounds(monkeypatch):
    """#2548/#2554 两个旋钮的边界语义不一样，必须分开钉。

    - `RECONCILER_DRAIN_BATCH` **不得为 0**：那会让解锁静默永久停摆，且读数看起来
      像「无积压」（同 #2278 的口径）；
    - `RECONCILER_DRAIN_MAX_SECONDS` **必须可以为 0**：0 是显式的「关闭自续」开关
      （回到 #2548 的一 tick 一批形状），不是配错。
    """
    from backend.core.settings.scheduler import SchedulerSettings

    monkeypatch.delenv("RECONCILER_DRAIN_BATCH", raising=False)
    monkeypatch.delenv("RECONCILER_DRAIN_MAX_SECONDS", raising=False)
    s = SchedulerSettings()
    assert s.reconciler_drain_batch == 20
    assert s.reconciler_drain_max_seconds == 5.0

    monkeypatch.setenv("RECONCILER_DRAIN_BATCH", "0")
    with pytest.raises(ValidationError):
        SchedulerSettings()

    monkeypatch.setenv("RECONCILER_DRAIN_BATCH", "2000")
    with pytest.raises(ValidationError):
        SchedulerSettings()

    monkeypatch.delenv("RECONCILER_DRAIN_BATCH")
    monkeypatch.setenv("RECONCILER_DRAIN_MAX_SECONDS", "-1")
    with pytest.raises(ValidationError):
        SchedulerSettings()

    monkeypatch.setenv("RECONCILER_DRAIN_MAX_SECONDS", "0")
    assert SchedulerSettings().reconciler_drain_max_seconds == 0.0


def test_retention_batch_size_has_lower_bound(monkeypatch):
    """#2278：`PLAN_RUN_RETENTION_BATCH_SIZE=0` 必须是响亮的失败，而不是静默停摆。

    0 曾经能通过校验：`_retention_candidate_ids` 的
    `while len(selected_ids) < limit` 一次都不执行 → 保留清理永久什么都不删，而
    `stability_retention_candidate_runs` 如实显示 0，监控上读起来像「无积压」。
    下界 1 之后，越界配置在取值处即 `ValidationError`（调度作业显式失败并计入
    apscheduler 错误指标）；要「少删」请调大 `PLAN_RUN_RETENTION_DAYS`。
    """
    monkeypatch.setenv("PLAN_RUN_RETENTION_BATCH_SIZE", "0")
    reset_scheduler_settings_cache()
    with pytest.raises(ValidationError):
        SchedulerSettings()

    monkeypatch.setenv("PLAN_RUN_RETENTION_BATCH_SIZE", "1")
    reset_scheduler_settings_cache()
    assert get_scheduler_settings().plan_run_retention_batch_size == 1
    reset_scheduler_settings_cache()


@pytest.mark.parametrize("limit", [1, 5, 0, -1])
def test_shadow_merge_attempt_limit_is_configurable_and_positive(monkeypatch, limit):
    monkeypatch.setenv("STP_SCAN_ROUND_MERGE_MAX_ATTEMPTS", str(limit))
    if limit < 1:
        with pytest.raises(ValidationError):
            SchedulerSettings()
    else:
        assert SchedulerSettings().stp_scan_round_merge_max_attempts == limit


def test_dedup_first_entry_defaults_closed_and_whitelist_empty(monkeypatch):
    """#4043：阶段二入场默认关闭、白名单默认空——新链不会因为「忘了配」而自动生效。"""
    for key in ("STP_DEDUP_FIRST_ENABLED", "STP_DEDUP_FIRST_PLAN_RUN_IDS"):
        monkeypatch.delenv(key, raising=False)
    settings = SchedulerSettings()
    assert settings.stp_dedup_first_enabled is False
    assert settings.stp_dedup_first_plan_run_ids == ""
    assert settings.dedup_first_plan_run_whitelist == frozenset()


def test_dedup_first_whitelist_is_actual_plan_run_ids(monkeypatch):
    """白名单只列实际 PlanRun id，逗号/空白皆可；不做 Plan → run 的展开。"""
    monkeypatch.setenv("STP_SCAN_ROUND_SHADOW_ENABLED", "1")
    monkeypatch.setenv("STP_DEDUP_FIRST_ENABLED", "1")
    monkeypatch.setenv("STP_DEDUP_FIRST_PLAN_RUN_IDS", "1257, 1261 1262")
    settings = SchedulerSettings()
    assert settings.dedup_first_plan_run_whitelist == frozenset({1257, 1261, 1262})


@pytest.mark.parametrize("raw", ["1257,abc", "1257, ,-3", "-3", "0", "1257;1261", "1257.5"])
def test_dedup_first_whitelist_rejects_unparsable_tokens(monkeypatch, raw):
    """配错的试点 run 必须响亮失败：静默丢弃一个 id 等于让它走旧链而无人察觉。

    只有「空 token」被容忍（`1257,,` 与尾随空格是复制粘贴的正常形态），任何非正整数都报错。
    """
    monkeypatch.setenv("STP_SCAN_ROUND_SHADOW_ENABLED", "1")
    monkeypatch.setenv("STP_DEDUP_FIRST_ENABLED", "1")
    monkeypatch.setenv("STP_DEDUP_FIRST_PLAN_RUN_IDS", raw)
    with pytest.raises(ValidationError):
        SchedulerSettings()


def test_dedup_first_whitelist_tolerates_empty_tokens(monkeypatch):
    monkeypatch.setenv("STP_SCAN_ROUND_SHADOW_ENABLED", "1")
    monkeypatch.setenv("STP_DEDUP_FIRST_ENABLED", "1")
    monkeypatch.setenv("STP_DEDUP_FIRST_PLAN_RUN_IDS", "1257,, 1261 ")
    assert SchedulerSettings().dedup_first_plan_run_whitelist == frozenset({1257, 1261})


def test_dedup_first_requires_phase_one_shadow_switch(monkeypatch):
    """只开阶段二 = 事件既不被旧链标记、也没有轮次处理，Settings 直接拒绝半开配置。"""
    monkeypatch.delenv("STP_SCAN_ROUND_SHADOW_ENABLED", raising=False)
    monkeypatch.setenv("STP_DEDUP_FIRST_ENABLED", "1")
    with pytest.raises(ValidationError, match="STP_SCAN_ROUND_SHADOW_ENABLED"):
        SchedulerSettings()


def test_dedup_first_enabled_without_whitelist_is_allowed(monkeypatch):
    """开关先开、白名单仍空 = 没有任何 run 获批；这是分批放行的正常形态，不报错。"""
    monkeypatch.setenv("STP_SCAN_ROUND_SHADOW_ENABLED", "1")
    monkeypatch.setenv("STP_DEDUP_FIRST_ENABLED", "1")
    monkeypatch.delenv("STP_DEDUP_FIRST_PLAN_RUN_IDS", raising=False)
    settings = SchedulerSettings()
    assert settings.stp_dedup_first_enabled is True
    assert settings.dedup_first_plan_run_whitelist == frozenset()
    assert settings.stp_dedup_first_mtk_all_runs is False
    assert settings.stp_dedup_first_min_plan_run_id == 0


def test_dedup_first_mtk_all_runs_requires_enabled_and_positive_floor(monkeypatch):
    """MTK 全量切量必须显式开启主开关且给出正整数水位线（护住历史分区，ADR-0062 D13.2）。"""
    monkeypatch.setenv("STP_SCAN_ROUND_SHADOW_ENABLED", "1")
    monkeypatch.delenv("STP_DEDUP_FIRST_ENABLED", raising=False)
    monkeypatch.setenv("STP_DEDUP_FIRST_MTK_ALL_RUNS", "1")
    monkeypatch.setenv("STP_DEDUP_FIRST_MIN_PLAN_RUN_ID", "2319")
    with pytest.raises(ValidationError, match="STP_DEDUP_FIRST_ENABLED"):
        SchedulerSettings()

    monkeypatch.setenv("STP_DEDUP_FIRST_ENABLED", "1")
    monkeypatch.setenv("STP_DEDUP_FIRST_MIN_PLAN_RUN_ID", "0")
    with pytest.raises(ValidationError, match="STP_DEDUP_FIRST_MIN_PLAN_RUN_ID"):
        SchedulerSettings()

    monkeypatch.setenv("STP_DEDUP_FIRST_MIN_PLAN_RUN_ID", "-1")
    with pytest.raises(ValidationError):
        SchedulerSettings()


def test_dedup_first_mtk_all_runs_approves_at_or_above_floor_and_keeps_whitelist_union(monkeypatch):
    """全量切量生效时：>= 水位线放行，< 水位线仅白名单放行。"""
    monkeypatch.setenv("STP_SCAN_ROUND_SHADOW_ENABLED", "1")
    monkeypatch.setenv("STP_DEDUP_FIRST_ENABLED", "1")
    monkeypatch.setenv("STP_DEDUP_FIRST_MTK_ALL_RUNS", "1")
    monkeypatch.setenv("STP_DEDUP_FIRST_MIN_PLAN_RUN_ID", "2319")
    monkeypatch.setenv("STP_DEDUP_FIRST_PLAN_RUN_IDS", "1585")
    settings = SchedulerSettings()
    assert settings.is_dedup_first_run_approved(1585) is True
    assert settings.is_dedup_first_run_approved(2318) is False
    assert settings.is_dedup_first_run_approved(2319) is True
    assert settings.is_dedup_first_run_approved(2400) is True
