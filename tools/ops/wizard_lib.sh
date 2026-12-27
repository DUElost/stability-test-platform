#!/usr/bin/env bash
# STP 运维向导公共库（双模式：默认人工交互 + --yes 授权非交互 + --dry-run 只读演练）
#
# 调用方在脚本开头 source 本文件，设置 WIZARD_TOTAL_STAGES 后按顺序调用
# wizard_banner / wizard_stage / wizard_confirm / wizard_run / wizard_expect / wizard_finish。

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  printf 'ERROR: wizard_lib.sh 仅供其他脚本 source，不得直接执行。\n' >&2
  exit 2
fi

WIZARD_DRY_RUN="${WIZARD_DRY_RUN:-0}"
WIZARD_YES="${WIZARD_YES:-0}"
WIZARD_NO_CLEAR="${WIZARD_NO_CLEAR:-0}"
WIZARD_TOTAL_STAGES="${WIZARD_TOTAL_STAGES:-0}"
_WIZARD_STAGE_INDEX=0
_WIZARD_ROLLBACK_LINES=()

if [[ -t 1 ]] && command -v tput >/dev/null 2>&1 && [[ "$(tput colors 2>/dev/null || echo 0)" -ge 8 ]]; then
  _W_BOLD=$(tput bold || true)
  _W_DIM=$(tput dim || printf '\033[2m')
  _W_RESET=$(tput sgr0 || true)
  _W_BLUE=$(tput setaf 4 || true)
  _W_GREEN=$(tput setaf 2 || true)
  _W_YELLOW=$(tput setaf 3 || true)
  _W_RED=$(tput setaf 1 || true)
else
  _W_BOLD=""
  _W_DIM=""
  _W_RESET=""
  _W_BLUE=""
  _W_GREEN=""
  _W_YELLOW=""
  _W_RED=""
fi

_wizard_clear() {
  [[ "$WIZARD_NO_CLEAR" == "1" ]] && return 0
  [[ "$WIZARD_YES" == "1" ]] && return 0
  [[ "$WIZARD_DRY_RUN" == "1" ]] && return 0
  [[ -t 1 ]] || return 0
  if command -v tput >/dev/null 2>&1 && tput clear 2>/dev/null; then
    return 0
  fi
  printf '\033[2J\033[3J\033[H'
}

_wizard_format_cmd() {
  local out="" arg
  for arg in "$@"; do
    out+="$(printf '%q' "$arg") "
  done
  printf '%s' "${out% }"
}

wizard_banner() {
  local title="$1"
  local subtitle="${2:-}"
  local mode="interactive"
  if [[ "$WIZARD_DRY_RUN" == "1" ]]; then
    mode="dry-run"
  elif [[ "$WIZARD_YES" == "1" ]]; then
    mode="non-interactive (--yes)"
  fi
  _wizard_clear
  printf '\n%s%s== %s ==%s\n' "$_W_BOLD" "$_W_BLUE" "$title" "$_W_RESET"
  printf '%s  stages=%s | mode=%s%s\n' "$_W_DIM" "$WIZARD_TOTAL_STAGES" "$mode" "$_W_RESET"
  if [[ -n "$subtitle" ]]; then
    printf '%s  %s%s\n' "$_W_DIM" "$subtitle" "$_W_RESET"
  fi
  printf '\n'
}

wizard_stage() {
  local name="$1"
  _wizard_clear
  _WIZARD_STAGE_INDEX=$((_WIZARD_STAGE_INDEX + 1))
  printf '\n%s%s▸ Stage %s/%s · %s%s\n' \
    "$_W_BOLD" "$_W_BLUE" "$_WIZARD_STAGE_INDEX" "$WIZARD_TOTAL_STAGES" "$name" "$_W_RESET"
}

wizard_say()  { printf '  %s\n' "$1"; }
wizard_step() { printf '  %s•%s %s\n' "$_W_BLUE" "$_W_RESET" "$1"; }
wizard_note() { printf '  %s%s%s\n' "$_W_DIM" "$1" "$_W_RESET"; }
wizard_ok()   { printf '  %s✓%s %s\n' "$_W_GREEN" "$_W_RESET" "$1"; }
wizard_warn() { printf '  %s⚠%s %s\n' "$_W_YELLOW" "$_W_RESET" "$1" >&2; }
wizard_fail() { printf '  %s✗%s %s\n' "$_W_RED" "$_W_RESET" "$1" >&2; }

wizard_add_rollback() {
  _WIZARD_ROLLBACK_LINES+=("$1")
}

wizard_print_rollback() {
  (( ${#_WIZARD_ROLLBACK_LINES[@]} )) || return 0
  printf '\n%s%s  回滚命令参考：%s\n' "$_W_BOLD" "$_W_YELLOW" "$_W_RESET"
  local line
  for line in "${_WIZARD_ROLLBACK_LINES[@]}"; do
    printf '    %s\n' "$line"
  done
}

# 不可逆动作门禁：
# - --dry-run：仅打印并放行演练
# - --yes：已获本次显式授权时放行
# - 交互 TTY：等待 y/Y 确认
# - 非 TTY 且未传 --yes：fail-closed 拒绝执行，避免挂起或静默越权
wizard_confirm() {
  local prompt="$1"
  if [[ "$WIZARD_DRY_RUN" == "1" ]]; then
    wizard_note "[dry-run] 跳过确认：$prompt"
    return 0
  fi
  if [[ "$WIZARD_YES" == "1" ]]; then
    wizard_note "[--yes] 已按本次授权确认：$prompt"
    return 0
  fi
  if [[ ! -t 0 ]]; then
    wizard_fail "非交互终端未传 --yes，拒绝越过确认门禁：$prompt"
    return 1
  fi
  local reply=""
  printf '  %s? %s [y/N]%s ' "$_W_YELLOW" "$prompt" "$_W_RESET"
  read -r reply || true
  if [[ "$reply" =~ ^[Yy]$ ]]; then
    return 0
  fi
  wizard_warn "操作已由执行者取消。"
  return 1
}

wizard_ask() {
  local var_name="$1"
  local prompt="$2"
  local default_val="${3:-}"
  if [[ ! -t 0 ]]; then
    if [[ -n "$default_val" ]]; then
      printf -v "$var_name" '%s' "$default_val"
      return 0
    fi
    wizard_fail "非交互终端缺少必需输入：$prompt"
    return 1
  fi
  local input=""
  if [[ -n "$default_val" ]]; then
    printf '  %s%s%s %s[%s]%s ' "$_W_BOLD" "$prompt" "$_W_RESET" "$_W_DIM" "$default_val" "$_W_RESET"
  else
    printf '  %s%s%s ' "$_W_BOLD" "$prompt" "$_W_RESET"
  fi
  read -r input || return 1
  [[ -z "$input" ]] && input="$default_val"
  printf -v "$var_name" '%s' "$input"
}

wizard_ask_secret() {
  local var_name="$1"
  local prompt="$2"
  if [[ ! -t 0 ]]; then
    wizard_fail "非交互终端不得交互读取敏感输入：$prompt"
    return 1
  fi
  local input=""
  printf '  %s%s%s ' "$_W_BOLD" "$prompt" "$_W_RESET"
  read -rs input || return 1
  printf '\n'
  printf -v "$var_name" '%s' "$input"
}

wizard_run() {
  local cmd_str
  cmd_str=$(_wizard_format_cmd "$@")
  if [[ "$WIZARD_DRY_RUN" == "1" ]]; then
    printf '  %s[dry-run]%s %s\n' "$_W_DIM" "$_W_RESET" "$cmd_str"
    return 0
  fi
  printf '  %s$%s %s\n' "$_W_DIM" "$_W_RESET" "$cmd_str"
  local rc=0
  "$@" || rc=$?
  if (( rc != 0 )); then
    wizard_fail "命令失败（exit=${rc}）：${cmd_str}"
    return "$rc"
  fi
  return 0
}

wizard_expect() {
  local desc="$1"
  shift
  local cmd_str
  cmd_str=$(_wizard_format_cmd "$@")
  if [[ "$WIZARD_DRY_RUN" == "1" ]]; then
    printf '  %s[dry-run] expect:%s %s (%s)\n' "$_W_DIM" "$_W_RESET" "$desc" "$cmd_str"
    return 0
  fi
  local rc=0
  "$@" || rc=$?
  if (( rc == 0 )); then
    wizard_ok "预期满足：${desc}"
    return 0
  fi
  wizard_fail "预期未满足（exit=${rc}）：${desc}"
  return "$rc"
}

wizard_finish() {
  local summary="$1"
  printf '\n%s%s✓ %s%s\n' "$_W_BOLD" "$_W_GREEN" "$summary" "$_W_RESET"
  wizard_print_rollback
  printf '\n'
}
