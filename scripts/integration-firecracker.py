#!/usr/bin/env python3
"""Full-stack check: control plane + Rust Firecracker runner, driven only through the public API.

Run against a deployment that has at least one Firecracker runner and outbound internet access:

    python3 scripts/integration-firecracker.py --url http://127.0.0.1:3000 --key "$MELD_SANDBOX_API_KEY"

Covers image builds, image env/workdir, secrets, domain egress, preview links, volumes, warm pools,
hot snapshots, streaming logs, batch/fork/bulk delete, and cleans up everything it creates.
"""
import argparse
import sys
import time
import uuid

import httpx

sys.path.insert(0, __file__.rsplit("/scripts/", 1)[0])
from meldsandbox.sdk import Client, Error  # noqa: E402

RUN = uuid.uuid4().hex[:6]
LABELS = {"integration": RUN}


def step(name):
    print(f"[{time.strftime('%H:%M:%S')}] {name}", flush=True)


def wait(fn, timeout=120, interval=0.5, what="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(interval)
    raise TimeoutError(f"{what} not reached within {timeout}s")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:3000")
    ap.add_argument("--key", default="dev-key")
    ap.add_argument("--skip-hot", action="store_true", help="skip hot snapshot checks")
    a = ap.parse_args()
    c = Client(a.url, a.key, timeout=900)
    image = f"int-py-{RUN}"
    volume = f"int-vol-{RUN}"
    pool = f"int-{RUN}"
    secret = f"INT_SECRET_{RUN}"
    try:
        wait(lambda: httpx.get(f"{a.url}/health").json()["live_runners"] >= 1, what="live runner")
        caps = httpx.get(f"{a.url}/v1/capabilities", headers={"Authorization": f"Bearer {a.key}"}).json()[0]["capabilities"]
        assert caps["backend"] == "firecracker" and caps["images"] and caps["domain_egress"], caps

        step("build image from python:3.12-slim with env, workdir and a run step")
        img = c.create_image(image, base="python:3.12-slim", steps=[
            {"env": {"GREETING": "hello-from-image"}}, {"workdir": "/app"},
            {"run": "python3 -c \"open('/app/built.txt','w').write('built\\n')\" && pip --version"}])
        img = c.wait_image(image, img["version"], timeout=1200)
        assert img["state"] == "ready", c.image_logs(image, img["version"])
        print(f"    image {img['id']} size={img['size']} digest={img['digest'][:19]}…")

        step("environment from the image with a secret and domain egress")
        c.set_secret(secret, "integration-secret-value")
        e = c.create(image=image, disk=4, labels=LABELS, secrets=[{"name": secret}],
                     network_allow_domains=["pypi.org", "*.pythonhosted.org"], network_allow_ports=[443, 53])
        assert e.state == "running" and e.data["image"] == f"{image}:{img['version']}"
        r = e.exec("echo $GREETING; pwd; cat built.txt; cat /run/secrets/" + secret)
        assert r["stdout"].split() == ["hello-from-image", "/app", "built", "integration-secret-value"], r
        assert secret not in e.exec("env")["stdout"]
        probe = ("import urllib.request,sys\n"
                 "try:\n urllib.request.urlopen(sys.argv[1], timeout=10); print('ok')\n"
                 "except Exception as e: print('blocked', type(e).__name__)\n")
        e.write("/app/probe.py", probe)
        assert e.exec("python3 /app/probe.py https://pypi.org/simple/", timeout=60)["stdout"].strip() == "ok"
        assert e.exec("python3 /app/probe.py https://example.com/", timeout=60)["stdout"].startswith("blocked")
        assert e.exec("python3 /app/probe.py https://1.1.1.1/", timeout=60)["stdout"].startswith("blocked")

        step("preview link to an HTTP server inside the MicroVM")
        e.start_command("python3 -m http.server 8000 --directory /app")
        link = e.create_preview(8000, expires_in=600)
        url = f"{a.url}/preview/{link['token']}/built.txt"
        assert wait(lambda: httpx.get(url, timeout=10).text == "built\n", timeout=30, what="preview response")
        e.revoke_preview(link["id"])
        assert httpx.get(url, timeout=10).status_code == 401

        step("streaming command logs and console log")
        cmd = e.start_command("for i in 1 2 3; do echo line-$i; sleep 0.2; done")
        assert "line-3" in "".join(e.stream_logs(cmd["id"]))
        assert e.console_logs()

        step("volume: one writer, a read-only reader")
        c.create_volume(volume, 1)
        writer = c.create(disk=2, labels=LABELS, network_block_all=True, volumes=[{"volume": volume, "path": "/data"}])
        writer.exec("echo shared-data > /data/file && sync")
        reader = c.create(disk=2, labels=LABELS, network_block_all=True,
                          volumes=[{"volume": volume, "path": "/data", "read_only": True}])
        assert reader.exec("cat /data/file")["stdout"] == "shared-data\n"
        assert reader.exec("touch /data/x")["exit_code"] != 0
        with_err = None
        try:
            c.create(disk=2, volumes=[{"volume": volume, "path": "/data"}])
        except Error as err:
            with_err = err
        assert with_err and with_err.status == 409

        step("warm pool allocation through the public API")
        c.set_pool(pool, 1, cpu=1, memory=0.5, disk=2, network_block_all=True)
        wait(lambda: next(p for p in c.pools() if p["name"] == pool)["available"] and
             sum(next(p for p in c.pools() if p["name"] == pool)["available"].values()) >= 1,
             timeout=180, what="pool member")
        t = time.perf_counter()
        pooled = c.create(cpu=1, memory=0.5, disk=2, network_block_all=True, labels=LABELS)
        elapsed = (time.perf_counter() - t) * 1000
        assert pooled.data["pooled"] and pooled.exec("echo pooled")["stdout"] == "pooled\n"
        print(f"    pooled create through the API: {elapsed:.1f} ms")

        if not a.skip_hot:
            step("hot snapshot keeps memory; restore rewinds it")
            hot = c.create(disk=2, labels=LABELS, network_block_all=True)
            hot.exec("echo before > /tmp/marker")  # /tmp is a guest tmpfs: memory, not disk
            hot.hot_snapshot()
            hot.exec("echo after > /tmp/marker")
            hot.restore_hot()
            assert hot.exec("cat /tmp/marker")["stdout"] == "before\n"

        step("batch, fork and bulk delete by label")
        batch = c.batch(3, disk=2, network_block_all=True, labels=LABELS)
        wait(lambda: all(c.get(b.id).state == "running" for b in batch), timeout=180, what="batch running")
        forks = batch[0].fork(2)
        assert all(f.state == "running" for f in forks)
        print("INTEGRATION PASS")
    finally:
        step("cleanup")
        for fn, arg in [(c.delete_by_label, LABELS), (c.delete_pool, pool)]:
            try: fn(arg)
            except Error: pass
        try:
            wait(lambda: not c.environments(labels=LABELS), timeout=120, what="deletion")
        except TimeoutError:
            pass
        for fn, args in [(c.delete_volume, (volume,)), (c.delete_secret, (secret,))]:
            try: fn(*args)
            except Error: pass
        try:
            for v in c.images(image):
                c.delete_image(image, v["version"])
        except Error:
            pass


if __name__ == "__main__":
    main()
