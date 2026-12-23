"""Run only against an admitted U3 project. Offline commands never import STP."""

import argparse
import fcntl
import json
import os
import sys
from pathlib import Path

from .campaign import campaign
from .environment import HERE, Compose
from .proof import sandbox
from .report import render
from .scenario import Mismatch, Scenario


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    descriptions = {
        "proof": "在私有网络中用临时数据库联调，退出后保留报告",
        "run": "向通过 U3 准入的运行环境投放真实任务",
        "status": "从报告目录读取各轮进度",
        "stop": "停止新投放，等待在途任务收尾",
        "replay": "仅用既有证据重建报告",
    }
    for action, description in descriptions.items():
        sub = commands.add_parser(action, help=description, description=description)
        if action in ("proof", "run"):
            if action == "proof":
                sub.add_argument("--then", type=Path, action="append", default=[], help="前一场景通过后复用同一计划")
                sub.add_argument("--reclaim", type=Path, help="P07 归还后独立验证同池再认领，传入单轮正常场景")
            sub.add_argument("config", type=Path)
            sub.add_argument("lab", type=Path)
            sub.add_argument("--u3", type=Path, default=HERE.parents[2], help="已核验的 U3 仓库根目录")
        if action == "replay":
            sub.add_argument("--diagnostics", type=Path, help="仅对旧版轮次补充同摘要的脱敏取证 JSON")
            sub.add_argument("--reclaim", type=Path, help="核对 P07 后的同池再认领证据目录")
        sub.add_argument("output", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    output = args.output.absolute()
    if output.resolve() != output:
        raise ValueError("unsafe_path")
    if args.action in ("proof", "run"):
        config = Scenario.model_validate_json(args.config.read_bytes())
        if config.timing is None:
            raise Mismatch("missing_timing")
        root = args.lab.absolute()
        if output.is_relative_to(root) and output.parent != root / "evidence":
            raise ValueError("use_evidence_or_external_directory")
        output.mkdir(mode=0o700)
        if args.action == "proof":
            return sandbox(args.u3, root, [args.config, *args.then], output, reclaim=args.reclaim)
        with (root / "run.json").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return campaign(Compose(root, config.stage, args.u3), config, output)
    if args.action == "replay":
        extra = None
        if args.diagnostics:
            path = args.diagnostics.absolute()
            # An unreadable optional source must not short-circuit proven business failures.
            try:
                if path.resolve() != path or not path.is_file() or path.stat().st_size > 1024 * 1024:
                    raise ValueError("invalid_diagnostics")
                extra = json.loads(path.read_bytes())
                if not isinstance(extra, dict):
                    extra = {}
            except (OSError, ValueError, RecursionError):
                extra = {}
        return render(output, extra, reclaim=args.reclaim)
    index = json.loads((output / "index.json").read_text())
    if args.action == "stop":
        (output / "STOP").touch()
        return 0
    in_flight = 0
    for entry in index["rounds"]:
        path = output / f"round-{entry['number']:05d}.json"
        if path.exists():
            data = json.loads(path.read_bytes())
            in_flight += int("run_id" in data and "run_id" not in entry)
            sample = (data.get("samples") or [{}])[-1]
            print(json.dumps(dict(number=entry["number"], run=data.get("run_id"),
                                  **{k: sample.get(k) for k in ("status", "online", "leased", "progressing")})))
    index["sent"] += in_flight
    print(json.dumps({k: index[k] for k in ("scheduled", "sent", "missed", "complete")}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Mismatch as exc:
        print("FAIL", exc, file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        print("UNVERIFIED", type(exc).__name__, file=sys.stderr)
        sys.exit(2)
