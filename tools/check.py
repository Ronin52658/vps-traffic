"""Run the offline regression suite. No services or Git access required."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent


def check_scripts():
    pin = json.loads((ROOT / "agent_pin.json").read_text(encoding="utf8"))
    for name in ("agent", "install"):
        script = (ROOT / (name + ".sh")).read_bytes()
        if hashlib.sha256(script).hexdigest() != pin[name + "_sha256"]:
            raise SystemExit(f"{name}.sh 与 agent_pin.json 的校验值不一致")
    expected = 'AGENT_SHA256="' + pin["agent_sha256"] + '"'
    if expected not in (ROOT / "install.sh").read_text(encoding="utf8").splitlines():
        raise SystemExit("install.sh 内记录的 Agent 校验值不一致")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--seed", type=int, default=8548142)
    options = parser.parse_args()
    if options.rounds < 1:
        parser.error("--rounds must be positive")
    shell = [os.environ["BUSYBOX"], "sh"] if os.getenv("BUSYBOX") else ["sh"]
    tests = ROOT / "tests"
    steps = [[sys.executable, "demo/build_demo.py", "--check"]]
    for folder in (ROOT, tests, ROOT / "tools"):
        steps.extend([*shell, "-n", str(p.relative_to(ROOT))] for p in sorted(folder.glob("*.sh")))
    for pattern, command in (("test_*.py", [sys.executable]), ("check_*.cjs", ["node"]), ("test_*.sh", shell)):
        paths = sorted(tests.glob(pattern))
        if not paths:
            raise SystemExit(f"No tests matching {pattern}")
        steps.extend([*command, str(p.relative_to(ROOT))] for p in paths)
    for i in range(options.rounds):
        seed = options.seed + i
        print(f"Round {i+1}/{options.rounds}, seed={seed}", flush=True)
        check_scripts()
        env = dict(os.environ, VT_TEST_SEED=str(seed), PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
        for cmd in steps:
            print("+", *cmd, flush=True)
            try:
                subprocess.run(cmd, cwd=ROOT, env=env, check=True, timeout=180)
            except (OSError, subprocess.SubprocessError) as exc:
                raise SystemExit(f"FAILED seed={seed}: {exc}") from exc
        print(f"PASS round {i+1}, seed={seed}", flush=True)


if __name__ == "__main__":
    main()
