"""Mobile-friendly Split-View Cloud Workstation Gateway for Blender 3D, CAD, and Chip Design (EDA).

Extends the coordinated desktop Broker pattern (`examples/personal_agent/workbench.py`)
with multi-domain workstation orchestration (`blender`, `cad`, `eda`), proxied interactive
3D / CAD / GDSII preview (`/w/{token}/viewer/...`), and 3-way parallel `client.fork()`
exploration (`/w/{token}/fork_explore`).
"""
import asyncio
from contextlib import asynccontextmanager
import fcntl
import json
import os
from pathlib import Path
import secrets
import threading
import time

import httpx
import uvicorn
import websockets
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field

from examples.common import checked, parser
from examples.personal_agent.rfb import ClientFrames
from examples.personal_agent.run import load_binding, resume_workspace
from examples.workstation.domains import (
    WORK,
    ensure_workstation_desktop,
    fork_explore_blender,
    fork_explore_cad,
    fork_explore_eda,
    fork_explore_godot,
    fork_explore_gpu,
    fork_explore_manim,
    run_blender_workstation,
    run_cad_workstation,
    run_eda_workstation,
    run_godot_workstation,
    run_gpu_workstation,
    run_manim_workstation,
)
from examples.workstation.flagship_demos import (
    run_batch_sku_workstation,
    run_interior_workstation,
)
from examples.workstation.pharma import run_pharma_workstation
from meldsandbox.proxy import subpath
from meldsandbox.sdk import Client


class WorkstationBroker:
    def __init__(self, client, binding, store, *, domain="blender", idle_seconds=900, preview_seconds=1800, clock=time.time):
        self.client, self.binding, self.store = client, binding, Path(store)
        self.idle_seconds, self.preview_seconds = idle_seconds, preview_seconds
        self.now = clock
        self.lock = threading.RLock()
        if self.store.exists():
            self.data = json.loads(self.store.read_text())
            if self.data["environment_id"] != binding["environment_id"] or self.data["api_url"] != binding["url"]:
                raise ValueError("Workstation store belongs to a different workspace")
        else:
            self.data = {
                "environment_id": binding["environment_id"],
                "api_url": binding["url"],
                "domain": domain,
                "view_token": secrets.token_urlsafe(32),
                "agent_token": secrets.token_urlsafe(32),
                "generation": 0,
                "summary": "",
                "agent_state": "idle",
                "accepted_inputs": 0,
                "blocked_inputs": 0,
                "last_activity": self.now(),
                "previews": {},
            }
        self.data.update(generation=self.data["generation"] + 1, control="human", lease_until=0, agent_worker=None)
        if self.data["agent_state"] in ("thinking", "running"):
            self.data["agent_state"] = "interrupted"
        self.data["lifecycle"] = client.get(binding["environment_id"]).state
        self.data["ready"] = False
        self._save()

    def _save(self):
        self.store.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temp = self.store.with_name(self.store.name + ".tmp")
        fd = os.open(temp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(self.data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, self.store)

    def _touch(self):
        self.data["last_activity"] = self.now()

    def environment(self):
        return self.client.get(self.binding["environment_id"])

    def status(self):
        with self.lock:
            self.data["lifecycle"] = self.environment().state
            if self.data["lifecycle"] != "running":
                self.data["ready"] = False
            return {k: v for k, v in self.data.items() if k not in ("view_token", "agent_token", "previews", "api_url")}

    def previews(self, *, force=False):
        with self.lock:
            current = self.data.get("previews") or {}
            if not force and current and "viewer" in current and current["expires_at"] - self.now() > min(120, self.preview_seconds / 3):
                return current
            e = self.environment()
            if e.state != "running":
                raise HTTPException(409, "Workstation is sleeping")
            static = e.create_preview(6080, expires_in=self.preview_seconds)
            tcp = e.create_preview(5900, expires_in=self.preview_seconds)
            viewer = e.create_preview(8090, expires_in=self.preview_seconds)
            current = {
                "static": static,
                "tcp": tcp,
                "viewer": viewer,
                "expires_at": min(static["expires_at"], tcp["expires_at"], viewer["expires_at"]),
            }
            self.data["previews"] = current
            self._save()
            return current

    def preview_url(self, kind, path):
        preview = self.previews()[kind]
        return f"{self.binding['url'].rstrip('/')}/preview/{preview['token']}/{path}"

    def ensure_running(self):
        with self.lock:
            started = time.monotonic()
            e = resume_workspace(self.client, self.binding)
            if self.data.get("ready") and e.exec(
                "python3 -c \"import urllib.request,json; assert json.load(urllib.request.urlopen('http://127.0.0.1:8090/api/health',timeout=1))['version']==1\""
                " && pgrep -x Xvfb && pgrep -x x11vnc",
                timeout=5,
            )["exit_code"] == 0:
                self._touch()
                self.previews()
                self.data["last_wake_seconds"] = round(time.monotonic() - started, 3)
                self._save()
                return
            ensure_workstation_desktop(e, domain=self.data.get("domain", "blender"))
            self.data["lifecycle"] = "running"
            if not self.data.get("ready"):
                for preview in e.previews():
                    if preview["port"] in (5900, 6080, 8090):
                        e.revoke_preview(preview["id"])
            self.data["ready"] = True
            self._touch()
            self.previews(force=True)
            self.data["last_wake_seconds"] = round(time.monotonic() - started, 3)
            self._save()

    def _release_keys(self):
        if self.data.get("ready") and self.environment().state == "running":
            checked(
                self.environment(),
                "DISPLAY=:99 xdotool keyup Shift_L Shift_R Control_L Control_R Alt_L Alt_R Super_L Super_R; "
                "DISPLAY=:99 xdotool mouseup 1 mouseup 2 mouseup 3",
                timeout=10,
            )

    def control(self, action):
        with self.lock:
            if action == "wake":
                was_stopped = self.environment().state != "running"
                self.ensure_running()
                if was_stopped:
                    self.data.update(control="human", generation=self.data["generation"] + 1, lease_until=0, agent_worker=None)
                self._touch()
                self._save()
                return self.status()
            if action == "agent":
                self.ensure_running()
            elif action == "renew":
                self.previews(force=True)
                return self.status()
            elif action not in ("pause", "takeover", "sleep"):
                raise HTTPException(400, "Unknown action")
            self.data["generation"] += 1
            self.data["control"] = {"agent": "agent", "pause": "paused"}.get(action, "human")
            self.data["lease_until"] = 0
            self.data["agent_worker"] = None
            self._touch()
            self._save()
            self._release_keys()
            if action == "sleep":
                e = self.environment()
                if e.state == "running":
                    checked(e, "sync", timeout=10)
                    e.stop()
                elif e.state == "paused":
                    e.resume()
                    return self.control("sleep")
                for preview in e.previews():
                    if preview["port"] in (5900, 6080, 8090):
                        e.revoke_preview(preview["id"])
                self.data.update(lifecycle="stopped", ready=False, previews={})
                self._save()
            return self.status()

    def maybe_sleep(self):
        with self.lock:
            if (
                self.data["lifecycle"] == "running"
                and self.now() - self.data["last_activity"] > self.idle_seconds
                and self.data.get("lease_until", 0) < self.now()
            ):
                self.control("sleep")
                return True
            return False

    def run_domain_task(self, domain: str, mode: str = "reference", run_forks: bool = False):
        if domain not in ("pharma", "interior", "batch_sku", "blender", "cad", "eda", "manim", "godot", "gpu_lab"):
            raise HTTPException(400, "Unsupported workstation domain")
        with self.lock:
            self.data["domain"] = domain
            self.ensure_running()
            self.data.update(
                control="agent",
                agent_state="running",
                generation=self.data["generation"] + 1,
                lease_until=self.now() + 300,
            )
            self._save()
            out_dir = self.store.parent / f"studio-{domain}-artifacts"
            out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            e = self.environment()
            runner = {
                "interior": run_interior_workstation,
                "batch_sku": run_batch_sku_workstation,
                "blender": run_blender_workstation,
                "cad": run_cad_workstation,
                "eda": run_eda_workstation,
                "manim": run_manim_workstation,
                "godot": run_godot_workstation,
                "gpu_lab": run_gpu_workstation,
                "pharma": run_pharma_workstation,
            }[domain]
            result = runner(e, out_dir, mode=mode, run_forks=run_forks)
            self.data.update(
                control="human",
                agent_state="finished",
                summary=result["summary"],
                lease_until=0,
                generation=self.data["generation"] + 1,
            )
            self._touch()
            self._save()
            return result

    def run_fork_explore(self, domain: str):
        if domain not in ("blender", "cad", "eda", "manim", "godot", "gpu_lab"):
            raise HTTPException(400, "Unsupported workstation domain")
        with self.lock:
            self.ensure_running()
            out_dir = self.store.parent / f"studio-{domain}-artifacts"
            out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            e = self.environment()
            fn = {
                "blender": fork_explore_blender,
                "cad": fork_explore_cad,
                "eda": fork_explore_eda,
                "manim": fork_explore_manim,
                "godot": fork_explore_godot,
                "gpu_lab": fork_explore_gpu,
            }[domain]
            res = fn(e, out_dir)
            self.data["summary"] = f"Completed {res['fork_count']} parallel {domain.upper()} forks in {res['wall_time_seconds']}s"
            self._touch()
            self._save()
            return res


class ActionReq(BaseModel):
    action: str = Field(max_length=32)


class DomainReq(BaseModel):
    domain: str = Field(pattern="^(interior|batch_sku|blender|cad|eda|manim|godot|gpu_lab)$")
    mode: str = Field(default="reference", pattern="^(reference|agent)$")
    run_forks: bool = False


class ForkReq(BaseModel):
    domain: str = Field(pattern="^(blender|cad|eda|manim|godot|gpu_lab)$")


def create_studio_app(broker: WorkstationBroker):
    fence = asyncio.Lock()

    @asynccontextmanager
    async def lifespan(app):
        async def idle():
            while True:
                await asyncio.sleep(1)
                try:
                    async with fence:
                        await run_in_threadpool(broker.maybe_sleep)
                except Exception:
                    pass
        task = asyncio.create_task(idle())
        yield
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    app = FastAPI(lifespan=lifespan)

    def view(token):
        if not secrets.compare_digest(token, broker.data["view_token"]):
            raise HTTPException(403, "Invalid workstation capability")

    @app.get("/w/{token}/", response_class=HTMLResponse)
    def page(token: str):
        view(token)
        return HTMLResponse(
            Path(__file__).with_name("studio.html").read_text(),
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )

    @app.get("/w/{token}/state")
    async def state(token: str):
        view(token)
        async with fence:
            result = await run_in_threadpool(broker.status)
            if result["lifecycle"] == "running" and result["ready"]:
                await run_in_threadpool(broker.previews)
            return result

    @app.post("/w/{token}/action")
    async def control(token: str, body: ActionReq):
        view(token)
        async with fence:
            return await run_in_threadpool(broker.control, body.action)

    @app.post("/w/{token}/activity")
    def activity(token: str):
        view(token)
        with broker.lock:
            broker._touch()
        return {"ok": True}

    @app.post("/w/{token}/run_domain")
    async def run_domain(token: str, body: DomainReq):
        view(token)
        async with fence:
            return await run_in_threadpool(broker.run_domain_task, body.domain, body.mode, body.run_forks)

    @app.post("/w/{token}/fork_explore")
    async def fork_explore(token: str, body: ForkReq):
        view(token)
        async with fence:
            return await run_in_threadpool(broker.run_fork_explore, body.domain)

    @app.get("/w/{token}/assets/{path:path}")
    def assets(token: str, path: str):
        view(token)
        url = broker.preview_url("static", subpath(path))
        with httpx.Client(timeout=15) as http:
            r = http.get(url)
            return Response(
                r.content,
                status_code=r.status_code,
                headers={"Content-Type": r.headers.get("content-type", "application/octet-stream"), "Cache-Control": "no-store"},
            )

    @app.get("/w/{token}/viewer/")
    def viewer_root(token: str):
        view(token)
        url = broker.preview_url("viewer", "")
        with httpx.Client(timeout=15) as http:
            r = http.get(url)
            return Response(
                r.content,
                status_code=r.status_code,
                headers={"Content-Type": r.headers.get("content-type", "text/html; charset=utf-8"), "Cache-Control": "no-store"},
            )

    @app.get("/w/{token}/viewer/{path:path}")
    def viewer_subpath(token: str, path: str):
        view(token)
        url = broker.preview_url("viewer", subpath(path))
        with httpx.Client(timeout=15) as http:
            r = http.get(url)
            return Response(
                r.content,
                status_code=r.status_code,
                headers={"Content-Type": r.headers.get("content-type", "application/octet-stream"), "Cache-Control": "no-store"},
            )

    @app.websocket("/w/{token}/vnc")
    async def vnc(websocket: WebSocket, token: str):
        try:
            view(token)
        except HTTPException:
            return await websocket.close(code=1008)
        url = await run_in_threadpool(broker.preview_url, "tcp", "tcp")
        tasks = []
        try:
            async with websockets.connect(
                url.replace("http://", "ws://", 1).replace("https://", "wss://", 1),
                subprotocols=["binary"],
                max_size=2 ** 20,
            ) as upstream:
                await websocket.accept(subprotocol="binary" if "binary" in websocket.scope.get("subprotocols", []) else None)
                parser_rfb = ClientFrames()

                async def down():
                    async for chunk in websocket.iter_bytes():
                        for is_input, frame in parser_rfb.feed(chunk):
                            async with fence:
                                if is_input and broker.data["control"] != "human":
                                    broker.data["blocked_inputs"] += 1
                                    continue
                                if is_input:
                                    with broker.lock:
                                        broker._touch()
                                await upstream.send(frame)

                async def up():
                    async for chunk in upstream:
                        if isinstance(chunk, bytes):
                            await websocket.send_bytes(chunk)

                tasks = [asyncio.create_task(down()), asyncio.create_task(up())]
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for t in done:
                    t.result()
        except (WebSocketDisconnect, websockets.ConnectionClosed):
            pass
        except Exception:
            if websocket.client_state.name != "DISCONNECTED":
                await websocket.close(code=1011)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    return app


def main():
    p = parser("Meld Cloud Workstation Split-View Studio Gateway (Blender 3D / CAD / Chip EDA)")
    p.add_argument("--state", type=Path, required=True, help="Workspace binding JSON")
    p.add_argument("--store", type=Path, required=True, help="Private host-side gateway state JSON")
    p.add_argument("--user", default="demo-user")
    p.add_argument("--domain", choices=["blender", "cad", "eda", "manim", "godot", "gpu_lab"], default="blender")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=18420)
    p.add_argument("--controller-url", default="http://127.0.0.1:18420")
    p.add_argument("--idle-seconds", type=float, default=900)
    args = p.parse_args()
    args.store.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = args.store.with_suffix(args.store.suffix + ".lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    binding = load_binding(args.state, args.user, args.url)
    with Client(args.url, args.api_key, timeout=1800) as client:
        broker = WorkstationBroker(client, binding, args.store, domain=args.domain, idle_seconds=args.idle_seconds)
        print(f"Workstation Studio: {args.controller_url}/w/{broker.data['view_token']}/", flush=True)
        uvicorn.run(create_studio_app(broker), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
