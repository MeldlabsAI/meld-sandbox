#!/usr/bin/env python3
"""End-to-end test. Must run as root on a Linux host with namespace/mount support."""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from meldsandbox.sdk import Client  # noqa: E402


def port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def wait(fn, timeout=15):
    end = time.time() + timeout
    error = None
    while time.time() < end:
        try:
            value = fn()
            if value: return value
        except Exception as e: error = e
        time.sleep(.1)
    raise TimeoutError(error)


def main():
    if os.geteuid() != 0:
        raise SystemExit("e2e requires root")
    data = Path(tempfile.mkdtemp(prefix="meld_sandbox-e2e-"))
    api_port, runner_port = port(), port()
    env = os.environ | {"MELD_SANDBOX_DATA": str(data), "PYTHONPATH": str(ROOT)}
    api_log = open(data / "api.log", "w+")
    runner_log = open(data / "runner.log", "w+")
    api = subprocess.Popen([sys.executable, "-m", "meldsandbox.api", "--port", str(api_port)],
                           cwd=ROOT, env=env, stdout=api_log, stderr=subprocess.STDOUT)
    runner = None
    client = Client(f"http://127.0.0.1:{api_port}")
    try:
        wait(lambda: client.http.get("/health").status_code == 200)
        runner = subprocess.Popen([sys.executable, "-m", "meldsandbox.runner", "--port", str(runner_port),
                                   "--api-url", f"http://127.0.0.1:{api_port}"], cwd=ROOT, env=env,
                                  stdout=runner_log, stderr=subprocess.STDOUT)
        wait(lambda: client.http.get("/health").json()["live_runners"] == 1)
        assert client.http.get("/ready").json()["status"] == "ready"
        metrics = client.http.get("/metrics").text
        assert "meld_sandbox_runners_live 1" in metrics
        assert "meld_sandbox_reconcile_runs_total" in metrics

        # Create retry is idempotent.
        first = client.create(name="main", cpu=2, memory=1, disk=.1, idempotency_key="create-main")
        second = client.create(name="main", cpu=2, memory=1, disk=.1, idempotency_key="create-main")
        assert first.id == second.id
        e = first

        r = e.exec("hostname; echo PID=$$; nproc; df -BM / | tail -1")
        assert r["exit_code"] == 0 and "sandbox-env_" in r["stdout"] and "\n2\n" in r["stdout"], r
        assert e.exec("mount -t tmpfs x /mnt", timeout=3)["exit_code"] != 0  # no SYS_ADMIN
        hidden = e.exec("test -z \"$(find /root /home /var/lib -mindepth 1 -print -quit)\"")
        assert hidden["exit_code"] == 0, hidden

        # File Toolbox and disk quota.
        e.write("/root/hello", "hello\n")
        assert e.exec("cat /root/hello")["stdout"] == "hello\n"
        q = e.exec("dd if=/dev/zero of=/root/fill bs=1M count=150 status=none", timeout=10)
        assert q["exit_code"] != 0 and "No space left" in q["stderr"], q
        e.exec("rm -f /root/fill")

        # Tracked foreground/background tasks.
        t = client.run_task(e.id, "echo tracked")
        assert t["status"] == "succeeded" and t["result"]["stdout"] == "tracked\n"
        t = client.run_task(e.id, "sleep .3; echo async", background=True)
        t = wait(lambda: (x if (x := client.task(t["id"]))["status"] != "running" else None))
        assert t["status"] == "succeeded"

        # pause/resume keeps a process; stop/start keeps only the filesystem.
        cmd = e.start_command("sleep .5; echo resumed")
        e.pause(); time.sleep(.2); assert e.refresh().state == "paused"
        e.resume(); wait(lambda: e.command(cmd["id"])["status"] == "exited")
        e.stop(); assert e.state == "stopped"; e.start()
        assert e.exec("cat /root/hello")["stdout"] == "hello\n"

        # Snapshot-derived environment and fork diverge independently.
        e.snapshot("base")
        derived = client.create(name="derived", snapshot="base", disk=.1)
        assert derived.exec("cat /root/hello")["stdout"] == "hello\n"
        derived.write("/root/value", "parent")
        forked = client.create(name="fork", fork_from=derived.id, disk=.1)
        forked.write("/root/value", "child")
        assert derived.exec("cat /root/value")["stdout"] == "parent"
        assert forked.exec("cat /root/value")["stdout"] == "child"

        # Isolated network namespace has loopback only.
        offline = client.create(name="offline", network_block_all=True, disk=.1)
        assert offline.exec("ip -o link | wc -l")["stdout"].strip() == "1"

        # Archive releases disk mount and transparently restores.
        e.archive(); assert e.state == "archived"
        assert not any(e.id in line for line in Path("/proc/mounts").read_text().splitlines())
        e.start(); assert e.exec("cat /root/hello")["stdout"] == "hello\n"

        # Secrets arrive as files on a private tmpfs and are re-injected after a restart.
        client.set_secret("E2E_TOKEN", "t0ps3cret")
        sec = client.create(name="secret", disk=.1, secrets=[{"name": "E2E_TOKEN"}], labels={"suite": "e2e"})
        assert sec.exec("cat /run/secrets/E2E_TOKEN")["stdout"] == "t0ps3cret"
        assert "E2E_TOKEN" not in sec.exec("env")["stdout"]
        assert "tmpfs" in sec.exec("grep ' /run/secrets ' /proc/mounts")["stdout"]
        sec.stop(); sec.start()
        assert sec.exec("cat /run/secrets/E2E_TOKEN")["stdout"] == "t0ps3cret"
        sec.snapshot("with-secret")
        clean = client.create(name="clean", snapshot="with-secret", disk=.1, labels={"suite": "e2e"})
        assert clean.exec("test -e /run/secrets/E2E_TOKEN")["exit_code"] != 0  # never in cold snapshots

        # Volumes: one writer, read-only readers.
        client.create_volume("e2e-data", 1)
        writer = client.create(name="writer", disk=.1, labels={"suite": "e2e"},
                               volumes=[{"volume": "e2e-data", "path": "/data"}])
        writer.exec("echo shared > /data/file")
        reader = client.create(name="reader", disk=.1, labels={"suite": "e2e"},
                               volumes=[{"volume": "e2e-data", "path": "/data", "read_only": True}])
        assert reader.exec("cat /data/file")["stdout"] == "shared\n"
        assert reader.exec("touch /data/nope")["exit_code"] != 0

        # Console log, preview link and labels.
        assert isinstance(writer.console_logs(), str)
        web_port = port()
        writer.start_command(f"python3 -m http.server {web_port} --bind 127.0.0.1 --directory /data")
        link = writer.create_preview(web_port)
        token_url = f"http://127.0.0.1:{api_port}/preview/{link['token']}/file"
        assert wait(lambda: httpx.get(token_url).status_code == 200 and httpx.get(token_url).text) == "shared\n"
        writer.revoke_preview(link["id"])
        assert httpx.get(token_url).status_code == 401
        assert {x.id for x in client.environments(labels={"suite": "e2e"})} == {sec.id, clean.id, writer.id, reader.id}

        # The reconciler restarts a sandbox whose init dies unexpectedly.
        init = next(json.loads(p.read_text())["init_pid"] for p in (data / "run" / "sb").glob(f"{writer.id}/meta.json"))
        os.kill(init, 9)
        wait(lambda: writer.refresh().state == "running" and writer.exec("cat /data/file")["stdout"] == "shared\n",
             timeout=30)

        deleted = client.delete_by_label({"suite": "e2e"})["deleted"]
        assert sorted(deleted) == sorted([sec.id, clean.id, writer.id, reader.id])
        client.delete_volume("e2e-data")

        for sandbox in (offline, forked, derived, e): sandbox.delete()
        wait(lambda: not any(f"{data}/run/sb/" in x for x in Path("/proc/mounts").read_text().splitlines()))
        print("E2E PASS")
    except BaseException:
        for log in (api_log, runner_log):
            log.flush(); log.seek(0); print(f"\n--- {Path(log.name).name} ---\n{log.read()}", file=sys.stderr)
        raise
    finally:
        try:
            for e in client.environments():
                try: e.delete()
                except Exception: pass
        except Exception: pass
        for proc in (runner, api):
            if proc and proc.poll() is None:
                proc.terminate()
        for proc in (runner, api):
            if proc:
                try: proc.wait(timeout=5)
                except subprocess.TimeoutExpired: proc.kill(); proc.wait()
        # Runner's shared image tmpfs intentionally survives runner restarts; detach it for the test dir.
        mounts = [line.split()[1] for line in Path("/proc/mounts").read_text().splitlines()
                  if str(data) in line.split()[1]]
        for m in sorted(mounts, key=len, reverse=True):
            subprocess.run(["umount", "-l", m], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        api_log.close(); runner_log.close()
        shutil.rmtree(data, ignore_errors=True)


if __name__ == "__main__": main()
