"""#4080：Agent 本地原件异步供给协议（继承 #4046 P1–P4 + 正例/回归）。

P1–P4 取自探针 PR #4046（``test_b8_4045_supply_probe.py``）基线守卫；本文件补：
经真实供给入口取得同一发生并完成同 key 终态装配的正例，以及超限 / 超时 /
PRUNED / 越界 / symlink / COMPLETED 不可改写回归。
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from backend.agent.contracts.evidence_layout import (
    EvidenceLayoutError,
    copytree_no_symlinks,
    dir_sha256_and_size,
    evidence_rel_path,
    parse_evidence_rel_path,
)
from backend.core.artifact_paths import ArtifactPathError, resolve_evidence_event_path
from backend.core.database import get_db
from backend.main import fastapi_app as app
from backend.models.device_log_event import DeviceLogEvent
from backend.services import compat_rerun as compat_module
from backend.services import compat_rerun_supply as supply_module
from backend.services import evidence_publication as g6
from backend.services import issue_fact_store as facts
from backend.tests.services.test_b8_g8_compat_rerun import (
    COLLECTION_FOLDER,
    HOST,
    PLATFORM,
    _dle,
    _event_dir,
    _event_name,
    _read_report,
    _run,
    _seed_native_round,
    _version,
    compat_env,  # noqa: F401
)

ROUTE = "/api/v1/plan-runs/{run_id}/dedup/compat-rerun"
SUPPLY_ROUTE = "/api/v1/plan-runs/{run_id}/dedup/compat-rerun-supply"


@pytest.fixture
def route_env(compat_env, client, admin_headers, monkeypatch):
    factory, root = compat_env

    def _fresh_session_db():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _fresh_session_db
    monkeypatch.setattr(
        supply_module, "resolve_shared_storage_root", lambda: str(root),
    )
    yield client, factory, root, admin_headers
    app.dependency_overrides.pop(get_db, None)


def _agent_local(root: Path, serial: str, event: str) -> Path:
    return _event_dir(root / "agent-local", COLLECTION_FOLDER, serial, "aee_exp", event)


def _non_representative_occurrence(db, run, *, serial, event, local_path, signature):
    row = DeviceLogEvent(
        serial=serial, platform="MTK", event_type="JE", state="LOCAL",
        local_path=str(local_path), remote_path=None, host_id=HOST,
        plan_run_id=run.id, occurrence_key=f"{serial}-{event}",
        detected_at=datetime(2026, 11, 16, 10, 0, tzinfo=timezone.utc),
        size_bytes=64,
    )
    db.add(row)
    db.flush()
    occurrence = facts.record_issue_occurrence(
        db, signature_id=signature.id, occurrence_key=row.occurrence_key,
        serial=serial, observed_at=row.detected_at, first_seen_source="local",
        first_seen_plan_run_id=run.id, build_version="V1",
    )
    facts.link_occurrence_event(
        db, occurrence_id=occurrence.id, dle_id=row.id, signature_id=signature.id,
    )
    db.flush()
    return row


def _keep_i4(db, run):
    """开放 SUPPLEMENT 轮，使 list_material_protected_run_ids 覆盖本 run。"""
    now = datetime.now(timezone.utc)
    facts.record_scan_round(
        db,
        plan_run_id=run.id,
        platform=PLATFORM,
        round_no=99,
        kind=facts.SCAN_ROUND_KIND_SUPPLEMENT,
        expected_set=[],
        input_cutoff_at=now,
    )


def _seed_agent_only(factory, root, *, keep_i4=False, size_bytes=64):
    with factory() as db:
        run = _run(db)
        if keep_i4:
            _keep_i4(db, run)
        ev_a, ev_b = _event_name(), _event_name()
        serial_a, serial_b = "SN-REP-LOCAL", "SN-NONREP-LOCAL"
        path_a = _agent_local(root, serial_a, ev_a)
        path_b = _agent_local(root, serial_b, ev_b)
        a, sig_a, _occ = _dle(
            db, run, serial=serial_a, event=ev_a, state="LOCAL",
            local_path=str(path_a), remote_path=None,
        )
        a.size_bytes = size_bytes
        b = _non_representative_occurrence(
            db, run, serial=serial_b, event=ev_b,
            local_path=path_b, signature=sig_a,
        )
        b.size_bytes = size_bytes
        round_id = _seed_native_round(db, root, run, [a, b])
        _version(db, run, no=1, issue_ids=[sig_a.id], event_ids=[a.id, b.id], round_id=round_id)
        db.commit()
        return int(run.id), str(a.id), str(b.id), root / "agent-local"


def _trigger(client, admin_headers, run_id, **params):
    resp = client.post(ROUTE.format(run_id=run_id), params=params, headers=admin_headers)
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _request_supply(client, admin_headers, run_id, **params):
    resp = client.post(
        SUPPLY_ROUTE.format(run_id=run_id), params=params, headers=admin_headers,
    )
    return resp


def _copy_ledger(factory, run_id, *, request_key):
    with factory() as db:
        return facts.get_compat_rerun_by_request(
            db, plan_run_id=run_id, platform=PLATFORM, request_key=request_key,
        )


# ── 继承 #4046 P1–P4 ─────────────────────────────────────────────────────────


def test_p1_route_baseline_registers_missing_source_for_agent_only_originals(route_env):
    client, factory, root, admin_headers = route_env
    run_id, a_id, b_id, _agent_root = _seed_agent_only(factory, root)

    data = _trigger(
        client, admin_headers, run_id, request_key="p1-baseline", delivery_version_no=1,
    )
    rerun = data["rerun"]

    assert data["replayed"] is False
    assert sorted(item["dle_id"] for item in rerun["missing_items"]) == sorted([a_id, b_id])
    assert {item["reason"] for item in rerun["missing_items"]} == {
        "missing_after_prune_or_unavailable",
    }
    assert rerun["source_records"] == []
    assert rerun["is_partial"] is True
    assert rerun["coverage_scope"]["covered_events"] == 0
    assert rerun["coverage_scope"]["missing_events"] == 2
    assert rerun["status"] == facts.COMPAT_RERUN_STATUS_COMPLETED
    rows = _read_report(rerun["merge_xls_path"])
    assert len(rows) == 1 and rows[0]["Path"] == ""
    events_dir = Path(rerun["artifact_dir"]) / "events"
    assert events_dir.is_dir()
    assert [p for p in events_dir.rglob("*") if p.is_file()] == []


def test_p2_service_level_local_source_roots_would_obtain_the_same_occurrence(route_env):
    client, factory, root, admin_headers = route_env
    run_id, a_id, b_id, agent_root = _seed_agent_only(factory, root)

    baseline = _trigger(
        client, admin_headers, run_id, request_key="p2-route-no-roots",
        delivery_version_no=1,
    )["rerun"]
    assert baseline["source_records"] == []

    with factory() as db:
        outcome = compat_module.trigger_compat_rerun(
            db, plan_run_id=run_id, platform=PLATFORM,
            requested_by="owner", requester_role="admin",
            request_key="p2-service-supply", delivery_version_no=1,
            local_source_roots={HOST: str(agent_root)},
        )
        db.commit()
        row = outcome.rerun
        assert row.status == facts.COMPAT_RERUN_STATUS_COMPLETED
        assert row.is_partial is False
        assert {rec["dle_id"] for rec in row.source_records} == {a_id, b_id}
        assert {rec["source_kind"] for rec in row.source_records} == {"agent_local_original"}


def test_p3_g6_path_only_covers_representatives(route_env):
    client, factory, root, admin_headers = route_env
    run_id, a_id, b_id, agent_root = _seed_agent_only(factory, root)

    with factory() as db:
        created = g6.ensure_partition_publications(db, plan_run_id=run_id, platform=PLATFORM)
        db.commit()
        assert created == 1
        tasks = g6.list_agent_tasks(db, host_id=HOST)
        assert {task["dle_id"] for task in tasks} == {a_id}

        forced = facts.record_evidence_publication(
            db, plan_run_id=run_id, platform=PLATFORM, dle_id=b_id,
            root_plan_run_id=run_id, source_kind=facts.PUBLICATION_SOURCE_LOCAL,
            source_path=None, collection_folder=COLLECTION_FOLDER,
            naming_rule_version=g6.NAMING_RULE_VERSION,
            destination_rel_path=evidence_rel_path(
                root_plan_run_id=run_id, collection_folder=COLLECTION_FOLDER,
                serial="SN-NONREP-LOCAL", event_dir=Path(
                    db.get(DeviceLogEvent, uuid.UUID(b_id)).local_path).name,
            ),
            executor_host_id=HOST,
        )
        db.flush()
        with pytest.raises(g6.EvidencePublicationError) as exc:
            g6.record_agent_receipt(
                db, publication_id=forced.id, host_id=HOST, dle_id=b_id,
                destination_rel_path=forced.destination_rel_path,
                state=facts.PUBLICATION_STATE_VERIFIED,
                checksum="0" * 64, size_bytes=1, attempts=1,
            )
        assert exc.value.code == "EVIDENCE_NOT_REPRESENTATIVE"
        db.rollback()

    with factory() as db:
        task = g6.list_agent_tasks(db, host_id=HOST)[0]
        src = Path(task["local_path"])
        dest = root / task["destination_rel_path"]
        copytree_no_symlinks(src, dest, dest_root=root)
        checksum, size = dir_sha256_and_size(src)
        receipt = g6.record_agent_receipt(
            db, publication_id=int(task["publication_id"]), host_id=HOST,
            dle_id=task["dle_id"], destination_rel_path=task["destination_rel_path"],
            state=facts.PUBLICATION_STATE_VERIFIED, checksum=checksum,
            size_bytes=size, attempts=1,
        )
        db.commit()
        assert receipt["state"] == facts.PUBLICATION_STATE_VERIFIED

    after = _trigger(
        client, admin_headers, run_id, request_key="p3-after-g6",
        delivery_version_no=1,
    )["rerun"]
    assert {rec["source_kind"] for rec in after["source_records"]} == {"center_evidence_verified"}
    assert [item["dle_id"] for item in after["missing_items"]] == [b_id]
    assert after["is_partial"] is True


def test_p4_g6_copy_and_verify_core_is_family_agnostic(tmp_path):
    src = _event_dir(tmp_path, "agent-local", COLLECTION_FOLDER, "SN-1", "aee_exp", _event_name())
    events_dir = tmp_path / "compat_reruns" / "1216" / PLATFORM / "r1" / "events"
    events_dir.mkdir(parents=True)
    dest = events_dir / COLLECTION_FOLDER / "SN-1" / "aee_exp" / src.name

    copytree_no_symlinks(src, dest, dest_root=events_dir)
    assert dir_sha256_and_size(src) == dir_sha256_and_size(dest)

    outside = tmp_path / "elsewhere" / "leaf"
    with pytest.raises(EvidenceLayoutError):
        copytree_no_symlinks(src, outside, dest_root=events_dir)

    link_dir = _event_dir(tmp_path, "agent-local-bad", COLLECTION_FOLDER, "SN-2", "aee_exp", _event_name())
    os.symlink(str(src / "main.dbg"), str(link_dir / "link.dbg"))
    bad_dest = events_dir / "bad-leaf"
    with pytest.raises(EvidenceLayoutError):
        copytree_no_symlinks(link_dir, bad_dest, dest_root=events_dir)
    assert not bad_dest.exists()

    supply_rel = f"compat_reruns/1216/{PLATFORM}/r1/events/{COLLECTION_FOLDER}/SN-1/aee_exp/x"
    with pytest.raises(EvidenceLayoutError):
        parse_evidence_rel_path(supply_rel)
    with pytest.raises(ArtifactPathError):
        resolve_evidence_event_path(supply_rel, root_plan_run_id=1216, serial="SN-1")


# ── #4080 正例与回归 ─────────────────────────────────────────────────────────


def _simulate_agent_supply(factory, root, supply_public: dict) -> dict:
    """模拟 Agent：无 DEC 纯字节复制 + 控制面回执。"""
    with factory() as db:
        dle = db.get(DeviceLogEvent, uuid.UUID(supply_public["dle_id"]))
        src = Path(dle.local_path)
        dest = root / supply_public["destination_rel_path"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        src_before = dir_sha256_and_size(src)
        copytree_no_symlinks(src, dest, dest_root=root / "compat_reruns")
        published = dir_sha256_and_size(dest)
        assert published == src_before
        result = supply_module.record_agent_supply_receipt(
            db,
            supply_id=int(supply_public["supply_id"]),
            host_id=HOST,
            dle_id=supply_public["dle_id"],
            destination_rel_path=supply_public["destination_rel_path"],
            state=facts.SUPPLY_STATE_VERIFIED,
            checksum=published[0],
            size_bytes=published[1],
            attempts=1,
        )
        db.commit()
        return result


def test_positive_supply_then_same_key_final_assembly(route_env):
    """正例：真实供给入口 → VERIFIED → 同 key 首次 COMPLETED，不覆写供给副本。"""
    client, factory, root, admin_headers = route_env
    run_id, a_id, b_id, _agent_root = _seed_agent_only(factory, root, keep_i4=True)

    resp = _request_supply(
        client, admin_headers, run_id,
        request_key="supply-happy", delivery_version_no=1, platform=PLATFORM,
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["status"] == facts.COMPAT_RERUN_STATUS_AWAITING_SUPPLY
    assert data["created_count"] == 2
    supplies = {item["dle_id"]: item for item in data["supplies"]}
    assert set(supplies) == {a_id, b_id}

    # 供给未结算时同 key 装配必须 409。
    blocked = client.post(
        ROUTE.format(run_id=run_id),
        params={"request_key": "supply-happy", "delivery_version_no": 1},
        headers=admin_headers,
    )
    assert blocked.status_code == 409

    marker_before = {}
    for item in data["supplies"]:
        receipt = _simulate_agent_supply(factory, root, item)
        assert receipt["state"] == facts.SUPPLY_STATE_VERIFIED
        dest = root / item["destination_rel_path"]
        marker = dest / ".supply-marker"
        marker.write_text("keep-me", encoding="utf-8")
        marker_before[item["dle_id"]] = marker.read_text(encoding="utf-8")

    assembled = _trigger(
        client, admin_headers, run_id,
        request_key="supply-happy", delivery_version_no=1,
    )
    rerun = assembled["rerun"]
    assert assembled["replayed"] is False
    assert rerun["status"] == facts.COMPAT_RERUN_STATUS_COMPLETED
    assert rerun["is_partial"] is False
    assert {rec["source_kind"] for rec in rerun["source_records"]} == {"compat_supply_verified"}
    assert {rec["dle_id"] for rec in rerun["source_records"]} == {a_id, b_id}
    # 装配不得自删覆写 VERIFIED 供给副本（marker 仍在）。
    for item in data["supplies"]:
        marker = root / item["destination_rel_path"] / ".supply-marker"
        assert marker.read_text(encoding="utf-8") == marker_before[item["dle_id"]]

    # COMPLETED 后再次供给被拒。
    again = _request_supply(
        client, admin_headers, run_id,
        request_key="supply-happy", delivery_version_no=1, platform=PLATFORM,
        compat_rerun_id=data["compat_rerun_id"],
    )
    assert again.status_code == 409
    assert again.json()["detail"]["code"] == "SUPPLY_COMPLETED_IMMUTABLE"


def test_supply_rejects_over_event_limit(route_env, monkeypatch):
    client, factory, root, admin_headers = route_env
    monkeypatch.setenv("COMPAT_RERUN_SUPPLY_MAX_EVENTS", "1")
    run_id, _a, _b, _ = _seed_agent_only(factory, root, keep_i4=True)
    resp = _request_supply(
        client, admin_headers, run_id,
        request_key="over-events", delivery_version_no=1,
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "SUPPLY_TOO_MANY_EVENTS"


def test_supply_rejects_over_batch_bytes(route_env, monkeypatch):
    client, factory, root, admin_headers = route_env
    monkeypatch.setenv("COMPAT_RERUN_SUPPLY_MAX_BATCH_BYTES", "100")
    run_id, _a, _b, _ = _seed_agent_only(factory, root, keep_i4=True, size_bytes=80)
    resp = _request_supply(
        client, admin_headers, run_id,
        request_key="over-batch", delivery_version_no=1,
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "SUPPLY_BATCH_TOO_LARGE"


def test_supply_timeout_marks_failed(route_env, monkeypatch):
    client, factory, root, admin_headers = route_env
    monkeypatch.setenv("COMPAT_RERUN_SUPPLY_TIMEOUT_SECONDS", "1")
    run_id, _a, _b, _ = _seed_agent_only(factory, root, keep_i4=True)
    resp = _request_supply(
        client, admin_headers, run_id,
        request_key="timeout-batch", delivery_version_no=1,
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    with factory() as db:
        for item in data["supplies"]:
            row = facts.get_compat_rerun_supply(db, supply_id=int(item["supply_id"]))
            row.created_at = datetime.now(timezone.utc) - timedelta(minutes=5)
        db.commit()
        marked = supply_module.sweep_supply_timeouts(db)
        db.commit()
        assert marked == 2
        rows = facts.list_compat_rerun_supplies(db, compat_rerun_id=data["compat_rerun_id"])
        assert {r.failure_reason for r in rows} == {"supply_timeout"}
        assert all(r.state == facts.SUPPLY_STATE_FAILED for r in rows)


def test_supply_rejects_pruned_on_receipt(route_env):
    client, factory, root, admin_headers = route_env
    run_id, a_id, _b, _ = _seed_agent_only(factory, root, keep_i4=True)
    resp = _request_supply(
        client, admin_headers, run_id,
        request_key="pruned-case", delivery_version_no=1,
    )
    assert resp.status_code == 200
    item = next(x for x in resp.json()["data"]["supplies"] if x["dle_id"] == a_id)
    with factory() as db:
        dle = db.get(DeviceLogEvent, uuid.UUID(a_id))
        dle.state = "PRUNED"
        db.commit()
        result = supply_module.record_agent_supply_receipt(
            db,
            supply_id=int(item["supply_id"]),
            host_id=HOST,
            dle_id=a_id,
            destination_rel_path=item["destination_rel_path"],
            state=facts.SUPPLY_STATE_VERIFIED,
            checksum="a" * 64,
            size_bytes=1,
            attempts=1,
        )
        db.commit()
        assert result["state"] == facts.SUPPLY_STATE_FAILED
        assert result["failure_reason"] == "pruned"


def test_supply_path_resolver_rejects_outside_and_evidence(route_env):
    _client, _factory, root, _headers = route_env
    with pytest.raises(supply_module.CompatRerunSupplyError) as exc:
        supply_module.resolve_supply_destination(
            "evidence/1/foo",
            nfs_root=str(root),
            plan_run_id=1,
            platform=PLATFORM,
            compat_rerun_id=1,
            must_exist=False,
        )
    assert exc.value.code == "SUPPLY_PATH_INVALID"
    with pytest.raises(supply_module.CompatRerunSupplyError):
        supply_module.resolve_supply_destination(
            f"compat_reruns/1/{PLATFORM}/r2/events/x",
            nfs_root=str(root),
            plan_run_id=1,
            platform=PLATFORM,
            compat_rerun_id=1,
            must_exist=False,
        )


def test_agent_uploader_rejects_symlink_source(tmp_path, monkeypatch):
    from backend.agent.compat_supply_uploader import CompatSupplyUploader

    CompatSupplyUploader._reset_for_tests()
    uploader = CompatSupplyUploader.instance()
    uploader.configure(
        api_url="http://example.invalid",
        agent_secret="s",
        host_id=HOST,
        nfs_root=str(tmp_path),
        force=True,
    )
    src = _event_dir(tmp_path, "agent-local", COLLECTION_FOLDER, "SN-1", "aee_exp", _event_name())
    os.symlink(str(src / "main.dbg"), str(src / "evil.dbg"))
    dest = tmp_path / "compat_reruns" / "1" / PLATFORM / "r1" / "events" / "leaf"
    dest.parent.mkdir(parents=True)
    with pytest.raises(EvidenceLayoutError):
        uploader._copy_byte_identical(src, dest)
    assert not dest.exists()
    CompatSupplyUploader._reset_for_tests()


def test_partial_assembly_after_failed_supply(route_env):
    """部分供给 FAILED 后同 key 装配按 D15-7 诚实 is_partial。"""
    client, factory, root, admin_headers = route_env
    run_id, a_id, b_id, _ = _seed_agent_only(factory, root, keep_i4=True)
    resp = _request_supply(
        client, admin_headers, run_id,
        request_key="partial-supply", delivery_version_no=1,
    )
    data = resp.json()["data"]
    a_item = next(x for x in data["supplies"] if x["dle_id"] == a_id)
    b_item = next(x for x in data["supplies"] if x["dle_id"] == b_id)
    _simulate_agent_supply(factory, root, a_item)
    with factory() as db:
        supply_module.record_agent_supply_receipt(
            db,
            supply_id=int(b_item["supply_id"]),
            host_id=HOST,
            dle_id=b_id,
            destination_rel_path=b_item["destination_rel_path"],
            state=facts.SUPPLY_STATE_FAILED,
            checksum=None,
            size_bytes=None,
            attempts=5,
            reason="agent_failed",
        )
        db.commit()

    assembled = _trigger(
        client, admin_headers, run_id,
        request_key="partial-supply", delivery_version_no=1,
    )["rerun"]
    assert assembled["status"] == facts.COMPAT_RERUN_STATUS_COMPLETED
    assert assembled["is_partial"] is True
    assert [item["dle_id"] for item in assembled["missing_items"]] == [b_id]
    assert {rec["dle_id"] for rec in assembled["source_records"]} == {a_id}


def test_steady_state_closed_round_and_verified_rep_supplies_non_rep_end_to_end(
    route_env, monkeypatch,
):
    """真实稳态：FINAL 已关闭 + 代表已 VERIFIED（无假 SUPPLEMENT），经真实 Agent 路由供给非代表并完成装配。"""
    client, factory, root, admin_headers = route_env
    agent_secret = "steady-state-agent-secret"
    monkeypatch.setenv("AGENT_SECRET", agent_secret)
    agent_headers = {"X-Agent-Secret": agent_secret}

    # keep_i4=False：仅已关闭的 FINAL 轮，不造人工未闭 SUPPLEMENT 轮。
    run_id, a_id, b_id, _agent_root = _seed_agent_only(factory, root, keep_i4=False)

    # G6 代表 A 已完成上送并 VERIFIED；此时在途保护集为空。
    with factory() as db:
        assert g6.ensure_partition_publications(db, plan_run_id=run_id, platform=PLATFORM) == 1
        db.commit()
        task = g6.list_agent_tasks(db, host_id=HOST)[0]
        src_a = Path(task["local_path"])
        dest_a = root / task["destination_rel_path"]
        copytree_no_symlinks(src_a, dest_a, dest_root=root)
        checksum_a, size_a = dir_sha256_and_size(src_a)
        g6.record_agent_receipt(
            db,
            publication_id=int(task["publication_id"]),
            host_id=HOST,
            dle_id=task["dle_id"],
            destination_rel_path=task["destination_rel_path"],
            state=facts.PUBLICATION_STATE_VERIFIED,
            checksum=checksum_a,
            size_bytes=size_a,
            attempts=1,
        )
        db.commit()
        assert facts.list_material_protected_run_ids(db, run_ids=[run_id]) == set()

    # 1. Owner 发起供给：不得因无未闭轮次误报 SUPPLY_OUTSIDE_I4，且只登记非代表 B。
    resp = _request_supply(
        client, admin_headers, run_id,
        request_key="steady-state-e2e", delivery_version_no=1, platform=PLATFORM,
    )
    assert resp.status_code == 200, resp.text
    supply_data = resp.json()["data"]
    assert supply_data["status"] == facts.COMPAT_RERUN_STATUS_AWAITING_SUPPLY
    assert supply_data["created_count"] == 1
    assert [item["dle_id"] for item in supply_data["supplies"]] == [b_id]

    # 写入 PENDING 供给行后，run 立即进入 I4 保护位，阻止清理器回收。
    with factory() as db:
        assert facts.list_material_protected_run_ids(db, run_ids=[run_id]) == {run_id}

    # 2. Agent 经真实 HTTP 轮询待办 → 纯字节复制 → 真实 HTTP 回执置 VERIFIED。
    poll = client.get(
        "/api/v1/agent/compat-rerun-supplies",
        params={"host_id": HOST, "limit": 50},
        headers=agent_headers,
    )
    assert poll.status_code == 200, poll.text
    agent_tasks = poll.json()["data"]["supplies"]
    assert [t["dle_id"] for t in agent_tasks] == [b_id]
    b_task = agent_tasks[0]

    src_b = Path(b_task["local_path"])
    dest_b = root / b_task["destination_rel_path"]
    copytree_no_symlinks(src_b, dest_b, dest_root=root / "compat_reruns")
    checksum_b, size_b = dir_sha256_and_size(dest_b)

    receipt_resp = client.post(
        f"/api/v1/agent/compat-rerun-supplies/{b_task['supply_id']}/receipt",
        json={
            "host_id": HOST,
            "dle_id": b_id,
            "destination_rel_path": b_task["destination_rel_path"],
            "state": facts.SUPPLY_STATE_VERIFIED,
            "checksum": checksum_b,
            "size_bytes": size_b,
            "attempts": 1,
        },
        headers=agent_headers,
    )
    assert receipt_resp.status_code == 200, receipt_resp.text
    assert receipt_resp.json()["data"]["state"] == facts.SUPPLY_STATE_VERIFIED

    # 3. 同 request_key 触发最终装配：A 取中心代表证据，B 取本次供给副本，全量覆盖。
    assembled = _trigger(
        client, admin_headers, run_id,
        request_key="steady-state-e2e", delivery_version_no=1,
    )
    rerun = assembled["rerun"]
    assert assembled["replayed"] is False
    assert rerun["status"] == facts.COMPAT_RERUN_STATUS_COMPLETED
    assert rerun["is_partial"] is False
    assert rerun["missing_items"] == []
    by_dle = {rec["dle_id"]: rec["source_kind"] for rec in rerun["source_records"]}
    assert by_dle == {
        a_id: "center_evidence_verified",
        b_id: "compat_supply_verified",
    }
    rows = _read_report(rerun["merge_xls_path"])
    assert len(rows) == 1 and rows[0]["Count"] == 2 and rows[0]["Path"] != ""


def test_supply_rejects_when_all_missing_local_originals_are_pruned(route_env):
    """缺中心副本的发生已全部 PRUNED 时拒绝建单，且不遗留空 CompatRerun 行。"""
    client, factory, root, admin_headers = route_env
    run_id, a_id, b_id, _agent_root = _seed_agent_only(factory, root, keep_i4=False)

    with factory() as db:
        for dle_id in (a_id, b_id):
            row = db.get(DeviceLogEvent, uuid.UUID(dle_id))
            row.state = "PRUNED"
        db.commit()

    resp = _request_supply(
        client, admin_headers, run_id,
        request_key="all-pruned-outside-i4", delivery_version_no=1, platform=PLATFORM,
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "SUPPLY_OUTSIDE_I4"
    assert _copy_ledger(factory, run_id, request_key="all-pruned-outside-i4") is None
