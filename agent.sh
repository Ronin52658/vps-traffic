#!/bin/sh
# VPS 流量监控 Agent：每 INTERVAL 秒读取网卡计数和系统状态，推送到面板
# 只读取 /proc、df 等本机信息；不监听端口，也不执行面板下发的任何命令。
# 延迟监测：面板只下发“探测目标”（类型、IP/域名、端口、间隔），Agent 严格校验后自己用 ping 或 TCP 连接测量
# 依赖：sh、awk、df、od、curl 或 wget（Debian 默认即有）；ICMP 测试需要 ping，TCP 测试需要 curl
# 以 systemd 的临时普通用户运行：配置由 systemd 以 root 读取后通过环境变量传入，
# 状态目录由 systemd 的 StateDirectory 提供（$STATE_DIRECTORY）
# 固定用 C 语言环境：德语、法语等环境下 awk 会把小数点输出成逗号（12,5），JSON 就坏了
export LC_ALL=C
CONF=${CONF:-/etc/vps-traffic/agent.conf}
STATE_DIR=${STATE_DIR:-${STATE_DIRECTORY:-/var/lib/vps-traffic}}
STATE="$STATE_DIR/state"
[ -r "$CONF" ] && . "$CONF"

: "${SERVER:?SERVER 未设置}"
: "${TOKEN:?TOKEN 未设置}"
INTERVAL=${INTERVAL:-3}
IFACE=${IFACE:-auto}
SERVER=${SERVER%/}

mkdir -p "$STATE_DIR" 2>/dev/null
[ -w "$STATE_DIR" ] || { echo "状态目录 $STATE_DIR 不可写" >&2; exit 1; }
PROBES="$STATE_DIR/probes"      # 面板下发的探测目标：id,类型,主机,端口,间隔;…
LAT_DIR="$STATE_DIR/lat"        # 待上报的延迟结果，每次探测一个文件
mkdir -p "$LAT_DIR"

detect_iface() {
  i=$(ip route show default 2>/dev/null | awk '{for(n=1;n<NF;n++) if($n=="dev"){print $(n+1); exit}}')
  [ -z "$i" ] && i=$(ip -6 route show default 2>/dev/null | awk '{for(n=1;n<NF;n++) if($n=="dev"){print $(n+1); exit}}')
  # 没有 ip 命令（精简系统/容器）时，直接读内核路由表找默认路由网卡
  [ -z "$i" ] && i=$(awk 'NR>1 && $2=="00000000" && $8=="00000000"{print $1; exit}' /proc/net/route 2>/dev/null)
  [ -z "$i" ] && i=$(awk '$1=="00000000000000000000000000000000" && $2=="00" && $10!="lo"{print $10; exit}' /proc/net/ipv6_route 2>/dev/null)
  # 短暂无默认路由时保留上次仍可读的网卡，避免切到历史累计更大的虚拟网卡。
  [ -z "$i" ] && i=$(awk -v prev="$s_ifc" 'NR>2{l=$0; sub(/^[ \t]+/,"",l); p=index(l,":"); n=substr(l,1,p-1); split(substr(l,p+1),f," ");
    if(n==prev && n!="lo" && f[1]~/^[0-9]+$/ && f[9]~/^[0-9]+$/){b=n; exit}
    if(n!="lo" && f[1]+f[9]>=best){best=f[1]+f[9]; b=n}} END{print b}' /proc/net/dev)
  echo "$i"
}

# 输出 "rx tx"（以字串形式输出，避免 awk 浮点转换）
read_counters() {
  awk -v want="$1" 'NR>2{
    l=$0; sub(/^[ \t]+/,"",l); p=index(l,":")
    if (substr(l,1,p-1)==want) { split(substr(l,p+1),f," "); print f[1], f[9]; exit }
  }' /proc/net/dev
}

# Token 不放进命令行参数（本机任何用户都能用 ps 看到），改从标准输入或私有配置文件交给 curl/wget
case "$TOKEN" in *[!A-Za-z0-9_-]*) echo "TOKEN 含非法字符" >&2; exit 1 ;; esac
if ! command -v curl >/dev/null 2>&1; then
  WGETRC="$STATE_DIR/wgetrc"
  ( umask 077; printf 'header = Authorization: Bearer %s\n' "$TOKEN" > "$WGETRC" )
  export WGETRC
fi

# 上报成功时输出面板的回应（含面板设定的刷新间隔）
post() {
  if command -v curl >/dev/null 2>&1; then
    printf 'header = "Authorization: Bearer %s"\n' "$TOKEN" |
      curl -fsS -m 15 -K - -X POST -H "Content-Type: application/json" \
        -d "$1" "$SERVER/api/report" 2>/dev/null
  else
    # 超时由采样循环重试，避免 wget 默认连续尝试 20 次而长时间阻塞采样。
    wget -q -T 15 -t 1 -O - --header="Content-Type: application/json" \
      --post-data="$1" "$SERVER/api/report" 2>/dev/null
  fi
}

# 双栈机器：平时上报走哪个协议由系统决定（通常是 IPv6），面板只能看到这一个地址。
# 每 10 分钟分别强制用 IPv4、IPv6 各发一个只记地址的小请求，面板就能同时显示两个公网 IP。
# 只有单栈的机器，另一个协议会连不上，直接忽略
post_ip() {
  if command -v curl >/dev/null 2>&1; then
    printf 'header = "Authorization: Bearer %s"\n' "$TOKEN" |
      curl "-$1" -fsS -m 10 -K - -X POST -H "Content-Type: application/json" \
        -d '{"ip_only":1}' "$SERVER/api/report" >/dev/null 2>&1
  else
    wget "-$1" -q -T 10 -t 1 -O /dev/null --header="Content-Type: application/json" \
      --post-data='{"ip_only":1}' "$SERVER/api/report" >/dev/null 2>&1
  fi
}

# ---- 系统状态 ----
# /proc/stat 第一行：返回 “总时间 空闲时间”
read_cpu() { awk '/^cpu /{t=0; for(i=2;i<=9;i++) t+=$i; printf "%.0f %.0f", t, $5+$6; exit}' /proc/stat; }

clean() { printf '%s' "$1" | tr -d '"\\' | tr -d '\000-\037' | cut -c1-120; }

# 从内核挂载表取设备号和挂载点。优先根目录；bind、Btrfs 子卷等共享容量只算一次。
# 不读挂载参数，也不上传网络共享的远端地址。
mount_list() {
  awk '
    # 上层挂载以原挂载为父，二者路径相同。被遮盖的子树也不能拿 df 的当前容量。
    function hidden(id,    child) {
      while (id in parent) {
        if (id in cover && cover[id]!=child) return 1
        child=id; id=parent[id]
      }
      return 0
    }
    function choose(i,    key, name) {
      if (count>=32 || hidden(mid[i])) return
      key = dev[i]
      if (fs[i]=="btrfs" && src[i] ~ /^\/dev\//) key = src[i]
      if (fs[i]=="zfs") { key = src[i]; sub(/\/.*/, "", key); key = "zfs:" key }
      if (key in seen || pt[i] in paths) return
      seen[key]=paths[pt[i]]=1
      name = (!net[i] && src[i] ~ /^\/dev\/[a-zA-Z0-9_+.:\/-]+$/ && length(src[i])<=96) ? src[i] : "-"
      print dev[i], fs[i], name, net[i], pt[i]
      count++
    }
    $3 ~ /^[0-9]+:[0-9]+$/ && $5 ~ /^\// {
      # tmpfs 等过滤项同样可能遮盖下面的磁盘，按完整的挂载表判断可见性。
      if ($1!=$2) parent[$1]=$2
      at[$1]=$5
      for (j=7; j<=NF && $j!="-"; j++);
      if (j+2>NF) next
      f=$(j+1); source=$(j+2); path=$5
      if (f !~ /^[a-zA-Z0-9._+-]+$/ || length(f)>32 || length(path)>192 || path ~ /\\01[12]/) next
      remote=(f ~ /^(nfs[0-9]*|cifs|smb3|ceph|9p|virtiofs|davfs|fuse\.(sshfs|rclone|davfs|s3fs|glusterfs))$/)
      if (path!="/") {
        if (path ~ /^\/(proc|sys|dev)(\/|$)/ || path ~ /^\/var\/lib\/(docker|containers|kubelet|containerd)(\/|$)/) next
        if (source ~ /^\/dev\/(loop|ram|zram|sr)[0-9]/ || f ~ /^(overlay|tmpfs|devtmpfs|squashfs|iso9660|autofs|ramfs)$/) next
        if ($4!="/" && f!="btrfs" && !remote) next
        if (!remote && source !~ /^\/dev\// && f !~ /^(ext[234]|xfs|btrfs|zfs|f2fs|vfat|exfat|ntfs3?|fuseblk|bcachefs)$/) next
      }
      ++n; mid[n]=$1; dev[n]=$3; fs[n]=f; src[n]=source; pt[n]=path; net[n]=remote+0
    }
    END {
      for (id in parent) if (at[id]==at[parent[id]]) cover[parent[id]]=id
      for (i=1;i<=n;i++) if (pt[i]=="/") choose(i)
      for (i=1;i<=n;i++) if (pt[i]!="/" && !net[i]) choose(i)
      for (i=1;i<=n;i++) if (pt[i]!="/" && net[i]) choose(i)
    }' "$1"
}

mount_usage() {
  # df 的设备名和挂载点可能带空格，按容量列识别；刚卸载的路径不可落到父盘。
  if command -v timeout >/dev/null 2>&1; then
    timeout -k 1 3 df -kP "$1" 2>/dev/null
  elif [ "$2" = 0 ]; then
    df -kP "$1" 2>/dev/null
  fi | MOUNT="$1" awk 'NR>1 {
    path=ENVIRON["MOUNT"]
    pos=length($0)-length(path)
    if (pos<1 || substr($0,pos+1)!=path || substr($0,pos,1)!~/[ \t]/) next
    $0=substr($0,1,pos)
    if (NF<5 || $NF!~/^[0-9]+%$/) next
    total=$(NF-3); used=$(NF-2); avail=$(NF-1)
    if (total~/^[0-9]+$/ && total>0 && used~/^[0-9]+$/ && avail~/^-?[0-9]+$/) {
      printf "%.0f,%.0f,%.0f", total*1024, used*1024, (avail>0 ? avail*1024 : 0)
      exit
    }
  }'
}

mount_json() {
  mount_list "$1" | while read -r dev fs device remote encoded; do
    # mountinfo 用八进制表示空格和反斜线。用十六进制传递路径，避免引号或非 UTF-8 文件名破坏整次上报。
    path=$(printf '%s\n' "$encoded" | awk '{gsub(/\\040/," "); gsub(/\\134/,sprintf("%c",92)); print}')
    hex=$(printf '%s' "$path" | od -An -v -tx1 | tr -d ' \n')
    [ -n "$hex" ] || continue
    usage=$(mount_usage "$path" "$remote")
    printf '["%s","%s","%s","%s",%s,%s]\n' "$dev" "$fs" "$device" "$hex" "$remote" "${usage:-null,null,null}"
  done | awk 'BEGIN{printf "["} {printf "%s%s",(NR>1?",":""),$0} END{print "]"}'
}

# 独立刷新，失联的网络盘不能阻塞流量上报；写完再替换，避免主循环读到半条 JSON。
mount_loop() {
  while :; do
    snapshot=$(mount_json /proc/self/mountinfo)
    printf '%s %s\n' "$(date +%s)" "$snapshot" > "$MOUNT_CACHE.tmp" && mv "$MOUNT_CACHE.tmp" "$MOUNT_CACHE"
    sleep 30
  done
}

# 首次读取或无可用的时钟增量时，CPU 缺测，不能按 0% 计入分钟平均。
sample_cpu() {
  set -- $(read_cpu)
  cpu=null
  if [ "$#" -ne 2 ] || ! num_ok "$1" || ! num_ok "$2"; then
    cpu_t="" cpu_i=""
    return
  fi
  if [ -n "$cpu_t" ] && [ "$1" -gt "$cpu_t" ]; then
    # iowait 计数偶尔倒退，结果夹到 0–100
    cpu=$(awk -v a=$(($1 - cpu_t)) -v b=$(($2 - cpu_i)) 'BEGIN{v=100*(a-b)/a; if(v<0)v=0; if(v>100)v=100; printf "%.1f", v}')
  fi
  cpu_t=$1 cpu_i=$2
}

# 动态指标：必须在当前 shell 里调用，保留 cpu_t 和 cpu_i 供下次比较。
build_sys() {
  sample_cpu
  read -r l1 l2 l3 _ < /proc/loadavg
  read -r up _ < /proc/uptime
  up=${up%.*}
  mem=$(awk '/^MemTotal:/{t=$2}/^MemAvailable:/{a=$2}/^MemFree:/{f=$2}/^Buffers:/{b=$2}/^Cached:/{c=$2}
    /^SwapTotal:/{st=$2}/^SwapFree:/{sf=$2}
    END{if(a=="")a=f+b+c; printf "%.0f,%.0f,%.0f,%.0f", t*1024, (t-a)*1024, st*1024, (st-sf)*1024}' /proc/meminfo)
  disk=$(df -kP / 2>/dev/null | awk 'NR==2{printf "%.0f,%.0f", $2*1024, $3*1024}')
  [ -n "$disk" ] || disk="0,0"
  mounts="" mount_at=""
  if [ -s "$MOUNT_CACHE" ] && read -r mount_at mounts < "$MOUNT_CACHE"; then
    if ! num_ok "$mount_at" || [ -z "$mounts" ] || [ $((sample_at - mount_at)) -gt 150 ]; then
      mounts="" mount_at=""
    elif [ "$mount_at" = "$mount_ack" ]; then
      mounts='"cached"'
    fi
  fi
  tf="" uf=""
  for x in /proc/net/tcp /proc/net/tcp6; do [ -r "$x" ] && tf="$tf $x"; done
  for x in /proc/net/udp /proc/net/udp6; do [ -r "$x" ] && uf="$uf $x"; done
  tcp=$( [ -n "$tf" ] && awk 'FNR>1{n++} END{print n+0}' $tf || echo 0)
  udp=$( [ -n "$uf" ] && awk 'FNR>1{n++} END{print n+0}' $uf || echo 0)
  procs=$(set -- /proc/[0-9]*; echo $#)
  sys=$(printf '{"cpu":%s,"load":[%s,%s,%s],"mem":[%s],"disk":[%s],"mounts":%s,"tcp":%s,"udp":%s,"procs":%s,"uptime":%s}' \
    "$cpu" "$l1" "$l2" "$l3" "$mem" "$disk" "${mounts:-[]}" "$tcp" "$udp" "$procs" "$up")
}

# 静态信息：系统、内核、CPU 型号、核心数、虚拟化（首次和之后每 10 分钟发一次）
info_json() {
  os=$(sed -n 's/^PRETTY_NAME=//p' /etc/os-release 2>/dev/null | head -1)
  model=$(awk -F: '/^(model name|Hardware|cpu model|Processor)[ \t]*:/{sub(/^[ \t]+/,"",$2); print $2; exit}' /proc/cpuinfo)
  cores=$(grep -c '^processor' /proc/cpuinfo 2>/dev/null)
  virt=$(systemd-detect-virt 2>/dev/null || echo "")
  printf '{"os":"%s","kernel":"%s","arch":"%s","cpu_model":"%s","cores":%s,"virt":"%s"}' \
    "$(clean "$os")" "$(clean "$(uname -r)")" "$(clean "$(uname -m)")" "$(clean "$model")" "${cores:-0}" "$(clean "$virt")"
}

# ---- 延迟监测 ----
# 输出“发出 收到 平均ms 抖动ms 最大ms”；收到为 -1 表示探测本身出错（没有 ping、没有权限等）
probe_icmp() {
  # 字面 IP 指定协议族；域名交给 ping 自己选（纯 IPv6 的机器也能 ping 域名）
  case "$1" in *:*) f=-6 ;; *[!0-9.]*) f="" ;; *) f=-4 ;; esac
  $TMO ping $f -n -c 5 -i 1 -W 2 -- "$1" 2>/dev/null | awk '
    /time[=<]/ && !/DUP!/ {
      sub(/^.*time[=<][ ]*/, "")
      if ($0 !~ /^[0-9]/) next
      cur = $1 + 0
      if (count) { d = cur - prev; jitter += (d < 0 ? -d : d) }
      prev = cur; count++
    }
    /packets transmitted/ {s=$1; r=$4}
    /(rtt|round-trip)/ {split($0, a, "="); gsub(/[ a-z]/, "", a[2]); split(a[2], v, "/"); avg=v[2]; mx=v[3]}
    END { if (s == "") print "0 -1 0 0 0"; else printf "%d %d %s %.3f %s\n", s, r, (avg == "" ? 0 : avg), (count > 1 ? jitter / (count - 1) : 0), (mx == "" ? 0 : mx) }'
}

# TCP：连 3 次，只量建立连接的时间（连不上或超过 2 秒算丢失）
probe_tcp() {
  command -v curl >/dev/null 2>&1 || { echo "0 -1 0 0 0"; return; }
  h=$1; case "$h" in *:*) h="[$h]" ;; esac
  out="" k=0
  while [ $k -lt 3 ]; do
    t=$($TMO curl -s -o /dev/null --connect-timeout 2 -m 2 -w '%{time_connect}' "telnet://$h:$2" </dev/null 2>/dev/null)
    # curl 自身用不了（不支持该协议、初始化失败、功能没编进去）算探测出错，不算丢包
    case $? in 1|2|4) echo "0 -1 0 0 0"; return ;; esac
    out="$out ${t:-0}"; k=$((k + 1))
  done
  printf '%s\n' "$out" | awk '{ for (i = 1; i <= NF; i++) { s++; v = $i * 1000; if (v > 0) { r++; sum += v; if (v > mx) mx = v;
      if (p != "") { d = v - p; if (d < 0) d = -d; j += d; jn++ } p = v } }
    printf "%d %d %.2f %.2f %.2f\n", s, r, (r ? sum / r : 0), (jn ? j / jn : 0), mx }'
}

run_probe() {   # id 类型 主机 端口（在后台子进程里运行）
  IFS=' 	
'
  run="$LAT_DIR/.run.$1"
  : > "$run"
  trap 'rm -f "$run"' EXIT
  if [ "$2" = tcp ]; then res=$(probe_tcp "$3" "$4"); else res=$(probe_icmp "$3"); fi
  set -- "$1" $res
  [ $# -eq 6 ] || return
  f="$LAT_DIR/$(date +%s).$1"
  printf '[%s,%s,%s,%s,%s,%s]' "$1" "$2" "$3" "$4" "$5" "$6" > "$f.tmp" && mv "$f.tmp" "$f"
}

# 单次探测最多 25 秒（DNS 卡住时也不会无限挂着）；没有 timeout 命令就不限制
TMO=""; command -v timeout >/dev/null 2>&1 && TMO="timeout 25"

# 后台探测循环：每 5 秒看一次哪些目标到时间了，到了就在后台跑一次
prober() {
  set -f
  while :; do
    now=$(date +%s)
    if [ -f "$PROBES" ]; then
      old_ifs=$IFS; IFS=';'
      for item in $(cat "$PROBES"); do
        IFS=,; set -- $item; IFS=';'
        [ $# -eq 5 ] || continue
        id=$1 kind=$2 host=$3 port=$4 iv=$5
        # 再校验一遍：面板被攻破也只能让 Agent ping/连接一个 IP 或域名，不能注入参数
        case "$id$port$iv" in *[!0-9]*|"") continue ;; esac
        case "$kind" in icmp|tcp) ;; *) continue ;; esac
        case "$host" in -*|*[!A-Za-z0-9.:-]*|"") continue ;; esac
        [ "$iv" -ge 30 ] && [ "$iv" -le 300 ] || continue
        eval "last=\${last_$id:-0}"
        # 上一次还没测完（例如 DNS 卡住）就不再叠加；标记超过 2 分钟视为残留
        if [ -f "$LAT_DIR/.run.$id" ] && [ -z "$(find "$LAT_DIR/.run.$id" -mmin +2 2>/dev/null)" ]; then continue; fi
        # 系统校时回拨时重新计时，避免一直等到恢复到原来的时间。
        if [ "$now" -lt "$last" ] || [ $((now - last)) -ge "$iv" ]; then
          eval "last_$id=$now"
          run_probe "$id" "$kind" "$host" "$port" &
        fi
      done
      IFS=$old_ifs
    fi
    sleep 5
  done
}

# 选出这次要上报的延迟结果（最多 300 条，设到 lat_files）；积压超过 2000 条时丢掉最旧的
lat_pick() {
  n=$(ls "$LAT_DIR" | grep -c '^[0-9]*\.[0-9]*$')
  lat_pending=0
  if [ "$n" -gt 300 ]; then lat_pending=1; fi
  [ "$n" -gt 2000 ] && ls "$LAT_DIR" | grep '^[0-9]*\.[0-9]*$' | sort -n | head -n $((n - 2000)) | (cd "$LAT_DIR" && xargs rm -f)
  lat_files=$(ls "$LAT_DIR" | grep '^[0-9]*\.[0-9]*$' | sort -n | head -n 300)
}

lat_json() {
  [ -n "$lat_files" ] || return
  # 一次 awk 处理整批。只上传单行、合法的 JSON 数字，坏项随成功确认一起移除。
  printf '%s\n' $lat_files | LAT_DIR="$LAT_DIR" awk '
    function integer(v,n) { return length(v)<=n && v~/^(0|[1-9][0-9]*)$/ }
    function decimal(v, a) {
      if (v !~ /^(0|[1-9][0-9]*)(\.[0-9]+)?$/) return 0
      split(v,a,/[.]/)
      return length(a[1])<=6 && length(a[2])<=6
    }
    BEGIN { printf ",\"lat\":[" }
    /^[1-9][0-9]*\.[1-9][0-9]*$/ {
      split($0,parts,/[.]/)
      if (length(parts[1])>12) next
      path=ENVIRON["LAT_DIR"] "/" $0
      ok=((getline line < path)==1 && (getline extra < path)==0)
      close(path)
      if (!ok || line !~ /^\[.*\]$/ || split(substr(line,2,length(line)-2),v,",")!=6) next
      if (!integer(v[1],9) || v[1]!=parts[2] || !integer(v[2],4) || !(integer(v[3],4) || v[3]~/^-1$/)) next
      if (!decimal(v[4]) || !decimal(v[5]) || !decimal(v[6])) next
      printf "%s%s,%s]", sep,substr(line,1,length(line)-1),parts[1]
      sep=","
    }
    END { print "]" }'
}

# 单个不支持的目标（如带作用域的 IPv6）不影响同一响应中的其他合法任务。
parse_probes() {
  printf '%s\n' "$1" | awk '
    match($0, /"probes"[[:space:]]*:[[:space:]]*"[^"]*"/) {
      value=substr($0,RSTART,RLENGTH-1)
      sub(/^"probes"[[:space:]]*:[[:space:]]*"/,"",value)
      n=split(value,items,";")
      for (i=1; i<=n; i++) {
        if (items[i] !~ /^[0-9]+,(icmp|tcp),[A-Za-z0-9.:][A-Za-z0-9.:-]*,[0-9]+,[0-9]+$/) continue
        printf "%s%s",sep,items[i]; sep=";"
      }
      found=1
    }
    END { if (!found) exit 1 }'
}

# 开机标识只保存在本地，用于区分整机重启和仅重启 Agent。
boot_marker=0
if [ -r /proc/sys/kernel/random/boot_id ] && read -r boot_id < /proc/sys/kernel/random/boot_id && [ -n "$boot_id" ]; then
  boot_marker="boot:$boot_id"
fi

# 状态头与待确认样本一起原子替换。第 4、5 列旧版为待发字节，采用队列后
# 均为 0。第 4 列存开机标识，第 5 列存网卡索引及采样时的开机百分秒。
state_header() {
  printf '%s %s %s %s net:%s:%s %s %s %s\n' "$ifc" "$last_rx" "$last_tx" "${boot_marker:-0}" "$last_idx" "$last_cs" "$stream" "$seq" "$sample_at"
}

queue_sample() {
  seq=$((seq + 1))
  {
    state_header || return 1
    if [ "$have_queue" = 1 ]; then
      # 已经可能发出的前 128 条保持不变。长时间断网时，仅合并尚未发送的同一分钟样本。
      awk 'NR==1 {next}
        (NF!=5 && NF!=6) || /[^0-9 ]/ {next}
        NR<=129 {print; next}
        function flush() {if (n) printf "%s %s %s %.0f %.0f%s\n", n,a,b,r,t,(cs>0?" " cs:"")}
        # 超限样本原样保留，避免 awk 对大整数取整；轮到队首时再由 shell 拆分。
        $4>54975581388800 || $5>54975581388800 {flush(); n=0; print; next}
        # 完整区间 [a, $3) 必须在同一分钟内，不能把跨小时或午夜的样本混入下一分钟。
        {if (n && b>a && $3>$2 && int(a/60)==int(($3-1)/60) && $2==b && r+$4<54975581388800 && t+$5<54975581388800) {
           b=$3; r+=$4; t+=$5; n=$1; cs=(cs>0 && $6>0 ? cs+$6 : 0)
         } else {flush(); n=$1; a=$2; b=$3; r=$4; t=$5; cs=$6+0}}
        END {flush()}' "$STATE" || return 1
    fi
    printf '%s %s %s %s %s%s\n' "$seq" "$sample_start" "$sample_at" "$d_rx" "$d_tx" "${sample_cs:+ $sample_cs}" || return 1
  } > "$STATE.tmp" && mv "$STATE.tmp" "$STATE" || return 1
  have_queue=1
}

pick_samples() {
  # 保留原五字段样本。仅在有高精度时长时另附 elapsed_cs，缺失项补 0。
  awk 'NR==1 {next}
    {if (n>=128 || r+$4>54975581388800 || t+$5>54975581388800) exit
     list=list (n?",":"") "[" $1 "," $2 "," $3 "," $4 "," $5 "]"
     cs=($6>0 && $6<=360000 ? $6+0 : 0)
     if (cs) timed=1
     times=times (n?",":"") cs
     r+=$4; t+=$5; last=$1; n++}
    END {if (!n) exit 1; printf "%d %.0f %.0f %s [%s]%s\n",n,r,t,last,list,(timed?" [" times "]":"")}' "$STATE"
}

# Agent 长期停机可能积累单条超过 50 TiB 的样本，旧队列也可能已经卡在这里。
# 只在无法发送队首时拆一条。第一段沿用原序号，余量追加到队尾，不改动其余样本。
split_head() {
  {
    read -r header && read -r head_id begin end down up_bytes span_cs
  } < "$STATE" || return 1
  for value in "$head_id" "$begin" "$end"; do num_ok "$value" || return 1; done
  counter_ok "$down" && counter_ok "$up_bytes" || return 1
  limit=54975581388800
  peak=$down
  if [ "$up_bytes" -gt "$peak" ]; then peak=$up_bytes; fi
  [ "$peak" -gt "$limit" ] || return 1
  span=$((end - begin))
  first_cs="" rest_cs=""
  if [ "$span" -gt 0 ] && [ "$span" -le 3600 ] && [ "$peak" -le $((limit * span)) ]; then
    # 有效时段按比例取可容纳的完整秒数。乘积不超过 50 TiB × 3600，避免浮点舍入。
    seconds=$((limit * span / peak))
    cut=$((begin + seconds))
    first_down=$((down * seconds / span))
    first_up=$((up_bytes * seconds / span))
    if num_ok "$span_cs" && [ "$span_cs" -le 360000 ]; then
      part_cs=$((span_cs * seconds / span))
      if [ "$part_cs" -gt 0 ] && [ "$part_cs" -lt "$span_cs" ]; then
        first_cs=" $part_cs" rest_cs=" $((span_cs-part_cs))"
      fi
    fi
  else
    # 超长、时间无效或单秒就超限：按截止点入账，不能伪造测速时长。
    begin=$end cut=$end first_down=$down first_up=$up_bytes
    if [ "$down" -gt "$limit" ]; then first_down=$limit; fi
    if [ "$up_bytes" -gt "$limit" ]; then first_up=$limit; fi
  fi
  seq=$((seq + 1))
  {
    state_header &&
    printf '%s %s %s %s %s%s\n' "$head_id" "$begin" "$cut" "$first_down" "$first_up" "$first_cs" &&
    tail -n +3 "$STATE" &&
    printf '%s %s %s %s %s%s\n' "$seq" "$cut" "$end" "$((down-first_down))" "$((up_bytes-first_up))" "$rest_cs"
  } > "$STATE.tmp" && mv "$STATE.tmp" "$STATE"
}

prepare_batch() {
  batch=$(pick_samples) || { split_head && batch=$(pick_samples); }
}

# /proc/uptime 的小数部分固定为两位。避免 shell 把 08、09 解析为八进制数。
read_sample_meta() {
  cur_cs=0 cur_idx=0
  if [ -r /proc/uptime ] && read -r stamp _ < /proc/uptime; then
    case "$stamp" in
      *.[0-9][0-9])
        whole=${stamp%.*}
        if num_ok "$whole"; then cur_cs=$((whole * 100 + 1${stamp#*.} - 100)); fi ;;
    esac
  fi
  if [ -r "/sys/class/net/$ifc/ifindex" ] && read -r idx < "/sys/class/net/$ifc/ifindex" && num_ok "$idx"; then
    cur_idx=$idx
  fi
}

# 只在读到有效计数后更新网卡基准，避免短暂探测失败时丢掉同一张网卡的增量。
sample_network() {
  set -- $(read_counters "$ifc")
  [ "$#" -eq 2 ] && counter_ok "$1" && counter_ok "$2" || return 1
  read_sample_meta
  sample_cs=""
  sample_start=$sample_at
  sample_at=$(date +%s)
  if [ -z "$last_rx" ] || [ "$s_ifc" != "$ifc" ]; then
    # 新网卡的首个样本没有可比较的基准，不能记为有效零速率。
    d_rx=0 d_tx=0 sample_start=$sample_at
  elif [ "$cur_idx" -gt 0 ] && [ "$last_idx" -gt 0 ] && [ "$cur_idx" != "$last_idx" ]; then
    # 同名网卡重建后两个方向都从零计数，无法得知实际测速时长。
    d_rx=$1 d_tx=$2 sample_start=$sample_at
  else
    if [ "$1" -ge "$last_rx" ]; then d_rx=$(($1 - last_rx)); else d_rx=$1; fi
    if [ "$2" -ge "$last_tx" ]; then d_tx=$(($2 - last_tx)); else d_tx=$2; fi
    if [ "$1" -lt "$last_rx" ] || [ "$2" -lt "$last_tx" ]; then
      sample_start=$sample_at
    elif [ "$sample_start" -gt 0 ] && [ "$last_cs" -gt 0 ] && [ "$cur_cs" -gt "$last_cs" ] && [ $((cur_cs-last_cs)) -le 360000 ]; then
      sample_cs=$((cur_cs-last_cs))
    fi
  fi
  s_ifc=$ifc last_rx=$1 last_tx=$2 last_idx=$cur_idx last_cs=$cur_cs
  d_rx=$((pend_rx + d_rx)) d_tx=$((pend_tx + d_tx))
  pend_rx=0 pend_tx=0
  [ "$sample_start" -gt 0 ] || sample_start=$sample_at
}

ack_samples() {
  { state_header && tail -n "+$((sent_count + 2))" "$STATE"; } > "$STATE.tmp" &&
    mv "$STATE.tmp" "$STATE" || return 1
  have_queue=1
  [ "$sent_last" = "$seq" ] && have_queue=0
  return 0
}

num_ok() { case "$1" in ''|*[!0-9]*) return 1 ;; esac; [ ${#1} -le 18 ]; }
# 长期运行的网卡累计值可能达到 19 位，仍可在有符号 64 位范围内精确相减。
counter_ok() {
  case "$1" in ''|*[!0-9]*) return 1 ;; esac
  [ ${#1} -le 18 ] || { [ ${#1} -eq 19 ] && [ "$1" -ge 0 ] 2>/dev/null && [ "$1" -le 9223372036854775807 ] 2>/dev/null; }
}
s_ifc="" last_rx="" last_tx="" pend_rx=0 pend_tx=0 stream="" seq=0 sample_at=0 have_queue=0
last_idx=0 last_cs=0 sample_cs=""
if [ -f "$STATE" ]; then
  read -r s_ifc last_rx last_tx pend_rx pend_tx stream seq sample_at < "$STATE"
fi
case "$pend_tx" in
  net:*:*)
    meta=${pend_tx#net:}
    last_idx=${meta%%:*} last_cs=${meta#*:}
    num_ok "$last_idx" && num_ok "$last_cs" || { last_idx=0; last_cs=0; }
    pend_tx=0 ;;
esac
counter_ok "$last_rx" && counter_ok "$last_tx" || { last_rx=""; last_tx=""; }
case "$pend_rx" in
  boot:*)
    # 同一网卡在新一次开机后从零计数，首笔没有可靠测速时长，不能虚报峰值。
    if [ "${boot_marker:-0}" != 0 ] && [ "$pend_rx" != "$boot_marker" ]; then
      last_rx=0 last_tx=0 sample_at=0 last_idx=0 last_cs=0
    fi
    pend_rx=0 ;;
esac
num_ok "$pend_rx" && num_ok "$pend_tx" || { pend_rx=0 pend_tx=0; }
if printf '%s' "$stream" | grep -Eq '^[0-9a-f]{32}$' && num_ok "$seq" && num_ok "$sample_at"; then
  have_queue=1
else
  stream=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
  [ "${#stream}" = 32 ] || exit 1
  seq=0 sample_at=0
fi

HOST=$(hostname 2>/dev/null | tr -cd 'A-Za-z0-9._-')
# 版本号 = 本文件内容的 SHA256 前 12 位，面板据此标出需要更新的 Agent
VER=$(sha256sum "$0" 2>/dev/null | cut -c1-12 | tr -cd '0-9a-f')
ifc="" cpu_t="" cpu_i="" info_at="" info="" info_fails=0
prober &
mount_ack=""
MOUNT_CACHE="$STATE_DIR/mounts"
: > "$MOUNT_CACHE"
mount_loop &

# 成功时扣除本轮耗时，超时不追赶。未收到确认时面板可能已经缩短间隔，
# 不能再按旧的长间隔休眠，否则面板会把正在等待重试的节点判为离线。
wait_interval() {
  if [ -z "$2" ] && [ "$INTERVAL" -gt 15 ]; then
    sleep 15
    return
  fi
  # 空闲间隔较长、一次无法发完探测结果时，成功确认后提前继续清理积压。
  if [ -n "$2" ] && [ "${lat_pending:-0}" = 1 ] && [ "$INTERVAL" -gt 3 ]; then
    sleep 3
    return
  fi
  if [ -n "$1" ] && [ -n "$2" ]; then
    remaining=$(awk -v start="$1" -v end="$2" -v period="$INTERVAL" 'BEGIN {
      elapsed = end - start
      if (elapsed > 0 && elapsed < period) printf "%.2f", period - elapsed
    }')
    # 部分精简系统的 sleep 只接受整数。
    if [ -n "$remaining" ] && sleep "$remaining" 2>/dev/null; then return; fi
  fi
  sleep "$INTERVAL"
}

while :; do
  read -r loop_start _ < /proc/uptime || loop_start=""
  loop_end=""
  if [ "$IFACE" = "auto" ]; then ifc=$(detect_iface); else ifc=$IFACE; fi
  if sample_network; then
    queue_sample || { echo "无法保存待上报流量" >&2; exit 1; }
    prepare_batch || { echo "无法读取待上报流量" >&2; exit 1; }
    read -r sent_count sent_rx sent_tx sent_last samples times <<EOF
$batch
EOF
    if [ -n "$times" ]; then times=",\"elapsed_cs\":$times"; fi
    build_sys
    # 静态信息随正常上报重试，不额外采集或探测 IP。每三次尝试留一次不带静态信息，
    # 防止系统名称等字段编码异常导致面板一直拒绝流量上报。
    if [ -z "$info_at" ] || [ $((up - info_at)) -ge 600 ] || [ "$up" -lt "$info_at" ]; then
      info=",\"info\":$(info_json)"; info_at=$up
      ( post_ip 4; post_ip 6 ) &
    fi
    lat_pick
    lat=$(lat_json)
    send_info=$info
    if [ "$info_fails" -ge 2 ]; then send_info=""; info_fails=0; fi
    body=$(printf '{"rx":%s,"tx":%s,"stream":"%s","samples":%s%s,"iface":"%s","hostname":"%s","agent":"%s","sys":%s%s%s}' "$sent_rx" "$sent_tx" "$stream" "$samples" "$times" "$(clean "$ifc")" "$HOST" "$VER" "$sys" "$send_info" "$lat")
    if resp=$(post "$body") && printf '%s' "$resp" | grep -Eq '"ok":[[:space:]]*true'; then
      mount_ack=$mount_at
      info="" info_fails=0
      ack_samples || { echo "无法更新上报状态" >&2; exit 1; }
      [ -n "$lat_files" ] && (cd "$LAT_DIR" && rm -f $lat_files)
      lat_files=""
      # 更新延迟探测目标（只接受安全字符；面板没带这个字段时保持不变）
      if p=$(parse_probes "$resp") && [ "$p" != "$(cat "$PROBES" 2>/dev/null)" ]; then
        printf '%s' "$p" > "$PROBES.tmp" && mv "$PROBES.tmp" "$PROBES"
      fi
      # 跟随面板“设置”里的刷新间隔（只接受 1–300 秒）
      n=$(printf '%s' "$resp" | sed -n 's/.*"interval": *\([0-9][0-9]*\).*/\1/p')
      if [ -n "$n" ] && [ "$n" -ge 1 ] && [ "$n" -le 300 ]; then INTERVAL=$n; fi
      read -r loop_end _ < /proc/uptime || loop_end=0
    elif [ -n "$send_info" ]; then
      info_fails=$((info_fails+1))
    fi
  else
    echo "找不到网卡 '$ifc'，请在 $CONF 设置 IFACE" >&2
  fi
  wait_interval "$loop_start" "$loop_end"
done
