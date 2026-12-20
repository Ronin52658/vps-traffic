#!/bin/sh
# 使用模拟的 Linux mountinfo 和 df。只读取测试数据，不访问实际挂载盘。
set -eu
export LC_ALL=C
dir=$(mktemp -d)
trap 'rm -f "$dir/functions" "$dir/mountinfo"; rmdir "$dir"' EXIT
sed -n '/^mount_list() {/,/^mount_loop() {/ { /^mount_loop() {/!p; }' agent.sh > "$dir/functions"
. "$dir/functions"

cat > "$dir/mountinfo" <<'TABLE'
1 0 8:1 / /copy rw - ext4 /dev/sda1 rw
2 0 8:1 / / ro shared:2 - ext4 /dev/sda1 rw
3 0 8:2 / /data\040disk rw - xfs /dev/sdb1 rw
4 0 8:2 / /mnt/alias rw - xfs /dev/sdb1 rw
5 0 0:20 / /tmp rw - tmpfs tmpfs rw
6 0 0:21 / /var/lib/docker/overlay2/merged rw - overlay overlay rw
7 0 7:0 / /snap/test rw - squashfs /dev/loop0 ro
8 0 0:23 / /mnt/备份 rw - nfs4 example.invalid:/share rw
9 0 0:24 / /mnt/nas rw - cifs //example.invalid/private rw
10 0 253:0 / /vol rw - ext4 /dev/mapper/vg-vol rw
11 0 0:30 /@ /store rw - btrfs /dev/nvme0n1p1 rw
12 0 0:31 /@other /other rw - btrfs /dev/nvme0n1p1 rw
13 0 8:9 / /gone rw - ext4 /dev/sdc1 rw
TABLE
timeout() {
  printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\n'
  case "$6" in
    /mnt/nas) return 124 ;;
    /gone) printf '/dev/sda1 100 30 68 31%% /\n' ;;
    *) printf 'example device 100 30 68 31%% %s\n' "$6" ;;
  esac
}
payload=$(mount_json "$dir/mountinfo")
printf '%s\n' "$payload"
[ "$payload" = '[["8:1","ext4","/dev/sda1","2f",0,102400,30720,69632],["8:2","xfs","/dev/sdb1","2f64617461206469736b",0,102400,30720,69632],["253:0","ext4","/dev/mapper/vg-vol","2f766f6c",0,102400,30720,69632],["0:30","btrfs","/dev/nvme0n1p1","2f73746f7265",0,102400,30720,69632],["8:9","ext4","/dev/sdc1","2f676f6e65",0,null,null,null],["0:23","nfs4","-","2f6d6e742fe5a487e4bbbd",1,102400,30720,69632],["0:24","cifs","-","2f6d6e742f6e6173",1,null,null,null]]' ]
printf '2 0 0:45 / / rw - overlay overlay rw\n' > "$dir/mountinfo"
[ "$(mount_json "$dir/mountinfo")" = '[["0:45","overlay","-","2f",0,102400,30720,69632]]' ]
[ "$(mount_usage '/data 30% done' 0)" = '102400,30720,69632' ]
printf '1 0 0:51 / /pool rw - zfs tank/data rw\n2 0 0:52 / /dir rw - zfs tank/sub rw\n' > "$dir/mountinfo"
[ "$(mount_json "$dir/mountinfo")" = '[["0:51","zfs","-","2f706f6f6c",0,102400,30720,69632]]' ]
# 同一路径叠加挂载时，df 返回的是最上层容量。旧设备上其他可见挂载点仍须保留。
# 刻意把子挂载放在父挂载前，避免依赖 mountinfo 行顺序。
cat > "$dir/mountinfo" <<'TABLE'
1 0 8:1 / / rw - ext4 /dev/sda1 rw
2 1 8:2 / /data rw - xfs /dev/sdb1 rw
3 2 8:3 / /data/hidden rw - ext4 /dev/sdc1 rw
4 2 0:50 / /data rw - nfs4 example.invalid:/share rw
5 1 8:2 / /alias rw - xfs /dev/sdb1 rw
7 6 0:51 / /cache rw - tmpfs tmpfs rw
6 1 8:4 / /cache rw - ext4 /dev/sdd1 rw
TABLE
payload=$(mount_list "$dir/mountinfo")
printf '%s\n' "$payload"
[ "$payload" = '8:1 ext4 /dev/sda1 0 /
8:2 xfs /dev/sdb1 0 /alias
0:50 nfs4 - 1 /data' ]
echo 'PASS mounts'
