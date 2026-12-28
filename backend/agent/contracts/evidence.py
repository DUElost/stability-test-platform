"""Evidence presence in one MTK or UNISOC event directory; never search siblings.

Names follow aee.processor / mobilelog / bugreport (MTK) and uniview_reconciler
(UNISOC) producers. UNISOC archive candidates are validated physically and by
non-shell payload presence (#4707); a directory or filename alone never certifies
archive completeness.
"""
from __future__ import annotations

import gzip
import json
import re
import tarfile
import zlib
from pathlib import Path
from typing import Any, Iterator

_SIDE_DIRS = {'mobilelog', 'correlated_mobilelogs', 'bugreport', 'correlated_bugreports'}
UNISOC_EVENT_META_FILENAME = '.stp_event_meta.json'
_UNISOC_EXPANDED_ARCHIVE_RE = re.compile(r'^\d+-')
_UNISOC_SHELL_FILENAMES = frozenset((
    'unievent_info',
    'unievent_info.json',
    '.stp_event_meta.json',
    'exp_main.txt',
    'exp_detail.txt',
    'NOT_DUMPED_FILES_RECORD',
))
_ARCHIVE_READ_CHUNK = 1024 * 1024


def _iter_nonempty_files(directory: Path) -> Iterator[Path]:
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


def _archive_result(
    *,
    ok: bool,
    kind: str,
    payload_files: int = 0,
    reason: str | None = None,
    committed: bool = False,
) -> dict[str, Any]:
    return {
        'ok': ok,
        'kind': kind,
        'payload_files': payload_files,
        'reason': reason,
        'committed': committed,
    }


def _validate_regular_tar_gz(path: Path) -> dict[str, Any]:
    payload_files = 0
    try:
        with tarfile.open(path, 'r:gz') as tf:
            for member in tf:
                if not member.isfile():
                    continue
                extracted = tf.extractfile(member)
                if extracted is None:
                    continue
                total = 0
                while True:
                    chunk = extracted.read(_ARCHIVE_READ_CHUNK)
                    if not chunk:
                        break
                    total += len(chunk)
                if total > 0 and Path(member.name).name not in _UNISOC_SHELL_FILENAMES:
                    payload_files += 1
            # Drain the compressed stream to EOF so gzip CRC32 / ISIZE are verified.
            fileobj = tf.fileobj
            if fileobj is not None:
                while fileobj.read(_ARCHIVE_READ_CHUNK):
                    pass
    except (tarfile.TarError, gzip.BadGzipFile, EOFError, zlib.error, OSError):
        return _archive_result(
            ok=False, kind='corrupt', payload_files=payload_files,
            reason='archive_corrupt',
        )
    if payload_files < 1:
        return _archive_result(
            ok=False, kind='meta_only', payload_files=0, reason='no_payload',
        )
    return _archive_result(
        ok=True, kind='tar_gz', payload_files=payload_files, committed=True,
    )


def _iter_expanded_payload_files(directory: Path) -> Iterator[Path]:
    stack = [directory]
    while stack:
        current = stack.pop()
        try:
            entries = list(current.iterdir())
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir():
                    stack.append(entry)
                    continue
                if not entry.is_file():
                    continue
                if entry.name in _UNISOC_SHELL_FILENAMES:
                    continue
                if entry.stat().st_size <= 0:
                    continue
                yield entry
            except OSError:
                continue


def _validate_expanded_dir(path: Path) -> dict[str, Any]:
    payload_files = sum(1 for _ in _iter_expanded_payload_files(path))
    if payload_files < 1:
        return _archive_result(
            ok=False, kind='meta_only', payload_files=0, reason='no_payload',
        )
    return _archive_result(
        ok=True,
        kind='expanded_dir',
        payload_files=payload_files,
        committed=path.name.endswith('.tar.gz'),
    )


def validate_uniview_archive(path: str | Path) -> dict[str, Any]:
    """Validate one UNISOC uniview archive candidate by physical type and payload.

    Dispatches on filesystem type (never on the ``.tar.gz`` suffix): a regular
    ``.tar.gz`` must fully decompress and contain at least one non-shell non-empty
    member; a directory (``001-...tar.gz/`` or working ``001-.../``) must contain
    at least one non-shell non-empty payload file. Symlinks are always rejected.
    """
    candidate = Path(path)
    try:
        if candidate.is_symlink():
            return _archive_result(ok=False, kind='symlink', reason='symlink')
        is_file = candidate.is_file()
        is_dir = candidate.is_dir()
    except OSError:
        return _archive_result(ok=False, kind='missing', reason='unreadable')
    if not is_file and not is_dir:
        return _archive_result(ok=False, kind='missing', reason='missing')
    if is_file:
        if not candidate.name.endswith('.tar.gz'):
            return _archive_result(ok=False, kind='unsupported', reason='not_tar_gz')
        return _validate_regular_tar_gz(candidate)
    return _validate_expanded_dir(candidate)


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


def _read_event_meta(root: Path) -> dict | None:
    meta_path = root / UNISOC_EVENT_META_FILENAME
    if not meta_path.is_file() or meta_path.is_symlink():
        return None
    try:
        loaded = json.loads(meta_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def unisoc_event_evidence(event_dir: str | Path) -> dict[str, bool]:
    """Evidence presence in one UNISOC immutable occurrence directory (ADR-0062 D8.2)."""
    result = dict.fromkeys(('unievent_info', 'primary_archive', 'ylog'), False)
    root = Path(event_dir)
    if root.is_symlink() or not root.is_dir():
        return result

    meta_data = _read_event_meta(root)
    try:
        top_entries = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        top_entries = []
    for entry in top_entries:
        try:
            if entry.is_symlink():
                continue
            name = entry.name
            if entry.is_file():
                if name in {'unievent_info', 'unievent_info.json'}:
                    if entry.stat().st_size > 0:
                        result['unievent_info'] = True
                elif name.endswith('.tar.gz'):
                    if validate_uniview_archive(entry).get('ok') is True:
                        result['primary_archive'] = True
                elif name.startswith('tombstone') or name == 'detail.txt':
                    if entry.stat().st_size > 0:
                        result['primary_archive'] = True
            elif entry.is_dir():
                if name == 'ylog_ap':
                    if any(
                        not p.name.endswith(('.tmp', '.part'))
                        for p in _iter_nonempty_files(entry)
                    ):
                        result['ylog'] = True
                elif name.endswith('.tar.gz') or _UNISOC_EXPANDED_ARCHIVE_RE.match(name):
                    if validate_uniview_archive(entry).get('ok') is True:
                        result['primary_archive'] = True
        except OSError:
            continue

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
