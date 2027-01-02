"""Resource, health-latency, NATS, and PostgreSQL write-QPS telemetry sampler."""

from __future__ import annotations

import json
import math
import os
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def read_proc_rss_mb(pid: int) -> float | None:
    """Read Linux process VmRSS in MiB from /proc/<pid>/status."""
    if pid <= 0:
        return None
    status_path = Path(f"/proc/{pid}/status")
    try:
        content = status_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in content.splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2:
                try:
                    kb = float(parts[1])
                except ValueError:
                    return None
                return round(kb / 1024.0, 3)
    return None


def read_proc_fd_count(pid: int) -> int | None:
    """Read open file descriptor count from /proc/<pid>/fd."""
    if pid <= 0:
        return None
    try:
        return len(os.listdir(f"/proc/{pid}/fd"))
    except OSError:
        return None


def percentile(values: Sequence[float], pct: float) -> float | None:
    """Deterministic linear-interpolated percentile (0..100), rounded to 3 decimals."""
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    clamped = max(0.0, min(100.0, float(pct)))
    rank = (clamped / 100.0) * (len(ordered) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return round(ordered[lo], 3)
    frac = rank - lo
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * frac, 3)


def summarize_metric_samples(samples: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Deterministically summarize recorded metric samples (offline-safe)."""
    health_latencies: list[float] = []
    health_ok_count = 0
    health_fail_count = 0
    cp_rss_values: list[float] = []
    cp_fd_values: list[int] = []
    agent_total_rss_values: list[float] = []
    agent_max_rss_values: list[float] = []
    agent_counts: list[int] = []
    pg_write_qps_values: list[float] = []
    pg_commit_qps_values: list[float] = []
    deadlocks_delta_total = 0
    commits_delta_total = 0
    inserted_delta_total = 0
    updated_delta_total = 0
    deleted_delta_total = 0
    nats_conns: list[int] = []
    nats_mem: list[int] = []
    nats_last_streams: int | None = None
    nats_last_consumers: int | None = None

    for sample in samples:
        if sample.get("health_ok") is True:
            health_ok_count += 1
            lat = sample.get("health_latency_ms")
            if isinstance(lat, (int, float)) and not isinstance(lat, bool):
                health_latencies.append(float(lat))
        elif sample.get("health_ok") is False:
            health_fail_count += 1

        cp_rss = sample.get("cp_rss_mb")
        if isinstance(cp_rss, (int, float)) and not isinstance(cp_rss, bool):
            cp_rss_values.append(float(cp_rss))
        cp_fds = sample.get("cp_fd_count")
        if isinstance(cp_fds, int) and not isinstance(cp_fds, bool):
            cp_fd_values.append(cp_fds)

        ag_rss = sample.get("agents_rss_total_mb")
        if isinstance(ag_rss, (int, float)) and not isinstance(ag_rss, bool):
            agent_total_rss_values.append(float(ag_rss))
        ag_max = sample.get("agents_rss_max_mb")
        if isinstance(ag_max, (int, float)) and not isinstance(ag_max, bool):
            agent_max_rss_values.append(float(ag_max))
        ag_cnt = sample.get("agents_alive")
        if isinstance(ag_cnt, int) and not isinstance(ag_cnt, bool):
            agent_counts.append(ag_cnt)

        pg_info = sample.get("pg")
        if isinstance(pg_info, Mapping):
            wq = pg_info.get("write_qps")
            if isinstance(wq, (int, float)) and not isinstance(wq, bool):
                pg_write_qps_values.append(float(wq))
            cq = pg_info.get("commit_qps")
            if isinstance(cq, (int, float)) and not isinstance(cq, bool):
                pg_commit_qps_values.append(float(cq))
            for key, acc in (
                ("deadlocks_delta", "deadlocks"),
                ("xact_commit_delta", "commits"),
                ("tup_inserted_delta", "inserted"),
                ("tup_updated_delta", "updated"),
                ("tup_deleted_delta", "deleted"),
            ):
                val = pg_info.get(key)
                if isinstance(val, int) and not isinstance(val, bool):
                    if acc == "deadlocks":
                        deadlocks_delta_total += val
                    elif acc == "commits":
                        commits_delta_total += val
                    elif acc == "inserted":
                        inserted_delta_total += val
                    elif acc == "updated":
                        updated_delta_total += val
                    elif acc == "deleted":
                        deleted_delta_total += val

        nats_info = sample.get("nats")
        if isinstance(nats_info, Mapping):
            conns = nats_info.get("connections")
            if isinstance(conns, int) and not isinstance(conns, bool):
                nats_conns.append(conns)
            mem = nats_info.get("mem_bytes")
            if isinstance(mem, int) and not isinstance(mem, bool):
                nats_mem.append(mem)
            streams = nats_info.get("js_streams")
            if isinstance(streams, int) and not isinstance(streams, bool):
                nats_last_streams = streams
            consumers = nats_info.get("js_consumers")
            if isinstance(consumers, int) and not isinstance(consumers, bool):
                nats_last_consumers = consumers

    return {
        "sample_count": len(samples),
        "health": {
            "ok_count": health_ok_count,
            "fail_count": health_fail_count,
            "p50_ms": percentile(health_latencies, 50.0),
            "p95_ms": percentile(health_latencies, 95.0),
            "p99_ms": percentile(health_latencies, 99.0),
            "max_ms": round(max(health_latencies), 3) if health_latencies else None,
        },
        "control_plane": {
            "rss_max_mb": round(max(cp_rss_values), 3) if cp_rss_values else None,
            "rss_last_mb": round(cp_rss_values[-1], 3) if cp_rss_values else None,
            "fd_max": max(cp_fd_values) if cp_fd_values else None,
        },
        "agents": {
            "max_alive": max(agent_counts) if agent_counts else 0,
            "rss_total_max_mb": round(max(agent_total_rss_values), 3)
            if agent_total_rss_values
            else None,
            "rss_per_agent_max_mb": round(max(agent_max_rss_values), 3)
            if agent_max_rss_values
            else None,
        },
        "pg": {
            "write_qps_avg": round(sum(pg_write_qps_values) / len(pg_write_qps_values), 3)
            if pg_write_qps_values
            else 0.0,
            "write_qps_peak": round(max(pg_write_qps_values), 3)
            if pg_write_qps_values
            else 0.0,
            "commit_qps_avg": round(sum(pg_commit_qps_values) / len(pg_commit_qps_values), 3)
            if pg_commit_qps_values
            else 0.0,
            "commit_qps_peak": round(max(pg_commit_qps_values), 3)
            if pg_commit_qps_values
            else 0.0,
            "deadlocks_delta": deadlocks_delta_total,
            "xact_commit_delta_total": commits_delta_total,
            "tup_inserted_delta_total": inserted_delta_total,
            "tup_updated_delta_total": updated_delta_total,
            "tup_deleted_delta_total": deleted_delta_total,
        },
        "nats": {
            "max_connections": max(nats_conns) if nats_conns else None,
            "max_mem_bytes": max(nats_mem) if nats_mem else None,
            "last_js_streams": nats_last_streams,
            "last_js_consumers": nats_last_consumers,
        },
    }


class TelemetrySampler:
    """Periodic resource & PG write-QPS sampler for an isolated V2 digital-twin stack."""

    def __init__(
        self,
        *,
        health_probe: Callable[[], tuple[bool, float | None]],
        cp_pid_fn: Callable[[], int | None],
        agent_pids_fn: Callable[[], list[int]],
        pg_stat_fn: Callable[[], dict[str, int] | None],
        nats_monitor_url: str = "",
        interval_seconds: float = 1.0,
    ) -> None:
        self._health_probe = health_probe
        self._cp_pid_fn = cp_pid_fn
        self._agent_pids_fn = agent_pids_fn
        self._pg_stat_fn = pg_stat_fn
        self._nats_monitor_url = nats_monitor_url.rstrip("/")
        self._interval = max(0.1, float(interval_seconds))
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        self._lock = threading.Lock()
        self._samples: list[dict[str, Any]] = []
        self._prev_pg: dict[str, int] | None = None
        self._prev_pg_mono: float | None = None
        self._started_mono: float | None = None

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def _fetch_nats_json(self, path: str) -> dict[str, Any] | None:
        if not self._nats_monitor_url:
            return None
        url = f"{self._nats_monitor_url}{path}"
        req = urllib.request.Request(url, method="GET")
        try:
            with self._opener.open(req, timeout=2.0) as resp:
                if resp.status != 200:
                    return None
                raw = json.loads(resp.read().decode("utf-8"))
                return raw if isinstance(raw, dict) else None
        except (urllib.error.URLError, OSError, ValueError):
            return None

    def _sample_nats(self) -> dict[str, Any] | None:
        if not self._nats_monitor_url:
            return None
        varz = self._fetch_nats_json("/varz")
        jsz = self._fetch_nats_json("/jsz")
        if varz is None and jsz is None:
            return {"reachable": False}
        out: dict[str, Any] = {"reachable": True}
        if varz is not None:
            out["connections"] = int(varz.get("connections") or 0)
            out["in_msgs"] = int(varz.get("in_msgs") or 0)
            out["out_msgs"] = int(varz.get("out_msgs") or 0)
            out["mem_bytes"] = int(varz.get("mem") or 0)
        if jsz is not None:
            out["js_streams"] = int(jsz.get("streams") or 0)
            out["js_consumers"] = int(jsz.get("consumers") or 0)
            out["js_messages"] = int(jsz.get("messages") or 0)
            out["js_bytes"] = int(jsz.get("bytes") or 0)
            out["js_memory"] = int(jsz.get("memory") or 0)
            out["js_storage"] = int(jsz.get("storage") or 0)
        return out

    def sample_once(self) -> dict[str, Any]:
        now_mono = time.monotonic()
        if self._started_mono is None:
            self._started_mono = now_mono
        elapsed_s = round(now_mono - self._started_mono, 3)

        try:
            health_ok, health_latency_ms = self._health_probe()
        except Exception:
            health_ok, health_latency_ms = False, None

        cp_pid = self._cp_pid_fn()
        cp_rss_mb = read_proc_rss_mb(cp_pid) if cp_pid else None
        cp_fd_count = read_proc_fd_count(cp_pid) if cp_pid else None

        agent_pids = self._agent_pids_fn()
        agent_rss_list: list[float] = []
        for pid in agent_pids:
            rss = read_proc_rss_mb(pid)
            if rss is not None:
                agent_rss_list.append(rss)

        pg_sample: dict[str, Any] | None = None
        try:
            cur_pg = self._pg_stat_fn()
        except Exception:
            cur_pg = None
        if isinstance(cur_pg, dict):
            pg_sample = {
                "xact_commit": int(cur_pg.get("xact_commit") or 0),
                "tup_inserted": int(cur_pg.get("tup_inserted") or 0),
                "tup_updated": int(cur_pg.get("tup_updated") or 0),
                "tup_deleted": int(cur_pg.get("tup_deleted") or 0),
                "deadlocks": int(cur_pg.get("deadlocks") or 0),
            }
            if self._prev_pg is not None and self._prev_pg_mono is not None:
                dt = max(now_mono - self._prev_pg_mono, 1e-6)
                d_commit = max(0, pg_sample["xact_commit"] - self._prev_pg["xact_commit"])
                d_ins = max(0, pg_sample["tup_inserted"] - self._prev_pg["tup_inserted"])
                d_upd = max(0, pg_sample["tup_updated"] - self._prev_pg["tup_updated"])
                d_del = max(0, pg_sample["tup_deleted"] - self._prev_pg["tup_deleted"])
                d_dead = max(0, pg_sample["deadlocks"] - self._prev_pg["deadlocks"])
                pg_sample.update(
                    {
                        "dt_seconds": round(dt, 3),
                        "xact_commit_delta": d_commit,
                        "tup_inserted_delta": d_ins,
                        "tup_updated_delta": d_upd,
                        "tup_deleted_delta": d_del,
                        "deadlocks_delta": d_dead,
                        "commit_qps": round(d_commit / dt, 3),
                        "write_qps": round((d_ins + d_upd + d_del) / dt, 3),
                    }
                )
            self._prev_pg = {
                "xact_commit": pg_sample["xact_commit"],
                "tup_inserted": pg_sample["tup_inserted"],
                "tup_updated": pg_sample["tup_updated"],
                "tup_deleted": pg_sample["tup_deleted"],
                "deadlocks": pg_sample["deadlocks"],
            }
            self._prev_pg_mono = now_mono

        nats_sample = self._sample_nats()

        record: dict[str, Any] = {
            "at": datetime.now(timezone.utc).isoformat(),
            "elapsed_s": elapsed_s,
            "health_ok": bool(health_ok),
            "health_latency_ms": round(health_latency_ms, 3)
            if health_latency_ms is not None
            else None,
            "cp_rss_mb": cp_rss_mb,
            "cp_fd_count": cp_fd_count,
            "agents_expected": len(agent_pids),
            "agents_alive": len(agent_rss_list),
            "agents_rss_total_mb": round(sum(agent_rss_list), 3) if agent_rss_list else 0.0,
            "agents_rss_max_mb": round(max(agent_rss_list), 3) if agent_rss_list else 0.0,
            "pg": pg_sample,
            "nats": nats_sample,
        }
        with self._lock:
            self._samples.append(record)
        return record

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            self.sample_once()
            self._stop_event.wait(self._interval)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._started_mono = time.monotonic()
        # Capture baseline PG counters immediately before background ticks start.
        self.sample_once()
        self._thread = threading.Thread(
            target=self._run_loop, name="v2-twin-telemetry-sampler", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(3.0, self._interval * 2.0))
        # Take one final sample so post-run metrics are captured.
        self.sample_once()

    def samples(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._samples)

    def summary(self) -> dict[str, Any]:
        return summarize_metric_samples(self.samples())
