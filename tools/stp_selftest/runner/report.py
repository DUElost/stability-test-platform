"""Rebuild a verdict from portable evidence only. Previous verdicts are never inputs."""

import hashlib
import json

from .judge import Findings, verdict
from .scenario import Scenario

EXIT = {"PASS": 0, "FAIL": 1, "UNVERIFIED": 2}


def trend(samples):
    def peak(key):
        return max((s[key] for s in samples), default=0)

    waiting = [s["elapsed_s"] for s in samples if s["waiting"] or s["status"] == "QUEUED"]
    return dict(online=peak("online"), leased=peak("leased"), progressing=peak("progressing"),
                max_query_ms=peak("query_ms"), oldest_wait_s=max(waiting, default=0))


def summarize(directory):
    index = json.loads((directory / "index.json").read_bytes())
    cfg = Scenario.model_validate(index["config"])
    pools, devices = cfg.resolve(index["manifest"], index["versions"])
    issues = Findings()
    reports = []
    previous_runs, jobs, files, history = set(), set(), set(), {}
    issues.require(index["complete"] and index["sent"], "incomplete_campaign")
    if index.get("stopped") and cfg.duration_s and index.get("elapsed_s", 0) < cfg.duration_s:
        issues.missing.add("stopped_early")
    issues.require(index["scheduled"] == index["sent"]
                   and not any(index["missed"].values()), "missed_dispatch")
    if cfg.rounds:
        issues.require(index["scheduled"] == cfg.rounds * len(pools), "incomplete_schedule")
    for number, entry in enumerate(index["rounds"], 1):
        path = directory / f"round-{number:05d}.json"
        if not path.is_file() or path.is_symlink():
            issues.missing.add("round_file")
            continue
        raw = path.read_bytes()
        issues.require(hashlib.sha256(raw).hexdigest() == entry.get("sha256"), "round_digest")
        try:
            record = json.loads(raw)
            issues.fail.update(record.get("failures", []))
            result = verdict(cfg, record)
            result["peaks"] = trend(record["samples"])
            result["dispatch_late_s"] = entry.get("dispatch_late_s")
            reports.append(result)
            issues.fail.update(result["failures"])
            issues.missing.update(result["missing"])
            run = record.get("run_id")
            if not run:
                continue
            issues.compare(record["plan_id"], index["plan_id"], "plan_changed")
            issues.compare(entry.get("run_id"), run, "dispatch_identity")
            if run in previous_runs:
                issues.fail.add("duplicate_run")
            previous_runs.add(run)
            targets = pools[entry["pool"]]
            issues.compare(set(record["expected"]), set(targets), "pool_changed")
            issues.compare(record["preview"]["device_ids"], [record["expected"][s]["id"] for s in targets],
                           "preview_changed")
            for sn, row in record["expected"].items():
                issues.compare(row["host_id"], devices[sn]["host_id"], "host_changed")
                issues.compare(row["host"], devices[sn]["name"], "host_changed")
                if sn in history:
                    old = history[sn]
                    issues.compare(row["instance"], old["instance"], "instance_replaced")
                    issues.compare(row["id"], old["id"], "device_replaced")
                    issues.compare(row["initial"]["boot_id"], old["end"]["boot_id"], "boot_between_runs")
                history[sn] = row
                filename = record["files"].get(sn, {}).get("filename")
                job = row.get("job_id")
                if job in jobs or filename in files:
                    issues.fail.add("reused_job_or_file")
                if job:
                    jobs.add(job)
                if filename:
                    files.add(filename)
        except (ValueError, TypeError, KeyError, IndexError, AttributeError):
            issues.missing.add("invalid_round")
    issues.require(len(previous_runs) == index["sent"], "dispatch_record_missing")
    return dict(**issues.result(), rounds=reports, plan=index["plan_id"],
                case=cfg.case, candidate=cfg.candidate, performance_budget_s=cfg.max_stall_s,
                scheduled=index["scheduled"], sent=index["sent"], missed=index["missed"])


def markdown(result):
    lines = [f"# STP 自测 · {result['status']}", "",
             f"候选提交 `{result['candidate']}`，计划 {result['plan']}，场景 `{result['case']}`。",
             f"应发 {result['scheduled']}，实发 {result['sent']}，"
             f"迟到漏发 {result['missed']['late']}，忙时跳过 {result['missed']['busy']}，"
             f"停止投放 {result['missed']['stopped']}，未确认发出 {result['missed'].get('unconfirmed', 0)}。", "",
             "| 轮次 | PlanRun | 判定 | 有效重启 | 在线峰值 | 持租约峰值 | 推进峰值 | 投放迟到秒 | 最长查询毫秒 |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for r in result["rounds"]:
        p = r["peaks"]
        lines.append(f"| {r['number']} | {r['run']} | {r['status']} | {r['effective']} | {p['online']} | "
                     f"{p['leased']} | {p['progressing']} | {r['dispatch_late_s']} | {p['max_query_ms']} |")
    for title, key in (("失败", "failures"), ("未验证", "missing")):
        if result[key]:
            lines.extend(["", f"**{title}**　" + "、".join(sorted(result[key]))])
    lines.extend(["", "推进峰值按相邻采样间专项已确认次数增加的设备数统计。轮次 JSON 保存逐次采样、事件与结果摘要。",
                  "租约释放和设备解除回读分列。解除回读为 unverified 时，物理清理效果仍未验证。"])
    if result["performance_budget_s"] is None:
        lines.append("未配置停滞预算，本次性能未验证。")
    for r in result["rounds"]:
        lines.extend(["", f"## 第 {r['number']} 轮", "",
                      "各主机有效重启　" + "、".join(f"{k} {v}" for k, v in sorted(r["by_host"].items())), "",
                      "| 序列号 | Job | 预期 | 尝试 | 补发 | 有效 | 平台 | 结论 |",
                      "| --- | --- | --- | --- | --- | --- | --- | --- |"])
        for d in r["devices"]:
            lines.append(f"| {d['serial']} | {d['job']} | {d['expected'] if d['expected'] is not None else '中止'} "
                         f"| {d['attempts']} | {d['retries']} | {d['effective']} | {d['platform']} | {d['status']} |")
    return "\n".join(lines) + "\n"


def render(output):
    result = summarize(output)
    for name, text in (("report.json", json.dumps(result, sort_keys=True, indent=2, ensure_ascii=False) + "\n"),
                       ("report.md", markdown(result))):
        dest = output / name
        with dest.with_suffix(".new").open("x") as stream:
            stream.write(text)
        dest.with_suffix(".new").replace(dest)
    print(f"{result['status']} scheduled={result['scheduled']} sent={result['sent']} "
          f"failures={len(result['failures'])} missing={len(result['missing'])}")
    return EXIT[result["status"]]
