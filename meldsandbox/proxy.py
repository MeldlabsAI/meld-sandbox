"""Streaming HTTP forwarding used by API -> runner -> daemon hops."""
from urllib.parse import quote

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

from . import telemetry

HOP = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade",
       "proxy-authorization", "proxy-authenticate", "host", "content-length", "authorization"}
UPSTREAM_ONLY = {"date", "server"}  # set by this server; copying them would duplicate the headers


def subpath(path: str) -> str:
    """Encode a client-supplied path for appending to an upstream URL.

    Path parameters arrive percent-decoded, and URL construction collapses dot segments, so
    `toolbox/%2e%2e/%2e%2e/<other id>/...` would otherwise address a different sandbox on the
    runner. Dot segments are rejected and every other character is re-encoded, so decoded `?`,
    `#` or `/` cannot change the upstream route or query either.
    """
    segments = path.split("/")
    if any(s in (".", "..") for s in segments) or "\\" in path or "\x00" in path:
        raise HTTPException(400, "invalid path")
    return "/".join(quote(s, safe="!$&'()*+,;=:@-._~") for s in segments)


def has_body(request: Request):
    length = request.headers.get("content-length")
    return bool(length and length != "0") or "chunked" in request.headers.get("transfer-encoding", "").lower()


async def forward(request: Request, client: httpx.AsyncClient, url: str, extra_headers=None,
                  timeout=None, on_close=None, params=None, transform_headers=None) -> StreamingResponse:
    headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP}
    if transform_headers:
        headers = transform_headers(headers)
    headers.update(extra_headers or {})
    telemetry.inject(headers)
    # Only stream a body when the client sent one: a chunked empty body on GET leaves upstream
    # keep-alive connections in a state some servers do not recover from.
    body = request.stream() if has_body(request) else None
    if body is not None and request.headers.get("content-length"):
        headers["content-length"] = request.headers["content-length"]
    req = client.build_request(request.method, url,
                               params=request.query_params if params is None else params,
                               headers=headers, content=body,
                               timeout=httpx.Timeout(timeout, connect=10))
    try:
        r = await client.send(req, stream=True)
    except BaseException as e:
        if on_close:
            await on_close()
        if isinstance(e, (httpx.ConnectError, httpx.RemoteProtocolError, OSError)):
            raise HTTPException(502, f"upstream unavailable: {e}")
        if isinstance(e, httpx.TimeoutException):
            raise HTTPException(504, f"upstream timeout: {e}")
        raise
    resp_headers = [(k, v) for k, v in r.headers.multi_items() if k.lower() not in HOP | UPSTREAM_ONLY]

    async def close():
        await r.aclose()
        if on_close:
            await on_close()
    response = StreamingResponse(r.aiter_raw(), status_code=r.status_code, background=BackgroundTask(close))
    for k, v in resp_headers:  # keep repeated headers such as Set-Cookie
        response.headers.append(k, v)
    return response
