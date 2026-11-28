import asyncio
import json
import time
import uuid

import httpx
import pytest
from websockets.sync.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from meldsandbox import api, config
from meldsandbox.sdk import AsyncClient, Client, Error


def unique():
    return uuid.uuid4().hex[:8]


def raw(stack, method, path, key="dev-key", **kw):
    headers = kw.pop("headers", {})
    if key:
        headers["Authorization"] = f"Bearer {key}"
    return httpx.request(method, stack.url + path, headers=headers, timeout=30, **kw)


# ---------------------------------------------------------------------------- environments
def test_create_exec_files_and_delete(stack, client):
    e = client.create(name="basic", cpu=1, memory=0.5, disk=1, labels={"suite": "basic"})
    assert e.state == "running" and e.labels == {"suite": "basic"} and e.data["pooled"] is False
    assert e.exec("echo hi")["stdout"] == "echo hi\n"
    e.write("/root/a.txt", "data")
    assert e.read("/root/a.txt") == b"data"
    assert e.console_logs().startswith("[boot]")
    assert "tick 2" in "".join(e.stream_console())
    e.delete()
    with pytest.raises(Error) as err:
        client.get(e.id).exec("x")
    assert err.value.status in (404, 409)


def test_async_create_then_failure_is_reported(stack, client):
    e = client.create(wait=False, labels={"suite": "async"})
    assert e.state == "creating"
    assert e.wait_until_ready(timeout=10).state == "running"
    stack.runner.fail_next["create"] = 1
    failed = client.create(wait=False)
    with pytest.raises(Error, match="failed"):
        failed.wait_until_ready(timeout=10)
    assert failed.refresh().state == "failed" and "injected failure" in failed.data["error"]
    assert failed.id not in [x.id for x in client.environments()]
    e.delete()


def test_labels_filters_pagination_patch_and_bulk_delete(stack, client):
    run = unique()
    envs = [client.create(labels={"run": run, "i": str(i % 2)}) for i in range(5)]
    assert {e.id for e in client.environments(labels={"run": run})} == {e.id for e in envs}
    assert len(client.environments(labels={"run": run, "i": "0"})) == 3
    page = raw(stack, "GET", "/v1/environments", params=[("label", f"run={run}"), ("limit", "2")])
    assert len(page.json()) == 2 and page.headers["X-Next-Cursor"]
    seen = [x["id"] for x in page.json()]
    cursor = page.headers["X-Next-Cursor"]
    while cursor:
        page = raw(stack, "GET", "/v1/environments", params=[("label", f"run={run}"), ("limit", "2"), ("cursor", cursor)])
        seen += [x["id"] for x in page.json()]
        cursor = page.headers.get("X-Next-Cursor")
    assert sorted(seen) == sorted(e.id for e in envs) and len(seen) == 5
    updated = envs[0].update(labels={"run": run, "i": "9"})
    assert updated.labels["i"] == "9"
    assert len(client.environments(labels={"run": run, "i": "9"})) == 1
    assert raw(stack, "DELETE", "/v1/environments").status_code == 422  # a filter is required
    result = client.delete_by_label({"run": run})
    assert sorted(result["deleted"]) == sorted(e.id for e in envs)
    assert client.environments(labels={"run": run}) == []


def test_batch_and_forks(stack, client):
    run = unique()
    batch = client.batch(4, labels={"run": run}, name="worker")
    assert len(batch) == 4 and all(e.labels["run"] == run and e.labels["batch"].startswith("batch_") for e in batch)
    stack.wait(lambda: all(client.get(e.id).state == "running" for e in batch))
    src = batch[0]
    forks = src.fork(3, labels={"variant": "x"})
    assert len(forks) == 3 and all(f.state == "running" and f.data["fork_from"] == src.id for f in forks)
    assert forks[0].labels["fork_of"] == src.id and forks[0].labels["variant"] == "x"
    assert stack.runner.sandboxes[forks[0].id]["spec"]["copy_from"] == src.id
    client.delete_by_label({"run": run})


def test_validation_errors(stack, client):
    for body in ({"network_allow_domains": ["bad domain"]}, {"network_allow_domains": ["a.*.com"]},
                 {"image": "x", "snapshot": "y"}, {"labels": {"bad key!": "v"}},
                 {"volumes": [{"volume": "v", "path": "/proc"}]}, {"secrets": [{"name": "s", "path": "rel"}]}):
        r = raw(stack, "POST", "/v1/environments", json=body)
        assert r.status_code == 422, (body, r.text)


# ---------------------------------------------------------------------------- identity
def test_api_key_authentication(stack, client):
    me = client.me()
    assert me["org_id"] == "default" and me["auth"] == "api_key"
    assert "environments:write" in me["scopes"]
    assert raw(stack, "GET", "/v1/me", key="invalid-key").status_code == 401
    assert raw(stack, "GET", "/v1/me", key=None).status_code == 401


# ---------------------------------------------------------------------------- secrets and previews
def test_secrets_are_encrypted_and_injected_as_files(stack, client):
    name = "TOKEN_" + unique()
    client.set_secret(name, "s3cr3t-value")
    listed = next(s for s in client.secrets() if s["name"] == name)
    assert set(listed) == {"name", "created_at", "updated_at"}
    stored = api.db.one("SELECT ciphertext FROM secrets WHERE name=?", (name,))["ciphertext"]
    assert "s3cr3t" not in stored
    e = client.create(secrets=[{"name": name}])
    assert stack.runner.files[(e.id, f"/run/secrets/{name}")] == b"s3cr3t-value"
    assert "s3cr3t" not in str(stack.runner.sandboxes[e.id]["spec"])
    stack.runner.files.pop((e.id, f"/run/secrets/{name}"))
    e.stop(); e.start()
    assert stack.runner.files[(e.id, f"/run/secrets/{name}")] == b"s3cr3t-value"  # re-injected after restart
    assert raw(stack, "POST", "/v1/environments", json={"secrets": [{"name": "MISSING"}]}).status_code == 404
    e.delete()


def test_preview_links_path_and_host_modes(stack, client):
    e = client.create()
    link = e.create_preview(8080)
    assert link["url"].startswith(f"https://8080-{e.id[4:]}.preview.test/?meld_preview_token=")
    r = httpx.get(f"{stack.url}/preview/{link['token']}/static/app.js?x=1")
    body = r.json()
    assert r.status_code == 200 and body["port"] == 8080 and body["path"] == "static/app.js" and body["query"] == "x=1"
    assert body["authorization"] is None and body["traceparent"] is None
    host = f"8080-{e.id[4:]}.preview.test"
    first = httpx.get(f"{stack.url}/?meld_preview_token={link['token']}&q=2", headers={"Host": host})
    assert first.status_code == 302 and first.headers["location"] == "/?q=2"
    cookie = first.cookies["meld_preview"]
    page = httpx.get(f"{stack.url}/assets/x.css", headers={"Host": host, "Cookie": f"meld_preview={cookie}; app=1"})
    assert page.status_code == 200 and page.json()["path"] == "assets/x.css" and page.json()["cookie"] == "app=1"
    assert httpx.get(f"{stack.url}/", headers={"Host": host}).status_code == 401
    assert httpx.get(f"{stack.url}/", headers={"Host": f"9090-{e.id[4:]}.preview.test",
                                                "Cookie": f"meld_preview={cookie}"}).status_code == 401
    public = e.create_preview(9090, public=True)
    assert httpx.get(f"{stack.url}/", headers={"Host": f"9090-{e.id[4:]}.preview.test"}).status_code == 200
    e.revoke_preview(link["id"])
    assert httpx.get(f"{stack.url}/preview/{link['token']}/").status_code == 401
    assert httpx.get(f"{stack.url}/preview/{link['token'][:-2]}xx/").status_code == 401
    assert [p["id"] for p in e.previews()] == [public["id"]]
    e.delete()
    assert httpx.get(f"{stack.url}/", headers={"Host": f"9090-{e.id[4:]}.preview.test"}).status_code == 401


def test_preview_tcp_is_binary_and_live_revocation_closes_connection(stack, client):
    e = client.create()
    link = e.create_preview(5900)
    url = stack.url.replace("http://", "ws://") + f"/preview/{link['token']}/tcp"
    try:
        with ws_connect(url, subprotocols=["binary"]) as ws:
            assert ws.subprotocol == "binary"
            ws.send(b"\0\xffRFB")
            assert ws.recv(timeout=5) == b"\0\xffRFB"
            e.revoke_preview(link["id"])
            with pytest.raises(ConnectionClosed) as closed:
                ws.recv(timeout=5)
            assert closed.value.rcvd.code == 1008
        with pytest.raises(InvalidStatus):
            ws_connect(url, subprotocols=["binary"])
        with pytest.raises(InvalidStatus):
            ws_connect(url.replace(link["token"], "invalid"), subprotocols=["binary"])
    finally:
        e.delete()


def test_preview_tcp_stopped_or_other_tenant_cannot_use_connection(stack, client):
    e = client.create()
    link = e.create_preview(5900)
    url = stack.url.replace("http://", "ws://") + f"/preview/{link['token']}/tcp"
    try:
        # A different org cannot mint a capability to this workspace.
        response = raw(stack, "POST", f"/v1/environments/{e.id}/previews", key="org2-key", json={"port": 5900})
        assert response.status_code == 404
        with ws_connect(url, subprotocols=["binary"]) as ws:
            e.stop()
            with pytest.raises(ConnectionClosed) as closed:
                ws.recv(timeout=5)
            assert closed.value.rcvd.code == 1008
        with pytest.raises(InvalidStatus):
            ws_connect(url, subprotocols=["binary"])
    finally:
        e.delete()


def test_proxy_paths_cannot_escape_to_another_sandbox(stack, client):
    """Decoded dot segments must never re-route a runner request to a different sandbox."""
    with stack.client("org2-key") as other_org:
        victim = other_org.create()
    mine = client.create()
    link = mine.create_preview(8080)
    before = len(stack.runner.requests)
    attacks = [
        f"/v1/environments/{mine.id}/toolbox/%2e%2e/%2e%2e/{victim.id}/toolbox/process/execute",
        f"/v1/environments/{mine.id}/toolbox/..%2f..%2f{victim.id}%2ftoolbox%2fprocess%2fexecute",
        f"/v1/environments/{mine.id}/toolbox/process/%2e%2e/%2e%2e/%2e%2e/{victim.id}/toolbox/process/execute",
    ]
    for path in attacks:
        r = httpx.post(stack.url + path, headers={"Authorization": "Bearer dev-key"},
                       json={"command": "id"}, timeout=10)
        assert r.status_code == 400, (path, r.status_code, r.text)
    for path in (f"/preview/{link['token']}/%2e%2e/%2e%2e/%2e%2e/{victim.id}/toolbox/process/execute",
                 f"/preview/{link['token']}/..%2f..%2f..%2f{victim.id}"):
        assert httpx.get(stack.url + path, timeout=10).status_code == 400, path
    host = f"8080-{mine.id[4:]}.preview.test"
    r = httpx.get(f"{stack.url}/%2e%2e/%2e%2e/%2e%2e/{victim.id}/toolbox/files?meld_preview_token={link['token']}",
                  headers={"Host": host}, timeout=10)
    assert r.status_code in (302, 400)
    cookie = {"Cookie": f"meld_preview={link['token']}", "Host": host}
    assert httpx.get(f"{stack.url}/%2e%2e/%2e%2e/%2e%2e/{victim.id}/toolbox/files", headers=cookie,
                     timeout=10).status_code == 400
    toolbox_calls = [k for k, _ in stack.runner.requests[before:] if k == "toolbox"]
    assert toolbox_calls == []  # nothing reached the runner's toolbox route
    # Encoded characters inside a segment still reach the guest intact.
    ok = httpx.get(f"{stack.url}/preview/{link['token']}/a%20b/c%3Fd?x=1", timeout=10).json()
    assert ok["path"] == "a b/c?d" and ok["query"] == "x=1"
    mine.delete()
    with stack.client("org2-key") as other_org:
        other_org.get(victim.id).delete()


# ---------------------------------------------------------------------------- images, volumes, pools
def test_image_build_versions_and_use(stack, client):
    name = "py-" + unique()
    img = client.create_image(name, base="python:3.12-slim", steps=[{"env": {"A": "1"}}, {"workdir": "/app"},
                                                                    {"run": "pip --version"}])
    assert img["state"] == "building" and img["version"] == 1
    with pytest.raises(Error) as err:
        client.create(image=name)
    assert err.value.status == 409
    ready = client.wait_image(name, 1, timeout=10, interval=0.1)
    assert ready["state"] == "ready" and ready["config"]["workdir"] == "/app"
    assert "pulling python:3.12-slim" in client.image_logs(name, 1)
    v2 = client.create_image(name, dockerfile="FROM python:3.12-slim\nRUN echo v2\n")
    assert v2["version"] == 2 and v2["steps"] == [{"run": "echo v2"}]
    client.wait_image(name, 2, timeout=10, interval=0.1)
    e = client.create(image=name)
    assert e.data["image"] == f"{name}:2" and stack.runner.sandboxes[e.id]["spec"]["image"] == v2["id"]
    pinned = client.create(image=f"{name}:1")
    assert stack.runner.sandboxes[pinned.id]["spec"]["image"] == img["id"]
    with pytest.raises(Error) as err:
        client.delete_image(name, 2)
    assert err.value.status == 409
    bad = client.create_image("bad-" + unique(), base="registry.test/fail:latest")
    assert client.wait_image(bad["name"], 1, timeout=10, interval=0.1)["state"] == "failed"
    assert raw(stack, "POST", "/v1/images", json={"name": "x", "dockerfile": "FROM a\nCOPY . ."}).status_code == 422
    e.delete(); pinned.delete()
    assert client.delete_image(name, 2)["state"] == "deleted"


def test_volumes_single_writer_many_readers(stack, client):
    name = "data-" + unique()
    vol = client.create_volume(name, 10)
    writer = client.create(volumes=[{"volume": name, "path": "/data"}])
    assert stack.runner.sandboxes[writer.id]["spec"]["volumes"] == [
        {"id": vol["id"], "path": "/data", "read_only": False, "size": 10.0}]
    with pytest.raises(Error) as err:
        client.create(volumes=[{"volume": name, "path": "/data"}])
    assert err.value.status == 409
    readers = client.batch(2, volumes=[{"volume": name, "path": "/data", "read_only": True}])
    stack.wait(lambda: all(client.get(r.id).state == "running" for r in readers))
    assert len(client.volume(name)["attachments"]) == 3
    with pytest.raises(Error) as err:
        client.delete_volume(name)
    assert err.value.status == 409
    for e in [writer, *readers]:
        e.delete()
    assert client.delete_volume(name)["state"] == "deleted"


def test_warm_pool_allocation(stack, client):
    client.set_pool("fast", 2, cpu=1, memory=0.5, disk=1, network_block_all=True)
    rpname = api.runner_pool_name("default", "fast")
    stack.wait(lambda: len(stack.runner.pools.get(rpname, {}).get("available", [])) == 2)
    stack.wait(lambda: client.pools()[0]["available"].get(stack.runner.id) == 2)
    e = client.create(cpu=1, memory=0.5, disk=1, network_block_all=True, labels={"via": "pool"})
    assert e.data["pooled"] and e.state == "running" and stack.runner.sandboxes[e.id]["pool"] is None
    assert e.exec("echo pooled")["exit_code"] == 0
    other = client.create(cpu=1, memory=0.5, disk=1, network_block_all=True, env={"X": "1"})
    assert not other.data["pooled"]  # custom env vars cannot be baked into a pre-booted VM
    client.delete_pool("fast")
    stack.wait(lambda: rpname not in stack.runner.pools)
    e.delete(); other.delete()


# ---------------------------------------------------------------------------- reconciliation
def test_reconciler_restarts_crashed_vms_recreates_lost_ones_and_collects_orphans(stack, client):
    e = client.create()
    stack.runner.kill(e.id)  # emits a state event; desired=running so the reconciler restarts it
    stack.wait(lambda: stack.runner.sandboxes[e.id]["state"] == "running" and
               stack.runner.requests[-1][0] != "events", timeout=10)
    stack.wait(lambda: client.get(e.id).state == "running")
    with stack.runner.lock:
        del stack.runner.sandboxes[e.id]  # runner lost the sandbox entirely
    stack.wait(lambda: e.id in stack.runner.sandboxes and stack.runner.sandboxes[e.id]["state"] == "running", timeout=10)
    orphan = "env_" + uuid.uuid4().hex[:16]
    with stack.runner.lock:
        stack.runner.make(orphan, {"cpu": 1, "memory": 1, "disk": 1})
    stack.wait(lambda: orphan not in stack.runner.sandboxes, timeout=10)
    assert api.reconcile_metrics["orphans_deleted"] >= 1
    metrics = raw(stack, "GET", "/metrics", key=None).text
    assert "meld_sandbox_reconcile_actions_total" in metrics
    e.delete()


def test_idle_timeout_stops_environment(stack, client):
    e = client.create(idle_timeout=10)
    api.db.execute("UPDATE environments SET last_activity=? WHERE id=?", (time.time() - 60, e.id))
    stack.wait(lambda: client.get(e.id).state == "stopped", timeout=10)
    e.delete()


def test_snapshots_hot_snapshots_and_archive(stack, client):
    e = client.create()
    snap = e.snapshot("snap-" + unique())
    derived = client.create(snapshot=snap["name"])
    assert stack.runner.sandboxes[derived.id]["spec"]["layers"] == [snap["id"]]
    assert e.hot_snapshot("hot")["name"] == "hot"
    assert e.restore_hot().state == "running"
    assert e.archive().state == "archived"
    assert client.get(e.id).data["archive_bytes"] == 512 * 1024 * 1024
    derived.delete(); e.delete()


# ---------------------------------------------------------------------------- SDKs and MCP
def test_async_client(stack):
    async def scenario():
        async with AsyncClient(stack.url, "dev-key") as c:
            e = await c.create(labels={"sdk": "async"})
            assert (await e.exec("echo async"))["stdout"] == "echo async\n"
            await e.write("/tmp/x", b"bytes")
            assert await e.read("/tmp/x") == b"bytes"
            chunks = [chunk async for chunk in e.stream_console()]
            assert "tick 0" in "".join(chunks)
            assert [x.id for x in await c.environments(labels={"sdk": "async"})] == [e.id]
            await e.delete()
    asyncio.run(scenario())


def test_mcp_server_tools(stack):
    pytest.importorskip("mcp")
    from meldsandbox.mcp_server import build

    async def call(server, name, args):
        result = await server.call_tool(name, args)
        if isinstance(result, tuple):  # (content, structured) in some 1.x releases
            return result[1]
        if hasattr(result, "content"):  # CallToolResult in mcp 2.x (snake_case fields)
            if getattr(result, "is_error", False):
                raise AssertionError(result.content)
            structured = getattr(result, "structured_content", None)
            if structured is not None:
                return structured
            result = result.content
        text = "".join(block.text for block in result)
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return {"result": text}

    async def scenario():
        server = build(stack.url, "dev-key", {"session": unique()})
        tools = {t.name for t in await server.list_tools()}
        assert {"create_sandbox", "run_command", "write_file", "read_file", "delete_sandbox"} <= tools
        created = await call(server, "create_sandbox", {"allow_domains": ["pypi.org"]})
        sid = created["sandbox_id"]
        assert stack.runner.sandboxes[sid]["spec"]["network_allow_domains"] == ["pypi.org"]
        ran = await call(server, "run_command", {"sandbox_id": sid, "command": "ls"})
        assert ran["exit_code"] == 0
        await call(server, "write_file", {"sandbox_id": sid, "path": "/root/n.txt", "content": "note"})
        text = await call(server, "read_file", {"sandbox_id": sid, "path": "/root/n.txt"})
        assert text["result"] == "note"
        listed = await call(server, "list_sandboxes", {})
        listed = listed.get("result", listed) if isinstance(listed, dict) else listed
        assert [s["sandbox_id"] for s in (listed if isinstance(listed, list) else [listed])] == [sid]
        await call(server, "delete_sandbox", {"sandbox_id": sid})
    asyncio.run(scenario())


def test_health_ready_and_capabilities(stack, client):
    assert raw(stack, "GET", "/ready", key=None).json()["schema_version"] == 1
    caps = raw(stack, "GET", "/v1/capabilities").json()
    assert caps[0]["capabilities"]["pools"] is True
    assert config.PREVIEW_DOMAIN == "preview.test"
