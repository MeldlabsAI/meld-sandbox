#!/usr/bin/env python3
"""Control-plane scale test: one real API process, several fake runners, 10k+ environments.

Runners are simulated (tests/fake_runner.py) so the numbers isolate the control plane: creation
throughput, reconciliation cost at steady state, toolbox proxy latency, listing, crash recovery and
bulk deletion. No root or KVM is needed.

    python3 scripts/load-test.py --environments 10000 --runners 4 --output load.json
    python3 scripts/load-test.py --database-url postgresql://...   # PostgreSQL instead of SQLite
"""
import argparse
import asyncio
import json
import os
import re
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
KEY, TOKEN = "load-key", "load-runner-token"


def port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def percentiles(samples):
    s = sorted(samples)
    pick = lambda q: s[min(len(s) - 1, int(q * len(s)))] * 1000
    return {"n": len(s), "mean_ms": statistics.mean(s) * 1000, "p50_ms": pick(.5), "p95_ms": pick(.95),
            "p99_ms": pick(.99), "max_ms": s[-1] * 1000}


def metric(text, name):
    m = re.search(rf"^{name} ([0-9.e+-]+)$", text, re.M)
    return float(m.group(1)) if m else None


def state_counts(api):
    text = httpx.get(f"{api}/metrics", timeout=30).text
    return {m.group(1): int(float(m.group(2))) for m in re.finditer(r'meld_sandbox_environments\{state="([^"]+)"\} (\S+)', text)}


def wait_states(api, target, total, timeout):
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        counts = state_counts(api)
        if counts.get(target, 0) >= total:
            return time.monotonic() - started
        time.sleep(0.5)
    raise TimeoutError(f"only {state_counts(api)} after {timeout}s (wanted {total} {target})")


async def create_all(api, n, batch, concurrency, run):
    sem = asyncio.Semaphore(concurrency)
    latencies = []
    async with httpx.AsyncClient(base_url=api, headers={"Authorization": f"Bearer {KEY}"}, timeout=300) as c:
        async def one(count):
            async with sem:
                t = time.perf_counter()
                r = await c.post("/v1/environments/batch", json={"count": count, "cpu": 1, "memory": 0.25, "disk": 1,
                                                                  "labels": {"load": run}})
                r.raise_for_status()
                latencies.append(time.perf_counter() - t)
        sizes = [batch] * (n // batch) + ([n % batch] if n % batch else [])
        await asyncio.gather(*(one(s) for s in sizes))
    return latencies


async def toolbox_latency(base, prefix, token, ids, requests, concurrency):
    """`prefix` is /v1/environments (through the API) or /sandboxes (straight to a runner)."""
    sem = asyncio.Semaphore(concurrency)
    samples, errors = [], 0
    async with httpx.AsyncClient(base_url=base, headers={"Authorization": f"Bearer {token}"}, timeout=60,
                                 limits=httpx.Limits(max_connections=concurrency)) as c:
        async def one(i):
            nonlocal errors
            async with sem:
                t = time.perf_counter()
                r = await c.post(f"{prefix}/{ids[i % len(ids)]}/toolbox/process/execute",
                                 json={"command": "true"})
                if r.status_code != 200:
                    errors += 1
                samples.append(time.perf_counter() - t)
        started = time.perf_counter()
        await asyncio.gather(*(one(i) for i in range(requests)))
        elapsed = time.perf_counter() - started
    return percentiles(samples) | {"errors": errors, "throughput_rps": requests / elapsed}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--environments", type=int, default=10000)
    ap.add_argument("--runners", type=int, default=4)
    ap.add_argument("--batch", type=int, default=100)
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--toolbox-requests", type=int, default=5000)
    ap.add_argument("--toolbox-concurrency", type=int, default=64)
    ap.add_argument("--steady-seconds", type=float, default=20)
    ap.add_argument("--settle-seconds", type=float, default=10)
    ap.add_argument("--kill", type=int, default=500, help="sandboxes crashed for the recovery phase")
    ap.add_argument("--database-url", default=os.environ.get("MELD_SANDBOX_DATABASE_URL"))
    ap.add_argument("--output")
    a = ap.parse_args()

    data = Path(tempfile.mkdtemp(prefix="meld-load-"))
    api_port = port()
    api = f"http://127.0.0.1:{api_port}"
    env = os.environ | {"MELD_SANDBOX_DATA": str(data), "MELD_SANDBOX_API_KEYS": f"{KEY}:load",
                        "MELD_SANDBOX_RUNNER_TOKEN": TOKEN, "PYTHONPATH": f"{ROOT}:{ROOT / 'tests'}",
                        "MELD_SANDBOX_QUOTA_SANDBOXES": str(10 ** 7),
                        "MELD_SANDBOX_QUOTA_CPU": str(10 ** 7),
                        "MELD_SANDBOX_QUOTA_MEMORY": str(10 ** 7),
                        "MELD_SANDBOX_QUOTA_DISK": str(10 ** 9)}
    if a.database_url:
        env["MELD_SANDBOX_DATABASE_URL"] = a.database_url
    logs = open(data / "processes.log", "w")
    procs = [subprocess.Popen([sys.executable, "-m", "meldsandbox.api", "--port", str(api_port)], cwd=ROOT, env=env,
                              stdout=logs, stderr=subprocess.STDOUT)]
    result = {"environments": a.environments, "runners": a.runners,
              "database": "postgresql" if a.database_url else "sqlite"}
    try:
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                if httpx.get(f"{api}/ready", timeout=2).status_code == 200: break
            except httpx.HTTPError: time.sleep(0.2)
        runner_urls = []
        for i in range(a.runners):
            rp = port()
            runner_urls.append(f"http://127.0.0.1:{rp}")
            procs.append(subprocess.Popen([sys.executable, str(ROOT / "tests" / "fake_runner.py"), "--port", str(rp),
                                           "--api-url", api, "--id", f"fake-{i}", "--cpu", "1000000",
                                           "--memory", "1000000", "--token", TOKEN],
                                          cwd=ROOT, env=env, stdout=logs, stderr=subprocess.STDOUT))
        while httpx.get(f"{api}/health").json()["live_runners"] < a.runners:
            time.sleep(0.2)
        run = "r" + str(int(time.time()))

        print(f"creating {a.environments} environments in batches of {a.batch}...", flush=True)
        t = time.perf_counter()
        latencies = asyncio.run(create_all(api, a.environments, a.batch, a.concurrency, run))
        accepted = time.perf_counter() - t
        running = wait_states(api, "running", a.environments, timeout=1800) + accepted
        result["create"] = {"accepted_seconds": accepted, "all_running_seconds": running,
                            "environments_per_second": a.environments / running, "batch_request": percentiles(latencies)}
        print(json.dumps(result["create"]), flush=True)

        time.sleep(a.settle_seconds)  # let the creation burst's event backlog drain before measuring
        print(f"steady state for {a.steady_seconds}s...", flush=True)
        stats = lambda url: httpx.get(f"{url}/_control/stats", headers={"Authorization": f"Bearer {TOKEN}"}).json()
        for url in runner_urls: stats(url)  # reset counters
        before = httpx.get(f"{api}/metrics").text
        time.sleep(a.steady_seconds)
        after = httpx.get(f"{api}/metrics").text
        runner_requests = {}
        for url in runner_urls:
            for k, v in stats(url)["requests"].items():
                runner_requests[k] = runner_requests.get(k, 0) + v
        runs = metric(after, "meld_sandbox_reconcile_runs_total") - metric(before, "meld_sandbox_reconcile_runs_total")
        result["steady_state"] = {
            "reconcile_runs": runs,
            "last_reconcile_seconds": metric(after, "meld_sandbox_reconcile_last_duration_seconds"),
            "runner_requests_per_second": {k: v / a.steady_seconds for k, v in sorted(runner_requests.items())},
            "corrective_actions": metric(after, "meld_sandbox_reconcile_actions_total") - metric(before, "meld_sandbox_reconcile_actions_total"),
        }
        print(json.dumps(result["steady_state"]), flush=True)

        headers = {"Authorization": f"Bearer {KEY}"}
        timings = []
        for _ in range(5):
            t = time.perf_counter()
            r = httpx.get(f"{api}/v1/environments", params={"limit": 1000, "label": f"load={run}"}, headers=headers, timeout=120)
            r.raise_for_status()
            timings.append(time.perf_counter() - t)
        envs = r.json()
        result["list_1000_with_label_filter"] = percentiles(timings)

        print("toolbox proxy latency (API vs. direct to runner)...", flush=True)
        # Compare against the same fake runner so the result is the proxy's own cost.
        first = envs[0]["runner_id"]
        same_runner = [e["id"] for e in envs if e["runner_id"] == first]
        direct_url = runner_urls[int(first.split("-")[1])]
        n_serial = min(300, a.toolbox_requests)
        via_serial = asyncio.run(toolbox_latency(api, "/v1/environments", KEY, same_runner, n_serial, 1))
        direct_serial = asyncio.run(toolbox_latency(direct_url, "/sandboxes", TOKEN, same_runner, n_serial, 1))
        via = asyncio.run(toolbox_latency(api, "/v1/environments", KEY, same_runner, a.toolbox_requests,
                                          a.toolbox_concurrency))
        direct = asyncio.run(toolbox_latency(direct_url, "/sandboxes", TOKEN, same_runner, a.toolbox_requests,
                                             a.toolbox_concurrency))
        result["toolbox"] = {
            "serial_via_api": via_serial, "serial_direct": direct_serial,
            "added_latency_p50_ms": via_serial["p50_ms"] - direct_serial["p50_ms"],
            f"concurrent{a.toolbox_concurrency}_via_api": via,
            f"concurrent{a.toolbox_concurrency}_direct": direct,
        }
        print(json.dumps(result["toolbox"]), flush=True)

        print(f"crashing {a.kill} sandboxes...", flush=True)
        per_runner = max(1, a.kill // a.runners)
        t = time.perf_counter()
        for url in runner_urls:
            httpx.post(f"{url}/_control/kill", json={"count": per_runner}, headers={"Authorization": f"Bearer {TOKEN}"})
        while True:
            states = {}
            for url in runner_urls:
                for k, v in stats(url)["states"].items():
                    states[k] = states.get(k, 0) + v
            if states.get("running", 0) >= a.environments:
                break
            if time.perf_counter() - t > 600:
                raise TimeoutError(f"recovery incomplete: {states}")
            time.sleep(0.25)
        result["crash_recovery"] = {"killed": per_runner * a.runners, "all_restarted_seconds": time.perf_counter() - t}
        print(json.dumps(result["crash_recovery"]), flush=True)

        print("bulk delete...", flush=True)
        t = time.perf_counter()
        r = httpx.delete(f"{api}/v1/environments", params={"label": f"load={run}"}, headers=headers, timeout=1800)
        r.raise_for_status()
        result["bulk_delete"] = {"deleted": len(r.json()["deleted"]), "seconds": time.perf_counter() - t}
        print(json.dumps(result["bulk_delete"]), flush=True)
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            try: p.wait(timeout=10)
            except subprocess.TimeoutExpired: p.kill()
        logs.close()
        if "bulk_delete" not in result:
            print((data / "processes.log").read_text()[-4000:], file=sys.stderr)
        shutil.rmtree(data, ignore_errors=True)
    print(json.dumps(result, indent=2))
    if a.output:
        Path(a.output).write_text(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
