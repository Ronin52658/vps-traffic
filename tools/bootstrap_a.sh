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
  printf '{"code":"%s"}' "$2" > "$d/request"
  enroll() {
    if command -v curl >/dev/null 2>&1; then
      status=$(curl -qfsS --connect-timeout 5 -m 20 -H 'Content-Type: application/json' \
        --data-binary "@$d/request" -o "$d/reply" -w '%{http_code}' "$server/api/enroll") || return 1
      [ "$status" = 200 ]
    else
      wget -q --https-only --max-redirect=0 -T 20 -t 1 --header='Content-Type: application/json' \
        --post-file="$d/request" -O "$d/reply" "$server/api/enroll"
    fi
  }
  enroll || { echo '注册失败，请检查面板连接及注册码，必要时重新生成' >&2; exit 1; }
  IFS=' ' read -r token interval commit expected extra < "$d/reply" || exit 1
  [ -z "$extra" ] && [ "$commit" = "$ref" ] && [ "$expected" = "$ih" ] || {
    echo '面板与安装站版本不一致，请改用完整校验命令' >&2; exit 1
  }
  # 在独立的子 shell 内载入已校验的安装器。长期 Token 不进入外部进程参数。
  (
    set +u
    set -- --agent-file "$d/agent.sh" --server "$server" --token "$token" --interval "$interval"
    . "$d/install.sh"
  )
}
agent_main "$@"
