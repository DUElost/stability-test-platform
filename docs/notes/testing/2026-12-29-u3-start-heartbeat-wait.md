# U3 `lab start` 启动后等待 Agent 首轮心跳收敛

Status: implemented
Class: testing

[总方案 #4525](https://github.com/DUElost/stability-test-platform/issues/4525) · [环境定义 #4546](https://github.com/DUElost/stability-test-platform/issues/4546) · [现场验收 #4548](https://github.com/DUElost/stability-test-platform/issues/4548) · [独立复核结论](https://github.com/DUElost/stability-test-platform/issues/4548#issuecomment-8176907459) · [U3 说明](../../../deploy/stp-selftest/README.md#u5-现场步骤)

## Decision

在 U5（`#4548`）预演机现场执行 `1x1`、`1x10` 与 `5x10` 三次 `lab start` 时，`docker compose up --wait` 在容器健康检查通过后立即返回，而新启主机容器内的 Python Agent 首次向后端上报主机心跳与虚拟设备清单滞后约 7 秒。`deploy/stp-selftest/engine.py` 原先在 `start` 尾部仅调用一次零重试的 `check()`，导致三次 `start` 均确定性命中 `host inventory mismatch` 或 `device assignment mismatch` 非零退出（而紧随其后的独立 `lab check` 均返回 `permit=true`）。

本次仅修改 U3 准入引擎、说明与单测，不改变隔离边界、容器资源限额或产品代码：

1. **仅在 `start` 路径增加有界首心跳等待（`engine.py`）**：
   - 常量 `START_WAIT_TIMEOUT = 65`（对齐 `exercise.py` 沙箱 65 秒上限）、`START_WAIT_POLL = 2`。
   - `operate()` 仅在 `args.action == "start"` 时向 `check()` 传入 `START_WAIT_TIMEOUT`；独立的 `args.action == "check"`（含 U4 `Compose.__init__` 准入复核）保持 `wait_s=0`，零重试立即失败。
2. **仅对确认属于首轮注册未就绪的 `reconcile` 异常重试（`awaiting_first_heartbeat`）**：
   - `lab.server probe` 与每台主机的 `lab.host check` 均不捕获异常，网络隔离失败、端口探测失败或容器异常立即终止。
   - 每次迭代统一采样单次 `stamp = now()` 并传入 `reconcile(..., stamp)` 与 `awaiting_first_heartbeat(..., stamp)`；仅当 `reconcile()` 抛出 `ValueError` 且 `awaiting_first_heartbeat(...)` 为真、且单调时钟未超 65 秒时才按 2 秒步长重试。
   - `awaiting_first_heartbeat` 先校验全部已观测实体，再判断是否仍有待注册项（不在设备与新鲜度校验前提前返回 `True`）：要求观测主机无重复且为清单子集、本地虚拟 ADB 清单与清单一致、已报主机 IP/地址一致、已发新心跳（`beat >= owner["since"]`）的主机处于 `ONLINE` 且满足 `0 <= now - beat <= 120`、全部观测设备序列号为目标子集且 `state == "device"` 设备的 `(host, model, product)` 完全匹配（非 `device` 态非空字段不冲突），全部通过后仅在仍缺主机注册、新启首轮心跳（`beat < owner["since"]`）或目标设备未报齐时返回 `True`。
   - 外来主机、重复主机 ID、错误 IP/地址、已心跳但非 `ONLINE` 主机、启动后心跳陈旧或时钟超前、外来设备（含 `offline` 态与瞬时出现）、设备错绑主机/型号/product、本地虚拟设备清单不符以及超时均保持零重试或到期立即失败（fail-closed）。

## Alternatives

- **在 `check()` 中对任意 `ValueError` 统一重试**：会掩盖或延迟暴露外来主机、设备错绑、虚拟设备不符和错误 IP 等明确违例，违背 U3 fail-closed 原则，因此改为显式谓词 `awaiting_first_heartbeat` 仅放行初始注册未完成状态。
- **把 Agent 首心跳写入容器 Compose healthcheck**：会耦合容器健康探针与控制面网络/数据库状态，且难以区分 `1x1 → 1x10` 重建 H01 后的新进程心跳与全量设备对齐；在 `engine.py` 宿主侧沿既有 `reconcile` 口径有界等待更清晰且不扩大容器权限。
- **修改独立 `lab check` 也进行等待**：U4 每次投放前调用 `check` 做即时准入复核，异常时必须立即拒投而非静默等待，因此独立 `check` 必须维持零重试。

## Verification

- 目标 pytest（cgroup 内存限额 6 GiB、禁 swap）：
  ```bash
  ./scripts/project_python.sh -B scripts/run_pytest.py \
    tests/test_stp_selftest_compose.py tests/test_stp_selftest_candidate.py \
    tests/test_virtual_adb.py tests/test_inner_import_ratchet.py \
    -q -p no:cacheprovider --tb=short
  ```
  结果：98 passed。新增单测覆盖：`1x1` 三阶段首心跳收敛与 `5x10` 扩容部分主机/设备收敛；超时按步长退出并抛出原异常；13 类单主机非瞬时错误（`probe`、外来主机、错误 `address`/`ip`、`RETIRED` 主机、外来设备含 `offline` 态、错绑 `host`/`model`/`product`、虚拟设备不符、启动后陈旧心跳与时钟超前）零重试失败；11 类 `5x10` 部分主机上报及 `1x10` 旧心跳/部分设备上报叠加外来设备、瞬时外来设备、错绑设备、H01 陈旧心跳与时钟超前零重试失败；独立 `check` 零重试；`operate()` 仅对 `start` 传 `65`、对 `check` 传 `0`。可逆变异自证：`M2b`（删外来设备集合校验，7 failed）、`M4`（删错绑设备校验，4 failed）、删启动后新鲜度校验（2 failed）、恢复 `pending_host` 提前返回（7 failed）均红灯拦截。
- 静态与门禁检查：
  - `./scripts/project_python.sh -B tools/dev/check-internal-ip-leak.py --check`：通过（5125 个文件无真实内网主机地址）。
  - `./scripts/project_python.sh -B scripts/run_gates.py check:quick`：19 gates 全部通过（`schema-at-head` 因未配置 `DATABASE_URL` WARN 跳过，其余 18 项实跑绿）。
  - `git diff --check`：通过（零空白/格式问题）。

本次为离线单测与门禁验证，未在预演机实际执行 `lab start`；真机/Docker 引擎侧的 `start` 实测留待后续 U5 补验窗口复核。

## Revisit

若后续 U3 调整容器 CPU 限额导致多主机并发启动时首轮心跳稳定超过 65 秒，或 `reconcile()` 新增主机/设备准入条件，需同步审视 `START_WAIT_TIMEOUT` 与 `awaiting_first_heartbeat` 谓词，确保不会把新违例误归为瞬时等待。
