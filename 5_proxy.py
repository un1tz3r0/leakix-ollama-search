#!/usr/bin/env python3
"""Ollama-compatible proxy server backed by hosts discovered by the scan."""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import time
from pathlib import Path
from typing import Any

import aiohttp
import click
from aiohttp import web


OLLAMA_PORT = 11434

# Endpoints whose semantics involve mutating remote-server state. The proxy
# refuses these outright so it never writes to a third-party Ollama host.
HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "content-length",
    "content-encoding",
}


def load_scan_results(path: Path, min_hosts: int) -> dict[str, dict[str, Any]]:
    models: dict[str, dict[str, Any]] = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, list) or len(entry) != 2:
                continue
            name, payload = entry
            if not isinstance(name, str) or not isinstance(payload, list):
                continue
            list_servers = payload[0] if len(payload) > 0 and isinstance(payload[0], list) else []
            ps_servers = payload[1] if len(payload) > 1 and isinstance(payload[1], list) else []
            info = payload[2] if len(payload) > 2 and isinstance(payload[2], dict) else {}
            hosts = sorted({h for h in (*list_servers, *ps_servers) if isinstance(h, str)})
            if len(hosts) < min_hosts:
                continue
            models[name] = {"hosts": hosts, "info": info}
    return models


class State:
    def __init__(
        self,
        models: dict[str, dict[str, Any]],
        connect_timeout: float,
        first_byte_timeout: float,
        read_timeout: float,
        max_retries: int,
    ) -> None:
        self.models = models
        self.connect_timeout = connect_timeout
        self.first_byte_timeout = first_byte_timeout
        self.read_timeout = read_timeout
        self.max_retries = max_retries
        self.loaded_model: str | None = None
        self.loaded_at: float | None = None
        self.client: aiohttp.ClientSession | None = None


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _synthetic_digest(name: str) -> str:
    """A stable, sha256-shaped digest derived from the model name.

    The Ollama CLI truncates digests for display with ``digest[:12]`` and
    panics on an empty string, so every synthetic listing needs a digest of
    at least 12 characters. A full 64-char hex digest matches the real shape.
    """
    return hashlib.sha256(name.encode("utf-8")).hexdigest()


def _details_for(info: Any) -> dict[str, Any]:
    if isinstance(info, dict):
        d = info.get("details")
        if isinstance(d, dict):
            return d
    return {}


def _filtered_headers(headers: Any) -> dict[str, str]:
    return {k: v for k, v in headers.items() if k.lower() not in HOP_HEADERS}


# ----- synthetic endpoints answered from the scan cache ----------------------

async def handle_tags(request: web.Request) -> web.Response:
    state: State = request.app["state"]
    items = [
        {
            "name": name,
            "model": name,
            "modified_at": entry["info"].get("modified_at")
            if isinstance(entry["info"], dict) else None,
            "size": 0,
            "digest": _synthetic_digest(name),
            "details": _details_for(entry["info"]),
        }
        for name, entry in state.models.items()
    ]
    return web.json_response({"models": items})


async def handle_version(request: web.Request) -> web.Response:
    return web.json_response({"version": "0.0.0-leakix-proxy"})


async def handle_ps(request: web.Request) -> web.Response:
    state: State = request.app["state"]
    models = []
    if state.loaded_model and state.loaded_model in state.models:
        entry = state.models[state.loaded_model]
        models.append({
            "name": state.loaded_model,
            "model": state.loaded_model,
            "size": 0,
            "digest": _synthetic_digest(state.loaded_model),
            "details": _details_for(entry["info"]),
            "expires_at": None,
            "size_vram": 0,
        })
    return web.json_response({"models": models})


async def handle_show(request: web.Request) -> web.Response:
    state: State = request.app["state"]
    try:
        body = await request.json()
    except (json.JSONDecodeError, aiohttp.ContentTypeError):
        return web.json_response({"error": "invalid json"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "payload must be object"}, status=400)
    name = body.get("name") or body.get("model")
    if not isinstance(name, str):
        return web.json_response({"error": "name or model required"}, status=400)
    entry = state.models.get(name)
    if entry is None:
        return web.json_response({"error": f"model {name!r} not found"}, status=404)
    return web.json_response(entry["info"])


async def handle_v1_models(request: web.Request) -> web.Response:
    state: State = request.app["state"]
    data = [
        {"id": name, "object": "model", "created": 0, "owned_by": "leakix-proxy"}
        for name in state.models
    ]
    return web.json_response({"object": "list", "data": data})


# ----- blocked endpoints -----------------------------------------------------

async def handle_blocked(request: web.Request) -> web.Response:
    return web.json_response(
        {"error": f"{request.method} {request.path} is disabled in proxy mode"},
        status=403,
    )


# ----- forwarded endpoints ---------------------------------------------------

def _is_load_request(path: str, payload: dict) -> bool:
    """Heuristic: an Ollama client loads a model by calling /api/generate with
    an empty prompt (or /api/chat with no messages)."""
    if path == "/api/generate":
        prompt = payload.get("prompt")
        return prompt is None or prompt == ""
    if path == "/api/chat":
        messages = payload.get("messages")
        return not messages
    return False


def _extract_model(payload: dict) -> str | None:
    m = payload.get("model")
    if isinstance(m, str) and m:
        return m
    return None


async def _forward(
    request: web.Request,
    path: str,
    payload: dict,
    body: bytes,
    requires_model: bool = True,
) -> web.StreamResponse:
    state: State = request.app["state"]
    assert state.client is not None

    model = _extract_model(payload) or state.loaded_model
    if requires_model and not model:
        return web.json_response(
            {"error": "no model specified and no model loaded"},
            status=400,
        )

    entry = state.models.get(model) if model else None
    if requires_model and entry is None:
        return web.json_response(
            {"error": f"model {model!r} not exposed by this proxy "
                      "(unknown or fewer than --min-hosts replicas)"},
            status=404,
        )

    if _is_load_request(path, payload):
        state.loaded_model = model
        state.loaded_at = time.time()
        return web.json_response({
            "model": model,
            "created_at": _now_iso(),
            "response": "" if path == "/api/generate" else None,
            "message": {"role": "assistant", "content": ""} if path == "/api/chat" else None,
            "done": True,
            "done_reason": "load",
        })

    if model:
        state.loaded_model = model
        state.loaded_at = time.time()

    hosts = list(entry["hosts"]) if entry else []
    if not hosts:
        return web.json_response({"error": "no upstream hosts available"}, status=503)

    tried: set[str] = set()
    attempts = 0
    last_err: str = "no attempts made"
    method = request.method
    forward_headers = {
        k: v for k, v in request.headers.items()
        if k.lower() not in HOP_HEADERS and k.lower() != "host"
    }

    while attempts < state.max_retries:
        remaining = [h for h in hosts if h not in tried]
        if not remaining:
            break
        host = random.choice(remaining)
        tried.add(host)
        attempts += 1

        url = f"http://{host}:{OLLAMA_PORT}{path}"
        timeout = aiohttp.ClientTimeout(
            total=None,
            sock_connect=state.connect_timeout,
            sock_read=state.read_timeout,
        )

        upstream: aiohttp.ClientResponse | None = None
        try:
            upstream = await state.client.request(
                method, url, data=body, headers=forward_headers, timeout=timeout,
            )
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            last_err = f"{host}: connect failed: {type(e).__name__}"
            continue

        try:
            try:
                first_chunk = await asyncio.wait_for(
                    upstream.content.read(8192),
                    timeout=state.first_byte_timeout,
                )
            except asyncio.TimeoutError:
                last_err = f"{host}: no response within {state.first_byte_timeout}s"
                upstream.close()
                continue
            except (aiohttp.ClientError, OSError) as e:
                last_err = f"{host}: read failed: {type(e).__name__}"
                upstream.close()
                continue

            if upstream.status >= 500 and not first_chunk:
                last_err = f"{host}: HTTP {upstream.status} with empty body"
                upstream.close()
                continue

            headers = _filtered_headers(upstream.headers)
            headers["x-proxy-upstream"] = host
            headers["x-proxy-attempt"] = str(attempts)

            resp = web.StreamResponse(status=upstream.status, headers=headers)
            await resp.prepare(request)
            if first_chunk:
                await resp.write(first_chunk)
            try:
                async for chunk in upstream.content.iter_any():
                    await resp.write(chunk)
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                pass  # connection broke mid-stream; nothing to do
            await resp.write_eof()
            return resp
        finally:
            if upstream is not None:
                upstream.release()

    return web.json_response(
        {"error": f"all {attempts} upstream attempt(s) failed; last: {last_err}"},
        status=502,
    )


async def _read_json_body(request: web.Request) -> tuple[dict, bytes] | web.Response:
    body = await request.read()
    if not body:
        return {}, body
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return web.json_response({"error": "invalid json"}, status=400)
    if not isinstance(payload, dict):
        return web.json_response({"error": "payload must be object"}, status=400)
    return payload, body


async def handle_forward(request: web.Request) -> web.StreamResponse:
    parsed = await _read_json_body(request)
    if isinstance(parsed, web.Response):
        return parsed
    payload, body = parsed
    return await _forward(request, request.path, payload, body, requires_model=True)


# ----- app wiring ------------------------------------------------------------

async def on_startup(app: web.Application) -> None:
    state: State = app["state"]
    connector = aiohttp.TCPConnector(limit=0, force_close=False, enable_cleanup_closed=True)
    state.client = aiohttp.ClientSession(connector=connector, auto_decompress=True)


async def on_cleanup(app: web.Application) -> None:
    state: State = app["state"]
    if state.client is not None:
        await state.client.close()


def make_app(state: State) -> web.Application:
    app = web.Application(client_max_size=1024 * 1024 * 128)
    app["state"] = state

    # Refuse mutating endpoints.
    app.router.add_post  ("/api/pull",   handle_blocked)
    app.router.add_post  ("/api/push",   handle_blocked)
    app.router.add_post  ("/api/copy",   handle_blocked)
    app.router.add_post  ("/api/create", handle_blocked)
    app.router.add_delete("/api/delete", handle_blocked)
    app.router.add_route ("HEAD",  r"/api/blobs/{digest}", handle_blocked)
    app.router.add_post  (r"/api/blobs/{digest}",          handle_blocked)

    # Synthetic read-only endpoints answered from the scan cache.
    app.router.add_get ("/",            handle_version)
    app.router.add_get ("/api/tags",    handle_tags)
    app.router.add_get ("/api/version", handle_version)
    app.router.add_get ("/api/ps",      handle_ps)
    app.router.add_post("/api/show",    handle_show)
    app.router.add_get ("/v1/models",   handle_v1_models)

    # Forwarded endpoints.
    app.router.add_post("/api/generate",        handle_forward)
    app.router.add_post("/api/chat",            handle_forward)
    app.router.add_post("/api/embed",           handle_forward)
    app.router.add_post("/api/embeddings",      handle_forward)
    app.router.add_post("/v1/chat/completions", handle_forward)
    app.router.add_post("/v1/completions",      handle_forward)
    app.router.add_post("/v1/embeddings",       handle_forward)

    async def not_found(request: web.Request) -> web.Response:
        return web.json_response(
            {"error": f"{request.method} {request.path} not implemented by proxy"},
            status=404,
        )
    app.router.add_route("*", "/{tail:.*}", not_found)

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


@click.command()
@click.option(
    "--scan-results", "-i",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=Path("scan-results.jsonl"),
    show_default=True,
    help="Per-model JSONL produced by 2_scan.py.",
)
@click.option(
    "--min-hosts", "-n",
    type=int, default=3, show_default=True,
    help="Only expose models present on at least this many hosts.",
)
@click.option(
    "--host", "-H",
    default="127.0.0.1", show_default=True,
    help="Address to bind.",
)
@click.option(
    "--port", "-p",
    type=int, default=11434, show_default=True,
    help="Port to bind. Default matches Ollama's; override if a local "
         "ollama already owns 11434.",
)
@click.option(
    "--connect-timeout",
    type=float, default=5.0, show_default=True,
    help="TCP connect timeout per upstream attempt (s).",
)
@click.option(
    "--response-timeout",
    type=float, default=20.0, show_default=True,
    help="How long to wait for the first response byte from an upstream "
         "before giving up and trying a different host (s).",
)
@click.option(
    "--read-timeout",
    type=float, default=300.0, show_default=True,
    help="Per-chunk read timeout once streaming has started (s).",
)
@click.option(
    "--max-retries",
    type=int, default=4, show_default=True,
    help="Maximum distinct upstream hosts to try per request.",
)
def main(
    scan_results: Path,
    min_hosts: int,
    host: str,
    port: int,
    connect_timeout: float,
    response_timeout: float,
    read_timeout: float,
    max_retries: int,
) -> None:
    models = load_scan_results(scan_results, min_hosts)
    if not models:
        click.echo(
            f"no models matched min-hosts={min_hosts} in {scan_results}",
            err=True,
        )
        raise SystemExit(1)
    total_hosts = len({h for v in models.values() for h in v["hosts"]})
    click.echo(
        f"loaded {len(models)} models across {total_hosts} unique hosts "
        f"(min-hosts={min_hosts}) from {scan_results}",
        err=True,
    )
    state = State(
        models=models,
        connect_timeout=connect_timeout,
        first_byte_timeout=response_timeout,
        read_timeout=read_timeout,
        max_retries=max_retries,
    )
    app = make_app(state)
    web.run_app(
        app,
        host=host,
        port=port,
        print=lambda s: click.echo(s, err=True),
        access_log=None,
    )


if __name__ == "__main__":
    main()
