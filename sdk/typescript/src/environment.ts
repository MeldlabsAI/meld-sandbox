import { MeldSandboxError } from "./errors.js";
import { type BodyInput, type Transport, encodePath, sleep, textChunks } from "./http.js";
import type {
  CommandInfo,
  CreatePreviewOptions,
  EnvironmentAction,
  EnvironmentData,
  EnvironmentState,
  ExecOptions,
  ExecResult,
  FileInfo,
  Preview,
  RunCodeOptions,
  Snapshot,
  UpdateEnvironment,
} from "./types.js";

/** Options for waiting on an environment to leave the `creating` state. */
export interface WaitOptions {
  /** Poll interval in ms (default 500). */
  intervalMs?: number;
  /** Give up after this many ms (default 300 000). */
  timeoutMs?: number;
  signal?: AbortSignal;
}

/** Options for log streaming. */
export interface StreamOptions {
  /** Byte offset to start from. */
  offset?: number;
  /** Abort to stop streaming. */
  signal?: AbortSignal;
}

/** Minimal constructor shape for `WebSocket` implementations that accept headers (undici, `ws`). */
export type WebSocketConstructor = new (url: string, options?: unknown) => WebSocket;

/**
 * A handle to one environment. The latest server representation is kept in {@link Environment.data};
 * lifecycle methods update it in place.
 */
export class Environment {
  /** @internal */
  constructor(
    private readonly transport: Transport,
    public data: EnvironmentData,
    private readonly webSocket?: WebSocketConstructor,
  ) {}

  /** Environment id (`env_...`). */
  get id(): string {
    return this.data.id;
  }

  /** Observed lifecycle state. */
  get state(): EnvironmentState {
    return (this.data.observed_state ?? (this.data as { state?: string }).state) as EnvironmentState;
  }

  private get base(): string {
    return `/v1/environments/${encodePath(this.id)}`;
  }

  /** Reloads the environment from the API. */
  async refresh(): Promise<this> {
    this.data = await this.transport.json<EnvironmentData>("GET", this.base);
    return this;
  }

  /** Polls until the environment leaves `creating`; throws if it ends `failed`. */
  async waitUntilReady(options: WaitOptions = {}): Promise<this> {
    const interval = options.intervalMs ?? 500;
    const deadline = Date.now() + (options.timeoutMs ?? 300_000);
    while (this.state === "creating") {
      if (Date.now() >= deadline) {
        throw new MeldSandboxError(`environment ${this.id} is still creating`, { resource: this.data });
      }
      await sleep(interval, options.signal);
      await this.refresh();
    }
    if (this.state === "failed") {
      throw new MeldSandboxError(`environment ${this.id} failed: ${this.data.error ?? "unknown error"}`, {
        detail: this.data.error,
        resource: this.data,
      });
    }
    return this;
  }

  /** Runs a lifecycle action and stores the updated environment. */
  async action(action: EnvironmentAction): Promise<this> {
    this.data = await this.transport.json<EnvironmentData>("POST", `${this.base}/actions/${action}`, {
      timeoutMs: null,
    });
    return this;
  }

  /** Starts a stopped or archived environment. */
  start(): Promise<this> {
    return this.action("start");
  }
  /** Stops the environment; the filesystem is preserved, memory is cleared. */
  stop(): Promise<this> {
    return this.action("stop");
  }
  /** Pauses the VM; memory stays resident. */
  pause(): Promise<this> {
    return this.action("pause");
  }
  /** Resumes a paused environment. */
  resume(): Promise<this> {
    return this.action("resume");
  }
  /** Restores the latest hot (memory) snapshot. */
  restoreHot(): Promise<this> {
    return this.action("restore-hot");
  }
  /** Compresses the stopped disk to object storage and releases the local disk. */
  archive(): Promise<this> {
    return this.action("archive");
  }

  /** Permanently deletes the environment. */
  delete(): Promise<{ id: string; state: string }> {
    return this.transport.json("DELETE", this.base);
  }

  /** Updates labels (replacing the map), idle timeout or auto-archive. */
  async update(patch: UpdateEnvironment): Promise<this> {
    this.data = await this.transport.json<EnvironmentData>("PATCH", this.base, { json: patch });
    return this;
  }

  /** Replaces the environment's labels. */
  setLabels(labels: Record<string, string>): Promise<this> {
    return this.update({ labels });
  }

  /** Creates `count` filesystem forks on the same runner; processes are not cloned. */
  async fork(count = 1, options: { name?: string; labels?: Record<string, string> } = {}): Promise<Environment[]> {
    const result = await this.transport.json<{ environments: EnvironmentData[] }>("POST", `${this.base}/forks`, {
      json: { count, ...options },
      timeoutMs: null,
    });
    return result.environments.map((data) => new Environment(this.transport, data, this.webSocket));
  }

  // ------------------------------------------------------------------ toolbox

  private tool(path: string): string {
    return `${this.base}/toolbox/${path}`;
  }

  private static execTimeout(timeout: number | null | undefined): number | null {
    return timeout ? (timeout + 30) * 1000 : null;
  }

  /** Runs a shell command and waits for it to finish. */
  exec(command: string, options: ExecOptions = {}): Promise<ExecResult> {
    return this.transport.json("POST", this.tool("process/execute"), {
      json: { command, cwd: options.cwd ?? null, env: options.env ?? {}, timeout: options.timeout ?? null },
      timeoutMs: Environment.execTimeout(options.timeout),
    });
  }

  /** Runs a code snippet in the given language (default `python`). */
  runCode(code: string, language = "python", options: RunCodeOptions = {}): Promise<ExecResult> {
    return this.transport.json("POST", this.tool("process/code_run"), {
      json: {
        code,
        language,
        argv: options.argv ?? [],
        env: options.env ?? {},
        timeout: options.timeout ?? null,
        cwd: options.cwd ?? null,
      },
      timeoutMs: Environment.execTimeout(options.timeout),
    });
  }

  /** Starts a background command; inspect it with {@link command} and {@link logs}. */
  startCommand(command: string, options: Omit<ExecOptions, "timeout"> = {}): Promise<CommandInfo> {
    return this.transport.json("POST", this.tool("process/commands"), {
      json: { command, cwd: options.cwd ?? null, env: options.env ?? {} },
    });
  }

  /** Lists background commands. */
  commands(): Promise<CommandInfo[]> {
    return this.transport.json("GET", this.tool("process/commands"));
  }

  /** Returns one background command. */
  command(commandId: string): Promise<CommandInfo> {
    return this.transport.json("GET", this.tool(`process/commands/${encodePath(commandId)}`));
  }

  /** Kills a background command. */
  killCommand(commandId: string): Promise<unknown> {
    return this.transport.json("DELETE", this.tool(`process/commands/${encodePath(commandId)}`));
  }

  /** Returns a background command's combined output from `offset`. */
  logs(commandId: string, offset = 0): Promise<string> {
    return this.transport.text("GET", this.tool(`process/commands/${encodePath(commandId)}/logs`), {
      query: { offset },
    });
  }

  /** Streams a background command's output until it exits. */
  async *streamLogs(commandId: string, options: StreamOptions = {}): AsyncGenerator<string> {
    const response = await this.transport.fetch("GET", this.tool(`process/commands/${encodePath(commandId)}/logs`), {
      query: { offset: options.offset ?? 0, follow: true },
      timeoutMs: null,
      signal: options.signal,
    });
    yield* textChunks(response.body);
  }

  /** Returns the guest console / init log. */
  consoleLogs(offset = 0): Promise<string> {
    return this.transport.text("GET", `${this.base}/logs`, { query: { offset } });
  }

  /** Streams the guest console / init log while the environment runs. */
  async *streamConsoleLogs(options: StreamOptions = {}): AsyncGenerator<string> {
    const response = await this.transport.fetch("GET", `${this.base}/logs`, {
      query: { offset: options.offset ?? 0, follow: true },
      timeoutMs: null,
      signal: options.signal,
    });
    yield* textChunks(response.body);
  }

  /** Lists a directory (default `/root`). */
  ls(path = "/root"): Promise<FileInfo[]> {
    return this.transport.json("GET", this.tool("files"), { query: { path } });
  }

  /** Returns metadata for one path. */
  stat(path: string): Promise<FileInfo> {
    return this.transport.json("GET", this.tool("files/info"), { query: { path } });
  }

  /** Creates a directory. */
  mkdir(path: string, mode = "755"): Promise<unknown> {
    return this.transport.json("POST", this.tool("files/folder"), { query: { path, mode } });
  }

  /** Uploads content to `path`; streams are sent without buffering. */
  upload(path: string, content: BodyInput, options: { mode?: string } = {}): Promise<FileInfo> {
    const body = typeof content === "string" ? new TextEncoder().encode(content) : content;
    return this.transport.json("PUT", this.tool("files/upload"), {
      query: { path, mode: options.mode },
      body,
      headers: { "Content-Type": "application/octet-stream" },
      timeoutMs: null,
    });
  }

  /** Alias of {@link upload} matching the Python SDK's `write`. */
  write(path: string, content: BodyInput, options: { mode?: string } = {}): Promise<FileInfo> {
    return this.upload(path, content, options);
  }

  /** Downloads a file into memory. */
  async download(path: string): Promise<Uint8Array> {
    const response = await this.transport.fetch("GET", this.tool("files/download"), {
      query: { path },
      timeoutMs: null,
    });
    return new Uint8Array(await response.arrayBuffer());
  }

  /** Downloads a file as text. */
  async readText(path: string): Promise<string> {
    return new TextDecoder().decode(await this.download(path));
  }

  /** Downloads a file as a stream. */
  async downloadStream(path: string, signal?: AbortSignal): Promise<ReadableStream<Uint8Array>> {
    const response = await this.transport.fetch("GET", this.tool("files/download"), {
      query: { path },
      timeoutMs: null,
      signal,
    });
    if (!response.body) throw new MeldSandboxError("download response has no body");
    return response.body;
  }

  /** Deletes a file or (with `recursive`) a directory. */
  remove(path: string, recursive = false): Promise<unknown> {
    return this.transport.json("DELETE", this.tool("files"), { query: { path, recursive } });
  }

  /** Moves or renames a path. */
  move(source: string, destination: string): Promise<unknown> {
    return this.transport.json("POST", this.tool("files/move"), { query: { source, destination } });
  }

  // ------------------------------------------------------------------ snapshots, previews, pty

  /** Creates a cold filesystem snapshot. */
  snapshot(name: string): Promise<Snapshot> {
    return this.transport.json("POST", `${this.base}/snapshots`, { json: { name }, timeoutMs: null });
  }

  /** Creates a memory + disk snapshot; restore it with {@link restoreHot}. */
  hotSnapshot(name?: string): Promise<Record<string, unknown>> {
    return this.transport.json("POST", `${this.base}/hot-snapshots`, {
      json: { name: name ?? null },
      timeoutMs: null,
    });
  }

  /** Creates a browser-openable preview link for a guest port. */
  createPreview(port: number, options: CreatePreviewOptions = {}): Promise<Preview> {
    return this.transport.json("POST", `${this.base}/previews`, { json: { port, ...options } });
  }

  /** Lists active preview links (tokens omitted). */
  listPreviews(): Promise<Preview[]> {
    return this.transport.json("GET", `${this.base}/previews`);
  }

  /** Revokes a preview link immediately. */
  revokePreview(previewId: string): Promise<unknown> {
    return this.transport.json("DELETE", `${this.base}/previews/${encodePath(previewId)}`);
  }

  /**
   * Authenticated toolbox proxy URL for a guest port. It requires the API key header; use
   * {@link createPreview} for links a browser can open.
   */
  proxyUrl(port: number, path = ""): string {
    return this.transport.url(this.tool(`proxy/${port}/${path.replace(/^\/+/, "")}`));
  }

  /**
   * Opens an interactive terminal WebSocket (`binaryType = "arraybuffer"`).
   *
   * The API authenticates the upgrade with the `Authorization` header, which browsers cannot set.
   * In Node, the global `WebSocket` (Node 22+) or the `ws` package passed as `webSocket` in the
   * client options are given `{ headers }` as their second argument.
   */
  pty(): WebSocket {
    const WS = this.webSocket ?? (globalThis as { WebSocket?: WebSocketConstructor }).WebSocket;
    if (!WS) {
      throw new MeldSandboxError("no WebSocket implementation available; pass `webSocket` in the client options");
    }
    const url = this.transport.url(`${this.base}/pty`).replace(/^http/, "ws");
    const socket = new WS(url, { headers: { Authorization: `Bearer ${this.transport.options.apiKey}` } });
    socket.binaryType = "arraybuffer";
    return socket;
  }
}
