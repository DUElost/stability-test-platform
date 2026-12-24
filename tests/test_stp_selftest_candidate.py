"""B3 candidate selection and assembly contracts. Offline; history tests skip on shallow clones."""

import importlib
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from tools.dev import check_script_packages as packages
from tools.stp_selftest import compat

bundle = importlib.import_module("deploy.stp-selftest.bundle")
lab = importlib.import_module("deploy.stp-selftest.lab")
layout = importlib.import_module("deploy.stp-selftest.layout")

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = "backend/schemas/pipeline_templates/powercycle_adb.json"
SELECTION = ROOT / "deploy/stp-selftest/selections/p07-abort.json"


def git(*args):
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True)


def full_history():
    refs = [*compat.TREES.values()]
    identity = git("show", "HEAD:backend/agent/host_registry.py")
    if identity.returncode == 0 and b"STP_AGENT_REPORT_IP" not in identity.stdout:
        refs.append(bundle.U1)
    return git("rev-parse", "HEAD").returncode == 0 and all(
        git("cat-file", "-e", ref).returncode == 0 for ref in refs)


def compose_ready():
    if not shutil.which("docker"):
        return False
    return subprocess.run(["docker", "compose", "version"], capture_output=True).returncode == 0


def package_hash(tree):
    packer = packages._load_packer()
    with tempfile.TemporaryDirectory() as tmp:
        return packages.build_family(tree, packer, Path(tmp) / "x.tar.gz")["package_sha256"]


def fake_repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    scripts = root / "backend/agent/scripts"
    for name in ("step_a", "step_b", "step_c"):
        tree = scripts / name
        tree.mkdir(parents=True)
        (tree / f"{name}.py").write_text(f"print('{name} v1')\n")
        (tree / "_lib.py").write_text("VALUE = 1\n")
    entries = {}
    for name in ("step_a", "step_b", "step_c"):
        entries[name] = package_hash(scripts / name)
    manifest = {"tools": {name: {"kind": "script", "versions": [dict(
        version="1.0.0", package_sha256=entries[name], script=f"{name}.py",
        retired=False, artifact="")]} for name in entries}}
    (root / "tool_manifest.json").write_text(json.dumps(manifest))
    template = {"lifecycle": {
        "init": [dict(step_id="step_a", action="script:step_a", version="1.0.0")],
        "patrol": {"steps": [dict(step_id="step_b", action="script:step_b", version="1.0.0")]},
        "teardown": [dict(step_id="step_c", action="script:step_c", version="1.0.0")],
    }}
    path = root / TEMPLATE
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(template))
    monkeypatch.setattr(compat, "ROOT", root)
    monkeypatch.setattr(compat, "TEMPLATE", path)
    monkeypatch.setattr(compat, "ONBOARDED", {})
    return root, scripts, manifest, template, path


def output(tmp_path):
    path = tmp_path / "out"
    path.mkdir(exist_ok=True)
    return path


def test_prepare_uses_template_versions_by_default(tmp_path, monkeypatch):
    _, _, _, _, _ = fake_repo(tmp_path, monkeypatch)
    identities = compat.prepare(output(tmp_path))
    assert {name: row["version"] for name, row in identities.items()} == {
        "step_a": "1.0.0", "step_b": "1.0.0", "step_c": "1.0.0"}
    steps = json.loads((output(tmp_path) / "steps.json").read_text())
    assert {step["step_id"]: step["version"] for step in steps} == {
        "step_a": "1.0.0", "step_b": "1.0.0", "step_c": "1.0.0"}


def test_explicit_selection_replaces_one_package_and_keeps_others(tmp_path, monkeypatch):
    root, scripts, manifest, _, _ = fake_repo(tmp_path, monkeypatch)
    alt = tmp_path / "alt/step_b"
    alt.mkdir(parents=True)
    (alt / "step_b.py").write_text("print('step_b v2')\n")
    (alt / "_lib.py").write_text("VALUE = 2\n")
    digest = package_hash(alt)
    manifest["tools"]["step_b"]["versions"].append(dict(
        version="1.0.1", package_sha256=digest, script="step_b.py", retired=False, artifact=""))
    (root / "tool_manifest.json").write_text(json.dumps(manifest))
    monkeypatch.setitem(compat.TREES, ("step_b", "1.0.1"), "fake-tree")
    monkeypatch.setattr(compat.packages, "rebuild_package_from_git_tree",
                        lambda tree, packer, out, repo_root=None: packages.build_family(alt, packer, out))
    identities = compat.prepare(output(tmp_path), {"step_b": "1.0.1"})
    assert {name: row["version"] for name, row in identities.items()} == {
        "step_a": "1.0.0", "step_b": "1.0.1", "step_c": "1.0.0"}
    assert identities["step_b"]["sha256"] == digest
    steps = json.loads((output(tmp_path) / "steps.json").read_text())
    assert [step["version"] for step in steps] == ["1.0.0", "1.0.1", "1.0.0"]


@pytest.mark.parametrize("case,message", [
    ("unknown_name", "package not selected by template"),
    ("unregistered", "unregistered package step_b@9.9.9"),
    ("whitespace", "invalid selection step_b"),
    ("non_dict", "invalid selection"),
    ("retired", "retired package step_b@1.0.1"),
    ("template_action", "template drift"),
    ("template_version", "unregistered package step_b@9.9.9"),
    ("mismatch", "unverified package step_b@1.0.0"),
    ("no_source", "missing package source step_b@1.0.0"),
    ("unverifiable_old", "unverified package step_b@1.0.1"),
])
def test_selection_rejections_are_explicit(tmp_path, monkeypatch, case, message):
    root, scripts, manifest, template, path = fake_repo(tmp_path, monkeypatch)
    selection = {"step_b": "1.0.1"}
    if case == "unknown_name":
        selection = {"other": "1.0.0"}
    elif case == "unregistered":
        selection = {"step_b": "9.9.9"}
    elif case == "whitespace":
        selection = {"step_b": " 1.0.1"}
    elif case == "non_dict":
        selection = ["step_b", "1.0.1"]
    elif case == "retired":
        manifest["tools"]["step_b"]["versions"].append(dict(
            version="1.0.1", package_sha256="0" * 64, script="step_b.py", retired=True, artifact=""))
        (root / "tool_manifest.json").write_text(json.dumps(manifest))
    elif case == "template_action":
        template["lifecycle"]["patrol"]["steps"][0]["action"] = "tool:step_b"
        path.write_text(json.dumps(template))
    elif case == "template_version":
        template["lifecycle"]["patrol"]["steps"][0]["version"] = "9.9.9"
        path.write_text(json.dumps(template))
    elif case == "mismatch":
        manifest["tools"]["step_b"]["versions"][0]["package_sha256"] = "0" * 64
        (root / "tool_manifest.json").write_text(json.dumps(manifest))
        selection = None
    elif case == "no_source":
        (scripts / "step_b/step_b.py").unlink()
        selection = None
    elif case == "unverifiable_old":
        manifest["tools"]["step_b"]["versions"].append(dict(
            version="1.0.1", package_sha256="0" * 64, script="step_b.py", retired=False, artifact=""))
        (root / "tool_manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match=message):
        compat.prepare(output(tmp_path), selection)


def candidate(tmp_path, name, selection):
    ctx = tmp_path / name
    ctx.mkdir(mode=0o700)
    return ctx, bundle.candidate(ctx, selection)


def template_versions(path):
    doc = json.loads(path.read_text())
    steps = doc["lifecycle"]["init"] + doc["lifecycle"]["patrol"]["steps"] + doc["lifecycle"]["teardown"]
    return doc, {step["step_id"]: step["version"] for step in steps}


@pytest.mark.skipif(not full_history(), reason="requires full Git history and prerequisite objects")
def test_real_candidate_default_and_explicit_selection(tmp_path, monkeypatch):
    repo_template = (ROOT / TEMPLATE).read_bytes()
    selection = json.loads(SELECTION.read_bytes())
    ctx, default = candidate(tmp_path, "default", {})
    assert default["selection"] == {}
    assert re.fullmatch(r"[0-9a-f]{40}", default["candidate"])
    assert default["base"] == git("rev-parse", "HEAD").stdout.decode().strip()
    assert default["selected"]["powercycle_adb_patrol"] == "1.0.1"
    assert default["selected"]["powercycle_adb_finish"] == "1.0.0"
    assert len(default["packages"]) == len(default["selected"]) == 10
    assert (ctx / TEMPLATE).read_bytes() == repo_template
    assert default["sha256"][TEMPLATE] == layout.digest(ctx / TEMPLATE)
    for name, desc in default["packages"].items():
        archive = ctx / "packages" / name / (desc["version"] + ".tar.gz")
        assert layout.digest(archive) == desc["sha256"]
        assert len(desc["sha256"]) == 64
    catalog = json.loads((ctx / "catalog.json").read_text())["tools"]
    assert set(catalog) == set(default["selected"])
    assert all(len(row["versions"]) == 1 for row in catalog.values())

    ctx_new, selected = candidate(tmp_path, "selected", selection)
    assert selected["selection"] == selection
    assert selected["selected"]["powercycle_adb_patrol"] == "1.0.2"
    assert selected["selected"]["powercycle_adb_finish"] == "1.0.1"
    assert selected["candidate"] != default["candidate"]
    assert selected["packages"]["powercycle_adb_patrol"]["sha256"].startswith("c8efc280e8b7")
    assert selected["packages"]["powercycle_adb_finish"]["sha256"].startswith("6544d4e6ecdb")
    _, versions = template_versions(ctx_new / TEMPLATE)
    assert versions["powercycle_adb_patrol"] == "1.0.2"
    assert versions["powercycle_adb_finish"] == "1.0.1"
    assert selected["sha256"][TEMPLATE] == layout.digest(ctx_new / TEMPLATE)
    assert selected["sha256"][TEMPLATE] != default["sha256"][TEMPLATE]
    assert (ROOT / TEMPLATE).read_bytes() == repo_template

    ctx_again, again = candidate(tmp_path, "again", selection)
    assert again == selected
    assert (ctx_again / TEMPLATE).read_bytes() == (ctx_new / TEMPLATE).read_bytes()


@pytest.mark.skipif(not full_history(), reason="requires full Git history and prerequisite objects")
def test_real_candidate_allows_single_override_and_rejects_bad_input(tmp_path):
    ctx, mixed = candidate(tmp_path, "mixed", {"powercycle_adb_patrol": "1.0.2"})
    assert mixed["selected"]["powercycle_adb_patrol"] == "1.0.2"
    assert mixed["selected"]["powercycle_adb_finish"] == "1.0.0"
    _, versions = template_versions(ctx / TEMPLATE)
    assert versions["powercycle_adb_patrol"] == "1.0.2" and versions["powercycle_adb_finish"] == "1.0.0"
    for index, (bad, message) in enumerate([
        ({"powercycle_adb_patrol": "9.9.9"}, "unregistered package powercycle_adb_patrol@9.9.9"),
        ({"unknown": "1.0.0"}, "package not selected by template unknown"),
        ({"powercycle_adb_patrol": "1.0.0"}, "unverified package powercycle_adb_patrol@1.0.0"),
        ({"teardown_network": "1.0.2"}, "package not selected by template teardown_network"),
    ]):
        folder = tmp_path / f"bad-{index}"
        folder.mkdir(mode=0o700)
        with pytest.raises(ValueError, match=message):
            bundle.candidate(folder, bad)


def test_selection_file_shape(tmp_path):
    path = tmp_path / "selection.json"
    path.write_text(json.dumps({"powercycle_adb_patrol": "1.0.2", "powercycle_adb_finish": "1.0.1"}))
    assert lab.load_selection(path) == {
        "powercycle_adb_patrol": "1.0.2", "powercycle_adb_finish": "1.0.1"}
    for raw in ([], {"a": 1}, {"a": None}, "x"):
        path.write_text(json.dumps(raw))
        with pytest.raises(ValueError, match="invalid selection input"):
            lab.load_selection(path)


@pytest.mark.skipif(not (full_history() and compose_ready()),
                    reason="requires full Git history and Docker Compose V2 (no daemon needed)")
def test_standard_prepare_repeats_selected_candidate(tmp_path):
    selection = lab.load_selection(SELECTION)
    runs = [tmp_path / "run1", tmp_path / "run2"]
    results = [lab.prepare(run, layout.HERE / "inventory.json", selection) for run in runs]
    versions = [json.loads((run / "evidence/versions.json").read_bytes()) for run in runs]
    assert versions[0] == versions[1]
    assert results[0]["candidate"] == results[1]["candidate"] == versions[0]["candidate"]
    assert versions[0]["selection"] == selection
    assert versions[0]["selected"]["powercycle_adb_patrol"] == "1.0.2"
    for run in runs:
        for stage in layout.STAGES:
            lab.load(run, stage)


def test_onboarded_return_package_is_not_selectable(tmp_path, monkeypatch):
    root, scripts, manifest, _, _ = fake_repo(tmp_path, monkeypatch)
    tree = scripts / "return_a"
    tree.mkdir(parents=True)
    (tree / "return_a.py").write_text("print('return v1')\n")
    digest = package_hash(tree)
    manifest["tools"]["return_a"] = {"kind": "script", "versions": [
        dict(version="1.0.0", package_sha256=digest, script="return_a.py", retired=False, artifact=""),
        dict(version="1.0.1", package_sha256="0" * 64, script="return_a.py", retired=False, artifact=""),
    ]}
    (root / "tool_manifest.json").write_text(json.dumps(manifest))
    monkeypatch.setattr(compat, "ONBOARDED", {
        "return": {"init_check_enabled": True, "disarm_script": "return_a", "disarm_min_version": "1.0.0"}})
    identities = compat.prepare(output(tmp_path), {"step_b": "1.0.0"})
    assert identities["return_a"]["version"] == "1.0.0"
    with pytest.raises(ValueError, match="package not selected by template return_a"):
        compat.prepare(output(tmp_path), {"return_a": "1.0.1"})
