---
name: control-plane-deploy
description: 生产控制面部署（127.0.0.1:8000）、前端换包、脚本 scan 与 Agent fleet 热更新 SOP（人工显式调用）。
disable-model-invocation: true
---

# 控制面部署与 Agent 热更新 SOP

> **状态：除标 `⚠️待校对` 的一条（§1.5 的前端回滚命令）外，全文已真机校准**（最近一次端到端：2026-12-21，首次通过 `tools/ops/wizard_control_plane_cutover.sh --with-frontend` 实跑阶段 B；历次校准台账见 [calibration-log.md](calibration-log.md)）。**校准有保质期**：如果现场行为与本文不符，执行者必须按「实跑 → 改文 → 同 PR 在 [calibration-log.md](calibration-log.md) 追加记录行」更新。
> 权威细节：`docs/operations/agent-version-and-hot-update.md`、
> `docs/operations/2026-08-27-agent-rollback-readiness-audit.md`。
> 按需参考：遇到特定故障（SP Flash Tool 缺库、CLI sweep、带外资源偏离）或查历史灰度细节时读取 [troubleshooting-and-notes.md](troubleshooting-and-notes.md)；追溯或追加校准记录时读取 [calibration-log.md](calibration-log.md)。

## 0. 前置确认（只读）

```bash
systemctl is-active stability-backend     # 控制面服务态
curl -s http://127.0.0.1:8000/health      # health 路由（非 /api/v1/health）
```

- 凭据注入（CLI 类脚本）：`set -a && . ./.env.backend && set +a`（**cwd=发布根**——自 D6 起 `./.env.backend`
  穿透到站点真身 `stp-releases/env.backend`；在仓根 source 到的是 dev 配置，生产诊断/运维禁止）——
  `load_repo_dotenv()` 只读仓库根 `.env`（生产不存在）。
  用户名/口令变量是 `$STP_ADMIN_USER`（= `stp-admin`）与 `$STP_ADMIN_PASSWORD`——**不是 `admin`**。
- admin token（2026-09-15 实测校准）：`/api/v1/auth/token` 回**扁平** OAuth2 体，取 `.access_token`（不是 `.data.access_token`）；
  请求体是 `application/x-www-form-urlencoded`（用 `--data-urlencode`，不是 `-F`），且 `/api/v1/*` 非安全方法要过
  CSRF 中间件（`backend/api/middleware/csrf.py`：无 Bearer / `X-Agent-Secret` 时要求 `Origin`/`Referer` 在 `CORS_ORIGINS` 白名单）——
  取 token 这一步必须带 `-H 'Origin: http://127.0.0.1'`，否则 403 `CSRF check failed`；拿到 token 后其余调用用 `Authorization: Bearer` 即可：

  ```bash
  set -a && . ./.env.backend && set +a
  TOK=$(curl -s -X POST http://127.0.0.1:8000/api/v1/auth/token \
          -H 'Origin: http://127.0.0.1' \
          --data-urlencode "username=${STP_ADMIN_USER}" \
          --data-urlencode "password=${STP_ADMIN_PASSWORD}" | jq -r '.access_token')
  ```
- 响应形状不统一（脚本断言要 unwrap）：`/api/v1/hosts` **不分页时是裸数组**（分页体另说）；
  `/hosts/{id}/hot-update` 是**裸对象**——该路由没有 `response_model`（`backend/api/routes/hosts.py`），
  实测返回顶层 `{"ok":true,…}`，**没有** `{data: …}` 包装（2026-09-22 修正：旧稿写成 `{data: …}`，
  会让 `jq '.data.ok'` 恒为 null）；`/scripts/scan`、`/script-presence/*` 这些才是 `{data: …}`。
  可参考已跑通的抽验脚本（token → 目标 host → force 热更新 → 断言 `priv_mode`）：`/tmp/stp-acc/verifyD_sample.sh`（临时产物，机器重建即失）。

## 0.5 端到端编排（✅ 2026-10-13、2026-10-14 两次实跑校准）

适用条件：一次部署同时包含共享检出（`/home/debian13/stability-test-platform`，多会话共用的 git 检出）
同步到 main、前后端换版、服务重启、DB 迁移与 Agent fleet 热更新。
本节规定顺序、闸门、停顿点与报告项；各段命令见 §1–§3。2026-10-13（`80c446fc`→`42e09d25`）与
2026-10-14（`42e09d25`→`fb08e34f`）两次按本节完成端到端部署，校准结果见 §7。

发起示例（授权由 Owner 在每次部署请求中给出）：
`/control-plane-deploy 部署 origin/main；授权本次切换 current、重启、reload nginx 与热更新；阶段 A 后停`。

> 警告：阶段 B、C 改变生产状态。执行者必须先确认 Owner 在本次部署请求中明确授权了切换 `current`、
> 重启 `stability-backend`、reload nginx 与 Agent 热更新；执行者不得沿用其他对话或其他部署中的授权。
> 没有授权时，执行者必须停在阶段 A 第 14 步，把切换命令和回滚命令交给 Owner。
> Harness 拦截阶段 B、C 的命令时，执行者不得换工具、拆分命令或换路径重试，必须把命令交给 Owner 执行。

如果 Harness 的每条命令都在新 shell 中执行（2026-10-13 的 agy 实跑即如此），执行者必须在每条命令里
重新设置用到的变量（`BASE`、`TOK`、`AUTH`）。

### 阶段 A：只读检查与构建

本阶段不改生产状态。按顺序执行以下步骤：

1. 读取部署基线：`BASE=$(jq -r .source.revision /home/debian13/stp-releases/current/release-manifest.json)`。
2. 查看共享检出的分支与改动：`git -C /home/debian13/stability-test-platform status --short --branch`。
3. 如果共享检出不在 `main`，或有未提交的 tracked 改动，停止本流程并报告 Owner。
   执行者不得用 checkout、reset 或 stash 处理别的会话的改动。
4. 在共享检出拉取目标：`git pull --ff-only origin main`。
   预期：`git rev-parse HEAD` 与 `git rev-parse origin/main` 输出相同。
5. 列出 `BASE..HEAD` 内合入的 PR 引用的批次 issue：

   ```bash
   for pr in $(git log --first-parent --format=%s "$BASE"..HEAD | grep -oP 'Merge pull request #\K[0-9]+'); do
     gh pr view "$pr" --json body --jq .body | grep -oP 'Refs #\K[0-9]+'
   done | sort -u | while read -r n; do
     gh issue view "$n" --json number,title,state \
       --jq 'select(.title | startswith("批次 B")) | "#\(.number) \(.state) \(.title)"'
   done
   ```

6. 如果第 5 步输出了状态为 `OPEN` 的批次 issue，停止本流程，请 Owner 确认该批次已通过 ADR-0058 D9
   激活闸门（`docs/development/repository-workflow.md`「批次交付流程」）。
7. 列出未激活标记并逐个读取：
   `for f in /home/debian13/stp-releases/*/DO-NOT-SWITCH.txt; do [ -e "$f" ] && { echo "== $f"; cat "$f"; }; done`。
8. 如果第 7 步有输出，且标记写明的条件尚未满足，停止本流程，请 Owner 裁决。
9. 列出新增迁移：`git diff --name-only --diff-filter=A "$BASE" HEAD -- backend/alembic/versions/`。
   逐个读文件头 docstring，记下数据改写、脚本版本停用、长时间锁表三类影响。
10. 列出 scan 与 `--force` 的判据文件：
    `git diff --name-only "$BASE" HEAD -- backend/agent/scripts/ tool_manifest.json backend/services/agent_env_sync.py`
    （判据见 §2「何时需要」与 §3 的 `--force` 条）。

> 警告：下一步的两个工具在环境变量缺失时回落到仓根 `.env.backend`。D6 起它是 dev 配置，可与站点 env 漂移，
> 检查目标因此不受站点配置约束（#3693；2026-10-12 核对时两者的 `DATABASE_URL` 恰好相同）。
> 执行者不得在未导出站点 env 的 shell 中运行它们，否则结论不能代表生产库。

11. 导出站点 env 后运行部署源守卫与就绪检查：

    ```bash
    ( cd /home/debian13/stp-releases/current && set -a && . ./.env.backend && set +a \
      && cd /home/debian13/stability-test-platform \
      && ./tools/dev/check-deploy-source.sh \
      && ./scripts/project_python.sh tools/dev/check-deploy-readiness.py --diff-base "$BASE" )
    ```

    预期：退出码为 0；输出含 `check_alembic_at_head: OK` 与 `[OK] automated checks passed`。
12. 在共享检出创建前端构建 worktree：`git worktree add --detach /tmp/stp-deploy HEAD`，
    再按 §1.5 代码块第 2–3 行安装依赖并构建。
    预期：`git -C /tmp/stp-deploy rev-parse HEAD` 与共享检出的 `HEAD` 相同；
    `/tmp/stp-deploy/frontend/dist/index.html` 存在。
13. 按 §1 步 2–3 构建 bundle 并补齐物料与 venv（`--out` 的要求见 §1 步 2 补充）。
    预期：新 rev 的 `release-manifest.json` 中 `source.revision` 等于共享检出的 `HEAD`；
    §1 步 3 的 venv 核对脚本退出码为 0。
14. 向 Owner 汇报：`BASE` 与目标提交、第 5–11 步的结论与 WARN、新 rev 目录、切换命令、回滚命令。
    如果第 9 步列出了新增迁移，回滚命令必须注明：迁移执行后旧 rev 的 `ExecStartPre` 不认识新修订，
    把 `current` 指回旧 rev 会启动失败，回滚方案由 Owner 裁决。
15. 等待 Owner 回复后进入阶段 B。如果 Owner 在本次部署请求中已授权阶段 B、C 并要求不停顿，
    执行者可以在第 3、6、8 步均未停止时直接进入阶段 B。

### 阶段 B：切换（先后端、后前端）

> 警告：本阶段改变生产状态。后端重启失败时，执行者不得继续换前端，必须先执行回滚命令并报告 Owner。
>
> 规范化脚本入口（建议）：执行者可以使用 `tools/ops/wizard_control_plane_cutover.sh --rev <rev> [--with-frontend] [--has-migrations]` 执行第 1–2 步与第 8 步（Owner 交互运行默认逐段确认；已获本次部署授权的 Agent 可以加 `--yes` 非交互调用，演练加 `--dry-run`）。如果本次同时包含 `backend/agent/scripts/` 或 `tool_manifest.json` 变更与前端变更，执行者必须先不带 `--with-frontend` 完成后端切换并按第 3–7 步执行 scan 与 `--publish`，再按第 8 步切换前端，不得在 scan 完成前提前带 `--with-frontend`。

按顺序执行以下步骤：

1. 按 §1 步 4 切换 `current` 并重启 `stability-backend`。
   预期：`systemctl is-active stability-backend` 输出 `active`；
   `timeout 30 sh -c 'until curl -sf http://127.0.0.1:8000/health; do sleep 1; done'` 退出码为 0 并输出健康状态。
   重启后端口要过几秒才开始监听，紧接着的单次 `curl` 会以退出码 7 失败（2026-10-13 实跑），因此本步用轮询判定。
   unit 启动成功即表示 `ExecStartPre` 已执行迁移，且 alembic 精确位于 head。
2. 如果第 1 步未达预期，停止本流程，执行回滚命令并报告 Owner。
3. 按 §0 取 admin token，并设 `AUTH="Authorization: Bearer $TOK"`。
4. 如果阶段 A 第 10 步列出了 `backend/agent/scripts/` 或 `tool_manifest.json`，按 §2 运行 scan。
   预期：`conflicts` 为空；`package_missing` 只含 #3661 登记的存量条目（#3661 关闭后应为空）。
5. 如果 `package_missing` 含 #3661 以外的条目，停止本流程，请 Owner 决定是否 `--publish`。
6. 如果 Owner 同意发包，按 §2 运行 `--publish`。
   `--publish` 只为每个族落最新登记版本，补不齐 #3661 的历史版本（2026-10-13 实跑：新落位 1、同字节跳过 34）。
   预期：输出的「新落位」含本次新增的版本。
7. 如果第 6 步发了包，重跑第 4 步的 scan。
   预期：本次新增的版本计入 `created`；`package_missing` 回到 #3661 的存量条目。
8. 按 §1.5 代码块中 `cd $REPO/frontend` 起的各行换前端包并 reload nginx。
   预期：`curl -s http://127.0.0.1/ | grep -o 'assets/index-[^"]*\.js'` 与
   `/tmp/stp-deploy/frontend/dist/index.html` 中的入口文件名相同。

### 阶段 C：Agent fleet 热更新

按顺序执行以下步骤：

1. 选一台没有活跃 job 的 ONLINE 主机：
   `curl -s -H "$AUTH" http://127.0.0.1:8000/api/v1/hosts/<host_id> | jq '{status, active_job_count}'`。
   列表接口 `GET /api/v1/hosts` 不填充 `active_jobs`（恒为空列表），执行者不得用它判断主机忙闲。
   预期：`status` 为 `ONLINE`，`active_job_count` 为 0。
2. 按 §3 代码块注释 1) 对第 1 步选出的主机做 canary 热更新。
   预期：响应顶层 `"ok": true`。新 rev 与基线的 `agent-code` 摘要相同时，响应是 `digest-matched`，
   canary 不改变主机（2026-10-13 实跑）。
3. 如果响应是 `HOST_HAS_ACTIVE_JOBS`，回到第 1 步换一台主机；执行者不得加 `abort_running_jobs`（§3）。
4. 查询 canary 主机：
   `curl -s -H "$AUTH" http://127.0.0.1:8000/api/v1/hosts/<host_id> | jq -r '[.status, .agent_code_sync_status, .last_heartbeat] | @tsv'`。
   预期：`ONLINE`、`matched`，`last_heartbeat` 晚于热更新完成时间。
   如果第 2 步返回 `digest-matched`，Agent 没有重启，心跳要到下一个周期（约 60 秒）才会晚于调用时刻
   （2026-10-14 实跑）；执行者必须等一个心跳周期后再判定本步是否达到预期。
5. 如果第 4 步未达预期，停止本流程并报告 Owner。
6. 按 §3 代码块注释 2) 运行 `batch_hot_update --direct`。如果阶段 A 第 10 步列出了
   `backend/services/agent_env_sync.py`，或本次部署改了站点 `env.backend` 中同步到 Agent 的键，加 `--force`（§3）。
   预期：`SUMMARY` 行 `fail=0`。
7. 统计同步状态分布（显式带 `limit`：不带分页参数时列表最多返回 50 台）：
   `curl -s -H "$AUTH" 'http://127.0.0.1:8000/api/v1/hosts?limit=200' | jq -r '"total=\(.total) " + (.items | group_by(.agent_code_sync_status) | map("\(.[0].agent_code_sync_status)=\(length)") | join(" "))'`。
   预期：`total` 不超过 200；除第 6 步跳过的忙碌主机外均为 `matched`。

### 报告

执行者必须在部署结束时向 Owner 报告以下各项，并且只报告实际运行过的命令：

- `BASE`、目标提交与新 rev 目录；
- 阶段 A 各闸门的结论与 WARN；
- 后端重启结果与 scan 响应摘要（`package_missing` 必须原样列出，并注明哪些属于 #3661 的存量条目）；
- 前端入口文件名（换包前、换包后）；
- 热更新 `SUMMARY` 行、同步状态分布，以及被跳过的忙碌主机清单（PlanRun 结束后重跑同一命令补齐）；
- 未完成项（标为 pending）与回滚命令（前端回滚必须用 §1.5 的双 rename 命令）；
- 本节与现场不符之处（按本文头部要求在 §7 追加行）。

## 1. 控制面后端更新与 DB 迁移（本机即生产控制面，**bundle 发布根形态**）

> 本机（127.0.0.1:8000）即是生产控制面。ADR-0051 Phase 1（2026-09-23 实切）起：unit 的
> `WorkingDirectory`/`EnvironmentFile`/`ExecStart`/日志全部指向 **`/home/debian13/stp-releases/current`**
> （符号链接 → `stp-releases/<rev>/` 的 bundle 树），与开发工作区（git 检出）物理分离；仓根不再是运行路径。
> env 单源（**D6 终态，2026-09-25 实切**）：生产 env 真身是站点文件 **`stp-releases/env.backend`**（600），
> 各 rev 根 `.env.backend` 是树内相对 symlink（`→ ../env.backend`）——**改 env 改站点文件，重启即生效**；
> 仓根 `.env.backend` 自此降级为**纯 dev 配置**（两文件可漂移是显式代价：生产改值/诊断取数一律经站点文件）。
> 仍是**人工 SOP**，不是 CI/CD 管道。

1. **PR 合入** main（禁直推；auto-merge 由 AGENTS.md 门禁把关）。
2. **构建 bundle**（在**已拉到目标 main 的检出**里跑；构建输入 = 当前工作树，先 `git pull` +
   `./tools/dev/check-deploy-source.sh` 确认在 main 且干净——守卫管的是**构建源**，不再是部署源）：
   ```bash
   git pull --ff-only origin main && ./tools/dev/check-deploy-source.sh
   venv/bin/python tools/release/build_bundle.py --repo-root . --out /home/debian13/stp-releases/<rev>
   ```
   `release-manifest.json` 的 `product.version` / 分量摘要（`agent-code` + `control-plane`；`host-resources`
   自 ADR-0040 D8 R3 退役，bundle 不再携带也不再要求 `backend/agent/resources/`）即部署内容地址；构建机本地态由
   `find_forbidden_bundle_entries` fail-closed（#2269/#3112 在 bundle 形态的替身）。

   以下四条为 2026-10-12 按代码核对的补充（2026-10-13 实跑校准）：

   - 构建者必须让 `--out` 指向不存在的目录：`build_bundle` 以合并方式复制（`copytree(dirs_exist_ok=True)`），
     目标目录里上游已删除的文件会留在 bundle 中并进入摘要。如果 `stp-releases/<rev>` 已存在，
     构建者必须换用新目录名（例如 `<rev>-<yyyymmdd>`）。
   - 如果构建者按 Owner 裁决暂不切换某个 rev，构建者必须在该 rev 根目录写 `DO-NOT-SWITCH.txt`，
     写明原因与裁决出处。rev 根的文件不在任何摘要面内（control-plane 摘要只覆盖 `backend/` 中 `agent/` 以外的部分）。
   - bundle 内的 `frontend/dist-prod` 复制自构建源当时的同名目录，即共享检出中正在服务的前端。
     本机 nginx 不读它；站点安装会把它落到部署根并由站点 nginx 服务（#3694）。
     执行者不得用它判断前端版本或回滚前端，前端的发布与回滚必须按 §1.5 执行。
     2026-10-12 核对：`fbb5ec61`、`43dfc764` 两个 rev 携带的都是构建当时的线上前端。
   - 本步守卫的 schema 检查在环境变量缺失时回落到仓根 `.env.backend`（D6 起是 dev 配置，#3693）；
     对准生产库的运行方式见 §0.5 阶段 A 第 11 步。
3. **物料与 venv**（首建/新 rev）：发布根需 `venv/`、`logs/`、`.env.backend`
   （**symlink 指树内 `../env.backend`**——站点真身，`ln -sfn ../env.backend <rev>/.env.backend`；
   **不得指仓根**，D6 已闭合：运行时不许触开发检出）；`tools/ansible/inventory.ini` 随 bundle 携带
   （gitignored，构建机没有它 → 热更新 SSH 凭据回退会静默消失）。

   venv **按 lock 装、不按区间装**（#3569；与根 `Dockerfile.backend` 同源口径）：

   ```bash
   python3 -m venv venv
   venv/bin/pip install --no-cache-dir --require-hashes -r backend/requirements.lock
   ```

   装完**逐项核对**版本集与 lock 一致（`requirements.txt` 全文件仅 1 处 `==`，按它装每次都会解析到当时最新）。
   包名在 lock 与 `pip list` 里大小写/下划线不一致（`APScheduler` vs `apscheduler`），
   **须归一化后再比**，否则会报出一堆假「缺装」：

   ```bash
   venv/bin/python - <<'PY'
   import re, subprocess
   norm = lambda n: re.sub(r'[-_.]+', '-', n).lower()
   lock = dict(re.findall(r'^([A-Za-z0-9_.\-]+)==([^\s\\]+)',
                          open('backend/requirements.lock', encoding='utf-8').read(), re.M))
   lock = {norm(k): v for k, v in lock.items()}
   out = subprocess.run(['venv/bin/pip', 'list', '--format=freeze'],
                        capture_output=True, text=True).stdout
   inst = {norm(l.split('==', 1)[0]): l.split('==', 1)[1]
           for l in out.split() if '==' in l}
   miss = sorted(set(lock) - set(inst))
   bad = sorted(f'{k}: lock={lock[k]} venv={inst[k]}' for k in set(lock) & set(inst) if lock[k] != inst[k])
   extra = sorted(set(inst) - set(lock))
   print(f'lock={len(lock)} venv={len(inst)} 缺装={miss or "无"} 版本不一致={bad or "无"}')
   print(f'lock 外的包={extra or "无"}  # pip 是 venv 种子包，不在 lock 中属正常')
   raise SystemExit(1 if (miss or bad) else 0)
   PY
   ```

   **venv 丢失时的恢复**：整个 `venv/` 可**完全重建**，无需备份——重建输入只有两项，
   都在 git 里（`backend/requirements.lock` + bundle 树），按上面两条命令重跑即可，
   再用这段核对确认。唯一不可重建的是 `env.backend`（见下）。

   `env.backend`（**站点真身，600、未跟踪、不在 git 里**）是唯一的不可再生项：
   丢了要重签 JWT secret / 数据库口令 / admin 口令并同步 48 台 Agent。保持一份
   同目录备份（同样 600，**不进版本库**）：
   ```bash
   cd /home/debian13/stp-releases && cp -p env.backend env.backend.bak
   ```
   键集层面的漂移（真身缺了哪些配置）由 `tools/dev/check_env_key_drift.py` 判定——
   它**只读键名不读值**，所以丢了 env 也能靠它告诉你要重建哪些键。

   `requirements.lock` 有自动维护（`regenerate-locks.yml` 在每个碰 requirements 的 PR 上重生成、
   `tests/test_requirements_lock.py` 离线守卫同步），**不需要人工记得更新**；需要升级依赖时改
   `requirements.txt` 让 workflow 重生成，别手改 lock。
4. **切 current 并重启**（回滚 = 把 current 指回旧 rev 或仓根 unit 备份 `*.bak-20260923-phase1`）：
   ```bash
   ln -sfn /home/debian13/stp-releases/<rev> /home/debian13/stp-releases/current.tmp && mv -Tf /home/debian13/stp-releases/current.tmp /home/debian13/stp-releases/current
   sudo systemctl restart stability-backend   # unit 路径走 current，无需 daemon-reload
   curl -s http://127.0.0.1:8000/health
   ```
   DB 迁移由 unit 的硬 `ExecStartPre`（`alembic upgrade head` + `check_alembic_at_head.py`）在启动时执行——
   禁止绕过 unit 直连生产库手动 upgrade（AGENTS.md 红线不变）。
5. **迁移窗口观察**（改 host.id 类迁移）：Agent 的 `agent:{host_id}` socketio room
   键随 id 变更，Agent 需按新 id 重建心跳/连接——预期一次重连，观测心跳波动；
   完事后对照 `GET /api/v1/hosts` 全部 ONLINE 且 `host.id == host.ip` 派生号一致。
   历史 `host.id` 迁移样例见 [troubleshooting-and-notes.md](troubleshooting-and-notes.md)「专题参考 A」。

## 1.5 前端静态资源部署（✅ 2026-08-27 真机校准；`npm ci` 行 2026-10-13 实跑校准；回滚命令 ⚠️待校对）

nginx 站点 `stability-platform` root 指向仓库内 `frontend/dist-prod`
（gitignore 排除、无 CI 自动发布）——部署 = 干净 worktree 构建 + 目录原子替换：

> 警告：nginx 的 root 就是共享检出里的 `frontend/dist-prod`。任何人不得在共享检出里运行
> `npm run build:prod`：它带 `--emptyOutDir`，写出阶段先清空线上目录再写入，期间页面不可用，
> 中途失败则目录残缺，也不会留下 `dist-prod.bak-*` 回滚点。`build_bundle` 缺少 `frontend/dist-prod`
> 时提示的就是这条命令，任何人不得照该提示在共享检出执行。

```bash
git fetch origin && git worktree add /tmp/stp-deploy origin/main   # 必先 fetch！
cd /tmp/stp-deploy/frontend && npm ci                               # 按 lock 安装；共享检出的 node_modules 可能落后于 lock
npm run build                                                       # 产物 → dist/
cd $REPO/frontend
cp -a /tmp/stp-deploy/frontend/dist ./dist-new                      # 先落到同一文件系统
mv dist-prod dist-prod.bak-$(date +%Y%m%d-%H%M)                     # bak 目录留原地回滚
mv dist-new dist-prod                                               # 同盘双 rename 原子切换
ls -dt dist-prod.bak-* 2>/dev/null | tail -n +3 | xargs -r rm -rf   # 只保留最近 2 个 bak
sudo systemctl reload nginx
```

**`/tmp` 是 tmpfs**：直接 `mv /tmp/stp-deploy/frontend/dist dist-prod` 是**跨文件系统
拷贝而非 rename**，会给 nginx 留一段「目录已就位但文件没拷完」的窗口。必须先
`cp -a` 到仓库同盘再做双 rename（`df --output=source /tmp <repo>` 一眼可辨）。

> 警告：执行者不得用单个 `mv dist-prod.bak-<时间戳> dist-prod` 回滚前端。`dist-prod` 已存在时，`mv` 会把备份移进它里面，
> 线上前端不变，回滚静默失败（2026-10-13 的部署报告给出过这条命令，临时目录模拟已复现）。

回滚前端用与换包同形的双 rename（⚠️待校对：命令语义已在临时目录验证，尚未在生产执行）：

```bash
cd $REPO/frontend
mv dist-prod dist-prod.rollback-$(date +%Y%m%d-%H%M) && mv dist-prod.bak-<时间戳> dist-prod
sudo systemctl reload nginx
```

构建 env：仓库无 `.env.production`，`client.ts` 里 `baseURL` 硬编码 `/api/v1`，
所以裸 `npm run build` 即同源包，不需要设 `VITE_API_BASE_URL`。

验证清单（实测有效）：`curl -s http://127.0.0.1/<path> | grep -o 'assets/index-[^"]*\.js'`
与磁盘对比；浏览器强刷目标页核对新文案 testid。

**坑（2026-08-27 已踩）**：worktree 基于的本地 `origin/main` 引用可能落后于
远端——构建前必 fetch，并用
`git merge-base --is-ancestor <目标PR mergeCommit> origin/main`
校验目标 PR 确实在基线里（曾打出不含当日 PR 的旧包）。

## 2. 脚本目录 scan 与版本核验

scan 只有 HTTP 路由，没有 CLI 模块（`backend/scripts/` 下无 `scan.py`）：

```bash
curl -s -H "$AUTH" -X POST http://127.0.0.1:8000/api/v1/scripts/scan \
  | jq '.data | {created, skipped, conflicts, deactivated}'
```

- **何时需要**：`git diff <上次部署commit>..HEAD -- backend/agent/scripts/ tool_manifest.json`
  非空才需要跑；为空是 no-op。**manifest-only 变更（`--register` 登记 / `retired` 翻转）也要
  scan**——只 diff 族树会漏（#3278；Phase 3 起 scan 的注册输入 = manifest + 站点包源）。
- **scan 只写控制面注册表**：它不往主机送文件。新版本要**对主机生效**必须先
  `--publish` 发包到站点 `packages/`（未发包 scan 得 `package_missing`），Agent 侧在
  派发/预检时经 `tools_cache` 整包核验拉取预热（ADR-0051 Phase 3 起**脚本不随 hot-update
  分发**，§3 的热更新只送代码与 resources，不再送脚本）。
- **scan 幂等**：seed 预建版本显示 created=0/skipped 是正常，勿误判未注册；conflicts 出现时先 `sha256sum` 比对磁盘 vs DB，再决定是否 `?force_rebaseline=true`（需无在途 PlanRun）。
- **版本号无 v 前缀**：DB `script.version` 存 `2.3.4` 形式（scan 剥 v）。
- **ADR-0051 Phase 3 起 scan 的输入 = `tool_manifest.json` + 站点 `packages/`**（不再扫描检出目录）：响应新增 `package_missing`（未发布）/ `unregistered_active`（活跃行不在 manifest，只报告）；退役 = manifest `retired:true` + scan；`agent-code` 载荷不再含 `scripts/`（主机上的旧目录随热更新清掉，脚本从 `tools_cache` 执行）。
- **脚本发包命令**：改族树后先 `venv/bin/python tools/dev/check_script_packages.py --register`（否则 `tool-manifest` 门禁红），合入后运行 `--publish --packages-root /mnt/stp-aee/packages` 把 tar.gz 与 manifest 副本发到站点包源，再执行上方 scan。历史 Phase 2a `package_sha256` 回填与等价核验命令见 [troubleshooting-and-notes.md](troubleshooting-and-notes.md)「专题参考 C」。

## 3. Agent fleet 热更新

**先单机 canary，再批量**——批量脚本没有 `--dry-run`，也没有单机参数：

```bash
# 1) canary：任取一台 ONLINE host，成功回 {"ok":true,...,"code_version":"<期望>"}
curl -s -H "$AUTH" -X POST http://127.0.0.1:8000/api/v1/hosts/<host_id>/hot-update | jq .
# 2) 校验该台 agent_code_sync_status 变 matched、心跳新鲜、设备数未掉，再批量：
set -a && . ./.env.backend && set +a
PYTHONPATH=. venv/bin/python -m backend.scripts.batch_hot_update --direct
```

- `--direct` 走 SSH（不受登录限流）；默认**跳过有活跃 job 的 host**，`--include-active` 才纳入。
- **判据是 digest，不是 revision**（ADR-0040 v1.1；`docs/operations/agent-version-and-hot-update.md` §1）：
  `agent_code_sync_status` 只由 code artifact digest 决定，`agent_code_revision` /
  `expected_code_revision` 是**溯源文本**（`expected` 取仓库 HEAD，任何不动 `backend/agent/**`
  的提交都会让它前进）。期望 revision 仍可用
  `backend.services.host_updater.get_agent_code_version()` 取值，但**别拿它判等**。
- **desired digest = 现算发布根 `backend/agent/` 树**（Phase 1 起不再读开发工作树——并行会话碰
  仓根不会再让全 fleet drift，2026-09-22 那类事故形态（工作树临时文件 → 全 fleet drift）已消除；
  drift 只剩「发布根被手改」或「bundle 构建时工作树不干净」）。见到整片 drift：先 `cmp -r` 发布根
  与 `stp-releases/<rev>` 原树，再查最近一次构建源。
- **自愈路径**：收敛成功后远端脚本执行 `write-digest`，写入的是**控制面现算的 desired
  digest**（不是主机自算），所以一次成功推送必然把该台置 `matched`（`host_updater.py:370-373`）。
- **实测 ~3s/台**（2026-09-22：canary `duration_ms=3068`；48 台批量约 4 分钟，
  `SUMMARY ok=48 converged=1 fail=0 skipped=0`。旧稿写的「约 20s/台」已过时）。
  stdout 是块缓冲，重定向到文件时日志会长时间为空，**进度看 DB/API 的分布，别盯日志**。
- 推 `backend/agent/` 源码树 → 各 host `/opt/stability-test-agent/agent/`，自动重启 Agent。
  code 载荷口径 = 整棵 agent 树 −（`tests/`、`test_*.py`、`__pycache__`、`resources/**`、
  **`scripts/`**（ADR-0051 Phase 3 起，`host_updater._TAR_EXCLUDES`）、`VERSION`/`ARTIFACT_DIGEST*`/`.env`）
  ⇒ **脚本不在这份载荷里**：新版本经「`--register` → `--publish` → scan → verify_scripts
  拉包预热」链生效（`script-version-lifecycle` §A）；判断脚本版本到位不要用
  `script-presence` 的 `missing=0`（无 Plan 引用的新版本不在账本全集内）。
- **带外文件与 `resources_digest`**：`resources/**` 受 `PROTECT_ONLY_PATHS = ["resources/***"]` 保护不被 `--delete` 清除，但 `resources/` 之外的带外文件仍会被清除；此外 `agent_resources_digest` 是控制面写入的意图值而非主机实测，执行者不得只凭徽标判断带外资源字节一致（48 台实测探针与 #3128 机理见 [troubleshooting-and-notes.md](troubleshooting-and-notes.md)「专题参考 B」）。
- **不要**在 hot-update 未返回成功时抢 `reload_config`（曾致 event_uploader 读到旧 flag）。
- **忙碌主机以平台判定为准**（2026-10-10 复核，#3669）：批量脚本 `batch_hot_update.py` 与热更新接口都按 `job_instance.host_id` 且状态为 `PENDING` / `RUNNING` / `UNKNOWN` 判定忙碌，与主机详情接口的 `active_jobs` 同源。执行者不需要另写 SQL 预查忙碌主机。热更新接口回 `HOST_HAS_ACTIVE_JOBS` 时，执行者不得为了推进而加 `abort_running_jobs`。批量脚本默认跳过忙碌主机（`"skipped": "active_jobs"`）；run 结束后重跑同一命令即可补齐，已收敛的主机回 `converged`（2026-09-23 实测 `SUMMARY ok=11 converged=11 fail=0 skipped=37`）。
- **env-only 变更与 `STP_AGENT_SCRIPT_PACKAGES`**：digest 相等时 env-only 变更会返回 `nothing-to-converge`，改同步到 Agent 的 env 键时执行者必须使用 `batch_hot_update --direct --force`（历史 Phase 2b 脚本包执行开关灰度验证步骤见 [troubleshooting-and-notes.md](troubleshooting-and-notes.md)「专题参考 C」）。
- **渲染 env 面 / 退役键变更 ⇒ 本批 hot-update 必须 `--force`**（#3356 候选 3）：diff 触及 `backend/services/agent_env_sync.py`（渲染键与 `RETIRED_ENV_KEYS` 全在其中）即适用；`check-deploy-readiness.py --diff-base <部署基线>` 会给 WARN 提示。退役键经 wrapper `sync-env --retired-keys-b64` 删除主机 `.env` 残留行（同一次 sync-env 调用，不需要单独跑），删除清单看响应 `env_keys_retired`。**首次携带该参数前，目标机必须先经 `update_agent.yml` 装上新 wrapper**——旧 wrapper 缺 `sync-env/retired-keys` 能力时，远端脚本在任何写动作之前 fail-closed 并提示装 wrapper（#2319 同款能力判据）。

## 4. 版本门控顺序（强制）

1. 先推 Agent → 2. 确认 `agent_code_sync_status` 多 matched → 3. 再设 `STP_AGENT_MIN_VERSION`。
   反序 → 旧 Agent claim 426、PENDING 积压。

## 5. 回滚路径（引用审计结论）

- 回滚 = 控制面 agent 源码树切旧 revision + 重发热更新（两步非原子，无一键入口）。
- 前置检查三要素见 `docs/operations/2026-08-27-agent-rollback-readiness-audit.md`。
- 真实回滚完成后在 runbook §5 表格追加记录行。

## 6. 已知坑速查

如果部署或排障中遇到以下特定场景，执行者必须读取 [troubleshooting-and-notes.md](troubleshooting-and-notes.md)（本节不常驻全文）：

- SP Flash Tool 主机缺库（平台 provisioning 与 Debian 13 `t64` 复查逃生阀）；
- CLI 触发 `run_sweep` 被拒（`SweepNotReadyError`）与 `POST /api/v1/script-presence/refresh-all` 立即全量重采；
- `resources/` 保护边界、载荷根未跟踪文件、本地 ref 陈旧、MLD 型号拼写。

## 7. 校准记录

历次端到端真机校准台账（2026-08-27 至 2026-10-14）归档在同目录 [calibration-log.md](calibration-log.md)。执行者在发现现场与本文不符并修改本文后，必须在同 PR 于该文件追加一条校准记录行。

## 踩坑守卫（负向约束）

- 部署源守卫（`tools/dev/check-deploy-source.sh`）**现在管的是 bundle 的构建源**：构建前不过
  就停（非 `main` / 有未提交改动 / 载荷根 `backend/agent/` 未跟踪文件 / schema 超前 head 或修订未知，
  判据不变；库落后 WARN 语义同旧）。unit 侧：alembic 对齐是**硬** `ExecStartPre`（`upgrade head` +
  `check_alembic_at_head.py`，无减号）；checkout 时代的软守卫 `ExecStartPre=-check-deploy-source.sh`
  已随 Phase 1 从 unit 移除（发布根无 `.git`，留着只产噪声）；发布根内容以 `release-manifest.json`
  的 digest 为准；
- **禁止直连生产库手动 `alembic upgrade`**——迁移走代码与 PR 流程（§1 step 3）；
- scan `conflicts` 出现时先 `sha256sum` 比对磁盘 vs DB，再决定是否
  `?force_rebaseline=true`（且需无在途 PlanRun）；seed 预建版本 created=0/skipped 是
  正常，勿误判未注册（§2）；
- **DB `active` / `matched` 都不等于「新脚本版本已生效」**：ADR-0051 Phase 3 起脚本从
  `tools_cache` 的包执行、不随 hot-update 走——生效链 = `--register` → `--publish` →
  scan → verify_scripts 拉包预热（§2 + `script-version-lifecycle` §A）；判断到位不要用
  `script-presence` 的 `missing=0`（无 Plan 引用的版本不在账本全集内）；
- 带外文件：`resources/**` 由 `PROTECT_ONLY_PATHS` 保护（§6 已修正在案），但
  `resources/` 之外的带外文件仍会被 `--delete` 抹掉——部署前确认无此类残留或放到热更新之后；
- **`agent_resources_digest` 是「自报意图」，不得当「实测到位」用**：`write-digest` 只校验格式、
  主机从不重算。要判 resources 真到位必须自算比对（§3 的探针；机制缺口见 #3128）。同理，
  `resources_digest` 一致而实际偏离时平台**不会**自愈——发现偏离要连同「为什么没测出来」一起记；
- **刷机前置缺库走平台 provisioning，不手敲 apt**：`POST /api/v1/hosts/{id}/flash-prereqs/ensure`
  （ansible `ensure_flash_prereqs.yml`，含 t64 兜底与 dialout/udev 归位；ADR-0037 D5）。
  手敲 apt 只是平台不可用时的逃生阀（§6 行内给了带 t64 说明的写法）；
- **不要**在 hot-update 未返回成功时抢 `reload_config`（曾致 event_uploader 读到旧
  flag）；
- 版本门控顺序强制：先推 Agent → 确认 `agent_code_sync_status` 多 matched → 再设
  `STP_AGENT_MIN_VERSION`；反序会让旧 Agent claim 426、PENDING 积压（§4）。
