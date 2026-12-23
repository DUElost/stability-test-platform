"""Assemble the image context from Git objects, never from the site's checkout."""

import hashlib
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
TEMPLATE = "backend/schemas/pipeline_templates/powercycle_adb.json"


def git(*args):
    return subprocess.check_output(["git", *args], cwd=REPO)


def export(ctx, ref, *paths):
    archive = git("archive", ref, "--", *paths)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        for item in tar:
            name = Path(item.name)
            if item.isfile() and "tests" not in name.parts and not name.name.startswith("."):
                tar.extract(item, ctx, filter="data")


def candidate(ctx, selection=None):
    selection = {} if selection is None else dict(selection)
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
    # Reuse U2's exact template/probe selection and verifiable historical source trees.
    with tempfile.TemporaryDirectory() as scratch:
        proc = subprocess.run(
            [sys.executable, "-c",
             "import json, os, sys; from pathlib import Path; "
             "from tools.stp_selftest.compat import prepare; "
             "prepare(Path(sys.argv[1]), json.loads(os.environ.get('STP_SELFTEST_SELECTION') or '{}'))",
             scratch],
            cwd=ctx, text=True, capture_output=True, env={
                "PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1",
                "GIT_DIR": git("rev-parse", "--absolute-git-dir").decode().strip(),
                "GIT_WORK_TREE": str(ctx),
                "STP_SELFTEST_SELECTION": json.dumps(selection, sort_keys=True)})
        if proc.returncode:
            lines = [line.strip() for line in (proc.stderr or "").splitlines() if line.strip()]
            detail = lines[-1] if lines else "candidate assembly failed"
            raise ValueError(detail.removeprefix("ValueError: "))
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
    template_path = ctx / TEMPLATE
    template = json.loads(template_path.read_text())
    changed = False
    for stage in ("init", "teardown"):
        steps = template["lifecycle"][stage]
        for step in steps:
            name = step.get("action", "").removeprefix("script:")
            require(name in packages and step.get("action") == "script:" + str(step.get("step_id")),
                    "template drift")
            if step.get("version") != packages[name]["version"]:
                step["version"] = packages[name]["version"]
                changed = True
    for step in template["lifecycle"]["patrol"]["steps"]:
        name = step.get("action", "").removeprefix("script:")
        require(name in packages and step.get("action") == "script:" + str(step.get("step_id")),
                "template drift")
        if step.get("version") != packages[name]["version"]:
            step["version"] = packages[name]["version"]
            changed = True
    if changed:
        template_path.write_text(json.dumps(template, indent=2, ensure_ascii=False) + "\n")
    shutil.rmtree(ctx / "tools/dev")
    (ctx / "lab").mkdir()
    for module in ("layout.py", "host.py", "network.py", "server.py", "seed.py"):
        shutil.copyfile(HERE / module, ctx / "lab" / module)
    for name in ("Dockerfile", "agent-extra.txt"):
        shutil.copyfile(HERE / name, ctx / name)
    # Git archive may preserve restrictive umasks. Only image inputs (never secrets) are public.
    for path in ctx.rglob("*"):
        path.chmod(0o755 if path.is_dir() or path.stat().st_mode & 0o111 else 0o644)
    selected = {name: desc["version"] for name, desc in sorted(packages.items())}
    hashes = {n: digest(ctx / n) for n in (
        "Dockerfile", "agent-extra.txt", "backend/requirements.lock",
        "tool_manifest.json", "catalog.json", TEMPLATE)}
    descriptor = dict(base=head, identity=identity, simulator=simulator,
                      selection={str(k): str(v) for k, v in sorted(selection.items())},
                      selected=selected,
                      packages={name: dict(version=desc["version"], sha256=desc["sha256"])
                                for name, desc in sorted(packages.items())},
                      sha256=hashes)
    fingerprint = hashlib.sha256(json.dumps(descriptor, sort_keys=True,
                                            separators=(",", ":")).encode()).hexdigest()[:40]
    versions = dict(candidate=fingerprint, base=head, identity=identity, simulator=simulator,
                    adb="34.0.5-debian", postgres=POSTGRES, redis=REDIS,
                    selection=descriptor["selection"], selected=selected,
                    packages=packages, sha256=hashes)
    write(ctx / "versions.json", versions)
    (ctx / "versions.json").chmod(0o644)
    return versions
