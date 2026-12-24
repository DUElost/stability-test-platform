#!/usr/bin/env bash
# STP 控制面阶段 B 切换规范化向导（后端原子切 current + 重启 + /health 轮询 + 可选前端同盘双 rename）
#
# 对应 SOP：.claude/skills/control-plane-deploy/SKILL.md §0.5 阶段 B / §1 步 4 / §1.5。
# 支持双模式：
#   - 人工交互（默认）：每段高危动作前 y/N 确认；
#   - 授权 Agent（--yes）：跳过交互确认，仍强制执行全量前置守卫、健康轮询与失败硬停；
#   - 只读演练（--dry-run）：只打印将执行的命令与回滚命令，不改任何文件或服务。

set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=tools/ops/wizard_lib.sh
source "${SCRIPT_DIR}/wizard_lib.sh"

REV=""
RELEASES_ROOT="/home/debian13/stp-releases"
REPO_ROOT="/home/debian13/stability-test-platform"
FRONTEND_DIST="/tmp/stp-deploy/frontend/dist"
WITH_FRONTEND=0
HEALTH_URL="http://127.0.0.1:8000/health"
FRONTEND_URL="http://127.0.0.1/"
HEALTH_TIMEOUT=30
HAS_MIGRATIONS=0
SERVICE_RESTART_CMD="sudo systemctl restart stability-backend"
SERVICE_ACTIVE_CMD="systemctl is-active stability-backend"
NGINX_RELOAD_CMD="sudo systemctl reload nginx"

usage() {
  cat <<'EOF'
用法：
  bash tools/ops/wizard_control_plane_cutover.sh --rev <rev> [选项]

必填：
  --rev <rev>                 目标发布目录名（位于 <releases-root>/<rev>）

常用选项：
  --with-frontend             后端健康后再执行前端同盘双 rename 换包与 reload nginx
  --has-migrations            标记本次包含新增 Alembic 迁移（在回滚命令中输出迁移告警）
  --yes                       已获本次部署授权的非交互模式（供授权 Agent 调用）
  --dry-run                   只读演练：校验前置并打印全部命令，不改生产状态
  --no-clear                  不清屏（保留全过程终端输出）

路径与命令覆盖（多站点或测试夹具使用）：
  --releases-root <dir>       发布根目录（默认 /home/debian13/stp-releases）
  --repo-root <dir>           共享检出根目录（默认 /home/debian13/stability-test-platform）
  --frontend-dist <dir>       前端构建产物目录（默认 /tmp/stp-deploy/frontend/dist）
  --health-url <url>          后端健康检查地址（默认 http://127.0.0.1:8000/health）
  --frontend-url <url>        前端入口核对地址（默认 http://127.0.0.1/）
  --health-timeout <sec>      后端重启后 /health 轮询秒数（默认 30）
  --service-restart-cmd <cmd> 覆盖后端重启命令（默认 sudo systemctl restart stability-backend）
  --service-active-cmd <cmd>  覆盖后端活跃检查命令（默认 systemctl is-active stability-backend）
  --nginx-reload-cmd <cmd>    覆盖 nginx 重载命令（默认 sudo systemctl reload nginx）
  -h, --help                  显示帮助
EOF
}

parse_args() {
  while (( $# > 0 )); do
    case "$1" in
      --rev)
        [[ $# -ge 2 ]] || { wizard_fail "--rev 缺少参数"; exit 2; }
        REV="$2"; shift 2 ;;
      --releases-root)
        [[ $# -ge 2 ]] || { wizard_fail "--releases-root 缺少参数"; exit 2; }
        RELEASES_ROOT="$2"; shift 2 ;;
      --repo-root)
        [[ $# -ge 2 ]] || { wizard_fail "--repo-root 缺少参数"; exit 2; }
        REPO_ROOT="$2"; shift 2 ;;
      --frontend-dist)
        [[ $# -ge 2 ]] || { wizard_fail "--frontend-dist 缺少参数"; exit 2; }
        FRONTEND_DIST="$2"; shift 2 ;;
      --with-frontend)
        WITH_FRONTEND=1; shift ;;
      --has-migrations)
        HAS_MIGRATIONS=1; shift ;;
      --health-url)
        [[ $# -ge 2 ]] || { wizard_fail "--health-url 缺少参数"; exit 2; }
        HEALTH_URL="$2"; shift 2 ;;
      --frontend-url)
        [[ $# -ge 2 ]] || { wizard_fail "--frontend-url 缺少参数"; exit 2; }
        FRONTEND_URL="$2"; shift 2 ;;
      --health-timeout)
        [[ $# -ge 2 ]] || { wizard_fail "--health-timeout 缺少参数"; exit 2; }
        HEALTH_TIMEOUT="$2"; shift 2 ;;
      --service-restart-cmd)
        [[ $# -ge 2 ]] || { wizard_fail "--service-restart-cmd 缺少参数"; exit 2; }
        SERVICE_RESTART_CMD="$2"; shift 2 ;;
      --service-active-cmd)
        [[ $# -ge 2 ]] || { wizard_fail "--service-active-cmd 缺少参数"; exit 2; }
        SERVICE_ACTIVE_CMD="$2"; shift 2 ;;
      --nginx-reload-cmd)
        [[ $# -ge 2 ]] || { wizard_fail "--nginx-reload-cmd 缺少参数"; exit 2; }
        NGINX_RELOAD_CMD="$2"; shift 2 ;;
      --yes)
        WIZARD_YES=1; shift ;;
      --dry-run)
        WIZARD_DRY_RUN=1; shift ;;
      --no-clear)
        WIZARD_NO_CLEAR=1; shift ;;
      -h|--help)
        usage; exit 0 ;;
      *)
        wizard_fail "未知参数：$1"
        usage >&2
        exit 2 ;;
    esac
  done

  if [[ -z "$REV" ]]; then
    wizard_fail "缺少必填参数 --rev <rev>"
    usage >&2
    exit 2
  fi
  if [[ "$REV" == */* || "$REV" == "." || "$REV" == ".." ]]; then
    wizard_fail "--rev 必须是单层目录名，不得包含 '/' 或 '..'：$REV"
    exit 2
  fi
  if ! [[ "$HEALTH_TIMEOUT" =~ ^[1-9][0-9]*$ ]]; then
    wizard_fail "--health-timeout 必须是正整数：$HEALTH_TIMEOUT"
    exit 2
  fi
}

_extract_js_entry() {
  grep -oE 'assets/index-[^"]+\.js' | head -n 1 || true
}

_poll_health() {
  local deadline=$((SECONDS + HEALTH_TIMEOUT))
  while (( SECONDS < deadline )); do
    local rem=$((deadline - SECONDS))
    local req_timeout=$((rem < 3 ? rem : 3))
    local conn_timeout=$((req_timeout < 2 ? req_timeout : 2))
    if curl -sf --connect-timeout "$conn_timeout" --max-time "$req_timeout" "$HEALTH_URL" >/dev/null 2>&1; then
      return 0
    fi
    (( SECONDS < deadline )) && sleep 1
  done
  return 1
}

_check_frontend_entry() {
  local expected="$1"
  local actual
  actual=$(curl -sf --connect-timeout 2 --max-time 5 "$FRONTEND_URL" | _extract_js_entry)
  if [[ -n "$actual" && "$actual" == "$expected" ]]; then
    wizard_note "线上前端入口与构建一致：${actual}"
    return 0
  fi
  wizard_fail "线上前端入口不匹配：expected=${expected} actual=${actual:-<empty>}"
  return 1
}

run_cutover() {
  parse_args "$@"

  if [[ "$WITH_FRONTEND" == "1" ]]; then
    WIZARD_TOTAL_STAGES=4
  else
    WIZARD_TOTAL_STAGES=3
  fi

  local target_dir="${RELEASES_ROOT}/${REV}"
  local current_link="${RELEASES_ROOT}/current"
  local current_tmp="${RELEASES_ROOT}/current.tmp"
  local old_target=""
  local old_rev_label="<unknown>"
  local ts
  ts=$(date +%Y%m%d-%H%M%S)
  local expected_js=""
  local before_js=""
  local bak_name="dist-prod.bak-${ts}"

  wizard_banner \
    "STP 控制面阶段 B 切换向导" \
    "target=${target_dir} | with_frontend=${WITH_FRONTEND}"

  # ── Stage 1: 只读前置核验 ────────────────────────────────────────────────
  wizard_stage "只读前置核验"

  if [[ ! -d "$target_dir" ]]; then
    wizard_fail "目标发布目录不存在：${target_dir}"
    exit 1
  fi
  if [[ ! -f "${target_dir}/release-manifest.json" ]]; then
    wizard_fail "目标目录缺少 release-manifest.json：${target_dir}"
    exit 1
  fi
  if [[ -e "${target_dir}/DO-NOT-SWITCH.txt" ]]; then
    wizard_fail "发现禁止切换标记：${target_dir}/DO-NOT-SWITCH.txt"
    cat "${target_dir}/DO-NOT-SWITCH.txt" >&2
    exit 1
  fi
  if [[ ! -f "${RELEASES_ROOT}/env.backend" ]]; then
    wizard_fail "站点 env 真身缺失（ADR-0051 D6）：${RELEASES_ROOT}/env.backend"
    exit 1
  fi
  if [[ ! -L "${target_dir}/.env.backend" ]]; then
    wizard_fail "目标 .env.backend 必须是指向站点 ../env.backend 的符号链接（违反 ADR-0051 D6，不得为普通文件或缺失）：${target_dir}/.env.backend"
    exit 1
  fi
  if [[ ! -e "${target_dir}/.env.backend" ]]; then
    wizard_fail "目标 .env.backend 符号链接悬空（指向不存在的目标）：${target_dir}/.env.backend"
    exit 1
  fi

  local env_real site_env_real repo_env_real
  env_real=$(readlink -f "${target_dir}/.env.backend")
  site_env_real=$(readlink -f "${RELEASES_ROOT}/env.backend")
  repo_env_real=$(readlink -f "${REPO_ROOT}/.env.backend" 2>/dev/null || true)
  if [[ -n "$repo_env_real" && "$env_real" == "$repo_env_real" ]]; then
    wizard_fail "目标 .env.backend 指向开发仓根文件（违反 ADR-0051 D6）：${env_real}"
    exit 1
  fi
  if [[ "$env_real" != "$site_env_real" ]]; then
    wizard_fail "目标 .env.backend 未指向站点 env 真身（违反 ADR-0051 D6）：actual=${env_real} expected=${site_env_real}"
    exit 1
  fi

  local target_real
  target_real=$(readlink -f "$target_dir")
  if [[ -L "$current_link" || -d "$current_link" ]]; then
    old_target=$(readlink -f "$current_link")
    old_rev_label=$(basename "$old_target")
  fi

  if [[ -n "$old_target" && "$target_real" == "$old_target" ]]; then
    wizard_fail "目标 --rev（${REV}）与当前 current 指向相同（${old_target}），拒绝无意义同 rev 切流"
    exit 1
  fi

  wizard_ok "目标目录校验通过：${target_dir}"
  wizard_say "当前基线：${old_target:-<none>} (${old_rev_label})"
  wizard_say "目标 env 真身：${env_real}"

  if [[ "$WITH_FRONTEND" == "1" ]]; then
    if [[ ! -f "${FRONTEND_DIST}/index.html" ]]; then
      wizard_fail "前端构建产物不存在：${FRONTEND_DIST}/index.html"
      exit 1
    fi
    expected_js=$(_extract_js_entry < "${FRONTEND_DIST}/index.html")
    if [[ -z "$expected_js" ]]; then
      wizard_fail "无法从 ${FRONTEND_DIST}/index.html 解析入口 JS 文件名（assets/index-*.js）"
      exit 1
    fi
    if [[ -f "${REPO_ROOT}/frontend/dist-prod/index.html" ]]; then
      before_js=$(_extract_js_entry < "${REPO_ROOT}/frontend/dist-prod/index.html")
    fi
    wizard_ok "前端构建产物校验通过：before=${before_js:-<none>} -> target=${expected_js}"
  fi

  # ── Stage 2: 切换后端 current 并重启 ─────────────────────────────────────
  wizard_stage "切换后端 current 并重启服务"
  wizard_step "将 ${current_link} 原子切换至 ${target_dir}"
  wizard_step "执行 ${SERVICE_RESTART_CMD} 并轮询 ${HEALTH_URL}（超时 ${HEALTH_TIMEOUT}s）"

  if ! wizard_confirm "确认切换生产控制面 current 至 ${REV} 并重启后端服务？"; then
    exit 1
  fi

  if ! wizard_run ln -sfn "$target_dir" "$current_tmp"; then
    [[ "$WIZARD_DRY_RUN" != "1" ]] && rm -f "$current_tmp"
    wizard_fail "创建临时链接 ${current_tmp} 失败（current 未改动），硬停。"
    exit 1
  fi
  if ! wizard_run mv -Tf "$current_tmp" "$current_link"; then
    [[ "$WIZARD_DRY_RUN" != "1" ]] && rm -f "$current_tmp"
    wizard_fail "原子切换 ${current_link} 失败（current 未改动，已清理 ${current_tmp}），硬停。"
    exit 1
  fi

  # 仅在 current 已切换（或 dry-run 演练通过此步）后登记后端回滚命令
  if [[ -n "$old_target" ]]; then
    if [[ "$HAS_MIGRATIONS" == "1" ]]; then
      wizard_add_rollback "# ⚠ 本次含新增 DB 迁移：旧 rev 的 ExecStartPre 不认识新修订，切回旧 rev 前必须经 Owner 裁决迁移回退方案"
    fi
    wizard_add_rollback "ln -sfn '${old_target}' '${current_tmp}' && mv -Tf '${current_tmp}' '${current_link}' && ${SERVICE_RESTART_CMD}"
  fi

  if ! wizard_run bash -c "$SERVICE_RESTART_CMD"; then
    wizard_fail "后端重启失败，硬停（不得继续换前端）。"
    wizard_print_rollback
    exit 1
  fi

  if ! wizard_expect "后端服务处于 active 状态" bash -c "$SERVICE_ACTIVE_CMD >/dev/null"; then
    wizard_fail "后端服务未处于 active，硬停（不得继续换前端）。"
    wizard_print_rollback
    exit 1
  fi

  if ! wizard_expect "后端 /health 在 ${HEALTH_TIMEOUT}s 内返回健康" _poll_health; then
    wizard_fail "后端健康检查超时，硬停（不得继续换前端）。"
    wizard_print_rollback
    exit 1
  fi

  # ── Stage 3: 可选前端同盘双 rename 换包 ──────────────────────────────────
  if [[ "$WITH_FRONTEND" == "1" ]]; then
    wizard_stage "前端同盘双 rename 原子换包与 reload nginx"
    local fe_dir="${REPO_ROOT}/frontend"
    local dist_new="${fe_dir}/dist-new-${ts}"
    local dist_prod="${fe_dir}/dist-prod"
    local dist_bak="${fe_dir}/${bak_name}"

    wizard_step "先 cp -a 到仓库同盘目录，再执行双 rename 原子切换（禁止 /tmp 跨盘直 mv）"
    if ! wizard_confirm "确认替换 ${dist_prod} 并 reload nginx？"; then
      wizard_warn "后端已切换完成，前端换包已取消。"
      wizard_print_rollback
      exit 1
    fi

    if ! wizard_run mkdir -p "$fe_dir" \
      || ! wizard_run rm -rf "$dist_new" \
      || ! wizard_run cp -a "$FRONTEND_DIST" "$dist_new"; then
      [[ "$WIZARD_DRY_RUN" != "1" ]] && rm -rf "$dist_new"
      wizard_fail "准备同盘前端目录失败（原 dist-prod 未改动，已清理临时目录），硬停。"
      wizard_print_rollback
      exit 1
    fi

    local had_dist_prod=0
    if [[ -e "$dist_prod" ]]; then
      had_dist_prod=1
      if ! wizard_run mv -T "$dist_prod" "$dist_bak"; then
        [[ "$WIZARD_DRY_RUN" != "1" ]] && rm -rf "$dist_new"
        wizard_fail "备份原 dist-prod 失败（已清理临时目录），硬停。"
        wizard_print_rollback
        exit 1
      fi
    fi

    if ! wizard_run mv -T "$dist_new" "$dist_prod"; then
      wizard_fail "落位新 dist-prod 失败，尝试自动复原旧 dist-prod。"
      if [[ "$had_dist_prod" == "1" && "$WIZARD_DRY_RUN" != "1" && -e "$dist_bak" && ! -e "$dist_prod" ]]; then
        if mv -T "$dist_bak" "$dist_prod"; then
          wizard_warn "已自动将 ${dist_bak} 复原为 ${dist_prod}，线上前端目录未留空窗。"
        else
          wizard_fail "自动复原失败！请立即手动恢复：mv -T '${dist_bak}' '${dist_prod}'"
          wizard_add_rollback "mv -T '${dist_bak}' '${dist_prod}' && ${NGINX_RELOAD_CMD}"
        fi
      fi
      [[ "$WIZARD_DRY_RUN" != "1" ]] && rm -rf "$dist_new"
      wizard_print_rollback
      exit 1
    fi

    if [[ "$had_dist_prod" == "1" ]]; then
      wizard_add_rollback "cd '${fe_dir}' && mv -T dist-prod dist-prod.rollback-\$(date +%Y%m%d-%H%M) && mv -T '${bak_name}' dist-prod && ${NGINX_RELOAD_CMD}"
    fi

    if ! wizard_run bash -c "$NGINX_RELOAD_CMD"; then
      wizard_fail "nginx reload 失败，请按下方回滚命令恢复。"
      wizard_print_rollback
      exit 1
    fi
    if ! wizard_expect "线上前端入口 JS 匹配 ${expected_js}" _check_frontend_entry "$expected_js"; then
      wizard_fail "前端入口校验失败，请按下方回滚命令恢复前端。"
      wizard_print_rollback
      exit 1
    fi

    # 仅在 nginx reload 与前端入口校验全部通过后再裁剪旧备份；
    # 按备份目录名时间戳倒序保留，并显式排除本次刚生成的 $bak_name（不依赖目录 mtime，#4598）
    if [[ "$WIZARD_DRY_RUN" == "1" ]]; then
      wizard_note "[dry-run] 清理多余备份：按名称时间戳仅保留最近 2 个 ${fe_dir}/dist-prod.bak-*（强制保留 ${bak_name}）"
    else
      local keep_others=1
      [[ "$had_dist_prod" == "1" ]] || keep_others=2
      local other_baks
      other_baks=$(
        find "$fe_dir" -maxdepth 1 -mindepth 1 -name 'dist-prod.bak-*' -printf '%f\n' 2>/dev/null \
          | grep -Fxv -- "$bak_name" \
          | LC_ALL=C sort -r \
          | tail -n +"$((keep_others + 1))" || true
      )
      if [[ -n "$other_baks" ]]; then
        while IFS= read -r b; do
          [[ -n "$b" ]] && rm -rf "${fe_dir}/${b}"
        done <<< "$other_baks"
      fi
    fi
  fi

  # ── Final Stage: 汇总 ────────────────────────────────────────────────────
  wizard_stage "阶段 B 切换摘要"
  wizard_say "后端 rev：${old_rev_label} -> ${REV}"
  if [[ "$WITH_FRONTEND" == "1" ]]; then
    wizard_say "前端入口：${before_js:-<none>} -> ${expected_js}（备份：${bak_name}）"
  fi
  wizard_finish "控制面阶段 B 切换完成（若涉及脚本变更请继续执行 SOP 阶段 B 第 4 步 scan 与阶段 C 热更新）"
}

run_cutover "$@"
exit 0
