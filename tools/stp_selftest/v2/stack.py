"""Isolated full-stack V2 digital-twin runtime (PG16 + Redis + NATS + SeaweedFS + CP + v2_mux + Go agents)."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import bcrypt
import minio
import nats
import psycopg

from tools.stp_selftest import v2_mux

from .archive import ArchiveWriter
from .client import V2APIError, V2Client
from .config import (
    DOCKER_LABEL_KEY,
    DOCKER_LABEL_RUN_ID,
    DOCKER_LABEL_VALUE,
    LOOPBACK,
    MANAGED_BUCKETS,
    REPO_ROOT,
    TwinConfig,
    TwinSecrets,
    build_agent_env,
    build_control_plane_env,
    build_heartbeat_onboarding_payload,
    build_or_get_agent_binary,
    build_sanitized_base_env,
    build_seaweedfs_s3_config_doc,
    docker_cmd,
    host_loopback_ip,
    is_docker_available,
    is_go_available,
    list_run_containers,
    resolve_docker_image,
    validate_and_prepare_run_dir,
)
from .config import allocate_loopback_port as _allocate_loopback_port
from .config import close_handle_quietly as _close_handle_quietly
from .config import terminate_proc as _terminate_proc
from .metrics import TelemetrySampler

__all__ = [
    "AgentHostHandle",
    "LOOPBACK",
    "MANAGED_BUCKETS",
    "REPO_ROOT",
    "TwinStack",
    "build_agent_env",
    "build_control_plane_env",
    "build_or_get_agent_binary",
    "is_docker_available",
    "is_go_available",
    "list_run_containers",
    "resolve_docker_image",
]


@dataclass
class AgentHostHandle:
    """Runtime descriptor for one logical virtual host and its real Go stp-agent process."""

    host: str
    host_ip: str
    adb_port: int
    instance: str
    mux_host_dir: Path
    control_sock: Path
    devices: list[dict[str, str]]
    state_dir: Path
    binary_path: Path
    log_path: Path
    supervised: bool
    proc: subprocess.Popen[bytes] | None = None

    @property
    def serials(self) -> list[str]:
        return [d["serial"] for d in self.devices]

    @property
    def mux_info(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "port": self.adb_port,
            "instance": self.instance,
            "run_dir": str(self.mux_host_dir),
            "control_sock": str(self.control_sock),
            "devices": self.serials,
        }


async def _publish_nats_async(
    nats_url: str,
    subject: str,
    payload: bytes,
    *,
    use_jetstream: bool = False,
    msg_id: str | None = None,
) -> None:
    nc = await nats.connect(servers=[nats_url], connect_timeout=5.0)
    try:
        if use_jetstream:
            js = nc.jetstream()
            headers = {"Nats-Msg-Id": msg_id} if msg_id else None
            await js.publish(subject, payload, headers=headers)
        else:
            await nc.publish(subject, payload)
        await nc.flush(timeout=5.0)
    finally:
        await nc.drain()


class TwinStack:
    """One-command isolated full V2 digital-twin stack with safe teardown & chaos primitives."""

    def __init__(self, config: TwinConfig) -> None:
        self.config = config
        self.run_dir: Path | None = None
        self.private_dir: Path | None = None
        self.logs_dir: Path | None = None
        self.secrets: TwinSecrets = TwinSecrets.generate()
        self.archive: ArchiveWriter | None = None

        self._containers: dict[str, str] = {}
        self.resolved_images: dict[str, str] = {}
        self.pg_port: int = 0
        self.redis_port: int = 0
        self.nats_port: int = 0
        self.nats_monitor_port: int = 0
        self.s3_port: int = 0
        self.s3_master_port: int = 0
        self.cp_port: int = 0

        self.agent_binary: Path | None = None
        self.agent_git_head: str = ""
        self.project_id: int = 0
        self.project_key: str = config.project_key

        self._cp_proc: subprocess.Popen[bytes] | None = None
        self._cp_log_fh: Any = None
        self._cp_paused: bool = False
        self._mux_proc: subprocess.Popen[str] | None = None
        self._mux_dir: Path | None = None
        self._agent_log_handles: list[Any] = []
        self.hosts: list[AgentHostHandle] = []
        self.hosts_by_id: dict[str, AgentHostHandle] = {}

        self.client: V2Client | None = None
        self.sampler: TelemetrySampler | None = None
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._started: bool = False
        self._closed: bool = False

    def __enter__(self) -> "TwinStack":
        try:
            self.start()
        except Exception:
            if not self.config.keep_stack_on_error:
                self.close()
            raise
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if exc_type is None or not self.config.keep_stack_on_error:
            self.close()

    @property
    def pg_dsn_sync(self) -> str:
        return (
            f"postgresql://{self.secrets.pg_user}:{self.secrets.pg_password}"
            f"@{LOOPBACK}:{self.pg_port}/{self.secrets.pg_db}"
        )

    @property
    def nats_url(self) -> str:
        return f"nats://{LOOPBACK}:{self.nats_port}"

    @property
    def nats_monitor_url(self) -> str:
        return f"http://{LOOPBACK}:{self.nats_monitor_port}"

    @property
    def s3_endpoint(self) -> str:
        return f"{LOOPBACK}:{self.s3_port}"

    @property
    def control_plane_url(self) -> str:
        return f"http://{LOOPBACK}:{self.cp_port}"

    def _run_container(
        self,
        *,
        role: str,
        image: str,
        explicit: bool,
        port_bindings: list[tuple[int, int]],
        env_vars: dict[str, str] | None = None,
        volumes: list[str] | None = None,
        cmd_args: list[str] | None = None,
    ) -> str:
        resolved = resolve_docker_image(image, explicit=explicit)
        self.resolved_images[role] = resolved
        args: list[str] = [
            "run",
            "-d",
            "--label",
            f"{DOCKER_LABEL_KEY}={DOCKER_LABEL_VALUE}",
            "--label",
            f"{DOCKER_LABEL_RUN_ID}={self.config.run_id}",
        ]
        for host_port, container_port in port_bindings:
            args.extend(["-p", f"{LOOPBACK}:{host_port}:{container_port}"])
        for k, v in (env_vars or {}).items():
            args.extend(["-e", f"{k}={v}"])
        for vol in volumes or ():
            args.extend(["-v", vol])
        args.append(resolved)
        if cmd_args:
            args.extend(cmd_args)
        res = docker_cmd(args, timeout=180.0)
        if res.returncode != 0:
            raise RuntimeError(
                f"docker run for {role} ({resolved}) failed: {res.stderr.strip()[:400]}"
            )
        cid = res.stdout.strip().splitlines()[-1].strip()
        if not cid:
            raise RuntimeError(f"docker run for {role} returned empty container id")
        self._containers[role] = cid
        return cid

    def _discover_bound_port(self, cid: str, container_port: int) -> int:
        res = docker_cmd(["port", cid, f"{container_port}/tcp"], timeout=10.0)
        if res.returncode != 0 or not res.stdout.strip():
            raise RuntimeError(f"failed to resolve port {container_port} for container {cid[:12]}")
        line = res.stdout.strip().splitlines()[0].strip()
        host, _, port_str = line.rpartition(":")
        if host != LOOPBACK:
            raise RuntimeError(f"refusing non-loopback docker binding {line!r}")
        return int(port_str)

    def _start_postgres(self) -> None:
        cid = self._run_container(
            role="pg",
            image=self.config.pg_image,
            explicit=self.config.pg_image_explicit,
            port_bindings=[(0, 5432)],
            env_vars={
                "POSTGRES_USER": self.secrets.pg_user,
                "POSTGRES_PASSWORD": self.secrets.pg_password,
                "POSTGRES_DB": self.secrets.pg_db,
            },
            cmd_args=["postgres", "-c", "max_connections=200", "-c", "shared_buffers=128MB"],
        )
        self.pg_port = self._discover_bound_port(cid, 5432)
        deadline = time.monotonic() + 60.0
        last_err = ""
        while time.monotonic() < deadline:
            try:
                with psycopg.connect(self.pg_dsn_sync, connect_timeout=2) as conn:
                    with conn.cursor() as cur:
                        cur.execute("SELECT 1")
                        cur.fetchone()
                return
            except Exception as exc:
                last_err = str(exc)
                time.sleep(0.3)
        raise TimeoutError(f"isolated PostgreSQL not ready on 127.0.0.1:{self.pg_port}: {last_err}")

    def _run_migrations_and_bootstrap_pg(self) -> None:
        mig_env = build_sanitized_base_env(
            extra={
                "PYTHONPATH": str(REPO_ROOT),
                "DATABASE_URL": (
                    f"postgresql+psycopg://{self.secrets.pg_user}:{self.secrets.pg_password}"
                    f"@{LOOPBACK}:{self.pg_port}/{self.secrets.pg_db}"
                ),
            }
        )
        res = subprocess.run(
            [sys.executable, "-m", "alembic", "-c", "alembic.ini", "upgrade", "head"],
            cwd=str(REPO_ROOT / "backend"),
            env=mig_env,
            capture_output=True,
            text=True,
            timeout=120.0,
            check=False,
        )
        if res.returncode != 0:
            detail = (res.stderr.strip() or res.stdout.strip()).replace(
                self.secrets.pg_password, "***"
            )
            raise RuntimeError(f"alembic upgrade head failed (rc={res.returncode}): {detail[-800:]}")

        pw_hash = bcrypt.hashpw(
            self.secrets.admin_password.encode("utf-8")[:72], bcrypt.gensalt()
        ).decode("utf-8")
        now_utc = datetime.now(timezone.utc)
        with psycopg.connect(self.pg_dsn_sync, autocommit=False) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO users (username, hashed_password, role, is_active, token_version, created_at) "
                    "VALUES (%s, %s, 'admin', 'Y', 1, %s) ON CONFLICT (username) DO NOTHING",
                    (self.secrets.admin_username, pw_hash, now_utc.replace(tzinfo=None)),
                )
                cur.execute(
                    "INSERT INTO test_project (project_key, display_name, status, source, "
                    "log_profile_version, created_at, updated_at) "
                    "VALUES (%s, %s, 'ACTIVE', 'USER', 0, %s, %s) "
                    "ON CONFLICT (project_key) DO UPDATE SET display_name = EXCLUDED.display_name "
                    "RETURNING id",
                    (self.config.project_key, f"Twin {self.config.project_key}", now_utc, now_utc),
                )
                row = cur.fetchone()
                if row is None:
                    raise RuntimeError("failed to bootstrap synthetic test_project")
                self.project_id = int(row[0])
                cur.execute(
                    "INSERT INTO specialty (key, display_name, sort_order) "
                    "VALUES (%s, %s, 3) ON CONFLICT (key) DO NOTHING",
                    (self.config.specialty_key, self.config.specialty_key.upper()),
                )
            conn.commit()

    def _start_redis(self) -> None:
        cid = self._run_container(
            role="redis",
            image=self.config.redis_image,
            explicit=self.config.redis_image_explicit,
            port_bindings=[(0, 6379)],
            cmd_args=["redis-server", "--save", "", "--appendonly", "no"],
        )
        self.redis_port = self._discover_bound_port(cid, 6379)
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            try:
                with socket.create_connection((LOOPBACK, self.redis_port), timeout=1.0) as s:
                    s.sendall(b"*1\r\n$4\r\nPING\r\n")
                    if b"PONG" in s.recv(64):
                        return
            except OSError:
                time.sleep(0.2)
        raise TimeoutError(f"isolated Redis not ready on 127.0.0.1:{self.redis_port}")

    def _wait_nats_ready(self, *, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        url = f"http://{LOOPBACK}:{self.nats_monitor_port}/healthz"
        while time.monotonic() < deadline:
            try:
                with self._opener.open(url, timeout=1.5) as resp:
                    if resp.status == 200 and b"ok" in resp.read().lower():
                        return
            except (urllib.error.URLError, OSError):
                time.sleep(0.2)
        raise TimeoutError(f"isolated NATS not ready on {url}")

    def _start_nats(self) -> None:
        # Allocate explicit ephemeral loopback ports so stop_nats()/start_nats()
        # and restart_nats() preserve exact port bindings for Go agent reconnect!
        last_err: Exception | None = None
        for _ in range(3):
            client_port = _allocate_loopback_port()
            mon_port = _allocate_loopback_port()
            if client_port == mon_port:
                continue
            try:
                self._run_container(
                    role="nats",
                    image=self.config.nats_image,
                    explicit=self.config.nats_image_explicit,
                    port_bindings=[(client_port, 4222), (mon_port, 8222)],
                    cmd_args=["-js", "-sd", "/data/jetstream", "-m", "8222"],
                )
                self.nats_port = client_port
                self.nats_monitor_port = mon_port
                self._wait_nats_ready()
                return
            except Exception as exc:
                last_err = exc
                cid = self._containers.pop("nats", None)
                if cid:
                    docker_cmd(["rm", "-f", cid], timeout=15.0)
        raise RuntimeError(f"failed to start isolated NATS container: {last_err}")

    def _write_seaweedfs_s3_config(self) -> Path:
        assert self.private_dir is not None
        s3_cfg = self.private_dir / "seaweedfs-s3.json"
        doc = build_seaweedfs_s3_config_doc(self.secrets)
        # Keep private_dir 0700 (owner-only on host) while allowing the container's
        # su-exec seaweed user (uid 1000) to read the single bind-mounted file when
        # the host runner UID differs (e.g., GitHub Actions uid 1001).
        fd = os.open(s3_cfg, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(doc, indent=2) + "\n")
                fh.flush()
            s3_cfg.chmod(0o644)
        except Exception:
            s3_cfg.unlink(missing_ok=True)
            raise
        return s3_cfg

    def _make_minio_client(self) -> minio.Minio:
        return minio.Minio(
            self.s3_endpoint,
            access_key=self.secrets.s3_access_key,
            secret_key=self.secrets.s3_secret_key,
            secure=False,
            region="us-east-1",
        )

    def _start_seaweedfs(self) -> None:
        s3_cfg_path = self._write_seaweedfs_s3_config()
        cid = self._run_container(
            role="s3",
            image=self.config.s3_image,
            explicit=self.config.s3_image_explicit,
            port_bindings=[(0, 9000), (0, 9333)],
            env_vars={"GOMEMLIMIT": "1GiB"},
            volumes=[f"{s3_cfg_path}:/etc/seaweedfs/s3.json:ro"],
            cmd_args=[
                "mini",
                "-dir=/data",
                "-ip=127.0.0.1",
                "-ip.bind=0.0.0.0",
                "-master.port=9333",
                "-master.volumeSizeLimitMB=256",
                "-master.garbageThreshold=0.1",
                "-volume.port=9340",
                "-volume.max=0",
                "-filer.port=8888",
                "-s3.port=9000",
                "-s3.config=/etc/seaweedfs/s3.json",
                "-s3.port.iceberg=0",
                "-s3.port.lance=0",
                "-admin.port=12535",
                "-admin.allowInsecureBind=false",
            ],
        )
        self.s3_port = self._discover_bound_port(cid, 9000)
        self.s3_master_port = self._discover_bound_port(cid, 9333)
        deadline = time.monotonic() + 60.0
        last_err = ""
        s3_client = self._make_minio_client()
        while time.monotonic() < deadline:
            try:
                s3_client.list_buckets()
                for bucket in MANAGED_BUCKETS:
                    if not s3_client.bucket_exists(bucket):
                        s3_client.make_bucket(bucket)
                return
            except Exception as exc:
                last_err = str(exc)
                st_res = docker_cmd(["inspect", "--format", "{{.State.Running}}", cid], timeout=10.0)
                if st_res.returncode == 0 and st_res.stdout.strip().lower() != "true":
                    logs = docker_cmd(["logs", "--tail", "30", cid], timeout=10.0)
                    tail = (logs.stderr or logs.stdout).strip()[-800:]
                    for lit in self.secrets.forbidden_literals():
                        tail = tail.replace(lit, "***")
                    raise RuntimeError(f"isolated SeaweedFS container exited early: {tail}") from exc
                time.sleep(0.4)
        raise TimeoutError(f"isolated SeaweedFS S3 not ready on 127.0.0.1:{self.s3_port}: {last_err}")

    def _spawn_control_plane(self) -> None:
        assert self.run_dir is not None and self.logs_dir is not None
        cp_env = build_control_plane_env(
            run_id=self.config.run_id,
            run_dir=self.run_dir,
            cp_port=self.cp_port,
            pg_port=self.pg_port,
            redis_port=self.redis_port,
            nats_port=self.nats_port,
            s3_port=self.s3_port,
            secrets=self.secrets,
            overrides=self.config.control_plane_env_overrides,
        )
        self._cp_log_fh = (self.logs_dir / "control_plane.log").open("ab")
        self._cp_proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "backend.main:app",
                "--host",
                LOOPBACK,
                "--port",
                str(self.cp_port),
                "--log-level",
                "info",
            ],
            cwd=str(REPO_ROOT),
            env=cp_env,
            stdout=self._cp_log_fh,
            stderr=subprocess.STDOUT,
        )
        self._cp_paused = False

    def _wait_control_plane_ready(self, *, timeout: float = 60.0) -> None:
        assert self.client is not None
        deadline = time.monotonic() + timeout
        last_err = ""
        while time.monotonic() < deadline:
            if self._cp_proc is not None and self._cp_proc.poll() is not None:
                log_tail = self._read_log_tail("control_plane.log")
                raise RuntimeError(
                    f"control plane exited early rc={self._cp_proc.returncode}: {log_tail}"
                )
            try:
                data, _ms = self.client.get_health(timeout=3.0)
                if (
                    isinstance(data, dict)
                    and data.get("status") == "healthy"
                    and data.get("v2_nats_ready") is True
                    and data.get("v2_object_store_ready") is True
                    and data.get("v2_admission_enabled") is True
                    and data.get("v2_telemetry_kv_enabled") is True
                ):
                    return
                last_err = f"unhealthy payload: {data}"
            except Exception as exc:
                last_err = str(exc)
            time.sleep(0.3)
        raise TimeoutError(f"isolated V2 control plane not ready: {last_err}")

    def _start_control_plane(self) -> None:
        self.cp_port = _allocate_loopback_port()
        self.client = V2Client(
            self.control_plane_url, timeout=20.0, on_token=self._register_runtime_secret
        )
        self._spawn_control_plane()
        self._wait_control_plane_ready()
        self.client.login(self.secrets.admin_username, self.secrets.admin_password)

    def _register_runtime_secret(self, token: str) -> None:
        if self.archive is not None:
            self.archive.register_secret(token)

    def _read_log_tail(self, filename: str, max_chars: int = 1200) -> str:
        if self.logs_dir is None:
            return ""
        path = self.logs_dir / filename
        if not path.is_file():
            return ""
        try:
            return path.read_text(encoding="utf-8", errors="replace")[-max_chars:]
        except OSError:
            return ""

    def _start_mux_and_agents(self) -> None:
        assert self.run_dir is not None and self.logs_dir is not None and self.client is not None
        self.agent_binary, self.agent_git_head = build_or_get_agent_binary(self.run_dir)

        manifest = self.config.build_mux_manifest()
        manifest_path = self.run_dir / "mux_manifest.json"
        manifest_path.write_text(
            json.dumps(manifest, separators=(",", ":")) + "\n", encoding="utf-8"
        )
        self._mux_dir = self.run_dir / "mux"
        self._mux_proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "tools.stp_selftest.v2_mux",
                "serve",
                "--manifest",
                str(manifest_path),
                "--run-dir",
                str(self._mux_dir),
            ],
            cwd=str(REPO_ROOT),
            env=build_sanitized_base_env(extra={"PYTHONPATH": str(REPO_ROOT)}),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert self._mux_proc.stdout is not None
        line = self._mux_proc.stdout.readline()
        if not line:
            err = self._mux_proc.stderr.read() if self._mux_proc.stderr else ""
            raise RuntimeError(f"v2_mux serve exited without ready event: {err[:500]}")
        started = json.loads(line)
        if started.get("event") != "mux_started":
            raise RuntimeError(f"unexpected v2_mux startup banner: {started!r}")

        devices_by_host = {h["host"]: list(h["devices"]) for h in manifest["hosts"]}
        supervised_set = set(self.config.supervise_hosts)

        for idx, entry in enumerate(started["hosts"]):
            host_id = str(entry["host"])
            host_ip = host_loopback_ip(idx)
            adb_port = int(entry["port"])
            state_dir = self.run_dir / "agents" / host_id / "state"
            state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            is_sup = host_id in supervised_set
            if is_sup:
                bin_dir = self.run_dir / "agents" / host_id / "bin"
                bin_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                host_bin = bin_dir / "stp-agent"
                shutil.copy2(self.agent_binary, host_bin)
                host_bin.chmod(0o755)
                cmd = [str(host_bin), "--supervise", "--binary-path", str(host_bin)]
            else:
                host_bin = self.agent_binary
                cmd = [str(host_bin)]

            log_path = self.logs_dir / f"agent-{host_id}.log"
            log_fh = log_path.open("ab")
            self._agent_log_handles.append(log_fh)
            agent_env = build_agent_env(
                host_id=host_id,
                adb_port=adb_port,
                nats_port=self.nats_port,
                cp_port=self.cp_port,
                state_dir=state_dir,
                binary_path=host_bin,
                secrets=self.secrets,
                overrides=self.config.agent_env_overrides,
            )
            proc = subprocess.Popen(
                cmd, cwd=str(state_dir), env=agent_env, stdout=log_fh, stderr=subprocess.STDOUT
            )
            handle = AgentHostHandle(
                host=host_id,
                host_ip=host_ip,
                adb_port=adb_port,
                instance=str(entry["instance"]),
                mux_host_dir=Path(entry["run_dir"]),
                control_sock=Path(entry["control_sock"]),
                devices=devices_by_host[host_id],
                state_dir=state_dir,
                binary_path=host_bin,
                log_path=log_path,
                supervised=is_sup,
                proc=proc,
            )
            self.hosts.append(handle)
            self.hosts_by_id[host_id] = handle

        self._wait_fleet_online_and_onboard()

    def _wait_fleet_online_and_onboard(self) -> None:
        assert self.client is not None
        deadline = time.monotonic() + max(30.0, self.config.startup_timeout_seconds)
        expected_by_host = {h.host: set(h.serials) for h in self.hosts}
        observed_presence: dict[str, dict[str, Any]] = {}

        # 1) Wait until every Go stp-agent publishes real ADB-probed devices and
        #    capabilities into NATS KV (observed via GET /api/v2/telemetry/hosts/{id}/presence).
        while time.monotonic() < deadline and len(observed_presence) < len(self.hosts):
            for h in self.hosts:
                if h.host in observed_presence:
                    continue
                if h.proc is not None and h.proc.poll() is not None:
                    tail = self._read_log_tail(f"agent-{h.host}.log")
                    raise RuntimeError(
                        f"stp-agent for {h.host} exited rc={h.proc.returncode}: {tail}"
                    )
                try:
                    pres = self.client.get_host_presence_v2(
                        h.host, agent_secret=self.secrets.agent_secret
                    )
                except V2APIError:
                    continue
                if not pres.get("present") or not pres.get("capabilities"):
                    continue
                seen_serials = {
                    str(d.get("serial") or "")
                    for d in (pres.get("devices") or [])
                    if str(d.get("adb_state") or "") == "device"
                }
                if expected_by_host[h.host].issubset(seen_serials):
                    observed_presence[h.host] = pres
            if len(observed_presence) < len(self.hosts):
                time.sleep(0.3)

        if len(observed_presence) < len(self.hosts):
            missing = sorted(set(expected_by_host) - set(observed_presence))
            raise TimeoutError(
                f"timed out waiting for NATS KV presence from Go agents: missing={missing[:10]}"
            )

        # 2) Onboard observed NATS KV snapshots once into PG via POST /api/v2/telemetry/heartbeat.
        for h in self.hosts:
            payload = build_heartbeat_onboarding_payload(h.host, h.host_ip, observed_presence[h.host])
            self.client.post_telemetry_heartbeat_v2(payload, agent_secret=self.secrets.agent_secret)

        # 3) Verify all H*D devices present as ONLINE & available in GET /api/v2/triggers/devices.
        all_serials = [s for h in self.hosts for s in h.serials]
        while time.monotonic() < deadline:
            devices = self.client.get_all_trigger_devices(serials=all_serials)
            ready = {
                str(d["serial"])
                for d in devices
                if d.get("status") == "ONLINE"
                and d.get("device_online") is True
                and d.get("host_online") is True
                and d.get("host_v2_capable") is True
                and d.get("available") is True
            }
            if len(ready) == len(all_serials):
                mux_st = self.virtual_adb_status()
                if int(mux_st.get("total_gaps") or 0) != 0:
                    raise RuntimeError(
                        f"virtual-adb reported coverage gaps at admission: {mux_st['total_gaps']}"
                    )
                return
            time.sleep(0.3)
        raise TimeoutError(
            f"timed out waiting for all {len(all_serials)} devices ONLINE in /api/v2/triggers/devices"
        )

    def start(self) -> "TwinStack":
        if self._started:
            return self
        if not is_docker_available():
            raise RuntimeError("Docker daemon is unavailable")
        self.run_dir = validate_and_prepare_run_dir(self.config.run_dir)
        self.private_dir = self.run_dir / "private"
        self.logs_dir = self.run_dir / "logs"
        self.logs_dir.mkdir(mode=0o700, exist_ok=True)
        self.secrets.write_private_file(self.private_dir)
        self.archive = ArchiveWriter(
            self.config.effective_out_dir,
            run_dir=self.run_dir,
            forbidden_literals=self.secrets.forbidden_literals(),
        )

        self._start_postgres()
        self._run_migrations_and_bootstrap_pg()
        self._start_redis()
        self._start_nats()
        self._start_seaweedfs()
        self._start_control_plane()
        self._start_mux_and_agents()

        self.sampler = TelemetrySampler(
            health_probe=self._probe_health,
            cp_pid_fn=self.control_plane_pid,
            agent_pids_fn=self.agent_pids,
            pg_stat_fn=self.read_pg_stat_database,
            nats_monitor_url=self.nats_monitor_url,
            interval_seconds=self.config.metrics_interval_seconds,
        )
        self.sampler.start()
        self._started = True
        return self

    def _probe_health(self) -> tuple[bool, float | None]:
        if self.client is None:
            return False, None
        try:
            data, elapsed_ms = self.client.get_health(timeout=2.0)
            return bool(isinstance(data, dict) and data.get("status") == "healthy"), elapsed_ms
        except Exception:
            return False, None

    # ── Lifecycle & Chaos Primitives (used by Unit 2 & Unit 3 C1-C5) ─────────

    def control_plane_pid(self) -> int | None:
        if self._cp_proc is None or self._cp_proc.poll() is not None:
            return None
        return int(self._cp_proc.pid)

    def agent_pids(self) -> list[int]:
        return [int(h.proc.pid) for h in self.hosts if h.proc is not None and h.proc.poll() is None]

    def pause_control_plane(self) -> None:
        """Freeze the control-plane uvicorn process with SIGSTOP (C4 chaos primitive)."""
        if self._cp_proc is None or self._cp_proc.poll() is not None:
            raise RuntimeError("control plane is not running")
        os.kill(self._cp_proc.pid, signal.SIGSTOP)
        self._cp_paused = True

    def resume_control_plane(self) -> None:
        """Resume a SIGSTOP-paused control-plane process with SIGCONT (always safe)."""
        if self._cp_proc is not None and self._cp_proc.poll() is None:
            try:
                os.kill(self._cp_proc.pid, signal.SIGCONT)
            except ProcessLookupError:
                pass
        self._cp_paused = False

    def restart_control_plane(self, *, timeout: float = 60.0) -> None:
        """Gracefully restart the control plane on the exact same port & isolated infra."""
        self.resume_control_plane()
        _terminate_proc(self._cp_proc, grace_seconds=15.0)
        self._cp_proc = None
        _close_handle_quietly(self._cp_log_fh)
        self._cp_log_fh = None
        self._spawn_control_plane()
        self._wait_control_plane_ready(timeout=timeout)
        assert self.client is not None
        self.client.login(self.secrets.admin_username, self.secrets.admin_password)

    def stop_nats(self, *, timeout: int = 10) -> None:
        cid = self._containers.get("nats")
        if not cid:
            raise RuntimeError("isolated NATS container is not running")
        res = docker_cmd(["stop", "-t", str(int(timeout)), cid], timeout=timeout + 15.0)
        if res.returncode != 0:
            raise RuntimeError(f"docker stop nats failed: {res.stderr.strip()}")

    def start_nats(self, *, ready_timeout: float = 30.0) -> None:
        cid = self._containers.get("nats")
        if not cid:
            raise RuntimeError("isolated NATS container was not created")
        res = docker_cmd(["start", cid], timeout=30.0)
        if res.returncode != 0:
            raise RuntimeError(f"docker start nats failed: {res.stderr.strip()}")
        self._wait_nats_ready(timeout=ready_timeout)

    def restart_nats(self, *, timeout: int = 10, ready_timeout: float = 30.0) -> None:
        cid = self._containers.get("nats")
        if not cid:
            raise RuntimeError("isolated NATS container is not running")
        res = docker_cmd(["restart", "-t", str(int(timeout)), cid], timeout=timeout + 25.0)
        if res.returncode != 0:
            raise RuntimeError(f"docker restart nats failed: {res.stderr.strip()}")
        self._wait_nats_ready(timeout=ready_timeout)

    # ── Virtual ADB, Isolated PG, S3 & NATS Helpers ──────────────────────────

    def control_virtual_adb(
        self,
        host_id: str,
        action: str,
        serial: str | None = None,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        handle = self.hosts_by_id[host_id]
        return asyncio.run(
            v2_mux.control_host(handle.mux_info, action, serial, params, timeout=timeout)
        )

    def virtual_adb_status(self, *, timeout: float = 10.0) -> dict[str, Any]:
        assert self._mux_dir is not None
        return asyncio.run(
            v2_mux.status(self._mux_dir, [h.mux_info for h in self.hosts], timeout=timeout)
        )

    def count_orphan_processes(self, *, process_name: str | None = None) -> int:
        st = self.virtual_adb_status()
        return sum(
            1
            for host_item in (st.get("hosts") or [])
            for dev in (host_item.get("devices") or [])
            for proc in (dev.get("processes") or [])
            if process_name is None or proc.get("name") == process_name
        )

    def query_pg_rows(self, sql: str, params: tuple[Any, ...] | None = None) -> list[tuple[Any, ...]]:
        with psycopg.connect(self.pg_dsn_sync, connect_timeout=5) as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return list(cur.fetchall())

    def query_pg_scalar(self, sql: str, params: tuple[Any, ...] | None = None) -> Any:
        rows = self.query_pg_rows(sql, params)
        return rows[0][0] if rows else None

    def read_pg_stat_database(self) -> dict[str, int]:
        keys = ("xact_commit", "xact_rollback", "tup_inserted", "tup_updated", "tup_deleted", "deadlocks")
        with psycopg.connect(self.pg_dsn_sync, connect_timeout=3) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_stat_clear_snapshot()")
                cur.execute(
                    "SELECT xact_commit, xact_rollback, tup_inserted, tup_updated, tup_deleted, deadlocks "
                    "FROM pg_stat_database WHERE datname = current_database()"
                )
                row = cur.fetchone()
        if row is None:
            return {k: 0 for k in keys}
        return {k: int(row[i] or 0) for i, k in enumerate(keys)}

    def s3_put_bytes(
        self,
        bucket: str,
        object_key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> dict[str, Any]:
        client = self._make_minio_client()
        if not client.bucket_exists(bucket):
            client.make_bucket(bucket)
        client.put_object(
            bucket, object_key, io.BytesIO(data), length=len(data), content_type=content_type
        )
        return {
            "bucket": bucket,
            "object_key": object_key,
            "size_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }

    def s3_presign_get(self, bucket: str, object_key: str, *, ttl_seconds: int = 600) -> str:
        return self._make_minio_client().presigned_get_object(
            bucket, object_key, expires=timedelta(seconds=max(60, min(3600, int(ttl_seconds))))
        )

    def s3_stat_object(self, bucket: str, object_key: str) -> dict[str, Any] | None:
        try:
            st = self._make_minio_client().stat_object(bucket, object_key)
        except Exception:
            return None
        return {
            "bucket": bucket,
            "object_key": object_key,
            "size_bytes": int(st.size or 0),
            "etag": str(st.etag or "").strip('"'),
        }

    def publish_nats_message(
        self,
        subject: str,
        payload: bytes,
        *,
        use_jetstream: bool = False,
        msg_id: str | None = None,
    ) -> None:
        asyncio.run(
            _publish_nats_async(
                self.nats_url, subject, payload, use_jetstream=use_jetstream, msg_id=msg_id
            )
        )

    # ── Guaranteed Safe Cleanup ──────────────────────────────────────────────

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True

        if self.sampler is not None:
            try:
                self.sampler.stop()
            except Exception:
                pass

        # Always SIGCONT paused control plane before shutdown so no stopped process lingers!
        try:
            self.resume_control_plane()
        except Exception:
            pass

        for h in self.hosts:
            _terminate_proc(h.proc, grace_seconds=8.0)
        for fh in self._agent_log_handles:
            _close_handle_quietly(fh)
        self._agent_log_handles.clear()

        _terminate_proc(self._mux_proc, grace_seconds=5.0)
        self._mux_proc = None

        _terminate_proc(self._cp_proc, grace_seconds=10.0)
        self._cp_proc = None
        _close_handle_quietly(self._cp_log_fh)
        self._cp_log_fh = None

        # Remove ONLY this run's exact Docker containers (never prune or touch foreign containers).
        to_remove = list(dict.fromkeys([*self._containers.values(), *list_run_containers(self.config.run_id)]))
        for cid in to_remove:
            if cid:
                docker_cmd(["rm", "-f", cid], timeout=20.0)
        self._containers.clear()
