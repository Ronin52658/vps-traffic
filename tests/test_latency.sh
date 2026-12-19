#!/bin/sh
# 模拟 ping 的逐包输出和 Agent 积压文件，不发出网络请求。
set -eu
export LC_ALL=C
tmp=$(mktemp -d)
trap 'rm -f "$tmp/functions" "$tmp/1796054400.7"; rmdir "$tmp"' EXIT
sed -n '/^probe_icmp() {/,/^}/p; /^lat_json() {/,/^}/p' agent.sh > "$tmp/functions"
. "$tmp/functions"
TMO=""
ping() {
  for arg in "$@"; do [ "$arg" != -q ] || return 1; done
  for t in $times; do echo "64 bytes from sample: icmp_seq=1 ttl=61 time=$t ms"; done
  echo "5 packets transmitted, $received received, 0% packet loss"
  echo "$summary"
}
times="10 30 10 30 10" received=5
summary="rtt min/avg/max/mdev = 10.000/18.000/30.000/9.798 ms"
[ "$(probe_icmp sample.invalid)" = "5 5 18.000 20.000 30.000" ]
times="10 10 10 30 30"
[ "$(probe_icmp sample.invalid)" = "5 5 18.000 5.000 30.000" ]
times="2.25 3.75" received=2
summary="round-trip min/avg/max = 2.25/3.00/3.75 ms"
[ "$(probe_icmp sample.invalid)" = "5 2 3.00 1.500 3.75" ]
times="" received=0 summary=""
[ "$(probe_icmp sample.invalid)" = "5 0 0 0.000 0" ]
LAT_DIR=$tmp lat_files=1796054400.7
echo '[7,5,5,18.000,20.000,30.000]' > "$LAT_DIR/$lat_files"
first=$(lat_json)
[ "$first" = ',"lat":[[7,5,5,18.000,20.000,30.000,1796054400]]' ]
[ "$(lat_json)" = "$first" ]
echo "PASS latency"
