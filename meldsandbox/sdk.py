# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Meld Labs
"""Python SDK for the Meld Sandbox API: synchronous `Client` and asyncio `AsyncClient`.

Both clients expose the same methods; on `AsyncClient` (and `AsyncEnvironment`) every method
returns an awaitable. Requests rejected with 429, and idempotent requests failing with 503, are
retried with `Retry-After` or bounded exponential backoff.
"""
import asyncio
import random
import time
from pathlib import Path

import httpx

RETRY_STATUSES = {429, 503}
SAFE_METHODS = {"GET", "HEAD", "PUT", "DELETE"}


class Error(RuntimeError):
    def __init__(self, message, status=None, detail=None):
        super().__init__(message)
        self.status, self.detail = status, detail


def _error(r):
    try: detail = r.json().get("detail", r.text)
    except Exception: detail = r.text
    return Error(f"{r.status_code}: {detail}", r.status_code, detail)


def _delay(r, attempt):
    retry_after = r.headers.get("retry-after")
    if retry_after and retry_after.isdigit():
        return min(float(retry_after), 30.0)
    return min(0.25 * 2 ** attempt, 8.0) * (0.5 + random.random() / 2)


def _should_retry(r, method, attempt, retries, headers):
    if attempt >= retries or r.status_code not in RETRY_STATUSES:
        return False
    return r.status_code == 429 or method in SAFE_METHODS or bool(headers and headers.get("Idempotency-Key"))


def _decode(r, raw):
    if raw:
        return r
    return r.json() if r.content else None


def _labels(labels):
    return [f"{k}={v}" for k, v in (labels or {}).items()]


def _content(data):
    return data.encode() if isinstance(data, str) else data


class _ClientMethods:
    """Endpoint definitions shared by Client and AsyncClient; `_call` performs the request."""

    def create(self, *, idempotency_key=None, wait=True, **spec):
        h = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return self._call("POST", "/v1/environments", json={**spec, "wait": wait}, headers=h, wrap=self._env)

    def batch(self, count, **spec):
        return self._call("POST", "/v1/environments/batch", json={"count": count, **spec},
                          wrap=lambda d: [self._env(e) for e in d["environments"]])

    def environments(self, labels=None, state=None, limit=None, cursor=None):
        params = {"label": _labels(labels)}
        if state: params["state"] = state
        if limit: params["limit"] = limit
        if cursor: params["cursor"] = cursor
        return self._call("GET", "/v1/environments", params=params, wrap=lambda d: [self._env(e) for e in d])

    def get(self, environment_id):
        return self._call("GET", f"/v1/environments/{environment_id}", wrap=self._env)

    def delete_by_label(self, labels):
        return self._call("DELETE", "/v1/environments", params={"label": _labels(labels)})

    def snapshots(self):
        return self._call("GET", "/v1/snapshots")

    def delete_snapshot(self, snapshot_id):
        return self._call("DELETE", f"/v1/snapshots/{snapshot_id}")

    def run_task(self, environment_id, command, *, background=False, cwd=None, env=None, timeout=None):
        return self._call("POST", "/v1/tasks", json={"environment_id": environment_id,
            "command": command, "background": background, "cwd": cwd, "env": env or {}, "timeout": timeout})

    def task(self, task_id):
        return self._call("GET", f"/v1/tasks/{task_id}")

    # images
    def create_image(self, name, *, base=None, steps=None, dockerfile=None, registry_auth=None, disk=8):
        body = {"name": name, "disk": disk}
        if base: body |= {"base": base, "steps": steps or []}
        if dockerfile: body["dockerfile"] = dockerfile
        if registry_auth: body["registry_auth"] = registry_auth
        return self._call("POST", "/v1/images", json=body)

    def images(self, name=None):
        return self._call("GET", f"/v1/images/{name}" if name else "/v1/images")

    def image(self, name, version):
        return self._call("GET", f"/v1/images/{name}/{version}")

    def image_logs(self, name, version):
        return self._call("GET", f"/v1/images/{name}/{version}/logs", wrap=lambda r: r.text, raw=True)

    def delete_image(self, name, version):
        return self._call("DELETE", f"/v1/images/{name}/{version}")

    # volumes, secrets, pools
    def create_volume(self, name, size):
        return self._call("POST", "/v1/volumes", json={"name": name, "size": size})

    def volumes(self):
        return self._call("GET", "/v1/volumes")

    def volume(self, name):
        return self._call("GET", f"/v1/volumes/{name}")

    def delete_volume(self, name):
        return self._call("DELETE", f"/v1/volumes/{name}")

    def set_secret(self, name, value):
        return self._call("PUT", f"/v1/secrets/{name}", json={"value": value})

    def secrets(self):
        return self._call("GET", "/v1/secrets")

    def delete_secret(self, name):
        return self._call("DELETE", f"/v1/secrets/{name}")

    def set_pool(self, name, count, **spec):
        return self._call("PUT", f"/v1/pools/{name}", json={"count": count, **spec})

    def pools(self):
        return self._call("GET", "/v1/pools")

    def delete_pool(self, name):
        return self._call("DELETE", f"/v1/pools/{name}")

    def me(self):
        return self._call("GET", "/v1/me")


class Client(_ClientMethods):
    def __init__(self, base_url="http://127.0.0.1:3000", api_key="dev-key", timeout=120, retries=3):
        self.retries = retries
        self.http = httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout,
                                 headers={"Authorization": f"Bearer {api_key}"})

    def __enter__(self): return self
    def __exit__(self, *exc): self.close()
    def close(self): self.http.close()

    def _env(self, data):
        return Environment(self, data)

    def _request(self, method, path, raw=False, **kw):
        attempt = 0
        while True:
            try:
                r = self.http.request(method, path, **kw)
            except (httpx.RemoteProtocolError, httpx.ConnectError):
                if (attempt >= self.retries or method not in SAFE_METHODS
                        or not isinstance(kw.get("content"), (type(None), bytes, str))):
                    raise
                time.sleep(min(0.25 * 2 ** attempt, 8))
                attempt += 1
                continue
            if _should_retry(r, method, attempt, self.retries, kw.get("headers")) and not hasattr(kw.get("content"), "read"):
                time.sleep(_delay(r, attempt))
                attempt += 1
                continue
            if r.status_code >= 400:
                raise _error(r)
            return _decode(r, raw)

    def _call(self, method, path, wrap=None, raw=False, **kw):
        result = self._request(method, path, raw=raw, **kw)
        return wrap(result) if wrap else result

    def wait_image(self, name, version, timeout=1800, interval=2):
        deadline = time.monotonic() + timeout
        while True:
            img = self.image(name, version)
            if img["state"] in ("ready", "failed"):
                return img
            if time.monotonic() > deadline:
                raise Error(f"image {name}:{version} still {img['state']} after {timeout}s")
            time.sleep(interval)


class AsyncClient(_ClientMethods):
    def __init__(self, base_url="http://127.0.0.1:3000", api_key="dev-key", timeout=120, retries=3):
        self.retries = retries
        self.http = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout,
                                      headers={"Authorization": f"Bearer {api_key}"})

    async def __aenter__(self): return self
    async def __aexit__(self, *exc): await self.aclose()
    async def aclose(self): await self.http.aclose()

    def _env(self, data):
        return AsyncEnvironment(self, data)

    async def _request(self, method, path, raw=False, **kw):
        attempt = 0
        while True:
            try:
                r = await self.http.request(method, path, **kw)
            except (httpx.RemoteProtocolError, httpx.ConnectError):
                if (attempt >= self.retries or method not in SAFE_METHODS
                        or not isinstance(kw.get("content"), (type(None), bytes, str))):
                    raise
                await asyncio.sleep(min(0.25 * 2 ** attempt, 8))
                attempt += 1
                continue
            if _should_retry(r, method, attempt, self.retries, kw.get("headers")) and not hasattr(kw.get("content"), "read"):
                await asyncio.sleep(_delay(r, attempt))
                attempt += 1
                continue
            if r.status_code >= 400:
                raise _error(r)
            return _decode(r, raw)

    async def _call(self, method, path, wrap=None, raw=False, **kw):
        result = await self._request(method, path, raw=raw, **kw)
        return wrap(result) if wrap else result

    async def wait_image(self, name, version, timeout=1800, interval=2):
        deadline = time.monotonic() + timeout
        while True:
            img = await self.image(name, version)
            if img["state"] in ("ready", "failed"):
                return img
            if time.monotonic() > deadline:
                raise Error(f"image {name}:{version} still {img['state']} after {timeout}s")
            await asyncio.sleep(interval)


class _EnvironmentMethods:
    def __init__(self, client, data): self.client, self.data = client, data

    @property
    def id(self): return self.data["id"]

    @property
    def state(self): return self.data.get("observed_state", self.data.get("state"))

    @property
    def labels(self): return self.data.get("labels", {})

    def __repr__(self): return f"<{type(self).__name__} {self.id} {self.state}>"

    def _set(self, data):
        self.data = data
        return self

    def _call(self, method, path, **kw):
        return self.client._call(method, f"/v1/environments/{self.id}{path}", **kw)

    def _tool(self, method, path, **kw):
        return self._call(method, f"/toolbox/{path}", **kw)

    def refresh(self): return self._call("GET", "", wrap=self._set)
    def _action(self, action): return self._call("POST", f"/actions/{action}", wrap=self._set)
    def start(self): return self._action("start")
    def stop(self): return self._action("stop")
    def pause(self): return self._action("pause")
    def resume(self): return self._action("resume")
    def restore_hot(self): return self._action("restore-hot")
    def archive(self): return self._action("archive")
    def delete(self): return self._call("DELETE", "")

    def update(self, *, labels=None, idle_timeout=None, auto_archive=None):
        body = {k: v for k, v in {"labels": labels, "idle_timeout": idle_timeout,
                                  "auto_archive": auto_archive}.items() if v is not None}
        return self._call("PATCH", "", json=body, wrap=self._set)

    def fork(self, count=1, *, name=None, labels=None):
        body = {"count": count, "labels": labels or {}}
        if name: body["name"] = name
        return self._call("POST", "/forks", json=body,
                          wrap=lambda d: [self.client._env(e) for e in d["environments"]])

    def exec(self, command, *, cwd=None, env=None, timeout=None):
        return self._tool("POST", "process/execute", json={"command": command, "cwd": cwd, "env": env or {}, "timeout": timeout})

    def run_code(self, code, language="python", *, argv=None, env=None, timeout=None, cwd=None):
        return self._tool("POST", "process/code_run", json={"code": code, "language": language,
                          "argv": argv or [], "env": env or {}, "timeout": timeout, "cwd": cwd})

    def start_command(self, command, *, cwd=None, env=None):
        return self._tool("POST", "process/commands", json={"command": command, "cwd": cwd, "env": env or {}})

    def commands(self): return self._tool("GET", "process/commands")
    def command(self, command_id): return self._tool("GET", f"process/commands/{command_id}")
    def kill_command(self, command_id): return self._tool("DELETE", f"process/commands/{command_id}")

    def logs(self, command_id, offset=0):
        return self._tool("GET", f"process/commands/{command_id}/logs", params={"offset": offset},
                          raw=True, wrap=lambda r: r.text)

    def console_logs(self, offset=0):
        return self._call("GET", "/logs", params={"offset": offset}, raw=True, wrap=lambda r: r.text)

    def ls(self, path="/root"): return self._tool("GET", "files", params={"path": path})
    def info(self, path): return self._tool("GET", "files/info", params={"path": path})
    def mkdir(self, path, mode="755"): return self._tool("POST", "files/folder", params={"path": path, "mode": mode})

    def write(self, remote_path, data, mode=None):
        params = {"path": remote_path}
        if mode: params["mode"] = mode
        return self._tool("PUT", "files/upload", params=params, content=_content(data))

    def read(self, remote_path):
        return self._tool("GET", "files/download", params={"path": remote_path}, raw=True, wrap=lambda r: r.content)

    def move(self, source, destination):
        return self._tool("POST", "files/move", params={"source": source, "destination": destination})

    def remove(self, path, recursive=False):
        return self._tool("DELETE", "files", params={"path": path, "recursive": str(recursive).lower()})

    def snapshot(self, name):
        return self._call("POST", "/snapshots", json={"name": name})

    def hot_snapshot(self, name=None):
        return self._call("POST", "/hot-snapshots", json={"name": name})

    def create_preview(self, port, *, expires_in=3600, public=False):
        return self._call("POST", "/previews", json={"port": port, "expires_in": expires_in, "public": public})

    def previews(self): return self._call("GET", "/previews")
    def revoke_preview(self, preview_id): return self._call("DELETE", f"/previews/{preview_id}")

    def preview_url(self, port, path=""):
        """Authenticated proxy URL (needs the API key). Use create_preview() for a shareable browser link."""
        return f"{self.client.http.base_url}/v1/environments/{self.id}/toolbox/proxy/{port}/{path.lstrip('/')}"


class Environment(_EnvironmentMethods):
    def upload(self, local_path, remote_path, mode=None):
        params = {"path": remote_path}
        if mode: params["mode"] = mode
        with open(local_path, "rb") as f:
            return self._tool("PUT", "files/upload", params=params, content=f)

    def download(self, remote_path, local_path):
        with self.client.http.stream("GET", f"/v1/environments/{self.id}/toolbox/files/download",
                                     params={"path": remote_path}) as r:
            if r.status_code >= 400: r.read(); raise _error(r)
            with open(local_path, "wb") as f:
                for chunk in r.iter_bytes(): f.write(chunk)
        return Path(local_path)

    def stream_logs(self, command_id, offset=0):
        """Yield command output chunks until the command exits."""
        yield from self._stream(f"toolbox/process/commands/{command_id}/logs", offset)

    def stream_console(self, offset=0):
        yield from self._stream("logs", offset)

    def _stream(self, path, offset):
        with self.client.http.stream("GET", f"/v1/environments/{self.id}/{path}",
                                     params={"offset": offset, "follow": "true"}, timeout=None) as r:
            if r.status_code >= 400: r.read(); raise _error(r)
            yield from r.iter_text()

    def wait_until_ready(self, timeout=300, interval=0.5):
        deadline = time.monotonic() + timeout
        while self.refresh().state == "creating":
            if time.monotonic() > deadline:
                raise Error(f"{self.id} still creating after {timeout}s")
            time.sleep(interval)
        if self.state == "failed":
            raise Error(f"{self.id} failed: {self.data.get('error')}")
        return self


class AsyncEnvironment(_EnvironmentMethods):
    async def upload(self, local_path, remote_path, mode=None):
        return await self.write(remote_path, Path(local_path).read_bytes(), mode)

    async def download(self, remote_path, local_path):
        async with self.client.http.stream("GET", f"/v1/environments/{self.id}/toolbox/files/download",
                                           params={"path": remote_path}) as r:
            if r.status_code >= 400: await r.aread(); raise _error(r)
            with open(local_path, "wb") as f:
                async for chunk in r.aiter_bytes(): f.write(chunk)
        return Path(local_path)

    async def stream_logs(self, command_id, offset=0):
        async for chunk in self._stream(f"toolbox/process/commands/{command_id}/logs", offset):
            yield chunk

    async def stream_console(self, offset=0):
        async for chunk in self._stream("logs", offset):
            yield chunk

    async def _stream(self, path, offset):
        async with self.client.http.stream("GET", f"/v1/environments/{self.id}/{path}",
                                           params={"offset": offset, "follow": "true"}, timeout=None) as r:
            if r.status_code >= 400: await r.aread(); raise _error(r)
            async for chunk in r.aiter_text():
                yield chunk

    async def wait_until_ready(self, timeout=300, interval=0.5):
        deadline = time.monotonic() + timeout
        while (await self.refresh()).state == "creating":
            if time.monotonic() > deadline:
                raise Error(f"{self.id} still creating after {timeout}s")
            await asyncio.sleep(interval)
        if self.state == "failed":
            raise Error(f"{self.id} failed: {self.data.get('error')}")
        return self
