import { Environment, type WaitOptions, type WebSocketConstructor } from "./environment.js";
import { MeldSandboxError } from "./errors.js";
import { Transport, encodePath, sleep } from "./http.js";
import type {
  CreateEnvironmentSpec,
  CreateImageSpec,
  EnvironmentData,
  ImageVersion,
  ListEnvironmentsOptions,
  Me,
  Pool,
  PoolSpec,
  SecretInfo,
  Snapshot,
  Task,
  Volume,
} from "./types.js";

/** Client configuration. */
export interface MeldSandboxOptions {
  /** API base URL (default `http://127.0.0.1:3000`). */
  baseUrl?: string;
  /** API key, bootstrap key or OIDC token (default `dev-key`). */
  apiKey?: string;
  /** Default per-request timeout in ms (default 120 000). Long operations disable it. */
  timeoutMs?: number;
  /** Retries for `429` and `503` responses (default 3). Streaming uploads are never retried. */
  maxRetries?: number;
  /** Base delay for exponential backoff when `Retry-After` is absent (default 250 ms). */
  retryBaseDelayMs?: number;
  /** Upper bound for any single retry delay (default 30 000 ms). */
  maxRetryDelayMs?: number;
  /** Custom `fetch` implementation (default `globalThis.fetch`). */
  fetch?: typeof fetch;
  /** `WebSocket` implementation for {@link Environment.pty} (default `globalThis.WebSocket`). */
  webSocket?: WebSocketConstructor;
}

/** Options for {@link MeldSandbox.create}. */
export interface CreateOptions extends WaitOptions {
  /** Sent as `Idempotency-Key`; retries with the same key return the same environment. */
  idempotencyKey?: string;
  /**
   * `true` (default): the API creates synchronously and the SDK polls if the environment is still
   * `creating`, throwing if it ends `failed`. `false`: returns immediately with `observed_state: "creating"`.
   */
  wait?: boolean;
}

/** One page of environments. */
export interface EnvironmentPage {
  environments: Environment[];
  /** Cursor for the next page, from `X-Next-Cursor`. */
  nextCursor: string | undefined;
}

function labelFilters(labels: Record<string, string> | undefined): string[] | undefined {
  if (!labels) return undefined;
  return Object.entries(labels).map(([key, value]) => `${key}=${value}`);
}

/** Image builds: `POST /v1/images` and friends. */
export class Images {
  /** @internal */
  constructor(private readonly t: Transport) {}

  /** Starts a build; each call with an existing name creates the next version. */
  create(spec: CreateImageSpec): Promise<ImageVersion> {
    return this.t.json("POST", "/v1/images", { json: spec });
  }

  /** Lists every version of every image, or the versions of `name`. */
  list(name?: string): Promise<ImageVersion[]> {
    return this.t.json("GET", name ? `/v1/images/${encodePath(name)}` : "/v1/images");
  }

  /** Returns one image version. */
  get(name: string, version: number | string): Promise<ImageVersion> {
    return this.t.json("GET", `/v1/images/${encodePath(name)}/${encodePath(version)}`);
  }

  /** Returns the build log. */
  logs(name: string, version: number | string): Promise<string> {
    return this.t.text("GET", `/v1/images/${encodePath(name)}/${encodePath(version)}/logs`);
  }

  /** Deletes an image version (`409` while in use). */
  delete(name: string, version: number | string): Promise<unknown> {
    return this.t.json("DELETE", `/v1/images/${encodePath(name)}/${encodePath(version)}`);
  }

  /** Polls until the build is `ready`; throws when it fails or the timeout expires. */
  async waitReady(name: string, version: number | string, options: WaitOptions = {}): Promise<ImageVersion> {
    const interval = options.intervalMs ?? 2000;
    const deadline = Date.now() + (options.timeoutMs ?? 1_800_000);
    for (;;) {
      const image = await this.get(name, version);
      if (image.state === "ready") return image;
      if (image.state === "failed") {
        throw new MeldSandboxError(`image ${name}:${version} failed: ${image.error ?? "unknown error"}`, {
          detail: image.error,
          resource: image,
        });
      }
      if (Date.now() >= deadline) {
        throw new MeldSandboxError(`image ${name}:${version} is still ${image.state}`, { resource: image });
      }
      await sleep(interval, options.signal);
    }
  }
}

/** Persistent volumes. */
export class Volumes {
  /** @internal */
  constructor(private readonly t: Transport) {}

  /** Creates a volume of `size` GiB. */
  create(name: string, size: number): Promise<Volume> {
    return this.t.json("POST", "/v1/volumes", { json: { name, size } });
  }
  list(): Promise<Volume[]> {
    return this.t.json("GET", "/v1/volumes");
  }
  /** Returns a volume including its attachments. */
  get(name: string): Promise<Volume> {
    return this.t.json("GET", `/v1/volumes/${encodePath(name)}`);
  }
  /** Deletes a volume (`409` while attached). */
  delete(name: string): Promise<unknown> {
    return this.t.json("DELETE", `/v1/volumes/${encodePath(name)}`);
  }
}

/** Organization secrets; values are write-only. */
export class Secrets {
  /** @internal */
  constructor(private readonly t: Transport) {}

  /** Creates or replaces a secret. */
  set(name: string, value: string): Promise<SecretInfo> {
    return this.t.json("PUT", `/v1/secrets/${encodePath(name)}`, { json: { value } });
  }
  /** Lists secret names and timestamps. */
  list(): Promise<SecretInfo[]> {
    return this.t.json("GET", "/v1/secrets");
  }
  delete(name: string): Promise<unknown> {
    return this.t.json("DELETE", `/v1/secrets/${encodePath(name)}`);
  }
}

/** Organization warm pools (scope `pools:write`). */
export class Pools {
  /** @internal */
  constructor(private readonly t: Transport) {}

  /** Creates or resizes a pool. */
  set(name: string, spec: PoolSpec): Promise<Pool> {
    return this.t.json("PUT", `/v1/pools/${encodePath(name)}`, { json: spec, timeoutMs: null });
  }
  list(): Promise<Pool[]> {
    return this.t.json("GET", "/v1/pools");
  }
  delete(name: string): Promise<unknown> {
    return this.t.json("DELETE", `/v1/pools/${encodePath(name)}`);
  }
}

/**
 * Meld Sandbox API client.
 *
 * ```ts
 * const client = new MeldSandbox({ baseUrl: "http://127.0.0.1:3000", apiKey: "dev-key" });
 * const env = await client.create({ cpu: 1, memory: 0.5, disk: 2, network_block_all: true });
 * console.log((await env.runCode("print('hi')")).stdout);
 * await env.delete();
 * ```
 */
export class MeldSandbox {
  /** @internal */
  readonly transport: Transport;
  private readonly webSocket: WebSocketConstructor | undefined;

  readonly images: Images;
  readonly volumes: Volumes;
  readonly secrets: Secrets;
  readonly pools: Pools;

  constructor(options: MeldSandboxOptions = {}) {
    const fetchImpl = options.fetch ?? globalThis.fetch;
    if (!fetchImpl) throw new MeldSandboxError("global fetch is unavailable; use Node 18+ or pass `fetch`");
    this.transport = new Transport({
      baseUrl: (options.baseUrl ?? "http://127.0.0.1:3000").replace(/\/+$/, ""),
      apiKey: options.apiKey ?? "dev-key",
      timeoutMs: options.timeoutMs ?? 120_000,
      maxRetries: options.maxRetries ?? 3,
      retryBaseDelayMs: options.retryBaseDelayMs ?? 250,
      maxRetryDelayMs: options.maxRetryDelayMs ?? 30_000,
      fetch: fetchImpl.bind(globalThis),
    });
    this.webSocket = options.webSocket;
    this.images = new Images(this.transport);
    this.volumes = new Volumes(this.transport);
    this.secrets = new Secrets(this.transport);
    this.pools = new Pools(this.transport);
  }

  private wrap(data: EnvironmentData): Environment {
    return new Environment(this.transport, data, this.webSocket);
  }

  // ------------------------------------------------------------------ environments

  /** Creates an environment. See {@link CreateOptions} for wait semantics. */
  async create(spec: CreateEnvironmentSpec = {}, options: CreateOptions = {}): Promise<Environment> {
    const wait = options.wait ?? true;
    const data = await this.transport.json<EnvironmentData>("POST", "/v1/environments", {
      json: { ...spec, wait },
      headers: options.idempotencyKey ? { "Idempotency-Key": options.idempotencyKey } : undefined,
      timeoutMs: null,
    });
    const environment = this.wrap(data);
    return wait ? environment.waitUntilReady(options) : environment;
  }

  /** Creates `count` environments asynchronously; with `wait`, polls until all leave `creating`. */
  async batch(
    spec: CreateEnvironmentSpec & { count: number },
    options: WaitOptions & { wait?: boolean } = {},
  ): Promise<Environment[]> {
    const result = await this.transport.json<{ environments: EnvironmentData[] }>("POST", "/v1/environments/batch", {
      json: spec,
      timeoutMs: null,
    });
    const environments = result.environments.map((data) => this.wrap(data));
    if (options.wait) await Promise.all(environments.map((environment) => environment.waitUntilReady(options)));
    return environments;
  }

  /** Returns one page of environments. */
  async listPage(options: ListEnvironmentsOptions = {}): Promise<EnvironmentPage> {
    const response = await this.transport.fetch("GET", "/v1/environments", {
      query: {
        label: labelFilters(options.labels),
        state: options.state,
        limit: options.limit,
        cursor: options.cursor,
      },
    });
    const data = (await response.json()) as EnvironmentData[];
    return {
      environments: data.map((item) => this.wrap(item)),
      nextCursor: response.headers.get("x-next-cursor") ?? undefined,
    };
  }

  /** Returns the first page of environments (Python SDK `environments()`). */
  async list(options: ListEnvironmentsOptions = {}): Promise<Environment[]> {
    return (await this.listPage(options)).environments;
  }

  /** Iterates every matching environment, following `X-Next-Cursor`. */
  async *iterate(options: ListEnvironmentsOptions = {}): AsyncGenerator<Environment> {
    let cursor = options.cursor;
    do {
      const page = await this.listPage({ ...options, cursor });
      yield* page.environments;
      cursor = page.nextCursor;
    } while (cursor);
  }

  /** Returns one environment. */
  async get(environmentId: string): Promise<Environment> {
    return this.wrap(await this.transport.json<EnvironmentData>("GET", `/v1/environments/${encodePath(environmentId)}`));
  }

  /** Deletes every environment matching all labels; at least one label is required. */
  async deleteByLabel(labels: Record<string, string>): Promise<{ deleted: string[] }> {
    const filters = labelFilters(labels) ?? [];
    if (filters.length === 0) throw new MeldSandboxError("deleteByLabel requires at least one label");
    return this.transport.json("DELETE", "/v1/environments", { query: { label: filters }, timeoutMs: null });
  }

  // ------------------------------------------------------------------ snapshots and tasks

  /** Lists cold snapshots. */
  snapshots(): Promise<Snapshot[]> {
    return this.transport.json("GET", "/v1/snapshots");
  }

  /** Deletes a cold snapshot by id. */
  deleteSnapshot(snapshotId: string): Promise<unknown> {
    return this.transport.json("DELETE", `/v1/snapshots/${encodePath(snapshotId)}`);
  }

  /** Runs a tracked command; background tasks can be polled with {@link task}. */
  runTask(
    environmentId: string,
    command: string,
    options: { background?: boolean; cwd?: string; env?: Record<string, string>; timeout?: number } = {},
  ): Promise<Task> {
    return this.transport.json("POST", "/v1/tasks", {
      json: {
        environment_id: environmentId,
        command,
        background: options.background ?? false,
        cwd: options.cwd ?? null,
        env: options.env ?? {},
        timeout: options.timeout ?? null,
      },
      timeoutMs: null,
    });
  }

  /** Returns one task, refreshing background command status. */
  task(taskId: string): Promise<Task> {
    return this.transport.json("GET", `/v1/tasks/${encodePath(taskId)}`);
  }

  /** Lists tasks, optionally for one environment. */
  tasks(options: { environmentId?: string; limit?: number } = {}): Promise<Task[]> {
    return this.transport.json("GET", "/v1/tasks", {
      query: { environment_id: options.environmentId, limit: options.limit },
    });
  }

  // ------------------------------------------------------------------ account

  /** Returns the authenticated principal and its scopes. */
  me(): Promise<Me> {
    return this.transport.json("GET", "/v1/me");
  }

  /** Returns live runner capability records. */
  capabilities(): Promise<Array<Record<string, unknown>>> {
    return this.transport.json("GET", "/v1/capabilities");
  }
}
