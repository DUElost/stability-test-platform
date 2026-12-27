"""ADR-0025 Sprint 4: scan/merge/extract 端点 + 终态触发测试。

覆盖：
- POST /plan-runs/{run_id}/dedup/scan（enqueue scan_task 轮次链 + 离线拒绝）
- GET /plan-runs/{run_id}/dedup/status（空 + 有产物）
- POST /plan-runs/{run_id}/dedup/merge（无 scan 产物 409 + 带轮次触发）
- POST /plan-runs/{run_id}/dedup/extract（无 merge 产物 409 + 正常提取）
- crash-details 端点（空 + 有数据）
- 终态触发 helper（should_trigger_dedup + enqueue mock）
"""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.services.run_console import RunConsole


@pytest.fixture(autouse=True)
def reset_run_console_singleton():
    RunConsole._reset_for_tests()
    yield
    RunConsole._reset_for_tests()


class TestScanEndpoint:
    """POST /api/v1/plan-runs/{run_id}/dedup/scan"""

    def test_unauthenticated_returns_401(self, client):
        resp = client.post("/api/v1/plan-runs/1/dedup/scan")
        assert resp.status_code == 401

    def test_scan_no_jobs_returns_400(
        self, client, auth_headers, db_session, sample_plan_run
    ):
        resp = client.post(
            f"/api/v1/plan-runs/{sample_plan_run.id}/dedup/scan",
            headers=auth_headers,
        )
        assert resp.status_code == 400
        assert "no jobs" in resp.json()["detail"].lower()

    def test_scan_enqueues_scan_task_for_online_hosts(
        self, client, auth_headers, db_session,
        sample_plan_run, sample_plan, sample_device, sample_host,
    ):
        from backend.models.job import JobInstance
        from backend.models.enums import JobStatus

        job = JobInstance(
            plan_run_id=sample_plan_run.id,
            plan_id=sample_plan.id,
            device_id=sample_device.id,
            host_id=sample_host.id,
            status=JobStatus.COMPLETED.value,
            pipeline_def={"lifecycle": {"init": [], "teardown": []}},
        )
        db_session.add(job)
        db_session.commit()

        with patch(
            "backend.services.dedup_scan.enqueue_dedup_terminal_async",
            new=AsyncMock(),
        ) as mock_enqueue:
            resp = client.post(
                f"/api/v1/plan-runs/{sample_plan_run.id}/dedup/scan",
                headers=auth_headers,
            )

        assert resp.status_code == 200
        body = resp.json()["data"]
        assert body["enqueued"] == "scan_task"
        assert body["is_final"] is False
        assert str(sample_host.id) in body["triggered_hosts"]
        assert body["skipped_offline"] == []
        mock_enqueue.assert_awaited_once_with(sample_plan_run.id, is_final=False, allow_retired=False)

    def test_scan_lists_all_online_hosts_then_enqueues_once(
        self, client, auth_headers, db_session,
        sample_plan_run, sample_plan, sample_device, sample_host,
    ):
        from backend.models.enums import HostStatus, JobStatus
        from backend.models.host import Device, Host
        from backend.models.job import JobInstance

        host_b = Host(
            id="201",
            hostname="test-host-201",
            name="test-host-b",
            ip="192.0.2.201",
            ip_address="192.0.2.201",
            status=HostStatus.ONLINE.value,
            last_heartbeat=datetime.now(timezone.utc),
        )
        device_b = Device(serial="test-device-b", host_id=host_b.id, status="ONLINE")
        db_session.add_all([host_b, device_b])
        db_session.flush()
        db_session.add_all([
            JobInstance(
                plan_run_id=sample_plan_run.id,
                plan_id=sample_plan.id,
                device_id=sample_device.id,
                host_id=sample_host.id,
                status=JobStatus.COMPLETED.value,
                pipeline_def={"lifecycle": {"init": [], "teardown": []}},
            ),
            JobInstance(
                plan_run_id=sample_plan_run.id,
                plan_id=sample_plan.id,
                device_id=device_b.id,
                host_id=host_b.id,
                status=JobStatus.COMPLETED.value,
                pipeline_def={"lifecycle": {"init": [], "teardown": []}},
            ),
        ])
        db_session.commit()

        with patch(
            "backend.services.dedup_scan.enqueue_dedup_terminal_async",
            new=AsyncMock(),
        ) as mock_enqueue:
            resp = client.post(
                f"/api/v1/plan-runs/{sample_plan_run.id}/dedup/scan",
                headers=auth_headers,
            )

        assert resp.status_code == 200
        body = resp.json()["data"]
        assert set(body["triggered_hosts"]) == {str(sample_host.id), str(host_b.id)}
        assert body["enqueued"] == "scan_task"
        mock_enqueue.assert_awaited_once_with(sample_plan_run.id, is_final=False, allow_retired=False)

    def test_scan_rejects_when_all_hosts_offline(
        self, client, auth_headers, db_session,
        sample_plan_run, sample_plan, sample_device, sample_offline_host,
    ):
        from backend.models.job import JobInstance
        from backend.models.enums import JobStatus

        job = JobInstance(
            plan_run_id=sample_plan_run.id,
            plan_id=sample_plan.id,
            device_id=sample_device.id,
            host_id=sample_offline_host.id,
            status=JobStatus.PENDING.value,
            pipeline_def={"lifecycle": {"init": [], "teardown": []}},
        )
        db_session.add(job)
        db_session.commit()

        with patch(
            "backend.services.dedup_scan.enqueue_dedup_terminal_async",
            new=AsyncMock(),
        ) as mock_enqueue:
            resp = client.post(
                f"/api/v1/plan-runs/{sample_plan_run.id}/dedup/scan",
                headers=auth_headers,
            )

        assert resp.status_code == 409
        assert "online" in resp.json()["detail"].lower()
        mock_enqueue.assert_not_awaited()

    def test_scan_enqueue_failure_returns_503_not_false_success(
        self, client, auth_headers, db_session,
        sample_plan_run, sample_plan, sample_device, sample_host,
    ):
        """#1274: 入队失败不得回 200 "enqueued"（假成功）。"""
        from backend.models.job import JobInstance
        from backend.models.enums import JobStatus

        job = JobInstance(
            plan_run_id=sample_plan_run.id,
            plan_id=sample_plan.id,
            device_id=sample_device.id,
            host_id=sample_host.id,
            status=JobStatus.COMPLETED.value,
            pipeline_def={"lifecycle": {"init": [], "teardown": []}},
        )
        db_session.add(job)
        db_session.commit()

        with patch(
            "backend.services.dedup_scan.enqueue_dedup_terminal_async",
            new=AsyncMock(return_value=False),
        ):
            resp = client.post(
                f"/api/v1/plan-runs/{sample_plan_run.id}/dedup/scan",
                headers=auth_headers,
            )

        assert resp.status_code == 503, resp.text
        assert "enqueue failed" in resp.json()["detail"]

    def test_scan_targeted_host_ids_filters_hosts_and_passes_target_host_ids(
        self, client, auth_headers, db_session,
        sample_plan_run, sample_plan, sample_device, sample_host,
    ):
        """定向补扫：传入 host_ids 时仅触发子集并透传去重后的 target_host_ids。"""
        from backend.models.enums import HostStatus, JobStatus
        from backend.models.host import Device, Host
        from backend.models.job import JobInstance

        host_b = Host(
            id="202",
            hostname="test-host-202",
            name="test-host-b",
            ip="192.0.2.202",
            ip_address="192.0.2.202",
            status=HostStatus.ONLINE.value,
            last_heartbeat=datetime.now(timezone.utc),
        )
        device_b = Device(serial="test-device-202", host_id=host_b.id, status="ONLINE")
        db_session.add_all([host_b, device_b])
        db_session.flush()
        db_session.add_all([
            JobInstance(
                plan_run_id=sample_plan_run.id,
                plan_id=sample_plan.id,
                device_id=sample_device.id,
                host_id=sample_host.id,
                status=JobStatus.COMPLETED.value,
                pipeline_def={"lifecycle": {"init": [], "teardown": []}},
            ),
            JobInstance(
                plan_run_id=sample_plan_run.id,
                plan_id=sample_plan.id,
                device_id=device_b.id,
                host_id=host_b.id,
                status=JobStatus.COMPLETED.value,
                pipeline_def={"lifecycle": {"init": [], "teardown": []}},
            ),
        ])
        db_session.commit()

        with patch(
            "backend.services.dedup_scan.enqueue_dedup_terminal_async",
            new=AsyncMock(return_value=True),
        ) as mock_enqueue:
            resp = client.post(
                f"/api/v1/plan-runs/{sample_plan_run.id}/dedup/scan",
                params=[("host_ids", host_b.id), ("host_ids", f" {host_b.id} ")],
                headers=auth_headers,
            )

        assert resp.status_code == 200, resp.text
        body = resp.json()["data"]
        assert body["triggered_hosts"] == [host_b.id]
        assert body["skipped_offline"] == []
        mock_enqueue.assert_awaited_once_with(
            sample_plan_run.id,
            is_final=False,
            allow_retired=False,
            target_host_ids=[host_b.id],
        )

    def test_scan_targeted_unknown_or_empty_host_ids_returns_400(
        self, client, auth_headers, db_session,
        sample_plan_run, sample_plan, sample_device, sample_host,
    ):
        """定向补扫：未知 host_id 或空白 host_ids 返回 400 且不入队。"""
        from backend.models.enums import JobStatus
        from backend.models.job import JobInstance

        db_session.add(JobInstance(
            plan_run_id=sample_plan_run.id,
            plan_id=sample_plan.id,
            device_id=sample_device.id,
            host_id=sample_host.id,
            status=JobStatus.COMPLETED.value,
            pipeline_def={"lifecycle": {"init": [], "teardown": []}},
        ))
        db_session.commit()

        with patch(
            "backend.services.dedup_scan.enqueue_dedup_terminal_async",
            new=AsyncMock(return_value=True),
        ) as mock_enqueue:
            resp_unknown = client.post(
                f"/api/v1/plan-runs/{sample_plan_run.id}/dedup/scan",
                params=[("host_ids", "host-not-in-run")],
                headers=auth_headers,
            )
            resp_blank = client.post(
                f"/api/v1/plan-runs/{sample_plan_run.id}/dedup/scan",
                params=[("host_ids", "   ")],
                headers=auth_headers,
            )

        assert resp_unknown.status_code == 400
        assert resp_unknown.json()["detail"]["code"] == "unknown_scan_host_ids"
        assert resp_unknown.json()["detail"]["unknown_host_ids"] == ["host-not-in-run"]
        assert resp_blank.status_code == 400
        mock_enqueue.assert_not_awaited()

    def test_scan_targeted_offline_host_returns_409(
        self, client, auth_headers, db_session,
        sample_plan_run, sample_plan, sample_device, sample_host, sample_offline_host,
    ):
        """即使 run 里有其它 ONLINE 主机，定向补扫离线主机仍返回 409。"""
        from backend.models.enums import JobStatus
        from backend.models.host import Device
        from backend.models.job import JobInstance

        dev_off = Device(
            serial="test-device-off-targeted",
            host_id=sample_offline_host.id,
            status="OFFLINE",
        )
        db_session.add(dev_off)
        db_session.flush()
        db_session.add_all([
            JobInstance(
                plan_run_id=sample_plan_run.id,
                plan_id=sample_plan.id,
                device_id=sample_device.id,
                host_id=sample_host.id,
                status=JobStatus.COMPLETED.value,
                pipeline_def={"lifecycle": {"init": [], "teardown": []}},
            ),
            JobInstance(
                plan_run_id=sample_plan_run.id,
                plan_id=sample_plan.id,
                device_id=dev_off.id,
                host_id=sample_offline_host.id,
                status=JobStatus.COMPLETED.value,
                pipeline_def={"lifecycle": {"init": [], "teardown": []}},
            ),
        ])
        db_session.commit()

        with patch(
            "backend.services.dedup_scan.enqueue_dedup_terminal_async",
            new=AsyncMock(return_value=True),
        ) as mock_enqueue:
            resp = client.post(
                f"/api/v1/plan-runs/{sample_plan_run.id}/dedup/scan",
                params=[("host_ids", sample_offline_host.id)],
                headers=auth_headers,
            )

        assert resp.status_code == 409
        mock_enqueue.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_enqueue_dedup_terminal_async_distinct_saq_key_for_targeted_hosts(self):
        """定向补扫 SAQ key 独立于全池 key，且对输入顺序幂等。"""
        from backend.services.dedup_scan import enqueue_dedup_terminal_async

        enqueued_jobs = []
        queue = MagicMock()

        async def _capture(job):
            enqueued_jobs.append(job)
            return job

        queue.enqueue = AsyncMock(side_effect=_capture)
        with patch("backend.core.task_queue.get_queue", return_value=queue):
            assert await enqueue_dedup_terminal_async(77, is_final=False) is True
            assert await enqueue_dedup_terminal_async(
                77, is_final=False, target_host_ids=["host-b", "host-a"],
            ) is True
            assert await enqueue_dedup_terminal_async(
                77, is_final=False, target_host_ids=["host-a", "host-b", "host-a"],
            ) is True

        full_job, target_job_1, target_job_2 = enqueued_jobs
        assert full_job.key == "scan:77:inc"
        assert "target_host_ids" not in full_job.kwargs
        assert target_job_1.key.startswith("scan:77:inc:h")
        assert target_job_1.key == target_job_2.key
        assert target_job_1.kwargs["target_host_ids"] == ["host-a", "host-b"]

    @pytest.mark.asyncio
    async def test_enqueue_dedup_terminal_async_skip_upload_mark_key_and_kwarg(self):
        """#4495: skip_upload_mark=True 使用独立 SAQ key 并透传给 scan_task。"""
        from backend.services.dedup_scan import enqueue_dedup_terminal_async

        enqueued_jobs = []
        queue = MagicMock()
        queue.enqueue = AsyncMock(side_effect=lambda job: (enqueued_jobs.append(job) or job))
        with patch("backend.core.task_queue.get_queue", return_value=queue):
            assert await enqueue_dedup_terminal_async(
                78, is_final=True, target_host_ids=["host-a"], skip_upload_mark=True,
            ) is True

        assert len(enqueued_jobs) == 1
        job = enqueued_jobs[0]
        assert job.key.endswith(":noupload")
        assert job.kwargs["skip_upload_mark"] is True
        assert job.kwargs["target_host_ids"] == ["host-a"]

    def test_scan_endpoint_forwards_skip_upload_mark(
        self, client, auth_headers, db_session,
        sample_plan_run, sample_plan, sample_device, sample_host,
    ):
        """#4495: POST /{run_id}/dedup/scan?skip_upload_mark=true 透传给 enqueue_dedup_terminal_async。"""
        from backend.models.enums import JobStatus
        from backend.models.job import JobInstance

        db_session.add(JobInstance(
            plan_run_id=sample_plan_run.id,
            plan_id=sample_plan.id,
            device_id=sample_device.id,
            host_id=sample_host.id,
            status=JobStatus.COMPLETED.value,
            pipeline_def={"lifecycle": {"init": [], "teardown": []}},
        ))
        db_session.commit()

        with patch(
            "backend.services.dedup_scan.enqueue_dedup_terminal_async",
            new=AsyncMock(return_value=True),
        ) as mock_enqueue:
            resp = client.post(
                f"/api/v1/plan-runs/{sample_plan_run.id}/dedup/scan",
                params={"is_final": "true", "skip_upload_mark": "true"},
                headers=auth_headers,
            )

        assert resp.status_code == 200, resp.text
        mock_enqueue.assert_awaited_once()
        assert mock_enqueue.await_args.kwargs["skip_upload_mark"] is True


class TestDedupStatusEndpoint:
    """GET /api/v1/plan-runs/{run_id}/dedup/status"""

    def test_empty_status(self, client, auth_headers, sample_plan_run):
        resp = client.get(
            f"/api/v1/plan-runs/{sample_plan_run.id}/dedup/status",
            headers=auth_headers,
        )
        assert resp.status_code == 200
        body = resp.json()["data"]
        assert body["plan_run_id"] == sample_plan_run.id
        assert body["artifacts"] == []
        assert body["archive"] is None
        assert body["scan_failed"] is False

    def test_status_includes_archive_and_scan_failed(
        self, client, auth_headers, db_session, sample_plan_run,
    ):
        sample_plan_run.run_context = {
            "archive": {
                "hosts_triggered": 3,
                "hosts_with_artifacts": 0,
                "scan_artifacts_registered": 0,
                "hosts_not_acked": 1,
            },
        }
        sample_plan_run.result_summary = {"scan_failed": True}
        db_session.commit()

        resp = client.get(
            f"/api/v1/plan-runs/{sample_plan_run.id}/dedup/status",
            headers=auth_headers,
        )
        assert resp.status_code == 200
        body = resp.json()["data"]
        assert body["archive"]["hosts_triggered"] == 3
        assert body["archive"]["hosts_with_artifacts"] == 0
        assert body["archive"]["hosts_not_acked"] == 1
        assert body["scan_failed"] is True

    def test_unknown_archive_keys_pass_through(
        self, client, auth_headers, db_session, sample_plan_run,
    ):
        """``archive`` 的未知键必须原样返回（``DedupScanArchiveOut`` 声明 extra="allow"）。

        该段是自由 JSONB，写入方可能先于响应模型演进（正规化前它是裸 dict，未知键天然
        透传）。若哪天有人去掉 ``extra="allow"``，Pydantic 会**静默丢弃**新键——界面会把
        "字段消失"读成"没有缺口"，比直接报错更难查。这条用例就是拦这个的。
        """
        sample_plan_run.run_context = {
            "archive": {
                "hosts_triggered": 2,
                "hosts_with_artifacts": 2,
                "scan_artifacts_registered": 4,
                "hosts_not_acked": 0,
                "future_key": "must-survive",
            },
        }
        db_session.commit()

        resp = client.get(
            f"/api/v1/plan-runs/{sample_plan_run.id}/dedup/status",
            headers=auth_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["data"]["archive"]["future_key"] == "must-survive"


class TestMergeEndpoint:
    """POST /api/v1/plan-runs/{run_id}/dedup/merge"""

    def test_no_scan_result_returns_409(self, client, auth_headers, sample_plan_run):
        resp = client.post(
            f"/api/v1/plan-runs/{sample_plan_run.id}/dedup/merge",
            json={},
            headers=auth_headers,
        )
        assert resp.status_code == 409
        assert "scan first" in resp.json()["detail"].lower()

    def test_failed_plan_run_manual_merge_allowed(
        self, client, auth_headers, db_session, sample_plan_run, monkeypatch,
    ):
        """#697 / ADR-0028 D2: FAILED 手动 merge 不 409，且传 allow_failed=True。"""
        from backend.models.enums import PlanRunStatus
        from backend.models.plan_run_artifact import PlanRunArtifact

        round_id = "2026-09-08T12:00:00+00:00"
        floor = datetime.fromisoformat(round_id)
        db_session.add(PlanRunArtifact(
            plan_run_id=sample_plan_run.id,
            host_id="host-1",
            storage_uri="/tmp/host1_Result_org.xls",
            artifact_type="scan_result_xls",
            size_bytes=100,
            scan_round_id=round_id,
            created_at=floor,
        ))
        sample_plan_run.status = PlanRunStatus.FAILED.value
        db_session.commit()

        monkeypatch.setenv("STP_BACKEND_DEDUP_SCAN_PYTHON", "/usr/bin/python3")
        monkeypatch.setenv("STP_BACKEND_DEDUP_SCAN_SCRIPT", "/tmp/fake_scan.py")

        with patch(
            "backend.services.dedup_scan.run_merge_all_platforms_sync",
            return_value="ok",
        ) as merge_all:
            resp = client.post(
                f"/api/v1/plan-runs/{sample_plan_run.id}/dedup/merge",
                json={},
                headers=auth_headers,
            )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["status"] == "ok"
        assert merge_all.call_args.kwargs.get("allow_failed") is True

    def test_merge_passes_resolved_round_to_merge_all(
        self, client, auth_headers, db_session, sample_plan_run, monkeypatch,
    ):
        """#1077: manual merge resolves a round and calls merge-all with it."""
        from backend.models.plan_run_artifact import PlanRunArtifact

        round_id = "2026-09-08T12:00:00+00:00"
        floor = datetime.fromisoformat(round_id)
        db_session.add(PlanRunArtifact(
            plan_run_id=sample_plan_run.id,
            host_id="host-1",
            storage_uri="/tmp/host1_Result_org.xls",
            artifact_type="scan_result_xls",
            size_bytes=100,
            scan_round_id=round_id,
            created_at=floor,
        ))
        db_session.commit()

        monkeypatch.setenv("STP_BACKEND_DEDUP_SCAN_PYTHON", "/usr/bin/python3")
        monkeypatch.setenv("STP_BACKEND_DEDUP_SCAN_SCRIPT", "/tmp/fake_scan.py")

        with patch(
            "backend.services.dedup_scan.run_merge_all_platforms_sync",
            return_value="ok",
        ) as merge_all:
            resp = client.post(
                f"/api/v1/plan-runs/{sample_plan_run.id}/dedup/merge",
                json={},
                headers=auth_headers,
            )

        assert resp.status_code == 200
        body = resp.json()["data"]
        assert body["status"] == "ok"
        assert body["scan_round_id"] == round_id
        merge_all.assert_called_once()
        kwargs = merge_all.call_args.kwargs
        assert kwargs["scan_round_id"] == round_id
        assert kwargs["round_started_at"] is not None
        # #3935：手动合并允许在终态窗口内补入最新轮缺报表的主机。
        assert kwargs["include_late_hosts"] is True

    def test_merge_env_unset_returns_503(self, client, auth_headers, monkeypatch, sample_plan_run, db_session):
        from backend.models.plan_run_artifact import PlanRunArtifact

        db_session.add(PlanRunArtifact(
            plan_run_id=sample_plan_run.id,
            host_id="host-1",
            storage_uri="/tmp/fake_scan.xls",
            artifact_type="scan_result_xls",
            size_bytes=100,
        ))
        db_session.commit()

        monkeypatch.delenv("STP_BACKEND_DEDUP_SCAN_PYTHON", raising=False)
        monkeypatch.delenv("STP_BACKEND_DEDUP_SCAN_SCRIPT", raising=False)
        monkeypatch.delenv("STP_DEDUP_SCAN_PYTHON", raising=False)  # 已移除
        monkeypatch.delenv("STP_DEDUP_SCAN_SCRIPT", raising=False)  # 已移除
        resp = client.post(
            f"/api/v1/plan-runs/{sample_plan_run.id}/dedup/merge",
            json={},
            headers=auth_headers,
        )
        assert resp.status_code == 503

    def test_merge_unisoc_only_current_allows_without_mtk_tool(
        self, client, auth_headers, monkeypatch, sample_plan_run, db_session,
    ):
        """仅含 unisoc CURRENT 分区时，未配 MTK 工具仍放行、只需 UNISOC GT 工具。"""
        from backend.models.issue_fact import PartitionMode
        from backend.models.plan_run_artifact import PlanRunArtifact

        round_id = "2026-12-01T12:00:00+00:00"
        floor = datetime.fromisoformat(round_id)
        db_session.add(PartitionMode(
            plan_run_id=sample_plan_run.id,
            platform="unisoc",
            mode="CURRENT",
        ))
        db_session.add(PlanRunArtifact(
            plan_run_id=sample_plan_run.id,
            host_id="host-u1",
            storage_uri="/tmp/dedup/1/scan/unisoc/host-u1_org.xls",
            artifact_type="scan_result_xls",
            size_bytes=100,
            scan_round_id=round_id,
            created_at=floor,
        ))
        db_session.commit()

        monkeypatch.delenv("STP_BACKEND_DEDUP_SCAN_PYTHON", raising=False)
        monkeypatch.delenv("STP_BACKEND_DEDUP_SCAN_SCRIPT", raising=False)

        with patch(
            "backend.api.routes.dedup.resolve_unisoc_merge_tool",
            return_value={"python": "/usr/bin/python3", "script": "/tmp/scan_result.py"},
        ), patch(
            "backend.services.dedup_scan.run_merge_all_platforms_sync",
            return_value="ok",
        ) as merge_all:
            resp = client.post(
                f"/api/v1/plan-runs/{sample_plan_run.id}/dedup/merge",
                json={},
                headers=auth_headers,
            )
        assert resp.status_code == 200, resp.text
        merge_all.assert_called_once()

    def test_merge_unisoc_only_current_missing_gt_tool_returns_503(
        self, client, auth_headers, monkeypatch, sample_plan_run, db_session,
    ):
        """仅含 unisoc CURRENT 分区且缺 UNISOC GT 工具时，即使有 MTK 工具也返回 503。"""
        from backend.models.issue_fact import PartitionMode
        from backend.models.plan_run_artifact import PlanRunArtifact

        round_id = "2026-12-01T12:00:00+00:00"
        floor = datetime.fromisoformat(round_id)
        db_session.add(PartitionMode(
            plan_run_id=sample_plan_run.id,
            platform="unisoc",
            mode="CURRENT",
        ))
        db_session.add(PlanRunArtifact(
            plan_run_id=sample_plan_run.id,
            host_id="host-u1",
            storage_uri="/tmp/dedup/1/scan/unisoc/host-u1_org.xls",
            artifact_type="scan_result_xls",
            size_bytes=100,
            scan_round_id=round_id,
            created_at=floor,
        ))
        db_session.commit()

        monkeypatch.setenv("STP_BACKEND_DEDUP_SCAN_PYTHON", "/usr/bin/python3")
        monkeypatch.setenv("STP_BACKEND_DEDUP_SCAN_SCRIPT", "/tmp/fake_scan.py")

        with patch(
            "backend.api.routes.dedup.resolve_unisoc_merge_tool",
            return_value=None,
        ):
            resp = client.post(
                f"/api/v1/plan-runs/{sample_plan_run.id}/dedup/merge",
                json={},
                headers=auth_headers,
            )
        assert resp.status_code == 503
        assert "unisoc merge tool not configured" in resp.json()["detail"].lower()


class TestExtractEndpoint:
    """POST /api/v1/plan-runs/{run_id}/dedup/extract"""

    def test_no_merge_result_returns_409(self, client, auth_headers, sample_plan_run):
        resp = client.post(
            f"/api/v1/plan-runs/{sample_plan_run.id}/dedup/extract",
            headers=auth_headers,
        )
        assert resp.status_code == 409
        assert "merge first" in resp.json()["detail"].lower()

    def test_nfs_root_unset_returns_503(self, client, auth_headers, monkeypatch, sample_plan_run, db_session):
        from backend.models.plan_run_artifact import PlanRunArtifact

        db_session.add(PlanRunArtifact(
            plan_run_id=sample_plan_run.id,
            host_id=None,
            storage_uri="/tmp/fake_merge.xls",
            artifact_type="merge_result_xls",
            size_bytes=200,
        ))
        db_session.commit()

        monkeypatch.delenv("STP_AEE_NFS_ROOT", raising=False)
        monkeypatch.delenv("STP_WATCHER_NFS_BASE_DIR", raising=False)
        monkeypatch.delenv("STP_AEE_CIFS_ROOT", raising=False)
        resp = client.post(
            f"/api/v1/plan-runs/{sample_plan_run.id}/dedup/extract",
            headers=auth_headers,
        )
        assert resp.status_code == 503
        assert "nfs root" in resp.json()["detail"].lower()


class TestCrashDetailsEndpoint:
    """GET /api/v1/plan-runs/{run_id}/crash-details"""

    def test_empty_crash_details(self, client, auth_headers, sample_plan_run):
        resp = client.get(
            f"/api/v1/plan-runs/{sample_plan_run.id}/crash-details",
            headers=auth_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["data"] == []

    def test_unauthenticated_returns_401(self, client):
        resp = client.get("/api/v1/plan-runs/1/crash-details")
        assert resp.status_code == 401


class TestDedupTriggerHelpers:
    """终态触发 helper 函数单测"""

    def test_should_trigger_dedup_disabled(self, monkeypatch):
        monkeypatch.setenv("STP_DEDUP_AUTO_SCAN", "0")
        from backend.services.dedup_scan import should_trigger_dedup
        assert should_trigger_dedup("FAILED") is False

    def test_should_trigger_dedup_non_terminal(self, monkeypatch):
        monkeypatch.setenv("STP_DEDUP_AUTO_SCAN", "1")
        from backend.services.dedup_scan import should_trigger_dedup
        assert should_trigger_dedup("RUNNING") is False

    def test_should_trigger_dedup_terminal(self, monkeypatch):
        monkeypatch.setenv("STP_DEDUP_AUTO_SCAN", "1")
        from backend.services.dedup_scan import should_trigger_dedup
        for status in ("SUCCESS", "PARTIAL_SUCCESS", "FAILED"):
            assert should_trigger_dedup(status) is True

    def test_enqueue_dedup_terminal_sync_swallows_errors(self, monkeypatch):
        from backend.services.dedup_scan import enqueue_dedup_terminal_sync

        def _boom(*a, **kw):
            raise RuntimeError("redis down")

        monkeypatch.setattr("backend.core.task_queue.enqueue_sync", _boom)
        # 不应抛异常
        enqueue_dedup_terminal_sync(42)

    @pytest.mark.asyncio
    async def test_enqueue_dedup_terminal_async_swallows_errors(self, monkeypatch):
        from backend.services.dedup_scan import enqueue_dedup_terminal_async

        def _boom():
            raise RuntimeError("redis down")

        monkeypatch.setattr("backend.core.task_queue.get_queue", _boom)
        # 不应抛异常，且返回 False 供用户触发路径显式报错（#1274）
        assert await enqueue_dedup_terminal_async(42) is False

    @pytest.mark.asyncio
    async def test_enqueue_dedup_terminal_async_returns_true_when_enqueued(self, monkeypatch):
        from backend.services.dedup_scan import enqueue_dedup_terminal_async

        queue = MagicMock()
        queue.enqueue = AsyncMock(return_value=MagicMock())
        monkeypatch.setattr("backend.core.task_queue.get_queue", lambda: queue)

        assert await enqueue_dedup_terminal_async(42) is True
        queue.enqueue.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_enqueue_dedup_terminal_async_deduped_key_is_success(
        self, monkeypatch, caplog,
    ):
        """#1274: SAQ 键去重（enqueue 返回 None）= 同轮任务已在队列，属幂等成功。"""
        from backend.services.dedup_scan import enqueue_dedup_terminal_async

        queue = MagicMock()
        queue.enqueue = AsyncMock(return_value=None)
        monkeypatch.setattr("backend.core.task_queue.get_queue", lambda: queue)

        with caplog.at_level("INFO"):
            assert await enqueue_dedup_terminal_async(42) is True
        assert "enqueue_dedup_terminal_async deduped" in caplog.text


class TestScanTriggerRetiredPolicy:
    """ADR-0038 D5：手动 scan 的退役语义（admin 显式透传 / 非 admin skipped_retired）。"""

    @staticmethod
    def _seed_retired_host_with_job(
        db_session, sample_plan_run, sample_plan, sample_device, active_host,
    ):
        from datetime import datetime, timezone

        from backend.models.enums import JobStatus
        from backend.models.host import Device, Host
        from backend.models.job import JobInstance

        retired = Host(
            id="h-scan-retired", hostname="h-scan-retired", status="ONLINE",
            retired_at=datetime.now(timezone.utc),
        )
        db_session.add(retired)
        db_session.flush()
        # uq_job_instance_plan_run_device：同一 Run 同一设备只允许一个 Job
        retired_device = Device(
            serial="dev-scan-retired", host_id=retired.id, status="OFFLINE",
        )
        db_session.add(retired_device)
        db_session.flush()
        for host_id, device_id in (
            (active_host.id, sample_device.id),
            (retired.id, retired_device.id),
        ):
            db_session.add(JobInstance(
                plan_run_id=sample_plan_run.id,
                plan_id=sample_plan.id,
                device_id=device_id,
                host_id=host_id,
                status=JobStatus.COMPLETED.value,
                pipeline_def={"lifecycle": {"init": [], "teardown": []}},
            ))
        db_session.commit()
        return retired

    def test_non_admin_retired_reported_and_not_passed_through(
        self, client, auth_headers, db_session,
        sample_plan_run, sample_plan, sample_device, sample_host,
    ):
        retired = self._seed_retired_host_with_job(
            db_session, sample_plan_run, sample_plan, sample_device, sample_host,
        )
        with patch(
            "backend.services.dedup_scan.enqueue_dedup_terminal_async",
            new=AsyncMock(),
        ) as mock_enqueue:
            resp = client.post(
                f"/api/v1/plan-runs/{sample_plan_run.id}/dedup/scan",
                headers=auth_headers,
            )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert str(sample_host.id) in data["triggered_hosts"]
        assert [r["host_id"] for r in data["skipped_retired"]] == [retired.id]
        assert mock_enqueue.await_args.kwargs["allow_retired"] is False

    def test_admin_retired_allowed_and_flag_passed_through(
        self, client, admin_headers, db_session,
        sample_plan_run, sample_plan, sample_device, sample_host,
    ):
        retired = self._seed_retired_host_with_job(
            db_session, sample_plan_run, sample_plan, sample_device, sample_host,
        )
        with patch(
            "backend.services.dedup_scan.enqueue_dedup_terminal_async",
            new=AsyncMock(),
        ) as mock_enqueue:
            resp = client.post(
                f"/api/v1/plan-runs/{sample_plan_run.id}/dedup/scan",
                headers=admin_headers,
            )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert retired.id in data["triggered_hosts"]
        assert data["skipped_retired"] == []
        assert mock_enqueue.await_args.kwargs["allow_retired"] is True
