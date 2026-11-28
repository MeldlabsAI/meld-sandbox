# @meldlabs/sandbox

TypeScript SDK for [Meld Sandbox](../../README.md). It requires Node 18 or newer, has no runtime dependencies, and ships ESM with type declarations. The full REST contract is in [`docs/api.md`](../../docs/api.md).

## Install and build

```bash
cd sdk/typescript
npm ci
npm run build   # emits dist/
npm test        # builds, then runs node --test against an in-process mock API
```

## Quick start

```ts
import { MeldSandbox } from "@meldlabs/sandbox";

const client = new MeldSandbox({ baseUrl: "http://127.0.0.1:3000", apiKey: "dev-key" });

const environment = await client.create({
  name: "agent-workspace",
  cpu: 1,
  memory: 0.5,
  disk: 2,
  network_block_all: true,
  start: true,
});

const result = await environment.runCode("print('hello from Meld Sandbox')", "python");
console.log(result.stdout);

await environment.write("/root/input.txt", "sandboxed data\n");
const snapshot = await environment.snapshot("agent-checkpoint");
await environment.delete();
```

Long-running commands can be started and inspected separately:

```ts
const command = await environment.startCommand("python3 -m http.server 8080");
for await (const chunk of environment.streamLogs(command.id)) process.stdout.write(chunk);

const preview = await environment.createPreview(8080, { expires_in: 3600 });
console.log(preview.url); // opens in a browser without the API key
```

## Behavior

- **Creation.** `create(spec, { wait: true })` (the default) returns once the environment has left `creating`, and throws `MeldSandboxError` if it ends `failed`. Pass `{ wait: false }` to return immediately. Use `idempotencyKey` to make retries safe.
- **Retries.** `429` and `503` responses are retried up to `maxRetries` (default 3). The SDK honors `Retry-After` and otherwise uses jittered exponential backoff, with each delay capped by `maxRetryDelayMs`. Streaming uploads are never retried.
- **Errors.** Every failure is a `MeldSandboxError` with `status` (`0` for timeouts and failed waits), `detail` (the API's `detail` field) and, for failed waits, `resource`.
- **Pagination.** `list()` returns one page; `iterate()` follows `X-Next-Cursor` across all pages; `listPage()` exposes the cursor.
- **Timeouts.** `timeoutMs` (default 120 s) applies to ordinary requests. Lifecycle actions, uploads, downloads, log streams and commands without their own timeout are not subject to it.
- **Terminals.** `environment.pty()` opens a WebSocket authenticated with the `Authorization` header. Node 22's global `WebSocket` supports this; on older Node pass the `ws` package as `webSocket` in the client options. Browsers cannot set the header.

## Surface

| Area | Methods |
|---|---|
| Environments | `create`, `batch`, `get`, `list`, `listPage`, `iterate`, `deleteByLabel` |
| `Environment` | `refresh`, `waitUntilReady`, `start`, `stop`, `pause`, `resume`, `archive`, `restoreHot`, `delete`, `update`, `setLabels`, `fork` |
| Toolbox | `exec`, `runCode`, `startCommand`, `commands`, `command`, `killCommand`, `logs`, `streamLogs`, `consoleLogs`, `streamConsoleLogs`, `ls`, `stat`, `mkdir`, `upload`/`write`, `download`, `downloadStream`, `readText`, `remove`, `move`, `pty`, `proxyUrl` |
| Snapshots and previews | `snapshot`, `hotSnapshot`, `client.snapshots`, `client.deleteSnapshot`, `createPreview`, `listPreviews`, `revokePreview` |
| Images | `client.images.create`, `list`, `get`, `logs`, `delete`, `waitReady` |
| Volumes, secrets, pools | `client.volumes.*`, `client.secrets.*`, `client.pools.*` |
| Operations | `client.me`, `client.capabilities`, `client.runTask`, `client.task`, `client.tasks` |
