#!/bin/sh
# 在仓库根目录执行 sh tests/test_queue.sh，只使用临时状态文件。
set -e
tmp=$(mktemp -d)
STATE="$tmp/state"
trap 'rm -f "$STATE" "$STATE.tmp" "$tmp/functions" "$tmp/uptime" "$tmp/meta" "$tmp/ifindex" "$tmp/route" "$tmp/ipv6_route" "$tmp/dev"; rmdir "$tmp"' EXIT
sed -n '/^state_header() {/,/^HOST=/ { /^HOST=/!p; }' agent.sh > "$tmp/functions"
. "$tmp/functions"
ifc=eth0 last_rx=100 last_tx=5 sample_start=100 sample_at=101 d_rx=100 d_tx=5
queue_sample
first="$stream"
[ "$(pick_samples)" = "1 100 5 1 [[1,100,101,100,5]]" ]
# 模拟响应丢失后进程重启
. "$tmp/functions"
[ "$stream" = "$first" ] && [ "$last_rx" = 100 ] || exit 1
sample_start=101 sample_at=102 last_rx=120 last_tx=12 d_rx=20 d_tx=7
queue_sample
[ "$(pick_samples)" = "2 120 12 2 [[1,100,101,100,5],[2,101,102,20,7]]" ]
sent_count=2 sent_last=2
ack_samples
[ "$(wc -l < "$STATE" | tr -d ' ')" = 1 ]
# 200 条样本，检查分批、未发送样本合并和确认时的精度
awk 'BEGIN{for(i=3;i<=202;i++) print i,100+i-1,100+i,10,5}' >> "$STATE"
seq=202 have_queue=1 sample_start=302 sample_at=303 d_rx=10 d_tx=5
queue_sample
set -f
set -- $(pick_samples)
[ "$1 $2 $3 $4" = "128 1280 640 130" ]
sent_count=$1 sent_last=$4
ack_samples
set -- $(pick_samples)
[ "$2 $3 $4" = "730 365 203" ]
sent_count=$1 sent_last=$4
ack_samples
[ "$(wc -l < "$STATE" | tr -d ' ')" = 1 ]
# 旧 Agent 在大于 50 TiB 的首条记录上卡住。模拟跨小时、上下行不同比例和重启。
limit=54975581388800
seq=2 sample_at=3604
{ state_header; echo '1 3598 3602 109951162777600 19'; echo '2 3602 3604 7 2'; } > "$STATE"
prepare_batch
[ "$batch" = "1 $limit 9 1 [[1,3598,3600,$limit,9]]" ]
first_batch=$batch
. "$tmp/functions"
prepare_batch
[ "$batch" = "$first_batch" ]
[ "$seq" = 3 ]
sent_count=1 sent_last=1
ack_samples
[ "$(pick_samples)" = '1 7 2 2 [[2,3602,3604,7,2]]' ]
sent_last=2
ack_samples
[ "$(pick_samples)" = "1 $limit 10 3 [[3,3600,3602,$limit,10]]" ]
sent_last=3
ack_samples
# 超长采样按结束点入账，极端大数每次只多占一行，精度超过 awk 浮点范围。
sample_start=3604 sample_at=10800 d_rx=100 d_tx=100000000000000001
queue_sample
prepare_batch
[ "$batch" = "1 100 $limit 4 [[4,10800,10800,100,$limit]]" ]
[ "$(tail -1 "$STATE")" = "5 10800 10800 0 $((d_tx-limit))" ]
[ "$(wc -l < "$STATE" | tr -d ' ')" = 3 ]
# 第 129 条之后也不能把无时长字节并入下一条有效测速。
seq=130
{ state_header; awk 'BEGIN{for(i=1;i<=128;i++) print i,i-1,i,1,1}'; echo '129 128 128 9 0'; echo '130 128 130 4 2'; } > "$STATE"
sample_start=130 sample_at=131 d_rx=1 d_tx=100000000000000001
queue_sample
sample_start=131 sample_at=132 d_rx=1 d_tx=1
queue_sample
[ "$(sed -n '130p' "$STATE")" = '129 128 128 9 0' ]
[ "$(sed -n '131p' "$STATE")" = '130 128 130 4 2' ]
[ "$(sed -n '132p' "$STATE")" = '131 130 131 1 100000000000000001' ]
# 跨小时的样本不能并入后续两条，否则前一小时从 500 字节变为约 251 字节。
seq=131
{ state_header; awk 'BEGIN{for(i=1;i<=128;i++) print i,i-1,i,1,1}'; echo '129 3599 3601 1000 0'; echo '130 3601 3602 2 1'; echo '131 3602 3603 3 2'; } > "$STATE"
sample_start=3603 sample_at=3604 d_rx=1 d_tx=1
queue_sample
[ "$(sed -n '130p' "$STATE")" = '129 3599 3601 1000 0' ]
[ "$(sed -n '131p' "$STATE")" = '131 3601 3603 5 3' ]
# 压缩保留百分秒，缺测和旧格式按原规则处理，拆包前后时长之和不变。
(
  { state_header; awk 'BEGIN{for(i=1;i<=128;i++) print i,i-1,i,1,1}'; echo '129 130 132 2 1 299'; echo '130 132 136 3 2 301'; } > "$STATE"
  seq=130 sample_start=136 sample_at=139 sample_cs=302
  queue_sample
  [ "$(sed -n '130p' "$STATE")" = '130 130 136 5 3 600' ]
  [ "$(sed -n '131p' "$STATE")" = '131 136 139 1 1 302' ]
  { state_header; echo '1 3598 3602 109951162777600 19 403'; } > "$STATE"
  seq=1
  prepare_batch
  [ "$batch" = "1 $limit 9 1 [[1,3598,3600,$limit,9]] [201]" ]
  sent_count=1 sent_last=1
  ack_samples
  [ "$(pick_samples)" = "1 $limit 10 2 [[2,3600,3602,$limit,10]] [202]" ]
)
echo "PASS queue"

# 模拟 /proc 与 /sys，验证同名重建、服务重启、网卡自动选择和百分秒时间戳。
sed -n '/^detect_iface() {/,/^}/p; /^read_sample_meta() {/,/^}/p' agent.sh |
  sed 's|/proc/net/|"$tmp"/|g; s|/proc/uptime|"$tmp/uptime"|g; s|/sys/class/net/$ifc/ifindex|$tmp/ifindex|g' > "$tmp/meta"
(
  : > "$tmp/route"; : > "$tmp/ipv6_route"
  printf 'header\nheader\n ens5: 1000 0 0 0 0 0 0 0 500\ndocker0: 10000 0 0 0 0 0 0 0 20000\n' > "$tmp/dev"
  ip() { echo "$route"; }
  route="" s_ifc=ens5
  . "$tmp/meta"
  [ "$(detect_iface)" = ens5 ]
  s_ifc=missing
  [ "$(detect_iface)" = docker0 ]
  route="default dev ens6"
  [ "$(detect_iface)" = ens6 ]
  date() { echo "$clock"; }
  read_counters() { echo "$counters"; }
  ifc=eth0 last_rx="" have_queue=0 seq=0
  echo 5 > "$tmp/ifindex"
  echo "120.08 0" > "$tmp/uptime"
  clock=100 counters="100000 4000"
  sample_network; queue_sample
  . "$tmp/functions"
  . "$tmp/meta"
  [ "$last_idx $last_cs" = '5 12008' ]
  echo 7 > "$tmp/ifindex"
  echo "123.09 0" > "$tmp/uptime"
  clock=103 counters="3000 6000"
  sample_network; queue_sample
  [ "$d_rx $d_tx $sample_start $sample_cs" = '3000 6000 103 ' ]
  echo "126.08 0" > "$tmp/uptime"
  clock=106 counters="3500 6500"
  sample_network; queue_sample
  [ "$(pick_samples)" = '3 3500 6500 3 [[1,100,100,0,0],[2,103,103,3000,6000],[3,103,106,500,500]] [0,0,299]' ]
)
echo "PASS automatic interface, ifindex and clock"

# 临时失去自动路由，不应重置网卡的最后一次有效计数。
date() { echo "$clock"; }
read_counters() { [ -n "$1" ] && echo "$counters"; }
read_sample_meta() { cur_cs=0 cur_idx=0; }
ifc=eth0 s_ifc=eth0 last_rx=100 last_tx=10 sample_at=100 pend_rx=0 pend_tx=0
ifc="" clock=105 counters=""
if sample_network; then exit 1; fi
ifc=eth0 clock=110 counters="190 50"
sample_network
[ "$sample_start $sample_at $d_rx $d_tx" = '100 110 90 40' ]
ifc=eth1 clock=120 counters="290 80"
sample_network
[ "$sample_start $sample_at $d_rx $d_tx" = '120 120 0 0' ]
clock=125
sample_network
[ "$sample_start $sample_at $d_rx $d_tx" = '120 125 0 0' ]
last_rx=999999999999999999 counters="1000000000000000001 80" clock=130
sample_network
[ "$d_rx $d_tx" = "2 0" ]
counter_ok 9223372036854775807
if counter_ok 9223372036854775808; then exit 1; fi
echo "PASS interface"

# 同名网卡在系统重启后重新从零计数。新读数即使更大，也不能减去上次启动时的读数。
(
  ifc=eth0 last_rx=100 last_tx=20 sample_at=200 seq=1
  boot_marker=boot:aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa
  { state_header; echo '1 197 200 5 10'; } > "$STATE"
  boot_marker=boot:bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb
  . "$tmp/functions"
  read_sample_meta() { cur_cs=0 cur_idx=0; }
  clock=260 counters="150 7"
  sample_network
  [ "$d_rx $d_tx $sample_start" = "150 7 260" ]
  queue_sample
  # 同一次开机只重启服务，按增量记账。断网待发样本跨两次重启仍保留。
  . "$tmp/functions"
  read_sample_meta() { cur_cs=0 cur_idx=0; }
  clock=263 counters="180 16"
  sample_network
  queue_sample
  [ "$(pick_samples)" = "3 185 26 3 [[1,197,200,5,10],[2,260,260,150,7],[3,260,263,30,9]]" ]
  # 旧格式中的未上报字节仍需补计。
  echo "eth0 180 16 25 4 $stream 3 263" > "$STATE"
  . "$tmp/functions"
  clock=266 counters="190 20"
  sample_network
  [ "$d_rx $d_tx $sample_start" = "35 8 263" ]
)
echo "PASS reboot"

sed -n '/^sample_cpu() {/,/^}/p' agent.sh > "$tmp/functions"
. "$tmp/functions"
read_cpu() { echo "$core"; }
cpu_t="" cpu_i="" core="100 50"
sample_cpu
[ "$cpu" = null ]
core="200 70"
sample_cpu
[ "$cpu" = 80.0 ]
sample_cpu
[ "$cpu" = null ]
core="300 170"
sample_cpu
[ "$cpu" = 0.0 ]
echo "PASS CPU"

# 用实际主循环模拟首包丢失、第二次成功和后续常规上报，全程不联网。
sed -n '/^wait_interval() {/,/^}/p; /^parse_probes() {/,/^}/p; /^lat_pick() {/,/^}/p' agent.sh > "$tmp/functions"
. "$tmp/functions"
(
  INTERVAL=3
  sleep() { echo "$1"; }
  [ "$(wait_interval 120.90 121.30)" = 2.60 ]
  [ "$(wait_interval 120.90 124.00)" = 3 ]
  [ "$(wait_interval 120.90 '')" = 3 ]
  [ "$(wait_interval 120.90 119.00)" = 3 ]
  INTERVAL=10
  [ "$(wait_interval 120.90 121.30)" = 9.60 ]
  [ "$(wait_interval 120.90 '')" = 10 ]
  INTERVAL=300
  [ "$(wait_interval 120.90 '')" = 15 ]
  [ "$(wait_interval 120.90 121.30)" = 299.60 ]
  [ "$(wait_interval 120.90 422.50)" = 300 ]
  [ "$(wait_interval 120.90 0)" = 300 ]
  ls() { awk -v count="$pending" 'BEGIN{for(i=1;i<=count;i++) print 1796054400+i ".1"}'; }
  LAT_DIR=$tmp pending=500
  lat_pick
  [ "$(wait_interval 120.90 121.30)" = 3 ]
  [ "$(wait_interval 120.90 '')" = 15 ]
  set -- $lat_files
  [ "$#" -eq 300 ]
  pending=$((pending-$#))
  lat_pick
  set -- $lat_files
  [ "$#" -eq 200 ]
  [ "$(wait_interval 120.90 121.30)" = 299.60 ]
  INTERVAL=10
  sleep() { case "$1" in *.*) return 1;; esac; echo "$1"; }
  [ "$(wait_interval 120.90 121.30)" = 10 ]
)
echo "PASS interval"
sed -n '/^  read -r loop_start /,$p' agent.sh | sed 's|< /proc/uptime|< "$tmp/uptime"|g' > "$tmp/functions"
check_info() (
  IFACE=eth0 HOST=sample VER=abc INTERVAL=$2 info="" info_at="" info_fails=0 round=0 failures=$1
  retry_delay=$3
  stream=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
  sample_network() { round=$((round+1)); echo '100.50 0' > "$tmp/uptime"; }
  queue_sample() { :; }
  prepare_batch() { batch="1 0 0 1 [[1,1,2,0,0]] [101]"; }
  build_sys() { up=$((round*INTERVAL)); sys='{}'; mount_at=""; }
  info_json() { echo '{"os":"sample"}'; }
  lat_pick() { lat_files=""; }
  lat_json() { :; }
  post_ip() { :; }
  clean() { echo "$1"; }
  post() { echo "$1" >> "$STATE"; [ "$round" -gt "$failures" ] || return 1; echo '{"ok":true}'; }
  ack_samples() { :; }
  sleep() {
    if [ "$round" -le "$failures" ]; then
      [ "$1" = "$retry_delay" ] || exit 1
    else
      [ "$1" = "$((INTERVAL-1)).50" ] || exit 1
    fi
    if [ "$round" -eq 3 ]; then exit 0; fi
    echo '100.00 0' > "$tmp/uptime"
  }
  echo '100.00 0' > "$tmp/uptime"
  : > "$STATE"
  { echo 'while :; do'; cat "$tmp/functions"; } > "$STATE.tmp"
  . "$STATE.tmp"
)
for failures in 1 2; do
  check_info "$failures" 3 3
  [ "$(wc -l < "$STATE" | tr -d ' ')" = 3 ]
  [ "$(grep -Fc '"samples":[[1,1,2,0,0]],"elapsed_cs":[101],"iface"' "$STATE")" = 3 ]
  [ "$(grep -c '"os":"sample"' "$STATE")" = 2 ]
  sed -n '2p' "$STATE" | grep -q '"os":"sample"'
done
# 模拟长间隔下时钟跨过 600 秒，丢失响应后应提前重试。
check_info 2 300 15
[ "$(grep -c '"os":"sample"' "$STATE")" = 2 ]
echo "PASS info retry"

# 不带 curl 的机器由 Agent 按正常间隔重试，单次 wget 不能耗尽默认的 20 次尝试。
sed -n '/^post() {/,/^}/p; /^post_ip() {/,/^}/p' agent.sh > "$tmp/functions"
(
  . "$tmp/functions"
  command() { return 1; }
  wget() { echo "$*" >> "$STATE"; }
  SERVER=https://sample.invalid
  : > "$STATE"
  post '{}'
  post_ip 4
  post_ip 6
  [ "$(grep -c ' -t 1 ' "$STATE")" = 3 ]
)
echo "PASS wget attempts"
