"""#4697 U5（#4608-6）：log_funnel_v2 代表授权 grace 回收与 host_id 归一纯逻辑单测（无 DB）。

覆盖：
1. ``DEFAULT_GRANT_RECLAIM_GRACE_SECONDS`` 为正整数常量，零新增 ``STP_*`` 环境变量；
2. ``representative_grant_reclaim_cutoff`` 严格按 ``now - (ttl + grace)`` 计算：
   ``ttl`` 边界内与精确 ``ttl + grace`` 边界内不误回收在途授权，超过后正常回收；
3. ``grace_seconds`` 函数参数可显式覆盖常量默认（包括 0）；
4. 空/全空白 ``host_id`` 在授权发布前 fail-closed 拒绝，非空值裁剪首尾空白。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os

# 仓库根 tests/ 无 conftest 注入 DATABASE_URL；backend.core 包级导入会解析 DB 配置。
os.environ.setdefault("DATABASE_URL", "sqlite:///./test-4697-u5-log-funnel-v2-grant-safety.db")

import pytest

from backend.services.log_funnel_v2 import (
    DEFAULT_GRANT_RECLAIM_GRACE_SECONDS,
    normalize_representative_grant_host_id,
    representative_grant_reclaim_cutoff,
)


def test_default_grant_reclaim_grace_is_positive_constant() -> None:
    assert isinstance(DEFAULT_GRANT_RECLAIM_GRACE_SECONDS, int)
    assert DEFAULT_GRANT_RECLAIM_GRACE_SECONDS > 0


def test_reclaim_cutoff_uses_ttl_plus_default_grace() -> None:
    now = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
    cutoff = representative_grant_reclaim_cutoff(now, grant_ttl_seconds=900)
    assert cutoff == now - timedelta(
        seconds=900 + DEFAULT_GRANT_RECLAIM_GRACE_SECONDS
    )

    grace = DEFAULT_GRANT_RECLAIM_GRACE_SECONDS
    # 精确 ttl+grace 边界（granted_at == cutoff）不满足 `< cutoff`，不得误回收。
    assert not (
        now - timedelta(seconds=900 + grace) < cutoff
    )
    # ttl 与 ttl+grace 之间（在途窗口）同样不得回收。
    assert not (
        now - timedelta(seconds=900 + grace - 1) < cutoff
    )
    # 严格超过 ttl+grace 后才进入回收区。
    assert now - timedelta(seconds=900 + grace + 1) < cutoff


def test_reclaim_cutoff_explicit_grace_parameter_overrides_default() -> None:
    now = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
    assert representative_grant_reclaim_cutoff(
        now, grant_ttl_seconds=900, grace_seconds=0
    ) == now - timedelta(seconds=900)
    assert representative_grant_reclaim_cutoff(
        now, grant_ttl_seconds=900, grace_seconds=120
    ) == now - timedelta(seconds=1020)


@pytest.mark.parametrize(("ttl", "grace"), [(0, 30), (-1, 30), (900, -1)])
def test_reclaim_cutoff_rejects_invalid_windows(ttl: int, grace: int) -> None:
    now = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
    with pytest.raises(ValueError):
        representative_grant_reclaim_cutoff(
            now, grant_ttl_seconds=ttl, grace_seconds=grace
        )


@pytest.mark.parametrize("bad_host_id", ["", "   ", "\t\n", None])
def test_normalize_grant_host_id_rejects_blank(bad_host_id: str | None) -> None:
    with pytest.raises(ValueError):
        normalize_representative_grant_host_id(bad_host_id)


def test_normalize_grant_host_id_trims_whitespace() -> None:
    assert normalize_representative_grant_host_id(" host-01 ") == "host-01"
