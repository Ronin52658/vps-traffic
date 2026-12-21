#!/bin/sh
# 模拟 ping 的逐包输出和 Agent 积压文件，不发出网络请求。
set -eu
export LC_ALL=C
tmp=$(mktemp -d)
trap 'rm -f "$tmp/functions" "$tmp/1796054400.7" "$tmp/1796054401.8" "$tmp/probes" "$tmp/runs"; rmdir "$tmp"' EXIT
sed -n '/^probe_icmp() {/,/^}/p; /^lat_json() {/,/^}/p; /^parse_probes() {/,/^}/p' agent.sh > "$tmp/functions"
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
lat_files="1796054401.8 1796054400.7"
for bad in '[8,5,5,18.000,020.000,30.000]' '[8,05,5,1,2,3]' '[8,5,-01,0,0,0]' '[8,5,5,1,2,3]
[8,5,5,0,0,0]'; do
  printf '%s\n' "$bad" > "$LAT_DIR/1796054401.8"
  [ "$(lat_json)" = "$first" ]
done
echo '[8,0,-1,0,0,0]' > "$LAT_DIR/1796054401.8"
[ "$(lat_json)" = ',"lat":[[8,0,-1,0,0,0,1796054401],[7,5,5,18.000,20.000,30.000,1796054400]]' ]
if parse_probes '{"ok":true}'; then exit 1; fi
[ "$(parse_probes '{"probes": ""}')" = "" ]
[ "$(parse_probes '{"probes": "1,icmp,example.invalid,0,60;2,icmp,fe80::1%eth0,0,60;3,tcp,2001:db8::1,443,30"}')" = '1,icmp,example.invalid,0,60;3,tcp,2001:db8::1,443,30' ]

# 启动后系统校时回拨一小时，应立即恢复探测并按新基准计时。
sed -n '/^prober() {/,/^}/p' agent.sh > "$tmp/functions"
PROBES="$tmp/probes"
echo '7,icmp,sample.invalid,0,60;8,tcp,sample.invalid,443,30' > "$PROBES"
(
  . "$tmp/functions"
  clock=7200
  date() { echo "$clock"; }
  run_probe() { echo "$clock $1" >> "$tmp/runs"; }
  sleep() {
    wait
    case "$clock" in
      7200) clock=3600 ;;
      3600) clock=3629 ;;
      3629) clock=3630 ;;
      *) exit 0 ;;
    esac
  }
  prober
)
[ "$(sort "$tmp/runs")" = "3600 7
3600 8
3630 8
7200 7
7200 8" ]
echo "PASS latency"
