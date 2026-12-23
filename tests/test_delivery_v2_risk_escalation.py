"""#4624 U5 / #4608 P1 #3：ADR-0045 频次升级 A 级与词边界/未知反例（纯函数单测）。

覆盖：
1. 公开词边界频次评级函数 ``classify_event_risk_level``：
   ANR ≥ 10 / Java/JE ≥ 3 / Native/NE ≥ 2 升 A，未达阈值保持 B，未知返回 None；
   ``NONE`` / ``KERNEL_INFO`` / ``REJECT`` / ``UNKNOWN`` 不得因无词边界子串匹配
   ``"ne"`` / ``"je"`` 误升 A，也不得静默折成 B；
2. ``delivery_v2`` 按 ``issue_signature_id`` 组聚合时应用频次升级、不降级单事件 S、
   未知事件保持 UNKNOWN；
3. 旧私有 ``_classify_subtype`` 对 V1 的存量行为保持不变。
"""

from __future__ import annotations

import os
from types import SimpleNamespace

# 仓库根 tests/ 无 conftest 注入 DATABASE_URL；backend.core 包级导入会解析 DB 配置。
os.environ.setdefault("DATABASE_URL", "sqlite:///./test-delivery-v2-risk-escalation.db")

import pytest

import backend.services.delivery_v2 as delivery_v2_module
from backend.services import report_service


@pytest.mark.parametrize(
    ("label", "count", "expected"),
    [
        # 频次阈值边界（ADR-0045）
        ("ANR", 10, "A"),
        ("ANR", 9, "B"),
        ("ANR", 1, "B"),
        ("Java", 3, "A"),
        ("Java", 2, "B"),
        ("JE", 3, "A"),
        ("JE", 2, "B"),
        ("Native", 2, "A"),
        ("Native", 1, "B"),
        ("NE", 2, "A"),
        ("NE", 1, "B"),
        ("Kernel API Dump", 1, "B"),
        # 单事件 S 规则（含别名 ke / hw reboot）
        ("SWT", 1, "S"),
        ("Fatal NE", 1, "S"),
        ("Fatal JE", 1, "S"),
        ("HW Reboot", 1, "S"),
        ("KE", 1, "S"),
        ("Kernel (KE)", 1, "S"),
        ("Hang", 10, "S"),
    ],
)
def test_frequency_escalation_thresholds_and_single_event_s(label, count, expected):
    assert report_service.classify_event_risk_level(label, count) == expected


@pytest.mark.parametrize(
    ("label", "count"),
    [
        ("NONE", 5),
        ("KERNEL_INFO", 5),
        ("REJECT", 5),
        ("UNKNOWN", 10),
        ("Reboot", 10),
        ("其他", 10),
        ("", 10),
        (None, 10),
    ],
)
def test_word_boundary_and_unknown_never_fold_to_a_or_b(label, count):
    assert report_service.classify_event_risk_level(label, count) is None


def test_non_positive_or_invalid_count_returns_none():
    assert report_service.classify_event_risk_level("ANR", 0) is None
    assert report_service.classify_event_risk_level("ANR", -1) is None
    assert report_service.classify_event_risk_level("ANR", None) is None


def _row(*, subtype: str, risk_level: str) -> SimpleNamespace:
    return SimpleNamespace(event_subtype=subtype, risk_level=risk_level)


def test_v2_group_aggregation_applies_frequency_escalation():
    aggregate = delivery_v2_module._aggregate_group_risk_label

    # ANR × 10（单事件存 B）→ 升 A；ANR × 9 保持 B
    assert aggregate([_row(subtype="ANR", risk_level="B") for _ in range(10)]) == "A"
    assert aggregate([_row(subtype="ANR", risk_level="B") for _ in range(9)]) == "B"
    assert aggregate([_row(subtype="JE", risk_level="B") for _ in range(3)]) == "A"
    assert aggregate([_row(subtype="NE", risk_level="B") for _ in range(2)]) == "A"

    # 不降级单事件 S：同组即使含高频 ANR 也必须保持 S
    rows_with_s = [_row(subtype="SWT", risk_level="S")] + [
        _row(subtype="ANR", risk_level="B") for _ in range(10)
    ]
    assert aggregate(rows_with_s) == "S"


def test_v2_group_aggregation_keeps_unknown_as_unknown():
    aggregate = delivery_v2_module._aggregate_group_risk_label

    assert aggregate([_row(subtype="NONE", risk_level="UNKNOWN") for _ in range(5)]) == "UNKNOWN"
    assert aggregate([_row(subtype="KERNEL_INFO", risk_level="UNKNOWN") for _ in range(5)]) == "UNKNOWN"
    assert aggregate([_row(subtype="REJECT", risk_level="UNKNOWN") for _ in range(5)]) == "UNKNOWN"
    assert aggregate([_row(subtype="UNKNOWN", risk_level="UNKNOWN") for _ in range(10)]) == "UNKNOWN"


def test_legacy_v1_classify_subtype_behavior_unchanged():
    assert report_service._classify_subtype("ANR", 10) == "A"
    assert report_service._classify_subtype("ANR", 9) == "B"
    assert report_service._classify_subtype("JE", 3) == "A"
    assert report_service._classify_subtype("NE", 2) == "A"
    # V1 存量行为：未知默认折 B（U5 明确不动旧私有函数）
    assert report_service._classify_subtype("UNKNOWN_EVENT", 1) == "B"
