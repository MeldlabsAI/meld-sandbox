# Meld Sandbox REST API

Base path `/v1`. Requests and responses are JSON unless noted. Interactive OpenAPI documentation is served at `/docs`.

## Authentication

Every request sends `Authorization: Bearer <api_key>`. API keys are configured via `MELD_SANDBOX_API_KEY` or `MELD_SANDBOX_API_KEYS` (`key:org` comma-separated pairs, defaulting to `dev-key:default` for local development).

`GET /v1/me` returns `{"org_id", "auth": "api_key", "scopes": [...]}`.

## Environments

### Create

`POST /v1/environments` — optional `Idempotency-Key` header.

```json
{
  "name": "agent-workspace",
  "cpu": 1, "memory": 1, "disk": 2,
  "image": "python-ml",
  "snapshot": null,
  "fork_from": null,
  "env": {"MODE": "eval"},
  "labels": {"run": "exp-17", "team": "rl"},
  "secrets": [{"name": "OPENAI_KEY", "path": "/run/secrets/openai"}],
  "volumes": [{"volume": "datasets", "path": "/data", "read_only": true}],
  "network_block_all": false,
  "network_allow_cidrs": [],
  "network_allow_domains": ["pypi.org", "*.pythonhosted.org"],
  "network_allow_ports": [443],
  "start": true,
  "idle_timeout": 900,
  "auto_archive": false,
  "wait": true
}
```

- `image` is `name` (latest ready version) or `name:version`. `image`, `snapshot` and `fork_from` are mutually exclusive.
- Secrets are written as files (mode `0400`, default path `/run/secrets/<name>`) on a guest tmpfs after every start. They are never placed in environment variables, the runner spec, or cold snapshots. Hot snapshots capture guest memory and therefore include them.
- `wait=false` returns `202` immediately with `observed_state: "creating"`; poll `GET /v1/environments/{id}`. A failed asynchronous create ends with `observed_state: "failed"` and `error`.
- When an organization pool matches the request (same resources, image and network policy, no `env`, snapshot, fork or volumes), the environment is allocated from a paused warm VM and the response has `"pooled": true`. Labels and secrets do not prevent a pool hit.

The response is an environment object:

```json
{"id": "env_...", "name": "agent-workspace", "runner_id": "runner-1",
 "desired_state": "running", "observed_state": "running",
 "cpu": 1, "memory": 1.0, "disk": 2.0, "image": "python-ml:3", "image_id": "img_...",
 "layers": [], "labels": {"run": "exp-17"}, "secrets": ["OPENAI_KEY"],
 "volumes": [{"volume": "datasets", "volume_id": "vol_...", "path": "/data", "read_only": true}],
 "network_block_all": false, "network_allow_cidrs": [], "network_allow_domains": ["pypi.org"],
 "network_allow_ports": [443], "idle_timeout": 900, "auto_archive": false, "fork_from": null,
 "pooled": false, "created_at": 1793000000.0, "updated_at": 1793000000.2,
 "last_activity": 1793000000.0, "error": null,
 "capabilities": {"pause": true, "hot_snapshot": true, "fork_processes": false, "cold_snapshot": true, "archive": true}}
```

### Read, update, delete

| Request | Notes |
|---|---|
| `GET /v1/environments?label=k=v&label=k2=v2&state=running&limit=100&cursor=...` | All label filters must match. Returns a JSON list. When more results exist, the `X-Next-Cursor` response header holds the cursor for the next page. |
| `GET /v1/environments/{id}` | Also returns environments that failed during asynchronous creation. |
| `PATCH /v1/environments/{id}` `{"labels"?, "idle_timeout"?, "auto_archive"?}` | `labels` replaces the whole map. |
| `POST /v1/environments/{id}/actions/{start,stop,pause,resume,archive,restore-hot}` | |
| `DELETE /v1/environments/{id}` | |
| `DELETE /v1/environments?label=k=v` | Bulk delete; at least one label filter is required. Returns `{"deleted": [ids], "pending": [ids]}`; pending ids are marked for deletion and finished by the reconciler when their runner is unreachable. |
| `GET /v1/environments/{id}/logs?offset=0&follow=false` | Guest console/init log, `text/plain`; `follow=true` streams. |
| `WS /v1/environments/{id}/pty` | Interactive terminal. |
| `WS /preview/{token}/tcp` | Binary WebSocket to the preview's guest-loopback TCP port (Firecracker). Used by noVNC. The signed token is the credential; expiry, revocation and environment state are checked throughout the connection. |

### Batch and fork

| Request | Notes |
|---|---|
| `POST /v1/environments/batch` `{"count": 1..100, ...create fields}` | `202 {"batch", "environments": [...]}`. Always asynchronous; every environment receives the same labels plus `batch=<batch id>`, and names get a `-<index>` suffix. Quota and creation rate cover the whole batch or nothing. Volumes can only be mounted read-only. |
| `POST /v1/environments/{id}/forks` `{"count": 1..50, "name"?, "labels"?}` | `201 {"environments": [...], "errors": [...]}`. Filesystem forks on the source runner; processes are not cloned. Forks inherit the source's labels (plus `fork_of=<id>`), secrets and network policy. |

### Snapshots

| Request | Notes |
|---|---|
| `POST /v1/environments/{id}/snapshots` `{"name"}` | Cold filesystem snapshot. |
| `POST /v1/environments/{id}/hot-snapshots` `{"name"?}` | Memory + disk snapshot; restore with `actions/restore-hot`. |
| `GET /v1/snapshots`, `DELETE /v1/snapshots/{id}` | |

### Toolbox

`ANY /v1/environments/{id}/toolbox/{path}` is proxied to the guest toolbox with streaming bodies. Paths: `process/execute`, `process/code_run`, `process/commands` (`GET`, `POST`), `process/commands/{cid}` (`GET`, `DELETE`), `process/commands/{cid}/logs?offset=&follow=`, `files?path=`, `files/info?path=`, `files/download?path=`, `files/upload?path=&mode=`, `files/folder?path=&mode=`, `files/move?source=&destination=`, `proxy/{port}/{path}`.

### Preview links

Preview links let a browser open an HTTP service in the sandbox without the API key.

| Request | Notes |
|---|---|
| `POST /v1/environments/{id}/previews` `{"port", "expires_in"?: 3600, "public"?: false}` | `201 {"id", "port", "url", "token", "expires_at", "public"}`. `expires_in` is at most 7 days. |
| `GET /v1/environments/{id}/previews` | Active links (tokens omitted). |
| `DELETE /v1/environments/{id}/previews/{preview_id}` | Revokes immediately. |

With `MELD_SANDBOX_PREVIEW_DOMAIN=preview.example.com` (wildcard DNS and TLS pointing at the API), URLs look like `https://8080-<env hex>.preview.example.com/?meld_preview_token=...`. The first request exchanges the token for an HttpOnly cookie scoped to that host, so absolute asset paths keep working. Without a preview domain, URLs use `MELD_SANDBOX_PUBLIC_URL` and a path prefix: `https://api.example.com/preview/<token>/`. A `public` link needs no token once created, and revoking it closes access. Requests are counted as environment activity. WebSocket upgrades are not proxied on preview links yet.

## Images

| Request | Notes |
|---|---|
| `POST /v1/images` | `202` with an image version object. Body below. |
| `GET /v1/images` | Every version, newest first. |
| `GET /v1/images/{name}` | Versions of one image. |
| `GET /v1/images/{name}/{version}` | `{"id", "name", "version", "state": "building"\|"ready"\|"failed", "source", "steps", "size", "digest", "error", "config", "runner_id", "created_at"}` |
| `GET /v1/images/{name}/{version}/logs` | Build log. |
| `DELETE /v1/images/{name}/{version}` | `409` while an environment or pool uses it. |

```json
{"name": "python-ml", "base": "python:3.12-slim",
 "steps": [{"env": {"PIP_NO_CACHE_DIR": "1"}}, {"workdir": "/app"}, {"run": "pip install numpy pandas"}],
 "registry_auth": {"username": "u", "password": "token"}, "disk": 8}
```

Instead of `base`/`steps`, `dockerfile` accepts the declarative subset `FROM`, `RUN`, `ENV`, `WORKDIR`, `ARG` (with defaults), `LABEL`, `CMD`, `ENTRYPOINT` and `USER`, plus comments and line continuations. `COPY`/`ADD` are rejected; upload files after creation or bake them in with `RUN`. Each `POST` with an existing name creates the next version. Registry credentials are used for the build only and are not stored. Images require a Firecracker runner.

## Volumes

| Request | Notes |
|---|---|
| `POST /v1/volumes` `{"name", "size": GiB}` | `201 {"id", "name", "size", "runner_id", "created_at"}` |
| `GET /v1/volumes`, `GET /v1/volumes/{name}` | The single-volume response includes `attachments: [{"environment_id", "path", "read_only"}]`. |
| `DELETE /v1/volumes/{name}` | `409` while attached to a live environment. |

A volume can have one read-write attachment and any number of read-only attachments. Read-only attachments see the volume as it was when their VM started. Without object storage a volume stays on the runner where it was created, and environments that mount it are scheduled there.

## Secrets

| Request | Notes |
|---|---|
| `PUT /v1/secrets/{name}` `{"value"}` | Name pattern `[A-Za-z_][A-Za-z0-9_.-]{0,127}`. Stored encrypted (AES-256-GCM) with `MELD_SANDBOX_SECRETS_KEY`. |
| `GET /v1/secrets` | `[{"name", "created_at", "updated_at"}]`; values are never returned. |
| `DELETE /v1/secrets/{name}` | Running environments keep the file they already received. |

## Warm pools

| Request | Notes |
|---|---|
| `PUT /v1/pools/{name}` `{"count", "cpu", "memory", "disk", "image"?, "network_block_all"?, "network_allow_cidrs"?, "network_allow_domains"?, "network_allow_ports"?}` | Spreads `count` paused VMs across pool-capable runners. Pool members count toward the quota. |
| `GET /v1/pools` | `[{"name", "count", "spec", "available": {runner_id: n}, "updated_at"}]` |
| `DELETE /v1/pools/{name}` | |

## System & Health

| Request | Notes |
|---|---|
| `GET /v1/capabilities` | Live runner capabilities. |
| `GET /health` | Control plane status and live runner count. |
| `GET /ready` | Database readiness and schema version. |
| `GET /metrics` | Prometheus metrics. |
