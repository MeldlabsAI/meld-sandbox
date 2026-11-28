# Configuration Reference

All control-plane and runner settings are read from environment variables and also support `<NAME>_FILE` for loading secrets from files.

| Variable | Default | Description |
|---|---|---|
| `MELD_SANDBOX_DATA` | `/var/lib/meld-sandbox` | Base directory for SQLite database, runtime state, and local object storage. |
| `MELD_SANDBOX_DATABASE_URL` | *(SQLite in `DATA_DIR/api.db`)* | Optional PostgreSQL connection URL (`postgresql://user:pass@host:5432/db`). |
| `MELD_SANDBOX_API_KEY` | `dev-key` | Single static Bearer token for authenticating API/SDK/CLI requests. |
| `MELD_SANDBOX_API_KEYS` | `dev-key:default` | Comma-separated `key:org` pairs for multi-workspace static key setups. |
| `MELD_SANDBOX_RUNNER_TOKEN` | `dev-runner-token` | Shared secret authenticating internal control-plane ↔ runner traffic. |
| `MELD_SANDBOX_RUNNER_ID` | `runner-1` | Identifier advertised by the runner in heartbeats. |
| `MELD_SANDBOX_SECRETS_KEY` | *(auto-generated in `DATA_DIR`)* | Base64-encoded 32-byte key for AES-256-GCM secret encryption and preview tokens. |
| `MELD_SANDBOX_PUBLIC_URL` | Request base URL | External control-plane URL used when constructing path-based preview links. |
| `MELD_SANDBOX_PREVIEW_DOMAIN` | *(unset)* | Optional wildcard domain (`<port>-<env_hex>.<domain>`) for host-based previews. |
| `MELD_SANDBOX_QUOTA_CPU` | `64` | Maximum concurrent vCPUs per workspace. |
| `MELD_SANDBOX_QUOTA_MEMORY` | `128` | Maximum concurrent RAM (GiB) per workspace. |
| `MELD_SANDBOX_QUOTA_DISK` | `500` | Maximum concurrent disk (GiB) per workspace. |
| `MELD_SANDBOX_QUOTA_SANDBOXES` | `200` | Maximum concurrent active sandboxes per workspace. |
| `MELD_SANDBOX_RUNNER_TIMEOUT` | `10` | Seconds before a runner heartbeat is considered expired. |
| `MELD_SANDBOX_RECONCILE_INTERVAL` | `2` | Seconds between background state reconciliation passes. |
| `MELD_SANDBOX_FULL_RESYNC_INTERVAL` | `30` | Seconds between full runner `/sandboxes` inventory checks. |
| `MELD_SANDBOX_ORPHAN_GRACE` | `60` | Seconds before an unreferenced runner sandbox is garbage-collected. |

## Customizing the Firecracker Compose Port

When port `3000` is already in use on the host:

```bash
MELD_SANDBOX_API_PORT=3400 docker compose -f compose.firecracker.yml up --build
```
