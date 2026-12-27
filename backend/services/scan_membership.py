"""G4's sole reader for published tool membership and issue-match JSON.

No signature normalization, similarity comparison, or branch inference lives here.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

import xlrd

from backend.services.dedup.scan_result_gt_merge import resolve_unisoc_merge_tool

#: Detail 列 ``Device_id: <serial>`` 提取的单一共享契约常量（#4602-2）：
#: 不要求行首锚定（允许 ``Prefix; Device_id: SN``），并排除空白、`,`、`;`
#: 与换行，避免吞入末尾标点。
DETAIL_DEVICE_ID_RE = re.compile(r"Device_id\s*:\s*([^\s,;\r\n]+)")
_DETAIL_DEVICE_ID_RE = DETAIL_DEVICE_ID_RE


def _version_summary(meta: object) -> dict:
    """Keep only recognized version fields when a sidecar is unusable."""
    if not isinstance(meta, dict):
        return {}
    summary = {}
    for section, fields in (('tool', ('version',)), ('rule', ('id', 'version'))):
        values = meta.get(section)
        if isinstance(values, dict):
            version = {key: values[key] for key in fields if isinstance(values.get(key), str)}
            if version:
                summary[section] = version
    parsers = meta.get('parsers')
    if isinstance(parsers, dict):
        summary['parsers'] = {key: value for key, value in parsers.items()
                              if isinstance(value, str) or value is None}
    return summary


def read_report(ref: dict) -> dict:
    result = {'status': 'INVALID_MAPPING', 'reason': None, 'groups': [],
              'rows': [], 'meta': {}, 'events_unavailable': False, 'spill_unstaged': []}
    report = Path(ref['storage_uri'])
    membership_uri = ref.get('membership_uri')
    if not report.name.endswith('_org.xls'):
        return {**result, 'status': 'AGGREGATE'}
    try:
        book = xlrd.open_workbook(str(report), on_demand=True)
        try:
            sheet = book.sheet_by_name('aeeexp')
            columns = {str(v).strip().lower(): i for i, v in enumerate(sheet.row_values(0))}
            paths = [str(sheet.cell_value(i, columns['path'])) for i in range(1, sheet.nrows)]
            if 'deviceid' in columns:
                serials = [str(sheet.cell_value(i, columns['deviceid'])) for i in range(1, sheet.nrows)]
            elif 'devicecount' in columns:
                # UNISOC Scan-Result-GT *_org.xls 的第 14 列是 DeviceCount（整数 1），不是串号；
                # 串号从 Detail 的 Device_id 或 *_members.json 的 rows[i].device_id 提取。
                detail_col = columns.get('detail')
                serials = []
                for i in range(1, sheet.nrows):
                    detail = str(sheet.cell_value(i, detail_col)) if detail_col is not None else ''
                    m = _DETAIL_DEVICE_ID_RE.search(detail)
                    serials.append(m.group(1).strip() if m else '')
            else:
                raise KeyError('deviceid')
        finally:
            book.release_resources()
        mapping = json.loads(Path(ref['mapping_uri']).read_text(encoding='utf-8'))
        rows = mapping['rows']
        result.update(events_unavailable=mapping.get('events_unavailable', False),
                      spill_unstaged=mapping.get('spill_unstaged', []))
        if len(rows) != len(paths):
            return result
        if any(
            r.get('sheet') != 'aeeexp' or r.get('row') != i + 2 or r.get('path') != paths[i]
            for i, r in enumerate(rows)
        ):
            if membership_uri and Path(membership_uri).is_file():
                result['reason'] = 'mapping_mismatch'
            return result
        result['rows'] = [{**r, 'serial': serials[i]} for i, r in enumerate(rows)]
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, xlrd.XLRDError):
        return result
    result.update(status='DEGRADED', reason='sidecar_missing')
    if not membership_uri or not Path(membership_uri).is_file():
        return result
    result['reason'] = 'sidecar_unusable'
    try:
        data = json.loads(Path(membership_uri).read_text(encoding='utf-8'))
        result['meta'] = _version_summary(data.get('meta'))
        if data['schema'] != 'stp.scan_membership' or str(data['schema_version']).split('.')[0] != '1':
            return result
        if data['meta']['reports']['org_xls']['sha256'] != hashlib.sha256(report.read_bytes()).hexdigest():
            return result
        members = data['rows']
        if len(members) != len(rows):
            return result
        by_number = {m['org_row']: m for m in members}
        if set(by_number) != set(range(1, len(rows) + 1)):
            return result
        for i, row in enumerate(rows, 1):
            m = by_number[i]
            if row['row'] != m['org_row'] + 1 or row['path'] != m['path']:
                return result
            if m['branch'] not in {'filtered', 'singleton', 'similarity'}:
                return result
            if not result['rows'][i - 1].get('serial') and isinstance(m.get('device_id'), str):
                result['rows'][i - 1]['serial'] = m['device_id'].strip()
        covered = set()
        groups = []
        for g in data['groups']:
            nums = g['member_rows']
            rep = g['representative_row']
            if not nums or rep not in nums or covered.intersection(nums):
                return result
            for n in nums:
                if by_number[n]['group'] != g['group'] or by_number[n]['branch'] == 'filtered':
                    return result
            covered.update(nums)
            groups.append({**g, 'signature': g['representative_signature'],
                           'org_row': rep, 'path': by_number[rep]['path'],
                           'branch': by_number[rep]['branch'],
                           'host_id': ref['host_id'], 'filename': report.name,
                           'ref': f"{ref['storage_uri']}:{rep}"})
        if covered != {n for n, m in by_number.items() if m['branch'] != 'filtered'}:
            return result
        return {**result, 'status': 'OK', 'reason': None, 'groups': groups,
                'members': by_number, 'meta': data['meta']}
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError):
        return result


def build_request(existing: list[dict], groups: list[dict]) -> dict:
    issues = []
    for issue in sorted(existing, key=lambda x: x['id']):
        raw = json.loads(issue['signature_raw'])
        issues.append({
            'issue_id': str(issue['id']),
            **{k: raw[k] for k in ('exp_class', 'package', 'caused_by')},
            'exp_type': str(raw.get('exp_type') or ''),
        })
    return {'schema': 'stp.issue_match_request', 'schema_version': '1.0',
            'existing': issues, 'rows': [
                {'ref': g['ref'], 'path': g['path'],
                 **{k: g['signature'][k] for k in ('exp_class', 'package', 'caused_by')},
                 'exp_type': str(g['signature'].get('exp_type') or '')}
                for g in sorted(groups, key=lambda x: (x['host_id'], x['filename'], x['org_row']))]}


def match_issues(request: dict, *, platform: str = 'mtk') -> dict:
    norm_platform = str(platform or 'mtk').strip().lower()
    if norm_platform == 'unisoc':
        tool = resolve_unisoc_merge_tool()
        if not tool:
            raise RuntimeError('published UNISOC matching tool not configured')
        python = tool['python']
        script = tool['script']
        release = json.loads(Path(script).with_name('release.json').read_text(encoding='utf-8'))
        if (
            release.get('tool') != 'scan-result-gt'
            or not release.get('version')
            or not release.get('git_commit')
            or release.get('git_dirty') is not False
        ):
            raise ValueError('UNISOC matching tool has invalid release identity')
    else:
        python = os.environ.get('STP_BACKEND_DEDUP_SCAN_PYTHON', '').strip()
        script = os.environ.get('STP_BACKEND_DEDUP_SCAN_SCRIPT', '').strip()
        if not python or not script:
            raise RuntimeError('published matching tool not configured')
        release = json.loads(Path(script).with_name('release.json').read_text(encoding='utf-8'))
        if not release.get('version') or not release.get('git_commit'):
            raise ValueError('matching tool has no release identity')
    with tempfile.TemporaryDirectory(prefix='stp-issue-match-') as work:
        inp, out = Path(work) / 'request.json', Path(work) / 'result.json'
        inp.write_text(json.dumps(request), encoding='utf-8')
        subprocess.run([python, script, '-match_issues', str(inp), '-o', str(out)],
                       cwd=work, capture_output=True, check=True, timeout=1800)
        return json.loads(out.read_text(encoding='utf-8'))


def validate_match(result: dict, request: dict) -> dict:
    if result.get('schema') != 'stp.issue_match_result' or str(result.get('schema_version')).split('.')[0] != '1':
        raise ValueError('unsupported issue match result')
    rows = result['results']
    by_ref = {r['ref']: r for r in rows}
    if len(by_ref) != len(rows) or set(by_ref) != {r['ref'] for r in request['rows']}:
        raise ValueError('issue match refs differ')
    allowed = {i['issue_id'] for i in request['existing']}
    for r in rows:
        if r.get('branch') not in {'similarity', 'singleton'}:
            raise ValueError('invalid issue match branch')
        hit, new = r.get('matched_issue_id'), r.get('new_group')
        if (hit is not None) == (new is not None) or (hit is not None and hit not in allowed):
            raise ValueError('invalid issue match identity')
        if new is not None and (not isinstance(new, str) or not new):
            raise ValueError('invalid issue match group')
    return by_ref
