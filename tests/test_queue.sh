#!/bin/sh
# 在仓库根目录执行 sh tests/test_queue.sh，只使用临时状态文件。
set -e
tmp=$(mktemp -d)
STATE="$tmp/state"
trap 'rm -f "$STATE" "$STATE.tmp" "$tmp/functions"; rmdir "$tmp"' EXIT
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
echo "PASS queue"
