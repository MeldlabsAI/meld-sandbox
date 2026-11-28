"""Persistent desktop entrypoint outside the VM: ownership, sleep/wake and preview renewal.

Run one worker, with a private store. The view capability controls this one
workspace; the separate agent capability can only request gated desktop actions.
"""
import argparse
import asyncio
import base64
from contextlib import asynccontextmanager
import fcntl
import json
import os
from pathlib import Path
import secrets
import shlex
import threading
import time

import httpx
import uvicorn
import websockets
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field

from examples.common import DesktopControlChanged, agent, checked, desktop_pixel, parser, save
from examples.personal_agent.rfb import ClientFrames
from examples.personal_agent.run import HOME, browser, close_browser, load_binding, resume_workspace
from meldsandbox.proxy import subpath
from meldsandbox.sdk import Client


class Broker:
    def __init__(self, client, binding, store, *, idle_seconds=900, preview_seconds=1800, clock=time.time):
        self.client, self.binding, self.store = client, binding, Path(store)
        self.idle_seconds, self.preview_seconds = idle_seconds, preview_seconds
        self.now = clock
        self.lock = threading.RLock()
        if self.store.exists():
            self.data = json.loads(self.store.read_text())
            if self.data["environment_id"] != binding["environment_id"] or self.data["api_url"] != binding["url"]:
                raise ValueError("Gateway store belongs to a different workspace")
        else:
            self.data = {"environment_id": binding["environment_id"], "api_url": binding["url"],
                         "view_token": secrets.token_urlsafe(32), "agent_token": secrets.token_urlsafe(32),
                         "generation": 0, "summary": "", "agent_state": "idle", "accepted_inputs": 0,
                         "blocked_inputs": 0, "last_activity": self.now(), "previews": {}}
        # A restarted broker never grants an old in-flight action a valid lease.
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
            if not force and current and current["expires_at"] - self.now() > min(120, self.preview_seconds / 3):
                return current
            e = self.environment()
            if e.state != "running":
                raise HTTPException(409, "Computer is sleeping")
            static = e.create_preview(6080, expires_in=self.preview_seconds)
            tcp = e.create_preview(5900, expires_in=self.preview_seconds)
            current = {"static": static, "tcp": tcp, "expires_at": min(static["expires_at"], tcp["expires_at"])}
            self.data["previews"] = current
            self._save()
            # Old links expire naturally so an existing stream need not be cut
            # during proactive refresh. These tokens never go to the browser.
            return current

    def preview_url(self, kind, path):
        preview = self.previews()[kind]
        return f"{self.binding['url'].rstrip('/')}/preview/{preview['token']}/{path}"

    def ensure_running(self):
        with self.lock:
            started = time.monotonic()
            e = resume_workspace(self.client, self.binding)
            if self.data.get("ready") and e.exec(
                "python3 -c \"import urllib.request,json; assert json.load(urllib.request.urlopen('http://127.0.0.1:8080/api/health',timeout=1))['version']==2\""
                " && pgrep -f '[b]rowser.py.*--hold' && pgrep -x Xvfb && pgrep -x x11vnc", timeout=5
            )["exit_code"] == 0:
                self._touch()
                self.previews()
                self.data["last_wake_seconds"] = round(time.monotonic() - started, 3)
                self._save()
                return
            for name in ("portal.py", "browser.py", "desktop.sh"):
                e.upload(Path(__file__).with_name(name), f"{HOME}/{name}")
            if e.exec("python3 -c \"import urllib.request,json; assert json.load(urllib.request.urlopen('http://127.0.0.1:8080/api/health',timeout=1))['version']==2\"", timeout=5)["exit_code"]:
                e.exec("pkill -f '^python3 /root/personal/portal.py$' || true", timeout=5)
                e.start_command(f"python3 {HOME}/portal.py")
                checked(e, "python3 - <<'PY'\nimport time,urllib.request\nfor i in range(100):\n try:\n  urllib.request.urlopen('http://127.0.0.1:8080/api/state',timeout=1);break\n except Exception:time.sleep(.1)\nelse:raise RuntimeError('portal not ready')\nPY", timeout=20)
            alive = e.exec("pgrep -f '[b]rowser.py.*--hold'", timeout=5)["exit_code"] == 0
            if not alive:
                output = self.store.parent / "wake-artifacts"
                output.mkdir(mode=0o700, exist_ok=True)
                browser(e, "open", output)
            self.data["lifecycle"] = "running"
            if not self.data.get("ready"):
                # Invalidate earlier direct desktop capabilities when adopting
                # a workspace, so all subsequent input passes the control gate.
                for preview in e.previews():
                    if preview["port"] in (5900, 6080):
                        e.revoke_preview(preview["id"])
            self.data["ready"] = True
            self._touch()
            self.previews(force=True)
            self.data["last_wake_seconds"] = round(time.monotonic() - started, 3)
            self._save()

    def _release_keys(self):
        if self.data.get("ready") and self.environment().state == "running":
            checked(self.environment(), "DISPLAY=:99 xdotool keyup Shift_L Shift_R Control_L Control_R Alt_L Alt_R Super_L Super_R; DISPLAY=:99 xdotool mouseup 1 mouseup 2 mouseup 3", timeout=10)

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
            if action in ("wake", "agent"):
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
                    if e.exec("pgrep -f '[b]rowser.py.*--hold'")["exit_code"] == 0:
                        close_browser(e)
                    checked(e, "sync", timeout=10)
                    e.stop()
                elif e.state == "paused":
                    e.resume()
                    return self.control("sleep")
                for preview in e.previews():
                    if preview["port"] in (5900, 6080):
                        e.revoke_preview(preview["id"])
                self.data.update(lifecycle="stopped", ready=False, previews={})
                self._save()
            return self.status()

    def maybe_sleep(self):
        with self.lock:
            if (self.data["lifecycle"] == "running" and self.now() - self.data["last_activity"] > self.idle_seconds
                    and self.data.get("lease_until", 0) < self.now()):
                self.control("sleep")
                return True
            return False

    def turn(self, worker="default"):
        with self.lock:
            if self.data["control"] != "agent" or self.environment().state != "running":
                raise HTTPException(409, "Agent input is paused; waiting for control")
            if self.data.get("agent_worker") not in (None, worker) and self.data.get("lease_until", 0) > self.now():
                raise HTTPException(409, "Another agent currently owns the desktop")
            if self.data.get("agent_worker") is not None and self.data.get("lease_until", 0) <= self.now():
                self.data["generation"] += 1
            self._touch()
            self.data.update(agent_state="thinking", lease_until=self.now() + 240, agent_worker=worker)
            self._save()
            return {"generation": self.data["generation"]}

    def agent_action(self, generation, action, worker="default"):
        with self.lock:
            if not self._owns(generation, worker):
                self.data["blocked_inputs"] += 1
                raise HTTPException(409, "Control changed; discard this action and observe a fresh screenshot")
            kind = action.get("action")
            e = self.environment()
            if kind == "check":
                return {}
            if kind == "screenshot":
                checked(e, f"DISPLAY=:99 scrot -o {HOME}/.agent-screen.png", timeout=10)
                return {"png": base64.b64encode(e.read(f"{HOME}/.agent-screen.png")).decode()}
            if kind == "click":
                x, y = desktop_pixel(action["x"], action["y"])
                command = f"mousemove {x} {y} click 1"
            elif kind == "type" and isinstance(action.get("text"), str) and len(action["text"]) <= 2048:
                command = "type --clearmodifiers --delay 1 -- " + shlex.quote(action["text"])
            elif kind == "key" and isinstance(action.get("key"), str) and len(action["key"]) <= 128:
                command = "key --clearmodifiers " + shlex.quote(action["key"])
            else:
                raise HTTPException(400, "Unsupported desktop action")
            result = checked(e, "DISPLAY=:99 xdotool " + command, timeout=10)
            self._touch()
            self.data.update(agent_state="running", lease_until=self.now() + 240,
                             accepted_inputs=self.data["accepted_inputs"] + 1)
            return result

    def _owns(self, generation, worker):
        return (generation == self.data["generation"] and self.data["control"] == "agent"
                and self.data.get("agent_worker") == worker and self.data.get("lease_until", 0) > self.now())

    def finish(self, summary, generation, failed=False, worker="default"):
        with self.lock:
            if not self._owns(generation, worker):
                raise HTTPException(409, "Control changed; stale completion discarded")
            self.data.update(agent_state="error" if failed else "finished", summary=summary[:4000], lease_until=0)
            if self.data["control"] == "agent":
                return self.control("takeover")
            self._save()
            return self.status()


class Action(BaseModel):
    action: str = Field(max_length=32)


class AgentAction(BaseModel):
    generation: int
    action: dict


class AgentFinish(BaseModel):
    generation: int
    summary: str = Field(default="", max_length=4000)
    failed: bool = False


def create_app(broker):
    fence = asyncio.Lock()

    @asynccontextmanager
    async def lifespan(app):
        async def idle():
            while True:
                await asyncio.sleep(1)
                try:
                    async with fence:
                        await run_in_threadpool(broker.maybe_sleep)
                except Exception as exc:
                    print(f"Desktop idle check failed: {type(exc).__name__}", flush=True)
        task = asyncio.create_task(idle())
        yield
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    app = FastAPI(lifespan=lifespan)

    def view(token):
        if not secrets.compare_digest(token, broker.data["view_token"]):
            raise HTTPException(403, "Invalid workspace capability")

    def auth(request):
        if not secrets.compare_digest(request.headers.get("authorization", ""), "Bearer " + broker.data["agent_token"]):
            raise HTTPException(403, "Invalid agent capability")

    @app.get("/w/{token}/", response_class=HTMLResponse)
    def page(token: str):
        view(token)
        return HTMLResponse(Path(__file__).with_name("workbench.html").read_text(), headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    @app.get("/w/{token}/state")
    async def state(token: str):
        view(token)
        async with fence:
            result = await run_in_threadpool(broker.status)
            if result["lifecycle"] == "running" and result["ready"]:
                await run_in_threadpool(broker.previews)
            return result

    @app.post("/w/{token}/action")
    async def control(token: str, body: Action):
        view(token)
        async with fence:
            return await run_in_threadpool(broker.control, body.action)

    @app.post("/w/{token}/activity")
    def activity(token: str):
        view(token)
        with broker.lock:
            broker._touch()
        return {"ok": True}

    @app.get("/w/{token}/assets/{path:path}")
    def assets(token: str, path: str):
        view(token)
        url = broker.preview_url("static", subpath(path))
        with httpx.Client(timeout=15) as http:
            response = http.get(url)
            return Response(response.content, status_code=response.status_code,
                            headers={"Content-Type": response.headers.get("content-type", "application/octet-stream"), "Cache-Control": "no-store"})

    @app.get("/agent/turn")
    async def turn(request: Request):
        auth(request)
        async with fence:
            return await run_in_threadpool(broker.turn, request.headers.get("x-agent-worker", "default"))

    @app.post("/agent/action")
    async def agent_action(request: Request, body: AgentAction):
        auth(request)
        async with fence:
            return await run_in_threadpool(broker.agent_action, body.generation, body.action, request.headers.get("x-agent-worker", "default"))

    @app.post("/agent/finish")
    async def finish(request: Request, body: AgentFinish):
        auth(request)
        async with fence:
            return await run_in_threadpool(broker.finish, body.summary, body.generation, body.failed, request.headers.get("x-agent-worker", "default"))

    @app.websocket("/w/{token}/vnc")
    async def vnc(websocket: WebSocket, token: str):
        try:
            view(token)
        except HTTPException:
            return await websocket.close(code=1008)
        url = await run_in_threadpool(broker.preview_url, "tcp", "tcp")
        tasks = []
        try:
            async with websockets.connect(url.replace("http://", "ws://", 1).replace("https://", "wss://", 1), subprotocols=["binary"], max_size=2 ** 20) as upstream:
                await websocket.accept(subprotocol="binary" if "binary" in websocket.scope.get("subprotocols", []) else None)
                parser = ClientFrames()

                async def down():
                    async for chunk in websocket.iter_bytes():
                        for is_input, frame in parser.feed(chunk):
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
                for task in done:
                    task.result()
        except (WebSocketDisconnect, websockets.ConnectionClosed):
            pass
        except Exception:
            if websocket.client_state.name != "DISCONNECTED":
                await websocket.close(code=1011)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    return app


class RemoteDesktop:
    def __init__(self, url, agent_token):
        self.generation = None
        self.http = httpx.Client(base_url=url.rstrip("/"), headers={"Authorization": "Bearer " + agent_token,
                                                                  "X-Agent-Worker": secrets.token_hex(16)}, timeout=30)

    def before_turn(self):
        disconnected = time.monotonic()
        while True:
            try:
                response = self.http.get("/agent/turn")
                disconnected = time.monotonic()
                if response.status_code == 409:
                    time.sleep(0.5)
                    continue
                response.raise_for_status()
                self.generation = response.json()["generation"]
                return self.generation
            except httpx.TransportError:
                if time.monotonic() - disconnected > 60:
                    raise
                time.sleep(0.5)

    def execute(self, action, generation):
        try:
            response = self.http.post("/agent/action", json={"generation": generation, "action": action})
        except httpx.TransportError as exc:
            raise DesktopControlChanged("Connection interrupted; discard the action and observe again") from exc
        if response.status_code == 409:
            raise DesktopControlChanged("Control changed; old action discarded")
        response.raise_for_status()
        return response.json()

    def screenshot(self, generation):
        return base64.b64decode(self.execute({"action": "screenshot"}, generation)["png"])

    def finish(self, summary, failed=False):
        if self.generation is None:
            return False
        response = self.http.post("/agent/finish", json={"generation": self.generation, "summary": summary[:4000], "failed": failed})
        if response.status_code == 409:
            return False
        response.raise_for_status()
        return True


def main():
    p = parser("Persistent Personal Agent workbench and coordinated CUA worker")
    p.add_argument("action", choices=["serve", "cua"])
    p.add_argument("--state", type=Path, default=Path("example-results/workbench-binding.json"))
    p.add_argument("--store", type=Path, required=True, help="Private host-side gateway state; never copy into a guest")
    p.add_argument("--user", default="demo-user")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=18410)
    p.add_argument("--controller-url", default="http://127.0.0.1:18410")
    p.add_argument("--idle-seconds", type=float, default=900)
    p.add_argument("--task", default="Append a short note through the visible browser UI.")
    p.add_argument("--expected-note")
    args = p.parse_args()
    if args.idle_seconds < 1:
        p.error("idle-seconds must be positive")
    if args.action == "serve":
        args.store.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = args.store.with_suffix(args.store.suffix + ".lock").open("a")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        binding = load_binding(args.state, args.user, args.url)
        with Client(args.url, args.api_key, timeout=1800) as client:
            broker = Broker(client, binding, args.store, idle_seconds=args.idle_seconds)
            print(f"Workbench: {args.controller_url}/w/{broker.data['view_token']}/", flush=True)
            uvicorn.run(create_app(broker), host=args.host, port=args.port, log_level="warning")
    else:
        args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
        private = json.loads(args.store.read_text())
        driver = RemoteDesktop(args.controller_url, private["agent_token"])
        binding = load_binding(args.state, args.user, args.url)
        with Client(args.url, args.api_key) as client:
            e = client.get(binding["environment_id"])
            def verified():
                return any(n["text"] == args.expected_note for n in json.loads(e.read(f"{HOME}/notes.json"))["notes"])
            try:
                summary = agent(e, args.task, args.output / "trajectory.jsonl", cwd=HOME, max_steps=30,
                                desktop=True, desktop_driver=driver, stop_when_verified=verified if args.expected_note else None)
                accepted = driver.finish(summary)
                save(args.output / "result.json", {"finished": True, "completion_accepted": accepted, "summary": summary})
            except BaseException as exc:
                driver.finish(str(exc), failed=True)
                raise
            finally:
                driver.http.close()


if __name__ == "__main__":
    main()
