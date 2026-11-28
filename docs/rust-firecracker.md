# Rust + Firecracker execution plane

The Rust workspace replaces the per-sandbox Python hot path while retaining the existing control-plane REST contract. The full runner contract is in [runner-api.md](runner-api.md).

## Components

- `meld-sandbox-runner`: Firecracker API orchestration, optional jailer, cgroup v2, per-VM network namespaces with NAT, per-VM egress policy and DNS forwarder, streaming vsock proxy, lifecycle, archive, cold/hot snapshots, warm pools, image builds, block volumes, the `/events` change feed and optional OTLP tracing.
- `meld-sandbox-init`: guest PID 1, pseudo-filesystems, loopback/network setup (no iproute2 needed), image config (env, workdir, user), volume mounts, signal forwarding and zombie reaping.
- `meld-sandbox-toolbox`: guest service for process execution, background commands, streaming logs and files.

`meld-sandbox-init` and `meld-sandbox-toolbox` are linked fully statically (`-C target-feature=+crt-static`, built with an explicit `--target` by `scripts/firecracker-assets.sh`), so they run unchanged in glibc, musl or distroless customer images. The assets script places them in `.firecracker/bin/guest/`; the runner image installs them in `/usr/local/lib/meld-sandbox/guest` (`MELD_SANDBOX_GUEST_BIN_DIR`).
- `meld-sandbox-common`: shared wire and persistence models.

## Build and run

```bash
./scripts/firecracker-assets.sh .firecracker
docker compose -f compose.firecracker.yml up --build
```

The runner container needs KVM, TUN, host networking and cgroup v2 delegation. `firecracker-host.sh` enables forwarding/NAT and cgroup controllers. Do not expose this privileged container to untrusted users; only the authenticated control plane should reach it.

```bash
MELD_SANDBOX_URL=http://127.0.0.1:3000 MELD_SANDBOX_API_KEY=dev-key meld-sandbox create \
  --name microvm --cpu 1 --memory 0.25 --disk 2 --block-network
```

## Interactive PTY

Connect a WebSocket to `/v1/environments/{id}/pty` with the normal API bearer token. The control plane authenticates the tenant, connects to the selected Runner using its private token, and proxies binary terminal frames. The Runner performs a second WebSocket upgrade over the Firecracker UDS-vsock connection to `/process/pty`; the guest toolbox launches a login shell under `script(1)` so terminal-oriented programs receive a real pseudo-terminal. Closing any side terminates the guest process.

Runner and guest ports, vsock CIDs, sockets, and Runner credentials remain hidden from tenants. Images without `script(1)` fall back to an interactive shell on pipes (no pseudo-terminal) and say so in the first frame.

## Network namespaces

Every networked VM runs in its own network namespace (`msb<hash>`). Inside it, Firecracker attaches to a TAP device that is identical in every namespace (`tap0`, guest `169.254.200.2/30`, gateway `169.254.200.1`, fixed MAC), and NAT rewrites guest traffic onto a veth pair whose host end (`mv<hash>`) has a unique /30 from `172.30.0.0/16`. The runner allocates those /30 slots and records them in `meta.json`. Because the guest's view never depends on the VM id, a snapshot can be restored into any namespace; guest addresses are also never routable from other VMs. Firecracker joins the namespace at spawn time (the jailer's `--netns`, or `setns(2)` before exec without the jailer).

Root-namespace filtering hangs off the host-side veth:

- a FORWARD chain per VM that first rejects `172.30.0.0/16` (other VMs' links) and `169.254.0.0/16` (cloud metadata), then applies the egress policy below;
- an INPUT chain per VM that drops everything addressed to the runner host, except DNS to the policy forwarder when a domain allowlist is set.

Stop, delete and the dead-VM reaper delete the namespace (which removes `tap0` and the veth pair) and both chains. After a runner restart, link slots and DNS forwarders of surviving VMs are restored and namespaces of VMs that died meanwhile are removed. VMs started by a runner that predates namespaces keep their `meld…` TAP until they stop. Hot snapshots taken before this layout (format 1) are refused with a clear error; take a new one. Setting up the namespace adds about 66 ms to a networked VM start.

## Egress policy

`network_block_all=true` creates a VM without a network interface. Otherwise, an empty allowlist permits normal NAT egress. Supplying `network_allow_cidrs` or `network_allow_domains` changes the policy to default-deny; optional `network_allow_ports` restricts both TCP and UDP destination ports for CIDR and domain rules.

```json
{
  "network_block_all": false,
  "network_allow_cidrs": ["10.20.0.0/16"],
  "network_allow_domains": ["pypi.org", "*.pythonhosted.org"],
  "network_allow_ports": [443]
}
```

Each VM receives a dedicated iptables chain inserted ahead of host-wide forwarding rules. With domains, the guest resolver is the namespace gateway (`169.254.200.1`), which the namespace DNATs to the runner's DNS forwarder on the host end of the VM's veth. Names outside the policy are refused; for allowed names, every resolved IPv4 address is inserted as an ACCEPT rule at the top of the chain *before* the answer is returned, so the guest can never race the firewall. Internal addresses (`172.30.0.0/16`, link-local, loopback) in answers are never admitted. Admitted addresses stay allowed until the VM stops (DNS TTLs are not enforced), and an address shared by several sites (CDNs) admits all of them. The chain, its rules and the DNS listener are removed on stop, delete, and when the runner notices the VM died. The namespace development backend rejects allowlists rather than silently running with unrestricted networking.

## State semantics

- stop/start: disk preserved, memory cleared.
- pause/resume: Firecracker VM pause, memory remains resident.
- cold snapshot: reflink/copy of the ext4 disk while VM is paused briefly.
- hot snapshot: Firecracker full state + memory + matching disk (and read-only volume clones) under `objects/hot/<name>`, with a versioned `manifest.json` (format, Firecracker version, kernel SHA-256, jailer mode). Restore refuses a manifest that does not match the runner. Under the jailer, Firecracker writes state and memory inside its chroot and the runner moves them out; restore hard-links them back (falling back to a copy across filesystems). Hot snapshots are rejected while a read-write volume is attached, because the volume is not part of the snapshot.
- fork: reflink/copy of the source environment disk; no process clone.
- archive: stopped disk compressed to object storage and local disk removed.

## Template snapshots

With the jailer, a sandbox's first start restores a template instead of booting a kernel (`templates.rs`). A template is a full snapshot (state, memory, disk) of a freshly booted VM of one shape: image or default rootfs, vCPUs, memory, NIC or not, plus the Firecracker version and kernel hash. The first start of a new shape cold boots and builds the template in the background with a hidden `build_…` VM (about 4 s). Later first starts:

1. fork the template's copy-on-write disk (copy its small overlay, hard-link its base; see below), or — without copy-on-write disks — take a pre-copied spare (rename) or copy the template disk; the disk is enlarged to the requested size;
2. hard-link the snapshot state and memory into the sandbox's jail — guest memory is mapped `MAP_PRIVATE` from the shared file, so clones share its page cache;
3. build the sandbox's network namespace (identical `tap0`, guest address and gateway MAC) and spawn Firecracker in it;
4. `PUT /snapshot/load`, then `PATCH /drives/rootfs` so the guest sees the larger disk;
5. call the guest toolbox's `POST /system/reconfigure`: wall clock, host entropy (`RNDADDENTROPY`, on top of Firecracker's VMGenID reseed), hostname, resolvers, the sandbox's environment (applied to every later process), and an online ext4 grow (`EXT4_IOC_RESIZE_FS`, no tools needed in the image).

Any error falls back to a cold boot; `last_start` in the sandbox status records the mode, duration, per-phase timings and the fallback reason. Snapshot layers, forks and volumes always cold boot, and so does every later start of the same sandbox (its own disk then differs from the template). `GET/POST/DELETE /templates` list, prebuild and remove templates; deleting an image removes its templates.

Measured on a KVM host (jailer, 1 vCPU, 512 MiB, 3 GiB disk, sequential, median of 8):

| Path | Create + start | Breakdown |
|---|---:|---|
| Cold boot, plain-file disk | 1829 ms | disk copy + resize at create ≈ 950, namespace 42, spawn 50, configure 58, kernel boot to toolbox 734 |
| Cold boot, copy-on-write disk | 1053 ms | disk 4, mount + online grow 47, namespace 41, spawn 55, configure 48, kernel boot 789 |
| Template restore, copy-on-write disk | **157 ms** | disk fork 1, mount 7, namespace 39, spawn 52, snapshot load 45, toolbox 5, reconfigure 6 |
| Template restore, plain disk, spare | 154 ms | as above with a pre-copied spare |
| Template restore, plain disk, copy | 756 ms | plus 596 ms copying the 520 MiB template disk on ext4 |

With copy-on-write disks, bursts cost the same as single starts (8 concurrent template starts: all 235–238 ms). Without them, spare disks (`MELD_SANDBOX_TEMPLATE_SPARE_DISKS`, default 2 per template) are refilled in the background and a burst beyond the spares pays the copy (2 × 162 ms, 6 × ~800 ms). Templates and spares are evicted least-recently-used above `MELD_SANDBOX_TEMPLATE_CACHE_GIB` (default 20); a template stores the VM's full memory size. `MELD_SANDBOX_TEMPLATES=false` disables restores.

Clones share whatever userspace state the template captured; the template is snapshotted right after the toolbox is ready, so only init and the toolbox are running. `/proc/sys/kernel/random/boot_id` is identical across clones of one template.

## Copy-on-write disks

Root disks are copy-on-write overlays over shared, chunked bases (`cow.rs`, `disks.rs`), so creating a sandbox copies nothing. A *base* is an ext4 file — the default rootfs, an image, a cold snapshot, or a template's disk — hard-linked into each sandbox directory (deleting an image or template never breaks a sandbox), described by an index of SHA-256 hashes per 1 MiB chunk. A sandbox's writes go to a sparse overlay of the full disk size, with a bitmap of written 4 KiB blocks; partial-block writes read the base block first.

While a VM runs, its disk path is a FUSE mount whose root inode is the disk file itself (`fuse.rs`, mounted inside the jail), served by a detached `meld-sandbox-runner disk-serve` process per VM (`diskserve.rs`). Firecracker sees an ordinary file, so hot snapshots and template restores keep working; opens use direct I/O, so writes reach the overlay immediately and the host page cache holds no second copy. The disk server survives runner restarts (tested: the guest kept writing while the runner was down); it persists the bitmap every second and on unmount. `/dev/fuse` is required; `MELD_SANDBOX_COW_DISKS=false` restores plain-file disks.

- **On-demand images.** With S3, a ready image is also published as content-addressed chunks plus an index. A runner that does not hold the image starts it from the index and fetches only the chunks the guest reads, verified against their hashes and kept in `MELD_SANDBOX_CHUNK_CACHE_GIB` (default 50, least recently used first). Templates of such images are captured as overlays too, so the whole image never lands on the node.
- **Forks** of a stopped sandbox share its base and copy only its overlay; forks of running sandboxes, cold snapshots, archives and hot snapshots read the disk through its mount or flatten it offline into an ordinary file. Archived and hot-restored sandboxes continue on plain-file disks.
- **Disk usage** (`disk_used`) counts only the overlay: a fresh sandbox holds about 0.1 MiB instead of a 520 MiB copy.

Measured against an S3 gateway with SigV4 (SeaweedFS), `python:3.12-slim` image (194 MiB), runner without a local copy:

| | Lazy (index + chunks) | Eager (whole image) |
|---|---:|---:|
| Create | 7 ms | 733 ms |
| Ready | 1040 ms | 1822 ms |
| Ready + `python3 -c 'import json, sqlite3, asyncio, email, http.client'` | 1932 ms | 2185 ms |
| Data fetched | 83 MiB (1 MiB chunks; 133 MiB with 4 MiB chunks) | 194 MiB |

Guest I/O through the overlay (`dd`, 512 MiB, `O_DIRECT`): write 973 MB/s, read 2.6 GB/s, versus 826 MB/s and 1.1 GB/s on a plain file. Known limits: chunk fetches are sequential per disk (no prefetch of the boot working set yet), and a disk server that dies while its VM runs leaves the VM with I/O errors until it is restarted.

## Warm pool

```bash
curl -X PUT http://127.0.0.1:3003/pools/python \
  -H 'Authorization: Bearer dev-runner-token' -H 'Content-Type: application/json' \
  -d '{"count":4,"spec":{"cpu":1,"memory":0.5,"disk":2,"network_block_all":true}}'

curl -X POST http://127.0.0.1:3003/pools/python/acquire \
  -H 'Authorization: Bearer dev-runner-token'
```

The measured external acquire latency was 1.1–1.3 ms for a paused VM. Pool members are created with `env_<16 hex>` ids and report `"pool": "<name>"` in their status until acquired, so the control plane can adopt an acquired member as an environment without renaming and ignores unacquired ones. `GET /pools` and `DELETE /pools/{name}` list and remove pools. Pool definitions and available IDs are persisted in `pools.json`; after a Runner restart, stale VMs are removed and the desired pool size is rebuilt automatically. Acquiring a VM triggers asynchronous replenishment. Pool APIs are runner-internal; applications should not receive the runner token.

## Images

`POST /images/{id}/build` pulls an OCI image for linux/amd64, extracts its layers (whiteouts honoured, every path resolved inside the target root), and writes `/.meld-sandbox/{bin,config.json}` into a directory the runner creates itself, so nothing in the image can redirect those writes. The ext4 is sized for the content; `run` steps boot a temporary network-enabled build VM (`build_<hex>`, never listed) that grows to `disk`, run each step through the toolbox with the env/workdir in effect at that step, and stream output into `GET /images/{id}/logs`. Steps execute as root; `user`, `cmd` and `entrypoint` only update the recorded config, and `user` is applied to toolbox commands in sandboxes booted from the image. The result is shrunk with `e2fsck -fy` and `resize2fs -M`. `python:3.12-slim` with one `pip install` step builds to about 195 MiB.

With S3 configured, ready images are uploaded as `images/{id}.ext4` plus `images/{id}.json` and fetched on first use elsewhere. The local cache is kept under `MELD_SANDBOX_IMAGE_CACHE_GIB` (default 50) by evicting least-recently-used images that have an object-storage copy and no warm pool. `MELD_SANDBOX_IMAGE_MAX_GIB` (default 32) bounds the uncompressed size of a pull.

## Volumes

`PUT /volumes/{id}` creates a sparse ext4 file under `volumes/`. A read-write mount attaches the file itself (hard-linked into the jail) and is exclusive per node; a read-only mount attaches a reflink clone taken at VM start, after asking an active writer to `sync`. The guest init mounts extra drives (`/dev/vdb`…) from the `meld_sandbox.mounts_hex` boot argument; reserved guest paths (`/proc`, `/sys`, `/dev`, `/run`, `/.meld-sandbox`) are refused. With S3, stopping a read-write holder uploads the volume and bumps a version in `volumes/{id}.json`; other runners refresh their copy when the remote version is newer.

## Events, logs and tracing

`GET /events?since=<seq>` returns state changes recorded at every metadata write, plus `exit` events when a VM dies on its own; a 1 s watcher reaps such VMs and releases their network namespace, chains, DNS listener, cgroup and volume claims. `GET /sandboxes/{id}/logs?offset=&follow=true` streams the serial console, and the toolbox proxy streams both request and response bodies, so `process/commands/{id}/logs?follow=true`, large uploads and downloads pass through without buffering.

Incoming `traceparent` headers are forwarded to the guest toolbox. When `OTEL_EXPORTER_OTLP_ENDPOINT` is set, the runner exports spans for lifecycle operations, pool acquisition, toolbox proxying and image builds over OTLP/HTTP (protobuf).

## Smoke test

`scripts/firecracker-smoke.py` drives a runner directly with its token and covers lifecycle, events, pause/resume, streaming, a 96 MiB upload/download, hot snapshot and restore, pools, volumes, domain egress and an image build, then deletes everything it created:

```bash
python3 scripts/firecracker-smoke.py --url http://127.0.0.1:3003 --token "$MELD_SANDBOX_RUNNER_TOKEN"
```

Run it with and without `MELD_SANDBOX_JAILER_BIN` after execution-plane changes.

## Benchmark

Start one runner at a time on its default port, then:

```bash
python3 scripts/benchmark-startup.py --url http://127.0.0.1:3003 -n 20                        # namespace runner
python3 scripts/benchmark-startup.py --url http://127.0.0.1:3003 -n 20 --backend firecracker  # Firecracker runner
```

The measured `ready` boundary is runner action request to successful Toolbox health check. It includes namespace/VM startup and guest daemon readiness, but excludes environment creation/disk cloning, which is reported separately.
