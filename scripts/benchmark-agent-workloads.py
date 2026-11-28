#!/usr/bin/env python3
"""Repeatable agent-workload benchmark for Meld Sandbox.

The suite avoids external network services so results can be compared across
commits and execution backends. It reports client-observed latency and the
in-guest process duration returned by the toolbox.
"""
import argparse
import json
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from meldsandbox.sdk import Client  # noqa: E402

TASKS = {
    "shell_noop": "true",
    "python_startup": "python3 -c 'import hashlib,json; print(hashlib.sha256(json.dumps({\"n\":1000}).encode()).hexdigest())'",
    "file_io": "rm -rf /tmp/bench-files; mkdir /tmp/bench-files; i=0; while [ $i -lt 500 ]; do printf '%08d\\n' $i > /tmp/bench-files/$i; i=$((i+1)); done; find /tmp/bench-files -type f -print0 | sort -z | xargs -0 sha256sum >/dev/null",
    "git_worktree": "rm -rf /tmp/bench-git; mkdir /tmp/bench-git; cd /tmp/bench-git; git init -q; git config user.email bench@meldlabs.ai; git config user.name benchmark; i=0; while [ $i -lt 100 ]; do echo $i > file-$i; i=$((i+1)); done; git add .; git commit -qm initial; git status --porcelain",
    "c_compile": "cat >/tmp/bench.c <<'EOF'\n#include <stdio.h>\nint main(void){long n=0; for(long i=0;i<1000000;i++) n+=i; printf(\"%ld\\n\",n);}\nEOF\ncc -O2 /tmp/bench.c -o /tmp/bench && /tmp/bench",
    "archive_tree": "rm -rf /tmp/bench-tree /tmp/bench.tar; mkdir /tmp/bench-tree; dd if=/dev/zero of=/tmp/bench-tree/data bs=1M count=16 status=none; tar -cf /tmp/bench.tar -C /tmp/bench-tree .; sha256sum /tmp/bench.tar >/dev/null",
}


def percentile(values, fraction):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * fraction))]


def summary(values):
    return {"mean_ms": statistics.mean(values) * 1000,
            "p50_ms": statistics.median(values) * 1000,
            "p95_ms": percentile(values, .95) * 1000,
            "min_ms": min(values) * 1000,
            "max_ms": max(values) * 1000}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:3000")
    parser.add_argument("--key", default="dev-key")
    parser.add_argument("--samples", type=int, default=5)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--max-regression", type=float, default=0.15,
                        help="fail when mean client latency exceeds baseline by this fraction")
    args = parser.parse_args()

    client = Client(args.url, args.key, timeout=300)
    started = time.perf_counter()
    env = client.create(name="agent-workload-benchmark", cpu=2, memory=2, disk=4,
                        network_block_all=True, start=True,
                        idempotency_key=f"benchmark-{time.time_ns()}")
    startup = time.perf_counter() - started
    results = {"startup_ms": startup * 1000, "samples": args.samples, "tasks": {}}
    try:
        for name, command in TASKS.items():
            client_times, guest_times = [], []
            # One unmeasured run warms interpreter and filesystem caches.
            warmup = env.exec(command, timeout=120)
            if warmup["exit_code"]:
                raise RuntimeError(f"{name} warmup failed: {warmup['stderr']}")
            for _ in range(args.samples):
                then = time.perf_counter()
                response = env.exec(command, timeout=120)
                client_times.append(time.perf_counter() - then)
                if response["exit_code"]:
                    raise RuntimeError(f"{name} failed: {response['stderr']}")
                guest_times.append(float(response["duration"]))
            results["tasks"][name] = {
                "client": summary(client_times),
                "guest": summary(guest_times),
            }
    finally:
        env.delete()

    text = json.dumps(results, indent=2, sort_keys=True)
    print(text)
    if args.output:
        args.output.write_text(text + "\n")

    if args.baseline:
        baseline = json.loads(args.baseline.read_text())
        regressions = []
        for name, result in results["tasks"].items():
            before = baseline["tasks"][name]["client"]["mean_ms"]
            after = result["client"]["mean_ms"]
            if after > before * (1 + args.max_regression):
                regressions.append(f"{name}: {before:.2f}ms -> {after:.2f}ms")
        if regressions:
            print("Performance regressions:\n" + "\n".join(regressions), file=sys.stderr)
            raise SystemExit(2)


if __name__ == "__main__":
    main()
