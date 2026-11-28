/** Error raised for non-2xx API responses and failed client-side waits. */
export class MeldSandboxError extends Error {
  /** HTTP status, or `0` for client-side failures (timeouts, failed waits). */
  readonly status: number;
  /** The API's `detail` field when present, otherwise the response text. */
  readonly detail: unknown;
  /** Response headers of the failing request, when there was one. */
  readonly headers: Headers | undefined;
  /** Environment or image object attached to a failed wait. */
  readonly resource: unknown;

  constructor(
    message: string,
    options: { status?: number; detail?: unknown; headers?: Headers; resource?: unknown; cause?: unknown } = {},
  ) {
    super(message, options.cause === undefined ? undefined : { cause: options.cause });
    this.name = "MeldSandboxError";
    this.status = options.status ?? 0;
    this.detail = options.detail;
    this.headers = options.headers;
    this.resource = options.resource;
  }

  /** `true` for `429 Too Many Requests`. */
  get isRateLimited(): boolean {
    return this.status === 429;
  }

  /** `true` for `404 Not Found`. */
  get isNotFound(): boolean {
    return this.status === 404;
  }
}

/** Builds an error from a failed response, reading its body. */
export async function errorFromResponse(method: string, path: string, response: Response): Promise<MeldSandboxError> {
  const text = await response.text().catch(() => "");
  let detail: unknown = text;
  try {
    const body = JSON.parse(text) as unknown;
    detail = body && typeof body === "object" && "detail" in body ? (body as { detail: unknown }).detail : body;
  } catch {
    // Plain-text error body.
  }
  const summary = typeof detail === "string" ? detail : JSON.stringify(detail);
  return new MeldSandboxError(`${method} ${path} failed with ${response.status}: ${summary}`, {
    status: response.status,
    detail,
    headers: response.headers,
  });
}
