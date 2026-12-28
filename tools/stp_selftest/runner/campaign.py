"""Monotonic slots, bounded parallel admission, no catch-up bursts and no implicit abort."""

import hashlib
import json
import math
import signal
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

from .client import Client
from .execute import execute
from .judge import verdict
from .report import render
from .scenario import check, plan


def save(path, obj):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(obj, sort_keys=True, ensure_ascii=False) + "\n")
    temp.replace(path)


class Schedule:
    def __init__(self, config, start):
        self.config, self.start = config, start
        self.limit = config.rounds or math.ceil(config.duration_s / config.interval_s)
        self.end = start + config.duration_s if config.duration_s else math.inf
        self.next = 0

    def due(self, now):
        if self.next >= self.limit:
            return None
        slot = min(self.limit - 1, math.floor((now - self.start) / self.config.interval_s))
        if slot < self.next:
            return None
        if now >= self.end:
            slot = self.limit
        missed = slot - self.next
        self.next = slot + 1
        return slot, missed, now - (self.start + slot * self.config.interval_s)

    def delay(self, now):
        return max(0, self.start + self.next * self.config.interval_s - now)


def campaign(env, config, output, clock=time.monotonic, sleep=time.sleep, *, group_stop=None):
    pools, devices = config.resolve(env.manifest, env.versions)
    check(config.timing, "missing_timing")
    expected = plan(env.context, env.versions, "stp-selftest-" + env.manifest["project"], config.timing)
    env.admit()
    plan_id = Client(env.exchange).plan(expected, config.plan_id)
    stop = Event()
    index = dict(config=config.model_dump(), config_sha256=config.fingerprint(),
                 manifest=env.manifest, versions=env.versions,
                 images=env.images, plan_id=plan_id, rounds=[], scheduled=0, sent=0,
                 missed={"late": 0, "busy": 0, "stopped": 0, "unconfirmed": 0}, complete=False)
    save(output / "index.json", index)
    schedule = Schedule(config, clock())
    pending = {}
    previous = {}

    def request_stop(*_):
        # Distinguish an operator signal from the internal stop on a count discrepancy.
        index["stop_requested"] = True
        stop.set()

    def interrupted():
        return stop.is_set() or (output / "STOP").exists() or (group_stop is not None and group_stop.exists())

    def accepting():
        return not interrupted() and clock() < schedule.end

    def submit(executor, pool, slot, late):
        entry = dict(number=len(index["rounds"]) + 1, slot=slot, pool=pool, late_s=round(late, 4),
                     audit_schema=1)
        path = output / f"round-{entry['number']:05d}.json"
        index["rounds"].append(entry)
        data = dict(entry, started_at=time.time())

        def publish(record):
            save(path, record)
            sample = record.get("samples", [])
            latest = sample[-1] if sample else {}
            print(json.dumps(dict(round=record["number"], run=record.get("run_id"),
                                  **{k: latest[k] for k in ("status", "online", "leased", "progressing")
                                     if k in latest})), flush=True)

        def work():
            try:
                execute(env, config, expected, plan_id, devices, pools[pool], data, accepting, publish, clock, sleep)
                if not data.get("missed") and verdict(
                    config, data, project=env.manifest["project"]
                )["status"] != "PASS":
                    stop.set()
                return data
            except Exception:
                stop.set()
                raise

        pending[pool] = executor.submit(work), entry, path

    def harvest():
        for pool, (future, entry, path) in list(pending.items()):
            if not future.done():
                continue
            result = future.result()
            if result.get("missed"):
                index["missed"]["stopped"] += 1
            elif "run_id" not in result:
                index["missed"]["unconfirmed"] += 1
            if "run_id" in result:
                index["sent"] += 1
                entry["run_id"] = result["run_id"]
                entry["dispatch_late_s"] = round(result["dispatch_s"] + result["late_s"], 4)
            entry["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
            del pending[pool]
            save(output / "index.json", index)

    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, request_stop)
        with ThreadPoolExecutor(max_workers=config.concurrency) as executor:
            while True:
                harvest()
                now = clock()
                if interrupted() or schedule.next >= schedule.limit:
                    break
                due = schedule.due(now)
                if due is None:
                    sleep(min(0.2, schedule.delay(now)))
                    continue
                slot, missed, late = due
                index["missed"]["late"] += missed * len(pools)
                index["scheduled"] += missed * len(pools)
                if slot == schedule.limit:
                    break
                # Rotate the first pool so a concurrency cap cannot starve the same group.
                for i in range(len(pools)):
                    pool = (slot + i) % len(pools)
                    index["scheduled"] += 1
                    if pool in pending or len(pending) >= config.concurrency:
                        index["missed"]["busy"] += 1
                    elif accepting():
                        submit(executor, pool, slot, late)
                    else:
                        index["missed"]["stopped"] += 1
                save(output / "index.json", index)
            # Futures have per-run deadlines. Stopping admission never sends an abort.
        harvest()
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    index.update(complete=True, stopped=interrupted(),
                 elapsed_s=round(clock() - schedule.start, 4))
    save(output / "index.json", index)
    return render(output)
