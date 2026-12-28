"""Offline preparation and explicit, run-scoped Docker operations for U5."""

import argparse
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

from .bundle import candidate
from .engine import operate
from .layout import HERE, STAGES, compose, digest, emit, inventory, require, verify_site, write


def docker(*args):
    # Ignore remote contexts, automatic .env discovery and caller's site credentials/proxies.
    with tempfile.TemporaryDirectory(prefix="stp-p1-docker-") as tmp:
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": tmp,
               "DOCKER_CONFIG": tmp, "COMPOSE_DISABLE_ENV_FILE": "1"}
        return subprocess.check_output(
            ["docker", "--host=unix:///var/run/docker.sock", *args], cwd="/", env=env, text=True).strip()


def dc(root, project, stage, *args):
    return docker("compose", "--env-file", "/dev/null", "-p", project,
                  "-f", str(root / f"{stage}.compose.json"), *args)


def read(path):
    return json.loads(path.read_text())


def check_root(root):
    require(root.is_absolute() and root.resolve() == root and re.fullmatch(r"[/a-zA-Z0-9_.-]+", str(root)),
            "use a new absolute directory without symlinks or interpolation")
    require(os.getuid() > 0 and os.getgid() > 0, "use an unprivileged owner")


def fingerprint(directory):
    paths = sorted(directory.rglob("*"))
    require(not any(path.is_symlink() for path in paths), "symlink in protected inputs")
    return hashlib.sha256(json.dumps([
        [str(p.relative_to(directory)), digest(p)] for p in paths if p.is_file()
    ]).encode()).hexdigest()


def render(root, spec, project, image, user):
    for stage in STAGES:
        manifest = inventory(spec, project, stage)
        cfg = compose(root, manifest, image, user)
        write(root / f"{stage}.json", manifest)
        write(root / f"{stage}.compose.json", cfg)
    return cfg


def load_selection(path: Path) -> dict[str, str]:
    raw = read(path)
    require(isinstance(raw, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in raw.items()),
            "invalid selection input")
    return raw


def prepare(root, source, selection=None):
    check_root(root)
    if selection is not None and not isinstance(selection, dict):
        raise ValueError("invalid selection input")
    spec = read(source)
    project = "stp-p1-" + secrets.token_hex(6)
    inventory(spec, project, "5x10")
    root.mkdir(mode=0o700)
    for sub in ("context", "private", "state", "evidence"):
        (root / sub).mkdir(mode=0o700)
    versions = candidate(root / "context", selection)
    write(root / "evidence/versions.json", versions)
    private = root / "private"
    for key in ("admin", "db", "agent", "cache", "jwt"):
        (private / key).write_text(secrets.token_hex(32))
    (private / "cache.conf").write_text("appendonly yes\nrequirepass " + (private / "cache").read_text()
                                        + "\nmaxmemory 256mb\nmaxmemory-policy noeviction\n")
    user = f"{os.getuid()}:{os.getgid()}"
    image = project + ":candidate"
    cfg = render(root, spec, project, image, user)
    for volume in cfg["volumes"].values():
        Path(volume["driver_opts"]["device"]).mkdir(mode=0o700)
    for stage in STAGES:
        dc(root, project, stage, "config", "--quiet")
    write(root / "run.json", dict(project=project, spec=spec, user=user, image=image, root=str(root),
                                  context=fingerprint(root / "context"), private=fingerprint(private)))
    return dict(project=project, candidate=versions["candidate"], stages=list(STAGES))


def load(root, stage, *, teardown=False):
    check_root(root)
    run = read(root / "run.json")
    require(run["root"] == str(root) and run["user"] == f"{os.getuid()}:{os.getgid()}" and
            root.stat().st_uid == os.getuid() and root.stat().st_mode & 0o077 == 0, "owner/root mismatch")
    manifest = inventory(run["spec"], run["project"], stage)
    require(run["image"] == run["project"] + ":candidate", "unexpected image")
    cfg = compose(root, manifest, run["image"], run["user"])
    if not teardown:
        require(run["private"] == fingerprint(root / "private"), "private inputs changed")
        require(manifest == read(root / f"{stage}.json"), "identity inventory changed")
        require(cfg == read(root / f"{stage}.compose.json"), "Compose definition changed")
        for volume in cfg["volumes"].values():
            path = Path(volume["driver_opts"]["device"])
            require(path.resolve() == path and path.is_dir(), "missing or redirected volume")
    return run, manifest, cfg


def build(root, run):
    require(run["context"] == fingerprint(root / "context"), "build context changed")
    lock = root / "evidence/images.json"
    require(not lock.exists(), "images already fixed")
    image = run["image"]
    docker("build", "--tag", image, str(root / "context"))
    cfg = compose(root, inventory(run["spec"], run["project"], "5x10"), image, run["user"])
    images = {s["image"] for s in cfg["services"].values()}
    for ref in sorted(images - {image}):
        docker("pull", ref)
    ids = {ref: docker("image", "inspect", "--format", "{{.Id}}", ref) for ref in sorted(images)}
    write(lock, ids)
    return ids


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("prepare", "validate", "build", "start", "check", "stop", "clean"):
        sub = commands.add_parser(action)
        sub.add_argument("root", type=Path)
        if action == "prepare":
            sub.add_argument("--inventory", type=Path, default=HERE / "inventory.json")
            sub.add_argument("--selection", type=Path,
                             help="JSON map of package name to version for this isolated candidate")
        if action in ("start", "check"):
            sub.add_argument("--stage", choices=STAGES, required=True)
        if action in ("validate", "start"):
            sub.add_argument("--rehearsal-ip", required=action == "start")
            sub.add_argument("--control-ip", required=action == "start")
        if action == "clean":
            sub.add_argument("--project", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    if args.action == "prepare":
        return prepare(args.root, args.inventory,
                       load_selection(args.selection) if args.selection else None)
    if args.action == "validate":
        for stage in STAGES:
            run, manifest, _ = load(args.root, stage)
            if args.rehearsal_ip or args.control_ip:
                verify_site(manifest, args.rehearsal_ip, args.control_ip)
            dc(args.root, run["project"], stage, "config", "--quiet")
        require(run["context"] == fingerprint(args.root / "context"), "build context changed")
        return dict(project=run["project"], validated=list(STAGES))
    run, manifest, cfg = load(args.root, getattr(args, "stage", "5x10"), teardown=args.action in ("stop", "clean"))
    if args.action == "build":
        return build(args.root, run)
    return operate(args, run, manifest, cfg, docker, dc)


if __name__ == "__main__":
    try:
        emit(main())
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        emit(dict(event="admission_stopped", permit=False, reason=str(exc)), sys.stderr)
        sys.exit(2)
