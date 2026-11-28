"""Runner: the compute-node agent.

Owns real sandbox state on this machine and exposes idempotent operations to the control
plane. All state is derived from disk + /proc, so the runner can restart while sandboxes
keep running and rediscover them.

Sandbox storage model
  lower layers : [snapshot layers...] + mask layer + host rootfs (read-only)
  upper layer  : per-sandbox tmpfs sized to the disk quota (survives stop, lost on archive->restored)
  archive      : tar of upper (with overlay xattrs/whiteouts) in the object store; tmpfs released
"""
import argparse
import asyncio
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

import httpx
import uvicorn
import websockets
from fastapi import Depends, FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from . import config
from .linux import MNT_DETACH, is_mountpoint, mount, mounts_under, umount
from .proxy import forward, subpath

CAPABILITIES = {
    "backend": "linux-namespaces",
    "isolation": "container",
    "pause": True,
    "hot_snapshot": False,
    "jailer": False,
    "pools": False,
    "images": False,
    "volumes": "directory",
    "domain_egress": False,
    "events": True,
    "object_storage": "local",
    "semantics": {
        "isolation": "pid/mount/uts/ipc[/net] namespaces, capability drop, no_new_privs",
        "stop_start": "filesystem preserved, memory cleared",
        "pause_resume": "process freeze (SIGSTOP); memory stays resident, not snapshotted",
        "fork": "filesystem copy; processes are not cloned",
        "snapshot": "cold (filesystem layer); no hot/memory snapshot",
        "archive": "upper layer tarred to object store, local disk released",
        "network": "full or block_all (empty net namespace)",
        "volumes": "host directories bind-mounted live; size is not enforced",
        "limits": "cpu=core affinity, disk=tmpfs size, memory=RSS watchdog + RLIMIT_AS",
    },
}
VOLUMES_DIR = config.DATA_DIR / "volumes"


class VolumeMount(BaseModel):
    id: str
    path: str
    read_only: bool = False
    size: float = 0


class SandboxSpec(BaseModel):
    layers: list[str] = []          # snapshot names, top first
    cpu: int = 1
    memory: float = 1               # GiB
    disk: float = 2                 # GiB
    env: dict = {}
    image: Optional[str] = None
    network_block_all: bool = False
    network_allow_cidrs: list[str] = []
    network_allow_ports: list[int] = []
    network_allow_domains: list[str] = []
    volumes: list[VolumeMount] = []
    copy_from: Optional[str] = None  # fork: copy the filesystem of another sandbox


class Events:
    """Bounded state-change ring served by GET /events (see docs/runner-api.md)."""

    def __init__(self, size=10000):
        self.epoch = os.urandom(8).hex()
        self.items: list[dict] = []
        self.seq = 0
        self.size = size
        self.lock = threading.Lock()

    def emit(self, sandbox_id, type_, **fields):
        with self.lock:
            self.seq += 1
            self.items.append({"seq": self.seq, "at": time.time(), "sandbox_id": sandbox_id, "type": type_, **fields})
            del self.items[:-self.size]

    def since(self, seq):
        with self.lock:
            oldest = self.items[0]["seq"] if self.items else self.seq + 1
            return {"epoch": self.epoch, "seq": self.seq, "truncated": seq + 1 < oldest and seq < self.seq,
                    "events": [e for e in self.items if e["seq"] > seq]}


def log(msg):
    print(f"[runner {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def _sh(*argv, check=True):
    r = subprocess.run(argv, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(map(str, argv))} failed: {r.stderr.strip()}")
    return r


def _starttime(pid: int) -> Optional[str]:
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[19]
    except (FileNotFoundError, ProcessLookupError, IndexError):
        return None


def _pidns(pid) -> Optional[str]:
    try:
        return os.readlink(f"/proc/{pid}/ns/pid")
    except OSError:
        return None


class Runtime:
    def __init__(self):
        self.locks: dict[str, threading.Lock] = {}
        self.glock = threading.Lock()
        self.shims: dict[str, subprocess.Popen] = {}
        self.events = Events()   # state changes, oom kills, unexpected exits (pulled by control plane)
        self.dead_reported: set = set()
        self.host_cpus = sorted(os.sched_getaffinity(0))
        for d in (config.SB_DIR, config.IMAGES_DIR, config.OBJECTS_DIR / "archives",
                  config.OBJECTS_DIR / "snapshots", VOLUMES_DIR):
            d.mkdir(parents=True, exist_ok=True)
        if not is_mountpoint(config.IMAGES_DIR):
            mount("tmpfs", config.IMAGES_DIR, "tmpfs", 0, "size=50%,mode=700")
        self._build_mask_layer()

    # ------------------------------------------------------------------ helpers
    def lock(self, sid) -> threading.Lock:
        with self.glock:
            return self.locks.setdefault(sid, threading.Lock())

    def d(self, sid) -> Path:
        if not sid.replace("-", "").replace("_", "").isalnum():
            raise HTTPException(400, "bad sandbox id")
        return config.SB_DIR / sid

    def meta(self, sid) -> dict:
        p = self.d(sid) / "meta.json"
        if not p.exists():
            raise HTTPException(404, f"sandbox {sid} not found on runner")
        return json.loads(p.read_text())

    def save(self, sid, meta):
        p = self.d(sid) / "meta.json"
        previous = None
        try:
            previous = json.loads(p.read_text()).get("state")
        except (OSError, json.JSONDecodeError):
            pass
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(meta, indent=1))
        os.replace(tmp, p)
        if meta.get("state") != previous:
            self.dead_reported.discard(sid)
            self.events.emit(sid, "state", state=meta.get("state"))

    def _build_mask_layer(self):
        """A lower layer of opaque directories that hides host content (secrets, platform
        state) while keeping writes to those paths persistent in the sandbox upper layer."""
        layer = config.IMAGES_DIR / "_mask"
        marker = config.IMAGES_DIR / "_mask.ready"
        if marker.exists():
            return
        layer.mkdir(exist_ok=True)
        system_roots = {"bin", "bin.usr-is-merged", "dev", "etc", "lib", "lib64",
                        "lib.usr-is-merged", "proc", "sbin", "sbin.usr-is-merged", "sys", "usr"}
        # The host root is only a development base image. Hide every non-system top-level
        # path by default instead of trying to enumerate workspace/storage mount names.
        dynamic_masks = [f"/{p.name}" for p in Path("/").iterdir()
                         if p.name not in system_roots]
        for p in list(dict.fromkeys(config.MASK_PATHS + dynamic_masks)):
            t = layer / p.lstrip("/")
            t.parent.mkdir(parents=True, exist_ok=True)
            if os.path.isfile(p) or os.path.islink(p):
                os.mknod(t, 0o000 | stat.S_IFCHR, os.makedev(0, 0))  # overlay whiteout
            else:
                t.mkdir(exist_ok=True)
                os.setxattr(t, "trusted.overlay.opaque", b"y")
        marker.touch()

    def ensure_image(self, name):
        dst = config.IMAGES_DIR / name
        if (dst / ".ready").exists():
            return dst / "layer"
        obj = config.OBJECTS_DIR / "snapshots" / f"{name}.tar.gz"
        if not obj.exists():
            raise HTTPException(404, f"snapshot {name} not in object store")
        tmp = config.IMAGES_DIR / f".{name}.pull"
        shutil.rmtree(tmp, ignore_errors=True)
        (tmp / "layer").mkdir(parents=True)
        _sh("tar", "-xzf", obj, "-C", tmp / "layer", "--xattrs", "--xattrs-include=trusted.*",
            "--numeric-owner")
        (tmp / ".ready").touch()
        os.rename(tmp, dst)
        return dst / "layer"

    def init_pid(self, sid) -> Optional[int]:
        meta = self.meta(sid)
        pid, st = meta.get("init_pid"), meta.get("init_starttime")
        if pid and st and _starttime(pid) == st:
            return pid
        return None

    def ns_pids(self, init_pid) -> list[int]:
        ns = _pidns(init_pid)
        out = []
        for e in os.listdir("/proc"):
            if e.isdigit() and _pidns(e) == ns:
                out.append(int(e))
        return out

    def _mount_disk(self, sid, size_gb):
        disk = self.d(sid) / "disk"
        disk.mkdir(exist_ok=True)
        if not is_mountpoint(disk):
            mount("tmpfs", disk, "tmpfs", 0, f"size={int(size_gb * 1024)}m,mode=755")
        (disk / "upper").mkdir(exist_ok=True)
        (disk / "work").mkdir(exist_ok=True)

    def _alloc_cpus(self, n) -> list[int]:
        load = {c: 0 for c in self.host_cpus}
        for m in self._all_meta():
            if m.get("init_pid"):
                for c in m.get("cpus") or []:
                    if c in load:
                        load[c] += 1
        return sorted(sorted(load, key=lambda c: (load[c], c))[:max(1, n)])

    def _all_meta(self):
        for p in config.SB_DIR.glob("*/meta.json"):
            try:
                yield json.loads(p.read_text())
            except (OSError, json.JSONDecodeError):
                pass

    # ------------------------------------------------------------------ operations (idempotent)
    def create(self, sid, spec: SandboxSpec):
        if spec.network_allow_cidrs or spec.network_allow_ports or spec.network_allow_domains:
            raise HTTPException(400, "egress allowlists require the Firecracker backend")
        if spec.image:
            raise HTTPException(400, "images require the Firecracker backend")
        volumes = []
        for v in spec.volumes:
            source = self.volume_dir(v.id) / "data"
            if not source.is_dir():
                raise HTTPException(409, f"volume {v.id} does not exist on this runner")
            volumes.append({"id": v.id, "path": v.path, "read_only": v.read_only, "source": str(source)})
        with self.lock(sid):
            d = self.d(sid)
            if (d / "meta.json").exists():
                return self.status(sid)
            tmpd = config.SB_DIR / f".{sid}.creating"
            if tmpd.exists():
                self._cleanup_dir(tmpd)
            tmpd.mkdir()
            (tmpd / "sock").mkdir()
            (tmpd / "rootfs").mkdir()
            lowers = [str(self.ensure_image(l)) for l in spec.layers]
            lowers += [str(config.IMAGES_DIR / "_mask"), config.BASE_ROOTFS]
            meta = {"id": sid, "hostname": f"sandbox-{sid[:8]}", "lowerdirs": lowers,
                    "layers": spec.layers, "cpu": spec.cpu, "memory": spec.memory,
                    "disk": spec.disk, "env": spec.env, "network_block_all": spec.network_block_all,
                    "volumes": volumes, "state": "stopped", "created_at": time.time()}
            (tmpd / "meta.json").write_text(json.dumps(meta, indent=1))
            os.rename(tmpd, d)
            self.events.emit(sid, "state", state="stopped")
            try:
                self._mount_disk(sid, spec.disk)
                if spec.copy_from:
                    src = self.d(spec.copy_from) / "disk" / "upper"
                    if not src.exists():
                        raise HTTPException(409, "fork source has no local disk (archived?)")
                    # cp -a preserves whiteouts (char 0:0) and, as root, trusted.* xattrs
                    _sh("cp", "-a", "--preserve=all", f"{src}/.", str(d / "disk" / "upper"))
            except BaseException:
                self._cleanup_dir(d)
                raise
            log(f"created {sid} layers={spec.layers} fork_of={spec.copy_from}")
            return self.status(sid)

    def start(self, sid):
        with self.lock(sid):
            meta = self.meta(sid)
            if self.init_pid(sid):
                if meta["state"] == "paused":
                    self._signal_all(sid, signal.SIGCONT)
                    meta["state"] = "running"
                    self.save(sid, meta)
                return self.status(sid)
            if meta["state"] == "archived":
                self._restore(sid, meta)
            d = self.d(sid)
            self._mount_disk(sid, meta["disk"])
            for f in ("init.pid", "exit.json", "sock/daemon.sock"):
                (d / f).unlink(missing_ok=True)
            meta["cpus"] = self._alloc_cpus(meta["cpu"])
            meta.pop("init_pid", None)
            self.save(sid, meta)
            logf = open(d / "init.log", "ab")
            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONPATH": str(config.CODE_ROOT),
                   "MELD_SANDBOX_DATA": str(config.DATA_DIR)}
            shim = subprocess.Popen([sys.executable, "-m", "meldsandbox.sandbox_init", str(d)],
                                    stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                    start_new_session=True, env=env, cwd=str(config.CODE_ROOT))
            logf.close()
            self.shims[sid] = shim
            deadline = time.time() + 30
            pid = None
            while time.time() < deadline:
                if pid is None and (d / "init.pid").exists():
                    pid = int((d / "init.pid").read_text())
                    meta["init_pid"], meta["init_starttime"] = pid, _starttime(pid)
                    meta["shim_pid"] = shim.pid
                    meta["state"] = "running"
                    meta["started_at"] = time.time()
                    self.save(sid, meta)
                if (d / "exit.json").exists() or shim.poll() is not None:
                    tail = (d / "init.log").read_text()[-2000:]
                    meta["state"] = "stopped"
                    meta.pop("init_pid", None)
                    self.save(sid, meta)
                    raise HTTPException(500, f"sandbox failed to start:\n{tail}")
                if pid and self._daemon_ok(sid):
                    log(f"started {sid} pid={pid} cpus={meta['cpus']}")
                    return self.status(sid)
                time.sleep(0.05)
            self._kill(sid, meta)
            raise HTTPException(504, "sandbox daemon did not become ready")

    def _daemon_ok(self, sid) -> bool:
        sock = self.d(sid) / "sock" / "daemon.sock"
        if not sock.exists():
            return False
        try:
            with httpx.Client(transport=httpx.HTTPTransport(uds=str(sock)), timeout=2) as c:
                return c.get("http://sandbox/health").status_code == 200
        except httpx.HTTPError:
            return False

    def _signal_all(self, sid, sig):
        pid = self.init_pid(sid)
        if not pid:
            return
        pids = self.ns_pids(pid)
        order = sorted(pids, key=lambda p: p == pid, reverse=(sig == signal.SIGCONT))
        for p in order:  # SIGSTOP: children first, init last; SIGCONT: init first
            try:
                os.kill(p, sig)
            except ProcessLookupError:
                pass

    def _kill(self, sid, meta, grace=5.0):
        pid = self.init_pid(sid)
        if pid:
            self._signal_all(sid, signal.SIGCONT)
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            deadline = time.time() + grace
            while time.time() < deadline and _starttime(pid) == meta.get("init_starttime"):
                time.sleep(0.05)
            if _starttime(pid) == meta.get("init_starttime"):
                os.kill(pid, signal.SIGKILL)  # kernel kills the entire pid namespace
                while _starttime(pid) == meta.get("init_starttime"):
                    time.sleep(0.02)
        shim = self.shims.pop(sid, None)
        if shim:
            try:
                shim.wait(timeout=5)
            except subprocess.TimeoutExpired:
                shim.kill()
        meta.pop("init_pid", None)
        meta.pop("cpus", None)
        meta["state"] = "stopped" if meta["state"] != "archived" else "archived"
        self.save(sid, meta)
        (self.d(sid) / "sock" / "daemon.sock").unlink(missing_ok=True)

    def stop(self, sid):
        with self.lock(sid):
            meta = self.meta(sid)
            self._kill(sid, meta)
            log(f"stopped {sid}")
            return self.status(sid)

    def pause(self, sid):
        with self.lock(sid):
            meta = self.meta(sid)
            if not self.init_pid(sid):
                raise HTTPException(409, "sandbox is not running")
            self._signal_all(sid, signal.SIGSTOP)
            meta["state"] = "paused"
            self.save(sid, meta)
            return self.status(sid)

    def resume(self, sid):
        return self.start(sid)

    def archive(self, sid):
        with self.lock(sid):
            meta = self.meta(sid)
            if meta["state"] == "archived":
                return self.status(sid)
            self._kill(sid, meta)
            d = self.d(sid)
            obj = config.OBJECTS_DIR / "archives" / f"{sid}.tar.gz"
            tmp = obj.with_suffix(".partial")
            _sh("tar", "-czf", tmp, "-C", d / "disk" / "upper", "--xattrs",
                "--xattrs-include=trusted.*", "--numeric-owner", ".")
            os.replace(tmp, obj)
            meta["state"] = "archived"
            meta["archive_bytes"] = obj.stat().st_size
            self.save(sid, meta)  # commit point: from here on the object is the source of truth
            umount(d / "disk", MNT_DETACH)
            log(f"archived {sid} -> {obj} ({meta['archive_bytes']} bytes)")
            return self.status(sid)

    def _restore(self, sid, meta):
        obj = config.OBJECTS_DIR / "archives" / f"{sid}.tar.gz"
        d = self.d(sid)
        if is_mountpoint(d / "disk"):
            umount(d / "disk", MNT_DETACH)  # partial previous restore
        self._mount_disk(sid, meta["disk"])
        _sh("tar", "-xzf", obj, "-C", d / "disk" / "upper", "--xattrs",
            "--xattrs-include=trusted.*", "--numeric-owner")
        meta["state"] = "stopped"
        self.save(sid, meta)
        obj.unlink()
        log(f"restored {sid} from archive")

    def snapshot(self, sid, name):
        with self.lock(sid):
            meta = self.meta(sid)
            if meta["state"] == "archived":
                raise HTTPException(409, "start the sandbox before snapshotting")
            obj = config.OBJECTS_DIR / "snapshots" / f"{name}.tar.gz"
            if obj.exists():
                return {"name": name, "size": obj.stat().st_size, "layers": [name] + meta["layers"]}
            tmp = obj.with_suffix(".partial")
            # Freeze processes while copying so the filesystem layer is point-in-time consistent.
            # This is still a cold snapshot: memory/process state is not part of the result.
            was_running = self.init_pid(sid) is not None
            if was_running:
                self._signal_all(sid, signal.SIGSTOP)
            try:
                _sh("tar", "-czf", tmp, "-C", self.d(sid) / "disk" / "upper", "--xattrs",
                    "--xattrs-include=trusted.*", "--numeric-owner", "--exclude=./tmp/.meld-sandbox", ".")
                os.replace(tmp, obj)
            finally:
                if was_running:
                    self._signal_all(sid, signal.SIGCONT)
            log(f"snapshot {sid} -> {name}")
            return {"name": name, "size": obj.stat().st_size, "layers": [name] + meta["layers"]}

    def delete_snapshot(self, name):
        (config.OBJECTS_DIR / "snapshots" / f"{name}.tar.gz").unlink(missing_ok=True)
        shutil.rmtree(config.IMAGES_DIR / name, ignore_errors=True)

    def delete(self, sid):
        with self.lock(sid):
            d = self.d(sid)
            if d.exists():
                try:
                    self._kill(sid, self.meta(sid))
                except HTTPException:
                    pass
                self._cleanup_dir(d)
            (config.OBJECTS_DIR / "archives" / f"{sid}.tar.gz").unlink(missing_ok=True)
            self.events.emit(sid, "state", state="absent")
            log(f"deleted {sid}")
            return {"id": sid, "state": "absent"}

    # ------------------------------------------------------------------ volumes
    def volume_dir(self, vid) -> Path:
        if not vid.replace("_", "").isalnum():
            raise HTTPException(400, "bad volume id")
        return VOLUMES_DIR / vid

    def volume_put(self, vid, size):
        d = self.volume_dir(vid)
        (d / "data").mkdir(parents=True, exist_ok=True)
        meta = d / "meta.json"
        if not meta.exists():
            meta.write_text(json.dumps({"id": vid, "size": size, "created_at": time.time()}))
        return self.volume_get(vid)

    def volume_users(self, vid):
        return [m for m in self._all_meta() if any(v["id"] == vid for v in m.get("volumes") or [])]

    def volume_get(self, vid):
        d = self.volume_dir(vid)
        if not (d / "meta.json").exists():
            raise HTTPException(404, "volume not found")
        meta = json.loads((d / "meta.json").read_text())
        used = sum(f.stat().st_size for f in (d / "data").rglob("*") if f.is_file() and not f.is_symlink())
        writer = next((m["id"] for m in self.volume_users(vid) if self.init_pid(m["id"])
                       and any(v["id"] == vid and not v["read_only"] for v in m["volumes"])), None)
        return {"id": vid, "size": meta["size"], "used": used, "attached_rw": writer}

    def volume_delete(self, vid):
        if self.volume_users(vid):
            raise HTTPException(409, "volume is attached to a sandbox")
        shutil.rmtree(self.volume_dir(vid), ignore_errors=True)
        return {"id": vid, "state": "absent"}

    def _cleanup_dir(self, d: Path):
        for mp in sorted(mounts_under(d), key=len, reverse=True):
            try:
                umount(mp, MNT_DETACH)
            except OSError:
                pass
        shutil.rmtree(d, ignore_errors=True)

    # ------------------------------------------------------------------ observation
    def status(self, sid):
        meta = self.meta(sid)
        pid = self.init_pid(sid)
        state = meta["state"]
        if state in ("running", "paused") and not pid:
            state = "stopped"  # died underneath us
        disk = self.d(sid) / "disk"
        used = None
        if state != "archived" and is_mountpoint(disk):
            st = os.statvfs(disk)
            used = (st.f_blocks - st.f_bfree) * st.f_frsize
        exit_info = None
        if (self.d(sid) / "exit.json").exists():
            exit_info = json.loads((self.d(sid) / "exit.json").read_text())
        return {"id": sid, "state": state, "init_pid": pid, "cpus": meta.get("cpus") if pid else None,
                "cpu": meta["cpu"], "memory": meta["memory"], "disk": meta["disk"],
                "disk_used": used, "rss": self._rss(pid) if pid else 0,
                "layers": meta["layers"], "network_block_all": meta["network_block_all"],
                "last_exit": exit_info, "archive_bytes": meta.get("archive_bytes"),
                "backend": "linux-namespaces", "image": None, "pool": None}

    def _rss(self, pid) -> int:
        total = 0
        for p in self.ns_pids(pid):
            try:
                with open(f"/proc/{p}/statm") as f:
                    total += int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
            except (OSError, IndexError):
                pass
        return total

    def list(self):
        out = []
        for p in sorted(config.SB_DIR.iterdir()):
            if p.name.startswith(".") or not (p / "meta.json").exists():
                continue
            try:
                out.append(self.status(p.name))
            except Exception as e:  # noqa
                out.append({"id": p.name, "state": "error", "error": str(e)})
        return out

    def info(self):
        sbs = self.list()
        running = [s for s in sbs if s["state"] in ("running", "paused")]
        mem_total = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") / 1024 ** 3
        return {"id": config.RUNNER_ID, "capabilities": CAPABILITIES,
                "capacity": {"cpu": len(self.host_cpus), "memory": round(mem_total, 1)},
                "allocated": {"cpu": sum(s["cpu"] for s in running),
                              "memory": sum(s["memory"] for s in running),
                              "disk": sum(s["disk"] for s in sbs if s["state"] != "archived")},
                "sandboxes": len(sbs), "running": len(running), "images": [], "pools": {},
                "volumes": sorted(p.name for p in VOLUMES_DIR.iterdir() if (p / "meta.json").exists())}

    # ------------------------------------------------------------------ watchdog
    def watchdog_loop(self):
        """Sandbox-wide memory limit (cgroups are read-only here) + shim reaping."""
        while True:
            try:
                for sid, shim in list(self.shims.items()):
                    if shim.poll() is not None:
                        self.shims.pop(sid, None)
                for m in list(self._all_meta()):
                    sid = m["id"]
                    if m.get("state") not in ("running", "paused"):
                        continue
                    try:
                        pid = self.init_pid(sid)
                    except HTTPException:  # deleted between directory scan and inspection
                        continue
                    if not pid:
                        if "init_pid" in m and sid not in self.dead_reported:
                            self.dead_reported.add(sid)  # status() now reports it as stopped
                            self.events.emit(sid, "state", state="stopped")
                        continue
                    if m.get("state") != "running":
                        continue
                    limit = m["memory"] * 1024 ** 3
                    procs = []
                    for p in self.ns_pids(pid):
                        try:
                            with open(f"/proc/{p}/statm") as f:
                                procs.append((int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE"), p))
                        except (OSError, IndexError):
                            pass
                    if sum(r for r, _ in procs) > limit:
                        # kill the largest process that is not init
                        victims = sorted([x for x in procs if x[1] != pid], reverse=True)
                        if victims:
                            rss, victim = victims[0]
                            try:
                                os.kill(victim, signal.SIGKILL)
                            except ProcessLookupError:
                                continue
                            detail = f"killed pid {victim} rss={rss >> 20}MiB limit={m['memory']}GiB"
                            self.events.emit(sid, "oom_kill", detail=detail)
                            log(detail + f" in {sid}")
            except Exception as e:  # noqa
                log(f"watchdog error: {e!r}")
            time.sleep(0.5)


# ====================================================================== HTTP API
rt: Runtime = None  # type: ignore
app = FastAPI(title="Meld Sandbox Runner")


def auth(authorization: str = Header("")):
    if authorization != f"Bearer {config.RUNNER_TOKEN}":
        raise HTTPException(401, "bad runner token")


@app.get("/info", dependencies=[Depends(auth)])
def info():
    return rt.info()


@app.get("/sandboxes", dependencies=[Depends(auth)])
def list_sandboxes():
    return rt.list()


@app.get("/events", dependencies=[Depends(auth)])
def events(since: int = 0):
    return rt.events.since(since)


@app.get("/sandboxes/{sid}/logs", dependencies=[Depends(auth)])
async def logs(sid: str, offset: int = 0, follow: bool = False):
    path = rt.d(sid) / "init.log"
    if not (rt.d(sid) / "meta.json").exists():
        raise HTTPException(404, f"sandbox {sid} not found on runner")

    async def gen():
        position = offset
        while True:
            if path.exists():
                with open(path, "rb") as f:
                    f.seek(position)
                    chunk = f.read(65536)
                    position += len(chunk)
                if chunk:
                    yield chunk
                    continue
            if not follow or not await asyncio.to_thread(rt.init_pid, sid):
                return
            await asyncio.sleep(0.2)
    return StreamingResponse(gen(), media_type="text/plain")


class VolumeReq(BaseModel):
    size: float


@app.put("/volumes/{vid}", dependencies=[Depends(auth)])
def put_volume(vid: str, req: VolumeReq):
    return rt.volume_put(vid, req.size)


@app.get("/volumes/{vid}", dependencies=[Depends(auth)])
def get_volume(vid: str):
    return rt.volume_get(vid)


@app.delete("/volumes/{vid}", dependencies=[Depends(auth)])
def delete_volume(vid: str, purge: bool = False):
    return rt.volume_delete(vid)


@app.put("/sandboxes/{sid}", dependencies=[Depends(auth)])
def create(sid: str, spec: SandboxSpec):
    return rt.create(sid, spec)


@app.get("/sandboxes/{sid}", dependencies=[Depends(auth)])
def get(sid: str):
    return rt.status(sid)


@app.post("/sandboxes/{sid}/actions/{action}", dependencies=[Depends(auth)])
def action(sid: str, action: str):
    fn = {"start": rt.start, "stop": rt.stop, "pause": rt.pause, "resume": rt.resume,
          "archive": rt.archive}.get(action)
    if not fn:
        raise HTTPException(404, "unknown action")
    return fn(sid)


class SnapReq(BaseModel):
    name: str


@app.post("/sandboxes/{sid}/snapshot", dependencies=[Depends(auth)])
def snapshot(sid: str, req: SnapReq):
    return rt.snapshot(sid, req.name)


@app.delete("/snapshots/{name}", dependencies=[Depends(auth)])
def delete_snapshot(name: str):
    rt.delete_snapshot(name)
    return {"deleted": name}


@app.delete("/sandboxes/{sid}", dependencies=[Depends(auth)])
def delete(sid: str):
    return rt.delete(sid)


@app.api_route("/sandboxes/{sid}/toolbox/{path:path}",
               methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"], dependencies=[Depends(auth)])
async def toolbox(sid: str, path: str, request: Request):
    sock = rt.d(sid) / "sock" / "daemon.sock"
    if not sock.exists():
        raise HTTPException(409, "sandbox is not running")
    client = httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=str(sock)))
    return await forward(request, client, f"http://sandbox/{subpath(path)}", on_close=client.aclose)


async def _ws_bridge(websocket: WebSocket, sid: str, path: str, subprotocols=None):
    if websocket.headers.get("authorization") != f"Bearer {config.RUNNER_TOKEN}":
        return await websocket.close(code=1008)
    sock = rt.d(sid) / "sock" / "daemon.sock"
    if not sock.exists():
        return await websocket.close(code=1008)
    tasks = []
    try:
        async with websockets.unix_connect(str(sock), f"ws://sandbox{path}",
                                           subprotocols=subprotocols, max_size=2 ** 20) as upstream:
            protocol = "binary" if subprotocols and "binary" in websocket.scope.get("subprotocols", []) else None
            await websocket.accept(subprotocol=protocol)

            async def down():
                while True:
                    msg = await websocket.receive()
                    if msg["type"] == "websocket.disconnect":
                        break
                    await upstream.send(msg.get("bytes") if msg.get("bytes") is not None else msg.get("text", ""))

            async def up():
                async for msg in upstream:
                    if isinstance(msg, bytes):
                        await websocket.send_bytes(msg)
                    else:
                        await websocket.send_text(msg)

            tasks = [asyncio.create_task(down()), asyncio.create_task(up())]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                t.result()
    except (WebSocketDisconnect, websockets.ConnectionClosed, OSError):
        pass
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@app.websocket("/sandboxes/{sid}/pty")
async def pty(websocket: WebSocket, sid: str):
    await _ws_bridge(websocket, sid, "/process/pty")


@app.websocket("/sandboxes/{sid}/tcp/{port}")
async def tcp(websocket: WebSocket, sid: str, port: int):
    await _ws_bridge(websocket, sid, f"/process/tcp/{port}", subprotocols=["binary"])


def heartbeat_loop(api_url, advertise_url):
    while True:
        try:
            httpx.post(f"{api_url}/internal/runners/heartbeat", timeout=5,
                       headers={"Authorization": f"Bearer {config.RUNNER_TOKEN}"},
                       json={"id": config.RUNNER_ID, "url": advertise_url, **rt.info()})
        except Exception as e:  # noqa
            log(f"heartbeat failed: {e!r}")
        time.sleep(2)


def main():
    global rt
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=3003)
    ap.add_argument("--api-url", default=os.environ.get("MELD_SANDBOX_API_URL"))
    args = ap.parse_args()
    if os.geteuid() != 0:
        sys.exit("runner must run as root (namespaces, mounts)")
    rt = Runtime()
    threading.Thread(target=rt.watchdog_loop, daemon=True).start()
    if args.api_url:
        threading.Thread(target=heartbeat_loop, args=(args.api_url, f"http://{args.host}:{args.port}"),
                         daemon=True).start()
    log(f"runner {config.RUNNER_ID} on {args.host}:{args.port}, data={config.DATA_DIR}")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
