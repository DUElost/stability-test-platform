"""Cold-cache publication must protect the path *after* ensure_package returns (#4579)."""

import errno
import fcntl
import hashlib
import multiprocessing
import os
import tarfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from backend.agent import script_packages, tool_cache
from backend.agent.tests.test_tool_cache import _make_tar

FILES = {"run.py": b"print('ok')", "lib/data": b"complete"}
MARKER = ".stp-verified"


def _package(root, version="v1", name="demo", files=FILES):
    source = root / "packages"
    sha = _make_tar(source / name / f"{version}.tar.gz", files)
    return name, version, sha, source, root / "cache"


def _open(args):
    name, version, sha, _, cache = args
    path = tool_cache.ensure_package(*args)
    assert path == cache / name / version
    with (path / "run.py").open("rb") as script:
        assert script.read() == FILES["run.py"]
        assert (path / MARKER).read_text().strip() == sha
        assert (path / "lib/data").read_bytes() == FILES["lib/data"]
        return os.fstat(script.fileno()).st_ino


def test_ten_misses_publish_one_readable_tree(tmp_path, monkeypatch):
    args = _package(tmp_path)
    family = args[-1] / "demo"
    family.mkdir(parents=True)
    gate = threading.Barrier(10, timeout=10)
    mkdir = Path.mkdir

    def after_miss(path, *a, **kw):
        if path == family:
            gate.wait()
        return mkdir(path, *a, **kw)

    monkeypatch.setattr(Path, "mkdir", after_miss)
    with patch.object(os, "replace", wraps=os.replace) as publish, ThreadPoolExecutor(10) as pool:
        inodes = list(pool.map(_open, [args] * 10))
    assert publish.call_count == 1
    assert inodes == [(family / "v1/run.py").stat().st_ino] * 10


def _first_publisher(args, ready, proceed, crash):
    replace = os.replace

    def pause(source, target):
        assert (Path(source) / MARKER).read_text().strip() == args[2]
        ready.set()
        assert proceed.wait(15)
        if crash:
            os._exit(17)  # no Python finally, including lock/temporary directory cleanup
        replace(source, target)

    with patch.object(os, "replace", pause):
        _open(args)


@pytest.mark.parametrize("crash", [False, True])
def test_second_process_waits_then_rechecks_or_recovers(tmp_path, crash):
    args = _package(tmp_path)
    ctx = multiprocessing.get_context("spawn")
    ready, proceed = ctx.Event(), ctx.Event()
    first = ctx.Process(target=_first_publisher, args=(args, ready, proceed, crash))
    first.start()
    flock = fcntl.flock
    contention = []

    def observe_lock(fd, operation):
        if operation == fcntl.LOCK_EX:
            with pytest.raises(BlockingIOError):
                flock(fd, operation | fcntl.LOCK_NB)
            contention.append(True)
            proceed.set()
        return flock(fd, operation)

    try:
        assert ready.wait(15)
        assert not (args[-1] / "demo/v1").exists()
        with patch.object(fcntl, "flock", observe_lock), patch.object(os, "replace", wraps=os.replace) as publish:
            inode = _open(args)
    finally:
        proceed.set()
        first.join(15)
        if first.is_alive():
            first.kill()
            first.join()
    assert first.exitcode == (17 if crash else 0)
    assert contention == [True]
    assert publish.call_count == int(crash)
    assert _open(args) == inode


@pytest.mark.parametrize("other", ["version", "name", "root"])
def test_independent_targets_can_extract_together(tmp_path, monkeypatch, other):
    one = _package(tmp_path)
    two = _package(tmp_path / "other" if other == "root" else tmp_path,
                   version="v2" if other == "version" else "v1", name="alt" if other == "name" else "demo")
    gate = threading.Barrier(2, timeout=8)
    extract = tarfile.TarFile.extractall

    def parallel(*a, **kw):
        gate.wait()
        return extract(*a, **kw)

    monkeypatch.setattr(tarfile.TarFile, "extractall", parallel)
    with ThreadPoolExecutor(2) as pool:
        assert len(set(pool.map(_open, [one, two]))) == 2


def test_wrong_digest_and_conflicting_source_cannot_replace_winner(tmp_path):
    args = _package(tmp_path)
    name, version, _, source, cache = args
    before = _open(args)
    _, _, other_sha, other, _ = _package(tmp_path / "other", files={"run.py": b"different"})
    assert tool_cache.ensure_package(name, version, other_sha, source, cache) is None
    # Even a second archive valid for a conflicting digest cannot evict the first reader.
    assert tool_cache.ensure_package(name, version, other_sha, other, cache) is None
    assert _open(args) == before


def test_conflicting_publishers_contend_for_the_same_directory(tmp_path):
    one = _package(tmp_path)
    two = _package(tmp_path / "second", files={"run.py": b"second"})
    gate = threading.Barrier(2, timeout=10)

    def compete(args):
        gate.wait()
        return tool_cache.ensure_package(*args[:-1], one[-1])

    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(compete, (one, two))
    assert (first is None) != (second is None)
    winner, other = (one, two) if first else (two, one)
    dest = first or second
    assert (dest / MARKER).read_text().strip() == winner[2]
    assert (dest / "run.py").read_bytes() == (FILES["run.py"] if first else b"second")
    assert tool_cache.ensure_package(*other[:-1], one[-1]) is None


@pytest.mark.parametrize("old", [None, b"stale", b"\xff"])
def test_repair_only_after_validation_and_retry_interrupted_publish(tmp_path, old, monkeypatch):
    args = _package(tmp_path)
    dest = args[-1] / "demo/v1"
    dest.mkdir(parents=True)
    (dest / "old").touch()
    if old is not None:
        (dest / MARKER).write_bytes(old)
    assert tool_cache.ensure_package("demo", "v1", "0" * 64, *args[-2:]) is None
    assert (dest / "old").exists()
    replace = os.replace

    def interrupt(source, target):
        if Path(target) == dest:
            raise OSError(errno.EINTR, "interrupted")
        replace(source, target)

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "replace", interrupt)
        assert tool_cache.ensure_package(*args) is None
        assert not (dest / MARKER).exists()
        assert not list(dest.parent.glob(".v1.tmp-*"))
    _open(args)
    assert not (dest / "old").exists()


def test_corrupt_archive_fails_strict_and_allows_retry(tmp_path):
    args = _package(tmp_path)
    name, version, sha, source, cache = args
    archive = source / name / f"{version}.tar.gz"
    original = archive.read_bytes()
    broken = original[:32]
    archive.write_bytes(broken)
    env = {"STP_PACKAGES_ROOT": str(source), "STP_TOOLS_CACHE_ROOT": str(cache)}
    entry = SimpleNamespace(name=name, version=version, nfs_path="run.py",
                            package_sha256=hashlib.sha256(broken).hexdigest())
    with pytest.raises(script_packages.PackageUnavailable, match="package_unavailable"):
        script_packages.resolve_script_path(entry, env)
    assert not (cache / name / version).exists()
    archive.write_bytes(original)
    entry.package_sha256 = sha
    result = script_packages.resolve_script_path(entry, env)
    assert Path(result.path).read_bytes() == FILES["run.py"]
    _open(args)


def test_marker_io_failure_does_not_remove_published_tree(tmp_path, monkeypatch):
    args = _package(tmp_path)
    before = _open(args)
    marker = args[-1] / "demo/v1" / MARKER
    original = Path.open

    def unavailable(path, *a, **kw):
        if path == marker:
            raise PermissionError(errno.EACCES, "marker unreadable")
        return original(path, *a, **kw)

    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "open", unavailable)
        assert tool_cache.ensure_package(*args) is None
    assert _open(args) == before


def test_archive_cannot_supply_the_verification_marker(tmp_path):
    args = _package(tmp_path)
    name, version, _, source, cache = args
    outside = tmp_path / "outside"
    outside.write_bytes(b"unchanged")
    bad = _make_tar(source / name / f"{version}.tar.gz", FILES, symlinks={MARKER: str(outside)})
    assert tool_cache.ensure_package(name, version, bad, source, cache) is None
    assert outside.read_bytes() == b"unchanged"
    assert not (cache / name / version).exists()
    _open(_package(tmp_path))


def test_unpack_uses_the_archive_that_was_hashed(tmp_path, monkeypatch):
    args = _package(tmp_path)
    source = args[-2] / "demo/v1.tar.gz"
    different = tmp_path / "other.tar.gz"
    _make_tar(different, {"run.py": b"unverified"})
    digest = tool_cache._sha256_of

    def swap_after_hash(archive):
        result = digest(archive)
        different.replace(source)
        return result

    monkeypatch.setattr(tool_cache, "_sha256_of", swap_after_hash)
    _open(args)
