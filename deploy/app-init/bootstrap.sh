#!/bin/bash
# Standalone entry point. Install this file as ~/bin/app-init.
set -euo pipefail
umask 077
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

foundation=layho/web-app-init-base-env
branch=main
fail() { printf '%s\n' "$*" >&2; exit 1; }

if [[ "${1:-}" == --help ]]; then
  printf '%s\n' '在 Mac 终端执行此文件。它会检查网络与权限、拉取应用基座并启动初始化。'
  exit 0
fi
[[ "$(uname -s)" == Darwin && "$EUID" != 0 ]] || fail '请在 macOS 上用普通管理员账户运行。'
[[ -t 0 ]] || fail '请在可交互的 Mac 终端运行。'

github_reachable() {
  local url
  for url in https://github.com/ https://api.github.com/; do
    curl --silent --fail --output /dev/null --connect-timeout 5 --max-time 10 "$@" "$url" || return 1
  done
}

proxy="${BASE_GITHUB_PROXY-${APP_INIT_PROXY-http://127.0.0.1:7897}}"
[[ "$proxy" =~ ^http://([A-Za-z0-9.-]+|\[[0-9a-fA-F:]+\]):[0-9]{1,5}/?$ ]] ||
  fail 'GitHub 代理格式无效，请提供不含凭据的 HTTP 代理地址。'
github_reachable --noproxy '' --proxy "$proxy" ||
  fail 'GitHub 代理不可用，请等待宿主网络诊断服务恢复后重试。'
export BASE_GITHUB_PROXY="$proxy" APP_INIT_PROXY="$proxy"
printf '%s\n' 'GitHub 网络检查通过。'

if ! xcode-select -p >/dev/null 2>&1; then
  xcode-select --install || true
  fail '请完成 macOS 命令行工具安装，再重新执行 app-init。'
fi
work="$(mktemp -d "${TMPDIR:-/tmp}/app-init.XXXXXXXX")"
trap 'rm -rf "$work"' EXIT
git init -q "$work"
export GIT_TERMINAL_PROMPT=0

git -C "$work" remote add origin "https://github.com/$foundation.git"
env no_proxy= NO_PROXY= git -C "$work" -c http.proxy="$proxy" -c http.version=HTTP/1.1 \
  -c credential.helper= fetch --quiet --depth=1 --no-tags origin "refs/heads/$branch" ||
  fail "无法下载公开基座 $foundation，请检查网络后重试。"
git -C "$work" checkout --quiet --detach FETCH_HEAD
printf '已拉取基座 %s\n' "$(git -C "$work" rev-parse HEAD)"
printf '%s\n' '将优先使用现有 GitHub SSH 凭据；如需 HTTPS 方式，请直接运行安装器并选择 --github-https。'
bash "$work/deploy/app-init/app-init" --install-deps
