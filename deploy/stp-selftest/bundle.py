"""Assemble the image context from Git objects, never from the site's checkout."""

import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from .layout import HERE, POSTGRES, REDIS, digest, require, write

REPO = HERE.parents[1]
U1 = "737da7f065f46b36ea6cff7a3059318d30b37759"
U2 = "d63f83368443ad9613c935c22576cefe69b0ab56"
IDENTITY = ["backend/agent/host_registry.py", "backend/agent/startup_identity.py"]


def git(*args):
    return subprocess.check_output(["git", *args], cwd=REPO)


def export(ctx, ref, *paths):
    archive = git("archive", ref, "--", *paths)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        for item in tar:
            name = Path(item.name)
            if item.isfile() and "tests" not in name.parts and not name.name.startswith("."):
                tar.extract(item, ctx, filter="data")


def candidate(ctx):
    head = git("rev-parse", "HEAD").decode().strip()
    export(ctx, head, "backend", "tool_manifest.json", "tools/dev/check_script_packages.py",
           "tools/dev/package_tool_asset.py")
    # Do not overwrite a future merged implementation or a concurrently changed identity contract.
    if b"STP_AGENT_REPORT_IP" not in (ctx / IDENTITY[0]).read_bytes():
        base = git("merge-base", U1, head).decode().strip()
        require(not git("diff", "--name-only", base, head, "--", *IDENTITY), "U1 base changed")
        export(ctx, U1, *IDENTITY)
        identity = U1
    else:
        identity = head
    simulator = head if git("ls-tree", head, "tools/stp_selftest/compat.py") else U2
    export(ctx, simulator, "tools/stp_selftest")
    # Reuse U2's exact template/probe selection, including the historical teardown_network tree.
    with tempfile.TemporaryDirectory() as scratch:
        subprocess.run([sys.executable, "-c",
                        "from tools.stp_selftest.compat import prepare; "
                        "from pathlib import Path; import sys; prepare(Path(sys.argv[1]))", scratch],
                       cwd=ctx, check=True, env={
                           "PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1",
                           "GIT_DIR": git("rev-parse", "--absolute-git-dir").decode().strip(),
                           "GIT_WORK_TREE": str(ctx)})
        packages = json.loads((Path(scratch) / "packages.json").read_text())
        manifest = json.loads((ctx / "tool_manifest.json").read_text())
        subset = {}
        for name, desc in packages.items():
            folder = ctx / "packages" / name
            folder.mkdir(parents=True)
            target = folder / (desc["version"] + ".tar.gz")
            shutil.copyfile(Path(scratch) / (name + ".tar.gz"), target)
            family = manifest["tools"][name]
            entries = [e for e in family["versions"] if e["version"] == desc["version"]]
            require(len(entries) == 1 and not entries[0]["retired"] and
                    entries[0]["package_sha256"] == digest(target) == desc["sha256"], "package mismatch")
            subset[name] = dict(family, versions=entries)
        write(ctx / "catalog.json", dict(manifest, tools=subset))
    shutil.rmtree(ctx / "tools/dev")
    (ctx / "lab").mkdir()
    for module in ("layout.py", "host.py", "network.py", "server.py", "seed.py"):
        shutil.copyfile(HERE / module, ctx / "lab" / module)
    for name in ("Dockerfile", "agent-extra.txt"):
        shutil.copyfile(HERE / name, ctx / name)
    # Git archive may preserve restrictive umasks. Only image inputs (never secrets) are public.
    for path in ctx.rglob("*"):
        path.chmod(0o755 if path.is_dir() or path.stat().st_mode & 0o111 else 0o644)
    versions = dict(candidate=head, identity=identity, simulator=simulator, adb="34.0.5-debian",
                    postgres=POSTGRES, redis=REDIS, packages=packages,
                    sha256={n: digest(ctx / n) for n in (
                        "Dockerfile", "agent-extra.txt", "backend/requirements.lock",
                        "tool_manifest.json", "catalog.json", "backend/schemas/pipeline_templates/powercycle_adb.json")})
    write(ctx / "versions.json", versions)
    (ctx / "versions.json").chmod(0o644)
    return versions
