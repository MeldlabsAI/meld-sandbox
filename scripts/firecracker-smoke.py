#!/usr/bin/env python3
"""Firecracker runner smoke test (stdlib only).

Talks to a Rust runner directly with the runner token and exercises lifecycle, events,
hot snapshots, warm pools, streaming, images, volumes and domain egress. Every resource
it creates carries a `smoke` marker and is removed at the end, also on failure.

    python3 scripts/firecracker-smoke.py --url http://127.0.0.1:3003 --token dev-runner-token
"""
import argparse
import hashlib
import http.client
import json
import os
import re
import sys
import time
import uuid
from urllib.parse import quote, urlsplit

ENV_ID = re.compile(r"^env_[0-9a-f]{16}$")


class Runner:
    def __init__(self, url, token):
        u = urlsplit(url)
        self.host, self.port = u.hostname, u.port or 80
        self.headers = {"Authorization": f"Bearer {token}"}

    def conn(self, timeout):
        return http.client.HTTPConnection(self.host, self.port, timeout=timeout)

    def request(self, method, path, body=None, timeout=120, expect=(200, 201, 202), raw=False):
        c = self.conn(timeout)
        headers = dict(self.headers)
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        c.request(method, path, body=data, headers=headers)
        r = c.getresponse()
        payload = r.read()
        c.close()
        if expect and r.status not in expect:
            raise AssertionError(f"{method} {path} -> {r.status}: {payload[:600]!r}")
        if raw:
            return r.status, payload
        return r.status, (json.loads(payload) if payload else None)

    def get(self, path, **kw):
        return self.request("GET", path, **kw)[1]

    def exec(self, sid, command, timeout=60):
        _, r = self.request("POST", f"/sandboxes/{sid}/toolbox/process/execute",
                            {"command": command, "timeout": timeout}, timeout=timeout + 30)
        return r

    def stream(self, path, timeout=60):
        """Yield (elapsed, chunk) pairs of a streaming GET."""
        c = self.conn(timeout)
        c.request("GET", path, headers=self.headers)
        r = c.getresponse()
        assert r.status == 200, (path, r.status, r.read()[:300])
        start = time.monotonic()
        while True:
            chunk = r.read1(65536)
            if not chunk:
                break
            yield time.monotonic() - start, chunk
        c.close()


def new_id():
    return "env_" + uuid.uuid4().hex[:16]


def wait(predicate, timeout, what, interval=0.5):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = predicate()
            if last:
                return last
        except AssertionError as e:
            last = e
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {what}: {last!r}")


def step(name):
    print(f"--- {name}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:3003")
    ap.add_argument("--token", default=os.environ.get("MELD_SANDBOX_RUNNER_TOKEN", "dev-runner-token"))
    ap.add_argument("--disk", type=float, default=3, help="GiB; must exceed the base rootfs")
    ap.add_argument("--skip", default="", help="comma-separated: hot,pools,stream,image,volumes,egress,netns,cow,templates")
    args = ap.parse_args()
    skip = set(filter(None, args.skip.split(",")))
    rn = Runner(args.url, args.token)
    created, volumes, pools, images = [], [], [], []
    base = {"cpu": 1, "memory": 0.5, "disk": args.disk}

    def create(spec, start=True):
        sid = new_id()
        created.append(sid)
        rn.request("PUT", f"/sandboxes/{sid}", spec)
        if start:
            s = rn.request("POST", f"/sandboxes/{sid}/actions/start", timeout=120)[1]
            assert s["state"] == "running", s
        return sid

    try:
        step("info")
        info = rn.get("/info")
        caps = info["capabilities"]
        for key in ("hot_snapshot", "pools", "images", "domain_egress", "events"):
            assert caps[key] is True, caps
        assert caps["volumes"] == "block" and "images" in info and "pools" in info, info
        jailer = caps["jailer"]
        print(f"jailer={jailer} object_storage={caps['object_storage']}")
        cursor = rn.get("/events")["seq"]

        step("create/start/exec")
        a = create(dict(base))
        r = rn.exec(a, "uname -r; cat /proc/cmdline | tr ' ' '\\n' | grep -c meld_sandbox")
        assert r["exit_code"] == 0, r
        alloc = rn.get("/info")["allocated"]
        assert alloc["cpu"] >= 1 and alloc["memory"] >= 0.5, alloc

        step("events")
        ev = rn.get(f"/events?since={cursor}")
        assert not ev["truncated"], ev
        states = [e["state"] for e in ev["events"] if e["sandbox_id"] == a and e["type"] == "state"]
        assert states[-1] == "running" and "starting" in states, states

        step("pause/resume")
        _, cmd = rn.request("POST", f"/sandboxes/{a}/toolbox/process/commands",
                            {"command": "sleep 1; echo resumed"})
        assert rn.request("POST", f"/sandboxes/{a}/actions/pause")[1]["state"] == "paused"
        status, _ = rn.request("POST", f"/sandboxes/{a}/toolbox/process/execute",
                               {"command": "true"}, expect=None)
        assert status == 409, status
        time.sleep(1.5)
        assert rn.request("POST", f"/sandboxes/{a}/actions/resume")[1]["state"] == "running"
        wait(lambda: rn.get(f"/sandboxes/{a}/toolbox/process/commands/{cmd['id']}")["exit_code"] == 0,
             10, "resumed command")

        if "stream" not in skip:
            step("streaming logs follow")
            _, cmd = rn.request("POST", f"/sandboxes/{a}/toolbox/process/commands",
                                {"command": "for i in 1 2 3 4; do echo line$i; sleep 0.5; done"})
            chunks = list(rn.stream(f"/sandboxes/{a}/toolbox/process/commands/{cmd['id']}/logs?follow=true"))
            text = b"".join(c for _, c in chunks).decode()
            assert text == "line1\nline2\nline3\nline4\n", text
            assert chunks[0][0] < 1.0 and chunks[-1][0] > 1.2, [t for t, _ in chunks]
            console = rn.request("GET", f"/sandboxes/{a}/logs", raw=True)[1]
            assert b"Linux version" in console or len(console) > 0, console[:200]

            step("large upload/download (96 MiB)")
            size, block = 96 << 20, os.urandom(1 << 20)
            digest = hashlib.sha256()
            c = rn.conn(300)
            c.putrequest("PUT", f"/sandboxes/{a}/toolbox/files/upload?path={quote('/root/big.bin')}")
            for k, v in rn.headers.items():
                c.putheader(k, v)
            c.putheader("Transfer-Encoding", "chunked")
            c.endheaders()
            for i in range(size // len(block)):
                piece = block[:-1] + bytes([i % 256])
                digest.update(piece)
                c.send(b"%x\r\n%s\r\n" % (len(piece), piece))
            c.send(b"0\r\n\r\n")
            r = c.getresponse()
            body = r.read()
            assert r.status == 200 and json.loads(body)["size"] == size, (r.status, body[:300])
            c.close()
            down = hashlib.sha256()
            total = 0
            for _, chunk in rn.stream(f"/sandboxes/{a}/toolbox/files/download?path={quote('/root/big.bin')}", 300):
                down.update(chunk)
                total += len(chunk)
            assert total == size and down.hexdigest() == digest.hexdigest(), total
            rn.exec(a, "rm -f /root/big.bin")

        if "hot" not in skip:
            step("hot snapshot + restore-hot")
            _, sleeper = rn.request("POST", f"/sandboxes/{a}/toolbox/process/commands", {"command": "sleep 600"})
            rn.exec(a, "echo before > /root/marker && sync")
            _, snap = rn.request("POST", f"/sandboxes/{a}/hot-snapshot", {"name": f"smoke-{a}"}, timeout=300)
            assert snap["manifest"]["jailer"] == jailer, snap
            rn.exec(a, f"kill -9 {sleeper['pid']}; echo after > /root/marker; sync")
            assert rn.exec(a, f"kill -0 {sleeper['pid']}")["exit_code"] != 0
            s = rn.request("POST", f"/sandboxes/{a}/actions/restore-hot", timeout=300)[1]
            assert s["state"] == "running", s
            assert rn.exec(a, "cat /root/marker")["stdout"] == "before\n"
            assert rn.exec(a, f"kill -0 {sleeper['pid']}")["exit_code"] == 0, "process did not survive restore"

        if "pools" not in skip:
            step("warm pool")
            name = f"smoke-{uuid.uuid4().hex[:6]}"
            pools.append(name)
            spec = dict(base, network_block_all=True)
            _, filled = rn.request("PUT", f"/pools/{name}", {"count": 1, "spec": spec}, timeout=300)
            assert filled["available"] == 1, filled
            members = [s for s in rn.get("/sandboxes") if s.get("pool") == name]
            assert len(members) == 1 and members[0]["state"] == "paused", members
            assert rn.get("/info")["pools"][name] == 1
            t = time.monotonic()
            _, got = rn.request("POST", f"/pools/{name}/acquire")
            acquire_ms = (time.monotonic() - t) * 1000
            sb = got["sandbox"]
            created.append(sb["id"])
            assert ENV_ID.match(sb["id"]) and sb["pool"] is None and sb["state"] == "running", sb
            assert rn.exec(sb["id"], "echo pooled")["stdout"] == "pooled\n"
            print(f"acquire {acquire_ms:.1f} ms")
            wait(lambda: rn.get("/pools")[name]["available"] == 1, 120, "pool replenishment")
            rn.request("DELETE", f"/pools/{name}", timeout=120)
            pools.remove(name)
            assert not [s for s in rn.get("/sandboxes") if s.get("pool") == name]

        if "volumes" not in skip:
            step("volumes: RW writer, RO reader, RW exclusivity")
            vol = f"vol_smoke{uuid.uuid4().hex[:8]}"
            volumes.append(vol)
            rn.request("PUT", f"/volumes/{vol}", {"size": 1})
            writer = create(dict(base, volumes=[{"id": vol, "path": "/data", "read_only": False}]))
            assert rn.get(f"/volumes/{vol}")["attached_rw"] == writer
            assert rn.exec(writer, "echo shared > /data/hello && sync")["exit_code"] == 0
            reader = create(dict(base, volumes=[{"id": vol, "path": "/data", "read_only": True}]))
            assert rn.exec(reader, "cat /data/hello")["stdout"] == "shared\n"
            assert rn.exec(reader, "touch /data/nope")["exit_code"] != 0, "RO mount is writable"
            second = create(dict(base, volumes=[{"id": vol, "path": "/data"}]), start=False)
            status, _ = rn.request("POST", f"/sandboxes/{second}/actions/start", expect=None, timeout=60)
            assert status == 409, status
            status, _ = rn.request("DELETE", f"/volumes/{vol}", expect=None)
            assert status == 409, status
            for sid in (writer, reader, second):
                rn.request("DELETE", f"/sandboxes/{sid}", timeout=120)
                created.remove(sid)
            rn.request("DELETE", f"/volumes/{vol}")
            volumes.remove(vol)

        if "egress" not in skip:
            step("domain egress")
            e = create(dict(base, network_allow_domains=["pypi.org"], network_allow_ports=[443]))
            r = rn.exec(e, "curl -sS -o /dev/null -w '%{http_code}' --max-time 15 https://pypi.org/simple/", 40)
            assert r["stdout"] == "200", r
            r = rn.exec(e, "getent hosts example.com", 20)
            assert r["exit_code"] != 0, r
            r = rn.exec(e, "curl -sS -o /dev/null --max-time 5 https://1.1.1.1/", 20)
            assert r["exit_code"] != 0, r
            r = rn.exec(e, "curl -sS -o /dev/null --max-time 5 http://pypi.org/", 20)
            assert r["exit_code"] != 0, "port policy not applied to admitted address"
            rn.request("DELETE", f"/sandboxes/{e}", timeout=120)
            created.remove(e)

        if "netns" not in skip:
            step("per-VM network namespaces")
            n1, n2 = create(base), create(base)
            addr = "ip -4 -o addr show dev eth0 | awk '{print $4}'; ip route show default | awk '{print $3}'"
            r1, r2 = rn.exec(n1, addr)["stdout"], rn.exec(n2, addr)["stdout"]
            assert r1 == r2 == "169.254.200.2/30\n169.254.200.1\n", (r1, r2)  # identical in every VM
            r = rn.exec(n1, "curl -sS -o /dev/null -w '%{http_code}' --max-time 15 https://pypi.org/simple/", 40)
            assert r["stdout"] == "200", r  # NAT through namespace and runner
            port = urlsplit(args.url).port or 80
            for target in ("http://169.254.169.254/latest/meta-data/",   # cloud metadata
                           f"http://172.30.0.1:{port}/info",            # runner host via a link address
                           "http://172.30.0.2:22/", "http://172.30.0.6:22/"):  # other VMs' namespaces
                r = rn.exec(n1, f"curl -sS -o /dev/null --connect-timeout 3 --max-time 5 {target}", 20)
                assert r["exit_code"] != 0, (target, r)
            for sid in (n1, n2):
                rn.request("DELETE", f"/sandboxes/{sid}", timeout=120)
                created.remove(sid)

        if "cow" not in skip and rn.get("/info")["capabilities"].get("cow_disks"):
            step("copy-on-write disks")
            mib = 1 << 20
            cw_a = create(base)
            used0 = rn.get(f"/sandboxes/{cw_a}")["disk_used"]
            assert used0 < 256 * mib, f"base copied into the sandbox? {used0}"
            r = rn.exec(cw_a, "dd if=/dev/urandom of=/root/blob bs=1M count=64 status=none && sync && "
                           "sha256sum /root/blob > /root/blob.sha && df -B1 --output=size / | tail -1", 120)
            assert int(r["stdout"].split()[-1]) > 0.9 * args.disk * 1024 ** 3, r
            used1 = rn.get(f"/sandboxes/{cw_a}")["disk_used"]
            assert used1 - used0 >= 60 * mib, (used0, used1)
            check = "sha256sum -c --quiet /root/blob.sha && echo ok"
            rn.request("POST", f"/sandboxes/{cw_a}/actions/stop", timeout=120)
            rn.request("POST", f"/sandboxes/{cw_a}/actions/start", timeout=120)
            assert rn.exec(cw_a, check, 60)["stdout"] == "ok\n", "data lost across stop/start"
            # Fork a stopped sandbox: shares the base, copies the overlay, then diverges.
            rn.request("POST", f"/sandboxes/{cw_a}/actions/stop", timeout=120)
            cw_b = create(dict(base, copy_from=cw_a))
            assert rn.exec(cw_b, check, 60)["stdout"] == "ok\n"
            rn.exec(cw_b, "echo fork-only > /root/fork && sync")
            rn.request("POST", f"/sandboxes/{cw_a}/actions/start", timeout=120)
            assert rn.exec(cw_a, "test -e /root/fork")["exit_code"] != 0, "fork wrote into its source"
            # Cold snapshot (flattened through the mount) and a sandbox from it.
            snap = f"snap_smoke{uuid.uuid4().hex[:8]}"
            rn.request("POST", f"/sandboxes/{cw_a}/snapshot", {"name": snap}, timeout=300)
            cw_c = create(dict(base, layers=[snap]))
            assert rn.exec(cw_c, check, 60)["stdout"] == "ok\n", "snapshot lost data"
            # Archive (flattened offline) and restore.
            rn.request("POST", f"/sandboxes/{cw_c}/actions/archive", timeout=300)
            rn.request("POST", f"/sandboxes/{cw_c}/actions/start", timeout=300)
            assert rn.exec(cw_c, check, 60)["stdout"] == "ok\n", "archive lost data"
            for sid in (cw_a, cw_b, cw_c):
                rn.request("DELETE", f"/sandboxes/{sid}", timeout=120)
                created.remove(sid)
            rn.request("DELETE", f"/snapshots/{snap}")

        if "templates" not in skip:
            step("template snapshots: create by restore")
            shape = dict(base, memory=0.75)  # a shape no earlier step has started
            for t in rn.get("/templates") if rn.get("/info")["capabilities"].get("templates") else []:
                if t["key"]["mem_mib"] == 768:  # left by an earlier run on this runner
                    rn.request("DELETE", f"/templates/{t['id']}")
            first = create(shape)
            cold = rn.get(f"/sandboxes/{first}")["last_start"]
            if not rn.get("/info")["capabilities"].get("templates"):
                assert cold["mode"] == "cold", cold
                print("templates disabled without the jailer; cold boot only")
            else:
                assert cold["mode"] == "cold" and "not built" in (cold["fallback"] or ""), cold
                wait(lambda: any(t["key"]["mem_mib"] == 768 and t["key"]["network"] for t in rn.get("/templates")),
                     300, "template build", interval=1)
                clones = [create(dict(shape, env={"CLONE": name})) for name in ("a", "b")]
                policy = create(dict(shape, network_allow_domains=["pypi.org"], network_allow_ports=[443]))
                starts = {s: rn.get(f"/sandboxes/{s}")["last_start"] for s in [*clones, policy]}
                assert all(v["mode"] == "template" for v in starts.values()), starts
                print(f"cold start {cold['ms']:.0f} ms; template starts "
                      + ", ".join(f"{v['ms']:.0f}" for v in starts.values()) + " ms")
                want = args.disk * 1024 ** 3
                for sid, name in zip(clones, ("a", "b")):
                    r = rn.exec(sid, "echo $CLONE; hostname; date +%s; df -B1 --output=size / | tail -1")
                    env, host, clock, size = r["stdout"].split()
                    assert env == name and host == f"sandbox-{sid[:8]}", r
                    assert abs(int(clock) - time.time()) < 5, f"guest clock off: {clock}"
                    assert int(size) > 0.9 * want, f"root not grown: {size} of {want}"
                    r = rn.exec(sid, "curl -sS -o /dev/null -w '%{http_code}' --max-time 15 https://pypi.org/simple/", 40)
                    assert r["stdout"] == "200", r
                rnd = [rn.exec(s, "cat /proc/sys/kernel/random/uuid; head -c 16 /dev/urandom | od -An -tx1")["stdout"]
                       for s in clones]
                assert rnd[0] != rnd[1], "clones share RNG output"
                rn.exec(clones[0], "echo mine > /root/only-a && sync")
                assert rn.exec(clones[1], "test -e /root/only-a")["exit_code"] != 0, "clones share a disk"
                r = rn.exec(policy, "curl -sS -o /dev/null -w '%{http_code}' --max-time 15 https://pypi.org/simple/", 40)
                assert r["stdout"] == "200", r
                assert rn.exec(policy, "getent hosts example.com", 20)["exit_code"] != 0, "domain policy bypassed"
                # A later start is an ordinary cold boot of the clone's own disk.
                rn.request("POST", f"/sandboxes/{clones[0]}/actions/stop", timeout=120)
                rn.request("POST", f"/sandboxes/{clones[0]}/actions/start", timeout=120)
                assert rn.get(f"/sandboxes/{clones[0]}")["last_start"]["mode"] == "cold"
                assert rn.exec(clones[0], "cat /root/only-a")["stdout"] == "mine\n"
                for sid in [*clones, policy]:
                    rn.request("DELETE", f"/sandboxes/{sid}", timeout=120)
                    created.remove(sid)
            rn.request("DELETE", f"/sandboxes/{first}", timeout=120)
            created.remove(first)

        if "image" not in skip:
            step("image build from python:3.12-slim")
            img = f"img_smoke{uuid.uuid4().hex[:8]}"
            images.append(img)
            rn.request("POST", f"/images/{img}/build", {
                "source": {"image": "python:3.12-slim"},
                "steps": [{"env": {"SMOKE": "1"}}, {"workdir": "/app"},
                          {"run": "pip --version > /app/pip.txt"}],
                "disk": 4})
            rec = wait(lambda: (x := rn.get(f"/images/{img}"))["state"] != "building" and x,
                       1200, "image build", interval=3)
            log = rn.request("GET", f"/images/{img}/logs", raw=True)[1].decode(errors="replace")
            assert rec["state"] == "ready", (rec, log[-3000:])
            print(f"image size {rec['size'] >> 20} MiB digest {rec['digest']}")
            assert img in rn.get("/info")["images"]
            s = create({"cpu": 1, "memory": 0.5, "disk": 2, "image": img})
            r = rn.exec(s, "echo $SMOKE; pwd; cat /app/pip.txt; python3 --version; ip -V 2>&1 || echo no-iproute2")
            lines = r["stdout"].splitlines()
            assert r["exit_code"] == 0 and lines[0] == "1" and lines[1] == "/app", r
            assert lines[2].startswith("pip ") and lines[3].startswith("Python 3.12"), r
            rn.request("DELETE", f"/sandboxes/{s}", timeout=120)
            created.remove(s)

        step("stop/delete")
        assert rn.request("POST", f"/sandboxes/{a}/actions/stop")[1]["state"] == "stopped"
        print("SMOKE PASS")
    finally:
        for sid in created:
            try:
                rn.request("DELETE", f"/sandboxes/{sid}", timeout=120, expect=None)
            except Exception as e:  # noqa: BLE001
                print(f"cleanup {sid}: {e}", file=sys.stderr)
        for name in pools:
            rn.request("DELETE", f"/pools/{name}", timeout=120, expect=None)
        for vol in volumes:
            rn.request("DELETE", f"/volumes/{vol}?purge=true", expect=None)
        for img in images:
            rn.request("DELETE", f"/images/{img}?purge=true", expect=None)
        left = [s["id"] for s in rn.get("/sandboxes")]
        print(f"remaining sandboxes: {left}")


if __name__ == "__main__":
    main()
