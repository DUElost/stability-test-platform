"""B8 G4: consume tool decisions into G1 facts; shadow-only, no upload/merge xls."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import func, select

from backend.agent.contracts.aee_metadata import is_placeholder_dle_event_type
from backend.agent.contracts.evidence import evidence_complete
from backend.agent.contracts.scan_device_id import normalize_device_id
from backend.core.metrics import shadow_merge_device_id_serial_mismatch_total, shadow_merge_failed_final_total
from backend.core.database import SessionLocal
from backend.core.settings.scheduler import get_scheduler_settings
from backend.models.issue_fact import IssueSignature, ScanRound
from backend.models.job import JobInstance
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
from backend.models.project import Specialty, TestProject
from backend.services import evidence_publication
from backend.services import issue_fact_store as facts
from backend.services import shadow_delivery
from backend.services.plan_run_offline_policy import extract_frozen_specialty_key
from backend.services.report_service import classify_single_event_risk_level
from backend.services.scan_membership import build_request, match_issues, read_report, validate_match

logger = logging.getLogger(__name__)


def _clip_str(value: Any, max_len: int) -> Optional[str]:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped:
        return None
    return stripped[:max_len]


@dataclass(frozen=True)
class _RunOccurrenceContext:
    """单轮 ``_ingest`` 预加载的只读上下文（O(1) 查询，避免逐条发生 N+1）。"""

    project_key: Optional[str] = None
    specialty_key: Optional[str] = None
    uniform_build_version: Optional[str] = None
    device_builds: dict[str, Optional[str]] = field(default_factory=dict)
    job_to_device_id: dict[int, int] = field(default_factory=dict)

    def resolve_build_version(self, dle_job_id: Optional[int]) -> Optional[str]:
        """按 ADR-0056 D6 仅在可证明时解析冻结 build_version；混 Build 或缺失返回 None。"""
        if dle_job_id is not None:
            device_id = self.job_to_device_id.get(int(dle_job_id))
            if device_id is not None:
                key = str(device_id)
                if key in self.device_builds:
                    return self.device_builds[key]
        if self.uniform_build_version is not None:
            if not self.device_builds or all(
                v == self.uniform_build_version for v in self.device_builds.values()
            ):
                return self.uniform_build_version
        return None


def _load_run_occurrence_context(db, plan_run_id: int) -> _RunOccurrenceContext:
    """按 ``PlanRun`` 冻结快照加载新首见 ``IssueOccurrence`` 的可证明上下文。

    严守 ADR-0056 D1 / ADR-0062 I1 / ADR-0072 D2.2：
    - ``project_key`` 仅来自 ``plan_run.project_id``（冻结归因），绝不回查活表设备归属；
    - ``specialty_key`` 优先读快照冻结值（含显式 ``None``），仅历史缺键快照回退 ``Plan.specialty_id``；
    - ``build_version`` 仅来自 ``run_context.device_builds`` / ``plan_run.build_version``，绝不读活表设备版本。
    """
    plan_run = db.get(PlanRun, plan_run_id)
    if plan_run is None:
        return _RunOccurrenceContext()

    snapshot = plan_run.plan_snapshot if isinstance(plan_run.plan_snapshot, dict) else {}
    run_ctx = plan_run.run_context if isinstance(plan_run.run_context, dict) else {}

    project_key: Optional[str] = None
    if plan_run.project_id is not None:
        project_key = _clip_str(
            db.execute(
                select(TestProject.project_key).where(TestProject.id == plan_run.project_id)
            ).scalar_one_or_none(),
            64,
        )
        if project_key is None:
            # ADR-0029 v2.5 M4：若项目行已被删除，仅在快照内 project_id 一致时兜底读取冻结 project_key。
            plp = snapshot.get("project_log_profile")
            if isinstance(plp, dict) and plp.get("project_id") == plan_run.project_id:
                project_key = _clip_str(plp.get("project_key"), 64)

    has_frozen_spec, frozen_spec = extract_frozen_specialty_key(snapshot)
    if has_frozen_spec:
        specialty_key = _clip_str(frozen_spec, 64)
    else:
        specialty_key = _clip_str(
            db.execute(
                select(Specialty.key)
                .join(Plan, Plan.specialty_id == Specialty.id)
                .where(Plan.id == plan_run.plan_id)
            ).scalar_one_or_none(),
            64,
        )

    uniform_build = _clip_str(plan_run.build_version, 256)
    raw_dev_builds = run_ctx.get("device_builds")
    device_builds: dict[str, Optional[str]] = {}
    if isinstance(raw_dev_builds, dict):
        for dev_key, raw_bv in raw_dev_builds.items():
            device_builds[str(dev_key)] = _clip_str(raw_bv, 256)

    job_rows = db.execute(
        select(JobInstance.id, JobInstance.device_id).where(
            JobInstance.plan_run_id == plan_run_id
        )
    ).all()
    job_to_device_id = {int(job_id): int(dev_id) for job_id, dev_id in job_rows}

    return _RunOccurrenceContext(
        project_key=project_key,
        specialty_key=specialty_key,
        uniform_build_version=uniform_build,
        device_builds=device_builds,
        job_to_device_id=job_to_device_id,
    )


def _resolve_occurrence_risk_level(group: dict[str, Any], dle: Any) -> Optional[str]:
    """解析单次新首见发生的风险级别（``S`` / ``A`` / ``B`` 或 ``None``）。

    按优先级依次评估 ``exp_class`` → ``dle.event_subtype`` → ``dle.event_type``：
    当优先候选为占位词或无法命中风险规则（如厂商粗类 ``External (EE)`` 搭配
    ``dle.event_subtype="HWT"``）时继续评估后续候选；全部不可判定时合法返回 ``None``。
    """
    sig = group.get("signature") if isinstance(group, dict) else None
    exp_class = sig.get("exp_class") if isinstance(sig, dict) else None
    for candidate in (
        exp_class,
        getattr(dle, "event_subtype", None),
        getattr(dle, "event_type", None),
    ):
        if not isinstance(candidate, str) or is_placeholder_dle_event_type(candidate):
            continue
        rated = classify_single_event_risk_level(candidate)
        if rated is not None:
            return _clip_str(rated, 8)
    return None


def _summary():
    return dict(issues=0, new_occurrences=0, reused_occurrences=0, unmapped_rows=0,
                unmapped_by_reason={}, mapping_mismatched_reports=0,
                degraded_coverage=0, degraded_by_reason={}, filtered_by_reason={},
                issue_signature_disagreement=0, unprovable_representatives=0,
                extractor_versions_mixed=False, reports=[], candidates=[],
                unprovable_anchors=0, unprovable_groups=0, tool_groups=0,
                mapping_unmapped_rows=0, mapping_unmapped_by_reason={},
                unfiltered_rows=0, device_id_serial_mismatch=0)


def _select(db, row, candidates):
    by_issue = {}
    for candidate in candidates:
        by_issue.setdefault(candidate['signature_id'], []).append(candidate)
    for signature_id, choices in by_issue.items():
        existing = facts.get_representative_selection(db, plan_run_id=row.plan_run_id,
                                                     platform=row.platform, signature_id=signature_id)
        if existing is not None and existing.selection_status == facts.SELECTION_SELECTED:
            continue
        choices.sort(key=lambda c: (datetime.fromisoformat(c['observed_at']), c['dle_id']))
        complete = [c for c in choices if evidence_complete(c['evidence'], platform=row.platform)]
        chosen = complete[0] if complete else (choices[0] if row.kind != facts.SCAN_ROUND_KIND_PERIODIC else None)
        facts.record_representative_selection(db, plan_run_id=row.plan_run_id, platform=row.platform,
            signature_id=signature_id, selection_status=facts.SELECTION_SELECTED if chosen else facts.SELECTION_PENDING,
            dle_id=UUID(chosen['dle_id']) if chosen else None,
            evidence_status=(facts.EVIDENCE_COMPLETE if complete else facts.EVIDENCE_INCOMPLETE) if chosen else None)


def _prepare_ingest(expected_set):
    """阶段 (b) 前半：事务外读取共享盘报表并汇总分组（纯文件/内存，不访问 DB）。"""
    summary = _summary()
    degraded, filtered, unmapped = Counter(), Counter(), Counter()
    groups, report_by_ref = [], {}
    versions = set()
    refs = [r for u in expected_set for r in u.get('reports', []) if not r.get('empty_receipt')]
    seen = set()
    for ref in refs:
        if ref['storage_uri'] in seen:
            continue
        seen.add(ref['storage_uri'])
        report = read_report(ref)
        if report['status'] == 'AGGREGATE':
            continue
        is_degraded = report['status'] == 'DEGRADED' or report['reason'] == 'mapping_mismatch'
        if report['events_unavailable'] or report['spill_unstaged'] or is_degraded:
            summary['degraded_coverage'] += 1
        if is_degraded:
            degraded[report['reason']] += 1
        if report['events_unavailable']:
            degraded['events_unavailable'] += 1
        if report['spill_unstaged']:
            degraded['spill_unstaged'] += len(report['spill_unstaged'])
        meta = report['meta']
        version = {k: meta.get(k) for k in ('tool', 'rule', 'parsers')}
        summary['reports'].append({'storage_uri': ref['storage_uri'], **version})
        if meta:
            versions.add(json.dumps({'tool': meta.get('tool', {}).get('version'),
                'rule': {k: meta.get('rule', {}).get(k) for k in ('id', 'version')},
                'parsers': meta.get('parsers')}, sort_keys=True))
        if report['status'] == 'INVALID_MAPPING':
            summary['mapping_mismatched_reports'] += 1
            continue
        if is_degraded:
            continue
        for n, mapping in enumerate(report['rows'], 1):
            if report['members'][n]['branch'] == 'filtered':
                filtered[report['members'][n]['filter_reason']] += 1
            if not mapping.get('mapped'):
                reason = mapping.get('unmapped_reason', 'no_source')
                summary['mapping_unmapped_rows'] += 1
                summary['mapping_unmapped_by_reason'][reason] = summary['mapping_unmapped_by_reason'].get(reason, 0) + 1
        for g in report['groups']:
            g['rule'] = meta.get('rule', {})
            g['mapping'] = [report['rows'][n - 1] for n in g['member_rows']]
            g['representative_mapping'] = report['rows'][g['org_row'] - 1]
            # Tool inputs remain the original representatives, even without DLE identity.
            groups.append(g)
            report_by_ref[g['ref']] = g
            summary['unfiltered_rows'] += len(g['mapping'])
    summary.update(degraded_by_reason=dict(degraded),
                   filtered_by_reason=dict(filtered), unmapped_by_reason=dict(unmapped),
                   unmapped_rows=sum(unmapped.values()), extractor_versions_mixed=len(versions) > 1)
    if not refs and not any(r.get('empty_receipt') for u in expected_set for r in u.get('reports', [])):
        return True, summary, groups, report_by_ref
    return False, summary, groups, report_by_ref


def _match_groups(request, platform, matcher):
    """阶段 (b) 后半：在事务外运行匹配子进程并校验输出（不访问 DB）。"""
    if not request['rows']:
        return {}
    match_resp = (
        matcher(request, platform=platform)
        if matcher is match_issues
        else matcher(request)
    )
    return validate_match(match_resp, request)


def _persist_ingest(db, row, summary, groups, report_by_ref, request, matches):
    """阶段 (c)：在调用方短写事务内落库事实与代表选择（不跑 matcher、不读报表）。"""
    unmapped = Counter()
    new_occurrences, reused_occurrences = set(), set()
    # Resolve each tool bucket over all its representatives before choosing an anchor.
    # A later keyed member has priority over an earlier fail-open member (v1.19).
    buckets, bucket_by_ref = {}, {}
    for result_row in request['rows']:
        ref = result_row['ref']
        decision = matches[ref]
        hit = decision['matched_issue_id']
        identity = ('existing', hit) if hit is not None else ('new', decision['new_group'])
        bucket = buckets.setdefault(identity, {'groups': [], 'signature_id': None})
        bucket['groups'].append(report_by_ref[ref])
        bucket_by_ref[ref] = bucket
    summary['tool_groups'] = len(buckets)
    summary['unprovable_representatives'] = sum(
        not g['representative_mapping'].get('occurrence_key') for g in groups
    )
    for (kind, tool_id), bucket in buckets.items():
        mapped = [m for g in bucket['groups'] for m in g['mapping'] if m.get('mapped')]
        anchor = next((m for m in mapped if m.get('occurrence_key')), mapped[0] if mapped else None)
        if anchor is None:
            summary['unprovable_groups'] += 1
        else:
            summary['unprovable_anchors'] += not bool(anchor.get('occurrence_key'))
        for group in bucket['groups']:
            for mapping in group['mapping']:
                if not mapping.get('mapped'):
                    reason = 'unprovable_group' if anchor is None else mapping.get('unmapped_reason', 'no_source')
                    unmapped[reason] += 1
        if anchor is None:
            continue
        if kind == 'existing':
            bucket['signature_id'] = int(tool_id)
        else:
            # Only identity comes from the anchor; signature/branch remain the first representative's.
            representative = bucket['groups'][0]
            identity = anchor.get('occurrence_key') or f"unprovable|{anchor['dle_id']}"
            key = hashlib.sha256(f"{row.platform}|{representative['branch']}|{identity}".encode()).hexdigest()
            signature = facts.record_issue_signature(db, platform=row.platform,
                event_type=representative['signature']['exp_class'], normalized_key=key,
                signature_raw=json.dumps({**representative['signature'], 'rule': representative['rule']}, ensure_ascii=False),
                seen_at=row.closed_at)
            bucket['signature_id'] = signature.id
    summary['unmapped_by_reason'] = dict(unmapped)
    summary['unmapped_rows'] = sum(unmapped.values())
    issues = set()
    run_ctx = _load_run_occurrence_context(db, row.plan_run_id) if request['rows'] else _RunOccurrenceContext()
    # Keep first-observation ownership in the original input order after resolving anchors.
    for r in request['rows']:
        group = report_by_ref[r['ref']]
        signature_id = bucket_by_ref[r['ref']]['signature_id']
        if signature_id is None:
            continue
        for mapping in group['mapping']:
            if not mapping.get('mapped'):
                continue
            dle_id = UUID(mapping['dle_id'])
            dle = facts.get_partition_event(db, dle_id=dle_id, plan_run_id=row.plan_run_id,
                                            platform=row.platform, host_id=group['host_id'])
            if dle is None or (dle.occurrence_key or None) != (mapping.get('occurrence_key') or None):
                raise ValueError('mapping identity differs from partition DLE')
            report_serial = normalize_device_id(mapping['serial'])
            if report_serial is not None and report_serial != dle.serial:
                logger.warning(
                    "shadow_merge_device_id_serial_mismatch plan_run_id=%d fact_round_id=%d "
                    "host_id=%s dle_id=%s report_device_id=%s dle_serial=%s",
                    row.plan_run_id, row.id, group['host_id'], dle.id, mapping['serial'], dle.serial,
                )
                shadow_merge_device_id_serial_mismatch_total.inc()
                summary['device_id_serial_mismatch'] += 1
            key = mapping.get('occurrence_key') or None
            occurrence = (facts.find_occurrence_by_key(db, occurrence_key=key) if key else
                          facts.find_occurrence_by_dle(db, dle_id=dle_id))
            if occurrence is None:
                # B16 W1-U4 / ADR-0056 D1 / ADR-0062 I1：仅新建首见发生时传最佳可得可空 4 列；
                # 复用既有发生时绝不改写历史行，亦不回填或重放历史记录。
                occurrence = facts.record_issue_occurrence(
                    db,
                    signature_id=signature_id,
                    occurrence_key=key,
                    serial=dle.serial,
                    build_version=run_ctx.resolve_build_version(dle.job_id),
                    project_key=run_ctx.project_key,
                    specialty_key=run_ctx.specialty_key,
                    risk_level=_resolve_occurrence_risk_level(group, dle),
                    observed_at=dle.detected_at,
                    first_seen_source=mapping['source'],
                    first_seen_plan_run_id=row.plan_run_id,
                    first_seen_round_id=row.id,
                )
                new_occurrences.add(occurrence.id)
            else:
                if occurrence.id not in new_occurrences:
                    reused_occurrences.add(occurrence.id)
                if occurrence.signature_id != signature_id:
                    summary['issue_signature_disagreement'] += 1
            for event_id in [str(dle_id), *mapping.get('duplicate_dle_ids', [])]:
                event_uuid = UUID(event_id)
                event = facts.get_partition_event(db, dle_id=event_uuid, plan_run_id=row.plan_run_id,
                                                  platform=row.platform, host_id=group['host_id'])
                if event is None or (event.occurrence_key or None) != key:
                    raise ValueError('duplicate DLE identity differs')
                facts.link_occurrence_event(db, occurrence_id=occurrence.id, dle_id=event_uuid,
                                            signature_id=occurrence.signature_id)
            issues.add(occurrence.signature_id)
            summary['candidates'].append({'signature_id': occurrence.signature_id, 'occurrence_id': occurrence.id,
                'dle_id': str(dle_id), 'observed_at': occurrence.observed_at.isoformat(),
                'evidence': mapping.get('evidence', {})})
    summary['new_occurrences'] = len(new_occurrences)
    summary['reused_occurrences'] = len(reused_occurrences)
    summary['issues'] = len(issues)
    summary['counts'] = {str(sid): {
        'occurrences': facts.count_occurrences(db, signature_id=sid, plan_run_id=row.plan_run_id),
        'machines': facts.count_machines(db, signature_id=sid, plan_run_id=row.plan_run_id),
    } for sid in sorted(issues)}
    candidates = facts.list_partition_merge_candidates(db, plan_run_id=row.plan_run_id, platform=row.platform)
    _select(db, row, [*candidates, *summary['candidates']])
    return 'OK', summary


def _ingest(db, row, matcher):
    """保留给 merge_round 直调的单会话形态；生产入口 run_shadow_merge 走三段短事务。"""
    no_input, summary, groups, report_by_ref = _prepare_ingest(row.expected_set)
    if no_input:
        return 'NO_INPUT', summary
    existing = facts.list_issue_signatures(db, platform=row.platform)
    request = build_request(existing, groups)
    matches = _match_groups(request, row.platform, matcher)
    return _persist_ingest(db, row, summary, groups, report_by_ref, request, matches)


def _utcnow():
    return datetime.now(timezone.utc)


def _failed_final(db, row, summary, *, attempts, limit, now):
    row = facts.record_scan_round_merge(db, round_id=row.id, status='FAILED_FINAL',
        summary={**summary, 'attempts': attempts}, attempts=attempts, now=now)
    logger.error('shadow_merge_failed_final plan_run_id=%d fact_round_id=%d attempts=%d max_attempts=%d error_type=%s',
                 row.plan_run_id, row.id, attempts, limit, summary.get('error_type', 'retry_budget_exhausted'))
    shadow_merge_failed_final_total.inc()
    return row


_SUPPORTED_PLATFORMS = frozenset({'mtk', 'unisoc'})


def merge_round(db, round_id: int, *, matcher=match_issues):
    row = facts.get_scan_round(db, round_id=round_id)
    if row is None or row.platform not in _SUPPORTED_PLATFORMS or row.status != facts.SCAN_ROUND_STATUS_CLOSED:
        return None
    if row.merge_status in {'OK', 'NO_INPUT', 'FAILED_FINAL'}:
        return row
    settings = get_scheduler_settings()
    limit = settings.stp_scan_round_merge_max_attempts
    now = _utcnow()
    if row.merge_attempts >= limit:
        return _failed_final(db, row, row.merge_summary or {}, attempts=row.merge_attempts, limit=limit, now=now)
    if row.merge_next_retry_at is not None and now < row.merge_next_retry_at:
        return row
    attempts = row.merge_attempts + 1
    try:
        with db.begin_nested():
            status, summary = _ingest(db, row, matcher)
    except Exception as exc:
        logger.exception('shadow_merge_failed round=%d attempt=%d', round_id, attempts)
        status, summary = 'FAILED', {**_summary(), 'error_type': type(exc).__name__, 'error': str(exc)[:500]}
    finished_at = _utcnow()
    if status == 'FAILED' and attempts >= limit:
        return _failed_final(db, row, summary, attempts=attempts, limit=limit, now=finished_at)
    next_retry_at = (finished_at + timedelta(seconds=settings.stp_scan_round_report_wait_seconds)
                     if status == 'FAILED' else None)
    return facts.record_scan_round_merge(db, round_id=round_id, status=status,
        summary={**summary, 'attempts': attempts}, attempts=attempts, next_retry_at=next_retry_at, now=finished_at)


_TERMINAL_MERGE_STATUSES = frozenset({'OK', 'NO_INPUT', 'FAILED_FINAL'})
# 事务外期间并发新增同平台签名/尝试计数漂移时的有界快照重试轮数（不烧 merge_attempts）。
_MAX_SNAPSHOT_RETRIES = 3


def _signature_watermark(db, platform: str) -> tuple[int, int]:
    count, max_id = db.execute(
        select(func.count(IssueSignature.id), func.coalesce(func.max(IssueSignature.id), 0))
        .where(func.lower(IssueSignature.platform) == platform.lower())
    ).one()
    return int(count), int(max_id)


def _delivery_platform_for(row) -> Optional[str]:
    if (
        row is not None
        and row.kind in {facts.SCAN_ROUND_KIND_FINAL, facts.SCAN_ROUND_KIND_SUPPLEMENT}
        and row.merge_status in _TERMINAL_MERGE_STATUSES
    ):
        return row.platform
    return None


def _finalize_terminal_locked(db, row, *, limit, now) -> Optional[str]:
    """短写事务内补齐终态幂等副作用（不重复写发生/代表）；返回纯字符串 delivery_platform。"""
    if row.merge_status not in _TERMINAL_MERGE_STATUSES and row.merge_attempts >= limit:
        _failed_final(db, row, row.merge_summary or {}, attempts=row.merge_attempts, limit=limit, now=now)
    if row.merge_status == 'OK':
        evidence_publication.ensure_partition_publications(
            db, plan_run_id=row.plan_run_id, platform=row.platform,
        )
    return _delivery_platform_for(row)


def _locked_round_matches_run(db, plan_run_id: int, fact_round_id: int):
    """短写事务内取锁并复读轮次行；不可合并时返回 None（锁随会话结束释放）。"""
    if facts.lock_shadow_merge(db, plan_run_id=plan_run_id) is None:
        return None
    row = facts.get_scan_round(db, round_id=fact_round_id)
    if (
        row is None
        or row.plan_run_id != plan_run_id
        or row.platform not in _SUPPORTED_PLATFORMS
        or row.status != facts.SCAN_ROUND_STATUS_CLOSED
    ):
        return None
    return row


def run_shadow_merge(plan_run_id: int, fact_round_id: int, *, matcher=None):
    """生产 SAQ 入口：短只读快照 → 事务外读报表/跑 match_issues → 短写事务落库（#4694）。"""
    settings = get_scheduler_settings()
    if not settings.stp_scan_round_shadow_enabled:
        return
    limit = settings.stp_scan_round_merge_max_attempts
    active_matcher = match_issues if matcher is None else matcher

    for _ in range(_MAX_SNAPSHOT_RETRIES):
        # (a) 短只读事务：不加行锁读取轮次与既有签名快照，提交后立即释放连接。
        with SessionLocal() as db:
            row = db.execute(select(ScanRound).where(ScanRound.id == fact_round_id)).scalar_one_or_none()
            if (
                row is None
                or row.plan_run_id != plan_run_id
                or row.platform not in _SUPPORTED_PLATFORMS
                or row.status != facts.SCAN_ROUND_STATUS_CLOSED
            ):
                db.rollback()
                return
            now = _utcnow()
            merge_status = row.merge_status
            merge_attempts = int(row.merge_attempts or 0)
            terminal = merge_status in _TERMINAL_MERGE_STATUSES
            exhausted = merge_attempts >= limit
            if (
                not terminal
                and not exhausted
                and row.merge_next_retry_at is not None
                and now < row.merge_next_retry_at
            ):
                db.rollback()
                return
            platform = row.platform
            expected_set = row.expected_set or []
            if not terminal and not exhausted:
                existing = facts.list_issue_signatures(db, platform=platform)
                watermark = _signature_watermark(db, platform)
            else:
                existing, watermark = [], None
            db.commit()
        # 会话已退出：终态/已超重试上限分支只做幂等收尾。
        if terminal or exhausted:
            delivery_platform = None
            with SessionLocal() as db:
                locked = _locked_round_matches_run(db, plan_run_id, fact_round_id)
                if locked is None:
                    db.rollback()
                    return
                if locked.merge_status in _TERMINAL_MERGE_STATUSES or locked.merge_attempts >= limit:
                    delivery_platform = _finalize_terminal_locked(db, locked, limit=limit, now=_utcnow())
                db.commit()
            if delivery_platform is not None:
                shadow_delivery.try_register_delivery_version(plan_run_id, platform=delivery_platform)
            return

        # (b) 事务外：读取共享盘报表、构造 request、执行 matcher 并校验输出（无任何 DB 事务/连接/锁）。
        failed_error = None
        try:
            no_input, summary, groups, report_by_ref = _prepare_ingest(expected_set)
            request = {} if no_input else build_request(existing, groups)
            matches = {} if no_input else _match_groups(request, platform, active_matcher)
        except Exception as exc:
            logger.exception('shadow_merge_failed round=%d attempt=%d', fact_round_id, merge_attempts + 1)
            no_input, summary, groups, report_by_ref, request, matches = False, {}, [], {}, {}, {}
            failed_error = (type(exc).__name__, str(exc)[:500])

        # (c) 短写事务：取锁、复核幂等/尝试计数/签名水位，写库并提交。
        retry_snapshot = False
        delivery_platform = None
        with SessionLocal() as db:
            locked = _locked_round_matches_run(db, plan_run_id, fact_round_id)
            if locked is None:
                db.rollback()
                return
            now = _utcnow()
            if locked.merge_status in _TERMINAL_MERGE_STATUSES:
                # 并发触发已完成合并：只补齐幂等发布/交付，绝不重写事实或递增 attempts。
                delivery_platform = _finalize_terminal_locked(db, locked, limit=limit, now=now)
                db.commit()
            elif locked.merge_next_retry_at is not None and now < locked.merge_next_retry_at:
                # 并发尝试刚失败并进入退避：尊重退避窗口，不覆盖。
                db.rollback()
                return
            elif int(locked.merge_attempts or 0) != merge_attempts:
                db.rollback()
                retry_snapshot = True
            elif failed_error is None and not no_input and _signature_watermark(db, locked.platform) != watermark:
                # 事务外期间其他合并新增了同平台 IssueSignature：释放锁，重读快照并受控重匹配。
                db.rollback()
                retry_snapshot = True
            else:
                attempts = int(locked.merge_attempts or 0) + 1
                if failed_error is not None:
                    status = 'FAILED'
                    summary = {**_summary(), 'error_type': failed_error[0], 'error': failed_error[1]}
                elif no_input:
                    status = 'NO_INPUT'
                else:
                    try:
                        with db.begin_nested():
                            status, summary = _persist_ingest(
                                db, locked, summary, groups, report_by_ref, request, matches,
                            )
                    except Exception as exc:
                        logger.exception('shadow_merge_failed round=%d attempt=%d', fact_round_id, attempts)
                        status = 'FAILED'
                        summary = {**_summary(), 'error_type': type(exc).__name__, 'error': str(exc)[:500]}
                finished_at = _utcnow()
                if status == 'FAILED' and attempts >= limit:
                    merged = _failed_final(db, locked, summary, attempts=attempts, limit=limit, now=finished_at)
                else:
                    next_retry_at = (
                        finished_at + timedelta(seconds=settings.stp_scan_round_report_wait_seconds)
                        if status == 'FAILED' else None
                    )
                    merged = facts.record_scan_round_merge(
                        db, round_id=fact_round_id, status=status,
                        summary={**summary, 'attempts': attempts}, attempts=attempts,
                        next_retry_at=next_retry_at, now=finished_at,
                    )
                if merged.merge_status == 'OK':
                    evidence_publication.ensure_partition_publications(
                        db, plan_run_id=plan_run_id, platform=merged.platform,
                    )
                delivery_platform = _delivery_platform_for(merged)
                db.commit()

        if retry_snapshot:
            continue
        if delivery_platform is not None:
            shadow_delivery.try_register_delivery_version(plan_run_id, platform=delivery_platform)
        return

    logger.warning(
        'shadow_merge_snapshot_retry_exhausted plan_run_id=%d fact_round_id=%d retries=%d',
        plan_run_id, fact_round_id, _MAX_SNAPSHOT_RETRIES,
    )
