# 构建时内嵌到各 Agent 入口。只接受安装站发布时固定的版本和校验值。
agent_setup() {
  base='@@base@@'
  ref='@@commit@@'
  ih='@@install_sha256@@'
  ah='@@agent_sha256@@'
  raw="https://raw.githubusercontent.com/@@repo@@/$ref"
  [ "$(id -u)" = 0 ] || { echo '请用 root 运行' >&2; exit 1; }
  command -v sha256sum >/dev/null || { echo '需要 sha256sum' >&2; exit 1; }
}

fetch() {
  if [ "${VT_DOWNLOADER:-}" != wget ] && command -v curl >/dev/null 2>&1; then
    curl -qfsSL --proto '=https' --connect-timeout 5 -m 20 -o "$2" "$1"
  else
    wget -q --https-only -T 15 -t 1 -O "$2" "$1"
  fi
}

verified() {
  file=$1 expected_hash=$2
  # 每个文件都从首选来源开始。镜像只提供文件，不提供校验值或注册服务。
  if [ '@@mirror_first@@' = 1 ]; then
    set -- "https://gh-proxy.com/$raw" "https://ghproxy.net/$raw" "$raw" "$base"
  else
    set -- "$base" "$raw" "https://gh-proxy.com/$raw" "https://ghproxy.net/$raw"
  fi
  for src do
    if fetch "$src/$file" "$d/$file" && echo "$expected_hash  $d/$file" | sha256sum -c -; then
      return 0
    fi
    echo "$file 从 $src 下载或校验失败" >&2
  done
  echo '所有来源均失败，请改用面板中的离线安装方式' >&2
  return 1
}

agent_download() {
  d=$(mktemp -d)
  trap 'rm -f "$d/install.sh" "$d/agent.sh" "$d/reply" "$d/request" "$d/headers"; rmdir "$d"' EXIT
  verified install.sh "$ih"
  verified agent.sh "$ah"
}
