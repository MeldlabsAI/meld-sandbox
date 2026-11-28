"""In-memory implementation of docs/runner-api.md for control-plane tests and load tests.

It keeps no VMs: lifecycle actions flip states, the toolbox echoes requests, image builds finish
after a short delay, and warm pools hand out pre-made `env_` ids. It also serves a JWKS document so
OIDC can be tested without an identity provider.
"""
import argparse
import asyncio
import json
import os
import threading
import time
import uuid

import httpx
import uvicorn
from fastapi import FastAPI, Header, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import PlainTextResponse, StreamingResponse

FULL_CAPS = {"backend": "firecracker", "isolation": "microvm", "pause": True, "hot_snapshot": True, "jailer": True,
             "pools": True, "images": True, "volumes": "block", "domain_egress": True, "events": True,
             "object_storage": "s3"}


class FakeRunner:
    def __init__(self, runner_id="fake-1", token="dev-runner-token", caps=None, cpu=64, memory=256.0,
                 image_delay=0.2, jwks=None):
        self.id, self.token, self.caps = runner_id, token, dict(caps or FULL_CAPS)
        self.cpu, self.memory = cpu, memory
        self.image_delay = image_delay
        self.jwks = jwks or {"keys": []}
        self.sandboxes: dict[str, dict] = {}
        self.files: dict[tuple, bytes] = {}
        self.pools: dict[str, dict] = {}
        self.images: dict[str, dict] = {}
        self.volumes: dict[str, dict] = {}
        self.requests: list[tuple] = []
        self.fail_next: dict[str, int] = {}   # route key -> number of failures to inject
        self.epoch, self.seq, self.events = uuid.uuid4().hex, 0, []
        self.lock = threading.RLock()
        self.app = self._build()

    # ------------------------------------------------------------------ state helpers
    def emit(self, sid, state):
        with self.lock:
            self.seq += 1
            self.events.append({"seq": self.seq, "at": time.time(), "sandbox_id": sid, "type": "state", "state": state})
            del self.events[:-5000]

    def status(self, sid):
        m = self.sandboxes[sid]
        return {"id": sid, "state": m["state"], "backend": "firecracker", "init_pid": 1 if m["state"] in ("running", "paused") else None,
                "cpu": m["spec"]["cpu"], "memory": m["spec"]["memory"], "disk": m["spec"]["disk"], "disk_used": 0, "rss": 0,
                "layers": m["spec"].get("layers", []), "network_block_all": m["spec"].get("network_block_all", False),
                "archive_bytes": m.get("archive_bytes"), "image": m["spec"].get("image"), "pool": m.get("pool")}

    def set_state(self, sid, state):
        m = self.sandboxes[sid]
        if m["state"] != state:
            m["state"] = state
            self.emit(sid, state)

    def kill(self, sid):
        """Simulate a VM crash: the runner notices and reports it as stopped."""
        self.set_state(sid, "stopped")

    def info(self):
        live = [m for m in self.sandboxes.values() if m["state"] in ("running", "paused")]
        return {"id": self.id, "capabilities": self.caps, "capacity": {"cpu": self.cpu, "memory": self.memory},
                "allocated": {"cpu": sum(m["spec"]["cpu"] for m in live), "memory": sum(m["spec"]["memory"] for m in live),
                              "disk": sum(m["spec"]["disk"] for m in self.sandboxes.values())},
                "sandboxes": len(self.sandboxes), "running": len(live),
                "images": sorted(i for i, v in self.images.items() if v["state"] == "ready"),
                "volumes": sorted(self.volumes),
                "pools": {n: len(p["available"]) for n, p in self.pools.items()}}

    def check(self, authorization, key):
        if authorization != f"Bearer {self.token}":
            raise HTTPException(401, "bad runner token")
        self.requests.append((key, time.time()))
        if self.fail_next.get(key):
            self.fail_next[key] -= 1
            raise HTTPException(500, f"injected failure for {key}")

    def make(self, sid, spec):
        if spec.get("image") and spec["image"] not in self.images:
            raise HTTPException(409, "image not available on this runner")
        for v in spec.get("volumes") or []:
            if v["id"] not in self.volumes:
                raise HTTPException(409, f"volume {v['id']} missing")
        if sid not in self.sandboxes:
            self.sandboxes[sid] = {"spec": spec, "state": "stopped", "pool": None}
            self.emit(sid, "stopped")
        return self.status(sid)

    # ------------------------------------------------------------------ HTTP
    def _build(self):
        app = FastAPI()
        r = self

        @app.get("/jwks.json")
        def jwks():
            return r.jwks

        @app.post("/_control/kill")
        def control_kill(body: dict, authorization: str = Header("")):
            """Load-test hook: crash `count` running sandboxes."""
            r.check(authorization, "control")
            with r.lock:
                victims = [s for s, m in r.sandboxes.items() if m["state"] == "running" and not m.get("pool")]
                for sid in victims[: body.get("count", 1)]:
                    r.kill(sid)
            return {"killed": min(len(victims), body.get("count", 1))}

        @app.get("/_control/stats")
        def control_stats(authorization: str = Header("")):
            r.check(authorization, "control")
            with r.lock:
                counts = {}
                for key, _ in r.requests:
                    counts[key] = counts.get(key, 0) + 1
                r.requests.clear()
                states = {}
                for m in r.sandboxes.values():
                    states[m["state"]] = states.get(m["state"], 0) + 1
            return {"requests": counts, "states": states}

        @app.get("/info")
        def info(authorization: str = Header("")):
            r.check(authorization, "info")
            return r.info()

        @app.get("/events")
        def events(since: int = 0, authorization: str = Header("")):
            r.check(authorization, "events")
            with r.lock:
                oldest = r.events[0]["seq"] if r.events else r.seq + 1
                return {"epoch": r.epoch, "seq": r.seq, "truncated": since + 1 < oldest and since < r.seq,
                        "events": [e for e in r.events if e["seq"] > since]}

        @app.get("/sandboxes")
        def list_(authorization: str = Header("")):
            r.check(authorization, "list")
            with r.lock:
                return [r.status(s) for s in r.sandboxes]

        @app.put("/sandboxes/{sid}")
        def create(sid: str, spec: dict, authorization: str = Header("")):
            r.check(authorization, "create")
            with r.lock:
                return r.make(sid, spec)

        @app.get("/sandboxes/{sid}")
        def get(sid: str, authorization: str = Header("")):
            r.check(authorization, "get")
            if sid not in r.sandboxes:
                raise HTTPException(404, "sandbox not found")
            return r.status(sid)

        @app.delete("/sandboxes/{sid}")
        def delete(sid: str, authorization: str = Header("")):
            r.check(authorization, "delete")
            with r.lock:
                if r.sandboxes.pop(sid, None) is not None:
                    r.emit(sid, "absent")
            return {"id": sid, "state": "absent"}

        @app.post("/sandboxes/{sid}/actions/{action}")
        def action(sid: str, action: str, authorization: str = Header("")):
            r.check(authorization, f"action:{action}")
            with r.lock:
                if sid not in r.sandboxes:
                    raise HTTPException(404, "sandbox not found")
                state = r.sandboxes[sid]["state"]
                target = {"start": "running", "stop": "stopped", "pause": "paused", "resume": "running",
                          "archive": "archived", "restore-hot": "running"}.get(action)
                if target is None:
                    raise HTTPException(404, "unknown action")
                if action == "pause" and state != "running":
                    raise HTTPException(409, "sandbox is not running")
                if action == "archive":
                    r.sandboxes[sid]["archive_bytes"] = 512 * 1024 * 1024
                r.set_state(sid, target)
                return r.status(sid)

        @app.post("/sandboxes/{sid}/snapshot")
        def snapshot(sid: str, body: dict, authorization: str = Header("")):
            r.check(authorization, "snapshot")
            return {"name": body["name"], "size": 1024 ** 3, "layers": [body["name"]] + r.sandboxes[sid]["spec"].get("layers", [])}

        @app.post("/sandboxes/{sid}/hot-snapshot")
        def hot(sid: str, body: dict, authorization: str = Header("")):
            r.check(authorization, "hot-snapshot")
            return {"name": body.get("name") or "hot-x", "state": "x", "memory": "y", "disk": "z"}

        @app.delete("/snapshots/{name}")
        def delete_snapshot(name: str, authorization: str = Header("")):
            r.check(authorization, "delete-snapshot")
            return {"deleted": name}

        @app.get("/sandboxes/{sid}/logs")
        async def logs(sid: str, offset: int = 0, follow: bool = False, authorization: str = Header("")):
            r.check(authorization, "logs")
            text = f"[boot] {sid} console\n".encode()[offset:]

            async def gen():
                yield text
                if follow:
                    for i in range(3):
                        await asyncio.sleep(0.05)
                        yield f"tick {i}\n".encode()
            return StreamingResponse(gen(), media_type="text/plain")

        @app.api_route("/sandboxes/{sid}/toolbox/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"])
        async def toolbox(sid: str, path: str, request: Request, authorization: str = Header("")):
            r.check(authorization, "toolbox")
            if sid not in r.sandboxes or r.sandboxes[sid]["state"] != "running":
                raise HTTPException(409, "sandbox is not running")
            body = await request.body()
            if path == "process/execute":
                cmd = json.loads(body)["command"]
                return {"exit_code": 0, "result": cmd + "\n", "stdout": cmd + "\n", "stderr": "", "timed_out": False,
                        "duration": 0.001}
            if path == "files/upload":
                r.files[(sid, request.query_params["path"])] = body
                return {"name": request.query_params["path"].rsplit("/", 1)[-1], "size": len(body),
                        "mode": request.query_params.get("mode")}
            if path == "files/download":
                key = (sid, request.query_params["path"])
                if key not in r.files:
                    raise HTTPException(404, "no such file")
                return Response(r.files[key], media_type="application/octet-stream")
            if path.startswith("proxy/"):
                _, port, rest = (path.split("/", 2) + [""])[:3]
                # Real runners consume their own token and never forward it into the guest.
                guest_auth = request.headers.get("authorization")
                if guest_auth == f"Bearer {r.token}":
                    guest_auth = None
                return Response(json.dumps({"port": int(port), "path": rest,
                                            "query": request.scope["query_string"].decode(),
                                            "cookie": request.headers.get("cookie"),
                                            "authorization": guest_auth,
                                            "traceparent": request.headers.get("traceparent")}),
                                media_type="application/json", headers={"set-cookie": "app=1; Path=/"})
            return {"path": path, "method": request.method}

        @app.put("/pools/{name}")
        def fill(name: str, body: dict, authorization: str = Header("")):
            r.check(authorization, "pool-fill")
            with r.lock:
                pool = r.pools.setdefault(name, {"available": []})
                if pool.get("spec") != body["spec"]:
                    for sid in pool["available"]:
                        r.sandboxes.pop(sid, None)
                    pool["available"] = []
                pool["spec"], pool["desired"] = body["spec"], body["count"]
                while len(pool["available"]) < body["count"]:
                    sid = "env_" + uuid.uuid4().hex[:16]
                    r.make(sid, body["spec"])
                    r.sandboxes[sid]["pool"] = name
                    r.set_state(sid, "paused")
                    pool["available"].append(sid)
                for sid in pool["available"][body["count"]:]:
                    r.sandboxes.pop(sid, None)
                del pool["available"][body["count"]:]
            return {"name": name, "desired": body["count"], "available": len(pool["available"])}

        @app.post("/pools/{name}/acquire")
        def acquire(name: str, authorization: str = Header("")):
            r.check(authorization, "pool-acquire")
            with r.lock:
                pool = r.pools.get(name)
                if not pool or not pool["available"]:
                    raise HTTPException(404, "warm pool is empty")
                sid = pool["available"].pop()
                r.sandboxes[sid]["pool"] = None
                r.set_state(sid, "running")
                status = r.status(sid)
            threading.Thread(target=fill, args=(name, {"count": pool["desired"], "spec": pool["spec"]},
                                                f"Bearer {r.token}"), daemon=True).start()
            return {"pool": name, "sandbox": status}

        @app.get("/pools")
        def pools(authorization: str = Header("")):
            r.check(authorization, "pools")
            return {n: {"desired": p["desired"], "available": len(p["available"]), "spec": p["spec"]} for n, p in r.pools.items()}

        @app.delete("/pools/{name}")
        def delete_pool(name: str, authorization: str = Header("")):
            r.check(authorization, "pool-delete")
            with r.lock:
                for sid in r.pools.pop(name, {"available": []})["available"]:
                    r.sandboxes.pop(sid, None)
            return {"name": name, "state": "absent"}

        @app.post("/images/{iid}/build", status_code=202)
        def build(iid: str, body: dict, authorization: str = Header("")):
            r.check(authorization, "image-build")
            with r.lock:
                if iid in r.images:
                    return {"id": iid, "state": r.images[iid]["state"]}
                r.images[iid] = {"state": "building", "body": body}

            def finish():
                time.sleep(r.image_delay)
                failed = "fail" in body["source"]["image"]
                config = {"env": [f"{k}={v}" for s in body["steps"] if "env" in s for k, v in s["env"].items()],
                          "workdir": next((s["workdir"] for s in reversed(body["steps"]) if "workdir" in s), None),
                          "entrypoint": [], "cmd": [], "user": None}
                r.images[iid] |= {"state": "failed" if failed else "ready", "size": 300 * 1024 ** 2,
                                  "digest": "sha256:" + "0" * 64, "config": config,
                                  "error": "pull failed: manifest unknown" if failed else None}
            threading.Thread(target=finish, daemon=True).start()
            return {"id": iid, "state": "building"}

        @app.get("/images/{iid}")
        def image(iid: str, authorization: str = Header("")):
            r.check(authorization, "image-get")
            if iid not in r.images:
                raise HTTPException(404, "image not found")
            i = r.images[iid]
            return {"id": iid, "state": i["state"], "size": i.get("size"), "digest": i.get("digest"),
                    "error": i.get("error"), "config": i.get("config"), "created_at": 0}

        @app.get("/images/{iid}/logs", response_class=PlainTextResponse)
        def image_logs(iid: str, authorization: str = Header("")):
            r.check(authorization, "image-logs")
            return f"pulling {r.images[iid]['body']['source']['image']}\n"

        @app.delete("/images/{iid}")
        def delete_image(iid: str, purge: bool = False, authorization: str = Header("")):
            r.check(authorization, "image-delete")
            r.images.pop(iid, None)
            return {"id": iid, "state": "absent"}

        @app.put("/volumes/{vid}")
        def put_volume(vid: str, body: dict, authorization: str = Header("")):
            r.check(authorization, "volume-put")
            r.volumes.setdefault(vid, {"size": body["size"]})
            return {"id": vid, "size": body["size"], "used": 0, "attached_rw": None}

        @app.get("/volumes/{vid}")
        def get_volume(vid: str, authorization: str = Header("")):
            r.check(authorization, "volume-get")
            return {"id": vid, "size": r.volumes[vid]["size"], "used": 0, "attached_rw": None}

        @app.delete("/volumes/{vid}")
        def delete_volume(vid: str, purge: bool = False, authorization: str = Header("")):
            r.check(authorization, "volume-delete")
            r.volumes.pop(vid, None)
            return {"id": vid, "state": "absent"}

        @app.websocket("/sandboxes/{sid}/tcp/{port}")
        async def tcp(websocket: WebSocket, sid: str, port: int):
            if websocket.headers.get("authorization") != f"Bearer {r.token}" or sid not in r.sandboxes:
                return await websocket.close(code=1008)
            await websocket.accept(subprotocol="binary")
            try:
                async for payload in websocket.iter_bytes():
                    await websocket.send_bytes(payload)
            except WebSocketDisconnect:
                pass

        return app

    # ------------------------------------------------------------------ process control
    def serve(self, port, api_url=None, heartbeat_interval=0.5):
        server = uvicorn.Server(uvicorn.Config(self.app, host="127.0.0.1", port=port, log_level="warning"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        while not server.started:
            time.sleep(0.01)
        self.url = f"http://127.0.0.1:{port}"
        self.server = server
        if api_url:
            self.stop_heartbeat = threading.Event()

            def beat():
                while not self.stop_heartbeat.is_set():
                    try:
                        with self.lock:
                            payload = {"url": self.url, **self.info()}
                        httpx.post(f"{api_url}/internal/runners/heartbeat", json=payload, timeout=5,
                                   headers={"Authorization": f"Bearer {self.token}"})
                    except httpx.HTTPError:
                        pass
                    self.stop_heartbeat.wait(heartbeat_interval)
            threading.Thread(target=beat, daemon=True).start()
        return self


def main():
    ap = argparse.ArgumentParser(description="Fake runner for control-plane development and load tests")
    ap.add_argument("--port", type=int, default=3403)
    ap.add_argument("--api-url", default=os.environ.get("MELD_SANDBOX_API_URL"))
    ap.add_argument("--id", default="fake-1")
    ap.add_argument("--cpu", type=int, default=64)
    ap.add_argument("--memory", type=float, default=256.0)
    ap.add_argument("--token", default=os.environ.get("MELD_SANDBOX_RUNNER_TOKEN", "dev-runner-token"))
    a = ap.parse_args()
    FakeRunner(a.id, token=a.token, cpu=a.cpu, memory=a.memory).serve(a.port, a.api_url, heartbeat_interval=2)
    print(f"fake runner {a.id} on :{a.port}", flush=True)
    threading.Event().wait()


if __name__ == "__main__":
    main()
