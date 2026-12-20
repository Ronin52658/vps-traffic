"""Feed real shell batches into the panel's temporary database without networking."""
import json
import os
from pathlib import Path
import subprocess
import unittest

import test_panel
from test_panel import T, vt


class AgentIntegrationTests(unittest.TestCase):
    setUp = test_panel.PanelTests.setUp
    clean_test_files = staticmethod(test_panel.PanelTests.clean_test_files)
    report = test_panel.PanelTests.report
    summary = test_panel.PanelTests.summary

    def batches(self, start, end, rx, tx):
        script = Path("agent.sh").read_text(encoding="utf8")
        queue = script[script.index("state_header() {"):script.index("\nHOST=")]
        commands = "set -e\n" + queue + """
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
"""
        shell = [os.environ["BUSYBOX"], "sh"] if os.getenv("BUSYBOX") else ["sh"]
        env = dict(os.environ, STATE=Path(vt.DB_PATH).with_name("state").as_posix(),
                   start=str(start), end=str(end), down=str(rx), uplink=str(tx))
        lines = subprocess.check_output(shell, input=commands.encode(), env=env, timeout=10)
        for line in lines.decode().splitlines():
            stream, count, down, up, last, samples = line.split()
            rows = json.loads(samples)
            self.assertEqual((len(rows), rows[-1][0]), (int(count), int(last)))
            self.assertLessEqual(max(int(down), int(up)), vt.MAX_DELTA)
            yield dict(stream=stream, rx=int(down), tx=int(up), samples=rows, sys={"cpu": None})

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
