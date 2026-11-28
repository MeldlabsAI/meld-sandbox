# Runner API (internal)

The control plane talks to every execution node through this HTTP contract. Two implementations exist: the Rust Firecracker runner (`rust/crates/meld-sandbox-runner`) and the Python namespace runner (`meldsandbox/runner.py`, trusted development only). Every request carries `Authorization: Bearer <runner token>`; tenants never reach this API.

Requests may carry a W3C `traceparent` header. Runners propagate it to the guest toolbox and attach it to their own spans.

## Capabilities

`GET /info` and the heartbeat body (`POST {api}/internal/runners/heartbeat`, every 2 s) share this shape:

```json
{
  "id": "runner-1",
  "url": "http://10.0.0.5:3003",
  "capabilities": {
    "backend": "firecracker",
    "isolation": "microvm",
    "pause": true,
    "hot_snapshot": true,
    "jailer": true,
    "pools": true,
    "images": true,
    "volumes": "block",
    "domain_egress": true,
    "events": true,
    "object_storage": "s3",
    "templates": true,
    "cow_disks": true
  },
  "capacity": {"cpu": 64, "memory": 125.0},
  "allocated": {"cpu": 6, "memory": 12.0, "disk": 40.0},
  "sandboxes": 12,
  "running": 3,
  "images": ["img_4f0c..."],
  "volumes": ["vol_91ab..."],
  "pools": {"org-default.python": 4}
}
```

`allocated` counts running and paused sandboxes, including idle warm-pool members. The namespace runner reports `pools: false`, `images: false`, `volumes: "directory"`, `domain_egress: false` and `object_storage: "local"`.

## Sandbox spec

`PUT /sandboxes/{id}` creates a stopped sandbox and is idempotent for an existing id.

```json
{
  "layers": ["snap_..."],
  "cpu": 1, "memory": 1.0, "disk": 2.0,
  "env": {"KEY": "value"},
  "image": "img_4f0c...",
  "network_block_all": false,
  "network_allow_cidrs": ["10.0.0.0/8"],
  "network_allow_ports": [443],
  "network_allow_domains": ["pypi.org", "*.pythonhosted.org"],
  "volumes": [{"id": "vol_91ab...", "path": "/data", "read_only": true, "size": 10.0}],
  "copy_from": null,
  "backend": null
}
```

- `image` selects a built runner image instead of the default root filesystem. A runner that has neither a local copy nor an object-storage copy returns `409`.
- Networking: each networked VM runs in its own network namespace with the same guest address (`169.254.200.2`, gateway `.1`) behind NAT; other VMs' links, link-local space (cloud metadata) and the runner host itself are unreachable from guests.
- Egress: `network_block_all` creates no network device. Otherwise, any non-empty `network_allow_cidrs` or `network_allow_domains` switches the VM to default-deny. Domain patterns are exact names or a leading `*.` wildcard. The runner answers guest DNS itself, refuses names outside the policy, and admits resolved IPv4 addresses before it returns the answer. `network_allow_ports` restricts TCP and UDP destination ports for both CIDR and domain rules.
- Volumes: a read-write mount attaches the volume itself and is exclusive on the node. A read-only mount attaches a point-in-time reflink clone taken at VM start, so many readers can share a dataset while a single writer updates it. The namespace runner bind-mounts a host directory, so size is not enforced there.

Status (`GET /sandboxes/{id}`, `GET /sandboxes` and every lifecycle response):

```json
{"id": "env_...", "state": "running", "backend": "firecracker", "init_pid": 123,
 "cpu": 1, "memory": 1.0, "disk": 2.0, "disk_used": 104857600, "rss": 73400320,
 "layers": [], "network_block_all": false, "archive_bytes": null,
 "image": "img_...", "pool": null}
```

With `cow_disks`, root disks are copy-on-write overlays over shared bases, so `disk_used` counts only the sandbox's own written blocks. `last_start` reports how the most recent start ran: `{"mode": "template"|"cold", "ms", "fallback", "phases": [[name, ms], …]}`; `fallback` explains why a template restore was not used when one could have been (e.g. `template not built yet`). `pool` is set while a sandbox is an unacquired warm-pool member; the control plane ignores such entries when reconciling. Listed `env_<16 hex>` sandboxes that have no control-plane record and no `pool` are deleted after a 60 s grace period, so internal sandboxes (such as image-build VMs) use ids outside that pattern.

## Lifecycle

| Request | Notes |
|---|---|
| `POST /sandboxes/{id}/actions/{start,stop,pause,resume,archive,restore-hot}` | Idempotent. `409` with `detail` on invalid transitions. |
| `POST /sandboxes/{id}/snapshot` `{"name": "snap_..."}` | Cold filesystem snapshot. Returns `{name, size, layers}`. |
| `POST /sandboxes/{id}/hot-snapshot` `{"name": "..."}` | Firecracker state + memory + matching disk. Supported with and without the jailer; the snapshot directory carries a versioned `manifest.json`. |
| `DELETE /sandboxes/{id}` | Returns `{"id", "state": "absent"}` also for unknown ids. |
| `DELETE /snapshots/{name}` | Removes the local copy. |
| `GET /sandboxes/{id}/logs?offset=0&follow=false` | Guest console / init log as `text/plain`. `follow=true` streams until the sandbox stops. |
| `GET /sandboxes/{id}/pty` | WebSocket bridged to the guest `/process/pty`. |
| `GET /sandboxes/{id}/tcp/{port}` | Firecracker-only binary WebSocket bridged over vsock to guest `/process/tcp/{port}`, which connects only to `127.0.0.1:{port}`. Requires the runner token and a live VM. Port zero is rejected. |
| `ANY /sandboxes/{id}/toolbox/{path}` | Streams request and response bodies to the guest toolbox. |

## Events

`GET /events?since=<seq>` returns changes after the given sequence number:

```json
{"epoch": "9f2c...", "seq": 1042, "truncated": false,
 "events": [{"seq": 1041, "at": 1793000000.1, "sandbox_id": "env_...", "type": "state", "state": "stopped"},
            {"seq": 1042, "at": 1793000000.4, "sandbox_id": "env_...", "type": "oom_kill", "detail": "..."}]}
```

`epoch` changes whenever the runner restarts. The runner retains a bounded ring of events; when `since` is older than the oldest retained event, `truncated` is `true`. In both cases the control plane falls back to a full `GET /sandboxes` resynchronization. State events are emitted on every persisted state change and when the runner notices that a VM or init process died.

## Template snapshots

With the jailer (capability `templates: true`), the first start of a sandbox created from an image or the default root filesystem — without snapshot layers, forks or volumes — restores a template snapshot instead of booting a kernel. Templates are keyed by base image, vCPUs, memory, whether the VM has a NIC, Firecracker version and guest kernel; the first start of a new shape cold boots and builds the template in the background. After the restore the guest toolbox applies the sandbox's hostname, environment, resolvers, wall clock and fresh host entropy, and grows the root filesystem online to the requested disk size. Any restore error falls back to a cold boot. These sandboxes receive their disk at first start, so `disk_used` is null until then.

| Request | Notes |
|---|---|
| `GET /templates` | `[{"id", "key", "disk_bytes", "bytes", "spare_disks", "created_at", "build_ms", "last_used"}]` |
| `POST /templates` `<sandbox spec>` | Builds the template for a spec ahead of time. `202 {"id", "ready"}`; `409` when the spec cannot use templates. |
| `DELETE /templates/{id}` | Running clones are unaffected. Templates of a deleted image are removed with it. |

## Warm pools

| Request | Notes |
|---|---|
| `PUT /pools/{name}` `{"count": 4, "spec": {...}}` | Sets the desired pool size. Members are created as `env_<hex>` ids so an acquired member becomes a normal sandbox without renaming. |
| `POST /pools/{name}/acquire` | Resumes one paused member, clears its `pool` field, and returns `{"pool", "sandbox": status}`. `404` when empty. Replenishment is asynchronous. |
| `GET /pools` | `{name: {"desired", "available", "spec"}}`. |
| `DELETE /pools/{name}` | Deletes unacquired members and the definition. |

## Images

Images are immutable, versioned root filesystems built on a runner and cached per node.

| Request | Notes |
|---|---|
| `POST /images/{id}/build` | Asynchronous; idempotent for an id that is building or ready. Body below. Returns `202 {"id", "state": "building"}`. |
| `GET /images/{id}` | `{"id", "state": "building"\|"ready"\|"failed", "size", "digest", "error", "config": {"env", "workdir", "entrypoint", "cmd", "user"}, "created_at"}`. `404` when this node has no record and object storage has no copy. |
| `GET /images/{id}/logs` | Build log, `text/plain`. |
| `DELETE /images/{id}?purge=false` | Removes the local cache entry; `purge=true` also removes the object-storage copy. |

```json
{
  "source": {"image": "python:3.12-slim", "auth": {"username": "u", "password": "p"}},
  "steps": [{"env": {"PIP_NO_CACHE_DIR": "1"}}, {"workdir": "/app"}, {"run": "pip install numpy"}],
  "disk": 8.0
}
```

Steps may also be `{"user": "name"}`, `{"cmd": [...]}` or `{"entrypoint": [...]}`; these only update the recorded image config, applied in order after the base OCI config.

With S3 configured, a ready image is also published as content-addressed 1 MiB chunks (`chunks/<sha256>`) plus an index (`images/{id}.index.json`); a runner with copy-on-write disks starts sandboxes of an image it does not hold from the index alone and fetches chunks as the guest reads them. An image is reported `ready` only after its upload completes.

The runner pulls the OCI image for `linux/amd64` (Docker Hub, GHCR or any registry v2 with anonymous, bearer-token or basic auth), applies layers with whiteout handling, injects the guest init and toolbox, and writes an ext4 image. `run` steps execute inside a temporary network-enabled build MicroVM. With S3 configured, ready images are uploaded under `images/{id}.ext4` and fetched on demand by other runners; the local cache is evicted least-recently-used above `MELD_SANDBOX_IMAGE_CACHE_GIB`. Without object storage, images are never evicted and the scheduler places sandboxes only on runners that report the image.

## Volumes

| Request | Notes |
|---|---|
| `PUT /volumes/{id}` `{"size": 10.0}` | Creates an ext4 volume (directory on the namespace runner). Idempotent. |
| `GET /volumes/{id}` | `{"id", "size", "used", "attached_rw": "env_..."\|null}`. |
| `DELETE /volumes/{id}?purge=false` | `409` while attached. `purge=true` also removes the object-storage copy. |

With S3 configured, a read-write holder uploads the volume on stop and other runners download the latest copy before attaching it.
