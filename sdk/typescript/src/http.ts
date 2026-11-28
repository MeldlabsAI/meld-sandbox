import { MeldSandboxError, errorFromResponse } from "./errors.js";

/** Query value; arrays repeat the key (`label=a=1&label=b=2`). */
export type QueryValue = string | number | boolean | null | undefined | Array<string | number | boolean>;
export type Query = Record<string, QueryValue>;

/** Request body accepted by uploads. */
export type BodyInput = string | Uint8Array | ArrayBuffer | Blob | ReadableStream<Uint8Array>;

export interface RequestOptions {
  query?: Query;
  /** JSON body. */
  json?: unknown;
  /** Raw body; streams are sent with `duplex: "half"` and never retried. */
  body?: BodyInput;
  headers?: Record<string, string>;
  /** Per-request timeout in ms; `null` disables it (streaming responses). */
  timeoutMs?: number | null;
  signal?: AbortSignal;
}

/** Options shared by the client and its transport. */
export interface TransportOptions {
  baseUrl: string;
  apiKey: string;
  timeoutMs: number;
  maxRetries: number;
  retryBaseDelayMs: number;
  maxRetryDelayMs: number;
  fetch: typeof fetch;
}

const RETRY_STATUSES = new Set([429, 503]);

export function encodePath(segment: string | number): string {
  return encodeURIComponent(String(segment));
}

export function buildQuery(query: Query | undefined): string {
  if (!query) return "";
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value === undefined || value === null) continue;
    if (Array.isArray(value)) for (const item of value) params.append(key, String(item));
    else params.append(key, String(value));
  }
  const text = params.toString();
  return text ? `?${text}` : "";
}

/** Parses `Retry-After` as seconds or an HTTP date, returning milliseconds. */
export function parseRetryAfter(value: string | null, now = Date.now()): number | undefined {
  if (!value) return undefined;
  const seconds = Number(value);
  if (Number.isFinite(seconds)) return Math.max(0, seconds * 1000);
  const date = Date.parse(value);
  return Number.isNaN(date) ? undefined : Math.max(0, date - now);
}

function sleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) return reject(signal.reason);
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    const onAbort = () => {
      clearTimeout(timer);
      reject(signal?.reason);
    };
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

function isStream(body: BodyInput | undefined): body is ReadableStream<Uint8Array> {
  return typeof ReadableStream !== "undefined" && body instanceof ReadableStream;
}

/** HTTP transport with authentication, timeouts and bounded retries on 429/503. */
export class Transport {
  constructor(readonly options: TransportOptions) {}

  url(path: string, query?: Query): string {
    return `${this.options.baseUrl}${path}${buildQuery(query)}`;
  }

  /** Sends a request and returns the successful `Response`; throws `MeldSandboxError` otherwise. */
  async fetch(method: string, path: string, options: RequestOptions = {}): Promise<Response> {
    const headers: Record<string, string> = {
      Authorization: `Bearer ${this.options.apiKey}`,
      ...options.headers,
    };
    let body: BodyInit | undefined;
    if (options.json !== undefined) {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(options.json);
    } else if (options.body !== undefined) {
      body = options.body as BodyInit;
    }
    const streaming = isStream(options.body);
    const maxRetries = streaming ? 0 : this.options.maxRetries;
    const timeoutMs = options.timeoutMs === undefined ? this.options.timeoutMs : options.timeoutMs;
    const url = this.url(path, options.query);

    for (let attempt = 0; ; attempt++) {
      const signals: AbortSignal[] = [];
      if (options.signal) signals.push(options.signal);
      if (timeoutMs !== null && timeoutMs > 0) signals.push(AbortSignal.timeout(timeoutMs));
      const init: RequestInit & { duplex?: "half" } = { method, headers, body };
      if (signals.length === 1) init.signal = signals[0];
      else if (signals.length > 1) init.signal = anySignal(signals);
      if (streaming) init.duplex = "half";

      let response: Response;
      try {
        response = await this.options.fetch(url, init);
      } catch (error) {
        if (options.signal?.aborted) throw error;
        const timedOut = error instanceof Error && (error.name === "TimeoutError" || error.name === "AbortError");
        throw new MeldSandboxError(
          timedOut ? `${method} ${path} timed out after ${timeoutMs} ms` : `${method} ${path} failed: ${String(error)}`,
          { cause: error },
        );
      }
      if (response.ok) return response;
      if (attempt < maxRetries && RETRY_STATUSES.has(response.status)) {
        const backoff = this.options.retryBaseDelayMs * 2 ** attempt * (0.5 + Math.random() / 2);
        const delay = Math.min(
          this.options.maxRetryDelayMs,
          parseRetryAfter(response.headers.get("retry-after")) ?? backoff,
        );
        await response.body?.cancel().catch(() => undefined);
        await sleep(delay, options.signal);
        continue;
      }
      throw await errorFromResponse(method, path, response);
    }
  }

  /** Sends a request and parses a JSON response (`undefined` for empty bodies). */
  async json<T>(method: string, path: string, options: RequestOptions = {}): Promise<T> {
    const response = await this.fetch(method, path, options);
    const text = await response.text();
    return (text ? JSON.parse(text) : undefined) as T;
  }

  /** Sends a request and returns the response body as text. */
  async text(method: string, path: string, options: RequestOptions = {}): Promise<string> {
    return (await this.fetch(method, path, options)).text();
  }
}

/** `AbortSignal.any` exists from Node 20.3; fall back to manual wiring on Node 18. */
function anySignal(signals: AbortSignal[]): AbortSignal {
  const any = (AbortSignal as unknown as { any?: (s: AbortSignal[]) => AbortSignal }).any;
  if (any) return any(signals);
  const controller = new AbortController();
  for (const signal of signals) {
    if (signal.aborted) {
      controller.abort(signal.reason);
      break;
    }
    signal.addEventListener("abort", () => controller.abort(signal.reason), { once: true });
  }
  return controller.signal;
}

/** Decodes a byte stream into text chunks. */
export async function* textChunks(body: ReadableStream<Uint8Array> | null): AsyncGenerator<string> {
  if (!body) return;
  const reader = body.getReader();
  const decoder = new TextDecoder();
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      const text = decoder.decode(value, { stream: true });
      if (text) yield text;
    }
    const rest = decoder.decode();
    if (rest) yield rest;
  } finally {
    await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
}

export { sleep };
