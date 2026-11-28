# Command-Line Interface (CLI)

Installing `meld-sandbox` exposes the `meld-sandbox` CLI.

```bash
pip install -e .
export MELD_SANDBOX_URL=http://127.0.0.1:3000
export MELD_SANDBOX_API_KEY=dev-key
```

## Common Commands

```bash
# Create an isolated sandbox
meld-sandbox create --name personal-ws --cpu 1 --memory 1 --disk 4 --label user=alice

# List active sandboxes
meld-sandbox list --label user=alice

# Run commands and transfer files
meld-sandbox exec ENVIRONMENT_ID uname -a
meld-sandbox upload ENVIRONMENT_ID ./local.py /root/remote.py
meld-sandbox download ENVIRONMENT_ID /root/output.json ./output.json

# Lifecycle, snapshots, forks, and browser previews
meld-sandbox pause ENVIRONMENT_ID
meld-sandbox resume ENVIRONMENT_ID
meld-sandbox snapshot ENVIRONMENT_ID clean-state
meld-sandbox fork ENVIRONMENT_ID --count 3 --label branch=candidate
meld-sandbox preview ENVIRONMENT_ID 8080 --expires-in 3600

# Bulk cleanup
meld-sandbox delete-by-label user=alice
```

## Command Groups

| Command Group | Subcommands | Description |
|---|---|---|
| Environment Lifecycle | `create`, `batch`, `list`, `get`, `start`, `stop`, `pause`, `resume`, `archive`, `delete`, `delete-by-label`, `label` | Provision, inspect, transition, and clean up sandboxes |
| Guest Operations | `exec`, `logs [-f]`, `upload`, `download`, `preview` | Run commands, stream console logs, copy files, and create preview links |
| Checkpoints & Branching | `snapshot`, `fork` | Save cold filesystem checkpoints or fork running sandboxes |
| Images | `image build`, `image list`, `image logs`, `image delete` | Build and manage custom OCI / Dockerfile sandbox images |
| Storage & Secrets | `volume create\|list\|delete`, `secret set\|list\|delete` | Manage persistent volumes and encrypted secrets |
| Warm Pools | `pool set\|list\|delete` | Maintain pre-warmed paused VMs for near-instant acquisition |
| Account | `me` | Show the active workspace and scopes |
