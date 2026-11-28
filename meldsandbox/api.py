"""Meld Sandbox control plane: metadata, scheduling, lifecycle and reconciliation."""
import argparse
import asyncio
import base64
import concurrent.futures
import hashlib
import json
import posixpath
import re
import threading
import time
import uuid
from contextlib import asynccontextmanager
from typing import Optional

import httpx
import uvicorn
import websockets
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel, Field, field_validator, model_validator

from . import config, crypto, dockerfile, telemetry
from .db import Database, env_dict
from .identity import Identity, Principal
from .proxy import forward, subpath

db: Database = None  # type: ignore
ident: Identity = None  # type: ignore
stop_event = threading.Event()
reconcile_wake = threading.Event()
reconcile_metrics = {"runs": 0, "errors": 0, "last_duration": 0.0, "last_success": 0.0, "actions": 0,
                     "full_resyncs": 0, "orphans_deleted": 0}
http = httpx.Client(limits=httpx.Limits(max_connections=500, max_keepalive_connections=200))
aclient: Optional[httpx.AsyncClient] = None
# Separate pools so slow work (VM provisioning, pool refills) cannot starve reconciliation.
workers = concurrent.futures.ThreadPoolExecutor(max_workers=config.RECONCILE_WORKERS, thread_name_prefix="reconcile")
provisioners = concurrent.futures.ThreadPoolExecutor(max_workers=64, thread_name_prefix="provision")
background = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="background")
inflight: set = set()            # environment ids with a provisioning or reconcile action in progress
inflight_lock = threading.Lock()
activity: dict = {}              # environment id -> last toolbox/preview access, flushed in batches
route_cache: dict = {}           # (org, env id) -> (expiry, runner id, runner url, observed state)
_started = False

NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
RESOURCE_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")
POOL_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
LABEL_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,62}$")
SECRET_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,127}$")
DNS_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
ENV_ID = re.compile(r"^env_[0-9a-f]{16}$")
RESERVED_MOUNTS = {"/", "/proc", "/sys", "/dev", "/run", "/run/secrets", "/tmp", "/etc", "/usr", "/bin", "/sbin",
                   "/lib", "/lib64", "/boot", "/root"}
ACTION_TARGETS = {"start": "running", "stop": "stopped", "pause": "paused", "resume": "running",
                  "restore-hot": "running", "archive": "archived"}
UNSET = object()


@asynccontextmanager
async def lifespan(_app):
    global aclient
    startup()
    aclient = httpx.AsyncClient(limits=httpx.Limits(max_connections=2000, max_keepalive_connections=500),
                                timeout=None)
    try:
        yield
    finally:
        await aclient.aclose()


app = FastAPI(title="Meld Sandbox API", version="0.0.1", lifespan=lifespan)


def startup():
    """Initialize shared state once per process (idempotent for repeated test clients)."""
    global db, ident, _started
    if _started:
        return
    _started = True
    db = Database()
    ident = Identity(db)
    telemetry.setup()
    threading.Thread(target=reconcile_loop, daemon=True, name="reconcile").start()
    threading.Thread(target=flush_loop, daemon=True, name="flush").start()


def now(): return time.time()


# ====================================================================== auth
async def principal(request: Request, authorization: str = Header("")) -> Principal:
    p = ident.cached(authorization) or await run_in_threadpool(ident.authenticate, authorization)
    request.state.principal = p
    return p


def need(*scopes):
    async def dependency(p: Principal = Depends(principal)) -> Principal:
        for scope in scopes:
            p.require(scope)
        return p
    return dependency


def runner_auth(authorization: str = Header("")):
    if authorization != f"Bearer {config.RUNNER_TOKEN}":
        raise HTTPException(401, "invalid runner token")


# ====================================================================== runners
def live_runners():
    out = []
    for r in db.all("SELECT * FROM runners WHERE last_seen>?", (now() - config.RUNNER_TIMEOUT,)):
        info = json.loads(r["info"])
        out.append({"id": r["id"], "url": r["url"], "info": info, "caps": info.get("capabilities") or {}})
    return out


def runner_row(rid):
    r = db.one("SELECT * FROM runners WHERE id=?", (rid,))
    if not r or r["last_seen"] < now() - config.RUNNER_TIMEOUT:
        raise HTTPException(503, "runner is unavailable")
    return r


def rrequest(rid, method, path, raw=False, **kw):
    r = runner_row(rid)
    headers = telemetry.inject({"Authorization": f"Bearer {config.RUNNER_TOKEN}"})
    try:
        response = http.request(method, r["url"] + path, timeout=kw.pop("timeout", 60), headers=headers, **kw)
    except httpx.HTTPError as e:
        raise HTTPException(503, f"runner request failed: {e}")
    if response.status_code >= 400:
        try: detail = response.json().get("detail", response.text)
        except Exception: detail = response.text
        raise HTTPException(response.status_code, detail)
    return response if raw else response.json()


def runner_pool_name(org, name):
    return f"p{hashlib.sha256(org.encode()).hexdigest()[:8]}-{name}"


def choose_runner(cpu, memory, needs=(), image=None, only=None, pending=None):
    """Least-loaded live runner with capacity and the required capabilities.

    `pending` maps runner id -> (cpu, memory) already placed by the current request, so a batch
    spreads across runners before their next heartbeat reports the new allocation.
    """
    candidates = []
    pending = pending if pending is not None else {}
    for r in live_runners():
        if only and r["id"] not in only:
            continue
        caps, info = r["caps"], r["info"]
        if any(not runner_supports(caps, n) for n in needs):
            continue
        cached = False
        if image:
            cached = image["id"] in (info.get("images") or [])
            if not cached and not (image_portable(image) and caps.get("object_storage") == "s3"):
                continue
        cap, used = info.get("capacity", {}), info.get("allocated", {})
        extra_cpu, extra_memory = pending.get(r["id"], (0, 0))
        used_cpu, used_memory = used.get("cpu", 0) + extra_cpu, used.get("memory", 0) + extra_memory
        fits = cap.get("cpu", 0) - used_cpu >= cpu and cap.get("memory", 0) - used_memory >= memory
        if fits or (cpu == 0 and memory == 0):
            candidates.append((not cached, used_cpu / max(cap.get("cpu", 1), 1), r["id"], r))
    if not candidates:
        detail = "no runner has enough capacity"
        if needs or image:
            detail += f" with the required capabilities ({', '.join(needs) or 'image cache'})"
        raise HTTPException(503, detail)
    return min(candidates, key=lambda x: x[:3])[3]


def runner_supports(caps, need_):
    if need_ == "firecracker":
        return caps.get("backend") == "firecracker"
    if need_ == "volumes":
        return bool(caps.get("volumes"))
    return bool(caps.get(need_))


def image_portable(image):
    return bool(json.loads(image["metadata"] or "{}").get("portable"))


# ====================================================================== environment state
def row_env(eid, p: Principal, include_failed=False):
    sql = "SELECT * FROM environments WHERE id=? AND org_id=? AND "
    sql += "(deleted_at IS NULL OR observed_state='failed')" if include_failed else "deleted_at IS NULL"
    r = db.one(sql, (eid, p.org))
    if not r:
        raise HTTPException(404, "environment not found")
    return r


def set_observed(eid, status, error=UNSET, row=None):
    """Record runner-observed state and inject secrets on entering running."""
    row = row or db.one("SELECT * FROM environments WHERE id=?", (eid,))
    if row is None:
        return
    state = status.get("state", "unknown")
    archive_bytes = status.get("archive_bytes", row["archive_bytes"])
    new_error = row["error"] if error is UNSET else error
    if state == row["observed_state"] and new_error == row["error"] and archive_bytes == row["archive_bytes"]:
        return
    t = now()
    with db.tx() as c:
        c.execute("UPDATE environments SET observed_state=?,error=?,archive_bytes=?,updated_at=? WHERE id=?",
                  (state, new_error, archive_bytes, t, eid))
    route_cache.pop((row["org_id"], eid), None)
    if state == "running" and row["observed_state"] != "running" and json.loads(row["secrets"] or "[]"):
        inject_secrets(eid)


def mark_deleted(eid, state="deleted", error=UNSET):
    row = db.one("SELECT * FROM environments WHERE id=?", (eid,))
    if not row:
        return
    t = now()
    with db.tx() as c:
        c.execute("""UPDATE environments SET desired_state='deleted',observed_state=?,deleted_at=?,updated_at=?,
                     error=? WHERE id=?""", (state, t, t, row["error"] if error is UNSET else error, eid))
        c.execute("DELETE FROM environment_labels WHERE environment_id=?", (eid,))
        c.execute("UPDATE previews SET revoked_at=? WHERE environment_id=? AND revoked_at IS NULL", (t, eid))
    route_cache.pop((row["org_id"], eid), None)


def inject_secrets(eid):
    """Write declared secrets as files on the guest tmpfs; never via env or runner spec."""
    row = db.one("SELECT * FROM environments WHERE id=?", (eid,))
    errors = []
    for ref in json.loads(row["secrets"] or "[]"):
        s = db.one("SELECT ciphertext FROM secrets WHERE org_id=? AND name=?", (row["org_id"], ref["name"]))
        if not s:
            errors.append(f"secret {ref['name']} not found")
            continue
        try:
            value = crypto.decrypt(s["ciphertext"], f"{row['org_id']}/{ref['name']}")
            rrequest(row["runner_id"], "PUT", f"/sandboxes/{eid}/toolbox/files/upload",
                     params={"path": ref["path"], "mode": "400"}, content=value.encode(), timeout=30)
        except (HTTPException, ValueError) as e:
            errors.append(f"secret {ref['name']}: {getattr(e, 'detail', e)}")
    if errors:
        db.execute("UPDATE environments SET error=?,updated_at=? WHERE id=?", ("; ".join(errors), now(), eid))


def runner_spec(row):
    return {"layers": json.loads(row["layers"]), "cpu": row["cpu"], "memory": row["memory"], "disk": row["disk"],
            "env": json.loads(row["env"]), "image": row["image_id"],
            "network_block_all": bool(row["network_block_all"]),
            "network_allow_cidrs": json.loads(row["network_allow_cidrs"]),
            "network_allow_ports": json.loads(row["network_allow_ports"]),
            "network_allow_domains": json.loads(row["network_allow_domains"] or "[]"),
            "volumes": [{"id": v["volume_id"], "path": v["path"], "read_only": v["read_only"], "size": v["size"]}
                        for v in json.loads(row["volumes"] or "[]")],
            "copy_from": row["fork_from"]}


def public_env(row, runners=None):
    d = env_dict(row)
    for k in ("org_id", "env", "deleted_at", "image_ref"):
        d.pop(k, None)
    d["image"] = row["image_ref"]
    d["secrets"] = [s["name"] for s in d["secrets"]]
    d["volumes"] = [{k: v[k] for k in ("volume", "volume_id", "path", "read_only")} for v in d["volumes"]]
    if runners is None:
        r = db.one("SELECT info FROM runners WHERE id=?", (row["runner_id"],))
        caps = json.loads(r["info"]).get("capabilities", {}) if r else {}
    else:
        caps = runners.get(row["runner_id"], {})
    d["capabilities"] = {"pause": True, "hot_snapshot": bool(caps.get("hot_snapshot")), "fork_processes": False,
                         "cold_snapshot": True, "archive": True}
    return d


def runner_caps():
    return {r["id"]: json.loads(r["info"]).get("capabilities", {}) for r in db.all("SELECT id,info FROM runners")}


def lock_org(c, org):
    """Serialize quota decisions per organization (SQLite already holds an immediate write lock)."""
    if db.postgres:
        c.execute("SELECT pg_advisory_xact_lock(?)", (int(hashlib.sha256(org.encode()).hexdigest()[:15], 16),))


def check_quota(c, org, cpu, memory, disk, sandboxes=1):
    r = c.execute("""SELECT count(*) n,coalesce(sum(cpu),0) cpu,coalesce(sum(memory),0) memory,
                  coalesce(sum(disk),0) disk FROM environments WHERE org_id=? AND deleted_at IS NULL""", (org,)).fetchone()
    used = {"sandboxes": r["n"], "cpu": r["cpu"], "memory": r["memory"], "disk": r["disk"]}
    for pool in c.execute("SELECT count,spec FROM pools WHERE org_id=?", (org,)).fetchall():
        spec = json.loads(pool["spec"])
        for k in ("cpu", "memory", "disk"):
            used[k] += pool["count"] * spec[k]
        used["sandboxes"] += pool["count"]
    q = config.org_quota(org)
    requested = {"sandboxes": used["sandboxes"] + sandboxes, "cpu": used["cpu"] + cpu,
                 "memory": used["memory"] + memory, "disk": used["disk"] + disk}
    exceeded = {k: [requested[k], q[k]] for k in q if requested[k] > q[k]}
    if exceeded:
        raise HTTPException(429, {"message": "organization quota exceeded", "exceeded": exceeded})


def set_labels(c, org, eid, labels):
    c.execute("DELETE FROM environment_labels WHERE environment_id=?", (eid,))
    for k, v in labels.items():
        c.execute("INSERT INTO environment_labels(environment_id,org_id,key,value) VALUES(?,?,?,?)", (eid, org, k, v))
    c.execute("UPDATE environments SET labels=? WHERE id=?", (json.dumps(labels, sort_keys=True), eid))


def validate_labels(labels):
    if len(labels) > 64:
        raise ValueError("at most 64 labels")
    for k, v in labels.items():
        if not LABEL_KEY.match(k):
            raise ValueError(f"invalid label key {k!r}")
        if not isinstance(v, str) or len(v) > 256:
            raise ValueError(f"label {k!r} value must be a string of at most 256 characters")
    return labels


def validate_domain(pattern):
    name = pattern.lower().rstrip(".")
    bare = name[2:] if name.startswith("*.") else name
    if len(name) > 253 or not bare or not all(DNS_LABEL.match(x) for x in bare.split(".")):
        raise ValueError(f"invalid domain pattern {pattern!r} (exact name or leading *. wildcard)")
    return name


def clean_path(path, what):
    if not path.startswith("/") or "\x00" in path:
        raise ValueError(f"{what} must be an absolute path")
    normalized = posixpath.normpath(path)
    if normalized != path.rstrip("/") or ".." in path.split("/"):
        raise ValueError(f"{what} must be normalized")
    return normalized


# ====================================================================== request models
class SecretRef(BaseModel):
    name: str
    path: Optional[str] = None

    @model_validator(mode="after")
    def _check(self):
        if not SECRET_NAME.match(self.name):
            raise ValueError(f"invalid secret name {self.name!r}")
        self.path = clean_path(self.path or f"/run/secrets/{self.name}", "secret path")
        return self


class VolumeRef(BaseModel):
    volume: str
    path: str
    read_only: bool = False

    @model_validator(mode="after")
    def _check(self):
        self.path = clean_path(self.path, "volume path")
        if self.path in RESERVED_MOUNTS:
            raise ValueError(f"cannot mount a volume at {self.path}")
        return self


class NetworkPolicy(BaseModel):
    network_block_all: bool = False
    network_allow_cidrs: list[str] = []
    network_allow_ports: list[int] = []
    network_allow_domains: list[str] = []

    @field_validator("network_allow_domains")
    @classmethod
    def _domains(cls, v):
        return sorted({validate_domain(x) for x in v})

    @field_validator("network_allow_ports")
    @classmethod
    def _ports(cls, v):
        if any(not 1 <= p <= 65535 for p in v):
            raise ValueError("ports must be between 1 and 65535")
        return sorted(set(v))


class CreateEnvironment(NetworkPolicy):
    name: Optional[str] = None
    cpu: int = Field(1, ge=1, le=64)
    memory: float = Field(1, gt=0, le=256)
    disk: float = Field(2, gt=0, le=1024)
    snapshot: Optional[str] = None
    image: Optional[str] = None
    fork_from: Optional[str] = None
    env: dict[str, str] = {}
    labels: dict[str, str] = {}
    secrets: list[SecretRef] = []
    volumes: list[VolumeRef] = Field([], max_length=8)
    start: bool = True
    idle_timeout: Optional[int] = Field(None, ge=10)
    auto_archive: bool = False
    wait: bool = True

    @field_validator("labels")
    @classmethod
    def _labels(cls, v):
        return validate_labels(v)

    @model_validator(mode="after")
    def _exclusive(self):
        if sum(x is not None for x in (self.snapshot, self.image, self.fork_from)) > 1:
            raise ValueError("image, snapshot and fork_from are mutually exclusive")
        if len({v.path for v in self.volumes}) != len(self.volumes):
            raise ValueError("volume mount paths must be unique")
        if len({s.name for s in self.secrets}) != len(self.secrets):
            raise ValueError("secrets must be unique")
        return self


class BatchCreate(CreateEnvironment):
    count: int = Field(ge=1, le=100)


class ForkReq(BaseModel):
    count: int = Field(1, ge=1, le=50)
    name: Optional[str] = None
    labels: dict[str, str] = {}

    @field_validator("labels")
    @classmethod
    def _labels(cls, v):
        return validate_labels(v)


class PatchEnvironment(BaseModel):
    labels: Optional[dict[str, str]] = None
    idle_timeout: Optional[int] = Field(None, ge=10)
    auto_archive: Optional[bool] = None

    @field_validator("labels")
    @classmethod
    def _labels(cls, v):
        return validate_labels(v) if v is not None else v


# ====================================================================== creation
def idem_lookup(p, key, method, path, body):
    if not key: return None, None
    h = hashlib.sha256(body).hexdigest()
    row = db.one("SELECT * FROM idempotency WHERE org_id=? AND key=?", (p.org, key))
    if row:
        if row["method"] != method or row["path"] != path or row["request_hash"] != h:
            raise HTTPException(409, "idempotency key was already used for a different request")
        return (json.loads(row["response"]), row["status"]), h
    return None, h


def idem_save(p, key, method, path, h, response, status=200):
    if key:
        db.execute("INSERT INTO idempotency VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(org_id,key) DO NOTHING",
                   (p.org, key, method, path, h, status, json.dumps(response), now()))


def resolve_image(org, ref):
    name, _, version = ref.partition(":")
    if version:
        if not version.isdigit():
            raise HTTPException(422, "image version must be an integer")
        img = db.one("SELECT * FROM images WHERE org_id=? AND name=? AND version=? AND deleted_at IS NULL",
                     (org, name, int(version)))
    else:
        img = db.one("""SELECT * FROM images WHERE org_id=? AND name=? AND state='ready' AND deleted_at IS NULL
                        ORDER BY version DESC LIMIT 1""", (org, name))
        if not img and db.one("SELECT 1 FROM images WHERE org_id=? AND name=? AND deleted_at IS NULL", (org, name)):
            raise HTTPException(409, f"image {name} has no ready version yet")
    if not img:
        raise HTTPException(404, f"image {ref} not found")
    if img["state"] != "ready":
        raise HTTPException(409, f"image {name}:{img['version']} is {img['state']}")
    return img


def plan_create(req: CreateEnvironment, p: Principal):
    """Resolve references and placement constraints shared by single and batch creation."""
    plan = {"layers": [], "copy_from": None, "image": None, "volumes": [], "needs": [], "only": None,
            "source_runner": None}
    if req.snapshot:
        s = db.one("SELECT * FROM snapshots WHERE org_id=? AND name=? AND deleted_at IS NULL", (p.org, req.snapshot))
        if not s: raise HTTPException(404, "snapshot not found")
        plan["layers"] = json.loads(s["layers"])
    if req.fork_from:
        src = row_env(req.fork_from, p)
        if src["observed_state"] == "archived": raise HTTPException(409, "cannot fork an archived environment")
        plan["copy_from"], plan["layers"] = src["id"], json.loads(src["layers"])
        plan["source_runner"] = src["runner_id"]  # fork is runner-local: the writable disk is copied locally
        plan["fork_image"] = (src["image_id"], src["image_ref"])
    if req.image:
        plan["image"] = resolve_image(p.org, req.image)
        plan["needs"].append("images")
    if req.network_allow_domains:
        plan["needs"].append("domain_egress")
    if req.network_allow_cidrs or req.network_allow_ports:
        plan["needs"].append("firecracker")
    for secret in req.secrets:
        if not db.one("SELECT 1 FROM secrets WHERE org_id=? AND name=?", (p.org, secret.name)):
            raise HTTPException(404, f"secret {secret.name} not found")
    pinned = set()
    for ref in req.volumes:
        vol = db.one("SELECT * FROM volumes WHERE org_id=? AND (name=? OR id=?) AND deleted_at IS NULL",
                     (p.org, ref.volume, ref.volume))
        if not vol: raise HTTPException(404, f"volume {ref.volume} not found")
        plan["volumes"].append({"volume": vol["name"], "volume_id": vol["id"], "path": ref.path,
                                "read_only": ref.read_only, "size": vol["size"]})
        if not vol["portable"]:
            pinned.add(vol["runner_id"])
    if req.volumes:
        plan["needs"].append("volumes")
    if len(pinned) > 1:
        raise HTTPException(409, "volumes live on different runners; configure object storage to mix them")
    if pinned:
        plan["only"] = pinned
    if plan["source_runner"]:
        if pinned and pinned != {plan["source_runner"]}:
            raise HTTPException(409, "fork source and volumes live on different runners")
        plan["only"] = {plan["source_runner"]}
    return plan


def check_volume_writers(c, org, volumes, exclude=()):
    writers = [v["volume_id"] for v in volumes if not v["read_only"]]
    if len(writers) != len(set(writers)):
        raise HTTPException(409, "a volume can be mounted read-write only once")
    if not writers:
        return
    for row in c.execute("SELECT id,volumes FROM environments WHERE org_id=? AND deleted_at IS NULL",
                         (org,)).fetchall():
        if row["id"] in exclude:
            continue
        for v in json.loads(row["volumes"] or "[]"):
            if v["volume_id"] in writers and not v["read_only"]:
                raise HTTPException(409, f"volume {v['volume']} is already mounted read-write by {row['id']}")


def insert_env(c, eid, p, req, plan, runner_id, t, observed="creating", pooled=False, labels=None,
               name=None, image=UNSET):
    if image is UNSET:
        img = plan["image"]
        image = (img["id"], f"{img['name']}:{img['version']}") if img else plan.get("fork_image", (None, None))
    c.execute("""INSERT INTO environments
      (id,org_id,name,runner_id,desired_state,observed_state,cpu,memory,disk,layers,env,
       network_block_all,network_allow_cidrs,network_allow_ports,network_allow_domains,idle_timeout,auto_archive,
       fork_from,image_id,image_ref,volumes,secrets,pooled,labels,created_at,updated_at,last_activity)
      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
      (eid, p.org, name if name is not None else req.name, runner_id, "running" if req.start else "stopped",
       observed, req.cpu, req.memory, req.disk, json.dumps(plan["layers"]), json.dumps(req.env),
       int(req.network_block_all), json.dumps(req.network_allow_cidrs), json.dumps(req.network_allow_ports),
       json.dumps(req.network_allow_domains), req.idle_timeout, int(req.auto_archive), plan["copy_from"],
       image[0], image[1], json.dumps(plan["volumes"]), json.dumps([s.model_dump() for s in req.secrets]),
       int(pooled), "{}", t, t, t))
    set_labels(c, p.org, eid, labels if labels is not None else req.labels)


def provision(eid, start):
    """Create (and start) an inserted environment on its runner. Failures end in observed 'failed'."""
    with inflight_lock:
        inflight.add(eid)
    try:
        row = db.one("SELECT * FROM environments WHERE id=?", (eid,))
        with telemetry.span("environment.provision", {"environment.id": eid}):
            result = rrequest(row["runner_id"], "PUT", f"/sandboxes/{eid}", json=runner_spec(row), timeout=900)
            if start:
                result = rrequest(row["runner_id"], "POST", f"/sandboxes/{eid}/actions/start", timeout=180)
        set_observed(eid, result, error=None)
        return result
    except HTTPException as e:
        # A failed create must never be reconciled into a live environment later. Best-effort
        # cleanup also covers a runner that created the disk but failed to start the VM.
        try:
            rrequest(row["runner_id"], "DELETE", f"/sandboxes/{eid}")
        except HTTPException:
            pass
        mark_deleted(eid, state="failed", error=str(e.detail))
        raise
    finally:
        with inflight_lock:
            inflight.discard(eid)


def pool_spec(fields, image_id):
    return {"cpu": fields["cpu"], "memory": float(fields["memory"]), "disk": float(fields["disk"]),
            "image": image_id, "network_block_all": bool(fields["network_block_all"]),
            "network_allow_cidrs": sorted(fields["network_allow_cidrs"]),
            "network_allow_ports": sorted(fields["network_allow_ports"]),
            "network_allow_domains": sorted(fields["network_allow_domains"])}


def try_pool(req, plan, p):
    """Allocate from a matching warm pool; returns the acquired runner status or None."""
    if req.env or req.snapshot or req.fork_from or req.volumes or not req.start:
        return None
    wanted = pool_spec(req.model_dump(), plan["image"]["id"] if plan["image"] else None)
    for pool in db.all("SELECT * FROM pools WHERE org_id=? AND count>0", (p.org,)):
        if json.loads(pool["spec"]) != wanted:
            continue
        rpname = runner_pool_name(p.org, pool["name"])
        hosts = sorted(((r["info"].get("pools") or {}).get(rpname, 0), r["id"]) for r in live_runners())
        for available, rid in reversed(hosts):
            if available <= 0:
                continue
            try:
                result = rrequest(rid, "POST", f"/pools/{rpname}/acquire", timeout=30)
            except HTTPException:
                continue
            return rid, result["sandbox"], pool["name"]
    return None


def create_one(req: CreateEnvironment, p: Principal):
    plan = plan_create(req, p)
    t = now()
    pooled = try_pool(req, plan, p)
    if pooled:
        rid, status, _pool_name = pooled
        eid = status["id"]
        try:
            with db.tx(immediate=True) as c:
                lock_org(c, p.org)
                check_quota(c, p.org, req.cpu, req.memory, req.disk)
                insert_env(c, eid, p, req, plan, rid, t, observed="creating", pooled=True)
        except HTTPException:
            try: rrequest(rid, "DELETE", f"/sandboxes/{eid}")
            except HTTPException: pass
            raise
        set_observed(eid, status, error=None)
        return db.one("SELECT * FROM environments WHERE id=?", (eid,)), 201
    rr = choose_runner(req.cpu, req.memory, plan["needs"], plan["image"], plan["only"])
    eid = "env_" + uuid.uuid4().hex[:16]
    with db.tx(immediate=True) as c:
        # Serialize quota check + reservation, preventing concurrent creates from oversubscribing.
        lock_org(c, p.org)
        check_quota(c, p.org, req.cpu, req.memory, req.disk)
        check_volume_writers(c, p.org, plan["volumes"])
        insert_env(c, eid, p, req, plan, rr["id"], t)
    if req.wait:
        provision(eid, req.start)
        status = 201
    else:
        provisioners.submit(_provision_quietly, eid, req.start)
        status = 202
    return db.one("SELECT * FROM environments WHERE id=?", (eid,)), status


def _provision_quietly(eid, start):
    try:
        provision(eid, start)
    except HTTPException:
        pass  # recorded as observed_state=failed
    except Exception as e:  # noqa: BLE001 - never lose a creating row silently
        mark_deleted(eid, state="failed", error=repr(e))


@app.post("/v1/environments", status_code=201)
async def create_environment(request: Request, p: Principal = Depends(need("environments:write")),
                             idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key")):
    body = await request.body()
    cached, h = await run_in_threadpool(idem_lookup, p, idempotency_key, "POST", "/v1/environments", body)
    if cached:
        return JSONResponse(cached[0], status_code=cached[1])
    try: req = CreateEnvironment.model_validate_json(body)
    except Exception as e: raise HTTPException(422, str(e))

    def run():
        row, status = create_one(req, p)
        out = public_env(row)
        idem_save(p, idempotency_key, "POST", "/v1/environments", h, out, status)
        return out, status
    out, status = await run_in_threadpool(run)
    return JSONResponse(out, status_code=status)


@app.post("/v1/environments/batch", status_code=202)
def create_batch(req: BatchCreate, p: Principal = Depends(need("environments:write"))):
    if req.fork_from:
        raise HTTPException(422, "use POST /v1/environments/{id}/forks to fork")
    if any(not v.read_only for v in req.volumes):
        raise HTTPException(422, "batch environments can only mount volumes read-only")
    plan = plan_create(req, p)
    batch = "batch_" + uuid.uuid4().hex[:12]
    t, ids, placed = now(), [], {}
    with db.tx(immediate=True) as c:
        lock_org(c, p.org)
        check_quota(c, p.org, req.cpu * req.count, req.memory * req.count, req.disk * req.count, req.count)
        for i in range(req.count):
            rr = choose_runner(req.cpu, req.memory, plan["needs"], plan["image"], plan["only"], placed)
            cpu, memory = placed.get(rr["id"], (0, 0))
            placed[rr["id"]] = (cpu + req.cpu, memory + req.memory)
            eid = "env_" + uuid.uuid4().hex[:16]
            insert_env(c, eid, p, req, plan, rr["id"], t, labels=req.labels | {"batch": batch},
                       name=f"{req.name}-{i}" if req.name else None)
            ids.append(eid)
    for eid in ids:
        provisioners.submit(_provision_quietly, eid, req.start)
    caps = runner_caps()
    return {"batch": batch, "environments": [public_env(db.one("SELECT * FROM environments WHERE id=?", (e,)), caps)
                                             for e in ids]}


@app.post("/v1/environments/{eid}/forks", status_code=201)
def fork_environment(eid: str, req: ForkReq, p: Principal = Depends(need("environments:write"))):
    src = row_env(eid, p)
    if src["observed_state"] == "archived":
        raise HTTPException(409, "cannot fork an archived environment")
    runner_row(src["runner_id"])
    base = CreateEnvironment(cpu=src["cpu"], memory=src["memory"], disk=src["disk"], env=json.loads(src["env"]),
                             network_block_all=bool(src["network_block_all"]),
                             network_allow_cidrs=json.loads(src["network_allow_cidrs"]),
                             network_allow_ports=json.loads(src["network_allow_ports"]),
                             network_allow_domains=json.loads(src["network_allow_domains"] or "[]"),
                             secrets=[SecretRef(**s) for s in json.loads(src["secrets"] or "[]")],
                             idle_timeout=src["idle_timeout"], auto_archive=bool(src["auto_archive"]))
    plan = {"layers": json.loads(src["layers"]), "copy_from": src["id"], "image": None, "volumes": []}
    labels = json.loads(src["labels"] or "{}") | req.labels | {"fork_of": src["id"]}
    t, ids = now(), []
    with db.tx(immediate=True) as c:
        lock_org(c, p.org)
        check_quota(c, p.org, src["cpu"] * req.count, src["memory"] * req.count, src["disk"] * req.count, req.count)
        for i in range(req.count):
            fid = "env_" + uuid.uuid4().hex[:16]
            name = (f"{req.name}-{i}" if req.count > 1 else req.name) if req.name else None
            insert_env(c, fid, p, base, plan, src["runner_id"], t, labels=labels, name=name,
                       image=(src["image_id"], src["image_ref"]))
            ids.append(fid)
    errors = []
    for fid, fut in [(fid, provisioners.submit(provision, fid, True)) for fid in ids]:
        try:
            fut.result()
        except HTTPException as e:
            errors.append(f"{fid}: {e.detail}")
    caps = runner_caps()
    return {"environments": [public_env(row_env(fid, p, include_failed=True), caps) for fid in ids],
            "errors": errors}


# ====================================================================== read / update / delete
def parse_label_filters(labels):
    out = []
    for item in labels:
        k, sep, v = item.partition("=")
        if not sep or not LABEL_KEY.match(k):
            raise HTTPException(422, f"label filter must be key=value: {item!r}")
        out.append((k, v))
    return out


def label_query(p, filters, state=None):
    sql, args = "SELECT e.* FROM environments e WHERE e.org_id=? AND e.deleted_at IS NULL", [p.org]
    if state:
        sql += " AND e.observed_state=?"; args.append(state)
    for k, v in filters:
        sql += """ AND EXISTS (SELECT 1 FROM environment_labels l WHERE l.environment_id=e.id
                   AND l.org_id=? AND l.key=? AND l.value=?)"""
        args += [p.org, k, v]
    return sql, args


@app.get("/v1/environments")
def list_environments(response: Response, label: list[str] = Query([]), state: Optional[str] = None,
                      limit: int = Query(100, ge=1, le=1000), cursor: Optional[str] = None,
                      p: Principal = Depends(need("environments:read"))):
    sql, args = label_query(p, parse_label_filters(label), state)
    if cursor:
        try:
            c_at, c_id = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        except Exception:
            raise HTTPException(422, "invalid cursor")
        sql += " AND (e.created_at<? OR (e.created_at=? AND e.id<?))"; args += [c_at, c_at, c_id]
    sql += " ORDER BY e.created_at DESC, e.id DESC LIMIT ?"; args.append(limit + 1)
    rows = db.all(sql, args)
    if len(rows) > limit:
        rows = rows[:limit]
        last = rows[-1]
        response.headers["X-Next-Cursor"] = base64.urlsafe_b64encode(
            json.dumps([last["created_at"], last["id"]]).encode()).decode()
    caps = runner_caps()
    return [public_env(r, caps) for r in rows]


@app.get("/v1/environments/{eid}")
def get_environment(eid: str, p: Principal = Depends(need("environments:read"))):
    return public_env(row_env(eid, p, include_failed=True))


@app.patch("/v1/environments/{eid}")
def patch_environment(eid: str, req: PatchEnvironment, p: Principal = Depends(need("environments:write"))):
    row_env(eid, p)
    with db.tx() as c:
        if req.labels is not None:
            set_labels(c, p.org, eid, req.labels)
        if "idle_timeout" in req.model_fields_set:
            c.execute("UPDATE environments SET idle_timeout=? WHERE id=?", (req.idle_timeout, eid))
        if req.auto_archive is not None:
            c.execute("UPDATE environments SET auto_archive=? WHERE id=?", (int(req.auto_archive), eid))
        c.execute("UPDATE environments SET updated_at=? WHERE id=?", (now(), eid))
    return public_env(row_env(eid, p))


@app.post("/v1/environments/{eid}/actions/{action}")
def environment_action(eid: str, action: str, p: Principal = Depends(need("environments:write"))):
    if action not in ACTION_TARGETS: raise HTTPException(404, "unknown action")
    row = row_env(eid, p)
    db.execute("UPDATE environments SET desired_state=?,updated_at=? WHERE id=?", (ACTION_TARGETS[action], now(), eid))
    with inflight_lock:
        inflight.add(eid)
    try:
        result = rrequest(row["runner_id"], "POST", f"/sandboxes/{eid}/actions/{action}", timeout=180)
        set_observed(eid, result, error=None)
    except HTTPException as e:
        db.execute("UPDATE environments SET error=?,updated_at=? WHERE id=?", (str(e.detail), now(), eid))
        raise
    finally:
        with inflight_lock:
            inflight.discard(eid)
    return public_env(row_env(eid, p))


def delete_env(eid, row):
    # Mark intent first. Reconciler retries if the runner request is lost.
    db.execute("UPDATE environments SET desired_state='deleted',updated_at=? WHERE id=?", (now(), eid))
    rrequest(row["runner_id"], "DELETE", f"/sandboxes/{eid}")
    mark_deleted(eid)


@app.delete("/v1/environments/{eid}")
def delete_environment(eid: str, p: Principal = Depends(need("environments:write"))):
    delete_env(eid, row_env(eid, p))
    return {"id": eid, "state": "deleted"}


@app.delete("/v1/environments")
def delete_by_label(label: list[str] = Query([]), p: Principal = Depends(need("environments:write"))):
    filters = parse_label_filters(label)
    if not filters:
        raise HTTPException(422, "bulk delete requires at least one label filter")
    sql, args = label_query(p, filters)
    rows = db.all(sql, args)
    deleted, pending = [], []
    for row, fut in [(r, provisioners.submit(delete_env, r["id"], r)) for r in rows]:
        try:
            fut.result()
            deleted.append(row["id"])
        except HTTPException:
            pending.append(row["id"])  # desired_state=deleted; the reconciler finishes it
    reconcile_wake.set()
    return {"deleted": deleted + pending, "pending": pending}


@app.get("/v1/environments/{eid}/logs")
async def environment_logs(eid: str, request: Request, p: Principal = Depends(need("toolbox"))):
    row = await run_in_threadpool(row_env, eid, p)
    rr = await run_in_threadpool(runner_row, row["runner_id"])
    return await forward(request, aclient, f"{rr['url']}/sandboxes/{eid}/logs",
                         extra_headers={"Authorization": f"Bearer {config.RUNNER_TOKEN}"})


@app.websocket("/v1/environments/{eid}/pty")
async def environment_pty(websocket: WebSocket, eid: str):
    try:
        principal_ = await run_in_threadpool(ident.authenticate, websocket.headers.get("authorization", ""))
        principal_.require("toolbox")
        row = await run_in_threadpool(row_env, eid, principal_)
        runner = await run_in_threadpool(runner_row, row["runner_id"])
        url = runner["url"].replace("http://", "ws://", 1).replace("https://", "wss://", 1)
        async with websockets.connect(f"{url}/sandboxes/{eid}/pty", additional_headers=telemetry.inject({
                "Authorization": f"Bearer {config.RUNNER_TOKEN}"}), max_size=None) as upstream:
            await websocket.accept()
            async def client_to_guest():
                while True:
                    message = await websocket.receive()
                    if message["type"] == "websocket.disconnect": break
                    activity[eid] = now()
                    await upstream.send(message.get("bytes") if message.get("bytes") is not None else message.get("text", ""))
            async def guest_to_client():
                async for message in upstream:
                    if isinstance(message, bytes): await websocket.send_bytes(message)
                    else: await websocket.send_text(message)
            await asyncio.gather(client_to_guest(), guest_to_client())
    except (WebSocketDisconnect, websockets.ConnectionClosed):
        pass
    except HTTPException:
        await websocket.close(code=1008)
    except Exception:
        if websocket.client_state.name != "DISCONNECTED":
            await websocket.close(code=1011)


# ====================================================================== snapshots
class SnapshotReq(BaseModel):
    name: str = Field(pattern=NAME.pattern)


@app.post("/v1/environments/{eid}/snapshots", status_code=201)
def create_snapshot(eid: str, req: SnapshotReq, p: Principal = Depends(need("snapshots:write"))):
    row = row_env(eid, p)
    if db.one("SELECT 1 FROM snapshots WHERE org_id=? AND name=? AND deleted_at IS NULL", (p.org, req.name)):
        raise HTTPException(409, "snapshot name already exists")
    sid, t = "snap_" + uuid.uuid4().hex[:16], now()
    # User-facing names are tenant-scoped; object/layer keys must be globally unique.
    result = rrequest(row["runner_id"], "POST", f"/sandboxes/{eid}/snapshot", json={"name": sid}, timeout=600)
    db.execute("DELETE FROM snapshots WHERE org_id=? AND name=? AND deleted_at IS NOT NULL", (p.org, req.name))
    db.execute("INSERT INTO snapshots VALUES(?,?,?,?,?,?,?,?,NULL)",
               (sid, p.org, eid, req.name, row["runner_id"], result.get("size"), json.dumps(result["layers"]), t))
    return {"id": sid, "name": req.name, "environment_id": eid, "size": result.get("size"),
            "layers": result["layers"], "created_at": t}


class HotSnapshotReq(BaseModel):
    name: Optional[str] = Field(None, pattern=NAME.pattern)


@app.post("/v1/environments/{eid}/hot-snapshots", status_code=201)
def create_hot_snapshot(eid: str, req: HotSnapshotReq, p: Principal = Depends(need("snapshots:write"))):
    row = row_env(eid, p)
    result = rrequest(row["runner_id"], "POST", f"/sandboxes/{eid}/hot-snapshot", json={"name": req.name}, timeout=600)
    return result


@app.get("/v1/snapshots")
def list_snapshots(p: Principal = Depends(need("snapshots:read"))):
    return [dict(r) | {"layers": json.loads(r["layers"])} for r in db.all(
        "SELECT id,name,environment_id,size,layers,created_at FROM snapshots WHERE org_id=? AND deleted_at IS NULL", (p.org,))]


@app.delete("/v1/snapshots/{sid}")
def delete_snapshot(sid: str, p: Principal = Depends(need("snapshots:write"))):
    row = db.one("SELECT * FROM snapshots WHERE id=? AND org_id=? AND deleted_at IS NULL", (sid, p.org))
    if not row: raise HTTPException(404, "snapshot not found")
    # Refuse while active environments depend on this layer.
    for e in db.all("SELECT layers FROM environments WHERE org_id=? AND deleted_at IS NULL", (p.org,)):
        if row["id"] in json.loads(e["layers"]):
            raise HTTPException(409, "snapshot is used by an environment")
    for child in db.all("SELECT id,layers FROM snapshots WHERE org_id=? AND deleted_at IS NULL AND id<>?", (p.org, sid)):
        if row["id"] in json.loads(child["layers"]):
            raise HTTPException(409, "snapshot is a parent layer of another snapshot")
    rrequest(row["runner_id"], "DELETE", f"/snapshots/{row['id']}")
    db.execute("UPDATE snapshots SET deleted_at=? WHERE id=?", (now(), sid))
    return {"id": sid, "state": "deleted"}


# ====================================================================== tasks
class TaskReq(BaseModel):
    environment_id: str
    command: str
    cwd: Optional[str] = None
    env: dict[str, str] = {}
    timeout: Optional[float] = Field(None, gt=0, le=86400)
    background: bool = False


@app.post("/v1/tasks", status_code=201)
def create_task(req: TaskReq, p: Principal = Depends(need("toolbox"))):
    """Run a tracked command. Background tasks survive client disconnects and can be polled."""
    row = row_env(req.environment_id, p)
    if row["observed_state"] != "running": raise HTTPException(409, "environment is not running")
    tid, t = "task_" + uuid.uuid4().hex[:16], now()
    db.execute("INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?,?)",
               (tid, p.org, req.environment_id, "command", "running", req.model_dump_json(),
                None, t, t, None))
    activity[req.environment_id] = t
    try:
        if req.background:
            result = rrequest(row["runner_id"], "POST",
                f"/sandboxes/{req.environment_id}/toolbox/process/commands",
                json={"command": req.command, "cwd": req.cwd, "env": req.env})
            payload, status, finished = {"command": result}, "running", None
        else:
            result = rrequest(row["runner_id"], "POST",
                f"/sandboxes/{req.environment_id}/toolbox/process/execute",
                json={"command": req.command, "cwd": req.cwd, "env": req.env, "timeout": req.timeout},
                timeout=(req.timeout or 86400) + 10)
            status = "succeeded" if result["exit_code"] == 0 else ("timed_out" if result.get("timed_out") else "failed")
            payload, finished = result, now()
        db.execute("UPDATE tasks SET status=?,result=?,finished_at=? WHERE id=?",
                   (status, json.dumps(payload), finished, tid))
    except HTTPException as e:
        db.execute("UPDATE tasks SET status='error',result=?,finished_at=? WHERE id=?",
                   (json.dumps({"error": e.detail}), now(), tid))
        raise
    return task_dict(db.one("SELECT * FROM tasks WHERE id=?", (tid,)))


def task_dict(row):
    d = dict(row)
    d["request"] = json.loads(d["request"])
    d["result"] = json.loads(d["result"]) if d["result"] else None
    return d


@app.get("/v1/tasks/{tid}")
def get_task(tid: str, p: Principal = Depends(need("environments:read"))):
    task = db.one("SELECT * FROM tasks WHERE id=? AND org_id=?", (tid, p.org))
    if not task: raise HTTPException(404, "task not found")
    result = json.loads(task["result"]) if task["result"] else None
    if task["status"] == "running" and result and result.get("command"):
        envrow = row_env(task["environment_id"], p)
        cid = result["command"]["id"]
        command = rrequest(envrow["runner_id"], "GET",
            f"/sandboxes/{task['environment_id']}/toolbox/process/commands/{cid}")
        if command["status"] == "exited":
            status = "succeeded" if command["exit_code"] == 0 else "failed"
            result["command"] = command
            db.execute("UPDATE tasks SET status=?,result=?,finished_at=? WHERE id=?",
                       (status, json.dumps(result), now(), tid))
            task = db.one("SELECT * FROM tasks WHERE id=?", (tid,))
    return task_dict(task)


@app.get("/v1/tasks")
def list_tasks(environment_id: Optional[str] = None, limit: int = 100, p: Principal = Depends(need("environments:read"))):
    sql, args = "SELECT * FROM tasks WHERE org_id=?", [p.org]
    if environment_id:
        row_env(environment_id, p)
        sql += " AND environment_id=?"; args.append(environment_id)
    sql += " ORDER BY created_at DESC LIMIT ?"; args.append(min(limit, 1000))
    return [task_dict(r) for r in db.all(sql, args)]


# ====================================================================== toolbox proxy
def route(p, eid):
    """Cached environment -> runner lookup for the toolbox hot path."""
    key = (p.org, eid)
    hit = route_cache.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1:]
    row = row_env(eid, p)
    r = db.one("SELECT url,last_seen FROM runners WHERE id=?", (row["runner_id"],))
    if not r or r["last_seen"] < now() - config.RUNNER_TIMEOUT:
        raise HTTPException(503, "runner is unavailable")
    value = (row["runner_id"], r["url"], row["observed_state"])
    if len(route_cache) > 100000:
        route_cache.clear()
    route_cache[key] = (time.monotonic() + 2.0, *value)
    return value


# Generic toolbox route preserves streaming uploads, downloads and command logs.
@app.api_route("/v1/environments/{eid}/toolbox/{path:path}",
               methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"])
async def toolbox(eid: str, path: str, request: Request, p: Principal = Depends(need("toolbox"))):
    path = subpath(path)  # before any lookup: the path must not be able to leave this sandbox
    hit = route_cache.get((p.org, eid))
    _, url, state = hit[1:] if hit and hit[0] > time.monotonic() else await run_in_threadpool(route, p, eid)
    if state != "running": raise HTTPException(409, "environment is not running")
    activity[eid] = now()
    return await forward(request, aclient, f"{url}/sandboxes/{eid}/toolbox/{path}",
                         extra_headers={"Authorization": f"Bearer {config.RUNNER_TOKEN}"})


# ====================================================================== preview links
class PreviewReq(BaseModel):
    port: int = Field(ge=1, le=65535)
    expires_in: int = Field(3600, ge=60, le=7 * 86400)
    public: bool = False


def preview_url(request, eid, port, token):
    if config.PREVIEW_DOMAIN:
        return f"{config.PREVIEW_SCHEME}://{port}-{eid[4:]}.{config.PREVIEW_DOMAIN}/?meld_preview_token={token}"
    base = config.PUBLIC_URL or str(request.base_url).rstrip("/")
    return f"{base}/preview/{token}/"


def preview_dict(row, token=None, url=None):
    d = {"id": row["id"], "environment_id": row["environment_id"], "port": row["port"], "public": bool(row["public"]),
         "created_at": row["created_at"], "expires_at": row["expires_at"]}
    if token:
        d |= {"token": token, "url": url}
    return d


@app.post("/v1/environments/{eid}/previews", status_code=201)
def create_preview(eid: str, req: PreviewReq, request: Request, p: Principal = Depends(need("toolbox"))):
    row_env(eid, p)
    pid, t = "prv_" + uuid.uuid4().hex[:16], now()
    expires = int(t + req.expires_in)
    db.execute("INSERT INTO previews(id,org_id,environment_id,port,public,created_at,expires_at) VALUES(?,?,?,?,?,?,?)",
               (pid, p.org, eid, req.port, int(req.public), t, expires))
    token = crypto.sign_preview(pid, expires)
    return preview_dict(db.one("SELECT * FROM previews WHERE id=?", (pid,)), token, preview_url(request, eid, req.port, token))


@app.get("/v1/environments/{eid}/previews")
def list_previews(eid: str, p: Principal = Depends(need("toolbox"))):
    row_env(eid, p)
    return [preview_dict(r) for r in db.all("""SELECT * FROM previews WHERE environment_id=? AND org_id=?
                                              AND revoked_at IS NULL AND expires_at>?""", (eid, p.org, now()))]


@app.delete("/v1/environments/{eid}/previews/{pid}")
def revoke_preview(eid: str, pid: str, p: Principal = Depends(need("toolbox"))):
    if not db.one("SELECT 1 FROM previews WHERE id=? AND environment_id=? AND org_id=?", (pid, eid, p.org)):
        raise HTTPException(404, "preview not found")
    db.execute("UPDATE previews SET revoked_at=? WHERE id=?", (now(), pid))
    preview_cache.clear()
    return {"id": pid, "state": "revoked"}


preview_cache: dict = {}


def preview_lookup(token=None, eid=None, port=None, *, fresh=False):
    """Return (preview row, runner url) for a valid token, or for a public link on eid/port."""
    t = now()
    key = (token, eid, port)
    hit = preview_cache.get(key)
    if not fresh and hit and hit[0] > time.monotonic():
        return hit[1]
    if token:
        verified = crypto.verify_preview(token)
        if not verified or verified[1] <= t:
            return None
        row = db.one("SELECT * FROM previews WHERE id=? AND revoked_at IS NULL AND expires_at>?", (verified[0], t))
        if not row or (eid and (row["environment_id"] != eid or row["port"] != port)):
            return None
    else:
        row = db.one("""SELECT * FROM previews WHERE environment_id=? AND port=? AND public=1 AND revoked_at IS NULL
                        AND expires_at>? ORDER BY expires_at DESC LIMIT 1""", (eid, port, t))
        if not row:
            return None
    env = db.one("SELECT runner_id,observed_state FROM environments WHERE id=? AND deleted_at IS NULL",
                 (row["environment_id"],))
    r = env and db.one("SELECT url,last_seen FROM runners WHERE id=?", (env["runner_id"],))
    result = (dict(row), r["url"] if r and r["last_seen"] > t - config.RUNNER_TIMEOUT else None,
              env["observed_state"] if env else None) if env else None
    if len(preview_cache) > 50000:
        preview_cache.clear()
    preview_cache[key] = (time.monotonic() + 5.0, result)
    return result


def _strip_preview_cookie(headers):
    cookie = headers.get("cookie")
    if cookie:
        kept = [c for c in cookie.split(";") if not c.strip().startswith("meld_preview=")]
        if kept: headers["cookie"] = ";".join(kept).strip()
        else: headers.pop("cookie")
    return headers


async def serve_preview(request, found, path, params):
    if not found:
        raise HTTPException(401, "preview link is invalid, expired or revoked")
    row, url, state = found
    if not url:
        raise HTTPException(503, "runner is unavailable")
    if state != "running":
        raise HTTPException(409, "environment is not running")
    activity[row["environment_id"]] = now()
    path = subpath(path)
    return await forward(request, aclient, f"{url}/sandboxes/{row['environment_id']}/toolbox/proxy/{row['port']}/{path}",
                         extra_headers={"Authorization": f"Bearer {config.RUNNER_TOKEN}"}, params=params,
                         transform_headers=_strip_preview_cookie)


@app.api_route("/preview/{token}/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
               include_in_schema=False)
async def preview_path(token: str, path: str, request: Request):
    found = await run_in_threadpool(preview_lookup, token)
    return await serve_preview(request, found, path, request.query_params)


@app.websocket("/preview/{token}/tcp")
async def preview_tcp(websocket: WebSocket, token: str):
    """Binary WebSocket -> guest loopback TCP, scoped to one preview port.

    Used by noVNC. Credentials never reach the guest. Live connections are
    rechecked for expiry, revocation and environment state every second.
    """
    found = await run_in_threadpool(preview_lookup, token)
    if not found or not found[1] or found[2] != "running":
        await websocket.close(code=1008)
        return
    row, runner, _ = found
    url = runner.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
    tasks = []
    try:
        async with websockets.connect(f"{url}/sandboxes/{row['environment_id']}/tcp/{row['port']}",
                additional_headers={"Authorization": f"Bearer {config.RUNNER_TOKEN}"},
                subprotocols=["binary"], max_size=2 ** 20) as upstream:
            protocol = "binary" if "binary" in websocket.scope.get("subprotocols", []) else None
            await websocket.accept(subprotocol=protocol)

            async def down():
                async for payload in websocket.iter_bytes():
                    activity[row["environment_id"]] = now()
                    await upstream.send(payload)

            async def up():
                async for payload in upstream:
                    if isinstance(payload, bytes):
                        await websocket.send_bytes(payload)

            async def check_access():
                while True:
                    await asyncio.sleep(1)
                    current = await run_in_threadpool(preview_lookup, token, fresh=True)
                    if not current or not current[1] or current[2] != "running":
                        await websocket.close(code=1008)
                        return
                    activity[row["environment_id"]] = now()

            tasks = [asyncio.create_task(fn()) for fn in (down, up, check_access)]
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


async def preview_host(request: Request, host: str):
    """Host-based previews: <port>-<env hex>.<preview domain>; token exchanged for a host-only cookie."""
    label = host[: -len(config.PREVIEW_DOMAIN) - 1]
    m = re.fullmatch(r"(\d{1,5})-([0-9a-f]{16})", label)
    if not m:
        raise HTTPException(404, "unknown preview host")
    port, eid = int(m.group(1)), "env_" + m.group(2)
    token = request.query_params.get("meld_preview_token")
    if token:
        found = await run_in_threadpool(preview_lookup, token, eid, port)
        if not found:
            raise HTTPException(401, "preview link is invalid, expired or revoked")
        params = [(k, v) for k, v in request.query_params.multi_items() if k != "meld_preview_token"]
        target = request.url.path + (("?" + httpx.QueryParams(params).__str__()) if params else "")
        response = RedirectResponse(target, status_code=302)
        response.set_cookie("meld_preview", token, max_age=max(1, int(found[0]["expires_at"] - now())),
                            httponly=True, secure=config.PREVIEW_COOKIE_SECURE, samesite="lax", path="/")
        return response
    cookie = request.cookies.get("meld_preview")
    found = None
    if cookie:
        found = await run_in_threadpool(preview_lookup, cookie, eid, port)
    if not found:
        found = await run_in_threadpool(preview_lookup, None, eid, port)
    return await serve_preview(request, found, request.url.path.lstrip("/"), request.query_params)


class EdgeMiddleware:
    """Routes preview hosts before FastAPI routing and wraps requests in a server span."""

    def __init__(self, app_):
        self.app = app_

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and config.PREVIEW_DOMAIN:
            host = dict(scope["headers"]).get(b"host", b"").decode().split(":")[0].lower()
            if host.endswith("." + config.PREVIEW_DOMAIN):
                request = Request(scope, receive)
                try:
                    response = await preview_host(request, host)
                except HTTPException as e:
                    response = JSONResponse({"detail": e.detail}, status_code=e.status_code)
                await response(scope, receive, send)
                return
        if scope["type"] == "http" and telemetry.enabled():
            headers = {k.decode(): v.decode() for k, v in scope["headers"]}
            with telemetry.server_span(f"{scope['method']} {scope['path']}", headers,
                                       {"http.method": scope["method"], "http.target": scope["path"]}):
                await self.app(scope, receive, send)
            return
        await self.app(scope, receive, send)


app.add_middleware(EdgeMiddleware)


# ====================================================================== images
class Step(BaseModel):
    model_config = {"extra": "forbid"}
    run: Optional[str] = None
    env: Optional[dict[str, str]] = None
    workdir: Optional[str] = None
    user: Optional[str] = None
    cmd: Optional[list[str]] = None
    entrypoint: Optional[list[str]] = None

    @model_validator(mode="after")
    def _one(self):
        if len(self.model_fields_set) != 1:
            raise ValueError("each step must have exactly one of run, env, workdir, user, cmd, entrypoint")
        if self.workdir is not None and not self.workdir.startswith("/"):
            raise ValueError("workdir must be absolute")
        return self


class RegistryAuth(BaseModel):
    username: str
    password: str


class ImageReq(BaseModel):
    name: str = Field(pattern=RESOURCE_NAME.pattern)
    base: Optional[str] = Field(None, min_length=1, max_length=512)
    dockerfile: Optional[str] = Field(None, max_length=256 * 1024)
    steps: list[Step] = Field([], max_length=200)
    registry_auth: Optional[RegistryAuth] = None
    disk: float = Field(8, gt=0, le=100)

    @model_validator(mode="after")
    def _source(self):
        if (self.base is None) == (self.dockerfile is None):
            raise ValueError("exactly one of base or dockerfile is required")
        if self.dockerfile is not None and self.steps:
            raise ValueError("steps cannot be combined with dockerfile")
        return self


def image_dict(row):
    d = {k: row[k] for k in ("id", "name", "version", "state", "size", "digest", "error", "runner_id",
                             "created_at", "ready_at")}
    d["source"] = json.loads(row["source"])
    d["steps"] = json.loads(row["steps"])
    d["config"] = json.loads(row["config"]) if row["config"] else None
    d["labels"] = json.loads(row["metadata"] or "{}").get("labels", {})
    return d


@app.post("/v1/images", status_code=202)
def create_image(req: ImageReq, p: Principal = Depends(need("images:write"))):
    if req.dockerfile is not None:
        try:
            parsed = dockerfile.parse(req.dockerfile)
        except dockerfile.DockerfileError as e:
            raise HTTPException(422, f"Dockerfile: {e}")
        base, steps, metadata = parsed["base"], parsed["steps"], parsed["metadata"]
    else:
        base, steps, metadata = req.base, [s.model_dump(exclude_none=True) for s in req.steps], {"labels": {}}
    rr = choose_runner(0, 0, ["images"])
    metadata["portable"] = rr["caps"].get("object_storage") == "s3"
    iid, t = "img_" + uuid.uuid4().hex[:16], now()
    with db.tx(immediate=True) as c:
        lock_org(c, p.org)
        version = (c.execute("SELECT coalesce(max(version),0) v FROM images WHERE org_id=? AND name=?",
                             (p.org, req.name)).fetchone()["v"]) + 1
        c.execute("""INSERT INTO images(id,org_id,name,version,state,source,steps,metadata,runner_id,created_at)
                     VALUES(?,?,?,?,?,?,?,?,?,?)""",
                  (iid, p.org, req.name, version, "building",
                   json.dumps({"image": base, "dockerfile": req.dockerfile is not None}),
                   json.dumps(steps), json.dumps(metadata), rr["id"], t))
    try:
        rrequest(rr["id"], "POST", f"/images/{iid}/build", timeout=60, json={
            "source": {"image": base, "auth": req.registry_auth.model_dump() if req.registry_auth else None},
            "steps": steps, "disk": req.disk})
    except HTTPException as e:
        db.execute("UPDATE images SET state='failed',error=? WHERE id=?", (str(e.detail), iid))
    reconcile_wake.set()
    return image_dict(db.one("SELECT * FROM images WHERE id=?", (iid,)))


def image_row(p, name, version=None):
    sql, args = "SELECT * FROM images WHERE org_id=? AND name=? AND deleted_at IS NULL", [p.org, name]
    if version is not None:
        sql += " AND version=?"; args.append(version)
    rows = db.all(sql + " ORDER BY version DESC", args)
    if not rows:
        raise HTTPException(404, "image not found")
    return rows


@app.get("/v1/images")
def list_images(p: Principal = Depends(need("images:read"))):
    return [image_dict(r) for r in db.all(
        "SELECT * FROM images WHERE org_id=? AND deleted_at IS NULL ORDER BY name, version DESC", (p.org,))]


@app.get("/v1/images/{name}")
def get_image_versions(name: str, p: Principal = Depends(need("images:read"))):
    return [image_dict(r) for r in image_row(p, name)]


@app.get("/v1/images/{name}/{version}")
def get_image(name: str, version: int, p: Principal = Depends(need("images:read"))):
    return image_dict(image_row(p, name, version)[0])


@app.get("/v1/images/{name}/{version}/logs", response_class=PlainTextResponse)
def image_logs(name: str, version: int, p: Principal = Depends(need("images:read"))):
    row = image_row(p, name, version)[0]
    return rrequest(row["runner_id"], "GET", f"/images/{row['id']}/logs", raw=True, timeout=30).text


@app.delete("/v1/images/{name}/{version}")
def delete_image(name: str, version: int, p: Principal = Depends(need("images:write"))):
    row = image_row(p, name, version)[0]
    if db.one("SELECT 1 FROM environments WHERE image_id=? AND deleted_at IS NULL", (row["id"],)):
        raise HTTPException(409, "image is used by an environment")
    for pool in db.all("SELECT spec FROM pools WHERE org_id=?", (p.org,)):
        if json.loads(pool["spec"]).get("image") == row["id"]:
            raise HTTPException(409, "image is used by a warm pool")
    for r in live_runners():
        if r["id"] == row["runner_id"] or row["id"] in (r["info"].get("images") or []):
            try:
                rrequest(r["id"], "DELETE", f"/images/{row['id']}",
                         params={"purge": str(r["id"] == row["runner_id"]).lower()})
            except HTTPException:
                pass
    db.execute("UPDATE images SET deleted_at=? WHERE id=?", (now(), row["id"]))
    return {"id": row["id"], "state": "deleted"}


# ====================================================================== volumes
class VolumeReq(BaseModel):
    name: str = Field(pattern=RESOURCE_NAME.pattern)
    size: float = Field(gt=0, le=1024)


def volume_dict(row, attachments=None):
    d = {k: row[k] for k in ("id", "name", "size", "runner_id", "created_at")}
    d["portable"] = bool(row["portable"])
    if attachments is not None:
        d["attachments"] = attachments
    return d


def volume_by_name(p, name):
    row = db.one("SELECT * FROM volumes WHERE org_id=? AND (name=? OR id=?) AND deleted_at IS NULL", (p.org, name, name))
    if not row:
        raise HTTPException(404, "volume not found")
    return row


def volume_attachments(p, vid):
    out = []
    for e in db.all("SELECT id,volumes FROM environments WHERE org_id=? AND deleted_at IS NULL", (p.org,)):
        for v in json.loads(e["volumes"] or "[]"):
            if v["volume_id"] == vid:
                out.append({"environment_id": e["id"], "path": v["path"], "read_only": v["read_only"]})
    return out


@app.post("/v1/volumes", status_code=201)
def create_volume(req: VolumeReq, p: Principal = Depends(need("volumes:write"))):
    if db.one("SELECT 1 FROM volumes WHERE org_id=? AND name=? AND deleted_at IS NULL", (p.org, req.name)):
        raise HTTPException(409, "volume name already exists")
    with db.tx(immediate=True) as c:
        lock_org(c, p.org)
        used = c.execute("SELECT coalesce(sum(size),0) s FROM volumes WHERE org_id=? AND deleted_at IS NULL",
                         (p.org,)).fetchone()["s"]
        check_quota(c, p.org, 0, 0, used + req.size, sandboxes=0)
    rr = choose_runner(0, 0, ["volumes"])
    vid, t = "vol_" + uuid.uuid4().hex[:16], now()
    rrequest(rr["id"], "PUT", f"/volumes/{vid}", json={"size": req.size}, timeout=120)
    db.execute("INSERT INTO volumes(id,org_id,name,size,runner_id,portable,created_at) VALUES(?,?,?,?,?,?,?)",
               (vid, p.org, req.name, req.size, rr["id"], int(rr["caps"].get("object_storage") == "s3"), t))
    return volume_dict(db.one("SELECT * FROM volumes WHERE id=?", (vid,)))


@app.get("/v1/volumes")
def list_volumes(p: Principal = Depends(need("volumes:read"))):
    return [volume_dict(r) for r in db.all("SELECT * FROM volumes WHERE org_id=? AND deleted_at IS NULL ORDER BY name",
                                           (p.org,))]


@app.get("/v1/volumes/{name}")
def get_volume(name: str, p: Principal = Depends(need("volumes:read"))):
    row = volume_by_name(p, name)
    return volume_dict(row, volume_attachments(p, row["id"]))


@app.delete("/v1/volumes/{name}")
def delete_volume(name: str, p: Principal = Depends(need("volumes:write"))):
    row = volume_by_name(p, name)
    if volume_attachments(p, row["id"]):
        raise HTTPException(409, "volume is attached to an environment")
    rrequest(row["runner_id"], "DELETE", f"/volumes/{row['id']}", params={"purge": "true"})
    db.execute("UPDATE volumes SET deleted_at=? WHERE id=?", (now(), row["id"]))
    return {"id": row["id"], "state": "deleted"}


# ====================================================================== secrets
class SecretReq(BaseModel):
    value: str = Field(max_length=64 * 1024)


@app.put("/v1/secrets/{name}")
def put_secret(name: str, req: SecretReq, p: Principal = Depends(need("secrets:write"))):
    if not SECRET_NAME.match(name):
        raise HTTPException(422, "invalid secret name")
    t = now()
    ciphertext = crypto.encrypt(req.value, f"{p.org}/{name}")
    db.execute("""INSERT INTO secrets(org_id,name,ciphertext,created_at,updated_at) VALUES(?,?,?,?,?)
                  ON CONFLICT(org_id,name) DO UPDATE SET ciphertext=excluded.ciphertext,updated_at=excluded.updated_at""",
               (p.org, name, ciphertext, t, t))
    row = db.one("SELECT name,created_at,updated_at FROM secrets WHERE org_id=? AND name=?", (p.org, name))
    return dict(row)


@app.get("/v1/secrets")
def list_secrets(p: Principal = Depends(need("secrets:read"))):
    return [dict(r) for r in db.all("SELECT name,created_at,updated_at FROM secrets WHERE org_id=? ORDER BY name",
                                    (p.org,))]


@app.delete("/v1/secrets/{name}")
def delete_secret(name: str, p: Principal = Depends(need("secrets:write"))):
    if not db.one("SELECT 1 FROM secrets WHERE org_id=? AND name=?", (p.org, name)):
        raise HTTPException(404, "secret not found")
    db.execute("DELETE FROM secrets WHERE org_id=? AND name=?", (p.org, name))
    return {"name": name, "state": "deleted"}


# ====================================================================== warm pools
class PoolReq(NetworkPolicy):
    count: int = Field(ge=0, le=100)
    cpu: int = Field(1, ge=1, le=64)
    memory: float = Field(1, gt=0, le=256)
    disk: float = Field(2, gt=0, le=1024)
    image: Optional[str] = None


def runner_pool_spec(spec):
    return {"layers": [], "cpu": spec["cpu"], "memory": spec["memory"], "disk": spec["disk"], "env": {},
            "image": spec["image"], "network_block_all": spec["network_block_all"],
            "network_allow_cidrs": spec["network_allow_cidrs"], "network_allow_ports": spec["network_allow_ports"],
            "network_allow_domains": spec["network_allow_domains"], "volumes": [], "copy_from": None}


def distribute_pool(org, name):
    """Spread a pool's desired count over live pool-capable runners."""
    pool = db.one("SELECT * FROM pools WHERE org_id=? AND name=?", (org, name))
    rpname = runner_pool_name(org, name)
    runners = sorted((r for r in live_runners() if r["caps"].get("pools")), key=lambda r: r["id"])
    spec = json.loads(pool["spec"]) if pool else None
    if spec and spec["image"]:
        image = db.one("SELECT * FROM images WHERE id=?", (spec["image"],))
        runners = [r for r in runners if spec["image"] in (r["info"].get("images") or [])
                   or (image_portable(image) and r["caps"].get("object_storage") == "s3")]
    count = pool["count"] if pool else 0
    shares = {r["id"]: count // len(runners) + (1 if i < count % len(runners) else 0)
              for i, r in enumerate(runners)} if runners else {}
    for r in live_runners():
        share = shares.get(r["id"], 0)
        hosted = rpname in (r["info"].get("pools") or {})
        try:
            if share:
                rrequest(r["id"], "PUT", f"/pools/{rpname}", json={"count": share, "spec": runner_pool_spec(spec)},
                         timeout=1800)
            elif hosted:
                rrequest(r["id"], "DELETE", f"/pools/{rpname}", timeout=300)
        except HTTPException as e:
            print(f"[api] pool {rpname} on {r['id']}: {e.detail}", flush=True)
    return shares


def pool_dict(row):
    rpname = runner_pool_name(row["org_id"], row["name"])
    available = {r["id"]: (r["info"].get("pools") or {}).get(rpname, 0) for r in live_runners()
                 if rpname in (r["info"].get("pools") or {})}
    return {"name": row["name"], "count": row["count"], "spec": json.loads(row["spec"]), "available": available,
            "updated_at": row["updated_at"]}


@app.put("/v1/pools/{name}")
def put_pool(name: str, req: PoolReq, p: Principal = Depends(need("pools:write"))):
    if not POOL_NAME.match(name):
        raise HTTPException(422, "invalid pool name")
    image = resolve_image(p.org, req.image) if req.image else None
    needs = ["pools"] + (["domain_egress"] if req.network_allow_domains else [])
    if not any(all(runner_supports(r["caps"], n) for n in needs) for r in live_runners()) and req.count:
        raise HTTPException(503, f"no live runner supports {', '.join(needs)}")
    spec = pool_spec(req.model_dump(), image["id"] if image else None)
    t = now()
    with db.tx(immediate=True) as c:
        lock_org(c, p.org)
        c.execute("DELETE FROM pools WHERE org_id=? AND name=?", (p.org, name))
        check_quota(c, p.org, req.cpu * req.count, req.memory * req.count, req.disk * req.count, req.count)
        c.execute("INSERT INTO pools(org_id,name,count,spec,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                  (p.org, name, req.count, json.dumps(spec), t, t))
    background.submit(distribute_pool, p.org, name)
    return pool_dict(db.one("SELECT * FROM pools WHERE org_id=? AND name=?", (p.org, name)))


@app.get("/v1/pools")
def list_pools(p: Principal = Depends(need("environments:read"))):
    return [pool_dict(r) for r in db.all("SELECT * FROM pools WHERE org_id=? ORDER BY name", (p.org,))]


@app.delete("/v1/pools/{name}")
def delete_pool(name: str, p: Principal = Depends(need("pools:write"))):
    row = db.one("SELECT * FROM pools WHERE org_id=? AND name=?", (p.org, name))
    if not row:
        raise HTTPException(404, "pool not found")
    with db.tx() as c:
        c.execute("DELETE FROM pools WHERE org_id=? AND name=?", (p.org, name))
    background.submit(distribute_pool, p.org, name)
    return {"name": name, "state": "deleted"}


# ====================================================================== identity & capabilities
@app.get("/v1/me")
def me(p: Principal = Depends(principal)):
    return p.public()


@app.get("/v1/capabilities")
def capabilities(p: Principal = Depends(principal)):
    return [r["info"] for r in live_runners()]


# ====================================================================== platform endpoints
@app.get("/health")
def health():
    runners = db.one("SELECT count(*) n FROM runners WHERE last_seen>?", (now() - config.RUNNER_TIMEOUT,))["n"]
    return {"status": "ok", "live_runners": runners}


@app.get("/ready")
def ready():
    return {"status": "ready", "schema_version": db.schema_version()}


@app.get("/metrics", response_class=PlainTextResponse)
def metrics(authorization: str = Header("")):
    if config.METRICS_TOKEN and authorization != f"Bearer {config.METRICS_TOKEN}":
        raise HTTPException(401, "invalid metrics token")
    lines = [
        "# HELP meld_sandbox_runners_live Runners with a recent heartbeat.",
        "# TYPE meld_sandbox_runners_live gauge",
        f"meld_sandbox_runners_live {db.one('SELECT count(*) n FROM runners WHERE last_seen>?', (now() - config.RUNNER_TIMEOUT,))['n']}",
        "# HELP meld_sandbox_environments Environments by observed state.",
        "# TYPE meld_sandbox_environments gauge",
    ]
    for row in db.all("SELECT observed_state,count(*) n FROM environments WHERE deleted_at IS NULL GROUP BY observed_state"):
        state = str(row["observed_state"]).replace('\\', '\\\\').replace('"', '\\"')
        lines.append(f'meld_sandbox_environments{{state="{state}"}} {row["n"]}')
    lines += ["# HELP meld_sandbox_images Image versions by build state.", "# TYPE meld_sandbox_images gauge"]
    for row in db.all("SELECT state,count(*) n FROM images WHERE deleted_at IS NULL GROUP BY state"):
        lines.append(f'meld_sandbox_images{{state="{row["state"]}"}} {row["n"]}')
    counters = [("reconcile_runs_total", "runs", "Reconciliation loop executions.", "counter"),
                ("reconcile_errors_total", "errors", "Reconciliation loop errors.", "counter"),
                ("reconcile_actions_total", "actions", "Corrective runner actions issued by the reconciler.", "counter"),
                ("reconcile_full_resyncs_total", "full_resyncs", "Full runner inventory resynchronizations.", "counter"),
                ("reconcile_orphans_deleted_total", "orphans_deleted", "Runner sandboxes without metadata removed.", "counter")]
    for metric, key, help_, kind in counters:
        lines += [f"# HELP meld_sandbox_{metric} {help_}", f"# TYPE meld_sandbox_{metric} {kind}",
                  f"meld_sandbox_{metric} {reconcile_metrics[key]}"]
    lines.extend([
        "# HELP meld_sandbox_reconcile_last_duration_seconds Last reconciliation duration.",
        "# TYPE meld_sandbox_reconcile_last_duration_seconds gauge",
        f'meld_sandbox_reconcile_last_duration_seconds {reconcile_metrics["last_duration"]:.6f}',
        "# HELP meld_sandbox_reconcile_last_success_unixtime Last successful reconciliation time.",
        "# TYPE meld_sandbox_reconcile_last_success_unixtime gauge",
        f'meld_sandbox_reconcile_last_success_unixtime {reconcile_metrics["last_success"]:.6f}',
    ])
    return "\n".join(lines) + "\n"


@app.post("/internal/runners/heartbeat", dependencies=[Depends(runner_auth)])
def heartbeat(payload: dict):
    rid, url = payload.get("id"), payload.get("url")
    if not rid or not url:
        raise HTTPException(400, "id and url required")
    known = db.one("SELECT last_seen FROM runners WHERE id=?", (rid,))
    db.execute("""INSERT INTO runners(id,url,last_seen,info) VALUES(?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET url=excluded.url,last_seen=excluded.last_seen,info=excluded.info""",
               (rid, url.rstrip("/"), now(), json.dumps(payload)))
    if not known or known["last_seen"] < now() - config.RUNNER_TIMEOUT:
        reconcile_wake.set()  # a (re)joined runner gets a full resync right away
    return {"ok": True}


# ====================================================================== reconciliation
class Reconciler:
    """Converges desired and observed state from runner event streams.

    Each tick pulls `/events` from every live runner (one request per runner) and falls back to a
    full `/sandboxes` inventory when a runner restarted, its event ring was truncated, or the
    periodic resync interval elapsed. Only environments that changed, drifted, are still being
    created, or have lifecycle policies are examined, and corrective actions run in parallel.
    """

    def __init__(self):
        self.cursors: dict = {}     # runner id -> (epoch, seq)
        self.last_full: dict = {}   # runner id -> monotonic time of last full inventory
        self.orphans: dict = {}     # sandbox id -> first time seen without metadata
        self.pool_runners = None

    def poll_runner(self, r):
        """Return (statuses by id or None, {changed id: last state}, full inventory?) for one runner."""
        rid = r["id"]
        epoch, seq = self.cursors.get(rid, (None, 0))
        full = time.monotonic() - self.last_full.get(rid, 0) > config.FULL_RESYNC_INTERVAL
        changed = {}
        if r["caps"].get("events") and not full:
            try:
                ev = rrequest(rid, "GET", "/events", params={"since": seq}, timeout=10)
            except HTTPException:
                return None, {}, False
            if isinstance(ev, dict) and ev.get("epoch") == epoch and not ev.get("truncated"):
                self.cursors[rid] = (epoch, ev["seq"])
                for e in ev.get("events", []):
                    if e.get("type") == "state":
                        changed[e["sandbox_id"]] = e.get("state")
                return {}, changed, False
            if isinstance(ev, dict):
                self.cursors[rid] = (ev.get("epoch"), ev.get("seq", 0))
            full = True
        if not r["caps"].get("events"):
            full = True
        try:
            statuses = rrequest(rid, "GET", "/sandboxes", timeout=60)
        except HTTPException:
            return None, {}, False
        self.last_full[rid] = time.monotonic()
        reconcile_metrics["full_resyncs"] += 1
        return {s["id"]: s for s in statuses}, {}, True

    def run_once(self):
        runners = live_runners()
        inventories, changed, full_runners = {}, {}, set()
        polled = list(workers.map(lambda r: (r["id"], self.poll_runner(r)), runners))
        for rid, (statuses, ids, full) in polled:
            if statuses is None:
                continue
            inventories[rid] = statuses
            changed |= ids
            if full:
                full_runners.add(rid)
        rows = db.all("SELECT * FROM environments WHERE deleted_at IS NULL")
        known = {row["id"] for row in rows}
        work = []
        for row in rows:
            if row["id"] in inflight:
                continue
            rid = row["runner_id"]
            if rid not in inventories:
                continue  # runner unavailable: keep last observation until it returns
            if (rid in full_runners or row["id"] in changed or row["desired_state"] != row["observed_state"]
                    or row["observed_state"] == "creating"
                    or (row["idle_timeout"] and row["observed_state"] == "running")):
                # A full inventory is authoritative: a missing id means the runner has no sandbox.
                status = inventories[rid].get(row["id"]) if rid in full_runners else UNSET
                event_state = changed.get(row["id"])
                if status is UNSET and event_state:
                    if (event_state == row["observed_state"] == row["desired_state"]
                            and not row["idle_timeout"]):
                        continue  # the event confirms what we already recorded
                    if event_state == "absent":
                        status = None
                    elif event_state != "archived":  # archive size needs a full status read
                        status = {"id": row["id"], "state": event_state}
                if (status is not UNSET and status is not None and rid in full_runners
                        and row["id"] not in changed and status.get("state") == row["observed_state"]
                        and row["desired_state"] == row["observed_state"] and not row["idle_timeout"]):
                    continue  # nothing to do; avoids a write per environment on every resync
                work.append((row, status))
        futures = [workers.submit(self.converge, row, status) for row, status in work]
        for f in futures:
            try:
                f.result()
            except Exception as e:  # noqa: BLE001 - one environment must not stop the loop
                reconcile_metrics["errors"] += 1
                print(f"[api] reconcile error: {e!r}", flush=True)
        self.collect_orphans(inventories, full_runners, known)
        self.poll_images()
        self.rebalance_pools(runners)

    def converge(self, row, status):
        eid, rid = row["id"], row["runner_id"]
        with inflight_lock:
            if eid in inflight:
                return
            inflight.add(eid)
        try:
            if status is UNSET:
                try:
                    status = rrequest(rid, "GET", f"/sandboxes/{eid}", timeout=10)
                except HTTPException as e:
                    if e.status_code != 404:
                        return
                    status = None
            if status is None:  # runner has no such sandbox
                if row["desired_state"] == "deleted":
                    mark_deleted(eid)
                    return
                if row["observed_state"] == "creating" and now() - row["created_at"] < 30:
                    return  # a provisioning request may still be in flight on another replica
                # A create response may have been lost, or the runner may have cleaned a
                # partial create. Re-issue the same identity and complete it idempotently.
                try:
                    status = rrequest(rid, "PUT", f"/sandboxes/{eid}", json=runner_spec(row), timeout=900)
                    reconcile_metrics["actions"] += 1
                except HTTPException as create_error:
                    db.execute("UPDATE environments SET error=?,updated_at=? WHERE id=?",
                               (str(create_error.detail), now(), eid))
                    return
            set_observed(eid, status, row=row)
            row = db.one("SELECT * FROM environments WHERE id=?", (eid,))
            desired, actual = row["desired_state"], status["state"]
            if desired == "deleted":
                rrequest(rid, "DELETE", f"/sandboxes/{eid}")
                reconcile_metrics["actions"] += 1
                mark_deleted(eid)
                return
            if desired != actual:
                action = {"running": "start", "stopped": "stop", "paused": "pause", "archived": "archive"}.get(desired)
                if action:
                    result = rrequest(rid, "POST", f"/sandboxes/{eid}/actions/{action}", timeout=180)
                    reconcile_metrics["actions"] += 1
                    set_observed(eid, result)
            # lifecycle policy only moves running -> stopped/archive after inactivity
            fresh = db.one("SELECT * FROM environments WHERE id=?", (eid,))
            last = max(fresh["last_activity"], activity.get(eid, 0))
            if fresh["observed_state"] == "running" and fresh["idle_timeout"] and now() - last > fresh["idle_timeout"]:
                target, action = ("archived", "archive") if fresh["auto_archive"] else ("stopped", "stop")
                db.execute("UPDATE environments SET desired_state=? WHERE id=?", (target, eid))
                result = rrequest(rid, "POST", f"/sandboxes/{eid}/actions/{action}", timeout=180)
                reconcile_metrics["actions"] += 1
                set_observed(eid, result)
        finally:
            with inflight_lock:
                inflight.discard(eid)

    def collect_orphans(self, inventories, full_runners, known):
        """Delete runner sandboxes that have no live metadata (e.g. a lost pool acquisition)."""
        t = time.monotonic()
        seen = set()
        for rid in full_runners:
            for sid, status in inventories[rid].items():
                if not ENV_ID.match(sid) or status.get("pool") or sid in known or sid in inflight:
                    continue
                seen.add((rid, sid))
                first = self.orphans.setdefault((rid, sid), t)
                if t - first > config.ORPHAN_GRACE:
                    # Re-check: the row may have been inserted after the inventory snapshot.
                    if db.one("SELECT 1 FROM environments WHERE id=? AND deleted_at IS NULL", (sid,)):
                        continue
                    try:
                        rrequest(rid, "DELETE", f"/sandboxes/{sid}")
                        reconcile_metrics["orphans_deleted"] += 1
                        print(f"[api] deleted orphan sandbox {sid} on {rid}", flush=True)
                    except HTTPException:
                        pass
        # Forget candidates only for runners whose complete inventory was just inspected.
        for key in list(self.orphans):
            if key[0] in full_runners and key not in seen:
                self.orphans.pop(key, None)

    def poll_images(self):
        for img in db.all("SELECT * FROM images WHERE state='building' AND deleted_at IS NULL"):
            try:
                status = rrequest(img["runner_id"], "GET", f"/images/{img['id']}", timeout=10)
            except HTTPException as e:
                if e.status_code == 404:
                    db.execute("UPDATE images SET state='failed',error=? WHERE id=?",
                               ("runner lost the build", img["id"]))
                continue
            if status.get("state") in ("ready", "failed"):
                db.execute("UPDATE images SET state=?,size=?,digest=?,config=?,error=?,ready_at=? WHERE id=?",
                           (status["state"], status.get("size"), status.get("digest"),
                            json.dumps(status.get("config")) if status.get("config") is not None else None,
                            status.get("error"), now() if status["state"] == "ready" else None, img["id"]))

    def rebalance_pools(self, runners):
        signature = tuple(sorted(r["id"] for r in runners if r["caps"].get("pools")))
        if signature == self.pool_runners:
            return
        self.pool_runners = signature
        for pool in db.all("SELECT org_id,name FROM pools"):
            background.submit(distribute_pool, pool["org_id"], pool["name"])


reconciler = Reconciler()


def reconcile_once():
    reconciler.run_once()


def reconcile_loop():
    while not stop_event.is_set():
        reconcile_wake.wait(config.RECONCILE_INTERVAL)
        reconcile_wake.clear()
        try:
            if db.acquire_reconciler_leadership():
                started = time.monotonic()
                reconcile_once()
                reconcile_metrics["runs"] += 1
                reconcile_metrics["last_duration"] = time.monotonic() - started
                reconcile_metrics["last_success"] = now()
        except Exception as e:
            reconcile_metrics["errors"] += 1
            print(f"[api] reconcile error: {e!r}", flush=True)


def flush_loop():
    """Batch hot-path writes: environment activity."""
    while not stop_event.wait(2):
        try:
            for eid, at in list(activity.items()):
                if activity.get(eid) == at:
                    activity.pop(eid, None)
                db.execute("UPDATE environments SET last_activity=? WHERE id=? AND last_activity<?", (at, eid, at))
        except Exception as e:  # noqa: BLE001
            print(f"[api] flush error: {e!r}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=3000)
    args = ap.parse_args()
    backend = "postgresql" if config.DATABASE_URL else str(config.DB_PATH)
    print(f"[api] listening on {args.host}:{args.port}, db={backend}", flush=True)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__": main()
