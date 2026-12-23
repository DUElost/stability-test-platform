"""Run a disposable, loopback-only integration test. Never launch the Compose stack."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from .lab import fingerprint, load
from .layout import HERE, STAGES, emit, require


def run(root):
    repo = HERE.parents[1]
    for stage in STAGES:
        run_config, _, _ = load(root, stage)
    require(run_config["context"] == fingerprint(root / "context"), "build context changed")
    with tempfile.TemporaryDirectory(prefix="stp-p1-", dir=Path.home()) as scratch:
        tmp = Path(scratch)
        (tmp / "state").mkdir()
        (tmp / "hosts").write_text("127.0.0.1 localhost server db cache\n")
        (tmp / "passwd").write_text(f"p1:x:{os.getuid()}:{os.getgid()}:p1:/tmp:/bin/sh\n")
        (tmp / "group").write_text(f"p1:x:{os.getgid()}:\n")
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", tmp / "agent"], check=True)
        lib = Path(f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages")
        (tmp / "agent" / lib / "runtime.pth").write_text(f"/extras\n/project/.venv/{lib}\n")
        subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", "--disable-pip-version-check",
                        "--require-hashes", "-q", "--target", tmp / "extras",
                        "-r", root / "context/agent-extra.txt"], check=True, timeout=120)
        cmd = ["bwrap", "--unshare-net", "--unshare-pid", "--die-with-parent", "--ro-bind", "/usr", "/usr",
               "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
               "--ro-bind", "/etc/ld.so.cache", "/etc/ld.so.cache", "--dev", "/dev", "--proc", "/proc",
               "--tmpfs", "/tmp", "--tmpfs", "/shared/control", "--tmpfs", "/shared/logs", "--tmpfs", "/evidence",
               "--bind", tmp / "state", "/state", "--ro-bind", root / "context", "/opt/stp",
               "--ro-bind", tmp / "agent", "/opt/agent",
               "--ro-bind", root / "private", "/run/secrets", "--ro-bind", tmp / "extras", "/extras",
               "--ro-bind", (repo / ".venv").resolve(), "/project/.venv",
               "--ro-bind", repo / "scripts/project_python.sh", "/project/scripts/project_python.sh",
               "--ro-bind", HERE, "/project/deploy/stp-selftest"]
        for name in ("hosts", "group", "passwd"):
            cmd += ["--ro-bind", tmp / name, "/etc/" + name]
        for stage in STAGES:
            cmd += ["--ro-bind", root / f"{stage}.json", f"/input/{stage}.json"]
        cmd += ["--chdir", "/project", "--", "env", "-i", "LANG=C.UTF-8", "HOME=/tmp", "PATH=/usr/bin:/bin",
                "PYTHONDONTWRITEBYTECODE=1", "PYTHONPATH=/opt/stp:/project", "./scripts/project_python.sh",
                "-m", "deploy.stp-selftest.exercise", os.readlink("/proc/self/ns/net"),
                os.readlink("/proc/self/ns/pid")]
        result = subprocess.run(cmd, check=True, timeout=240, stdout=subprocess.PIPE, text=True)
        summary = json.loads(result.stdout.splitlines()[-1])
        require(summary.get("passed") is True, "incomplete compatibility test")
        (root / "evidence/proof.jsonl").write_text(result.stdout)
        emit(summary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    run(parser.parse_args().root)
