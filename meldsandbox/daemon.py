"""Toolbox daemon for the local namespace development backend.

It listens on a Unix socket bind-mounted by the runner, so toolbox operations remain
available when the sandbox network namespace has no external interfaces.
"""
import asyncio
import os
import shutil
import signal
import stat
import tempfile
import time
import uuid
from pathlib import Path
from typing import Optional

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

SOCK = os.environ.get("MELD_SANDBOX_DAEMON_SOCK", "/.meld-sandbox/run/daemon.sock")
CMD_DIR = Path("/tmp/.meld-sandbox/commands")
MEMORY_GB = float(os.environ.get("MELD_SANDBOX_MEMORY_GB", "0") or 0)

app = FastAPI(title="Meld Sandbox Toolbox")
STARTED = time.time()


def user_env(extra: Optional[dict] = None) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MELD_SANDBOX_DAEMON") and k != "PYTHONPATH"}
    env.update(extra or {})
    return env


def _wrap(argv):
    """Own session/process group (so timeouts kill the whole tree) + per-process
    address-space ceiling. The runner additionally enforces a sandbox-wide RSS limit
    (when cgroups are not writable). When MELD_ENABLE_GPU=1, CUDA UVA maps the
    device address space into virtual memory, so only physical RSS is enforced."""
    if MEMORY_GB > 0 and os.environ.get("MELD_ENABLE_GPU") != "1":
        lim = int(MEMORY_GB * 1024 ** 3 * 2)
        return ["prlimit", f"--as={lim}", "--", *argv]
    return list(argv)


def _kill_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


@app.get("/health")
def health():
    return {"status": "ok", "uptime": time.time() - STARTED, "pid": os.getpid()}


# ---------------------------------------------------------------- process: sync execute
class ExecReq(BaseModel):
    command: str
    cwd: Optional[str] = None
    env: Optional[dict] = None
    timeout: Optional[float] = None  # seconds


async def _run(argv, cwd, env, timeout):
    t0 = time.time()
    try:
        proc = await asyncio.create_subprocess_exec(
            *_wrap(argv), cwd=cwd or "/root", env=user_env(env), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True)
    except (FileNotFoundError, NotADirectoryError) as e:
        raise HTTPException(400, f"cannot start: {e}")
    timed_out = False
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        timed_out = True
        _kill_group(proc)
        out, err = await proc.communicate()
    code = proc.returncode
    if timed_out:
        code = -1
    so, se = out.decode(errors="replace"), err.decode(errors="replace")
    return {"exit_code": code, "result": so + se, "stdout": so, "stderr": se,
            "timed_out": timed_out, "duration": round(time.time() - t0, 4)}


@app.post("/process/execute")
async def execute(req: ExecReq):
    return await _run(["/bin/bash", "-c", req.command], req.cwd, req.env, req.timeout)


class CodeRunReq(BaseModel):
    code: str
    language: str = "python"
    argv: list[str] = []
    env: Optional[dict] = None
    timeout: Optional[float] = None
    cwd: Optional[str] = None


LANG = {"python": ("python3", ".py"), "javascript": ("node", ".js"), "bash": ("bash", ".sh")}


@app.post("/process/code_run")
async def code_run(req: CodeRunReq):
    if req.language not in LANG:
        raise HTTPException(400, f"unsupported language {req.language}")
    interp, ext = LANG[req.language]
    fd, path = tempfile.mkstemp(suffix=ext, prefix="code_", dir="/tmp")
    with os.fdopen(fd, "w") as f:
        f.write(req.code)
    try:
        return await _run([interp, path, *req.argv], req.cwd, req.env, req.timeout)
    finally:
        os.unlink(path)


# ---------------------------------------------------------------- process: async commands
class Command:
    def __init__(self, cid, command, proc, log_path):
        self.id, self.command, self.proc, self.log_path = cid, command, proc, log_path
        self.started_at = time.time()
        self.exit_code = None
        self.finished_at = None

    def info(self):
        return {"id": self.id, "command": self.command, "pid": self.proc.pid,
                "status": "running" if self.exit_code is None else "exited",
                "exit_code": self.exit_code, "started_at": self.started_at,
                "finished_at": self.finished_at}


COMMANDS: dict[str, Command] = {}


class StartCmdReq(BaseModel):
    command: str
    cwd: Optional[str] = None
    env: Optional[dict] = None


@app.post("/process/commands")
async def start_command(req: StartCmdReq):
    CMD_DIR.mkdir(parents=True, exist_ok=True)
    cid = uuid.uuid4().hex[:12]
    log_path = CMD_DIR / f"{cid}.log"
    logf = open(log_path, "wb")
    proc = await asyncio.create_subprocess_exec(
        *_wrap(["/bin/bash", "-c", req.command]), cwd=req.cwd or "/root", env=user_env(req.env),
        stdin=asyncio.subprocess.DEVNULL, stdout=logf, stderr=asyncio.subprocess.STDOUT,
        start_new_session=True)
    logf.close()
    cmd = Command(cid, req.command, proc, log_path)
    COMMANDS[cid] = cmd

    async def waiter():
        cmd.exit_code = await proc.wait()
        cmd.finished_at = time.time()
    asyncio.get_running_loop().create_task(waiter())
    return cmd.info()


def _get_cmd(cid) -> Command:
    if cid not in COMMANDS:
        raise HTTPException(404, "command not found")
    return COMMANDS[cid]


@app.get("/process/commands")
def list_commands():
    return [c.info() for c in COMMANDS.values()]


@app.get("/process/commands/{cid}")
def get_command(cid: str):
    return _get_cmd(cid).info()


@app.get("/process/commands/{cid}/logs")
async def command_logs(cid: str, offset: int = 0, follow: bool = False):
    cmd = _get_cmd(cid)
    if not follow:
        with open(cmd.log_path, "rb") as f:
            f.seek(offset)
            return Response(f.read(), media_type="text/plain")

    async def gen():
        with open(cmd.log_path, "rb") as f:
            f.seek(offset)
            while True:
                chunk = f.read(65536)
                if chunk:
                    yield chunk
                    continue
                if cmd.exit_code is not None:
                    rest = f.read()
                    if rest:
                        yield rest
                    return
                await asyncio.sleep(0.1)
    return StreamingResponse(gen(), media_type="text/plain")


@app.delete("/process/commands/{cid}")
def kill_command(cid: str):
    cmd = _get_cmd(cid)
    if cmd.exit_code is None:
        _kill_group(cmd.proc)
    return cmd.info()


# ---------------------------------------------------------------- files
def _p(path: str) -> Path:
    if not path:
        raise HTTPException(400, "path required")
    p = Path(path if path.startswith("/") else "/root/" + path)
    if p.parts[:2] == ("/", ".meld-sandbox"):
        raise HTTPException(403, "reserved path")
    return p


def _info(p: Path):
    st = p.lstat()
    return {"name": p.name, "path": str(p), "size": st.st_size, "is_dir": stat.S_ISDIR(st.st_mode),
            "mode": oct(stat.S_IMODE(st.st_mode)), "mod_time": st.st_mtime,
            "is_symlink": stat.S_ISLNK(st.st_mode)}


@app.get("/files")
def list_files(path: str = "/root"):
    p = _p(path)
    if not p.is_dir():
        raise HTTPException(404, "not a directory")
    return sorted((_info(c) for c in p.iterdir()), key=lambda x: x["name"])


@app.get("/files/info")
def file_info(path: str):
    p = _p(path)
    if not p.exists() and not p.is_symlink():
        raise HTTPException(404, "not found")
    return _info(p)


@app.get("/files/download")
def download(path: str):
    p = _p(path)
    if not p.is_file():
        raise HTTPException(404, "not a file")
    return FileResponse(p, filename=p.name)


@app.put("/files/upload")
async def upload(path: str, request: Request, mode: Optional[str] = None):
    p = _p(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.upload-{uuid.uuid4().hex[:6]}")
    try:
        with open(tmp, "wb") as f:
            async for chunk in request.stream():
                f.write(chunk)
        if mode:
            os.chmod(tmp, int(mode, 8))
        os.replace(tmp, p)  # atomic: readers never see half-written files
    except OSError as e:
        tmp.unlink(missing_ok=True)
        raise HTTPException(507 if e.errno == 28 else 500, f"upload failed: {e}")
    return _info(p)


@app.post("/files/folder")
def mkdir(path: str, mode: str = "755"):
    p = _p(path)
    p.mkdir(parents=True, exist_ok=True)
    os.chmod(p, int(mode, 8))
    return _info(p)


@app.delete("/files")
def delete(path: str, recursive: bool = False):
    p = _p(path)
    if p.is_dir() and not p.is_symlink():
        if not recursive:
            raise HTTPException(400, "is a directory; pass recursive=true")
        shutil.rmtree(p)
    elif p.exists() or p.is_symlink():
        p.unlink()
    else:
        raise HTTPException(404, "not found")
    return {"deleted": str(p)}


@app.post("/files/move")
def move(source: str, destination: str):
    s, d = _p(source), _p(destination)
    d.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(s, d)
    return _info(d)


# ---------------------------------------------------------------- pty and tcp websocket bridges
@app.websocket("/process/pty")
async def pty_upgrade(websocket: WebSocket):
    await websocket.accept()
    shell = "/bin/bash" if os.path.exists("/bin/bash") else "/bin/sh"
    argv = ["script", "-qfec", f"{shell} -l", "/dev/null"] if shutil.which("script") else [shell, "-i"]
    proc = await asyncio.create_subprocess_exec(
        *_wrap(argv), cwd="/root", env=user_env(),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT, start_new_session=True)
    tasks = []
    try:
        async def to_client():
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    break
                await websocket.send_bytes(chunk)

        async def from_client():
            while True:
                msg = await websocket.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                data = msg.get("bytes")
                if data is None and msg.get("text") is not None:
                    data = msg["text"].encode()
                if data:
                    proc.stdin.write(data)
                    await proc.stdin.drain()

        tasks = [asyncio.create_task(to_client()), asyncio.create_task(from_client())]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in done:
            t.result()
    except (WebSocketDisconnect, BrokenPipeError, ConnectionResetError):
        pass
    finally:
        _kill_group(proc)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@app.websocket("/process/tcp/{port}")
async def tcp_upgrade(websocket: WebSocket, port: int):
    if not (1 <= port <= 65535):
        return await websocket.close(code=1008)
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
    except OSError:
        return await websocket.close(code=1011)
    protocol = "binary" if "binary" in websocket.scope.get("subprotocols", []) else None
    await websocket.accept(subprotocol=protocol)
    tasks = []
    try:
        async def to_client():
            while True:
                chunk = await reader.read(65536)
                if not chunk:
                    break
                await websocket.send_bytes(chunk)

        async def from_client():
            async for payload in websocket.iter_bytes():
                writer.write(payload)
                await writer.drain()

        tasks = [asyncio.create_task(to_client()), asyncio.create_task(from_client())]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in done:
            t.result()
    except (WebSocketDisconnect, BrokenPipeError, ConnectionResetError):
        pass
    finally:
        writer.close()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


# ---------------------------------------------------------------- preview proxy
_HOP = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade",
        "proxy-authorization", "proxy-authenticate", "host", "content-length"}


@app.api_route("/proxy/{port}/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"])
async def proxy(port: int, path: str, request: Request):
    url = f"http://127.0.0.1:{port}/{path}"
    headers = {k: v for k, v in request.headers.items() if k.lower() not in _HOP}
    async with httpx.AsyncClient(timeout=60) as c:
        try:
            r = await c.request(request.method, url, params=request.query_params,
                                content=await request.body(), headers=headers)
        except httpx.ConnectError:
            raise HTTPException(502, f"nothing listening on port {port}")
    return Response(r.content, status_code=r.status_code,
                    headers={k: v for k, v in r.headers.items() if k.lower() not in _HOP | {"content-encoding"}})


def main():
    Path(SOCK).parent.mkdir(parents=True, exist_ok=True)
    if os.path.exists(SOCK):
        os.unlink(SOCK)
    uvicorn.run(app, uds=SOCK, log_level="warning")


if __name__ == "__main__":
    main()
