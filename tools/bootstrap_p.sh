#!/bin/sh
# 由 tools/build_install_site.py 填入独立站点地址和面板包摘要。
# 管道输入可能被截断，整个函数解析结束后才开始操作。
panel_main() {
  set -eu
  base='@@base@@'
  hash='@@panel_sha256@@'
  [ "$(id -u)" = 0 ] || { echo '请用 root 运行' >&2; exit 1; }
  if [ "$#" -eq 0 ] && [ ! -f /etc/systemd/system/vps-traffic-panel.service ]; then
    # sh 的标准输入可能是下载中的脚本。明确从终端读取，避免把代码当作回答。
    if ! ( : </dev/tty ) 2>/dev/null; then
      echo '首次安装请提供域名，例如 sh -s -- --domain traffic.example.com' >&2
      exit 1
    fi
    printf '面板域名：' >&2
    IFS= read -r domain </dev/tty
    printf '监听端口 [8080]：' >&2
    IFS= read -r port </dev/tty
    printf '是否启用 Cloudflare 代理 [y/N]：' >&2
    IFS= read -r answer </dev/tty
    case "$answer" in
      y|Y|yes|YES) cf=on ;;
      ''|n|N|no|NO) cf=off ;;
      *) echo '请输入 y 或 n' >&2; exit 1 ;;
    esac
    set -- --domain "$domain" --port "${port:-8080}" --cloudflare "$cf"
  fi
  d=$(mktemp -d)
  trap 'rm -rf "$d"' EXIT
  url="$base/panel-$hash.tar.gz"
  if [ "${VT_DOWNLOADER:-}" != wget ] && command -v curl >/dev/null 2>&1; then
    curl -qfsS --connect-timeout 8 -m 90 -o "$d/panel.tar.gz" "$url"
  else
    wget -q --https-only -T 30 -t 2 -O "$d/panel.tar.gz" "$url"
  fi
  echo "$hash  $d/panel.tar.gz" | sha256sum -c - || { echo '面板包校验失败，已中止' >&2; exit 1; }
  tar -xzf "$d/panel.tar.gz" -C "$d"
  # 已设置的自定义站点和明确关闭的选项由安装器沿用，首次安装用当前入口。
  if ! grep -q '^Environment=VT_INSTALL_BASE=.' /etc/systemd/system/vps-traffic-panel.service 2>/dev/null; then
    set -- --install-base "$base" "$@"
  fi
  for arg do
    if [ "$arg" = --ask-password ]; then
      sh "$d/install_panel.sh" "$@" </dev/tty
      return
    fi
  done
  sh "$d/install_panel.sh" "$@"
}
panel_main "$@"
