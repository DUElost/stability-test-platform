"""Evidence presence in one MTK or UNISOC event directory; never search siblings.

Names follow aee.processor / mobilelog / bugreport (MTK) and uniview_reconciler
(UNISOC) producers. Presence does not certify archive integrity.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

_SIDE_DIRS = {'mobilelog', 'correlated_mobilelogs', 'bugreport', 'correlated_bugreports'}
UNISOC_EVENT_META_FILENAME = '.stp_event_meta.json'
_UNISOC_EXPANDED_ARCHIVE_RE = re.compile(r'^\d+-')


def _iter_nonempty_files(directory: Path):
    try:
        for p in directory.iterdir():
            if p.is_symlink():
                continue
            if p.is_dir():
                yield from _iter_nonempty_files(p)
            elif p.is_file() and p.stat().st_size > 0:
                yield p
    except OSError:
        return


def event_evidence(event_dir: str | Path) -> dict[str, bool]:
    result = dict.fromkeys(('dblog', 'mobilelog', 'bugreport'), False)
    root = Path(event_dir)
    if root.is_symlink() or not root.is_dir():
        return result
    for p in _iter_nonempty_files(root):
        parts = p.relative_to(root).parts
        if parts[0] in {'mobilelog', 'correlated_mobilelogs'}:
            if not p.name.endswith(('.tmp', '.part')):
                result['mobilelog'] = True
        elif parts[0] in {'bugreport', 'correlated_bugreports'}:
            if p.name.endswith('_bugreport.zip'):
                result['bugreport'] = True
        elif not set(parts[:-1]).intersection(_SIDE_DIRS) and p.suffix == '.dbg':
            result['dblog'] = True
    return result


def unisoc_event_evidence(event_dir: str | Path) -> dict[str, bool]:
    """Evidence presence in one UNISOC immutable occurrence directory (ADR-0062 D8.2)."""
    result = dict.fromkeys(('unievent_info', 'primary_archive', 'ylog'), False)
    root = Path(event_dir)
    if root.is_symlink() or not root.is_dir():
        return result

    meta_data: dict | None = None
    meta_path = root / UNISOC_EVENT_META_FILENAME
    if meta_path.is_file() and not meta_path.is_symlink():
        try:
            loaded = json.loads(meta_path.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                meta_data = loaded
        except (OSError, ValueError):
            meta_data = None

    for p in _iter_nonempty_files(root):
        parts = p.relative_to(root).parts
        if len(parts) == 1 and parts[0] in {'unievent_info', 'unievent_info.json'}:
            result['unievent_info'] = True
        elif parts[0] == 'ylog_ap':
            if not p.name.endswith(('.tmp', '.part')):
                result['ylog'] = True
        elif len(parts) == 1 and (
            parts[0].endswith('.tar.gz')
            or parts[0].startswith('tombstone')
            or parts[0] == 'detail.txt'
        ):
            result['primary_archive'] = True
        elif len(parts) >= 2 and _UNISOC_EXPANDED_ARCHIVE_RE.match(parts[0]):
            result['primary_archive'] = True

    if isinstance(meta_data, dict):
        if meta_data.get('ylog_captured') is True:
            result['ylog'] = True
        # Tar-less uniview events (e.g. Reboot without sysdump tar) are complete
        # when unievent_info is present and the payload was not skipped as oversized.
        if (
            not result['primary_archive']
            and meta_data.get('tar_expected') is False
            and meta_data.get('payload_oversized_skipped') is not True
        ):
            result['primary_archive'] = True
    return result


def platform_event_evidence(event_dir: str | Path, *, platform: str) -> dict[str, bool]:
    """Dispatch event evidence check by platform ('mtk' / 'unisoc')."""
    if (platform or '').strip().lower() == 'unisoc':
        return unisoc_event_evidence(event_dir)
    return event_evidence(event_dir)


def evidence_complete(evidence: dict, *, platform: str | None = None) -> bool:
    if not isinstance(evidence, dict):
        return False
    norm_platform = (platform or '').strip().lower()
    if norm_platform == 'unisoc' or (
        not norm_platform and 'unievent_info' in evidence and 'dblog' not in evidence
    ):
        return (
            evidence.get('unievent_info') is True
            and evidence.get('primary_archive') is True
        )
    return all(evidence.get(key) is True for key in ('dblog', 'mobilelog', 'bugreport'))
