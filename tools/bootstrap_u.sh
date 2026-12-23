#!/bin/sh
# @@common@@
upgrade_main() {
  set -eu
  agent_setup
  [ "$#" -eq 0 ] || { echo '升级命令不需要参数' >&2; exit 1; }
  [ -f /etc/vps-traffic/agent.conf ] || {
    echo '未找到 Agent 配置，请先使用面板中的安装命令' >&2; exit 1
  }
  agent=/opt/vps-traffic/agent.sh
  if [ -f "$agent" ] && [ "${FORCE:-0}" != 1 ] &&
      echo "$ah  $agent" | sha256sum -c - >/dev/null 2>&1; then
    systemctl is-active --quiet vps-traffic-agent || {
      echo 'Agent 版本匹配，但服务未运行或状态查询失败，请检查 systemctl status vps-traffic-agent' >&2
      exit 1
    }
    echo 'Agent 已是安装站指定版本，无需升级'
    return 0
  fi
  agent_download
  sh "$d/install.sh" --agent-file "$d/agent.sh" --upgrade
}
upgrade_main "$@"
