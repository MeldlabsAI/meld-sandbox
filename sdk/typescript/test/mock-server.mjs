import http from "node:http";

/**
 * Starts an in-process HTTP server. `handler(req, body, res)` may return a value:
 * an object/array is sent as JSON; `undefined` means the handler wrote the response itself.
 */
export async function mockServer(handler) {
  const requests = [];
  const server = http.createServer(async (req, res) => {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const body = Buffer.concat(chunks);
    const url = new URL(req.url, "http://localhost");
    const record = {
      method: req.method,
      path: url.pathname,
      query: url.searchParams,
      headers: req.headers,
      body,
      json: () => JSON.parse(body.toString()),
    };
    requests.push(record);
    try {
      const result = await handler(record, res);
      if (result !== undefined && !res.writableEnded) {
        const status = result?.__status ?? 200;
        const payload = result?.__body ?? result;
        res.writeHead(status, { "Content-Type": "application/json", ...(result?.__headers ?? {}) });
        res.end(JSON.stringify(payload));
      }
    } catch (error) {
      res.writeHead(500, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ detail: String(error) }));
    }
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address();
  return {
    url: `http://127.0.0.1:${port}`,
    requests,
    close: () =>
      new Promise((resolve) => {
        server.closeAllConnections?.();
        server.close(resolve);
      }),
  };
}

/** Wraps a JSON payload with a status code and headers. */
export function reply(status, body, headers = {}) {
  return { __status: status, __body: body, __headers: headers };
}

export function env(id, state = "running", extra = {}) {
  return {
    id,
    name: null,
    runner_id: "runner-1",
    desired_state: "running",
    observed_state: state,
    cpu: 1,
    memory: 1,
    disk: 2,
    layers: [],
    labels: {},
    idle_timeout: null,
    auto_archive: false,
    fork_from: null,
    created_at: 1,
    updated_at: 1,
    last_activity: 1,
    error: null,
    ...extra,
  };
}
