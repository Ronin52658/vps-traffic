#!/bin/sh
# 升级本机的 VPS 流量 Agent：沿用原来的面板地址、Token、网卡和上报间隔，流量数据不受影响
#
#   wget -qO- https://raw.githubusercontent.com/Ronin52658/vps-traffic/main/update.sh | sh
#   或：wget -q https://raw.githubusercontent.com/Ronin52658/vps-traffic/main/update.sh && bash update.sh
#
# GitHub 不可达时可复制面板“方法二”的批量升级命令，直接使用面板固定的版本。
# MIRROR 可指定自选的 HTTPS 镜像前缀。仅显式指定的镜像可提供版本清单。
# 从可信清单读取固定版本，分别下载并验证两个脚本，均通过后才执行升级。
# FORCE=1 可强制重装。最后一行才调用 main，避免管道中途断开执行半个脚本。
main() {
set -e

REPO="Ronin52658/vps-traffic"
MIRROR="${MIRROR:-}"
CONF=/etc/vps-traffic/agent.conf
AGENT=/opt/vps-traffic/agent.sh

say() { printf '%s\n' "$*"; }
die() { printf '升级失败：%s\n' "$*" >&2; exit 1; }

[ "$(id -u)" = "0" ] || die "请用 root 运行"
[ -f "$CONF" ] || die "这台还没装过 Agent（没有 $CONF），请用面板里这台服务器的安装命令"
command -v sha256sum >/dev/null 2>&1 || die "缺少 sha256sum（coreutils）"
if [ -n "$MIRROR" ]; then
  printf '%s' "$MIRROR" | grep -Eq '^https://[A-Za-z0-9.:/_-]+/$' || die "MIRROR 须为 https:// 开头、/ 结尾，例如 https://gh-proxy.com/"
fi

fetch() {   # 地址 保存到 [Accept]
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL --proto '=https' --connect-timeout 5 -m 20 -H "Accept: ${3:-*/*}" -o "$2" "$1"
  elif command -v wget >/dev/null 2>&1; then
    wget -q --https-only -T 15 -t 1 --header="Accept: ${3:-*/*}" -O "$2" "$1"
  else
    die "需要 curl 或 wget"
  fi
}

T=$(mktemp -d) || die "无法创建临时目录"
trap 'rm -f "$T/pin.json" "$T/install.sh" "$T/agent.sh"; rmdir "$T"' EXIT
RAW="https://raw.githubusercontent.com/$REPO"

# 1. 自动备用镜像不能同时提供脚本和校验值。原有 MIRROR 参数仅用于用户信任的源。
pick() { tr -d '\n' < "$T/pin.json" | sed -n "s/.*\"$1\": *\"\\([0-9a-f]*\\)\".*/\\1/p"; }
read_pin() {
  fetch "$1" "$T/pin.json" "application/vnd.github.raw+json" || return 1
  C=$(pick commit)
  H=$(pick install_sha256)
  A=$(pick agent_sha256)
  printf '%s' "$C" | grep -Eq '^[0-9a-f]{40}$' &&
    printf '%s' "$H" | grep -Eq '^[0-9a-f]{64}$' &&
    printf '%s' "$A" | grep -Eq '^[0-9a-f]{64}$'
}
if [ -n "$MIRROR" ] && read_pin "$MIRROR$RAW/main/agent_pin.json"; then
  say "已从指定镜像读取版本"
elif ! read_pin "$RAW/main/agent_pin.json"; then
  say "版本清单不可用，切换到 GitHub API"
  read_pin "https://api.github.com/repos/$REPO/contents/agent_pin.json?ref=main" ||
    die "无法获取可信版本清单，请使用面板“方法二”的批量升级命令"
fi
SHORT=$(printf '%s' "$C" | cut -c1-7)

# 2. 版本相同时不改动服务，但要让批量更新能发现上次安装后启动失败的机器。
if [ -f "$AGENT" ] && [ -n "$A" ] && [ "${FORCE:-0}" != 1 ]; then
  CUR=$(sha256sum "$AGENT" | awk '{print $1}')
  if [ "$CUR" = "$A" ]; then
    systemctl is-active --quiet vps-traffic-agent ||
      die "Agent 版本匹配，但服务未运行或状态查询失败，请检查 systemctl status vps-traffic-agent"
    say "已经是最新版本（$SHORT），无需升级"
    exit 0
  fi
fi

# 3. 同一个文件的下载和校验都成功，才可进入下一步。安装操作本身不重试。
verified() {
  file=$1 hash=$2
  set -- "$MIRROR"
  if [ -n "$MIRROR" ]; then set -- "$@" ''; fi
  for prefix in https://gh-proxy.com/ https://ghproxy.net/; do
    if [ "$prefix" != "$MIRROR" ]; then set -- "$@" "$prefix"; fi
  done
  for prefix do
    say "下载 $file  $prefix$RAW/$C/$file"
    if fetch "$prefix$RAW/$C/$file" "$T/$file" &&
       echo "$hash  $T/$file" | sha256sum -c -; then
      return 0
    fi
    say "$file 下载或校验失败" >&2
  done
  die "$file 所有来源均不可用，未执行安装"
}
verified install.sh "$H"
verified agent.sh "$A"
say "文件校验通过（$SHORT），开始升级…"
sh "$T/install.sh" --agent-file "$T/agent.sh" --upgrade
}

main "$@"
