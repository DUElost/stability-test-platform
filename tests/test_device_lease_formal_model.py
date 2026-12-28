"""离线模型检查回归测试：设备租约 × 归还欠账 × 退役/复役状态机（ADR-0019 / ADR-0057 / ADR-0061）。"""
from __future__ import annotations

import ast
from pathlib import Path

from tools.dev import verify_device_lease_model as model

_REPO_ROOT = Path(__file__).resolve().parents[1]


def test_formal_model_baseline_exhaustive_check():
    """在有界范围内全量穷举并发交错，I1–I6 零违例且状态空间非退化。"""
    res = model.run_model_check()
    assert res.ok, model.format_counterexample(res)
    assert res.states_explored >= 150, f"可达状态数过少（{res.states_explored}），检查模型是否退化"
    assert res.transitions_explored >= 500, f"状态转移数过少（{res.transitions_explored}）"


def test_formal_model_fault_injection_self_test():
    """7 组关键防线故障注入（含 #4610 两处真实缺陷复刻）必须各自触发对应不变量并输出最短反例路径。"""
    assert "drop_unretire_host_id_guard" in model.FAULT_EXPECTATIONS
    assert "bump_gen_before_active_lease_check" in model.FAULT_EXPECTATIONS
    for fault_name, expected_inv in model.FAULT_EXPECTATIONS.items():
        res = model.run_model_check(fault=fault_name)
        assert not res.ok, f"故障注入 {fault_name} 意外通过，模型失去判别力"
        assert expected_inv in res.violated_invariants, (
            f"{fault_name}: 期望命中 {expected_inv}，实际命中 {res.violated_invariants}"
        )
        assert len(res.counterexample) >= 2, f"{fault_name}: 缺少最短反例路径"
        rendered = model.format_counterexample(res)
        assert expected_inv in rendered


def test_formal_model_emergency_release_is_non_tautological():
    """#4610：正常路径（fault=None）必须真实触发 emergency_release_job_lease 转移，消除 I6 重言式。"""
    diagram = model.render_mermaid_statechart()
    assert "emergency_release_job_lease_clean" in diagram
    assert "emergency_release_job_lease_with_debt" in diagram


def test_formal_model_mermaid_statechart_renders():
    """抽象状态转移投影能生成合法 Mermaid stateDiagram-v2。"""
    diagram = model.render_mermaid_statechart()
    assert diagram.startswith("stateDiagram-v2\n")
    assert "[*] --> ACTIVE_H1_NONE_CLEAN" in diagram
    assert "ACTIVE_H1_JOB_CLEAN" in diagram
    assert "ACTIVE_H1_SCRIPT_CLEAN" in diagram
    assert "ACTIVE_H1_DEBT_DEBT" in diagram
    assert "RETIRED_H0_NONE_DEBT" in diagram


def test_formal_model_covered_source_symbols_exist():
    """漂移守卫：模型声明覆盖的 4 份真源文件与函数签名必须持续存在。"""
    for rel_path, fn_names in model.COVERED_SOURCE_ANCHORS.items():
        path = _REPO_ROOT / rel_path
        assert path.is_file(), f"模型覆盖的真源文件已移动或删除：{rel_path}"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel_path)
        defined = {
            node.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        missing = [fn for fn in fn_names if fn not in defined]
        assert not missing, (
            f"{rel_path} 缺少模型覆盖的函数 {missing}——请同步更新 "
            "tools/dev/verify_device_lease_model.py 与 SYNC_COMMIT"
        )
