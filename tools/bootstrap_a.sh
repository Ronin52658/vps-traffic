#!/bin/sh
# @@common@@
agent_main() {
  set -eu
  agent_setup
  if [ "$#" -eq 0 ]; then
    # 通过管道执行时，标准输入是脚本本身，配对信息只能从终端读取。
    saved=$(stty -g 2>/dev/null < /dev/tty) || {
      echo '无交互终端，请从面板复制无人值守安装命令' >&2; exit 1
    }
    trap 'stty "$saved" < /dev/tty; printf "\n" >&2' EXIT
    trap 'exit 1' HUP INT TERM
    stty -echo < /dev/tty
    printf '请粘贴面板的配对信息（域名和注册码，输入隐藏），然后回车：' >&2
    IFS=' ' read -r host code extra < /dev/tty || exit 1
    stty "$saved" < /dev/tty
    trap - EXIT HUP INT TERM
    printf '\n' >&2
    [ -z "$extra" ] || { echo '配对信息格式错误' >&2; exit 1; }
    set -- "$host" "$code"
  fi
  [ "$#" -eq 2 ] || { echo '请复制面板中的完整命令' >&2; exit 1; }
  case "$1" in ''|*[!a-zA-Z0-9.:-]*) echo '域名无效' >&2; exit 1 ;; esac
  printf '%s\n' "$1" | grep -Eq '^[A-Za-z0-9][A-Za-z0-9.-]*(:[0-9]{1,5})?$' || exit 1
  [ "${#2}" = 22 ] || { echo '注册码长度无效' >&2; exit 1; }
  case "$2" in *[!a-zA-Z0-9_-]*) echo '注册码无效' >&2; exit 1 ;; esac
  server="https://$1"
  # 先下载并验证，断网或镜像损坏不消耗注册码。
  agent_download
  # 同一面板重置 Token 后重新配对时，保留仍然存在的指定网卡。
  # 只解析 SERVER 和 IFACE，不执行旧配置，不沿用旧凭据或上报间隔。
  conf=/etc/vps-traffic/agent.conf
  old_iface=""
  if [ -f "$conf" ]; then
    old_iface=$(LC_ALL=C awk -v target="$server" '
      function endpoint(url) { sub(/\/$/, "", url); sub(/:443$/, "", url); return tolower(url) }
      /^(SERVER|IFACE)=/ {
        value=substr($0, index($0, "=")+1)
        sub(/[[:space:]]+$/, "", value)
        if (value ~ /^".*"$/) value=substr(value, 2, length(value)-2)
        if ($0 ~ /^SERVER=/) server=value
        else iface=value
      }
      END {
        if (endpoint(server)==endpoint(target) && iface!="auto" && iface!="." && iface!=".." &&
            length(iface)<=15 && iface ~ /^[A-Za-z0-9_.@:-]+$/) print iface
      }' "$conf")
  fi
  # 新面板会在核销前拒绝版本冲突；旧面板仍需在响应后检查。
  printf '{"code":"%s","commit":"%s","install_sha256":"%s"}' "$2" "$ref" "$ih" > "$d/request"
  status=""
  enroll() {
    if [ "${VT_DOWNLOADER:-}" != wget ] && command -v curl >/dev/null 2>&1; then
      status=$(curl -qsS --connect-timeout 5 -m 20 -H 'Content-Type: application/json' \
        --data-binary "@$d/request" -o "$d/reply" -w '%{http_code}' "$server/api/enroll") || return 1
      [ "$status" = 200 ]
    else
      wget -q --server-response --https-only --max-redirect=0 -T 20 -t 1 --header='Content-Type: application/json' \
        --post-file="$d/request" -O "$d/reply" "$server/api/enroll" 2>"$d/headers" || {
          status=$(awk '$1 ~ /^HTTP\// {s=$2} END {print s}' "$d/headers")
          return 1
        }
    fi
  }
  if ! enroll; then
    case "$status" in
      409) echo '安装站与面板版本不一致，请同步版本或使用完整校验命令' >&2 ;;
      429) echo '注册请求过多，请稍后再试' >&2 ;;
      *) echo '注册失败，请检查面板连接及注册码，必要时重新生成' >&2 ;;
    esac
    exit 1
  fi
  IFS=' ' read -r token interval commit expected extra < "$d/reply" || exit 1
  [ -z "$extra" ] && [ "$commit" = "$ref" ] && [ "$expected" = "$ih" ] || {
    echo '面板与安装站版本不一致，请改用完整校验命令' >&2; exit 1
  }
  # 在独立的子 shell 内载入已校验的安装器。长期 Token 不进入外部进程参数。
  (
    set +u
    set -- --agent-file "$d/agent.sh" --server "$server" --token "$token" --interval "$interval"
    if [ -n "$old_iface" ] && [ -f "/sys/class/net/$old_iface/ifindex" ]; then
      set -- "$@" --iface "$old_iface"
    fi
    . "$d/install.sh"
  )
}
agent_main "$@"
