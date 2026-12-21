"""Feed real shell batches into the panel's temporary database without networking."""
import json
import os
from pathlib import Path
import random
import subprocess
import unittest

import test_panel
from test_panel import T, vt


class AgentIntegrationTests(unittest.TestCase):
    setUp = test_panel.PanelTests.setUp
    clean_test_files = staticmethod(test_panel.PanelTests.clean_test_files)
    report = test_panel.PanelTests.report
    summary = test_panel.PanelTests.summary

    def shell_batches(self, fixture, **values):
        script = Path("agent.sh").read_text(encoding="utf8")
        queue = script[script.index("state_header() {"):script.index("\nHOST=")]
        wait_start = script.index("wait_interval() {")
        wait = script[wait_start:script.index("\nwhile :; do", wait_start)]
        commands = "set -e\n" + queue + wait + fixture
        shell = [os.environ["BUSYBOX"], "sh"] if os.getenv("BUSYBOX") else ["sh"]
        env = dict(os.environ, STATE=Path(vt.DB_PATH).with_name("state").as_posix(),
                   **{k: str(v) for k, v in values.items()})
        lines = subprocess.check_output(shell, input=commands.encode(), env=env, timeout=10)
        for line in lines.decode().splitlines():
            stream, count, down, up, last, samples, *times = line.split()
            rows = json.loads(samples)
            self.assertEqual((len(rows), rows[-1][0]), (int(count), int(last)))
            self.assertLessEqual(max(int(down), int(up)), vt.MAX_DELTA)
            frame = dict(stream=stream, rx=int(down), tx=int(up), samples=rows, sys={"cpu": None})
            if times:
                frame["elapsed_cs"] = json.loads(times[0])
                self.assertEqual(len(frame["elapsed_cs"]), len(rows))
            yield frame

    def test_centisecond_clock_and_replay(self):
        """100 Mbps 恒定流量，2.99 秒和 3.01 秒不能取整到 2 秒和 4 秒。"""
        frames = list(self.shell_batches("""
ifc=eth0
date() { echo "$((start+dt/100))"; }
read_counters() { echo "$((dt*125000)) 0"; }
read_sample_meta() { cur_cs=$((10000+dt)) cur_idx=5; }
for dt in 0 299 600; do
  sample_network
  queue_sample
  prepare_batch
  echo "$stream $batch"
done
""", start=T))
        self.assertEqual(frames[-1]["elapsed_cs"], [0, 299, 301])
        for frame in frames:
            now = frame["samples"][-1][2]
            self.report(now, **frame)
            if now > T:
                summary = self.summary(now)
                self.assertEqual(summary["peak_rx"], 12500000)
                self.assertEqual(summary["rate_rx"], 12500000)
        self.assertEqual(summary["total"]["rx"], 75000000)

    def batches(self, start, end, rx, tx):
        return self.shell_batches("""
ifc=eth0 last_rx=$down last_tx=$uplink sample_start=$start sample_at=$end d_rx=$down d_tx=$uplink
queue_sample
for i in 1 2 3 4; do
  prepare_batch
  echo "$stream $batch"
  set -- $batch
  sent_count=$1 sent_last=$4
  ack_samples
  if [ "$have_queue" = 0 ]; then exit 0; fi
done
exit 1
""", start=start, end=end, down=rx, uplink=tx)

    def test_lost_ack_when_interval_shortens(self):
        """丢失从 300 秒改成 3 秒的响应，重试前不能误判离线或重复计费。"""
        vt.set_notify(after=60)
        vt.set_intervals(3, 300)
        prior = self.report(T)["interval"]
        self.assertEqual(prior, 300)
        vt.set_intervals(3, 3)
        first, retry = self.shell_batches("""
ifc=eth0 s_ifc=eth0 last_rx=0 last_tx=0 sample_at=$start
date() { echo "$now"; }
read_counters() { echo "$(((now-start)*10)) 0"; }
read_sample_meta() { cur_cs=0 cur_idx=0; }
sleep() { echo "$1"; }
frame() { sample_network; queue_sample; prepare_batch; echo "$stream $batch"; }
now=$((start+INTERVAL))
frame
# The panel accepted this batch, but the reply timed out after 15 seconds.
delay=$(wait_interval 100.00 "")
now=$((now+15+delay))
frame
""", start=T, INTERVAL=prior)
        self.assertEqual(self.report(T + prior, **first)["interval"], 3)
        self.assertEqual(retry["samples"][:1], first["samples"])
        next_report = retry["samples"][-1][2]
        self.assertTrue(self.summary(next_report - 1)["online"])
        self.assertEqual(next_report - (T + prior + 15), 15)
        self.assertEqual(self.report(next_report, **retry)["interval"], 3)
        view = self.summary(next_report)
        self.assertEqual(view["cycle"]["used"], (next_report - T) * 10)
        self.assertEqual(view["rate_rx"], 10)

    def test_month_boundary_and_lost_ack(self):
        self.report(T - 30)
        limit = vt.MAX_DELTA
        frames = list(self.batches(T - 2, T + 2, 2 * limit, 19))
        self.assertEqual(len(frames), 2)
        for frame in frames:
            for _ in range(2):
                self.report(T + 10, **frame)
        summary = self.summary(T + 10)
        self.assertEqual((summary["cycle"]["rx"], summary["cycle"]["tx"]), (limit, 10))
        self.assertEqual(summary["peak_rx"], limit / 2)
        with vt.txn() as db:
            self.assertEqual(tuple(db.execute("SELECT rx,tx FROM cycles WHERE closed=1").fetchone()), (limit, 9))
            self.assertEqual(tuple(db.execute("SELECT SUM(elapsed),SUM(n) FROM metrics_minute").fetchone()), (4, 0))

    def test_long_gap_counts_bytes_without_peak(self):
        up = vt.MAX_DELTA * 2 + 1
        frames = list(self.batches(T, T + 7200, 51, up))
        self.assertEqual(len(frames), 3)
        for frame in frames:
            self.report(T + 7201, **frame)
        summary = self.summary(T + 7201)
        self.assertEqual((summary["cycle"]["rx"], summary["cycle"]["tx"]), (51, up))
        self.assertIsNone(summary["peak_tx"])

    def test_backlog_crossing_midnight_with_replays(self):
        """Compare compressed batches with the original counters before and after midnight."""
        seed = int(os.getenv("VT_TEST_SEED", "8548142"))
        rng = random.Random(seed)
        self.report(T - 180)
        rows = [[i, T+i-130, T+i-129, rng.randrange(500), rng.randrange(500)]
                for i in range(1, 129)]
        before = tuple(sum(r[k] for r in rows) + first for k, first in [(3, 500), (4, 9)])
        rows.append([129, T-1, T+1, 1001, 19])
        for i in range(130, 386):
            rows.append([i, T+i-129, T+i-128, rng.randrange(100), rng.randrange(100)])
        total = tuple(sum(r[k] for r in rows) for k in (3, 4))
        state = Path(vt.DB_PATH).with_name("backlog")
        stream = "b" * 32
        header = f"eth0 0 0 0 0 {stream} {len(rows)} {rows[-1][2]}\n"
        state.write_bytes((header + "".join(" ".join(map(str, r)) + "\n" for r in rows)).encode())
        script = Path("agent.sh").read_text(encoding="utf8")
        queue = script[script.index("state_header() {"):script.index("\nHOST=")]
        commands = "set -e\n" + queue + """
ifc=eth0 sample_start=$sample_at sample_at=$((sample_at+1)) d_rx=0 d_tx=0
queue_sample
while [ "$have_queue" = 1 ]; do
  prepare_batch
  echo "$batch"
  set -- $batch
  sent_count=$1 sent_last=$4
  ack_samples
done
"""
        shell = [os.environ["BUSYBOX"], "sh"] if os.getenv("BUSYBOX") else ["sh"]
        frames = subprocess.check_output(shell, input=commands.encode(), timeout=10,
                                         env=dict(os.environ, STATE=state.as_posix())).splitlines()
        self.assertGreaterEqual(len(frames), 2)
        for i, frame in enumerate(frames):
            count, rx, tx, last, samples = frame.split()
            if i == 0:
                self.assertEqual((int(count), int(last)), (128, 128))
            for _ in range(2):
                self.report(T+300+i, int(rx), tx=int(tx), stream=stream, samples=json.loads(samples))
        with vt.txn() as db:
            for query in ("SELECT rx,tx FROM cycles ORDER BY start_ts",
                          "SELECT rx,tx FROM traffic_hourly ORDER BY ts"):
                amounts = [tuple(r) for r in db.execute(query)]
                self.assertEqual(amounts, [before, tuple(a-b for a,b in zip(total,before))], seed)


if __name__ == "__main__":
    unittest.main(verbosity=2)
