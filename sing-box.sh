#!/usr/bin/env bash
set -euo pipefail

# NEU-campus-free 轻量引导脚本（Bootstrapper）
# 负责先下载核心安装脚本及多用户管理组件到临时目录，校验完整后再执行。

REPO_RAW_BASE="${REPO_RAW_BASE:-https://raw.githubusercontent.com/SkYFly2233/NEU-campus-free/main}"
GITHUB_PROXY=('https://hub.glowp.xyz/' 'https://proxy.vvvv.ee/')
BOOTSTRAP_FILES=('sing-box-core.sh' 'sb-user.py' 'sub_hub.py' 'admin-page.html' 'sub-hub.html' 'rules-hub.html' 'profiles-hub.html')

info() { echo -e "\033[32m\033[01m$*\033[0m"; }
warning() { echo -e "\033[31m\033[01m$*\033[0m" >&2; }

# 如果是从本地克隆仓库直接执行（且未强制远端拉取），直接复用同目录文件
if [ "${SB_FORCE_REMOTE:-0}" != '1' ] && [ -f "${BASH_SOURCE[0]:-}" ]; then
  LOCAL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd)"
  if [ -s "${LOCAL_DIR}/sing-box-core.sh" ] && [ -s "${LOCAL_DIR}/sb-user.py" ] && [ -s "${LOCAL_DIR}/admin-page.html" ]; then
    export SB_ASSET_DIR="$LOCAL_DIR"
    export REPO_RAW_BASE
    exec bash "${LOCAL_DIR}/sing-box-core.sh" "$@"
  fi
fi

# 检查可用下载工具
if command -v curl >/dev/null 2>&1; then
  DOWNLOADER='curl'
elif command -v wget >/dev/null 2>&1; then
  DOWNLOADER='wget'
else
  warning "未检测到 curl 或 wget，无法下载安装组件。"
  exit 1
fi

BOOTSTRAP_DIR="$(mktemp -d /tmp/sing-box-bootstrap.XXXXXX)"
cleanup_bootstrap() {
  rm -rf "$BOOTSTRAP_DIR"
}
trap cleanup_bootstrap EXIT INT QUIT TERM

validate_asset() {
  local name="$1"
  local file="$2"
  [ -s "$file" ] || return 1
  case "$name" in
    sing-box-core.sh|sb-user.py|sub_hub.py)
      head -n 1 "$file" | grep -q '^#!' || return 1
      ;;
    admin-page.html|sub-hub.html|rules-hub.html|profiles-hub.html)
      grep -qiE '<!doctype html>|<html' "$file" || return 1
      ;;
  esac
  return 0
}

fetch_url() {
  local url="$1"
  local dest="$2"
  if [ "$DOWNLOADER" = 'curl' ]; then
    curl -fsSL --connect-timeout 10 --max-time 60 -o "$dest" "$url" 2>/dev/null
  else
    wget --no-check-certificate -q --tries=2 -T 15 -O "$dest" "$url" 2>/dev/null
  fi
}

ACTIVE_PREFIX=''
PREFIX_RESOLVED=0

download_asset() {
  local name="$1"
  local dest="${BOOTSTRAP_DIR}/${name}"
  local url="${REPO_RAW_BASE%/}/${name}"
  local prefix=''

  # 优先复用前一个文件已验证可用的线路
  if [ "$PREFIX_RESOLVED" -eq 1 ]; then
    rm -f "$dest"
    if fetch_url "${ACTIVE_PREFIX}${url}" "$dest" && validate_asset "$name" "$dest"; then
      return 0
    fi
  fi

  # 依次尝试直连与 GitHub 反代代理
  local candidates=('' "${GITHUB_PROXY[@]}")
  for prefix in "${candidates[@]}"; do
    rm -f "$dest"
    if fetch_url "${prefix}${url}" "$dest" && validate_asset "$name" "$dest"; then
      ACTIVE_PREFIX="$prefix"
      PREFIX_RESOLVED=1
      return 0
    fi
  done

  rm -f "$dest"
  warning "下载组件失败：${name}（${url}）"
  return 1
}

info "正在下载安装组件..."
for ASSET in "${BOOTSTRAP_FILES[@]}"; do
  download_asset "$ASSET" || exit 1
done

# 规范核心脚本换行符，避免 Windows CRLF 导致 bash 报错
if grep -q $'\r' "${BOOTSTRAP_DIR}/sing-box-core.sh" 2>/dev/null; then
  tr -d '\r' < "${BOOTSTRAP_DIR}/sing-box-core.sh" > "${BOOTSTRAP_DIR}/sing-box-core.sh.lf"
  mv "${BOOTSTRAP_DIR}/sing-box-core.sh.lf" "${BOOTSTRAP_DIR}/sing-box-core.sh"
fi

chmod +x "${BOOTSTRAP_DIR}/sing-box-core.sh"

export SB_ASSET_DIR="$BOOTSTRAP_DIR"
export REPO_RAW_BASE

bash "${BOOTSTRAP_DIR}/sing-box-core.sh" "$@"
