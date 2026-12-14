"""ADR-0079 / #4467：Aging DDR 专项结果结构化投影、JobArtifact 幂等登记与受控下载测试。"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from backend.api.routes.specialty_results import (
    download_plan_run_specialty_artifact,
    get_plan_run_aging_ddr_results,
)
from backend.services.errors import NotFound
from backend.services.plan_run_job_detail import (
    _MAX_TRACE_OUTPUT_PREVIEW_CHARS,
    build_plan_run_job_timeline,
)
from backend.services.specialty_result_projection import (
    AGING_DDR_ARTIFACT_TYPE_CSV,
    AGING_DDR_ARTIFACT_TYPE_JSON,
    build_aging_ddr_run_summary,
    extract_plan_target_rounds,
    parse_aging_ddr_finish_output,
    register_specialty_artifacts_from_traces,
    resolve_aging_ddr_artifact_download_uri,
)


def _sample_finish_output(
    *,
    final_status: str = "PASS",
    report_result: str = "PASS",
    current_module_pass: int = 7,
    module_pass_count: int = 7,
    ddr_test_flag: str = "ddr test flag = 1",
    last_error: str = "",
    detail_uri: str | None = "/mnt/stp-aee/aging-ddr/P525AA/results/run1.json",
    csv_uri: str | None = "/mnt/stp-aee/aging-ddr/P525AA/results/run1.csv",
    csv_bytes: int = 6960,
) -> str:
    payload = {
        "success": True,
        "metrics": {
            "run_id": "aging_ddr_test_1",
            "final_status": final_status,
            "pipeline_status": "COMPLETED" if final_status == "PASS" else "FAILED",
            "stage_status": f"DDR:DONE_{final_status}" if final_status in ("PASS", "FAIL") else "DDR:RUNNING",
            "report_result": report_result,
            "last_error": last_error,
            "current_module_pass": current_module_pass,
            "module_pass_count": module_pass_count,
            "current_reboot_count": 1,
            "ddr_test_flag": ddr_test_flag,
            "csv_filename": "ddr_report_2026-12-11_22:20:00.csv" if csv_uri else "",
            "csv_bytes": csv_bytes if csv_uri else 0,
        },
        "detail_uri": detail_uri,
        "csv_uri": csv_uri,
    }
    return json.dumps(payload, ensure_ascii=False)


class TestParseAgingDdrOutput:
    def test_valid_json_and_trailing_json_line(self):
        raw = _sample_finish_output()
        parsed = parse_aging_ddr_finish_output(raw)
        assert parsed is not None
        assert parsed["metrics"]["final_status"] == "PASS"
        assert parsed["csv_uri"].endswith(".csv")

        multiline = "PROGRESS step1\n" + raw
        parsed2 = parse_aging_ddr_finish_output(multiline)
        assert parsed2 is not None
        assert parsed2["metrics"]["current_module_pass"] == 7

    def test_invalid_or_unrelated_output_returns_none(self):
        assert parse_aging_ddr_finish_output(None) is None
        assert parse_aging_ddr_finish_output("") is None
        assert parse_aging_ddr_finish_output("not json") is None
        assert parse_aging_ddr_finish_output('{"hello": "world"}') is None

    def test_extract_plan_target_rounds(self):
        snap = {
            "plan": {"specialty_key": "aging-ddr"},
            "steps": [
                {"step_key": "check_device", "script_name": "check_device", "params": {}},
                {
                    "step_key": "aging_ddr_setup",
                    "script_name": "aging_ddr_setup",
                    "params": {"mode": "AGING", "aging_module_pass_count": 7},
                },
            ],
        }
        assert extract_plan_target_rounds(snap) == 7
        assert extract_plan_target_rounds({}) is None


class TestBuildAgingDdrRunSummary:
    def test_missing_run_raises_not_found(self):
        db = AsyncMock()
        db.get.return_value = None
        with pytest.raises(NotFound):
            asyncio.run(build_aging_ddr_run_summary(db, 9999))

    def test_aggregates_pass_fail_incomplete_and_missing(self):
        pr = SimpleNamespace(
            id=2188,
            plan_id=378,
            plan_snapshot={
                "plan": {"specialty_key": "aging-ddr"},
                "steps": [
                    {
                        "step_key": "aging_ddr_setup",
                        "script_name": "aging_ddr_setup",
                        "params": {"aging_module_pass_count": 7},
                    }
                ],
            },
        )
        job_rows = [
            SimpleNamespace(id=101, device_id=1, host_id="h1", status="COMPLETED", device_serial="SER1"),
            SimpleNamespace(id=102, device_id=2, host_id="h1", status="FAILED", device_serial="SER2"),
            SimpleNamespace(id=103, device_id=3, host_id="h2", status="FAILED", device_serial="SER3"),
            SimpleNamespace(id=104, device_id=4, host_id="h2", status="FAILED", device_serial="SER4"),
        ]
        trace_rows = [
            SimpleNamespace(
                job_id=101,
                output=_sample_finish_output(final_status="PASS", current_module_pass=7),
                original_ts=None,
                id=1,
            ),
            SimpleNamespace(
                job_id=102,
                output=_sample_finish_output(
                    final_status="FAIL",
                    report_result="FAIL",
                    current_module_pass=7,
                    ddr_test_flag="",
                    last_error="Recovery flag check failed (/cache/ddr_test_flag):",
                ),
                original_ts=None,
                id=2,
            ),
            SimpleNamespace(
                job_id=103,
                output=_sample_finish_output(
                    final_status="INCOMPLETE",
                    report_result="",
                    current_module_pass=1,
                    csv_uri=None,
                    csv_bytes=0,
                ),
                original_ts=None,
                id=3,
            ),
        ]
        art_rows = [
            SimpleNamespace(id=501, job_id=101, artifact_type=AGING_DDR_ARTIFACT_TYPE_CSV, size_bytes=6960),
            SimpleNamespace(id=502, job_id=101, artifact_type=AGING_DDR_ARTIFACT_TYPE_JSON, size_bytes=None),
        ]

        db = AsyncMock()
        db.get.return_value = pr
        res_jobs = MagicMock()
        res_jobs.all.return_value = job_rows
        res_traces = MagicMock()
        res_traces.all.return_value = trace_rows
        res_arts = MagicMock()
        res_arts.all.return_value = art_rows
        db.execute.side_effect = [res_jobs, res_traces, res_arts]

        summary = asyncio.run(build_aging_ddr_run_summary(db, 2188))
        assert summary.plan_run_id == 2188
        assert summary.specialty_key == "aging-ddr"
        assert summary.total_devices == 4
        assert summary.target_rounds == 7
        assert summary.pass_count == 1
        assert summary.fail_count == 1
        assert summary.incomplete_count == 1
        assert summary.no_result_count == 1
        assert summary.full_rounds_completed_count == 2
        assert summary.csv_available_count == 2
        assert summary.json_available_count == 3
        assert summary.round_distribution == {"7/7": 2, "1/7": 1, "未上报": 1}

        by_job = {d.job_id: d for d in summary.devices}
        assert by_job[101].csv_artifact_id == 501
        assert by_job[101].detail_artifact_id == 502
        assert by_job[101].has_csv is True
        assert by_job[102].last_error == "Recovery flag check failed (/cache/ddr_test_flag):"
        assert by_job[103].has_csv is False
        assert by_job[103].has_detail_json is True
        assert by_job[104].source == "none"


class TestDownloadAndRegistration:
    def test_download_rejects_mismatched_job_or_outside_root(self):
        db = AsyncMock()
        db.get.return_value = SimpleNamespace(id=10, plan_run_id=999)
        with pytest.raises(NotFound):
            asyncio.run(resolve_aging_ddr_artifact_download_uri(db, run_id=1, job_id=10, kind="csv"))

        with pytest.raises(HTTPException) as ctx:
            asyncio.run(
                download_plan_run_specialty_artifact(1, 10, "csv", db=db, _current_user=MagicMock())
            )
        assert ctx.value.status_code == 404

    def test_download_serves_csv_from_step_trace_fallback_within_root(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            csv_path = Path(tmpdir) / "aging-ddr" / "P525AA" / "results" / "r1.csv"
            csv_path.parent.mkdir(parents=True)
            csv_path.write_text("Result,PASS\n", encoding="utf-8")

            db = AsyncMock()
            db.get.return_value = SimpleNamespace(id=10, plan_run_id=2188)
            r_art = MagicMock()
            r_art.scalar_one_or_none.return_value = None
            r_trace = MagicMock()
            r_trace.scalars.return_value.all.return_value = [
                _sample_finish_output(csv_uri=str(csv_path), detail_uri=None)
            ]
            db.execute.side_effect = [r_art, r_trace]

            with patch.dict("os.environ", {"STP_AEE_NFS_ROOT": tmpdir}):
                resp = asyncio.run(
                    download_plan_run_specialty_artifact(
                        2188, 10, "csv", db=db, _current_user=MagicMock()
                    )
                )
            assert Path(resp.path) == csv_path.resolve()
            assert resp.filename == "r1.csv"
            assert "text/csv" in (resp.media_type or "")

    def test_download_blocks_path_traversal_outside_root(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db = AsyncMock()
            db.get.return_value = SimpleNamespace(id=10, plan_run_id=2188)
            r_art = MagicMock()
            r_art.scalar_one_or_none.return_value = "/etc/passwd"
            db.execute.return_value = r_art

            with patch.dict("os.environ", {"STP_AEE_NFS_ROOT": tmpdir}):
                with pytest.raises(HTTPException) as ctx:
                    asyncio.run(
                        download_plan_run_specialty_artifact(
                            2188, 10, "json", db=db, _current_user=MagicMock()
                        )
                    )
            assert ctx.value.status_code == 400

    def test_register_specialty_artifacts_from_traces_idempotent_and_safe(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            valid_json = str(Path(tmpdir) / "aging-ddr" / "P525AA" / "results" / "a.json")
            valid_csv = str(Path(tmpdir) / "aging-ddr" / "P525AA" / "results" / "a.csv")
            traces = [
                {
                    "job_id": 215183,
                    "step_id": "aging_ddr_finish",
                    "status": "COMPLETED",
                    "output": _sample_finish_output(detail_uri=valid_json, csv_uri=valid_csv),
                },
                {
                    "job_id": 215184,
                    "step_id": "aging_ddr_finish",
                    "status": "COMPLETED",
                    "output": _sample_finish_output(detail_uri="/etc/shadow", csv_uri=None),
                },
                {
                    "job_id": 215185,
                    "step_id": "check_device",
                    "status": "COMPLETED",
                    "output": '{"success": true}',
                },
            ]
            db = AsyncMock()
            exec_res = MagicMock()
            exec_res.rowcount = 1
            db.execute.return_value = exec_res

            with patch.dict("os.environ", {"STP_AEE_NFS_ROOT": tmpdir}):
                inserted = asyncio.run(register_specialty_artifacts_from_traces(db, traces))
            # 仅 job 215183 的 json + csv 两条合法路径入库，/etc/shadow 被白名单跳过
            assert inserted == 2
            assert db.execute.await_count == 2

    def test_route_returns_404_when_plan_run_missing(self):
        db = AsyncMock()
        db.get.return_value = None
        with pytest.raises(HTTPException) as ctx:
            asyncio.run(get_plan_run_aging_ddr_results(99999, db=db, _current_user=MagicMock()))
        assert ctx.value.status_code == 404


class TestJobTimelineOutputPreview:
    def test_timeline_populates_bounded_output_preview(self):
        pr = SimpleNamespace(id=2188, plan_snapshot={})
        job = SimpleNamespace(id=215183, plan_run_id=2188)
        long_output = "x" * (_MAX_TRACE_OUTPUT_PREVIEW_CHARS + 500)
        trace_rows = [
            SimpleNamespace(
                id=1,
                stage="teardown",
                step_id="aging_ddr_finish",
                event_type="COMPLETED",
                status="COMPLETED",
                exit_code=0,
                error_message=None,
                output=long_output,
                original_ts=None,
                created_at=None,
            ),
            SimpleNamespace(
                id=2,
                stage="init",
                step_id="check_device",
                event_type="STARTED",
                status="RUNNING",
                exit_code=None,
                error_message=None,
                output=None,
                original_ts=None,
                created_at=None,
            ),
        ]

        db = MagicMock()
        db.get.side_effect = [pr, job]
        res_count = MagicMock()
        res_count.scalar_one.return_value = 2
        res_rows = MagicMock()
        res_rows.all.return_value = trace_rows
        db.execute.side_effect = [res_count, res_rows]

        timeline = build_plan_run_job_timeline(db, 2188, 215183)
        assert len(timeline.items) == 2
        first, second = timeline.items
        assert first.has_output is True
        assert first.output_preview is not None
        assert len(first.output_preview) == _MAX_TRACE_OUTPUT_PREVIEW_CHARS + 1
        assert first.output_preview.endswith("…")
        assert second.has_output is False
        assert second.output_preview is None
