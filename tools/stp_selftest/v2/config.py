"""Isolation configuration, presets, secret generation, and env sanitization for V2 digital twin."""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

REPO_ROOT = Path(__file__).resolve().parents[3]
LOOPBACK = "127.0.0.1"
MANAGED_BUCKETS: tuple[str, ...] = (
    "stp-firmware",
    "stp-tools",
    "stp-evidence",
    "stp-custom-artifacts",
)

PRESETS: dict[str, tuple[int, int]] = {
    "smoke": (5, 10),
    "mid": (20, 25),
    "scale50": (50, 20),
    "scale100": (100, 25),
}

GATE_TIERS: tuple[str, ...] = ("smoke", "release-gate")

DEFAULT_PG_IMAGE = "postgres:16-alpine"
DEFAULT_NATS_IMAGE = "nats:2.15.3-alpine"
DEFAULT_S3_IMAGE = "chrislusf/seaweedfs:latest"
DEFAULT_REDIS_IMAGE = "redis:7-alpine"

# Local-cache compatible fallbacks used only when the default tag is absent
# locally and the caller did not pass an explicit --*-image override.
IMAGE_LOCAL_FALLBACKS: dict[str, tuple[str, ...]] = {
    DEFAULT_PG_IMAGE: ("postgres:16",),
    DEFAULT_NATS_IMAGE: ("nats:2.10-alpine",),
    DEFAULT_S3_IMAGE: ("chrislusf/seaweedfs:4.57",),
    DEFAULT_REDIS_IMAGE: ("redis:7",),
}

DOCKER_LABEL_KEY = "stp.selftest.v2"
DOCKER_LABEL_VALUE = "1"
DOCKER_LABEL_RUN_ID = "stp.selftest.run_id"

MAX_TWIN_HOSTS = 150
MAX_TWIN_DEVICES_PER_HOST = 100

SAFE_PASSTHROUGH_ENV_KEYS: frozenset[str] = frozenset(
    {
        "PATH",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TERM",
        "TZ",
        "TMPDIR",
        "USER",
        "LOGNAME",
        "SHELL",
        "HOME",
        "GOPATH",
        "GOMODCACHE",
        "GOCACHE",
        "GOROOT",
        "VIRTUAL_ENV",
    }
)

# Host environment keys that must NEVER pass through to any isolated subprocess.
STRIPPED_ENV_KEYS: frozenset[str] = frozenset(
    {
        "DATABASE_URL",
        "TEST_DATABASE_URL",
        "REDIS_URL",
        "JWT_SECRET_KEY",
        "AGENT_SECRET",
        "SSH_CREDENTIALS_FERNET_KEY",
        "ADB_SERVER_SOCKET",
        "ANDROID_ADB_SERVER_PORT",
        "ADB_PATH",
        "ENV",
        "TESTING",
        "CORS_ORIGINS",
        "CORS_ALLOW_METHODS",
        "CORS_ALLOW_HEADERS",
        "AUTH_COOKIE_SECURE",
        "AUTH_COOKIE_SAMESITE",
        "AUTH_ACCESS_COOKIE_NAME",
        "AUTH_REFRESH_COOKIE_NAME",
        "API_URL",
        "HOST_ID",
        "HOST_IP",
        "MINIO_ACCESS_KEY",
        "MINIO_SECRET_KEY",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "SAQ_QUEUE_NAME",
        "SENTRY_DSN",
    }
)

STRIPPED_ENV_PREFIXES: tuple[str, ...] = (
    "STP_",
    "NATS_",
    "PG",
    "POSTGRES_",
    "REDIS_",
    "MINIO_",
    "AWS_",
    "SMTP_",
)

# Explicit typed neutralizers injected into the isolated FastAPI control-plane
# child env so backend/core/env_source.py::load_app_dotenv(override=False)
# cannot backfill production keys from a repo-root .env.backend or backend/.env
# file while keeping Pydantic v2 typed settings (bool/int) valid.
CONTROL_PLANE_DOTENV_NEUTRALIZE_DEFAULTS: dict[str, str] = {
    "SSH_CREDENTIALS_FERNET_KEY": "",
    "STP_JIRA_BASE_URL": "",
    "STP_JIRA_TOKEN": "",
    "STP_AEE_NFS_ROOT": "",
    "STP_CONTROL_PLANE_STORAGE_ROOT": "",
    "STP_LEGACY_LOG_STORAGE_ROOT": "",
    "STP_AGENT_INSTALL_API_URL": "",
    "STP_FILE_SERVER_ADDRESS": "",
    "STP_AEE_SHARE_ADDRESS": "",
    "STP_V2_NATS_TOKEN": "",
    "STP_V2_OBJECT_STORE_PUBLIC_ENDPOINT": "",
    "STP_V2_DELIVERY_EXPORTER_TOKEN": "",
    "STP_AGENT_MIN_VERSION": "",
    "STP_SCRIPT_ROOT": "",
    "STP_PACKAGES_ROOT": "",
    "STP_SOCKETIO_REDIS_ADAPTER": "0",
    "STP_AGENT_SID_REGISTRY": "",
    "STP_CONSOLE_REGISTRY": "",
    "STP_ALLOW_REGISTER": "0",
    "STP_DEDUP_FIRST_ENABLED": "0",
    "STP_DEDUP_FIRST_MTK_ALL_RUNS": "0",
    "STP_DEDUP_FIRST_UNISOC_ENABLED": "0",
    "STP_DEDUP_FIRST_UNISOC_ALL_RUNS": "0",
    "STP_SCAN_ROUND_SHADOW_ENABLED": "0",
    "STP_API_DOCS_ENABLED": "0",
    "SMTP_HOST": "",
    "SMTP_PORT": "587",
    "SMTP_USER": "",
    "SMTP_PASSWORD": "",
    "SENTRY_DSN": "",
}
CONTROL_PLANE_DOTENV_NEUTRALIZE_KEYS: tuple[str, ...] = tuple(
    CONTROL_PLANE_DOTENV_NEUTRALIZE_DEFAULTS
)

_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{2,63}$")
_SAFE_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")


def is_stripped_env_key(key: str) -> bool:
    """Return True if an environment variable name must be stripped from host env."""
    if key in STRIPPED_ENV_KEYS:
        return True
    upper = key.upper()
    if upper in STRIPPED_ENV_KEYS:
        return True
    return any(upper.startswith(prefix) for prefix in STRIPPED_ENV_PREFIXES)


def build_sanitized_base_env(
    source_env: Mapping[str, str] | None = None,
    *,
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build an isolated subprocess environment from a narrow safe allowlist.

    All host database, NATS, Redis, V2, ADB, proxy, and secret environment
    variables are stripped before applying explicit per-run overrides.
    """
    raw = os.environ if source_env is None else source_env
    cleaned: dict[str, str] = {}
    for key in SAFE_PASSTHROUGH_ENV_KEYS:
        if key in raw and not is_stripped_env_key(key):
            cleaned[key] = str(raw[key])
    # Always bypass proxies for loopback traffic in Python & Go children.
    cleaned["NO_PROXY"] = "127.0.0.1,localhost,::1"
    cleaned["no_proxy"] = "127.0.0.1,localhost,::1"
    if extra:
        for key, value in extra.items():
            cleaned[str(key)] = str(value)
    return cleaned


def assert_path_has_no_symlinks(path: Path, *, label: str = "path") -> None:
    """Reject a path if itself or any ancestor component is a symlink."""
    candidate = path if path.is_absolute() else (Path.cwd() / path)
    if ".." in candidate.parts:
        raise ValueError(f"{label} must not contain '..' segments: {path}")
    cur = candidate
    while True:
        if cur.is_symlink():
            raise ValueError(f"{label} must not be or traverse a symlink: {cur}")
        if cur.parent == cur:
            break
        cur = cur.parent


def validate_and_prepare_run_dir(run_dir: Path) -> Path:
    """Ensure run_dir is a new path or an empty directory, free of symlinks, mode 0700."""
    target = run_dir if run_dir.is_absolute() else (Path.cwd() / run_dir)
    assert_path_has_no_symlinks(target, label="run_dir")
    if target.exists():
        if not target.is_dir():
            raise ValueError(f"run_dir must be a directory: {target}")
        if any(target.iterdir()):
            raise ValueError(f"run_dir must be a new path or an empty directory: {target}")
        target.chmod(0o700)
    else:
        target.mkdir(parents=True, mode=0o700, exist_ok=False)
        target.chmod(0o700)
    private_dir = target / "private"
    private_dir.mkdir(mode=0o700, exist_ok=True)
    private_dir.chmod(0o700)
    return target


def validate_and_prepare_out_dir(out_dir: Path, *, run_dir: Path | None = None) -> Path:
    """Validate archive output directory: no symlinks, not inside private/, mode 0700."""
    target = out_dir if out_dir.is_absolute() else (Path.cwd() / out_dir)
    assert_path_has_no_symlinks(target, label="out_dir")
    if run_dir is not None:
        resolved_run = (run_dir if run_dir.is_absolute() else (Path.cwd() / run_dir)).resolve()
        private_root = resolved_run / "private"
        resolved_target = target.resolve()
        if resolved_target == private_root or private_root in resolved_target.parents:
            raise ValueError("out_dir must not be inside run_dir/private")
    if target.exists() and not target.is_dir():
        raise ValueError(f"out_dir must be a directory: {target}")
    target.mkdir(parents=True, mode=0o700, exist_ok=True)
    target.chmod(0o700)
    return target


def generate_run_id() -> str:
    return f"twin-{uuid.uuid4().hex[:12]}"


@dataclass(frozen=True)
class TwinSecrets:
    """Ephemeral per-run credentials written ONLY to <run_dir>/private/ (never archived)."""

    pg_user: str
    pg_password: str
    pg_db: str
    s3_access_key: str
    s3_secret_key: str
    jwt_secret_key: str
    agent_secret: str
    exporter_token: str
    admin_username: str
    admin_password: str

    @classmethod
    def generate(cls) -> "TwinSecrets":
        suffix = secrets.token_hex(6)
        return cls(
            pg_user=f"stptwin_{suffix}",
            pg_password=f"pg_{secrets.token_hex(16)}",
            pg_db=f"stp_twin_{suffix}",
            s3_access_key=f"s3ak_{secrets.token_hex(10)}",
            s3_secret_key=f"s3sk_{secrets.token_hex(20)}",
            jwt_secret_key=f"jwt_{secrets.token_hex(24)}",
            agent_secret=f"ags_{secrets.token_hex(20)}",
            exporter_token=f"exp_{secrets.token_hex(20)}",
            admin_username="twin_admin",
            admin_password=f"Adm!{secrets.token_hex(12)}",
        )

    def forbidden_literals(self) -> tuple[str, ...]:
        """All secret literals that must never appear in any archived file."""
        return (
            self.pg_password,
            self.s3_access_key,
            self.s3_secret_key,
            self.jwt_secret_key,
            self.agent_secret,
            self.exporter_token,
            self.admin_password,
        )

    def write_private_file(self, private_dir: Path) -> Path:
        """Persist private secrets with 0600 permissions inside <run_dir>/private/."""
        assert_path_has_no_symlinks(private_dir, label="private_dir")
        private_dir.mkdir(mode=0o700, exist_ok=True)
        private_dir.chmod(0o700)
        target = private_dir / "secrets.json"
        if target.exists() or target.is_symlink():
            raise ValueError(f"private secrets file already exists: {target}")
        payload = {
            "pg_user": self.pg_user,
            "pg_password": self.pg_password,
            "pg_db": self.pg_db,
            "s3_access_key": self.s3_access_key,
            "s3_secret_key": self.s3_secret_key,
            "jwt_secret_key": self.jwt_secret_key,
            "agent_secret": self.agent_secret,
            "exporter_token": self.exporter_token,
            "admin_username": self.admin_username,
            "admin_password": self.admin_password,
        }
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
                fh.flush()
        except Exception:
            target.unlink(missing_ok=True)
            raise
        return target


@dataclass(frozen=True)
class TwinConfig:
    """Validated runtime configuration for one isolated V2 digital-twin stack."""

    run_dir: Path
    out_dir: Path | None = None
    preset: str = "smoke"
    hosts: int | None = None
    devices_per_host: int | None = None
    gate_tier: str = "smoke"
    pg_image: str = DEFAULT_PG_IMAGE
    nats_image: str = DEFAULT_NATS_IMAGE
    s3_image: str = DEFAULT_S3_IMAGE
    redis_image: str = DEFAULT_REDIS_IMAGE
    pg_image_explicit: bool = False
    nats_image_explicit: bool = False
    s3_image_explicit: bool = False
    redis_image_explicit: bool = False
    run_id: str = field(default_factory=generate_run_id)
    supervise_hosts: tuple[str, ...] = ()
    control_plane_env_overrides: dict[str, str] = field(default_factory=dict)
    agent_env_overrides: dict[str, str] = field(default_factory=dict)
    metrics_interval_seconds: float = 1.0
    offline_ms: int = 50
    boot_ms: int = 100
    project_key: str = "v2-twin"
    specialty_key: str = "monkey"
    startup_timeout_seconds: float = 120.0
    keep_stack_on_error: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.run_id, str) or not _SAFE_RUN_ID_RE.fullmatch(self.run_id):
            raise ValueError(f"invalid run_id: {self.run_id!r}")
        if self.gate_tier not in GATE_TIERS:
            raise ValueError(f"gate_tier must be one of {GATE_TIERS}, got {self.gate_tier!r}")
        if self.preset not in PRESETS and (self.hosts is None or self.devices_per_host is None):
            raise ValueError(f"unknown preset {self.preset!r}; expected one of {tuple(PRESETS)}")
        h = self.effective_hosts
        d = self.effective_devices_per_host
        if type(h) is not int or not 1 <= h <= MAX_TWIN_HOSTS:
            raise ValueError(f"hosts must be 1..{MAX_TWIN_HOSTS}, got {h!r}")
        if type(d) is not int or not 1 <= d <= MAX_TWIN_DEVICES_PER_HOST:
            raise ValueError(
                f"devices_per_host must be 1..{MAX_TWIN_DEVICES_PER_HOST}, got {d!r}"
            )
        if not _SAFE_KEY_RE.fullmatch(self.project_key):
            raise ValueError(f"invalid project_key: {self.project_key!r}")
        if not _SAFE_KEY_RE.fullmatch(self.specialty_key):
            raise ValueError(f"invalid specialty_key: {self.specialty_key!r}")
        if self.metrics_interval_seconds <= 0:
            raise ValueError("metrics_interval_seconds must be > 0")

    @property
    def effective_hosts(self) -> int:
        if self.hosts is not None:
            return self.hosts
        return PRESETS[self.preset][0]

    @property
    def effective_devices_per_host(self) -> int:
        if self.devices_per_host is not None:
            return self.devices_per_host
        return PRESETS[self.preset][1]

    @property
    def total_devices(self) -> int:
        return self.effective_hosts * self.effective_devices_per_host

    @property
    def effective_out_dir(self) -> Path:
        if self.out_dir is not None:
            return self.out_dir
        return self.run_dir / "archive"

    def build_mux_manifest(self) -> dict:
        """Generate a deterministic multi-host manifest mixing MTK and UNISOC devices."""
        hosts_list: list[dict] = []
        h_count = self.effective_hosts
        d_count = self.effective_devices_per_host
        for h_idx in range(1, h_count + 1):
            host_name = f"twin-h{h_idx:03d}"
            devices: list[dict] = []
            for d_idx in range(1, d_count + 1):
                global_idx = (h_idx - 1) * d_count + d_idx
                platform = "MTK" if global_idx % 2 == 1 else "UNISOC"
                serial = f"TWIN{h_idx:03d}D{d_idx:03d}"
                devices.append({"serial": serial, "platform": platform})
            hosts_list.append(
                {
                    "host": host_name,
                    "port": 0,
                    "offline_ms": self.offline_ms,
                    "boot_ms": self.boot_ms,
                    "devices": devices,
                }
            )
        return {"hosts": hosts_list}


def host_loopback_ip(index: int) -> str:
    """Assign each virtual host a distinct 127.0.x.y loopback IP for Host.name uniqueness."""
    return f"127.0.{(index // 250) + 1}.{(index % 250) + 1}"


def docker_cmd(args: list[str], *, timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
    """Run a docker CLI subcommand without inheriting shell expansion."""
    return subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def is_docker_available() -> bool:
    """Return True when the local Docker CLI and daemon are reachable."""
    if shutil.which("docker") is None:
        return False
    try:
        res = docker_cmd(["info", "--format", "{{.ServerVersion}}"], timeout=5.0)
        return res.returncode == 0 and bool(res.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return False


def is_go_available() -> bool:
    """Return True when the Go toolchain is available on PATH."""
    return shutil.which("go") is not None


def docker_image_present(image: str) -> bool:
    """Return True when the given image tag exists in the local Docker daemon cache."""
    return docker_cmd(["image", "inspect", image], timeout=10.0).returncode == 0


def resolve_docker_image(image: str, *, explicit: bool) -> str:
    """Honor explicit --*-image overrides verbatim; allow local compatible fallback for defaults."""
    if docker_image_present(image) or explicit:
        return image
    for fallback in IMAGE_LOCAL_FALLBACKS.get(image, ()):
        if docker_image_present(fallback):
            return fallback
    return image


def list_run_containers(run_id: str) -> list[str]:
    """List exact Docker container IDs belonging to a single twin run_id."""
    res = docker_cmd(
        [
            "ps",
            "-aq",
            "--filter",
            f"label={DOCKER_LABEL_KEY}={DOCKER_LABEL_VALUE}",
            "--filter",
            f"label={DOCKER_LABEL_RUN_ID}={run_id}",
        ],
        timeout=15.0,
    )
    if res.returncode != 0:
        return []
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]


def build_control_plane_env(
    *,
    run_id: str,
    run_dir: Path,
    cp_port: int,
    pg_port: int,
    redis_port: int,
    nats_port: int,
    s3_port: int,
    secrets: TwinSecrets,
    source_env: dict[str, str] | None = None,
    overrides: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build a strictly isolated FastAPI V2 control-plane process environment."""
    extra: dict[str, str] = dict(CONTROL_PLANE_DOTENV_NEUTRALIZE_DEFAULTS)
    extra.update(
        {
            "PYTHONPATH": str(REPO_ROOT),
            "TESTING": "0",
            "ENV": "development",
            "DATABASE_URL": (
                f"postgresql+asyncpg://{secrets.pg_user}:{secrets.pg_password}"
                f"@{LOOPBACK}:{pg_port}/{secrets.pg_db}"
            ),
            "REDIS_URL": f"redis://{LOOPBACK}:{redis_port}/0",
            "SAQ_QUEUE_NAME": f"stp_twin_{run_id}",
            "JWT_SECRET_KEY": secrets.jwt_secret_key,
            "AGENT_SECRET": secrets.agent_secret,
            "CORS_ORIGINS": f"http://{LOOPBACK}:{cp_port}",
            "AUTH_COOKIE_SECURE": "0",
            "AUTH_COOKIE_SAMESITE": "lax",
            "STP_CSRF_ENABLED": "1",
            "STP_SKIP_INFRA_CHECK": "0",
            "STP_ENABLE_INPROCESS_SAQ": "1",
            "STP_METRICS_AUTH_REQUIRED": "1",
            "STP_RUN_CONSOLE_LOG_ROOT": str(run_dir / "logs" / "console"),
            # Enforce #4259 production PG session timeout defaults.
            "STP_DB_IDLE_IN_TX_TIMEOUT_MS": "30000",
            "STP_DB_LOCK_TIMEOUT_MS": "5000",
            # Enable full V2 feature stack.
            "STP_V2_NATS_ENABLED": "1",
            "STP_V2_NATS_URL": f"nats://{LOOPBACK}:{nats_port}",
            "STP_V2_NATS_KV_PRESENCE_TTL_SECONDS": "45",
            "STP_V2_OBJECT_STORE_ENABLED": "1",
            "STP_V2_OBJECT_STORE_ENDPOINT": f"{LOOPBACK}:{s3_port}",
            "STP_V2_OBJECT_STORE_PUBLIC_ENDPOINT": f"{LOOPBACK}:{s3_port}",
            "STP_V2_OBJECT_STORE_ACCESS_KEY": secrets.s3_access_key,
            "STP_V2_OBJECT_STORE_SECRET_KEY": secrets.s3_secret_key,
            "STP_V2_OBJECT_STORE_SECURE": "0",
            "STP_V2_OBJECT_STORE_REGION": "us-east-1",
            "STP_V2_TELEMETRY_KV_ENABLED": "1",
            "STP_V2_ADMISSION_ENABLED": "1",
            "STP_V2_LOG_FUNNEL_ENABLED": "1",
            "STP_V2_WS_ENABLED": "1",
            "STP_V2_DELIVERY_EXPORTER_TOKEN": secrets.exporter_token,
        }
    )
    if overrides:
        for k, v in overrides.items():
            extra[str(k)] = str(v)
    return build_sanitized_base_env(source_env, extra=extra)


def build_agent_env(
    *,
    host_id: str,
    adb_port: int,
    nats_port: int,
    cp_port: int,
    state_dir: Path,
    binary_path: Path,
    secrets: TwinSecrets,
    source_env: dict[str, str] | None = None,
    overrides: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build a strictly isolated Go stp-agent process environment."""
    extra: dict[str, str] = {
        "STP_HOST_ID": host_id,
        "STP_NATS_URL": f"nats://{LOOPBACK}:{nats_port}",
        "STP_CONTROL_PLANE_URL": f"http://{LOOPBACK}:{cp_port}",
        "STP_AGENT_SECRET": secrets.agent_secret,
        "STP_ADB_ADDR": f"{LOOPBACK}:{adb_port}",
        "STP_STATE_DIR": str(state_dir),
        "STP_BINARY_PATH": str(binary_path),
        "STP_LOG_FUNNEL_ENABLED": "1",
        "STP_LOG_FUNNEL_POLL_SECONDS": "1",
        "STP_HEARTBEAT_INTERVAL_SECONDS": "3",
        "STP_CAPABILITIES_INTERVAL_SECONDS": "15",
        "STP_SHUTDOWN_GRACE_SECONDS": "10",
    }
    if overrides:
        for k, v in overrides.items():
            extra[str(k)] = str(v)
    return build_sanitized_base_env(source_env, extra=extra)


def build_seaweedfs_s3_config_doc(secrets: TwinSecrets) -> dict[str, Any]:
    """Build SeaweedFS weed mini S3 SigV4 identity configuration for this run."""
    return {
        "identities": [
            {
                "name": "stp_twin_admin",
                "credentials": [
                    {
                        "accessKey": secrets.s3_access_key,
                        "secretKey": secrets.s3_secret_key,
                    }
                ],
                "actions": ["Admin", "Read", "List", "Tagging", "Write"],
            }
        ]
    }


def build_heartbeat_onboarding_payload(
    host_id: str,
    host_ip: str,
    pres: Mapping[str, Any],
) -> dict[str, Any]:
    """Translate an observed NATS KV presence snapshot into a one-shot V2 heartbeat payload."""
    caps = pres.get("capabilities") or {}
    hb_devices: list[dict[str, Any]] = []
    for dev in pres.get("devices") or []:
        raw_batt = dev.get("battery_level")
        batt_val = int(raw_batt) if isinstance(raw_batt, int) and 0 <= raw_batt <= 100 else None
        hb_devices.append(
            {
                "serial": str(dev.get("serial") or ""),
                "adb_state": str(dev.get("adb_state") or "device"),
                "adb_connected": str(dev.get("adb_state") or "") == "device",
                "boot_completed": bool(dev.get("boot_completed", True)),
                "product": str(dev.get("product") or ""),
                "model": str(dev.get("model") or ""),
                "build_version": str(dev.get("build_version") or ""),
                "platform": str(dev.get("platform") or ""),
                "battery_level": batt_val,
                "temperature_c": float(dev.get("temperature_c") or 0.0),
                "data_free_mb": max(0, int(dev.get("data_free_mb") or 0)),
                "usb_path": str(dev.get("usb_path") or ""),
                "observed_at_unix_ms": int(dev.get("observed_at_unix_ms") or 0) or None,
            }
        )
    return {
        "host_id": host_id,
        "host_ip": host_ip,
        "agent_instance_id": str(pres.get("agent_instance_id") or ""),
        "status": "ONLINE",
        "cpu_percent": max(0.0, min(100.0, float(pres.get("cpu_percent") or 0.0))),
        "memory_percent": max(0.0, min(100.0, float(pres.get("memory_percent") or 0.0))),
        "hdd_free_gb": max(0, int(pres.get("hdd_free_gb") or 0)),
        "active_jobs": max(0, int(pres.get("active_jobs") or 0)),
        "devices": hb_devices,
        "capabilities": {
            "host_id": host_id,
            "agent_version": str(caps.get("agent_version") or "2.0.0-dev"),
            "priv_version": str(caps.get("priv_version") or ""),
            "capabilities": list(caps.get("capabilities") or []),
            "installed_packages": list(caps.get("installed_packages") or []),
            "flash_k_lane_limit": max(1, int(caps.get("flash_k_lane_limit") or 2)),
            "vbus_slot_count": max(0, int(caps.get("vbus_slot_count") or 0)),
            "reported_at_unix_ms": int(caps.get("reported_at_unix_ms") or 0) or None,
        },
        "observed_at_unix_ms": int(pres.get("observed_at_unix_ms") or 0) or None,
    }


def allocate_loopback_port() -> int:
    """Bind an ephemeral TCP port on 127.0.0.1 and return its port number."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((LOOPBACK, 0))
        return int(sock.getsockname()[1])


def close_handle_quietly(fh: Any) -> None:
    """Close a file handle ignoring OSError during cleanup."""
    if fh is None:
        return
    try:
        fh.close()
    except OSError:
        pass


def _git_agent_cache_key() -> tuple[str, bool]:
    head_res = subprocess.run(
        ["git", "rev-parse", "--short=12", "HEAD"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
    )
    head = head_res.stdout.strip() if head_res.returncode == 0 else "nogit"
    dirty_res = subprocess.run(
        ["git", "status", "--porcelain", "--", "agent-go"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
    )
    dirty = bool(dirty_res.stdout.strip()) if dirty_res.returncode == 0 else True
    return head or "nogit", dirty


def build_or_get_agent_binary(run_dir: Path) -> tuple[Path, str]:
    """Compile real Go agent-go/cmd/stp-agent binary and cache cleanly by git HEAD."""
    if not is_go_available():
        raise RuntimeError("Go toolchain ('go') not found in PATH")
    head, dirty = _git_agent_cache_key()
    env = build_sanitized_base_env()
    if dirty:
        bin_dir = run_dir / "bin"
        bin_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = bin_dir / f"stp-agent-{head}-dirty"
    else:
        cache_dir = Path(tempfile.gettempdir()) / f"stp-v2-twin-bin-cache-{os.getuid()}"
        assert_path_has_no_symlinks(cache_dir, label="agent_bin_cache")
        cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        cache_dir.chmod(0o700)
        target = cache_dir / f"stp-agent-{head}"
        if target.is_file() and not target.is_symlink() and os.access(target, os.X_OK):
            return target, head

    tmp_bin = target.parent / f".{target.name}.{os.getpid()}.tmp"
    tmp_bin.unlink(missing_ok=True)
    try:
        res = subprocess.run(
            ["go", "build", "-o", str(tmp_bin), "./cmd/stp-agent"],
            cwd=str(REPO_ROOT / "agent-go"),
            env=env,
            capture_output=True,
            text=True,
            timeout=180.0,
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(f"go build ./cmd/stp-agent failed: {res.stderr.strip()[:600]}")
        tmp_bin.chmod(0o755)
        os.replace(tmp_bin, target)
    except Exception:
        tmp_bin.unlink(missing_ok=True)
        raise
    return target, head


def terminate_proc(
    proc: subprocess.Popen[Any] | None,
    *,
    grace_seconds: float = 10.0,
    resume_if_stopped: bool = True,
) -> None:
    """Safely SIGCONT (if paused), SIGTERM, and if needed SIGKILL a subprocess."""
    if proc is None or proc.poll() is not None:
        return
    if resume_if_stopped:
        try:
            os.kill(proc.pid, signal.SIGCONT)
        except ProcessLookupError:
            return
        except OSError:
            pass
    try:
        proc.terminate()
    except OSError:
        return
    try:
        proc.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            pass
