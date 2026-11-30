# 2026-11-30 本机 ChatGPT 桌面端「正在创建聊天」永不完成 复盘

> **状态**：已恢复。新会话可正常创建并落盘（`01a22bdf-7964` @ 17:53:15，`thread/start` ×3 全部 `errorCode=null`）。
> **影响范围**：仅本机 `debian13` 桌面端（`chatgpt` 26.1120.50957）的新建会话与输入框模型选择器；控制面、Agent fleet、CI、平台数据库全程未涉及，无任何生产写入。
> **关联**：本文是工作站侧事故记录，不对应平台 issue。触发窗口为今日 09:45–09:47 的 `apt upgrade`（`chatgpt 26.1111.21308 → 26.1120.50957`）。

---

## 1. 一分钟快速定位信号（遇到「新建会话长时间无响应 / 一直正在创建聊天 / 模型选择器一直转圈」先查这里）

本机桌面端把会话状态写在两处：渲染层档案 `~/.config/Codex`，以及 `CODEX_HOME`（默认 `~/.codex`）下的应用状态库。判据按顺序取：

1. 看 UI 是否真的发出了创建请求。桌面端 app-server 日志库 `~/.codex/logs_2.sqlite` 的 `logs` 表按 `ts`（unix 秒）记录：

   ```bash
   sqlite3 -readonly ~/.codex/logs_2.sqlite "
     select datetime(ts,'unixepoch','localtime'),level,target,substr(feedback_log_body,1,200)
     from logs where feedback_log_body like '%rpc.method=\"thread/start\"%'
     order by id desc limit 10;"
   ```

   出现 `app_server.client_name="Codex Desktop"` 的 `thread/start` 即请求已发出；**完全没有**该行，说明卡在 UI 上游，不是后端问题。

2. 看线程有没有落盘。这是本事故最可靠的判据：`thread/start` 返回成功，但 `state_5.sqlite` 里**没有对应线程行**、`sessions/` 下**没有对应 rollout 文件**，即为同一故障。

   ```bash
   sqlite3 -readonly ~/.codex/state_5.sqlite "select count(*) from threads;"
   find ~/.codex/sessions -name 'rollout-*.jsonl' -newermt '-15 minutes'
   ```

3. 看孤儿线程回收。故障时会出现成对的：

   ```
   app-server event: thread/started      targeted_connections=0
   thread <id> has no subscribers and is idle; shutting down
   app-server event: thread/closed        targeted_connections=0
   ```

4. 排除环境因素（本机常年走 `127.0.0.1:7890` 的 clash-meta，且系统 DNS 对 `chatgpt.com` 系域名是污染的）。用应用自身凭据做只读探测，三条都应在 1.5s 内返回 2xx/4xx：

   ```bash
   TOK=$(python3 -c "import json,os;print(json.load(open(os.path.expanduser('~/.codex/auth.json')))['tokens']['access_token'])")
   for u in /backend-api/me /backend-api/codex/models /backend-api/conversations; do
     printf '%-34s ' "$u"; curl -sS -x http://127.0.0.1:7890 -H "Authorization: Bearer $TOK" \
       -o /dev/null -m 15 -w 'http=%{http_code} total=%{time_total}s\n' "https://chatgpt.com$u"; done
   ```

   这一步为正常，即可判定与代理、出口、令牌、配额无关，直接跳到状态库。

## 2. 本次事故现象与现场实证

| 时间（CST） | 事实 |
|---|---|
| 09:45–09:47 | `/var/log/apt/history.log`：`apt upgrade` 将 `chatgpt` 由 `26.1111.21308` 升至 `26.1120.50957`（同批含 `libc6`、`openssl` 等） |
| 09:52 | 当日第一次出现建不成的 `thread/start`；`logs_2.sqlite` 中 `thread/start` 相关行从往日的 ≤11 行/日 暴涨到当日 277 行 |
| 10:18 | `~/.codex/sqlite/codex.db` 的 `local_thread_catalog` 中 `chatgpt` 主机（`chatgpt:70bb9ef6-…`）水位**冻结在此刻**，此后只更新 `local` 主机 |
| 14:03:45 | 一次真实配额报错 `usageLimitExceeded`（提示 14:20 恢复）；时间窗过后故障依旧，排除配额 |
| 14:23–15:50 | 桌面端 8 次 `thread/start`，**每一次**都 `thread/started targeted_connections=0`，随后线程被回收；`state_5.threads` 无新增 |
| 15:53 | 完全退出并重启应用（18 个旧 PID 全部确认退出、`SingletonLock` 陈旧但无害）→ 仍复现 |
| 16:0x | 应用内退出登录并重新登录 → 仍复现；重登后 HTTP 侧 `/backend-api/me`、`/models`、`/wham/usage`、`/statsig/bootstrap` 全为 200 |
| 16:04:30 | `codex_models_manager::manager` 出现当日唯一一条 `ERROR`：`failed to refresh available models: request timed out`；但 `models_cache.json` 随后仍能刷新出 12 个模型，非阻塞点 |
| 17:16–17:18 | 修补 `rollout_migration_state` 水位为 `MAX(created_at)` 后重启应用，水位在 17:18:19 被应用重新写回 `+28800 秒`；行为无变化 → 该假设被否 |
| 17:49 / 17:53 | 移开应用状态库后新建会话成功（副本 17:49、真实目录 17:53），线程与 rollout 均落盘 |

## 3. 根因裁决

### 3.1 已证实

故障源在 **`CODEX_HOME`（`~/.codex`）下的应用状态库集合**。归因靠单变量对照，两轮即可闭合：

| 实验 | 渲染层档案 | CODEX_HOME | 结果 |
|---|---|---|---|
| A `--user-data-dir=/tmp/…/profile` | 全新 | 全新 `/tmp/…/codexhome` | **正常**（建出会话并落盘） |
| B `--user-data-dir=/tmp/…/profileB` | 全新 | 真实 `~/.codex` | **复现**（`thread/start` 返回 70ms 但线程不落盘） |
| C 真实档案 + 副本 `codex-D`（保留真实 `config.toml` 的 12 段 `mcp_servers`/`plugins`、`plugins/` 436M、`sessions/`、`memories/`、`auth.json`，只移开状态库） | 真实 | 副本，状态库移开 | **正常**，且新会话的 `cwd` 就是 `stability-test-platform` |

A 与 B 只差 `CODEX_HOME` ⇒ 渲染层档案 `~/.config/Codex` 无罪。B 与 C 只差状态库 ⇒ 病灶在状态库，且与插件/MCP 配置层、STP 工作目录（含 `.codex/hooks.json`）、git 监视失败均无因果。

首要嫌疑对象是 `thread_history_1.sqlite`，其体积与内容明显失真：

| | 旧库 | 重建后 |
|---|---|---|
| 体积 | **658.6 MiB** | 按需增长 |
| `thread_items` | **198,120** | 86 |
| `thread_history_projection_state` | **1879**（而 `threads` 实际只有 1866，存在**孤儿投影记录**） | 2 |

**结论边界**：收口时按「整组状态库移开」这一已验证配置操作，**未**继续二分到单个文件——再确认需要把已恢复的环境重新弄坏，收益不划算。因此「整组状态库」是证实结论，「`thread_history_1.sqlite` 为单一元凶」只是排序最高的嫌疑。

### 3.2 排除与撤回（本次误判记录，供后续少走弯路）

下列信号**在功能正常的实例里同样出现**，一律不得当作故障判据：

- `[electron] Matched leaf route at location "/" does not have an element or Component`；
- `[Statsig] … required id_type "userID" / "workspace_id"`、`Caught error in _writeToCache`；
- `app_server_connection.websocket_error … hostKind=durable errorCode=ETIMEDOUT`（正常实例也是 2 次）；
- 各 MCP server 在 `thread/start` 同秒 `task cancelled` / `quit_reason=Cancelled`（随后仍会重建并 `ready`）。

另有一条已提出又被否定的假设，记录以免复述：`rollout_migration_state.last_checked_thread_created_at` 恒比其指向线程的真实 `created_at` 超前 **精确 28800 秒（+8h，Asia/Shanghai）**。偏移改为 0 后行为无变化，**不是闸门**；但该换算缺陷本身为真，见 §5。

早期还曾用「`thread/start` 后是否出现 `notify_started` 日志行」判断卡死次数，该启发式不可靠（同一 span 会挂在该线程后续所有日志上，且日志保留窗口有限），已弃用；本文只采用 `thread/started targeted_connections=` 与「线程是否落盘」两条直接判据。

## 4. 恢复动作（可复现）

⚠️ 第 2 步会重建应用侧索引，执行者必须先完成第 1 步备份，并确认应用已完全退出（`pgrep -x ChatGPT` 为 0）。

1. 备份并导出唯一不可重建的内容。`automations` 表存定时任务定义，本次为 `stp-luna`（`ACTIVE`，`FREQ=DAILY;COUNT=1;BYHOUR=17;BYMINUTE=4`）：

   ```bash
   mkdir -p ~/.codex/.q-$(date +%m%d)
   for f in sqlite/codex.db state_5.sqlite thread_history_1.sqlite queue_1.sqlite \
            .codex-global-state.json .codex-global-state.sqlite; do
     for e in "" "-wal" "-shm"; do
       [ -e ~/.codex/$f$e ] && cp -a ~/.codex/$f$e <持久备份目录>/$(basename $f)$e; done; done
   ```

2. 移开状态库（用 `mv`，不得直接删除），保留 `sessions/`、`memories*`、`config.toml`、`auth.json`、`plugins/`、`logs_2.sqlite`。

3. 启动应用。索引会从 `sessions/` 的 rollout 自动重建：本次 `state_5.threads` 由 0 重建到 **1865**，`local_thread_catalog` 重建 231 条，`stp-luna` automation **自动恢复**，因此**不需要**手工回填 `automations`；执行者不得在未核对的情况下回填，否则会产生重复的定时任务。

4. 验证：新建会话发一句话，确认 `state_5.threads` 计数 +1 且 `sessions/` 下出现对应 `rollout-*.jsonl`。

**回滚**：把 `~/.codex/.quarantine-1130-*`（14 个文件，679 MiB，磁盘持久）改回原名即可。注意 `/tmp` 是 tmpfs，放在 `/tmp` 的备份重启即失，不得作为唯一回滚依据。

## 5. 顺带修好的独立缺陷

本机 `fs.inotify.max_user_instances` 为 Debian 出厂值 **128**，实测该用户已占用 **127**：`agy`（Antigravity CLI）9 个进程占 **44**（其中 7 个自 11-28 起、执行的是已删除二进制）、`cursor` 占 **28**。这是 `git-init-watcher` 报 `EMFILE: too many open files, watch '…/stability-test-platform/.git/refs'` 的直接原因，与本次建会话故障**无因果**，但确实需要修。

```bash
printf 'fs.inotify.max_user_instances=8192\nfs.inotify.max_user_watches=524288\n' \
  | sudo tee /etc/sysctl.d/99-inotify.conf && sudo sysctl -p /etc/sysctl.d/99-inotify.conf
```

已生效并持久化：`128 → 8192`、`65536 → 524288`。遗留的 7 个 `agy` 陈旧进程（带 `--dangerously-skip-permissions`）尚未回收，等待人工确认其在跑的工作是否仍需保留。

## 6. 待观察项

1. `thread_history_1.sqlite` 会随使用重新增长。建议以 **500 MiB** 为警戒线复查；在拿到单文件二分结论前，不得对该库执行 `VACUUM` 或删除行等破坏性操作。
2. `~/.codex/.q1130/` 保留 3 天后再清理（679 MiB）。
3. 复现条件未消除：`apt upgrade` 仍可能把 `chatgpt` 升到同一构建。是否 `apt-mark hold chatgpt` 由 Owner 决定；上一版 `26.1111.21308` 的 `.deb` 在仓库仍可下载（已验证 HTTP 200，567877422 字节）。

## 7. 上游报障要点

构建：ChatGPT/Codex Desktop `26.1120.50957`，`buildCommitSha=dac8f3acfa7c1b3f0980e2ed70966d84592f5d96`，`buildNumber=30866`，Linux/X11，`prod`。

1. 新建会话：app-server 侧 `thread/start` 正常返回，但 `app-server event: thread/started targeted_connections=0`，随后 `thread … has no subscribers and is idle; shutting down`、`thread/closed targeted_connections=0`；线程既不写 `state_5.threads` 也不生成 rollout，UI 永停在「正在创建聊天」，旧会话输入框模型选择器同时永不解析。
2. 时区换算：`rollout_migration_state.last_checked_thread_created_at` 恒比指向线程的真实 `created_at` 超前 28800 秒，即本地墙钟被按 UTC 写入；改写在每次索引重建时复现。
3. 体积：`thread_history_1.sqlite` 增长到 658 MiB / 198,120 items，且 `thread_history_projection_state` 记录数（1879）大于实际线程数（1866），存在孤儿投影记录未回收。

## 8. 操作纪律教训

1. `pkill -f` / `pgrep -f` 的匹配串会出现在调用者自己的命令行里，从而误杀自身 shell（本次发生两次，均表现为退出码 143）。执行者必须改用显式 PID，或把匹配逻辑放进脚本文件按 `/proc/<pid>/comm` 判定，并在过滤时跳过自身进程树。
2. 沙箱不放行 `rm -f` 类命令；需要撤销写入时用 `mv` 隔离，配合事前备份与事后「目标不存在」核验。
3. 未证实的推断必须在正文标注边界与撤回原因。本次先后否定了代理/DNS、令牌过期、安装包损坏、内存与 swap、MCP 启动耗时、配额、渲染层档案、插件与 MCP 配置层、工作目录、`hostKind=durable` 超时、迁移水位共 11 项假设。
