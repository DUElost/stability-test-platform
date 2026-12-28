"""G4 occurrence/selection integration against isolated PostgreSQL."""
import json
from datetime import datetime, timezone, timedelta
from uuid import uuid4

import pytest

from sqlalchemy import select
from backend.services import issue_fact_store as facts
from backend.models.device_log_event import DeviceLogEvent
from backend.models.issue_fact import IssueOccurrence, IssueOccurrenceEvent, RepresentativeSelection
from backend.tests.fixtures.scan_membership import fixture_report


def setup_round(db, tmp_path, sample_host, *, key=None, round_no=1, dle=None, complete=True, kind='PERIODIC'):
    from backend.models.plan import Plan
    from backend.models.plan_run import PlanRun
    if db.get(PlanRun, 42) is None:
        plan = Plan(name=f'g4-{uuid4()}', created_by='pytest')
        db.add(plan)
        db.flush()
        db.add(PlanRun(id=42, plan_id=plan.id, status='RUNNING', plan_snapshot={}, run_type='MANUAL', triggered_by='pytest'))
        db.flush()
    root = tmp_path / str(round_no)
    root.mkdir()
    ref, sidecar = fixture_report(root)
    if dle is None:
        dle = DeviceLogEvent(id=uuid4(), serial='SN1', platform='MTK', event_type='JE', state='LOCAL',
                             local_path='/event', host_id=sample_host.id, plan_run_id=42,
                             occurrence_key=key, detected_at=datetime.now(timezone.utc))
        db.add(dle)
        db.flush()
    ref['host_id'] = sample_host.id
    from pathlib import Path
    Path(ref['mapping_uri']).write_text(json.dumps({'rows': [{
        'sheet': 'aeeexp', 'row': 2, 'path': '/event/db.dbg', 'mapped': True,
        'dle_id': str(dle.id), 'occurrence_key': key, 'source': 'local',
        'evidence': dict.fromkeys(['dblog', 'mobilelog', 'bugreport'], complete)}]}))
    r = facts.record_scan_round(db, plan_run_id=42, platform='mtk', round_no=round_no,
        kind=kind, input_cutoff_at=datetime.now(timezone.utc),
        expected_set=[{'host_id': sample_host.id, 'platform': 'mtk', 'coverage': 'RECEIVED', 'reports': [ref]}])
    facts.set_scan_round_status(db, round_id=r.id, status='CLOSED')
    return r, dle


def match(req):
    return {'schema': 'stp.issue_match_result', 'schema_version': '1.0', 'results': [
        {'ref': r['ref'], 'matched_issue_id': req['existing'][0]['issue_id'] if req['existing'] else None,
         'new_group': None if req['existing'] else 'n1', 'branch': 'similarity'} for r in req['rows']]}


def test_fail_open_reused_across_rounds(db_session, sample_host, tmp_path):
    from backend.services.shadow_merge import merge_round
    one, dle = setup_round(db_session, tmp_path, sample_host)
    merge_round(db_session, one.id, matcher=match)
    two, _ = setup_round(db_session, tmp_path, sample_host, round_no=2, dle=dle)
    merge_round(db_session, two.id, matcher=match)
    assert len(db_session.scalars(select(IssueOccurrence)).all()) == 1
    assert two.merge_summary['reused_occurrences'] == 1
    assert two.merge_summary['unprovable_representatives'] == 1


def test_selected_representative_not_reselected(db_session, sample_host, tmp_path):
    from backend.services.shadow_merge import merge_round
    one, first = setup_round(db_session, tmp_path, sample_host, key='a'*64)
    merge_round(db_session, one.id, matcher=match)
    two, older = setup_round(db_session, tmp_path, sample_host, key='b'*64, round_no=2)
    older.detected_at = first.detected_at - timedelta(hours=1)
    merge_round(db_session, two.id, matcher=match)
    chosen = db_session.scalars(select(RepresentativeSelection)).one()
    assert chosen.dle_id == first.id
    assert len(db_session.scalars(select(IssueOccurrence)).all()) == 2
    assert len(db_session.scalars(select(IssueOccurrenceEvent)).all()) == 2


def test_no_input_aggregate_and_mapping_mismatch(db_session, sample_host, tmp_path):
    from pathlib import Path
    from backend.services.shadow_merge import merge_round
    one, _ = setup_round(db_session, tmp_path, sample_host)
    one.expected_set = []
    assert merge_round(db_session, one.id, matcher=lambda _: (_ for _ in ()).throw(AssertionError())).merge_status == 'NO_INPUT'
    two, _ = setup_round(db_session, tmp_path, sample_host, round_no=2)
    Path(two.expected_set[0]['reports'][0]['mapping_uri']).write_text('{"rows":[]}')
    summary = merge_round(db_session, two.id, matcher=match).merge_summary
    assert summary['mapping_mismatched_reports'] == 1
    assert summary['degraded_coverage'] == 0
    three, _ = setup_round(db_session, tmp_path, sample_host, round_no=3)
    ref = three.expected_set[0]['reports'][0]
    aggregate = Path(ref['storage_uri']).with_name('Result_org_dedup_org_123.xls')
    Path(ref['storage_uri']).rename(aggregate)
    three.expected_set = [{**three.expected_set[0], 'reports': [{**ref, 'storage_uri': str(aggregate)}]}]
    assert merge_round(db_session, three.id, matcher=lambda _: (_ for _ in ()).throw(AssertionError())).merge_status == 'OK'
    assert not db_session.scalars(select(IssueOccurrence)).all()


@pytest.mark.parametrize(('field', 'bad_value'), [('sheet', 'different'), ('row', 123), ('path', '/other')])
def test_mapping_join_mismatch_degrades_coverage(db_session, sample_host, tmp_path, field, bad_value):
    from pathlib import Path
    from unittest.mock import Mock
    from backend.services.shadow_merge import merge_round

    row, _ = setup_round(db_session, tmp_path, sample_host)
    path = Path(row.expected_set[0]['reports'][0]['mapping_uri'])
    mapping = json.loads(path.read_text())
    mapping['rows'][0][field] = bad_value
    path.write_text(json.dumps(mapping))

    matcher = Mock(side_effect=match)
    merged = merge_round(db_session, row.id, matcher=matcher)
    assert merged.merge_status == 'OK'
    assert merged.merge_summary['mapping_mismatched_reports'] == 1
    assert merged.merge_summary['degraded_coverage'] == 1
    assert merged.merge_summary['degraded_by_reason'] == {'mapping_mismatch': 1}
    assert merged.merge_summary['new_occurrences'] == 0
    matcher.assert_not_called()


@pytest.mark.parametrize(('meta', 'versions'), [
    (['foreign meta shape'], {'tool': None, 'rule': None, 'parsers': None}),
    (
        {'tool': {'version': '2.1.1', 'release': ['foreign']},
         'rule': {'id': 'mtk-aee-dedup', 'version': ['foreign']},
         'parsers': {'recognizeexception': '1', 'foreign': ['unknown']}, 'run': ['foreign']},
        {'tool': {'version': '2.1.1'}, 'rule': {'id': 'mtk-aee-dedup'}, 'parsers': {'recognizeexception': '1'}},
    ),
])
def test_unsupported_sidecar_keeps_only_safe_versions(db_session, sample_host, tmp_path, meta, versions):
    from pathlib import Path
    from unittest.mock import Mock
    from backend.services.shadow_merge import merge_round

    row, _ = setup_round(db_session, tmp_path, sample_host)
    ref = row.expected_set[0]['reports'][0]
    path = Path(ref['membership_uri'])
    sidecar = json.loads(path.read_text())
    sidecar.update(schema_version='2.0', meta=meta)
    path.write_text(json.dumps(sidecar))

    matcher = Mock(side_effect=match)
    merged = merge_round(db_session, row.id, matcher=matcher)
    assert merged.merge_status == 'OK'
    assert merged.merge_next_retry_at is None
    assert merged.merge_summary['degraded_coverage'] == 1
    assert merged.merge_summary['degraded_by_reason'] == {'sidecar_unusable': 1}
    assert merged.merge_summary['reports'] == [{'storage_uri': ref['storage_uri'], **versions}]
    assert merged.merge_summary['new_occurrences'] == 0
    matcher.assert_not_called()


def test_tool_failure_rolls_back_facts_and_can_retry(db_session, sample_host, tmp_path, monkeypatch):
    from backend.services.shadow_merge import merge_round
    one, _ = setup_round(db_session, tmp_path, sample_host)
    def failed(_):
        raise RuntimeError('tool failed')
    merge_round(db_session, one.id, matcher=failed)
    assert one.merge_status == 'FAILED'
    assert not db_session.scalars(select(RepresentativeSelection)).all()
    assert not db_session.scalars(select(IssueOccurrence)).all()
    from backend.services import shadow_merge
    retry_at = one.merge_next_retry_at
    monkeypatch.setattr(shadow_merge, '_utcnow', lambda: retry_at)
    merge_round(db_session, one.id, matcher=match)
    assert one.merge_status == 'OK'
    before = one.merge_summary
    merge_round(db_session, one.id, matcher=failed)
    assert one.merge_summary == before


def test_complete_priority_pending_final_fallback_and_no_splicing(db_session, sample_host, tmp_path):
    from backend.services.shadow_merge import merge_round
    one, first = setup_round(db_session, tmp_path, sample_host, key='a'*64, complete=False)
    merge_round(db_session, one.id, matcher=match)
    assert db_session.scalars(select(RepresentativeSelection)).one().selection_status == 'PENDING'
    two, complete = setup_round(db_session, tmp_path, sample_host, key='b'*64, round_no=2)
    merge_round(db_session, two.id, matcher=match)
    assert db_session.scalars(select(RepresentativeSelection)).one().dle_id == complete.id
    # Another issue remains pending even if pieces exist in different events.
    three, oldest = setup_round(db_session, tmp_path, sample_host, key='c'*64, round_no=3, complete=False)
    def new(req):
        return {'schema': 'stp.issue_match_result', 'schema_version': '1.0', 'results': [
            {'ref': r['ref'], 'matched_issue_id': None, 'new_group': 'n2', 'branch': 'similarity'} for r in req['rows']]}
    merge_round(db_session, three.id, matcher=new)
    four, newest = setup_round(db_session, tmp_path, sample_host, key='d'*64, round_no=4, kind='FINAL', complete=False)
    def second(req):
        out=match(req)
        out['results'][0]['matched_issue_id']=req['existing'][-1]['issue_id']
        return out
    merge_round(db_session, four.id, matcher=second)
    choices=db_session.scalars(select(RepresentativeSelection).order_by(RepresentativeSelection.signature_id)).all()
    assert choices[-1].dle_id == oldest.id and choices[-1].evidence_status == 'INCOMPLETE'


def test_duplicate_links_and_signature_disagreement(db_session, sample_host, tmp_path):
    from pathlib import Path
    from backend.services.shadow_merge import merge_round
    one, first = setup_round(db_session, tmp_path, sample_host, key='a'*64)
    duplicate = DeviceLogEvent(id=uuid4(), serial=first.serial, platform=first.platform, event_type=first.event_type,
        state='REMOTE', local_path=first.local_path, remote_path='/another', host_id=sample_host.id,
        plan_run_id=42, occurrence_key=first.occurrence_key, detected_at=first.detected_at)
    db_session.add(duplicate);db_session.flush()
    mp=Path(one.expected_set[0]['reports'][0]['mapping_uri']);data=json.loads(mp.read_text())
    data['rows'][0]['duplicate_dle_ids']=[str(duplicate.id)];mp.write_text(json.dumps(data))
    merge_round(db_session, one.id, matcher=match)
    assert len(db_session.scalars(select(IssueOccurrence)).all())==1
    assert len(db_session.scalars(select(IssueOccurrenceEvent)).all())==2
    two, _ = setup_round(db_session, tmp_path, sample_host, key='a'*64, round_no=2, dle=first)
    def disagrees(req):
        return {'schema':'stp.issue_match_result','schema_version':'1.0','results':[
            {'ref':r['ref'],'matched_issue_id':None,'new_group':'new','branch':'similarity'} for r in req['rows']]}
    # Same representative identity also resolves the normalized signature key.
    other=facts.record_issue_signature(db_session, signature_raw=json.dumps({'exp_class':'JE','package':'p','caused_by':'different'}),
        normalized_key='different',platform='mtk',event_type='JE',seen_at=first.detected_at)
    def other_issue(req):
        return {'schema':'stp.issue_match_result','schema_version':'1.0','results':[
            {'ref':r['ref'],'matched_issue_id':str(other.id),'new_group':None,'branch':'similarity'} for r in req['rows']]}
    merge_round(db_session,two.id,matcher=other_issue)
    assert two.merge_summary['issue_signature_disagreement']==1
    assert len(db_session.scalars(select(IssueOccurrence)).all())==1


def test_shadow_switch_off_neither_queue_nor_run(monkeypatch):
    from types import SimpleNamespace
    from backend.services import shadow_scan_rounds, shadow_merge
    from backend.core.settings import scheduler
    monkeypatch.setattr(scheduler,'get_scheduler_settings',lambda: SimpleNamespace(stp_scan_round_shadow_enabled=False))
    monkeypatch.setattr(shadow_scan_rounds,'get_scheduler_settings',scheduler.get_scheduler_settings)
    monkeypatch.setattr(shadow_merge,'get_scheduler_settings',scheduler.get_scheduler_settings)
    monkeypatch.setattr(shadow_scan_rounds,'SessionLocal',lambda: (_ for _ in ()).throw(AssertionError('database touched')))
    shadow_scan_rounds.sweep_shadow_scan_rounds()
    shadow_merge.run_shadow_merge(42,1)


def test_empty_receipt_can_finalize_prior_pending_candidate(db_session,sample_host,tmp_path):
    from backend.services.shadow_merge import merge_round
    one,first=setup_round(db_session,tmp_path,sample_host,key='a'*64,complete=False)
    merge_round(db_session,one.id,matcher=match)
    two,_=setup_round(db_session,tmp_path,sample_host,key='b'*64,round_no=2,kind='FINAL')
    two.expected_set=[{'host_id':sample_host.id,'platform':'mtk','coverage':'EMPTY','reports':[{'empty_receipt':True}]}]
    merge_round(db_session,two.id,matcher=match)
    assert two.merge_status=='OK'
    chosen=db_session.scalars(select(RepresentativeSelection)).one()
    assert chosen.dle_id==first.id and chosen.evidence_status=='INCOMPLETE'


def test_empty_string_key_is_fail_open_not_a_unique_key(db_session,sample_host,tmp_path):
    from backend.services.shadow_merge import merge_round
    one,_=setup_round(db_session,tmp_path,sample_host,key='')
    merge_round(db_session,one.id,matcher=match)
    two,_=setup_round(db_session,tmp_path,sample_host,key='',round_no=2)
    merge_round(db_session,two.id,matcher=match)
    assert two.merge_status=='OK'
    assert len(db_session.scalars(select(IssueOccurrence)).all())==2


def test_same_occurrence_observed_in_another_run_is_counted_there(db_session,sample_host,tmp_path):
    from backend.models.plan_run import PlanRun
    from backend.services.shadow_merge import merge_round
    one,first=setup_round(db_session,tmp_path,sample_host,key='a'*64)
    merge_round(db_session,one.id,matcher=match)
    original=db_session.get(PlanRun,42)
    another=PlanRun(plan_id=original.plan_id,status='RUNNING',plan_snapshot={},run_type='MANUAL',triggered_by='pytest')
    db_session.add(another);db_session.flush()
    repeat=DeviceLogEvent(serial=first.serial,platform='MTK',event_type='JE',state='LOCAL',
        local_path='/same',host_id=sample_host.id,plan_run_id=another.id,
        occurrence_key=first.occurrence_key,detected_at=first.detected_at)
    db_session.add(repeat);db_session.flush()
    occurrence=db_session.scalars(select(IssueOccurrence)).one()
    facts.link_occurrence_event(db_session,occurrence_id=occurrence.id,dle_id=repeat.id,signature_id=occurrence.signature_id)
    assert facts.count_occurrences(db_session,signature_id=occurrence.signature_id,plan_run_id=another.id)==1
    assert facts.count_machines(db_session,signature_id=occurrence.signature_id,plan_run_id=another.id)==1
    saved=facts.record_scan_round(db_session,plan_run_id=another.id,platform='mtk',round_no=1,
        kind='FINAL',input_cutoff_at=datetime.now(timezone.utc),expected_set=[])
    facts.set_scan_round_status(db_session,round_id=saved.id,status='CLOSED')
    facts.record_scan_round_merge(db_session,round_id=saved.id,status='OK',
        summary={'candidates':[{'occurrence_id':occurrence.id}]})
    db_session.delete(repeat);db_session.flush()
    assert facts.count_occurrences(db_session,signature_id=occurrence.signature_id,plan_run_id=another.id)==1
    assert facts.count_machines(db_session,signature_id=occurrence.signature_id,plan_run_id=another.id)==1


def test_same_new_group_uses_sorted_first_identity_and_records_versions(db_session,sample_host,tmp_path):
    import hashlib
    from pathlib import Path
    from backend.models.issue_fact import IssueSignature
    from backend.services.shadow_merge import merge_round
    one,_=setup_round(db_session,tmp_path,sample_host,key='a'*64)
    two,_=setup_round(db_session,tmp_path,sample_host,key='b'*64,round_no=2)
    a=one.expected_set[0]['reports'][0]
    b=two.expected_set[0]['reports'][0]
    renamed=Path(b['storage_uri']).with_name('Result_z_org.xls')
    Path(b['storage_uri']).rename(renamed);b={**b,'storage_uri':str(renamed)}
    for ref,version in [(a,'2.1.1'),(b,'2.1.2')]:
        side=Path(ref['membership_uri']);data=json.loads(side.read_text())
        data['meta'].update(tool={'version':version},rule={'id':'mtk-aee-dedup','version':'1'},parsers={'recognizeexception':'1'})
        side.write_text(json.dumps(data))
    one.expected_set=[{**one.expected_set[0],'reports':[b,a]}]
    merge_round(db_session,one.id,matcher=match)
    assert one.merge_status=='OK'
    assert one.merge_summary['extractor_versions_mixed'] is True
    sig=db_session.scalars(select(IssueSignature)).one()
    assert sig.normalized_key==hashlib.sha256(('mtk|similarity|'+'a'*64).encode()).hexdigest()
    assert facts.count_occurrences(db_session,signature_id=sig.id,plan_run_id=42)==2
    assert one.merge_summary['issues']==1


@pytest.mark.parametrize("mapped", [False, True])
def test_filtered_rows_do_not_enter_match_or_occurrences(db_session,sample_host,tmp_path,mapped):
    from pathlib import Path
    from backend.services.shadow_merge import merge_round
    one,_=setup_round(db_session,tmp_path,sample_host,key='a'*64)
    ref=one.expected_set[0]['reports'][0]
    side=Path(ref['membership_uri']);data=json.loads(side.read_text())
    data['rows'][0].update(branch='filtered',group=None,filter_reason='not_in_pkglist')
    data['groups']=[];side.write_text(json.dumps(data))
    mp=Path(ref['mapping_uri']);mapping=json.loads(mp.read_text())
    mapping['rows'][0]['mapped']=mapped;mp.write_text(json.dumps(mapping))
    merge_round(db_session,one.id,matcher=lambda _: (_ for _ in ()).throw(AssertionError('filtered sent to tool')))
    assert one.merge_status=='OK'
    assert one.merge_summary['filtered_by_reason']=={'not_in_pkglist':1}
    assert one.merge_summary['mapping_unmapped_rows']==int(not mapped)
    assert one.merge_summary['unmapped_rows']==0
    assert one.merge_summary['unfiltered_rows']==0
    assert not db_session.scalars(select(IssueOccurrence)).all()


def _append_mapped_member(ref, dle, key):
    import hashlib
    from pathlib import Path
    import xlrd
    import xlwt
    path=Path(ref['storage_uri'])
    old=xlrd.open_workbook(str(path)).sheet_by_name('aeeexp')
    values=[old.row_values(i) for i in range(old.nrows)]
    member=list(values[1]);member[0]=1;member[1]='/event/member2.dbg'
    book=xlwt.Workbook();sheet=book.add_sheet('aeeexp')
    for i,row in enumerate([*values,member]):
        for j,value in enumerate(row): sheet.write(i,j,value)
    book.save(str(path))
    mp=Path(ref['mapping_uri']);mapping=json.loads(mp.read_text())
    mapping['rows'][0].update(mapped=False,dle_id=None,occurrence_key=None,source=None,unmapped_reason='no_source')
    mapping['rows'].append({'sheet':'aeeexp','row':3,'path':member[1],'mapped':True,
        'dle_id':str(dle.id),'occurrence_key':key,'source':'local','evidence':{}})
    mp.write_text(json.dumps(mapping))
    sp=Path(ref['membership_uri']);side=json.loads(sp.read_text())
    side['meta']['reports']['org_xls']['sha256']=hashlib.sha256(path.read_bytes()).hexdigest()
    side['rows'].append({'org_row':2,'path':member[1],'branch':'similarity','group':'g1'})
    side['groups'][0]['member_rows']=[1,2]
    sp.write_text(json.dumps(side))


def test_v119_unmapped_representative_anchors_mapped_member(db_session,sample_host,tmp_path):
    import hashlib
    from backend.models.issue_fact import IssueSignature
    from backend.services.shadow_merge import merge_round
    one,dle=setup_round(db_session,tmp_path,sample_host,key='a'*64)
    ref=one.expected_set[0]['reports'][0]
    _append_mapped_member(ref,dle,'a'*64)
    requests=[]
    def observed(req):
        requests.append(req)
        return match(req)
    merge_round(db_session,one.id,matcher=observed)
    assert one.merge_status=='OK'
    signature=db_session.scalars(select(IssueSignature)).one()
    assert signature.normalized_key==hashlib.sha256(('mtk|similarity|'+'a'*64).encode()).hexdigest()
    assert len(requests[0]['rows'])==1
    assert requests[0]['rows'][0]['path']=='/event/db.dbg'
    assert one.merge_summary['unmapped_by_reason']=={'no_source':1}
    assert facts.count_occurrences(db_session,signature_id=signature.id,plan_run_id=42)==1


def test_v119_keyed_member_in_later_representative_beats_fail_open(db_session,sample_host,tmp_path):
    import hashlib
    from pathlib import Path
    from backend.models.issue_fact import IssueSignature
    from backend.services.shadow_merge import merge_round
    one,_=setup_round(db_session,tmp_path,sample_host,key=None)
    two,_=setup_round(db_session,tmp_path,sample_host,key='b'*64,round_no=2)
    a=one.expected_set[0]['reports'][0];b=two.expected_set[0]['reports'][0]
    new=Path(b['storage_uri']).with_name('Result_z_org.xls')
    Path(b['storage_uri']).rename(new);b={**b,'storage_uri':str(new)}
    one.expected_set=[{**one.expected_set[0],'reports':[b,a]}]
    merge_round(db_session,one.id,matcher=match)
    assert one.merge_status=='OK'
    signature=db_session.scalars(select(IssueSignature)).one()
    assert signature.normalized_key==hashlib.sha256(('mtk|similarity|'+'b'*64).encode()).hexdigest()
    assert one.merge_summary['unprovable_anchors']==0
    assert one.merge_summary['new_occurrences']==2


def test_v119_unprovable_group_is_counted_and_still_matches_tool(db_session,sample_host,tmp_path):
    from pathlib import Path
    from backend.models.issue_fact import IssueSignature
    from backend.services.shadow_merge import merge_round
    one,_=setup_round(db_session,tmp_path,sample_host,key='a'*64)
    ref=one.expected_set[0]['reports'][0]
    mp=Path(ref['mapping_uri']);mapping=json.loads(mp.read_text())
    mapping['rows'][0].update(mapped=False,dle_id=None,occurrence_key=None,source=None,unmapped_reason='no_source')
    mp.write_text(json.dumps(mapping))
    called=[]
    def observed(req):
        called.append(req)
        return match(req)
    merge_round(db_session,one.id,matcher=observed)
    assert one.merge_status=='OK'
    assert len(called)==1 and len(called[0]['rows'])==1
    assert not db_session.scalars(select(IssueSignature)).all()
    assert not db_session.scalars(select(IssueOccurrence)).all()
    assert one.merge_summary['unprovable_groups']==1
    assert one.merge_summary['unmapped_by_reason']=={'unprovable_group':1}


def test_v119_member_rows_order_is_the_anchor_order(db_session,sample_host,tmp_path):
    import hashlib
    from pathlib import Path
    from backend.models.issue_fact import IssueSignature
    from backend.services.shadow_merge import merge_round
    one,first=setup_round(db_session,tmp_path,sample_host,key='a'*64)
    _,second=setup_round(db_session,tmp_path,sample_host,key='b'*64,round_no=2)
    ref=one.expected_set[0]['reports'][0]
    _append_mapped_member(ref,second,'b'*64)
    mp=Path(ref['mapping_uri']);mapping=json.loads(mp.read_text())
    mapping['rows'][0].update(mapped=True,dle_id=str(first.id),occurrence_key='a'*64,source='local')
    mp.write_text(json.dumps(mapping))
    sp=Path(ref['membership_uri']);side=json.loads(sp.read_text())
    side['groups'][0]['member_rows']=[2,1]
    sp.write_text(json.dumps(side))
    merge_round(db_session,one.id,matcher=match)
    assert one.merge_status=='OK'
    sig=db_session.scalars(select(IssueSignature)).one()
    assert sig.normalized_key==hashlib.sha256(('mtk|similarity|'+'b'*64).encode()).hexdigest()
    assert one.merge_summary['new_occurrences']==2


def test_v119_earlier_unmapped_group_keeps_signature_with_later_anchor(db_session,sample_host,tmp_path):
    import hashlib
    from pathlib import Path
    from backend.models.issue_fact import IssueSignature
    from backend.services.shadow_merge import merge_round
    one,_=setup_round(db_session,tmp_path,sample_host,key=None)
    two,_=setup_round(db_session,tmp_path,sample_host,key='b'*64,round_no=2)
    a=one.expected_set[0]['reports'][0];b=two.expected_set[0]['reports'][0]
    mp=Path(a['mapping_uri']);mapping=json.loads(mp.read_text())
    mapping['rows'][0].update(mapped=False,dle_id=None,occurrence_key=None,source=None,unmapped_reason='no_source')
    mp.write_text(json.dumps(mapping))
    sp=Path(a['membership_uri']);side=json.loads(sp.read_text())
    side['groups'][0]['representative_signature']['caused_by']='first signature raw'
    sp.write_text(json.dumps(side))
    renamed=Path(b['storage_uri']).with_name('Result_z_org.xls')
    Path(b['storage_uri']).rename(renamed);b={**b,'storage_uri':str(renamed)}
    one.expected_set=[{**one.expected_set[0],'reports':[b,a]}]
    merge_round(db_session,one.id,matcher=match)
    assert one.merge_status=='OK'
    sig=db_session.scalars(select(IssueSignature)).one()
    assert sig.normalized_key==hashlib.sha256(('mtk|similarity|'+'b'*64).encode()).hexdigest()
    assert json.loads(sig.signature_raw)['caused_by']=='first signature raw'
    assert one.merge_summary['unprovable_groups']==0
    assert one.merge_summary['unmapped_by_reason']=={'no_source':1}
    assert one.merge_summary['new_occurrences']==1


def test_v119_unmapped_representative_can_use_fail_open_member(db_session,sample_host,tmp_path):
    import hashlib
    from backend.models.issue_fact import IssueSignature
    from backend.services.shadow_merge import merge_round
    one,dle=setup_round(db_session,tmp_path,sample_host,key=None)
    _append_mapped_member(one.expected_set[0]['reports'][0],dle,None)
    merge_round(db_session,one.id,matcher=match)
    assert one.merge_status=='OK'
    signature=db_session.scalars(select(IssueSignature)).one()
    assert signature.normalized_key==hashlib.sha256(f'mtk|similarity|unprovable|{dle.id}'.encode()).hexdigest()
    assert one.merge_summary['unprovable_anchors']==1
    assert one.merge_summary['unmapped_by_reason']=={'no_source':1}
    assert one.merge_summary['new_occurrences']==1


def test_merge_retries_even_without_scan_candidates(db_session,sample_host,tmp_path,monkeypatch):
    from datetime import timedelta
    from types import SimpleNamespace
    from unittest.mock import Mock
    from sqlalchemy.orm import sessionmaker
    from backend.services import shadow_scan_rounds as shadow
    one,_=setup_round(db_session,tmp_path,sample_host,key='a'*64)
    facts.record_scan_round_merge(db_session,round_id=one.id,status='FAILED',summary={})
    round_id=one.id;db_session.commit()
    factory=sessionmaker(bind=db_session.get_bind())
    monkeypatch.setattr(shadow,'SessionLocal',factory)
    monkeypatch.setattr(shadow,'get_scheduler_settings',lambda: SimpleNamespace(
        stp_scan_round_shadow_enabled=True,auto_archive_poll_interval_seconds=120))
    monkeypatch.setattr(shadow,'resolve_shared_storage_root',lambda: str(tmp_path))
    # #3875's settled partition is no longer a scan candidate; G4 must still retry.
    monkeypatch.setattr(facts,'list_shadow_scan_run_ids',lambda *_a,**_kw: [])
    monkeypatch.setattr(shadow,'_advance_run',lambda *_a,**_kw: (_ for _ in ()).throw(AssertionError('settled run advanced')))
    queued=Mock();monkeypatch.setattr(shadow,'enqueue_sync',queued)
    now=datetime.now(timezone.utc)
    shadow.sweep_shadow_scan_rounds(now=now)
    shadow.sweep_shadow_scan_rounds(now=now+timedelta(seconds=120))
    assert queued.call_count==2
    assert all(c.args[0]=='shadow_merge_task' and c.kwargs['fact_round_id']==round_id for c in queued.call_args_list)
    assert queued.call_args_list[0].kwargs['key']!=queued.call_args_list[1].kwargs['key']
    with factory() as db:
        facts.record_scan_round_merge(db,round_id=round_id,status='OK',summary={})
        db.commit()
    queued.reset_mock()
    shadow.sweep_shadow_scan_rounds(now=now+timedelta(seconds=240))
    queued.assert_not_called()


def _set_report_device_id(ref, device_id):
    import hashlib
    from pathlib import Path
    import xlrd
    import xlwt
    path=Path(ref['storage_uri'])
    sheet=xlrd.open_workbook(str(path)).sheet_by_name('aeeexp')
    data=[sheet.row_values(i) for i in range(sheet.nrows)]
    data[1][13]=device_id
    book=xlwt.Workbook();out=book.add_sheet('aeeexp')
    for i,row in enumerate(data):
        for j,value in enumerate(row):out.write(i,j,value)
    book.save(str(path))
    sp=Path(ref['membership_uri']);side=json.loads(sp.read_text())
    side['meta']['reports']['org_xls']['sha256']=hashlib.sha256(path.read_bytes()).hexdigest()
    sp.write_text(json.dumps(side))


@pytest.mark.parametrize('serials,device_ids,expected', [
    (['SN-A','SN-B'],['None','None'],2),
    (['SN-A','SN-A'],['None','SN-A'],1),
])
def test_v121_machine_count_uses_dle_serials(db_session,sample_host,tmp_path,serials,device_ids,expected):
    from pathlib import Path
    from backend.services.shadow_merge import merge_round
    one,a_dle=setup_round(db_session,tmp_path,sample_host,key='a'*64)
    two,b_dle=setup_round(db_session,tmp_path,sample_host,key='b'*64,round_no=2)
    a_dle.serial,b_dle.serial=serials
    a=one.expected_set[0]['reports'][0];b=two.expected_set[0]['reports'][0]
    _set_report_device_id(a,device_ids[0]);_set_report_device_id(b,device_ids[1])
    renamed=Path(b['storage_uri']).with_name('Result_z_org.xls')
    Path(b['storage_uri']).rename(renamed);b={**b,'storage_uri':str(renamed)}
    one.expected_set=[{**one.expected_set[0],'reports':[a,b]}]
    merge_round(db_session,one.id,matcher=match)
    assert one.merge_status=='OK'
    occurrence=db_session.scalars(select(IssueOccurrence)).first()
    assert facts.count_machines(db_session,signature_id=occurrence.signature_id,plan_run_id=42)==expected
    assert one.merge_summary['device_id_serial_mismatch']==0


def test_v121_foreign_report_id_logs_counts_and_keeps_dle_serial(db_session,sample_host,tmp_path,monkeypatch,caplog):
    from unittest.mock import Mock
    from backend.services import shadow_merge
    one,dle=setup_round(db_session,tmp_path,sample_host,key='a'*64)
    dle.serial='DLE-SERIAL'
    _set_report_device_id(one.expected_set[0]['reports'][0],'REPORT-SERIAL')
    counter=Mock()
    monkeypatch.setattr(shadow_merge,'shadow_merge_device_id_serial_mismatch_total',counter,raising=False)
    shadow_merge.merge_round(db_session,one.id,matcher=match)
    assert one.merge_status=='OK'
    assert db_session.scalars(select(IssueOccurrence)).one().serial=='DLE-SERIAL'
    assert one.merge_summary['device_id_serial_mismatch']==1
    counter.inc.assert_called_once_with()
    record=next(r for r in caplog.records if 'shadow_merge_device_id_serial_mismatch' in r.getMessage())
    assert f'fact_round_id={one.id}' in record.getMessage()
    assert f'dle_id={dle.id}' in record.getMessage()
    assert 'report_device_id=REPORT-SERIAL' in record.getMessage()
    assert 'dle_serial=DLE-SERIAL' in record.getMessage()


@pytest.mark.parametrize('limit',[3,2])
def test_bounded_merge_failures_stop_at_limit(db_session,sample_host,tmp_path,monkeypatch,caplog,limit):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from backend.services import shadow_merge
    one,_=setup_round(db_session,tmp_path,sample_host,key='a'*64)
    clock=[datetime.now(timezone.utc)]
    monkeypatch.setattr(shadow_merge,'_utcnow',lambda:clock[0],raising=False)
    monkeypatch.setattr(shadow_merge,'get_scheduler_settings',lambda:SimpleNamespace(
        stp_scan_round_merge_max_attempts=limit,stp_scan_round_report_wait_seconds=10))
    terminal_counter=Mock()
    monkeypatch.setattr(shadow_merge,'shadow_merge_failed_final_total',terminal_counter,raising=False)
    matcher=Mock(side_effect=RuntimeError('deterministic matcher failure'))
    start=clock[0]
    for cycle in range(limit+1):
        clock[0]=start+timedelta(seconds=cycle*10)
        shadow_merge.merge_round(db_session,one.id,matcher=matcher)
        # A different SAQ key or an immediate retry must not bypass the wait.
        clock[0]+=timedelta(seconds=5)
        shadow_merge.merge_round(db_session,one.id,matcher=matcher)
    assert matcher.call_count==limit
    assert one.merge_status=='FAILED_FINAL'
    assert one.merge_summary['attempts']==limit
    assert facts.pending_shadow_merge_ids(db_session,plan_run_id=42)==[]
    assert 42 not in facts.list_pending_shadow_merge_run_ids(db_session)
    terminal_counter.inc.assert_called_once_with()
    assert sum('shadow_merge_failed_final ' in r.getMessage() for r in caplog.records)==1


def test_bounded_merge_first_failure_second_success(db_session,sample_host,tmp_path,monkeypatch):
    from types import SimpleNamespace
    from backend.services import shadow_merge
    one,_=setup_round(db_session,tmp_path,sample_host,key='a'*64)
    clock=[datetime.now(timezone.utc)]
    monkeypatch.setattr(shadow_merge,'_utcnow',lambda:clock[0],raising=False)
    monkeypatch.setattr(shadow_merge,'get_scheduler_settings',lambda:SimpleNamespace(
        stp_scan_round_merge_max_attempts=3,stp_scan_round_report_wait_seconds=10))
    calls=[]
    def matcher(req):
        calls.append(clock[0])
        if len(calls)==1:raise RuntimeError('temporary matcher failure')
        return match(req)
    shadow_merge.merge_round(db_session,one.id,matcher=matcher)
    assert one.merge_status=='FAILED'
    clock[0]+=timedelta(seconds=10)
    shadow_merge.merge_round(db_session,one.id,matcher=matcher)
    assert one.merge_status=='OK'
    assert one.merge_summary['attempts']==2
    assert len(calls)==2 and (calls[1]-calls[0]).total_seconds()>=10


def test_merge_wait_and_final_survive_sessions_and_only_manual_reset_requeues(
    db_session, sample_host, tmp_path, monkeypatch,
):
    from unittest.mock import Mock
    from sqlalchemy.orm import sessionmaker
    from backend.core.settings.scheduler import SchedulerSettings
    from backend.services import shadow_merge, shadow_scan_rounds as shadow
    one, _ = setup_round(db_session, tmp_path, sample_host, key='a'*64)
    round_id = one.id
    db_session.commit()
    factory = sessionmaker(bind=db_session.get_bind())
    clock = [datetime.now(timezone.utc)]
    settings = SchedulerSettings(stp_scan_round_shadow_enabled=True,
        stp_scan_round_merge_max_attempts=2, stp_scan_round_report_wait_seconds=10)
    monkeypatch.setattr(shadow_merge, '_utcnow', lambda: clock[0])
    for module in [shadow_merge, shadow]:
        monkeypatch.setattr(module, 'get_scheduler_settings', lambda: settings)
    monkeypatch.setattr(shadow, 'SessionLocal', factory)
    monkeypatch.setattr(shadow, 'resolve_shared_storage_root', lambda: str(tmp_path))
    monkeypatch.setattr(facts, 'list_shadow_scan_run_ids', lambda *_a, **_kw: [])
    queued = Mock()
    monkeypatch.setattr(shadow, 'enqueue_sync', queued)
    matcher = Mock(side_effect=RuntimeError('deterministic failure'))
    def attempt():
        with factory() as db:
            result = shadow_merge.merge_round(db, round_id, matcher=matcher)
            status, attempts, retry_at = result.merge_status, result.merge_attempts, result.merge_next_retry_at
            db.commit()
            return status, attempts, retry_at
    assert attempt() == ('FAILED', 1, clock[0]+timedelta(seconds=10))
    clock[0] += timedelta(seconds=9)
    shadow.sweep_shadow_scan_rounds(now=clock[0])
    queued.assert_not_called()
    assert attempt()[1] == 1  # An already-queued task also respects the persisted deadline.
    clock[0] += timedelta(seconds=1)
    shadow.sweep_shadow_scan_rounds(now=clock[0])
    queued.assert_called_once()
    assert attempt() == ('FAILED_FINAL', 2, None)
    queued.reset_mock()
    clock[0] += timedelta(days=1)
    shadow.sweep_shadow_scan_rounds(now=clock[0])
    queued.assert_not_called()
    assert attempt() == ('FAILED_FINAL', 2, None)
    assert matcher.call_count == 2
    with factory() as db:
        # Ordinary result writes cannot reopen the final failure.
        row = facts.record_scan_round_merge(db, round_id=round_id, status='OK', summary={})
        assert row.merge_status == 'FAILED_FINAL'
        facts.reset_failed_final_shadow_merge(db, round_id=round_id)
        db.commit()
    shadow.sweep_shadow_scan_rounds(now=clock[0])
    queued.assert_called_once()
    with factory() as db:
        row = shadow_merge.merge_round(db, round_id, matcher=match)
        assert row.merge_status == 'OK' and row.merge_summary['attempts'] == 1


# ── #4694：run_shadow_merge 短事务与 PlanRun FOR NO KEY UPDATE 回归 ──


def _plan_run_for_update_calls(fn_node):
    import ast
    found = []
    for node in ast.walk(fn_node):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == 'with_for_update'
        ):
            continue
        cur = node.func.value
        while isinstance(cur, ast.Call):
            if (
                isinstance(cur.func, ast.Name)
                and cur.func.id == 'select'
                and cur.args
                and isinstance(cur.args[0], ast.Name)
                and cur.args[0].id == 'PlanRun'
            ):
                found.append(node)
            cur = cur.func.value if isinstance(cur.func, ast.Attribute) else None
    return found


def _assert_key_share_true(calls):
    assert len(calls) == 1, f'expected 1 PlanRun lock, got {len(calls)}'
    kw = {k.arg: getattr(k.value, 'value', None) for k in calls[0].keywords}
    assert kw.get('key_share') is True, 'PlanRun 行锁必须为 key_share=True（FOR NO KEY UPDATE）'


def test_4694_lock_shadow_merge_no_key_update_static():
    import ast
    from pathlib import Path
    src = Path(__file__).resolve().parents[2] / 'services' / 'issue_fact_store.py'
    tree = ast.parse(src.read_text(encoding='utf-8'))
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == 'lock_shadow_merge')
    _assert_key_share_true(_plan_run_for_update_calls(fn))


def _plan_run_lock_nowait_blocked(db, run_id, mode):
    from sqlalchemy import text
    from sqlalchemy.exc import OperationalError
    try:
        db.execute(text(f'SELECT id FROM plan_run WHERE id = :id FOR {mode} NOWAIT'), {'id': run_id}).scalar_one()
        db.rollback()
        return False
    except OperationalError as exc:
        db.rollback()
        orig = getattr(exc, 'orig', None)
        code = getattr(orig, 'sqlstate', None)
        return code == '55P03' or '55p03' in str(exc).lower() or 'could not obtain lock' in str(exc).lower()


def _insert_child_rows(db, *, run_id, plan_id, host_id, device_id):
    from backend.models.job import JobInstance
    from backend.models.plan_run_artifact import PlanRunArtifact
    db.add(JobInstance(
        plan_run_id=run_id, plan_id=plan_id, device_id=device_id,
        host_id=host_id, status='RUNNING', pipeline_def={'lifecycle': {}},
    ))
    db.add(DeviceLogEvent(
        id=uuid4(), serial=f'SN-{uuid4().hex[:8]}', platform='MTK', event_type='JE',
        state='LOCAL', local_path=f'/event/{uuid4()}', host_id=host_id,
        plan_run_id=run_id, detected_at=datetime.now(timezone.utc),
    ))
    db.add(PlanRunArtifact(
        plan_run_id=run_id, storage_uri=f'/tmp/4694-{uuid4().hex}.xls',
        artifact_type='scan_result_xls',
    ))
    db.flush()


class _OpenSessionTracker:
    """统计 with SessionLocal() 内存活会话数与测试池 checkout 数。"""

    def __init__(self, real_factory, engine):
        import threading
        self._real_factory = real_factory
        self.engine = engine
        self.lock = threading.Lock()
        self.open_count = 0

    def __call__(self):
        session = self._real_factory()
        tracker = self

        class _Tracked:
            def __enter__(self):
                session.__enter__()
                with tracker.lock:
                    tracker.open_count += 1
                return session

            def __exit__(self, exc_type, exc, tb):
                try:
                    return session.__exit__(exc_type, exc, tb)
                finally:
                    with tracker.lock:
                        tracker.open_count -= 1

        return _Tracked()

    def snapshot(self):
        with self.lock:
            return self.open_count, self.engine.pool.checkedout()


def _seed_4694_merge_round(db_session, tmp_path, sample_host):
    from backend.models.host import Device
    from backend.models.plan_run import PlanRun
    row, dle = setup_round(db_session, tmp_path, sample_host, key='a' * 64)
    dev = Device(serial=f'dev-4694-{uuid4().hex[:8]}', host_id=sample_host.id, status='BUSY')
    db_session.add(dev)
    db_session.commit()
    return row.id, dle.id, dev.id, db_session.get(PlanRun, 42).plan_id


def test_4694_lock_shadow_merge_no_key_update_pg_behavior(db_session, sample_host, tmp_path):
    from sqlalchemy import text
    from sqlalchemy.orm import sessionmaker
    _, _, dev_id, plan_id = _seed_4694_merge_round(db_session, tmp_path, sample_host)
    factory = sessionmaker(bind=db_session.get_bind())

    db_a = factory()
    try:
        assert facts.lock_shadow_merge(db_a, plan_run_id=42) is not None

        # FOR NO KEY UPDATE 不阻塞子表外键 FOR KEY SHARE 写入（裸 FOR UPDATE 会在此 lock_timeout）。
        with factory() as db_b:
            db_b.execute(text("SET LOCAL lock_timeout = '1500ms'"))
            _insert_child_rows(db_b, run_id=42, plan_id=plan_id, host_id=sample_host.id, device_id=dev_id)
            db_b.commit()

        with factory() as db_c:
            assert _plan_run_lock_nowait_blocked(db_c, 42, 'NO KEY UPDATE')
        with factory() as db_c:
            assert _plan_run_lock_nowait_blocked(db_c, 42, 'UPDATE')
        with factory() as db_c:
            got_adv = db_c.execute(
                text("SELECT pg_try_advisory_xact_lock(hashtext('b8-shadow-merge:mtk'))")
            ).scalar_one()
            assert got_adv is False
            db_c.rollback()
    finally:
        db_a.rollback()
        db_a.close()


def test_4694_run_shadow_merge_matcher_runs_without_tx_connection_or_locks(
    db_session, sample_host, tmp_path, monkeypatch,
):
    import threading
    import time
    from types import SimpleNamespace
    from sqlalchemy import text
    from sqlalchemy.orm import sessionmaker
    from backend.services import shadow_merge

    round_id, _, dev_id, plan_id = _seed_4694_merge_round(db_session, tmp_path, sample_host)
    engine = db_session.get_bind()
    real_factory = sessionmaker(bind=engine)
    tracker = _OpenSessionTracker(real_factory, engine)

    monkeypatch.setattr(shadow_merge, 'SessionLocal', tracker)
    monkeypatch.setattr(shadow_merge, 'get_scheduler_settings', lambda: SimpleNamespace(
        stp_scan_round_shadow_enabled=True, stp_scan_round_merge_max_attempts=3,
        stp_scan_round_report_wait_seconds=10,
    ))

    started = threading.Event()
    release = threading.Event()
    during_match = {}
    errors = []

    def slow_matcher(req, *, platform='mtk'):
        during_match['tracker'] = tracker.snapshot()
        started.set()
        release.wait(timeout=25)
        return match(req)

    db_session.commit()
    baseline_open, baseline_checkedout = tracker.snapshot()

    monkeypatch.setattr(shadow_merge, 'match_issues', slow_matcher)

    def worker():
        try:
            shadow_merge.run_shadow_merge(42, round_id)
        except Exception as exc:  # pragma: no cover - 失败时回传主线程断言
            errors.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    try:
        deadline = time.monotonic() + 15
        while not started.is_set() and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not errors, errors
        assert started.is_set(), 'matcher 未在预期时间内启动'
        # ① 客户端侧：run_shadow_merge 未持有任何打开的 Session 或额外池连接
        open_now, checkedout_now = during_match['tracker']
        assert open_now == baseline_open == 0
        assert checkedout_now <= baseline_checkedout

        # ② PG 锁侧：无 advisory lock、PlanRun 无 FOR UPDATE/NO KEY UPDATE、ScanRound 无 FOR UPDATE
        with real_factory() as probe:
            got_adv = probe.execute(
                text("SELECT pg_try_advisory_xact_lock(hashtext('b8-shadow-merge:mtk'))")
            ).scalar_one()
            assert got_adv is True
            probe.rollback()
        with real_factory() as probe:
            assert probe.execute(
                text('SELECT id FROM plan_run WHERE id = 42 FOR UPDATE NOWAIT')
            ).scalar_one() == 42
            assert probe.execute(
                text('SELECT id FROM scan_round WHERE id = :rid FOR UPDATE NOWAIT'),
                {'rid': round_id},
            ).scalar_one() == round_id
            probe.rollback()

        # ③ 并发子表外键写入与 FOR KEY SHARE 在 matcher 卡住期间立即完成
        with real_factory() as probe:
            probe.execute(text("SET LOCAL lock_timeout = '1500ms'"))
            _insert_child_rows(probe, run_id=42, plan_id=plan_id, host_id=sample_host.id, device_id=dev_id)
            locked = probe.execute(
                text('SELECT id FROM plan_run WHERE id = 42 FOR KEY SHARE')
            ).scalar_one()
            assert locked == 42
            probe.commit()
        # matcher 仍处于阻塞中
        assert thread.is_alive()
    finally:
        release.set()
        thread.join(timeout=25)
    assert not thread.is_alive()
    assert errors == []

    with real_factory() as check:
        row = facts.get_scan_round(check, round_id=round_id)
        assert row.merge_status == 'OK' and row.merge_attempts == 1
        assert len(check.scalars(select(IssueOccurrence)).all()) == 1
        assert len(check.scalars(select(RepresentativeSelection)).all()) == 1


def test_4694_run_shadow_merge_concurrent_and_repeat_idempotent(
    db_session, sample_host, tmp_path, monkeypatch,
):
    import threading
    from types import SimpleNamespace
    from sqlalchemy.orm import sessionmaker
    from backend.services import shadow_merge

    round_id, _, _, _ = _seed_4694_merge_round(db_session, tmp_path, sample_host)
    factory = sessionmaker(bind=db_session.get_bind())
    monkeypatch.setattr(shadow_merge, 'SessionLocal', factory)
    monkeypatch.setattr(shadow_merge, 'get_scheduler_settings', lambda: SimpleNamespace(
        stp_scan_round_shadow_enabled=True, stp_scan_round_merge_max_attempts=3,
        stp_scan_round_report_wait_seconds=10,
    ))

    barrier = threading.Barrier(2)
    calls = []
    calls_lock = threading.Lock()
    errors = []

    def overlapping_matcher(req):
        with calls_lock:
            calls.append(len(req['existing']))
        # 两个并发 worker 必须都能在事务外同时进入 matcher（旧代码串行持锁会让此处超时）。
        barrier.wait(timeout=15)
        return match(req)

    def worker():
        try:
            shadow_merge.run_shadow_merge(42, round_id, matcher=overlapping_matcher)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=40)
    assert not any(t.is_alive() for t in threads)
    assert errors == []

    # 终态后再次重复触发：不得重跑 matcher 或改写计数/发生
    shadow_merge.run_shadow_merge(42, round_id, matcher=overlapping_matcher)
    assert len(calls) == 2

    with factory() as check:
        row = facts.get_scan_round(check, round_id=round_id)
        assert row.merge_status == 'OK' and row.merge_attempts == 1
        assert row.merge_summary['attempts'] == 1
        assert len(check.scalars(select(IssueOccurrence)).all()) == 1
        assert len(check.scalars(select(RepresentativeSelection)).all()) == 1
        assert len(check.scalars(select(IssueOccurrenceEvent)).all()) == 1


def test_4694_run_shadow_merge_rematches_on_concurrent_platform_signature(
    db_session, sample_host, tmp_path, monkeypatch,
):
    from types import SimpleNamespace
    from sqlalchemy.orm import sessionmaker
    from backend.models.issue_fact import IssueSignature
    from backend.services import shadow_merge

    round_id, _, _, _ = _seed_4694_merge_round(db_session, tmp_path, sample_host)
    factory = sessionmaker(bind=db_session.get_bind())
    monkeypatch.setattr(shadow_merge, 'SessionLocal', factory)
    monkeypatch.setattr(shadow_merge, 'get_scheduler_settings', lambda: SimpleNamespace(
        stp_scan_round_shadow_enabled=True, stp_scan_round_merge_max_attempts=3,
        stp_scan_round_report_wait_seconds=10,
    ))

    calls = []
    concurrent_sig_ids = []
    errors = []

    def inserting_matcher(req):
        try:
            calls.append([i['issue_id'] for i in req['existing']])
            if len(calls) == 1:
                # 模拟另一个 Run 的合并在本进程事务外匹配期间提交了新签名
                other = factory()
                try:
                    now = datetime.now(timezone.utc)
                    sig = facts.record_issue_signature(
                        other, platform='mtk', event_type='JE',
                        normalized_key=uuid4().hex,
                        signature_raw=json.dumps({'exp_class': 'JE', 'package': 'com.other', 'caused_by': 'x'}),
                        seen_at=now,
                    )
                    other.commit()
                    concurrent_sig_ids.append(sig.id)
                finally:
                    other.close()
            return match(req)
        except Exception as exc:
            errors.append(exc)
            raise

    shadow_merge.run_shadow_merge(42, round_id, matcher=inserting_matcher)

    assert errors == []
    assert len(calls) == 2, f'并发新增签名后应受控重匹配一次，实际 matcher 次数={len(calls)}'
    assert concurrent_sig_ids and str(concurrent_sig_ids[0]) in calls[1]

    with factory() as check:
        row = facts.get_scan_round(check, round_id=round_id)
        assert row.merge_status == 'OK' and row.merge_attempts == 1
        occ = check.scalars(select(IssueOccurrence)).all()
        assert len(occ) == 1
        # 复用并发新增的签名，绝不产生陈旧 new_group 重复签名
        assert occ[0].signature_id == concurrent_sig_ids[0]
        assert check.query(IssueSignature).filter(IssueSignature.platform == 'mtk').count() == 1


def test_4694_run_shadow_merge_signature_churn_is_bounded(
    db_session, sample_host, tmp_path, monkeypatch,
):
    from types import SimpleNamespace
    from sqlalchemy.orm import sessionmaker
    from backend.models.issue_fact import IssueSignature  # noqa: F401
    from backend.services import shadow_merge

    round_id, _, _, _ = _seed_4694_merge_round(db_session, tmp_path, sample_host)
    factory = sessionmaker(bind=db_session.get_bind())
    monkeypatch.setattr(shadow_merge, 'SessionLocal', factory)
    monkeypatch.setattr(shadow_merge, 'get_scheduler_settings', lambda: SimpleNamespace(
        stp_scan_round_shadow_enabled=True, stp_scan_round_merge_max_attempts=3,
        stp_scan_round_report_wait_seconds=10,
    ))

    calls = []

    def churn_matcher(req):
        calls.append(1)
        other = factory()
        try:
            facts.record_issue_signature(
                other, platform='mtk', event_type='JE',
                normalized_key=uuid4().hex,
                signature_raw=json.dumps({'exp_class': 'JE', 'package': 'com.churn', 'caused_by': uuid4().hex}),
                seen_at=datetime.now(timezone.utc),
            )
            other.commit()
        finally:
            other.close()
        return match(req)

    shadow_merge.run_shadow_merge(42, round_id, matcher=churn_matcher)

    assert 1 <= len(calls) <= 3, f'签名持续抖动必须有界重试，实际次数={len(calls)}'
    with factory() as check:
        row = facts.get_scan_round(check, round_id=round_id)
        # 未把陈旧匹配结果落库、未烧 merge_attempts 预算，留待后续 sweep 干净重试
        assert row.merge_status is None and row.merge_attempts == 0
        assert check.scalars(select(IssueOccurrence)).all() == []
