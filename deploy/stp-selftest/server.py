"""Image entry point. Credentials only come from this run's Compose secrets."""

import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

from .network import isolated_probes
from .layout import emit, require


def secret(key):
    return (Path("/run/secrets") / key).read_text().strip()


def main(action):
    if action == "probe":
        isolated_probes(json.loads(os.environ["P1_NETWORKS"]), sys.argv[2:])
        return
    if action == "health":
        with urllib.request.urlopen("http://127.0.0.1:8000/health", timeout=4) as response:
            require(response.status == 200, "backend not ready")
        return
    require(action in ("start", "inventory"), "unknown server operation")
    require(os.environ["STP_ENABLE_INPROCESS_SAQ"] == "1" and os.environ["STP_SKIP_INFRA_CHECK"] == "0"
            and os.getenv("TESTING") is None, "worker must be enabled")
    env = dict(os.environ, DATABASE_URL=f"postgresql+psycopg://stp:{secret('db')}@db:5432/stp_p1",
               REDIS_URL=f"redis://:{secret('cache')}@cache:6379/0", JWT_SECRET_KEY=secret("jwt"),
               AGENT_SECRET=secret("agent"))
    if action == "inventory":
        os.execve(sys.executable, [sys.executable, "-m", "lab.seed", action], env)
    for name in ("/shared/control", "/shared/logs"):
        require(os.path.ismount(name) and os.access(name, os.W_OK), "missing shared test mount")
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd="/opt/stp/backend",
                   check=True, env=env)
    bootstrap = dict(env, STP_INITIAL_ADMIN_USER="p1-runner", STP_INITIAL_ADMIN_PASSWORD=secret("admin"))
    for module in ("backend.scripts.bootstrap_admin", "lab.seed"):
        subprocess.run([sys.executable, "-m", module], env=bootstrap, check=True)
    emit({"event": "seed_verified"})
    os.execve(sys.executable, [sys.executable, "-m", "uvicorn", "backend.main:app",
                               "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"], env)


if __name__ == "__main__":
    main(sys.argv[1])
