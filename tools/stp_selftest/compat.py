"""Build verified inputs, then exercise both ADB clients in a disposable Linux sandbox."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

from backend.agent.contracts.device_return import ONBOARDED
from tools.dev import check_script_packages as packages

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "backend/schemas/pipeline_templates/powercycle_adb.json"
# The init probe requests the frozen minimum, not today's teardown_network head.
NETWORK_100 = "e4945887e75870e5df0dbdd890b6f87701eb0a78"


def prepare(path: Path) -> dict:
    manifest = json.loads((ROOT / "tool_manifest.json").read_text())["tools"]
    lifecycle = json.loads(TEMPLATE.read_text())["lifecycle"]
    steps = lifecycle["init"] + lifecycle["patrol"]["steps"] + lifecycle["teardown"]
    selected = {s["action"].removeprefix("script:"): s["version"] for s in steps}
    for spec in ONBOARDED.values():
        if spec.get("init_check_enabled", True):
            selected[spec["disarm_script"]] = spec["disarm_min_version"]

    packer = packages._load_packer()
    identities = {}
    for name, version in selected.items():
        entry = next(e for e in manifest[name]["versions"] if e["version"] == version)
        archive = path / f"{name}.tar.gz"
        if (name, version) == ("teardown_network", "1.0.0"):
            packages.rebuild_package_from_git_tree(NETWORK_100, packer, archive, repo_root=ROOT)
        else:
            packages.build_family(ROOT / "backend/agent/scripts" / name, packer, archive)
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        if entry["retired"] or digest != entry["package_sha256"]:
            raise ValueError(f"unverified package {name}@{version}")
        with tarfile.open(archive) as tar:
            tar.extractall(path / name, filter="data")
        identities[name] = dict(version=version, sha256=digest, script=entry["script"])
    (path / "steps.json").write_text(json.dumps(steps))
    (path / "packages.json").write_text(json.dumps(identities, indent=2))
    return identities


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="new directory for evidence")
    args = parser.parse_args()
    output = args.output.absolute()
    output.mkdir(mode=0o700)
    adb = Path(shutil.which("adb") or "/usr/bin/adb").resolve(strict=True)
    version = subprocess.check_output([adb, "version"], text=True)
    if "Version 34.0.5-debian" not in version.splitlines():
        raise SystemExit(f"pin adb 34.0.5-debian before running this test, found {version!r}")
    with tempfile.TemporaryDirectory(prefix="stp-u2-") as tmp:
        inputs = Path(tmp)
        metadata = dict(packages=prepare(inputs), adb=version.splitlines()[:2],
                        adb_sha256=hashlib.sha256(adb.read_bytes()).hexdigest(),
                        go=subprocess.check_output(["go", "version"], text=True).strip(),
                        revision=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT,
                                                         text=True).strip())
        (output / "versions.json").write_text(json.dumps(metadata, indent=2))
        subprocess.run(["go", "test", "-c", "-o", inputs / "interop", "./internal/adb"],
                       cwd=ROOT / "agent-go", check=True, timeout=180)
        # No host /dev/bus/usb, proc, home, /run, network, keys, or service environment.
        # The real Agent's startup reconciliation may kill other fork-servers it sees.
        cmd = ["bwrap", "--unshare-net", "--unshare-pid", "--die-with-parent",
               "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
               "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
               "--ro-bind", "/etc/ld.so.cache", "/etc/ld.so.cache",
               "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
               "--ro-bind", str(adb), "/client/adb", "--ro-bind", tmp, "/input",
               "--bind", str(output), "/evidence"]
        for item in (".venv", "scripts/project_python.sh", "backend/agent", "tools/stp_selftest"):
            cmd += ["--ro-bind", str((ROOT / item).resolve()), "/project/" + item]
        cmd += ["--chdir", "/project", "--", "env", "-i", "PATH=/client:/usr/bin:/bin",
                "HOME=/tmp", "LANG=C.UTF-8", "PYTHONPATH=.:backend", "PYTHONDONTWRITEBYTECODE=1",
                "ADB_SERVER_SOCKET=tcp:127.0.0.1:5037", "STP_USB_NET_ENABLED=0",
                "./scripts/project_python.sh", "-m", "tools.stp_selftest.exercise",
                os.readlink("/proc/self/ns/pid"), os.readlink("/proc/self/ns/net")]
        subprocess.run(cmd, check=True, timeout=180)


if __name__ == "__main__":
    main()
