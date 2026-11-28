# Sandbox Lifecycle, Checkpointing & SDK Recipes

## Environment Lifecycle

| Operation | Filesystem | Memory & Processes | Description |
|---|---|---|---|
| `pause` | Preserved | Preserved | Freezes the VM in memory without terminating guest processes. |
| `resume` | Preserved | Preserved | Resumes a paused sandbox immediately. |
| `stop` | Preserved | Cleared | Cleanly shuts down the guest; root disk and user files persist for later `start`. |
| `snapshot` | Copied | Not included | Creates a named cold filesystem layer usable by new sandboxes. |
| `hot-snapshot` | Copied | Included | Captures full Firecracker VM memory, CPU registers, and disk state; restore via `restore-hot`. |
| `fork` | Copied (CoW) | Not included | Branches the sandbox's current filesystem into `1..50` independent sandboxes. |
| `archive` | Compressed | Cleared | Compresses the writable disk into object storage and releases local node disk. |
| `delete` | Removed | Removed | Permanently destroys the sandbox, its network namespace, and local storage. |

External side effects are not rolled back by a VM snapshot. Agent applications remain responsible for idempotency, approval flows, and compensation.

## Performance & Architecture Details

- **Template restores**: Under the Firecracker jailer, new sandboxes restore from pre-booted template memory snapshots of matching shape (~157 ms median ready time vs. ~1.8 s cold kernel boot) or allocate in ~1–5 ms from warm pools.
- **Copy-on-write disks**: Root filesystems use sparse overlays and a per-VM FUSE block server (`disk-serve`) over shared base images or S3 chunk indexes—creating a sandbox copies zero base blocks upfront.
- **Encrypted secrets**: Secrets are stored with AES-256-GCM and mounted into a guest `tmpfs` (`0400` permissions) on start, never placed in environment variables or cold snapshots.
- **Guest toolbox**: Static Rust `meld-sandbox-init` (`PID 1`) and `meld-sandbox-toolbox` communicate over `AF_VSOCK`.

## Python SDK Recipes

### Background Commands, Streaming Logs & Preview Links

```python
proc = env.start_command("python3 -m http.server 8080 --directory /root")
for chunk in env.stream_logs(proc["id"]):
    print(chunk, end="")
    break

preview = env.create_preview(8080, expires_in=3600)
print("Preview URL:", preview["url"])
```

### Custom Images, Secrets, Volumes & Parallel Forks

```python
image = client.create_image(
    "python-ml",
    base="python:3.12-slim",
    steps=[
        {"workdir": "/workspace"},
        {"run": "pip install --no-cache-dir numpy pandas pytest"},
    ],
)
client.wait_image("python-ml", image["version"])

client.set_secret("OPENAI_API_KEY", "sk-...")
client.create_volume("shared-dataset", size=10)

base_env = client.create(
    name="agent-session",
    image="python-ml",
    secrets=[{"name": "OPENAI_API_KEY", "path": "/run/secrets/openai"}],
    volumes=[{"volume": "shared-dataset", "path": "/data", "read_only": True}],
    network_allow_domains=["api.openai.com", "pypi.org", "*.pythonhosted.org"],
    labels={"session": "task-42"},
)

branches = base_env.fork(count=4, labels={"session": "task-42", "stage": "fork"})
for branch in branches:
    print(branch.id, branch.exec("pytest -q")["exit_code"])

client.delete_by_label({"session": "task-42"})
```
