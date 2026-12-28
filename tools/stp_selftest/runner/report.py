"""Rebuild a verdict from portable evidence only. Previous verdicts are never inputs."""

import hashlib
import json

from .judge import Findings, verdict
from .reclaim import check_reclaim
from .scenario import Mismatch, Scenario
from .timing import measurements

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
    if "config_sha256" in index:
        issues.compare(index["config_sha256"], cfg.fingerprint(), "config_digest")
    if cfg.plan_id is not None:
        issues.compare(index["plan_id"], cfg.plan_id, "reused_plan")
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
            issues.fail.update(result["failures"])
            issues.missing.update(result["missing"])
            if cfg.timing:
                result["clocks"] = measurements(record, result)
            if cfg.case == "abort":
                result["abort"] = abort_totals(result["devices"])
            result["peaks"] = trend(record["samples"])
            result["dispatch_late_s"] = entry.get("dispatch_late_s")
            reports.append(result)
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
    profile = {}
    if cfg.timing:
        profile = dict(profile=cfg.timing.profile, config_sha256=cfg.fingerprint(),
                       budgets=dict(**cfg.timing.model_dump(exclude={"profile"}),
                                    **cfg.model_dump(include={"window_s", "interval_s", "settle_s",
                                                              "poll_s", "max_stall_s"})))
        if cfg.timing.profile == "diagnostic":
            profile["business_status"] = issues.result()["status"]
            profile["recovery_expected"] = True
            observed = any(r["clocks"]["recovery_jobs"] for r in reports)
            profile["recovery_observed"] = observed
            issues.require(observed, "recovery_not_observed")
    return dict(**issues.result(), **profile, rounds=reports, plan=index["plan_id"],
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


def abort_totals(devices):
    def total(values):
        return sum(values) if values and None not in values else None

    counts = {k: total([d["abort"][k] for d in devices]) for k in ("confirmed", "saved", "gap")}
    return dict(**counts, platform=total([d["platform"] for d in devices]))


RELATIONS = {
    "ready_before_request": "请求前已就绪",
    "inflight_ready_before_receipt": "请求前受理，请求与回执间就绪",
    "inflight_ready_after_receipt": "请求前受理，回执后就绪",
    "accepted_during_stop": "请求后、进入收尾前受理",
    "accepted_after_stop": "停止后新受理",
    "dispatch_before_stop_or_uncertain": "停止后受理，无法证明停止后发令",
    "pending": "在途待核实",
    "ignored": "受理后未执行",
    "unknown": "时间关系未验证",
}


def abort_lines(row):
    def show(value):
        return "未知" if value is None else str(value)

    a = row["abort"]
    lines = ["", "### P07 普通中止", "",
             f"有效 {row['effective']}，专项确认 {show(a['confirmed'])}，成功明细 {show(a['saved'])}，"
             f"平台 {show(a['platform'])}，有效减确认 {show(a['gap'])}。",
             "时间均为轮次起点后的秒数。旧样本仅用请求前采样作下界。停止依据该 Job 因中止进入收尾的日志。", "",
             "| 设备 | Job | 请求前采样 | 请求 | 回执 | 控制处理 | 进入收尾 | 有效 | 确认 | 明细 | 差额 |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for d in row["devices"]:
        detail = d["abort"]
        values = [detail[k] for k in ("pre_sample_s", "request_s", "receipt_s", "control_s", "stop_s")]
        values.extend([d["effective"], detail["confirmed"], detail["saved"], detail["gap"]])
        lines.append(f"| {d['serial']} | {d['job']} | " + " | ".join(map(show, values)) + " |")
    lines += ["", "| 设备 | 周期 | 重试序号 | 发令 | 受理 | 启动标识变化 | 就绪 | 首见确认 | 已保存 | 时间关系 |",
              "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for d in row["devices"]:
        for cmd in d["abort"]["attempts"]:
            values = [cmd["sent_s"], *(cmd["times_s"].get(k) for k in ("accepted", "changed", "ready")),
                      cmd["first_confirm_s"], {True: "是", False: "否", None: "未知"}[cmd["saved"]]]
            lines.append(f"| {d['serial']} | {cmd['cycle']} | {cmd['retry']} | "
                         + " | ".join(map(show, values)) + f" | {RELATIONS[cmd['relation']]} |")
    return lines


def markdown(result):
    label = "候选标识" if "profile" in result else "候选提交"
    lines = [f"# STP 自测 · {result['status']}", "",
             f"{label} `{result['candidate']}`，计划 {result['plan']}，场景 `{result['case']}`。",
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
    if "profile" in result:
        b = result["budgets"]
        window = f"{b['window_s']:g} 秒" if b["window_s"] else "无"
        lines.extend(["", "## 时间设置", "",
                      f"分组 `{result['profile']}`，配置 SHA-256 `{result['config_sha256']}`。",
                      f"计划巡检 {b['patrol_interval_s']} 秒，重启间等待 {b['wait_s']} 秒，"
                      f"重启确认 {b['confirm_timeout_s']} 秒，查询间隔 {b['poll_s']} 秒，"
                      f"投放间隔 {b['interval_s']} 秒，故障窗口 {window}，"
                      f"最长停滞 {b['max_stall_s']} 秒，收尾上限 {b['settle_s']} 秒。"])
        if result["profile"] == "diagnostic":
            lines.append(f"业务结果 {result['business_status']}。诊断预期为同一 Job 出现停滞、409、同步与恢复裁决。"
                         + ("已观测到完整链路。" if result["recovery_observed"] else "未观测到完整链路，复现未验证。"))
        lines.extend(["", "各列耗时以秒计。首次就绪和首次确认取各设备最大值，心跳只统计采样可见的巡检时间戳。",
                      "", "| 轮次 | 首次就绪 | 首次确认 | 最长巡检间隔 | 单步记录最大值 | 派发至终态 | 终态至归还 | 整轮 | 恢复 Job |",
                      "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"])
        for r in result["rounds"]:
            clocks = r["clocks"]
            fields = ("first_ready_max_s", "first_confirm_max_s", "patrol_gap_max_s", "step_trace_max_s",
                      "terminal_s", "return_after_terminal_s", "round_s")
            values = " | ".join(f"{clocks[k]:.4f}" if clocks[k] is not None else "未知" for k in fields)
            jobs = "、".join(map(str, clocks["recovery_jobs"])) or "未观测"
            lines.append(f"| {r['number']} | {values} | {jobs} |")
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
        if "abort" in r:
            lines.extend(abort_lines(r))
        lines.extend(diagnostic_lines(r["evidence"]))
    if "reclaim" in result:
        follow = result["reclaim"]
        lines += ["", "## 原设备再认领", "", f"后续 PlanRun {follow['run']}，再认领判定 {follow['status']}。"]
        lines.extend(f"- {d['serial']} · Job {d['previous_job']} → {d['job']}" for d in follow["devices"])
    elif result["case"] == "abort":
        lines += ["", "未指定再认领证据，本报告不判定下一次认领。"]
    return "\n".join(lines) + "\n"


def combine(*results):
    issues = Findings()
    for item in results:
        issues.fail.update(item["failures"])
        issues.missing.update(item["missing"])
    return issues.result()


def paired(output, reclaim):
    issues = Findings()
    devices, follow = [], None
    try:
        if reclaim.resolve() != reclaim.absolute():
            raise ValueError("indirect_archive")
        follow = summarize(reclaim)
        issues.fail.update(follow["failures"])
        issues.missing.update(follow["missing"])
        devices = check_reclaim(output, reclaim, issues)
    except Mismatch as exc:
        issues.fail.add(str(exc))
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError):
        issues.missing.add("reclaim_evidence")
    rounds = follow["rounds"] if follow else []
    return dict(**issues.result(), devices=devices, run=rounds[0]["run"] if len(rounds) == 1 else None)


def render(output, supplement=None, *, reclaim=None):
    result = summarize(output, supplement)
    if reclaim is not None:
        result["reclaim"] = paired(output, reclaim)
        result.update(combine(result, result["reclaim"]))
    for name, text in (("report.json", json.dumps(result, sort_keys=True, indent=2, ensure_ascii=False) + "\n"),
                       ("report.md", markdown(result))):
        dest = output / name
        with dest.with_suffix(".new").open("x") as stream:
            stream.write(text)
        dest.with_suffix(".new").replace(dest)
    print(f"{result['status']} scheduled={result['scheduled']} sent={result['sent']} "
          f"failures={len(result['failures'])} missing={len(result['missing'])}")
    return EXIT[result["status"]]
