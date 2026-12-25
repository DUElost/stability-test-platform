"""Image-only bootstrap. Never insert hosts, devices, plans, leases or jobs."""

import json
import os
import sys
from pathlib import Path

from sqlalchemy import func

from backend.core.database import SessionLocal
from backend.core.security import verify_password
from backend.models.host import Device, Host
from backend.models.project import Specialty, TestProject
from backend.models.project_model import ProjectModel
from backend.models.script import Script
from backend.models.user import User
from backend.services.script_catalog import sync_scripts_from_manifest

from .layout import digest, emit, require

ROOT = Path(__file__).resolve().parents[1]
PROJECT = "stp-p1"
MODEL_MAP = {"MODEL": ("STP_MTK", "STP_UNISOC"), "PRODUCT": ("stp_mt6789", "stp_ums9230")}


def prepare(db):
    runner = db.query(User).filter_by(username="p1-runner", role="admin", is_active="Y").one()
    require(verify_password(os.environ["STP_INITIAL_ADMIN_PASSWORD"], runner.hashed_password), "wrong runner")
    db.query(Specialty).filter_by(key="power-cycle").one()
    project = db.query(TestProject).filter_by(project_key=PROJECT).one_or_none()
    if project is None:
        project = TestProject(project_key=PROJECT, display_name="STP P1", source="USER")
        db.add(project)
        db.flush()
    require(project.status == "ACTIVE" and project.source == "USER", "inactive or foreign project")
    for kind, values in MODEL_MAP.items():
        for value in values:
            member = db.query(ProjectModel).filter_by(match_type=kind, is_active=True).filter(
                func.lower(ProjectModel.match_value) == value.lower()).one_or_none()
            if member is None:
                db.add(ProjectModel(project_id=project.id, match_type=kind, match_value=value))
            else:
                require(member.project_id == project.id, "device mapping already owned")
    db.flush()
    versions = json.loads((ROOT / "versions.json").read_text())
    for name, sha in versions["sha256"].items():
        require(digest(ROOT / name) == sha, f"input drift: {name}")
    for name, desc in versions["packages"].items():
        archive = ROOT / "packages" / name / (desc["version"] + ".tar.gz")
        require(digest(archive) == desc["sha256"], f"wrong archive: {name}")
    result = sync_scripts_from_manifest(db, ROOT / "catalog.json", ROOT / "packages")
    require(not result.package_missing and not result.package_conflicts, "catalog conflicts")
    for name, desc in versions["packages"].items():
        row = db.query(Script).filter_by(name=name, version=desc["version"], is_active=True).one()
        require(row.package_sha256 == desc["sha256"] and Path(row.nfs_path).name == desc["script"],
                f"script identity mismatch: {name}")


def observed(db):
    return dict(
        hosts=[dict(id=h.id, ip=h.ip, address=h.ip_address, status=h.status,
                    process=h.last_agent_instance_id, heartbeat=h.last_heartbeat)
               for h in db.query(Host)],
        devices=[dict(id=d.id, serial=d.serial, host=d.host_id, model=d.model, product=d.product,
                      state=d.adb_state, seen=d.last_seen) for d in db.query(Device)],
    )


if __name__ == "__main__":
    with SessionLocal() as session:
        url = session.get_bind().url
        require((url.host, url.database, url.username) == ("db", "stp_p1", "stp"), "refuse foreign database")
        if sys.argv[1:] == ["inventory"]:
            emit(observed(session))
        else:
            require(len(sys.argv) == 1, "unknown seed operation")
            prepare(session)
