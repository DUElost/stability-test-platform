# STP 自测环境 U3

[父项 #4525](https://github.com/DUElost/stability-test-platform/issues/4525) · [环境定义 #4546](https://github.com/DUElost/stability-test-platform/issues/4546) · [U1 #4549](https://github.com/DUElost/stability-test-platform/pull/4549) · [U2 #4554](https://github.com/DUElost/stability-test-platform/pull/4554)

本目录提供独立的 Compose 环境。一个候选后端运行真实 APScheduler、SAQ 和 Socket.IO，使用本轮 PostgreSQL 与 Redis。每台逻辑主机有独立的 Python Agent 和回环虚拟 ADB。没有前端、宿主端口、源码挂载、站点配置、热加载或 Docker 管理套接字。U4 从环境内调用用户 API，U5 另行安排现场窗口。

## 本地复验

在仓库根目录用普通用户执行。准备和校验只调用 Compose 的配置解析，不创建网络、容器、镜像或 Docker 卷。需要 Linux、项目虚拟环境、Docker Compose V2 和完整 Git 历史。若本地缺少两个未合入的候选提交，先取回对应 PR 的 head 并核实与 [bundle.py](bundle.py) 中的提交一致。

```bash
git fetch origin refs/pull/4549/head refs/pull/4554/head
RUN="$(mktemp -d)/run"
./scripts/project_python.sh -m deploy.stp-selftest.lab prepare "$RUN"
./scripts/project_python.sh -m deploy.stp-selftest.lab validate "$RUN"
./scripts/project_python.sh scripts/run_pytest.py tests/test_stp_selftest_compose.py -q
./scripts/project_python.sh -m deploy.stp-selftest.proof "$RUN"
```

`prepare` 只接受新的绝对目录，拒绝符号链接路径。默认按生产模板选版。需要显式选择隔离候选的巡检或收尾版本时，用 `--selection` 传入包名到版本的 JSON 映射，例如 [p07-abort.json](selections/p07-abort.json)（巡检 `1.0.2`、收尾 `1.0.1`）：

```bash
./scripts/project_python.sh -m deploy.stp-selftest.lab prepare "$RUN" \
  --selection deploy/stp-selftest/selections/p07-abort.json
```

选择只作用于本轮候选：模板副本按选定版本更新，生产模板、已发布包和清单历史条目保持不变。旧版只从内容寻址的历史 Git 树重建，且重建摘要必须等于清单登记；未登记、已退役、来源不可核验或内容摘要不符都在准备阶段明确拒绝，不会静默换版或回退。候选后端与脚本来自 Git HEAD。若 HEAD 还没有 U1，组装器只在原文件没有分歧时引入 U1 的两个身份模块。U2 从固定提交导出，合入后使用 HEAD 的实现。镜像输入只收集受控文件。`versions.json` 记录基础提交 `base`、候选指纹 `candidate`、显式选择 `selection`、解析结果 `selected` 以及模板、清单、目录和 10 个脚本包的完整 SHA-256。候选指纹是基础提交、身份模块、固定选择、模板和包摘要的规范化摘要前缀，供 U4 建单、复用、报告与离线复判识别；复用旧计划时 U4 继续按模板步骤版本核对。U2 的打包器重建开关机模板和归还检查的 10 个包，包括历史 `teardown_network@1.0.0`。摘要不符时拒绝继续。后端依赖使用 `backend/requirements.lock`，Agent 在独立虚拟环境中覆盖其要求的 pydantic-settings 并补充 websocket-client，见 [agent-extra.txt](agent-extra.txt)。

`proof` 另需支持 Bubblewrap 的私有网络和 PID 命名空间、系统 PostgreSQL 17、Redis、adb 34.0.5-debian，以及可用的两个哈希固定的 Python wheel。可用 `PIP_NO_INDEX=1` 和 `PIP_FIND_LINKS` 指向离线 wheel 目录。验证过程使用新建的临时数据库、临时存储、合成的 /dev 和单独的账号。隔离失败时退出。程序在同一沙箱内使用回环端口 5037–5041 区分五个模拟器，按真实上报核对主机、设备和进程。只在沙箱中跳过容器网卡入口，网卡与路由由单测覆盖。Compose 内每台主机固定使用自己的 5037。

**验证范围。** 本地通过三档 `docker compose config`、空库升级与二次启动、账号登录、真实 Agent 发现、H01 保留、5 主机 50 设备连续 3 轮心跳、空闲 H03 Agent 重启和单独更换模拟器。`evidence/proof.jsonl` 记录各阶段。实际 Docker 网桥、宿主规则、挂载与 cgroup、正式计划执行、租约归还和容量均留待 U5。根目录的临时复验目录由复验者归档后销毁，其中 `private/` 不交付。

## 主机和存储契约

[清单模板](inventory.json) 维护两个独立的私有 /24 和五个地址偏移。生成器在首档也校验全表。地址不得与现有路由、Docker 网络或场地地址重叠。变更模板后另建运行目录。预演机与控制平面的地址只用于离线比对和启动前核对本机角色，不写入镜像、容器环境或探测目标。

| 产物 | 用法 |
| --- | --- |
| `run.json` | 随机项目名、运行根、属主、镜像标签和输入摘要。运行目录为 0700。 |
| `1x1.json`、`1x10.json`、`5x10.json` | U4 读取 `hosts[]` 的逻辑名、服务名、固定 IPv4、HOST_ID、卷键和设备画像。IP 用连字符替换点得到 HOST_ID，原地址用于 `STP_AGENT_REPORT_IP`。序列号如 `P1H03D07`。 |
| `<阶段>.compose.json` | 对应 Compose 定义。`1x1` 切换到 `1x10` 时只重建 H01 的模拟主机容器，沿用原卷并开启新的事件目录。`1x10` 扩至 `5x10` 时 H01 服务定义逐项不变，禁止自动重建。 |
| `state/h01` 至 `state/h05` | 每主机的 `/state`，含安装状态、SQLite、本地日志、工具和固件缓存、检查点。临时目录为每个容器独占的 tmpfs。虚拟设备状态由常驻模拟器持有。 |
| `state/control`、`state/logs` | 独立共享卷。前者对应 `STP_CONTROL_PLANE_STORAGE_ROOT` 和 `STP_NFS_ROOT`，后者对应 Agent 的 `STP_AEE_NFS_ROOT`。现有 pipeline_engine 将控制面根传入专项子进程的历史变量 `STP_AEE_NFS_ROOT`，开关机结果写在控制面根下。包源 `/opt/stp/packages` 随镜像只读提供。 |
| `evidence/` | `versions.json`、`images.json`、每次准入快照、`events-hXX/<实例目录>/events.jsonl`。归档要保留同一主机的所有实例。不得把 `private/`、数据库或服务环境转储混入报告。 |

初始化执行 Alembic 到 head、现有首管理员引导和脚本目录同步。程序校验迁移生成的 `power-cycle` 专项，在 `stp-p1` 项目登记合成 Product 和 Model 映射。存在异主映射、错误口令或包摘要不一致时失败。主机和设备由真实心跳写入，不预造任务、租约或结果。

## U5 现场步骤

**以下操作会改变测试主机，必须等 Owner 安排的 U5 窗口。** 现场执行者先记录变更前基线，再按下表逐步复核。现场命令只使用本机 Linux Docker 引擎。不得在控制平面、生产存储或现有预演目录执行。使用支持 internal 隔离网桥、无地址桥和 cgroup v2 的引擎。不得绕过检查为 Agent 添加 NET_ADMIN、选源路由、USB 或 host 网络。

1. 现场执行者准备独立的、总容量不超过 36 GiB 的空 ext4 或 XFS 挂载点。可用独立限容逻辑卷，必须确认不属于预演或生产。`RUN` 是该挂载点下的新目录。`findmnt -T` 和 `df -B1` 核对来源、容量与剩余空间。命名卷通过 local 驱动绑定该文件系统。单独的命名卷没有容量上限。其他子目录、嵌套挂载、重定向或剩余空间低于 1 GiB 时停止投放。镜像和引擎构建缓存另计，开窗前必须核对引擎盘余量。
2. 操作者把 `REHEARSAL_IP`、`CONTROL_IP` 设置为当前确认的预演机、控制平面 IPv4。启动检查要求前者在本机网卡上、后者不在。执行 `prepare`、`validate`、`build`，先核对 `evidence/versions.json` 和 `evidence/images.json`。`build` 拉取固定摘要的 PostgreSQL、Redis 和 Python 基础镜像，记录实际镜像 ID。运行期禁止拉取、重建或换标签。
3. 操作者在本轮独立的 shell 中运行以下命令。启动器先创建停止态容器，复核标签、网络、挂载、镜像、端口与限额，再启动并在容器健康后最多等待 65 秒让新启 Agent 完成首轮主机心跳与设备上报；网络隔离探针、宿主/虚拟设备校验、外来主机或设备、超时以及独立的 `check` 命令均保持零重试立即失败。启动或检查失败后可能留下已创建或已运行的资源，按照退出步骤处理，不得忽略非零返回码。

```bash
p1_lab() { ./scripts/project_python.sh -m deploy.stp-selftest.lab "$@"; }
p1_lab prepare "$RUN"
p1_lab validate "$RUN" --rehearsal-ip "$REHEARSAL_IP" --control-ip "$CONTROL_IP"
p1_lab build "$RUN"
STAGE=1x1
p1_lab start "$RUN" --stage "$STAGE" --rehearsal-ip "$REHEARSAL_IP" --control-ip "$CONTROL_IP"
p1_lab check "$RUN" --stage "$STAGE"
```

4. 先完成当前阶段的 U5 验收。停止投放并等待收尾、归还和证据落盘，再按顺序将 `STAGE` 改为 `1x10` 和 `5x10`，只重复 `start` 和 `check`。扩大前必须冻结投放频率、期限、故障窗口及阈值。不得通过缩容隐藏额外设备。
5. 五主机上限合计为 4 个逻辑 CPU 和 12 GiB 内存，包含后端、数据库和缓存。每个容器最多 256 个进程，禁止交换，JSON 日志每个容器 3 × 8 MiB，8 个服务合计约 192 MiB。容器根只读，临时写入计入内存。`check` 比较 Docker 声明与容器内 `cpu.max`、`memory.max`、`memory.swap.max`、`pids.max`，核对桥无 IPv4、实际地址和服务健康。现场执行者按阶段记录 `docker stats --no-stream` 的本项目数据、`df`、`memory.events` 和 `cpu.stat` 的变化。配置预算不能作为容量结论。

| 复核时点 | 观察及恢复范围 |
| --- | --- |
| 引擎启用前后 | 记录 `ip -4 route show table all`、`ip rule`、`net.ipv4.ip_forward`、转发默认策略、nftables 或 iptables 的过滤与 NAT 链差异。Docker 可能新增默认桥、连接路由、转发开关、FORWARD 策略和 DOCKER 系列规则。现场负责人按既有基线另核 V2 进程、监听和宿主 ADB 归属及设备摘要。原始清单只保留在授权现场。 |
| 创建网桥与启动后 | 比较两条 internal 桥、veth、连接路由、隔离和转发规则。确认没有端口映射、默认出口或宿主桥地址。受控探针在无外部路由时仅对 TEST-NET 的 5037、4222、9000、19000 要求网络不可达，对其他测试主机的 5037 要求拒绝连接。任何可达、超时或身份不清都不能放行。探针不连接宿主、V2 或生产服务。 |
| 停止与清理后 | 对比基线，确认本项目的容器、桥、路由和过滤规则退出，原有 V2、宿主监听和 ADB 归属保持。若引擎启用改变宿主全局设置，由现场负责人核对其他消费者后仅恢复已确认属于本轮的差异。不得自动停共享引擎、清空防火墙或全量回灌旧规则。 |

## U4 接入和退出

- U4 在业务网内使用 `http://server:8000`，从 `POST /api/v1/auth/token` 以表单登录，`Origin` 与该地址相同。用户名 `p1-runner`，口令来自本轮 `private/admin`，只在授权进程内读取。后续请求使用 Bearer 认证。现场可通过 `docker compose exec -T server` 执行客户端。不得发布宿主端口，也不得向 Agent 下发测试账号或数据库凭据。
- `check` 退出 0 且 JSON 中 `permit=true` 才允许新投放。U4 按清单关联 `owners`、`hosts` 和 `devices`，固定每台主机的 `instance`。使用 `owners.H03.directory` 作为 U2 控制目录，经同一容器调用 `python -m tools.stp_selftest control --run-dir "$DIR" --instance "$INSTANCE" ignore-reboot P1H03D07`，恢复用 `allow-reboot`。事件序列按主机与实例分组。使用新的 boot_id 和 ready 配对计数。
- U2 常驻 guard 会在模拟器丢失、端口接管、清单不符或覆盖缺口时退出。监督进程输出 `admission_stopped`，终止 Agent 并退出。U4 对非零返回、超时、断流、实例变化或资源越界必须立即停止新投放，保存故障窗口及证据。`check` 只用于准入，运行中已知的重启过渡由 guard 监视。实例变化需要另开事件窗口并重新准入。
- 空闲维护时在主机容器调用 `python -m lab.host restart-agent`，只重启 Agent。`restart-adb` 会暂挂 Agent 进程组、替换模拟器与 guard，随后恢复原 Agent，设备状态重新初始化。返回是请求已送达。操作后必须确认 `check` 中相应的进程或实例变化，核对心跳并重新准入。禁止在活跃任务上做该维护。

```bash
PROJECT="$(./scripts/project_python.sh -c 'import json,sys; print(json.load(open(sys.argv[1]))["project"])' "$RUN/run.json")"
docker compose --env-file /dev/null -p "$PROJECT" -f "$RUN/$STAGE.compose.json" exec -T h03 python -m lab.host restart-agent
p1_lab stop "$RUN"
p1_lab clean "$RUN" --project "$PROJECT"
```

`stop` 按 Agent、后端、Redis 和 PostgreSQL 的顺序停止，保留状态。`clean` 校验项目名、独立运行标签、资源名称、挂载位置和专用目录，只删除命中的容器、桥、命名卷、私有状态与临时凭据。控制面结果与日志移动到 `evidence/control` 和 `evidence/logs`。存在外来端点、目录或证据重名时停止清理。关闭标识禁止复用旧运行目录。已下载镜像、构建缓存、候选输入和版本清单保留，现场负责人按保留策略另行处理。禁止全局 prune、跨项目清理或删除预演卷。
