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


def summarize(directory, supplement=None):
    index = json.loads((directory / "index.json").read_bytes())
    cfg = Scenario.model_validate(index["config"])
    pools, devices = cfg.resolve(index["manifest"], index["versions"])
    issues = Findings()
    reports = []
    supplemented = False
    if supplement is not None and not supplement.get("round_sha256"):
        issues.missing.add("invalid_diagnostics")
        supplement = None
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
        digest = hashlib.sha256(raw).hexdigest()
        issues.require(digest == entry.get("sha256"), "round_digest")
        try:
            record = json.loads(raw)
            issues.fail.update(record.get("failures", []))
            if "audit_schema" in entry or "audit_schema" in record:
                if entry.get("audit_schema") != 1 or record.get("audit_schema") != 1:
                    issues.missing.add("audit_schema")
            extra = None
            if supplement is not None and digest == entry.get("sha256") == supplement.get("round_sha256"):
                extra = supplement
                supplemented = True
            issues.compare(record.get("number"), number, "round_identity")
            result = verdict(cfg, record, project=index["manifest"]["project"], supplement=extra)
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
    if supplement is not None and not supplemented:
        issues.fail.add("foreign_diagnostics")
    return dict(**issues.result(), rounds=reports, plan=index["plan_id"],
                case=cfg.case, candidate=cfg.candidate, performance_budget_s=cfg.max_stall_s,
                scheduled=index["scheduled"], sent=index["sent"], missed=index["missed"])


def diagnostic_lines(evidence):
    lines = []
    for job in evidence["jobs"]:
        events = job["events"]
        if job["status"] == "COMPLETED" and not job["gaps"] and not job["failures"] and all(
                e["kind"] == "job_terminalized" for e in events):
            continue
        chain = "、".join(e["kind"] for e in events) or "无事件"
        lines.append(f"- {job['serial']} · Job {job['job']} · {job['status']} · {chain}。"
                     f"终态审计 {job['terminal_count']} 条，释放 {job['released']}，转欠账 {job['debt']}，"
                     f"当前无活动租约 {job['no_active_lease']}。"
                     f"终态前因 {job['prior'] or '未知'}，终态原因 {job['terminal_reason'] or '未知'}，"
                     f"中止来源 {job['source'] or '未知'}，恢复裁决 {', '.join(job['actions']) or '未观测'}。"
                     + ("冲突 " + "、".join(job["failures"]) + "。" if job["failures"] else "")
                     + ("缺证 " + "、".join(job["gaps"]) if job["gaps"] else ""))
    for row in evidence["unassigned"]:
        e = row["event"]
        lines.append(f"- {row['host']} 解包错误 {e['tool']}@{e['version']} errno={e['errno']}，没有 Job 归属。")
    if not lines:
        return []
    request = evidence["request"].get("elapsed_s")
    receipt = evidence["receipt_s"]
    if request is not None or receipt is not None:
        lines.insert(0, f"- 普通中止请求 {request if request is not None else '未知'} 秒，"
                        f"收到回执 {receipt if receipt is not None else '未知'} 秒，均相对轮次开始。")
    return ["", "### 逐 Job 异常证据", "", *lines]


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
        lines.extend(diagnostic_lines(r["evidence"]))
    return "\n".join(lines) + "\n"


def render(output, supplement=None):
    result = summarize(output, supplement)
    for name, text in (("report.json", json.dumps(result, sort_keys=True, indent=2, ensure_ascii=False) + "\n"),
                       ("report.md", markdown(result))):
        dest = output / name
        with dest.with_suffix(".new").open("x") as stream:
            stream.write(text)
        dest.with_suffix(".new").replace(dest)
    print(f"{result['status']} scheduled={result['scheduled']} sent={result['sent']} "
          f"failures={len(result['failures'])} missing={len(result['missing'])}")
    return EXIT[result["status"]]
