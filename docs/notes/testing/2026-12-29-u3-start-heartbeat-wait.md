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
   - 仅当 `reconcile()` 抛出 `ValueError` 且 `awaiting_first_heartbeat(manifest, observed, owners)` 为真、且单调时钟未超 65 秒时才按 2 秒步长重试。
   - `awaiting_first_heartbeat` 仅在满足以下全部前置条件时放行等待：观测主机集合为清单子集、已报主机 IP/地址一致、新心跳后的主机处于 `ONLINE`、本地虚拟 ADB 清单与清单一致、观测设备集合为目标设备子集且已 `device` 态设备的 `(host, model, product)` 均匹配，且仍缺少主机注册、新启后的首轮心跳（`beat < owner["since"]`）或目标设备未报齐。
   - 外来主机、错误 IP/地址、已心跳但非 `ONLINE` 主机、外来设备、设备错绑主机/型号、本地虚拟设备清单不符、健康后心跳陈旧以及超时均保持零重试或到期立即失败（fail-closed）。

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
  结果：81 passed。新增单测覆盖：`start` 在空主机、`1x1→1x10` 旧心跳（`beat < since`）、缺设备三阶段依次重试后收敛返回 `permit=True`；超时按步长退出并抛出原异常；8 类非瞬时错误（`probe` 失败、外来主机、错误 IP、`RETIRED` 主机、外来设备、错绑主机、虚拟设备不符、启动后心跳陈旧）均零重试立即失败；独立 `check` 零重试；`operate()` 仅对 `start` 传 `65`、对 `check` 传 `0`。
- 静态与门禁检查：
  - `./scripts/project_python.sh -B tools/dev/check-internal-ip-leak.py --check`：通过（5125 个文件无真实内网主机地址）。
  - `./scripts/project_python.sh -B scripts/run_gates.py check:quick`：19 gates 全部通过（`schema-at-head` 因未配置 `DATABASE_URL` WARN 跳过，其余 18 项实跑绿）。
  - `git diff --check`：通过（零空白/格式问题）。

本次为离线单测与门禁验证，未在预演机实际执行 `lab start`；真机/Docker 引擎侧的 `start` 实测留待后续 U5 补验窗口复核。

## Revisit

若后续 U3 调整容器 CPU 限额导致多主机并发启动时首轮心跳稳定超过 65 秒，或 `reconcile()` 新增主机/设备准入条件，需同步审视 `START_WAIT_TIMEOUT` 与 `awaiting_first_heartbeat` 谓词，确保不会把新违例误归为瞬时等待。
