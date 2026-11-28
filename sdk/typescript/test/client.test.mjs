import assert from "node:assert/strict";
import { after, before, describe, test } from "node:test";
import { MeldSandbox, MeldSandboxError } from "../dist/index.js";
import { env, mockServer, reply } from "./mock-server.mjs";

const fast = { retryBaseDelayMs: 1, maxRetryDelayMs: 50 };

describe("environments", () => {
  let server;
  let handler;
  before(async () => {
    server = await mockServer((req, res) => handler(req, res));
  });
  after(() => server.close());
  const client = () => new MeldSandbox({ baseUrl: server.url + "/", apiKey: "k-123", ...fast });

  test("create sends auth, idempotency key and body, then polls until running", async () => {
    let polls = 0;
    handler = (req) => {
      if (req.method === "POST") return reply(202, env("env_a", "creating"));
      polls += 1;
      return env("env_a", polls < 2 ? "creating" : "running");
    };
    server.requests.length = 0;
    const e = await client().create(
      { cpu: 2, labels: { run: "x" }, network_allow_domains: ["pypi.org"] },
      { idempotencyKey: "idem-1", intervalMs: 1 },
    );
    assert.equal(e.id, "env_a");
    assert.equal(e.state, "running");
    const [post, ...gets] = server.requests;
    assert.equal(post.method, "POST");
    assert.equal(post.path, "/v1/environments");
    assert.equal(post.headers.authorization, "Bearer k-123");
    assert.equal(post.headers["idempotency-key"], "idem-1");
    assert.equal(post.headers["content-type"], "application/json");
    assert.deepEqual(post.json(), { cpu: 2, labels: { run: "x" }, network_allow_domains: ["pypi.org"], wait: true });
    assert.equal(gets.length, 2);
    assert.ok(gets.every((g) => g.method === "GET" && g.path === "/v1/environments/env_a"));
  });

  test("create with wait=false returns the creating environment without polling", async () => {
    handler = () => reply(202, env("env_b", "creating"));
    server.requests.length = 0;
    const e = await client().create({}, { wait: false });
    assert.equal(e.state, "creating");
    assert.equal(server.requests.length, 1);
    assert.equal(server.requests[0].json().wait, false);
    assert.equal(server.requests[0].headers["idempotency-key"], undefined);
  });

  test("a failed asynchronous create throws with the environment attached", async () => {
    handler = (req) =>
      req.method === "POST" ? reply(202, env("env_c", "creating")) : env("env_c", "failed", { error: "no capacity" });
    await assert.rejects(client().create({}, { intervalMs: 1 }), (error) => {
      assert.ok(error instanceof MeldSandboxError);
      assert.match(error.message, /no capacity/);
      assert.equal(error.resource.id, "env_c");
      return true;
    });
  });

  test("retries 429 honoring Retry-After, then succeeds", async () => {
    let calls = 0;
    handler = () => (++calls < 3 ? reply(429, { detail: "slow down" }, { "Retry-After": "0" }) : env("env_d"));
    const started = Date.now();
    const e = await client().get("env_d");
    assert.equal(e.id, "env_d");
    assert.equal(calls, 3);
    assert.ok(Date.now() - started < 1000);
  });

  test("gives up after maxRetries on 503 and maps the error", async () => {
    let calls = 0;
    handler = () => {
      calls += 1;
      return reply(503, { detail: "runner is unavailable" });
    };
    const c = new MeldSandbox({ baseUrl: server.url, maxRetries: 2, ...fast });
    await assert.rejects(c.get("env_e"), (error) => {
      assert.equal(error.status, 503);
      assert.equal(error.detail, "runner is unavailable");
      return true;
    });
    assert.equal(calls, 3);
  });

  test("Retry-After delays are capped by maxRetryDelayMs", async () => {
    let calls = 0;
    handler = () => (++calls < 2 ? reply(429, {}, { "Retry-After": "3600" }) : env("env_f"));
    const started = Date.now();
    await client().get("env_f");
    assert.ok(Date.now() - started < 1000);
  });

  test("maps 4xx errors without retrying", async () => {
    let calls = 0;
    handler = () => {
      calls += 1;
      return reply(404, { detail: "environment not found" });
    };
    await assert.rejects(client().get("missing"), (error) => {
      assert.ok(error instanceof MeldSandboxError);
      assert.equal(error.status, 404);
      assert.ok(error.isNotFound);
      assert.equal(error.detail, "environment not found");
      return true;
    });
    assert.equal(calls, 1);
  });

  test("structured error details are preserved", async () => {
    handler = () => reply(429, { detail: { message: "organization quota exceeded", exceeded: { cpu: [33, 32] } } });
    const c = new MeldSandbox({ baseUrl: server.url, maxRetries: 0 });
    await assert.rejects(c.create({ cpu: 33 }), (error) => {
      assert.ok(error.isRateLimited);
      assert.deepEqual(error.detail.exceeded, { cpu: [33, 32] });
      return true;
    });
  });

  test("request timeouts raise MeldSandboxError with status 0", async () => {
    handler = () => new Promise(() => {});
    const c = new MeldSandbox({ baseUrl: server.url, timeoutMs: 50, maxRetries: 0 });
    await assert.rejects(c.get("env_slow"), (error) => {
      assert.ok(error instanceof MeldSandboxError);
      assert.equal(error.status, 0);
      assert.match(error.message, /timed out/);
      return true;
    });
  });

  test("iterate follows X-Next-Cursor and repeats label filters", async () => {
    handler = (req) => {
      const cursor = req.query.get("cursor");
      if (!cursor) return reply(200, [env("env_1"), env("env_2")], { "X-Next-Cursor": "c2" });
      if (cursor === "c2") return reply(200, [env("env_3")]);
      throw new Error("unexpected cursor");
    };
    server.requests.length = 0;
    const ids = [];
    for await (const e of client().iterate({ labels: { run: "r1", team: "rl" }, state: "running", limit: 2 })) {
      ids.push(e.id);
    }
    assert.deepEqual(ids, ["env_1", "env_2", "env_3"]);
    const first = server.requests[0];
    assert.deepEqual(first.query.getAll("label"), ["run=r1", "team=rl"]);
    assert.equal(first.query.get("state"), "running");
    assert.equal(first.query.get("limit"), "2");
    assert.equal(server.requests[1].query.get("cursor"), "c2");

    const page = await client().listPage({ limit: 2 });
    assert.equal(page.nextCursor, "c2");
    assert.equal(page.environments.length, 2);
  });

  test("batch and deleteByLabel", async () => {
    handler = (req) => {
      if (req.path === "/v1/environments/batch") {
        return reply(202, { environments: [env("env_x", "creating"), env("env_y", "creating")] });
      }
      if (req.method === "GET") return env(req.path.split("/").pop(), "running");
      if (req.method === "DELETE") return { deleted: ["env_x", "env_y"] };
    };
    server.requests.length = 0;
    const created = await client().batch({ count: 2, image: "python-ml", labels: { run: "b" } }, { wait: true, intervalMs: 1 });
    assert.deepEqual(created.map((e) => e.state), ["running", "running"]);
    assert.deepEqual(server.requests[0].json(), { count: 2, image: "python-ml", labels: { run: "b" } });

    await assert.rejects(client().deleteByLabel({}), /at least one label/);
    const result = await client().deleteByLabel({ run: "b" });
    assert.deepEqual(result.deleted, ["env_x", "env_y"]);
    const del = server.requests.at(-1);
    assert.equal(del.method, "DELETE");
    assert.equal(del.path, "/v1/environments");
    assert.deepEqual(del.query.getAll("label"), ["run=b"]);
  });
});

describe("environment handle", () => {
  let server;
  let handler;
  let e;
  before(async () => {
    server = await mockServer((req, res) => handler(req, res));
    handler = () => env("env_h");
    e = await new MeldSandbox({ baseUrl: server.url, apiKey: "k", ...fast }).get("env_h");
  });
  after(() => server.close());
  const last = () => server.requests.at(-1);

  test("lifecycle actions, update and fork", async () => {
    handler = (req) => {
      if (req.path.endsWith("/forks")) return reply(201, { environments: [env("env_f1"), env("env_f2")] });
      if (req.method === "PATCH") return env("env_h", "running", { labels: req.json().labels });
      return env("env_h", "paused");
    };
    await e.pause();
    assert.equal(last().path, "/v1/environments/env_h/actions/pause");
    assert.equal(e.state, "paused");
    for (const [method, action] of [["resume", "resume"], ["stop", "stop"], ["start", "start"], ["archive", "archive"], ["restoreHot", "restore-hot"]]) {
      await e[method]();
      assert.equal(last().path, `/v1/environments/env_h/actions/${action}`);
      assert.equal(last().method, "POST");
    }
    await e.setLabels({ run: "r2" });
    assert.equal(last().method, "PATCH");
    assert.deepEqual(last().json(), { labels: { run: "r2" } });
    assert.deepEqual(e.data.labels, { run: "r2" });
    const forks = await e.fork(2, { labels: { branch: "a" } });
    assert.deepEqual(forks.map((f) => f.id), ["env_f1", "env_f2"]);
    assert.deepEqual(last().json(), { count: 2, labels: { branch: "a" } });
  });

  test("exec, runCode and commands hit the toolbox", async () => {
    handler = () => ({ exit_code: 0, result: "hi\n", stdout: "hi\n", stderr: "", timed_out: false, duration: 0.01 });
    const r = await e.exec("echo hi", { cwd: "/tmp", timeout: 5 });
    assert.equal(r.stdout, "hi\n");
    assert.equal(last().path, "/v1/environments/env_h/toolbox/process/execute");
    assert.deepEqual(last().json(), { command: "echo hi", cwd: "/tmp", env: {}, timeout: 5 });
    await e.runCode("print(1)");
    assert.equal(last().path, "/v1/environments/env_h/toolbox/process/code_run");
    assert.deepEqual(last().json(), { code: "print(1)", language: "python", argv: [], env: {}, timeout: null, cwd: null });

    handler = () => ({ id: "cmd 1", status: "running" });
    await e.startCommand("sleep 1");
    assert.equal(last().path, "/v1/environments/env_h/toolbox/process/commands");
    await e.command("cmd 1");
    assert.equal(last().path, "/v1/environments/env_h/toolbox/process/commands/cmd%201");
    await e.killCommand("cmd 1");
    assert.equal(last().method, "DELETE");
  });

  test("streamLogs yields chunks until the command exits", async () => {
    handler = (req, res) => {
      assert.equal(req.query.get("follow"), "true");
      assert.equal(req.query.get("offset"), "3");
      res.writeHead(200, { "Content-Type": "text/plain" });
      let i = 0;
      const timer = setInterval(() => {
        res.write(`line ${i}\n`);
        if (++i === 3) {
          clearInterval(timer);
          res.end();
        }
      }, 10);
    };
    let out = "";
    let chunks = 0;
    for await (const chunk of e.streamLogs("c1", { offset: 3 })) {
      out += chunk;
      chunks += 1;
    }
    assert.equal(out, "line 0\nline 1\nline 2\n");
    assert.ok(chunks >= 2, `expected streamed chunks, got ${chunks}`);
    assert.equal(last().path, "/v1/environments/env_h/toolbox/process/commands/c1/logs");

    handler = (_req, res) => {
      res.writeHead(200, { "Content-Type": "text/plain" });
      res.end("booted\n");
    };
    assert.equal(await e.logs("c1", 2), "booted\n");
    assert.equal(last().query.get("offset"), "2");
    assert.equal(await e.consoleLogs(), "booted\n");
    assert.equal(last().path, "/v1/environments/env_h/logs");
    let console = "";
    for await (const chunk of e.streamConsoleLogs()) console += chunk;
    assert.equal(console, "booted\n");
    assert.equal(last().query.get("follow"), "true");
  });

  test("file operations send paths as query parameters and raw bodies", async () => {
    handler = (req) => ({ name: "x", path: req.query.get("path") });
    await e.upload("/root/a.txt", "hello", { mode: "600" });
    assert.equal(last().method, "PUT");
    assert.equal(last().path, "/v1/environments/env_h/toolbox/files/upload");
    assert.equal(last().query.get("path"), "/root/a.txt");
    assert.equal(last().query.get("mode"), "600");
    assert.equal(last().body.toString(), "hello");

    await e.write("/root/b.bin", new Uint8Array([1, 2, 3]));
    assert.deepEqual([...last().body], [1, 2, 3]);
    assert.equal(last().query.get("mode"), null);

    const stream = new ReadableStream({
      start(controller) {
        controller.enqueue(new TextEncoder().encode("streamed "));
        controller.enqueue(new TextEncoder().encode("body"));
        controller.close();
      },
    });
    await e.upload("/root/c.txt", stream);
    assert.equal(last().body.toString(), "streamed body");

    await e.ls("/data");
    assert.equal(last().path, "/v1/environments/env_h/toolbox/files");
    assert.equal(last().query.get("path"), "/data");
    await e.stat("/data/x");
    assert.equal(last().path, "/v1/environments/env_h/toolbox/files/info");
    await e.mkdir("/data/new");
    assert.equal(last().path, "/v1/environments/env_h/toolbox/files/folder");
    assert.equal(last().query.get("mode"), "755");
    await e.remove("/data/new", true);
    assert.equal(last().method, "DELETE");
    assert.equal(last().query.get("recursive"), "true");
    await e.move("/a", "/b");
    assert.equal(last().path, "/v1/environments/env_h/toolbox/files/move");
    assert.equal(last().query.get("source"), "/a");
    assert.equal(last().query.get("destination"), "/b");

    handler = (_req, res) => {
      res.writeHead(200, { "Content-Type": "application/octet-stream" });
      res.end(Buffer.from([9, 8, 7]));
    };
    assert.deepEqual([...(await e.download("/root/b.bin"))], [9, 8, 7]);
    assert.equal(last().path, "/v1/environments/env_h/toolbox/files/download");
    const reader = (await e.downloadStream("/root/b.bin")).getReader();
    const { value } = await reader.read();
    assert.deepEqual([...value], [9, 8, 7]);
    await reader.cancel();
  });

  test("snapshots, previews, proxy URL and pty", async () => {
    handler = (req) => (req.method === "GET" ? [] : reply(201, { id: "pv_1", port: 8080, token: "t", url: "u", expires_at: 2, public: false }));
    await e.snapshot("base");
    assert.equal(last().path, "/v1/environments/env_h/snapshots");
    assert.deepEqual(last().json(), { name: "base" });
    await e.hotSnapshot();
    assert.equal(last().path, "/v1/environments/env_h/hot-snapshots");
    assert.deepEqual(last().json(), { name: null });
    const preview = await e.createPreview(8080, { expires_in: 600, public: true });
    assert.equal(preview.token, "t");
    assert.deepEqual(last().json(), { port: 8080, expires_in: 600, public: true });
    await e.listPreviews();
    assert.equal(last().path, "/v1/environments/env_h/previews");
    await e.revokePreview("pv_1");
    assert.equal(last().method, "DELETE");
    assert.equal(last().path, "/v1/environments/env_h/previews/pv_1");
    assert.equal(e.proxyUrl(8080, "/index.html"), `${server.url}/v1/environments/env_h/toolbox/proxy/8080/index.html`);

    const seen = [];
    class FakeSocket {
      constructor(url, options) {
        seen.push({ url, options });
      }
    }
    const c = new MeldSandbox({ baseUrl: server.url, apiKey: "pty-key", webSocket: FakeSocket });
    handler = () => env("env_p");
    const socket = (await c.get("env_p")).pty();
    assert.equal(socket.binaryType, "arraybuffer");
    assert.equal(seen[0].url, `${server.url.replace("http", "ws")}/v1/environments/env_p/pty`);
    assert.deepEqual(seen[0].options, { headers: { Authorization: "Bearer pty-key" } });
  });
});

describe("account resources", () => {
  let server;
  let handler;
  before(async () => {
    server = await mockServer((req, res) => handler(req, res));
  });
  after(() => server.close());
  const client = () => new MeldSandbox({ baseUrl: server.url, apiKey: "admin", ...fast });
  const last = () => server.requests.at(-1);

  test("images create, list, logs, delete and waitReady", async () => {
    let polls = 0;
    handler = (req, res) => {
      if (req.path.endsWith("/logs")) {
        res.writeHead(200, { "Content-Type": "text/plain" });
        return res.end("step 1\n");
      }
      if (req.method === "POST") return reply(202, { id: "img_1", name: "py", version: 1, state: "building" });
      if (req.path === "/v1/images/py/1") return { id: "img_1", name: "py", version: 1, state: ++polls < 2 ? "building" : "ready" };
      return [];
    };
    const c = client();
    const created = await c.images.create({ name: "py", base: "python:3.12-slim", steps: [{ run: "pip install numpy" }] });
    assert.equal(created.state, "building");
    assert.deepEqual(last().json(), { name: "py", base: "python:3.12-slim", steps: [{ run: "pip install numpy" }] });
    const ready = await c.images.waitReady("py", 1, { intervalMs: 1 });
    assert.equal(ready.state, "ready");
    assert.equal(await c.images.logs("py", 1), "step 1\n");
    await c.images.list();
    assert.equal(last().path, "/v1/images");
    await c.images.list("py");
    assert.equal(last().path, "/v1/images/py");
    await c.images.delete("py", 1);
    assert.equal(last().method, "DELETE");

    handler = () => ({ id: "img_2", name: "bad", version: 1, state: "failed", error: "zstd layers are not supported" });
    await assert.rejects(c.images.waitReady("bad", 1, { intervalMs: 1 }), /zstd layers/);
  });

  test("volumes, secrets and pools", async () => {
    handler = (req) => (req.method === "GET" ? [] : { ok: true });
    const c = client();
    await c.volumes.create("datasets", 10);
    assert.deepEqual([last().method, last().path, last().json()], ["POST", "/v1/volumes", { name: "datasets", size: 10 }]);
    await c.volumes.get("datasets");
    assert.equal(last().path, "/v1/volumes/datasets");
    await c.volumes.delete("datasets");
    assert.equal(last().method, "DELETE");
    await c.secrets.set("OPENAI_KEY", "s3cr3t");
    assert.deepEqual([last().method, last().path, last().json()], ["PUT", "/v1/secrets/OPENAI_KEY", { value: "s3cr3t" }]);
    await c.secrets.list();
    await c.secrets.delete("OPENAI_KEY");
    assert.equal(last().path, "/v1/secrets/OPENAI_KEY");
    await c.pools.set("python", { count: 4, cpu: 1, memory: 0.5, disk: 2, network_block_all: true });
    assert.deepEqual([last().method, last().path], ["PUT", "/v1/pools/python"]);
    assert.equal(last().json().count, 4);
    await c.pools.list();
    await c.pools.delete("python");
    assert.equal(last().method, "DELETE");
  });

  test("me and capabilities", async () => {
    handler = (req) => (req.path === "/v1/me" ? { org_id: "default", auth: "api_key", scopes: [] } : []);
    const c = client();
    assert.equal((await c.me()).org_id, "default");
    assert.deepEqual(await c.capabilities(), []);
  });
});
