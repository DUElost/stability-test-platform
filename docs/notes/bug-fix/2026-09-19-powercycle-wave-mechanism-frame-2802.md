# 开关机链 init 失败波：机制判别与修法方向框定（#2802）

Status: implemented
Class: bug-fix

## Decision

**结论一：观测口径先要校正——「T+5~10min 一发区」是观察脚本的桶标签 off-by-one，真实窗口是 T+0~3min。**

- `plan_run.started_at = 15:20:50.659`（r441），173 条 init FAILED 全部落在 `15:20:53 ~ 15:23:00`（T+0.04~2.2min）；
- 原脚本 `/tmp/verify_2802_window.py` 用 `width_bucket(分钟, 0, 40, 8)`，**bucket=1 的真实区间是 [0,5)min，但打印成 `~5-10min`**；实测 r441：`bucket=1 count=173`、其余桶为 0 ⇒ 显示为「5-10min 一发区」；
- 原单据此推出的因果叙述（「第一批发设备做 powercycle 切换、第二批设备整批撞进风暴」）**失去前提**：全部 535 台在 T+0 同时开始 init，首批 `powercycle_setup` 也在 T+3s 才开始，不存在「第二批后置撞入」。

**结论二：失败是 host 慢性（跨 4 窗稳定），不是窗口随机、不是设备随机、也不是全 fleet 共享资源饱和。**

- 40 台 host 中 6 台零失败，且**四窗全零**（`.58` 12 台、`.60` 19 台、`.61` 20 台、`.88` 16 台）；脏 host 四窗都脏（`.67`: 17/10/11/9；`.64`: 8/10/10/11；`.71`: 13/9/12/10，分母 15~23）；
- 若为控制面/全 fleet 风暴，失败应均匀分布而非「6 台 0%、其余 50-75%」；若为 device 慢性，则慢性设备在干净 host 上不应通过——实测 182 台跨窗慢性设备里 r441 只失败 87 台，分布跨 32 host ⇒ 决定性变量在 **host 侧**。

**结论三：排除「自伤循环」——不是上一窗 PowerCycle 循环残留在重启中。**

- 98 台 `check_device` 失败的设备，其本人最近一次 `powercycle_setup` COMPLETED 均在 15min 以前（0 台 <15min；对照通过组同口径）；
- 失败步骤本身是**第一条 adb 命令**（`adb shell "echo test"`，10s 超时），失败时间落在 run 开始后 1~10s 内。

**结论四（诊断盲区）：`check_device` 失败报文丢掉了唯一可用证据。** `backend/agent/scripts/check_device/v1.0.0` 只写 `unexpected output`，stdout/stderr/exit code 全不入库，导致「adb 报 device offline / unauthorized」与「shell 返回乱码」两类成因在库内不可区分。

**修法方向（按「先补证据、再定修法」排序）：**

1. **D0 诊断版本（`check_device` v1.0.1，已合入 main）**：失败时在 `error_message` 里保留有界长度（单字段 ≤200 字符）的 stdout/stderr/exit code 与 `adb get-state` 摘要，字段顺序固定 `rc/stdout/stderr/adb_state` 便于 grep 聚合；判定语义不变（先例：`powercycle_setup` v1.2.0 为吸收 install 风暴保留了 push/pm 输出）。上线后每个窗自动产出可归类证据，替代人工窗内抓取。

   **D0 扩展（本 PR）：`ensure_root` v1.0.1** —— 同款证据字段（`adb_root rc=/stdout=/stderr=/exc=` + `id_u=` 实测读数 + `adb_state=`），判定语义不变。动因：2026-09-20 五窗复盘发现 `ensure_root` 也是失败大户（r453 25 台），而 v1.0.0 的报文只有 `Root access not granted after N attempts`，无法区分两类成因——实测 147 台失败设备中 **146 台是瞬时扰动**（`ro.debuggable=1` 可 root；失败全在 T+0~3min 波内，且同 job 的 `check_device` 均已通过 ⇒ 与本单同源），唯一确定性台是 `ro.debuggable=0` 的坏固件批次（#2753，`AYCGNX68****0101` @ `.87`，5/5 窗全败）。该版本把这两类在库内一次分开。
2. **D1′ 重启撞峰吸收（本 PR 已落地：`check_device` v1.0.2）**：首次仍走**快速路径**（不等就绪）；失败后按 `powercycle_finish` 的同款判定等设备**系统就绪**（`get-state==device` 且 `sys.boot_completed==1`）再重试，最多 `max_attempts`（默认 3）次、全程 `total_budget_seconds`（默认 150s）封顶；失败报文保留 v1.0.1 证据并追加 `attempts=`/`history=`（逐次归类 not_found/offline/closed/timeout/other）。

   **计划侧配套（随上机执行）**：`plan 54` 的 `check_device` 步骤 `timeout_seconds` 需从 **30s 放大到 ≥180s**（否则重试预算会被 agent 墙钟杀掉，反而丢失证据）；其余 33 个引用该脚本的计划维持 30s 不变（范围最小）。

   **D1′ 扩展（本 PR）：`powercycle_setup` v1.2.2** —— r477 终态归因显示 107 个失败 job **全部**落在两个无重试/弱等待步骤上（含 `powercycle_setup` 失败 59 / 仅 `ensure_root` 失败 48），其中 `powercycle_setup` 的 59 条为 21× `pm install: Error: device is still booting` + 19× `push: adb: error: failed to get feature set: device '<serial>' not found` + 10× `ParcelableException`。旧实现（v1.2.0/v1.2.1）重试前只 `wait-for-device`——**adbd 在 boot 早期即在线**，而 10s 退避又短于设备侧 ~75s 重启周期 ⇒ 重试仍落在重启窗内。本版把重试前置改为**等系统就绪**（`get-state==device` 且 `sys.boot_completed==1`，与 `check_device v1.0.2` / `powercycle_finish` 同判定），尝试上限默认 3 次、等待总预算默认 90s（`STP_ATT_INSTALL_MAX_ATTEMPTS` / `STP_ATT_INSTALL_READY_SECONDS` / `STP_ATT_INSTALL_WAIT_BUDGET_SECONDS` 可覆盖），失败报文追加 `attempts=` / `history=[`（逐次归类 not_found/offline/still_booting/closed/no_space/timeout/other）；**首试仍走快速路径**（不等就绪、正常设备耗时不变），判定语义不变（仍要求 `Success`）。

   **同族收尾（本 PR）：`powercycle_setup` v1.2.4** —— r503（首个含 v1.2.2 的窗）残余 14 条里 **2 条 `PowerCycleService 未在 30s 内启动` + 1 条 `无法解析 uid`**，失败全落 T+0~30s（设备仍在上一窗的重启循环里，~75s 周期 > 单次 30s 等待）：`install_apk` 已接就绪门，但**服务启动等待（`_wait_service(30)`）与 uid 解析（`get_app_uid`）仍是裸调用**，且两条分支无证据字段（被归类为「未升级报文」）。本版把同一形状接到两处——`_start_service_with_retry`（首试快速路径；失败后等系统就绪（`get-state==device` 且 `sys.boot_completed==1`）再重试，`STP_PCS_RETRY_MAX_ATTEMPTS`/`STP_PCS_RETRY_WAIT_BUDGET_SECONDS` 默认 3/90s、`STP_PCS_RETRY_READY_SECONDS` 默认 60s）与 `get_app_uid`（同款重试）；两处失败报文补齐 `attempts=`/`history=[`/`rc=`/`dumpsys=` 证据；新增 `service_probe()`（rc 感知）供取证，`service_alive()` 语义不变。**基线频率**：近 12 窗两类各 0–2 条/窗（6/12 与 3/12 窗出现）——地板级慢性，非回归。

   **预算计账修正（本 PR）：`powercycle_setup` v1.2.5** —— v1.2.2/v1.2.4 的两处「等就绪 + 有界重试」把 `wait_deadline` 起在**循环之前**，attempt 1 的 `push`/`pm install`（各 `timeout=300`）与 `dumpsys package`（`timeout=30`）耗时被计入**等待**预算 ⇒ 慢安装时 `max_attempts` **静默塌缩**、报文写成 `attempts=1/3` 把归因指向设备（审计注 2026-09-22 05:01Z，live main `45c159cf` 复验；现有单测用即时返回的 fake adb，预算结构上不可能耗尽故测不出）。本版改为**累计等待时间**计账（只累计 `wait_system_ready` 的时长，执行耗时不再吞预算），`attempts=` 取**实际执行过的尝试数**并补 `waited=X.Ys/90s`——「预算耗尽」与「设备未就绪」两类可直接区分；等待上限 / 重试次数 / 判定语义均不变。

   **D1″ 扩展（本 PR：`ensure_root` v1.0.2）**：同款吸收形状——首次仍走快速路径，失败后等**系统就绪**（同一 boot 门：`get-state==device` 且 `sys.boot_completed==1`）再重试，`max_attempts`（默认 3）/`wait_ready_seconds`（默认 90）/`total_budget_seconds`（默认 150s）/`retry_delay_seconds`（默认 3）可配；失败报文保留 v1.0.1 全部证据字段并追加 `attempts=`/`history=`（逐次归类 `not_found`/`unauthorized`/`offline`/`closed`/`timeout`/`no_root`/`other`）。动因：**r477（首个 D1′ 窗）实测 `check_device` 硬失败 0 / 吸收率 100% 后，剩余 107 条 init 失败里 `ensure_root` 占 48**（39 no-root + 9 timeout），证据全部是 `adb_root rc=1 stderr="adb: unable to connect for root: device 'XXX' not found"`——同一撞峰机制，而 v1.0.1 的 3 次尝试是固定间隔、不带 boot 门。

   **计划侧配套（随上机执行）**：`plan 54` 的 `ensure_root` 步骤 `timeout_seconds` 需从 **60s 放大到 ≥180s**（同 D1′ 理由：预算 150s 会被墙钟杀掉）。

2. **D1 吸收（若证据属瞬时类）**：init 步骤（`check_device`/`ensure_root`）对 adb 瞬时失败做 wait-for-device + 有界重试/退避（先例同上），并把重试次数写进 metrics——**必须有界**，否则把真设备故障掩盖成恢复。
3. **D2 host 侧治理（若证据指向 host-local USB/adb）**：对脏 host 做定向排查（USB 控制器/集线器、内核日志、adb server 版本与并发），必要时下调该 host 的并发操作上限；不做全 fleet 全局并发闸。
4. **D3 计划侧（暂不采用）**：原单建议的「powercycle_setup 全局并发闸 / 开关机链分波派发」**不予采纳**——前提（T+5~10min 风暴）已被推翻，且 host 慢性特征与「全 fleet 无节流并发」不符；仅当 D0 证据重新显示 install 风暴耦合时才回到此选项。

**今晚 21:22 窗的正确抓取窗口是 T+0~3min（约 21:22:00–21:25:00），不是原评论写的 21:27–21:32。** 抓取点应取 1 台脏 host（`.67`/`.71`/`.72`/`.64`）与 1 台干净 host（`.60`/`.61`）做对照。

## Alternatives

- **按原假说直接上「powercycle_setup 全局并发闸」**：否决。该修法的触发条件（T+5~10min 与切换时段重合）经复核不存在；对 host 慢性型失败也无效（干净 host 同样跑满 powercycle 却零失败）。
- **直接给 init 步骤加重试、不先补证据**：可行但会掩盖真故障（例如 #2753 的非调试固件、USB 死态设备），且无法区分「该重试」与「该修设备」；先上 D0 的成本更低。
- **只做 host 定向排查、不改脚本**：无法闭环——host 侧证据（USB/内核日志）在窗内不易留存，且需要与设备侧原始输出互证。
- **等 r442 数据出来再动作**：不必——D0 是纯增量诊断，不改变任何判定语义，先上线可以让今晚的窗口直接产出可归类的证据。

## Verification

只读生产库（psycopg，`application_name=analyze-2802`；未打印 DSN），口径与结果：

- **时间线**：`step_trace`（r441，`stage='init'`）——`check_device` STARTED 535 台（15:20:51 起）、FAILED 98 条（15:20:52~15:22:29）；`ensure_root` FAILED 40；`powercycle_setup` FAILED 35；失败总数 173，与单内数字一致；
- **桶值复算**：`width_bucket(extract(epoch FROM (created_at - run.started_at))/60, 0, 40, 8)` ⇒ 仅 `bucket=1` 有 173 条（真实 [0,5)min），脚本标签为 `~5-10min`；
- **host 对照**：`r431/r433/r437/r441` 四窗按 host 聚合 init 失败台数（表见 Decision 结论二）；
- **自伤检查**：98 台失败设备与 437 台通过设备分别左连「最近一次 powercycle COMPLETED（不含本窗）」，失败组 0 台 <15min；
- **D1′ 验证（check_device v1.0.2）**：`backend/agent/tests/test_check_device_scripts.py` 共 **14 例**（v1.0.1 8 例 + v1.0.2 6 例：快速路径不轮询 / 重启窗口由重试吸收 / boot_completed=0 时继续轮询 / 预算耗尽带 attempts+history+证据 / 报文有界 / expect_root 语义保留）；**变异检查**：去掉 boot_completed 门（视为就绪）→ boot 门用例立刻红（1 failed, 13 passed），恢复后全绿。
- **D0 扩展验证（ensure_root v1.0.1）**：`backend/agent/tests/test_ensure_root_scripts.py` 7 例全绿（已 root→skip 语义不变 / adb root 成功路径 / 失败带 rc+stdout+stderr+id_u+state / 异常路径带 exc / 截断有界 / `max_attempts` 生效 / `get-state` 异常不破坏判定）；**变异检查**：移除报文 `id_u=` 字段 → 诊断用例立刻红（1 failed, 6 passed），恢复后全绿；`tools/dev/check-script-version-immutability.py --base origin/main` → OK。
- **预算计账修正验证（powercycle_setup v1.2.5）**：`backend/agent/tests/test_powercycle_setup_v125.py` **9 例**全绿（**审计反例**：attempt 1 的 push 耗时 120s > 预算 60s ⇒ 仍必须尝试第 2 次并成功；快速路径不探测不耗预算；重启窗由「等就绪 + 重试」吸收；预算被**等待**耗尽时报文带 `attempts=2/3` + `waited=60.0s/60s` + `wait_budget_exhausted(waited=…)`；等待在预算内（25s×2）三次尝试全跑到；报文有界 <1200 字符；uid 分支同款反例与耗尽证据；**v1.2.4 对照锚点**：同一慢安装输入下只跑 1 次真尝试即塌缩、且无 `waited=`）。**变异检查**：① 把预算退回「循环前起算」（注入 v1.2.4 形态）→ 反例用例与耗尽用例立刻红（2 failed, 7 passed）；② 去掉报文 `waited=` → 两个 `waited` 断言用例立刻红（2 failed, 7 passed）；恢复后 9 passed。powercycle 全族（`test_powercycle_scripts.py` + v121–v125）**107 passed**；v1.2.4 及更早版本原地未动（不可变门禁口径）。
- **同族收尾验证（powercycle_setup v1.2.4）**：`backend/agent/tests/test_powercycle_setup_v124.py` **9 例**全绿（快速路径不做就绪探测 / 重启窗由「等就绪 + 重试」吸收 / 未就绪即收手不空打 / 报文带 `attempts=`+`history=`+`rc=`+`dumpsys=` / `_parse_uid` 三形态 / uid 就绪后重试成功 / uid 耗尽报文带证据 / **v1.2.3 对照锚点**：旧 uid 分支一次调用即抛且无证据字段）；**变异检查**：① 去 boot 门（忽略未就绪结果）→ `not_ready` 用例立刻红（1 failed, 8 passed）；② 去 uid 重试（单次尝试）→ 重试用例立刻红（1 failed, 8 passed）；恢复后 9 passed。powercycle 全族（`test_powercycle_scripts.py` + v121 + v122 + v123 + v124）**98 passed**；`check:quick`（14 gates）全绿；v1.2.3 及更早版本原地未动（不可变门禁口径）。
- **D1′ 扩展验证（powercycle_setup v1.2.2）**：`backend/agent/tests/test_powercycle_setup_v122.py` **7 例**全绿（首试快速路径不做就绪探测 / 重启窗由「等就绪 + 重试」吸收 / `boot_completed=0` 时继续轮询不放行 / 预算耗尽报文带 `attempts=`+`history=`+原文证据 / `attempts` 上限可由 env 收窄且报文有界 / 退避 knob 仍有效 / **v1.2.1 对照锚点**：只 `wait-for-device` 且无 boot 门）；**变异检查**：去掉 `boot_completed` 门 → boot 门用例立刻红（1 failed, 6 passed），恢复后全绿；powercycle 全族（`test_powercycle_scripts.py` + v121 + v122）**81 passed**；`tools/dev/check-script-version-immutability.py --base origin/main` → OK（v1.2.1 未原地改动）。
- **D0 落地验证**：`backend/agent/tests/test_check_device_scripts.py` 8 例全绿（成功路径语义不变 / unexpected output 带 rc+stdout+stderr+adb_state / 乱码可读 / 超时带部分输出 / 长输出有界且含省略号 / `get-state` 自身异常不破坏判定 / expect_root 两分支不变）；**变异检查**：移除报文中 `rc=` 字段 → 诊断用例立刻红（1 failed, 7 passed），恢复后全绿；`tools/dev/check-script-version-immutability.py --base origin/main` → OK（v1.0.0 未被原地改动）；
- **D1″ 验证（ensure_root v1.0.2）**：`backend/agent/tests/test_ensure_root_scripts.py` 共 **15 例**（v1.0.1 7 例 + v1.0.2 8 例：已 root→skip 语义不变 / 快速路径不轮询 / 重启窗口由重试吸收 / `boot_completed=0` 时继续轮询 / `no_root` 归类与证据字段不丢 / 等不到就绪即收手（不再空转） / 报文有界 / `get-state` 异常不破坏判定）；**变异检查**：去掉 `sys.boot_completed` 门（视为就绪）→ boot 门用例立刻红（1 failed, 14 passed），恢复后全绿；`check:quick`（12 gates）与 `check:pr`（21 gates，含 `immutability` / `agent-tests`）全绿。
- **D1′ 窗内验收（r477，2026-09-21 03:19:46）**：`check_device` 硬失败 **0**（基线 r457 = 106/534 = 19.9%）；387 一次通过（<3s）+ **108 重试后成功（全部 ≥15s，2 个 ≥60s，max 76s）**⇒ 吸收率 **108/108 = 100%**；剩余 107 条 init 失败构成见 Decision 的 D1″ 动因。
- **未做**：窗内原始字节抓取（需真机窗，今晚 21:22）；host 侧 USB/内核取证（需登录 host，未授权范围）；v1.0.1 上机分发与 plan_step 重指（按脚本版本上线五步另起单执行）。

## Revisit

- **r503 终态判读（2026-09-22，运行被人工 abort）**：撞峰类证据 **0 条**（`still booting`/`not found` 全消），总失败 107 → 80 → **14（-87%）**；残余 14 条 = **11× `not enough space`（设备存储面，建议另立）** + 2× 服务启动 + 1× uid ⇒ 后两类由本版 v1.2.4 收（预期归零）；abort 只影响未完成 job（481 ABORTED），失败集不受影响。
- **v1.2.4 上机（脚本版本上线五步）**：scan 注册 → 分发（等闲时 + 覆盖门禁，缺口仅 `.89` 才重指） → `plan 54` 重指 `powercycle_setup 1.2.3→1.2.4`（timeout 300 不变）→ 复核；随后按下一窗验收服务启动/uid 两类是否归零。
- **v1.2.5 上机（本版）**：#3140 属**取证质量**修正（不改变吸收能力），上机与 v1.2.4 的窗验收可合并；判据看新窗失败报文里 `wait_budget_exhausted(waited=…)` 与实际 `attempts=` 是否自洽（旧版 `waited=` 缺失）。
- **r477（2026-09-21 03:20 窗，首个 v1.0.2 生效窗）已给出口径结论**：`check_device` 硬失败 0（对照 r457 的 106）、重试吸收 108/108 = 100%（耗时全在 ≥15s 桶，最大 76s）；107 个失败 job 全部落在 `powercycle_setup`(59) 与 `ensure_root`(48)。⇒ 下一个窗（09:20 系）验证本版 `powercycle_setup v1.2.2` 上机后那 59 条是否归零；`ensure_root` v1.0.2（D1″）由并行会话推进，同窗可一并看。
- 今晚 21:22 窗后：按 D0 证据把失败归类为「adb 传输类（offline/unauthorized/closed）」「设备状态类（乱码/banner）」「host 资源类（超时）」，据此在 D1/D2 间定修法；
- D0 上线前若窗口先到，人工抓取按上文校正窗口（T+0~3min）执行，脏/净 host 各一台；
- **下一步（D1″ 上机，脚本版本上线五步）**：scan 注册 `ensure_root 1.0.2` → 分发 → `plan 54` 重指 `ensure_root 1.0.1→1.0.2` 且 `timeout_seconds` 60→180s → 复核；随后按下一窗的 `ensure_root` 吸收率验收（预期再吸收 ~48 条/窗的量级）。
- **D2 host 侧治理**（若 `ensure_root`/`check_device` 吸收后仍余 host 慢性失败）：对脏 host 做定向排查（USB 控制器/集线器、内核日志、adb server 版本与并发），必要时下调该 host 并发上限。
- r427（唯一低失败的开关机窗）异常：先按「host 慢性 + 该窗脏 host 参与度」重算，若仍不能解释再单独立项。
